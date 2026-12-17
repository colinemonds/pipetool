"""Small Tripo v3 client. API credentials are used only on the API host."""

import json
from http.client import HTTPException
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from processors.formats import jpeg, png


class ProviderUnavailable(Exception):
    """Provider configuration or its transport is temporarily unavailable."""


class ProviderFailed(Exception):
    """The provider reported a terminal failure."""


class SubmissionUncertain(Exception):
    """The provider may have accepted the submission."""


class TripoSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: str = Field(default="v3.1-20260211", min_length=1)
    texture: bool = True
    pbr: bool = True
    face_limit: int | None = Field(default=None, gt=0)
    model_seed: int | None = None
    texture_seed: int | None = None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Tripo:
    name = "tripo"
    # The API and CDN are intentionally separate so bearer credentials never reach the CDN.
    base = "https://openapi.tripo3d.ai/v3"
    poll_limit = 45

    def __init__(self, api_key: str | None):
        if not api_key:
            raise ProviderUnavailable("set TRIPO_API_KEY in the file selected by API_SECRETS_FILE")
        self.key = api_key
        self.opener = build_opener(NoRedirect())

    def request(self, route, body=None, *, content_type="application/json", submitting=False):
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": content_type}
        metadata = Request(self.base + route, data=body, headers=headers)
        try:
            with self.opener.open(metadata, timeout=30) as response:
                data = json.loads(response.read(2 * 1024 * 1024))
        except HTTPError as error:
            if submitting and (error.code >= 500 or error.code in (408, 409)):
                raise SubmissionUncertain(f"Tripo submission returned HTTP {error.code}") from None
            if error.code == 429 or error.code >= 500 or not submitting:
                raise ProviderUnavailable(f"Tripo API returned HTTP {error.code}") from None
            raise ProviderFailed(f"Tripo rejected submission with HTTP {error.code}") from None
        except (URLError, OSError, HTTPException, UnicodeError, ValueError):
            if submitting:
                raise SubmissionUncertain("Tripo submission response was unavailable") from None
            raise ProviderUnavailable("Tripo response was unavailable") from None
        if not isinstance(data, dict) or not isinstance(data.get("code"), int):
            if submitting:
                raise SubmissionUncertain("Tripo submission response was unrecognized")
            raise ProviderUnavailable("Tripo response was unrecognized")
        if data["code"] != 0:
            if submitting:
                raise ProviderFailed(f"Tripo rejected submission with API code {data['code']}")
            raise ProviderUnavailable(f"Tripo returned API code {data['code']}")
        if not isinstance(data.get("data"), dict):
            if submitting:
                raise SubmissionUncertain("Tripo response did not include task data")
            raise ProviderUnavailable("Tripo response did not include task data")
        return data["data"]

    def upload(self, path: Path) -> str:
        if path.stat().st_size > 20_000_000:
            raise ProviderFailed("Tripo reference exceeds the 20 MB upload limit")
        if png(path):
            extension, mime = "png", "image/png"
        elif jpeg(path):
            extension, mime = "jpg", "image/jpeg"
        else:
            raise ProviderFailed("Tripo requires a PNG or JPEG reference")
        boundary = uuid4().hex
        header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="reference.{extension}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("ascii")
        body = header + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("ascii")
        data = self.request("/files", body, content_type=f"multipart/form-data; boundary={boundary}")
        token = data.get("file_token")
        if not isinstance(token, str) or not token:
            raise ProviderUnavailable("Tripo upload did not return a file token")
        return token

    def submit(self, token: str, settings: dict) -> str:
        body = json.dumps({**{k: v for k, v in settings.items() if v is not None}, "input": token})
        return self.request("/generation/image-to-model", body.encode(), submitting=True).get("task_id")

    def retrieve(self, task_id: str, target: Path) -> dict:
        for attempt in range(self.poll_limit):
            data = self.request(f"/tasks/{task_id}")
            if data.get("task_id") != task_id:
                raise ProviderUnavailable("Tripo task response did not match the recorded task")
            status = data.get("status")
            if status in {"failed", "cancelled", "banned", "expired"}:
                raise ProviderFailed(f"Tripo task ended with status {status}")
            if status == "success":
                if data.get("files_expired"):
                    raise ProviderFailed("Tripo output expired before download")
                output = data.get("output")
                url = output.get("model_url") if isinstance(output, dict) else None
                if not valid_download_url(url):
                    raise ProviderUnavailable("Tripo response did not contain a valid model download URL")
                try:
                    with self.opener.open(Request(url), timeout=60) as source, target.open("wb") as file:
                        headers = getattr(source, "headers", {})
                        expected = headers.get("Content-Length")
                        size = 0
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            size += len(chunk)
                            if size > 200 * 1024 * 1024:
                                raise ProviderFailed("Tripo GLB exceeds 200 MiB")
                            file.write(chunk)
                        if expected is not None and size != int(expected):
                            raise OSError("incomplete download")
                except (URLError, OSError, HTTPException, ValueError):
                    raise ProviderUnavailable("Tripo download interrupted; retry to resume") from None
                usage = {}
                currency, amount = data.get("currency"), data.get("cost_amount")
                if (
                    isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency)
                    and (valid_usage(amount) or isinstance(amount, str)
                         and re.fullmatch(r"[0-9]{1,18}\.[0-9]{2}", amount))
                ):
                    usage[currency] = amount
                if valid_usage(data.get("credits_consumed")):
                    usage["tripo_credits"] = data["credits_consumed"]
                return usage
            if attempt + 1 < self.poll_limit:
                time.sleep(min(2 + attempt, 10))
        raise ProviderUnavailable("Tripo task still pending; run the command again to resume")


def valid_download_url(url) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False


def valid_usage(value) -> bool:
    return type(value) in (float, int) and 0 <= value < float("inf")
