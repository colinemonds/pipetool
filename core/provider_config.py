"""Local provider settings and on-demand credential lookup."""

from dataclasses import dataclass
from pathlib import Path
import re

from core.config import ConfigError


def read_settings(path: Path, *, optional: bool = False) -> dict[str, str]:
    try:
        contents = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if optional:
            return {}
        raise ConfigError(f"{path}: settings file does not exist") from None
    except (OSError, UnicodeError):
        raise ConfigError(f"{path}: could not read UTF-8 settings") from None
    settings = {}
    for number, line in enumerate(contents.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        location = f"{path}:{number}"
        if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ConfigError(f"{location}: expected KEY=VALUE")
        if key in settings:
            raise ConfigError(f"{location}: duplicate setting")
        if value.startswith(("'", '"')):
            if len(value) < 2 or not value.endswith(value[0]):
                raise ConfigError(f"{location}: unclosed quoted value")
            value = value[1:-1]
        if "\x00" in value:
            raise ConfigError(f"{location}: setting contains a null character")
        settings[key] = value
    return settings


@dataclass(frozen=True)
class ProviderConfig:
    codex_home: Path | None = None
    codex_executable: str = "codex"
    secrets_file: Path | None = None

    @classmethod
    def load(cls, explicit: Path | None = None) -> "ProviderConfig":
        path = (explicit or Path.cwd() / ".pipetool.config").absolute()
        settings = read_settings(path, optional=explicit is None)
        if settings.keys() - {"CODEX_HOME", "CODEX_EXECUTABLE", "API_SECRETS_FILE"}:
            raise ConfigError(f"{path}: unknown setting; use CODEX_HOME, CODEX_EXECUTABLE or API_SECRETS_FILE")

        def local_path(value: str) -> Path:
            return (path.parent / Path(value).expanduser()).resolve()

        home = settings.get("CODEX_HOME")
        executable = settings.get("CODEX_EXECUTABLE") or "codex"
        if "/" in executable or "\\" in executable or Path(executable).is_absolute():
            executable = str(local_path(executable))
        secrets = settings.get("API_SECRETS_FILE")
        return cls(local_path(home) if home else None, executable, local_path(secrets) if secrets else None)

    def tripo_api_key(self) -> str | None:
        return self._api_key("TRIPO_API_KEY")

    def openrouter_api_key(self) -> str | None:
        return self._api_key("OPENROUTER_API_KEY")

    def _api_key(self, name: str) -> str | None:
        if self.secrets_file is None:
            return None
        return read_settings(self.secrets_file).get(name) or None
