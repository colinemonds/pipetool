"""Generate PNG references through the OpenRouter Images API."""

from base64 import b64decode, b64encode
from math import isfinite
from pathlib import Path

import httpx
from pydantic import Field

from generators.codex import ImageSettings
from generators.tripo import ProviderFailed, ProviderUnavailable, SubmissionUncertain


PROCESSOR = "openrouter.imagegen"
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}


class OpenRouterImageSettings(ImageSettings):
    model: str = Field(pattern=r"^\S+/\S+$")


def reference_order(role: str) -> tuple[str, int]:
    tail = role.removeprefix("style_reference_")
    return ("style_reference_", int(tail)) if tail != role and tail.isdecimal() else (role, -1)


class OpenRouter:
    endpoint = "https://openrouter.ai/api/v1/images"

    def __init__(self, api_key: str | None):
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ProviderUnavailable("set a valid OPENROUTER_API_KEY in the file selected by API_SECRETS_FILE")
        self.api_key = api_key

    def run(self, staged: dict[str, Path], target: Path, settings: dict) -> dict:
        prompt = settings["prompt"]
        if settings.get("style"):
            prompt = f"{prompt}\n\nStyle guidance:\n{settings['style']}"
        payload = {
            "model": settings["model"], "prompt": prompt,
            "output_format": "png", "response_format": "b64_json",
        }
        references = []
        for role in sorted(staged, key=reference_order):
            path = staged[role]
            media_type = MEDIA_TYPES.get(path.suffix)
            if media_type is None:
                raise ProviderFailed(f"image reference {role} has an unsupported format")
            encoded = b64encode(path.read_bytes()).decode("ascii")
            references.append({
                "type": "image_url", "image_url": {"url": f"data:{media_type};base64,{encoded}"},
            })
        if references:
            payload["input_references"] = references

        try:
            response = httpx.post(
                self.endpoint, json=payload, headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=httpx.Timeout(300, connect=15), follow_redirects=False,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise ProviderUnavailable("could not connect to OpenRouter") from None
        except httpx.RequestError:
            raise SubmissionUncertain("OpenRouter submission response was unavailable") from None
        status = response.status_code
        if status >= 500 or status in {408, 409}:
            raise SubmissionUncertain(f"OpenRouter submission returned HTTP {status}")
        if status in {401, 402, 403, 429}:
            raise ProviderUnavailable(f"OpenRouter API returned HTTP {status}")
        if not response.is_success:
            raise ProviderFailed(f"OpenRouter rejected image generation with HTTP {status}")

        try:
            document = response.json()
            image = b64decode(document["data"][0]["b64_json"], validate=True)
        except (ValueError, KeyError, IndexError, TypeError):
            raise SubmissionUncertain("OpenRouter did not return a usable image response") from None
        target.write_bytes(image)
        usage = document.get("usage")
        return {
            name: value for name, value in usage.items()
            if name in {"prompt_tokens", "completion_tokens", "total_tokens", "cost"}
            and (type(value) is int or (type(value) is float and isfinite(value)))
        } if isinstance(usage, dict) else {}
