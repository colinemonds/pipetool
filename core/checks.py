"""Run versioned fixture checks against exact candidate or effective bytes."""

from core.store import ArtifactError, BlockedError, File, fingerprint
from generators import studio_operations
from processors import formats

VALIDATORS = {
    "file_nonempty": lambda item: item.size > 0,
    "image": lambda item: formats.png(item.path) or formats.jpeg(item.path),
    "mesh_readable": lambda item: formats.glb(item.path) or formats.blend(item.path),
    "glb_readable": lambda item: formats.glb(item.path),
    "rig_readable": lambda item: studio_operations.valid_result(studio_operations.RIG, item.path, item.path.name),
}
AVAILABLE = frozenset(VALIDATORS)


def receipts(names: tuple[str, ...], inputs: dict[str, File], outputs: dict[str, File]) -> list[dict]:
    reports = []
    for name in names:
        if name not in AVAILABLE:
            raise BlockedError(f"unavailable check: {name}")
        descriptor = {
            "version": 1, "validator": name, "revision": "1",
            "input_hashes": {port: item.digest for port, item in inputs.items()},
            "output_hashes": {port: item.digest for port, item in outputs.items()},
        }
        findings = []
        for port, item in sorted(outputs.items()):
            if not VALIDATORS[name](item):
                message = f"output {port} is empty" if name == "file_nonempty" else f"output {port} format is invalid"
                code = "empty" if name == "file_nonempty" else "invalid_output"
                findings.append({"code": code, "severity": "error", "subject": port, "message": message})
        reports.append({
            **descriptor, "fingerprint": fingerprint(descriptor),
            "passed": not findings, "findings": findings,
        })
    return reports


def require_pass(reports: list[dict]) -> None:
    failures = [
        f"{report['validator']}: {finding['message']}"
        for report in reports for finding in report["findings"]
        if finding["severity"] == "error"
    ]
    if failures:
        raise ArtifactError("; ".join(failures))
