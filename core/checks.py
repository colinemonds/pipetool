"""Run versioned checks against exact candidate or effective bytes."""

from core.config import json_value
from core.store import ArtifactError, BlockedError, File, fingerprint, read_json
from generators import studio_operations
from processors import formats

VALIDATORS = {
    "file_nonempty": lambda item: item.size > 0,
    "image": lambda item: formats.png(item.path) or formats.jpeg(item.path),
    "mesh_readable": lambda item: formats.glb(item.path) or formats.blend(item.path),
    "glb_readable": lambda item: formats.glb(item.path),
    "rig_readable": lambda item: studio_operations.valid_result(studio_operations.RIG, item.path, item.path.name),
}
AVAILABLE = frozenset(VALIDATORS) | {"validation_report", "morph_compatible"}


def read_report(path):
    report = read_json(path)
    if not isinstance(report, dict) or type(report.get("version")) is not int or report["version"] != 1 or (
        not isinstance(report.get("validator"), str)
    ):
        raise ArtifactError("invalid validation report header")
    findings, metrics = report.get("findings"), report.get("metrics")
    if not isinstance(findings, list) or not isinstance(metrics, dict) or any(
        not isinstance(item, dict) or item.get("severity") not in ("error", "warning") or
        not all(isinstance(item.get(key), str) for key in ("code", "subject", "message"))
        for item in findings
    ) or report.get("passed") is not all(item["severity"] != "error" for item in findings) or not json_value(report):
        raise ArtifactError("invalid validation report findings")
    return report


def receipts(names: tuple[str, ...], inputs: dict[str, File], outputs: dict[str, File], *, morph=None) -> list[dict]:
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
        metrics = {}
        if name == "validation_report":
            report = read_report(outputs["main"].path)
            findings, metrics = report["findings"], report["metrics"]
        elif name == "morph_compatible":
            if morph is None:
                raise BlockedError("morph_compatible requires local Blender")
            if "main" not in inputs or "main" not in outputs:
                raise ArtifactError("morph_compatible requires a main base input and main candidate output")
            report, dependencies = morph(inputs["main"], outputs["main"])
            descriptor["dependencies"] = dependencies
            findings, metrics = report["findings"], report["metrics"]
        else:
            for port, item in sorted(outputs.items()):
                if not VALIDATORS[name](item):
                    message = f"output {port} is empty" if name == "file_nonempty" else f"output {port} format is invalid"
                    code = "empty" if name == "file_nonempty" else "invalid_output"
                    findings.append({"code": code, "severity": "error", "subject": port, "message": message})
        reports.append({
            **descriptor, "fingerprint": fingerprint(descriptor),
            "passed": all(item["severity"] != "error" for item in findings), "findings": findings,
            **({"metrics": metrics} if metrics else {}),
        })
    return reports


class FailedChecks(ArtifactError):
    def __init__(self, failures, reports):
        super().__init__("; ".join(failures))
        self.reports = reports


def require_pass(reports: list[dict]) -> None:
    failures = [
        f"{report['validator']}: {finding['message']}"
        for report in reports for finding in report["findings"]
        if finding["severity"] == "error"
    ]
    if failures:
        raise FailedChecks(failures, reports)
