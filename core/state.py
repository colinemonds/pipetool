"""Authoritative asset state shared by building, editing, and publication."""

from datetime import datetime, timezone
from getpass import getuser
from pathlib import Path

from core.config import ConfigError, Node, confined
from core.store import read_json


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def actor() -> str:
    return getuser()


def lock_path(node: Node) -> Path:
    return confined(node.directory, "asset.lock.json")


def read_lock(node: Node) -> dict:
    return read_asset_lock(node.directory, node.key.asset)


def read_asset_lock(directory: Path, asset: str) -> dict:
    path = confined(directory, "asset.lock.json")
    try:
        data = read_json(path)
    except FileNotFoundError:
        return {"version": 1, "asset": asset, "steps": {}, "decisions": []}
    if (
        not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
        or data.get("asset") != asset or not isinstance(data.get("steps"), dict)
        or any(not isinstance(step, dict) for step in data["steps"].values())
        or any(
            not isinstance(data.get(name, []), list)
            or any(not isinstance(item, dict) for item in data.get(name, []))
            for name in ("decisions", "pending", "resolutions", "publications")
        )
    ):
        raise ConfigError(f"{path}: invalid version 1 asset lock")
    for entry in data.get("pending", []):
        if (
            any(not isinstance(entry.get(key), str) for key in ("step", "candidate", "fingerprint"))
            or not isinstance(entry.get("outputs"), dict) or not isinstance(entry.get("checks"), list)
            or (entry.get("purpose") == "reapply" and any(
                not isinstance(entry.get(key), str) for key in ("file", "base_candidate")
            ))
        ):
            raise ConfigError(f"{path}: invalid pending candidate")
    return data


def prepare_updates(state: dict, **updates) -> dict:
    return {key: {"before": state.get(key), "after": value} for key, value in updates.items()}


def apply_updates(state: dict, updates: dict, journal: Path) -> None:
    for key, change in updates.items():
        if state.get(key) not in (change["before"], change["after"]):
            raise ConfigError(f"{journal}: {key} changed since the transaction began")
        state[key] = change["after"]


def pending_candidates(lock: dict, step: str) -> list[dict]:
    return [entry for entry in lock.get("pending", []) if entry.get("step") == step]


def review_decision(
    entry: dict, decision: str, reason: str | None = None, *, policy: str = "manual",
) -> dict:
    return {
        "step": entry["step"], "candidate": entry["candidate"], "fingerprint": entry["fingerprint"],
        "outputs": entry["outputs"], "checks": entry["checks"], "policy": policy,
        "decision": decision, "reviewer": actor() if policy == "manual" else "pipeline",
        "at": timestamp(),
        **({"reason": reason} if reason else {}),
        **({"purpose": entry["purpose"]} if entry.get("purpose") else {}),
    }
