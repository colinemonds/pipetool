"""Deterministic reports shared by Python and Blender's bundled Python."""

import json
from pathlib import Path


class Report:
    def __init__(self, validator):
        self.validator = validator
        self.findings = []
        self.metrics = {}

    def error(self, code, subject, message):
        self.findings.append({"code": code, "severity": "error", "subject": subject, "message": message})

    def write(self, path):
        Path(path).write_text(json.dumps({
            "version": 1,
            "validator": self.validator,
            "passed": not self.findings,
            "findings": self.findings,
            "metrics": self.metrics,
        }, sort_keys=True, indent=2, allow_nan=False) + "\n", encoding="utf-8")
