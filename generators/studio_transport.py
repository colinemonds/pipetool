"""Direct OAuth and Streamable HTTP transport for Tripo Studio."""

from asyncio import to_thread
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sys
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser

import httpx
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.exceptions import OAuthFlowError
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata, OAuthToken, ProtectedResourceMetadata,
)
from mcp.shared.exceptions import McpError
import portalocker
from pydantic import ValidationError

from generators.tripo import ProviderFailed, ProviderUnavailable, SubmissionUncertain

ENDPOINT = "https://msapi.tripo3d.ai/mcp"
ISSUER = "https://oauth.tripo3d.ai"
OAUTH_HOSTS = {"msapi.tripo3d.ai", "oauth.tripo3d.ai"}
CALLBACK_PORT = 8717
CALLBACK_PATH = "/oauth/callback"


class StudioTokens:
    def __init__(self, path: Path):
        self.path = path

    def read(self, filename, model):
        try:
            return model.model_validate_json((self.path / filename).read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValidationError):
            raise ProviderUnavailable("Studio authorization data is unreadable") from None

    def write(self, filename, data):
        from core.store import atomic_file

        with atomic_file(self.path / filename) as temporary:
            temporary.write_bytes(data.model_dump_json(exclude_none=True).encode("utf-8"))

    async def get_tokens(self):
        return self.read("tokens.json", OAuthToken)

    def expiry(self, tokens: OAuthToken):
        if tokens.expires_in is not None:
            return (self.path / "tokens.json").stat().st_mtime + max(0, tokens.expires_in - 30)
        return None

    async def set_tokens(self, tokens):
        self.write("tokens.json", tokens)

    async def get_client_info(self):
        return self.read("client.json", OAuthClientInformationFull)

    async def set_client_info(self, client_info):
        self.write("client.json", client_info)


class StudioOAuthProvider(OAuthClientProvider):
    async def _handle_refresh_response(self, response: httpx.Response) -> bool:
        # A successful refresh may leave the existing refresh token in force.
        original = self.context.current_tokens
        if response.status_code == 200 and original and original.refresh_token:
            try:
                updated = OAuthToken.model_validate_json(await response.aread())
            except ValidationError:
                return await super()._handle_refresh_response(response)
            if not updated.refresh_token:
                updated = updated.model_copy(update={"refresh_token": original.refresh_token})
                self.context.current_tokens = updated
                self.context.update_token_expiry(updated)
                await self.context.storage.set_tokens(updated)
                return True
        return await super()._handle_refresh_response(response)


class OAuthCallback:
    def __init__(self, *, print_url: bool = False):
        self.print_url = print_url
        self.server = None
        self.result = None

    async def open(self, url: str) -> None:
        callback = self
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != "oauth.tripo3d.ai" or parts.port not in (None, 443):
            raise ProviderUnavailable("Studio sent an unexpected authorization address")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                if parts.path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                query = parse_qs(parts.query)
                callback.result = (query.get("code", [None])[0], query.get("state", [None])[0])
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Return to pipetool to see the Tripo Studio sign-in result.")

        try:
            self.server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
        except OSError:
            raise ProviderUnavailable(f"could not listen on local OAuth port {CALLBACK_PORT}") from None
        self.server.timeout = 1
        if self.print_url:
            print(f"Open this URL in your browser and leave pipetool running:\n{url}", file=sys.stderr, flush=True)
        elif not await to_thread(webbrowser.open, url):
            raise ProviderUnavailable("could not open a browser for Tripo Studio sign-in; use studio login --print-url")

    async def receive(self) -> tuple[str, str]:
        deadline = time.monotonic() + 180
        while self.result is None and time.monotonic() < deadline:
            await to_thread(self.server.handle_request)
        if self.result is None or not all(self.result):
            raise ProviderUnavailable("Tripo Studio browser sign-in did not complete")
        return self.result

    def close(self):
        if self.server is not None:
            self.server.server_close()


@contextmanager
def credentials_lock(path: Path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = portalocker.Lock(path / "oauth.lock", mode="a", timeout=0)
    try:
        lock.acquire()
    except portalocker.exceptions.LockException:
        raise ProviderUnavailable("another invocation is using this checkout's Tripo Studio authorization") from None
    try:
        yield
    finally:
        lock.release()


async def official_oauth_host(request: httpx.Request) -> None:
    url = request.url
    if url.scheme != "https" or url.host not in OAUTH_HOSTS or url.port not in (None, 443):
        raise ProviderUnavailable("Tripo Studio OAuth attempted to reach an unexpected origin")


def nested_error(error: Exception):
    if isinstance(error, ExceptionGroup):
        for inner in error.exceptions:
            found = nested_error(inner)
            if found:
                return found
    if isinstance(error, (ProviderUnavailable, ProviderFailed, SubmissionUncertain)):
        return error
    return None


@asynccontextmanager
async def connect(path: Path, *, login: bool = False, print_url: bool = False):
    callback = OAuthCallback(print_url=print_url)
    storage = StudioTokens(path)
    with credentials_lock(path):
        tokens = await storage.get_tokens()
        client = await storage.get_client_info()
        if not login and (tokens is None or client is None):
            raise ProviderUnavailable("run studio login to authorize Tripo Studio")
        metadata = OAuthClientMetadata(
            client_name="pipetool",
            redirect_uris=[f"http://127.0.0.1:{CALLBACK_PORT}{CALLBACK_PATH}"],
            token_endpoint_auth_method="none",
            scope="openid offline_access asset:read asset:download asset:upload asset:create asset:edit task:read",
        )
        auth = StudioOAuthProvider(
            ENDPOINT, metadata, storage,
            redirect_handler=callback.open if login else None,
            callback_handler=callback.receive if login else None,
        )
        if tokens and client and client.issuer and client.issuer.rstrip("/") == ISSUER:
            # The SDK reloads the token but starts each CLI invocation without its
            # original expiry or discovered refresh endpoint.
            auth.context.token_expiry_time = storage.expiry(tokens)
            auth.context.auth_server_url = ISSUER
            auth.context.oauth_metadata = OAuthMetadata(
                issuer=ISSUER, authorization_endpoint=f"{ISSUER}/oauth2/authorize",
                token_endpoint=f"{ISSUER}/oauth2/token",
            )
            auth.context.protected_resource_metadata = ProtectedResourceMetadata(
                resource=ENDPOINT, authorization_servers=[ISSUER],
            )
        try:
            async with httpx.AsyncClient(
                auth=auth, timeout=30, event_hooks={"request": [official_oauth_host]},
            ) as http:
                async with streamable_http_client(ENDPOINT, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session
        except (httpx.HTTPError, McpError, OAuthFlowError, TimeoutError, ExceptionGroup) as error:
            specific = nested_error(error)
            if specific:
                raise specific from None
            raise ProviderUnavailable("Tripo Studio connection failed; check the network or run studio login") from None
        finally:
            callback.close()
