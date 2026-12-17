"""Run versioned fixture checks against exact candidate or effective bytes."""

from core.store import ArtifactError, BlockedError, File, fingerprint

AVAILABLE = frozenset({"file_nonempty"})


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
        findings = [
            {"code": "empty", "severity": "error", "subject": port, "message": f"output {port} is empty"}
            for port, item in sorted(outputs.items()) if item.size == 0
        ]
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
