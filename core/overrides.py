"""Working copies, base conflicts, and reviewed fixture reconciliation."""

from difflib import SequenceMatcher
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field, ValidationError

from core import checks
from core.config import ConfigError, Model, Node, confined, load_yaml
from core.state import actor, apply_updates, lock_path, prepare_updates, read_lock, timestamp
from core.store import (
    ArtifactError, BlockedError, Descriptor, File, Output, Result, Store,
    hash_file, read_json, verified_copy, write_json,
)


class Manual(Model):
    version: Literal[1] = 1
    base: dict[str, str] = Field(default_factory=dict)
    description: str | None = None


def output_hashes(result: Result) -> dict[str, str]:
    return {f"generated/{item.filename}": item.sha256 for item in result.outputs.values()}


def candidate_entry(
    node: Node, result: Result, reports: list[dict], *, forced: bool = False,
) -> dict:
    return {
        "step": node.key.step, "candidate": result.result_id, "fingerprint": result.fingerprint,
        "outputs": output_hashes(result), "checks": reports,
        **({"forced": True} if forced else {}),
    }


def files_for_result(store: Store, result: Result) -> dict[str, File]:
    return {
        port: File(store.output_path(item), item.sha256, item.size)
        for port, item in result.outputs.items()
    }


class Overrides:
    def __init__(self, store: Store, *, receipts=checks.receipts):
        self.store = store
        self.receipts = receipts

    @staticmethod
    def path(node: Node, relative: str) -> Path:
        root = node.directory.resolve()
        path = confined(node.directory, f"{node.key.step}/manual/{relative}")
        if path.resolve() != root / node.key.step / "manual" / relative:
            raise ConfigError(f"{path}: manual paths cannot traverse links")
        return path

    def metadata(self, node: Node) -> Manual:
        path = self.path(node, "manual.yaml")
        if not path.exists():
            return Manual()
        try:
            raw = load_yaml(path)
            if "version" not in raw:
                raise ConfigError(f"{path}: missing manual metadata version")
            manual = Manual.model_validate(raw)
        except ValidationError as error:
            raise ConfigError(f"{path}: {error}") from error
        if len({name.casefold() for name in manual.base}) != len(manual.base):
            raise ConfigError(f"{path}: case-insensitive working copy paths collide")
        for filename, digest in manual.base.items():
            copy = self.path(node, filename)
            if filename.casefold() == "manual.yaml":
                raise ConfigError(f"{path}: manual.yaml is reserved for metadata")
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ConfigError(f"{path}: invalid base hash for {filename}")
            if not copy.exists():
                raise BlockedError(f"{copy}: working copy is missing")
        return manual

    def base_file(self, digest: str) -> File:
        path = self.store.object_path(digest, persistent=True)
        try:
            original = File.read(path)
        except FileNotFoundError as error:
            raise BlockedError(f"restore manual base {digest}") from error
        if original.digest != digest:
            raise ArtifactError(f"{path}: manual base hash mismatch")
        return original

    def scan(self, node: Node, filenames: dict[str, str], outputs: dict[str, File]) -> tuple[dict, list[dict]]:
        manual = self.metadata(node)
        effective = outputs.copy()
        by_filename = {name: port for port, name in filenames.items()}
        conflicts = []
        for filename, base in sorted(manual.base.items()):
            edit = File.read(self.path(node, filename))
            if edit.digest == base:
                continue
            original = self.base_file(base)
            port = by_filename.get(filename)
            replacement = outputs.get(port)
            if replacement is not None and replacement.digest == base:
                effective[port] = edit
            else:
                conflicts.append({
                    "asset": node.key.asset, "step": node.key.step, "file": filename,
                    "old_base": original, "edit": edit, "new_base": replacement,
                })
        return effective, conflicts

    def journal(self, node: Node) -> Path:
        return confined(
            self.store.paths.cache_root, f"jobs/manual/{node.key.asset}/{node.key.step}.json"
        )

    def resume(self, node: Node) -> None:
        journal = self.journal(node)
        if not journal.exists():
            return
        data = read_json(journal)
        lock = read_lock(node)
        if data["version"] != 1 or lock["steps"].get(node.key.step) != data["selection"]:
            raise BlockedError(f"{journal}: selected base changed during a manual operation")
        apply_updates(lock, data["updates"], journal)
        metadata_path = self.path(node, "manual.yaml")
        current = load_yaml(metadata_path) if metadata_path.exists() else Manual().model_dump(exclude_none=True)
        if current not in (data["before"], data["after"]):
            raise BlockedError(f"{metadata_path}: metadata changed during a manual operation")
        copies = []
        for name, copy in data["files"].items():
            path = self.path(node, name)
            digest = hash_file(path)[0] if path.exists() else None
            before, after = copy["before"], copy["after"]
            if digest not in (before, after):
                raise BlockedError(f"{path}: working copy changed during a manual operation")
            if digest != after:
                copies.append((path, self.base_file(after) if after is not None else None))
        for path, replacement in copies:
            if replacement is None:
                path.unlink()
            else:
                verified_copy(replacement.path, path, (replacement.digest, replacement.size))
        if data["after"]["base"] or "description" in data["after"]:
            write_json(metadata_path, data["after"])
        else:
            metadata_path.unlink(missing_ok=True)
        if data["updates"]:
            write_json(lock_path(node), lock)
        journal.unlink()

    def change(
        self, node: Node, before: Manual, after: Manual,
        files: dict[str, tuple[File | None, File | None]], **updates,
    ) -> None:
        lock = read_lock(node)
        journal = self.journal(node)
        records = {}
        for filename, (original, replacement) in files.items():
            for item in (original, replacement):
                if item is not None:
                    self.store.persist_file(item.path, item.output(filename))
            records[filename] = {
                "before": original.digest if original else None,
                "after": replacement.digest if replacement else None,
            }
        previous = load_yaml(self.path(node, "manual.yaml")) if self.path(node, "manual.yaml").exists() else (
            before.model_dump(exclude_none=True)
        )
        write_json(journal, {
            "version": 1, "selection": lock["steps"].get(node.key.step),
            "before": previous, "after": after.model_dump(exclude_none=True),
            "files": records, "updates": prepare_updates(lock, **updates),
        })
        self.resume(node)

    def edit(self, node: Node, result: Result, filenames: list[str]) -> list[Path]:
        manual = self.metadata(node)
        by_name = {item.filename: item for item in result.outputs.values()}
        chosen = filenames or list(by_name)
        new_bases = manual.base.copy()
        changes = {}
        for name in chosen:
            if name not in by_name:
                raise ConfigError(f"{node.key}: unknown generated file {name}")
            output = by_name[name]
            path = self.path(node, name)
            base = manual.base.get(name)
            existing = File.read(path) if path.exists() else None
            if existing and base is None:
                raise BlockedError(f"{path}: working copy has no recorded base")
            if existing and existing.digest != base and base != output.sha256:
                raise BlockedError(f"{path}: resolve the existing override conflict")
            if existing and base == output.sha256:
                continue
            replacement = File(self.store.output_path(output), output.sha256, output.size)
            changes[name] = (existing, replacement)
            new_bases[name] = output.sha256
        if changes:
            self.change(node, manual, manual.model_copy(update={"base": new_bases}), changes)
        return [self.path(node, name) for name in chosen]

    def contexts(self, node: Node, result: Result, filename: str | None, *, conflict: bool) -> list[dict]:
        manual = self.metadata(node)
        outputs = files_for_result(self.store, result)
        filenames = {port: item.filename for port, item in result.outputs.items()}
        if conflict:
            _, choices = self.scan(node, filenames, outputs)
        else:
            by_filename = {name: outputs[port] for port, name in filenames.items()}
            choices = [
                {
                    "asset": node.key.asset, "step": node.key.step, "file": name,
                    "old_base": self.base_file(base), "edit": File.read(self.path(node, name)),
                    "new_base": by_filename.get(name),
                }
                for name, base in manual.base.items()
            ]
            if any(
                choice["edit"].digest != choice["old_base"].digest
                and (choice["new_base"] is None or choice["new_base"].digest != choice["old_base"].digest)
                for choice in choices if filename is None or filename == choice["file"]
            ):
                raise BlockedError("use resolve --discard for a base conflict")
        if filename is not None:
            choices = [choice for choice in choices if choice["file"] == filename]
        return choices

    def context(self, node: Node, result: Result, filename: str | None, *, conflict: bool) -> dict:
        choices = self.contexts(node, result, filename, conflict=conflict)
        if len(choices) != 1:
            raise ConfigError("select one working copy with --file" if choices else "no matching working copy")
        return choices[0]

    def resolve(self, node: Node, context: dict, strategy: str, replacement: File | None = None, **updates) -> None:
        name = context["file"]
        old, edit, new = (context[key] for key in ("old_base", "edit", "new_base"))
        if new is None and strategy != "discard":
            raise BlockedError("the new selection does not provide this output")
        if strategy == "keep":
            replacement = edit
        elif strategy == "replace":
            replacement = new
        manual = self.metadata(node)
        bases = manual.base.copy()
        if replacement is None:
            bases.pop(name)
        else:
            self.store.persist_file(new.path, new.output(name))
            bases[name] = new.digest
        lock = read_lock(node)
        resolution = {
            "step": node.key.step, "file": name, "strategy": strategy,
            "old_base": old.digest, "new_base": new.digest if new else None,
            "edit_before": edit.digest, "edit_after": replacement.digest if replacement else None,
            "actor": actor(), "at": timestamp(),
        }
        self.change(
            node, manual, manual.model_copy(update={"base": bases}), {name: (edit, replacement)},
            resolutions=lock.get("resolutions", []) + [resolution], **updates,
        )

    def revert(self, node: Node, contexts: list[dict]) -> None:
        if not contexts:
            raise ConfigError("no matching working copies")
        manual = self.metadata(node)
        lock = read_lock(node)
        files = {item["file"]: (item["edit"], None) for item in contexts}
        bases = {filename: digest for filename, digest in manual.base.items() if filename not in files}
        decisions = [
            {
                "step": node.key.step, "file": item["file"], "strategy": "revert",
                "old_base": item["old_base"].digest,
                "new_base": item["new_base"].digest if item["new_base"] else None,
                "edit_before": item["edit"].digest, "edit_after": None,
                "actor": actor(), "at": timestamp(),
            }
            for item in contexts
        ]
        self.change(
            node, manual, manual.model_copy(update={"base": bases}), files,
            resolutions=lock.get("resolutions", []) + decisions,
        )

    def propose(
        self, node: Node, context: dict, instructions: str, inputs: dict[str, File],
        candidate_outputs: dict[str, File], filenames: dict[str, str],
    ) -> dict:
        old, edit, new = (context[key] for key in ("old_base", "edit", "new_base"))
        if new is None:
            raise BlockedError("the new selection does not provide this output")
        name = context["file"]
        port = next(port for port, filename in filenames.items() if filename == name)
        descriptor = Descriptor(
            version=1, processor="fixture.reapply", revision="1",
            settings={"file": name, "instructions": instructions},
            inputs={"old_base": old.digest, "edit": edit.digest, "new_base": new.digest},
            outputs={"main": name},
        )
        data = []
        for item in (old, edit, new):
            content = item.path.read_bytes()
            if (sha256(content).hexdigest(), len(content)) != (item.digest, item.size):
                raise BlockedError(f"{item.path}: changed during reapplication")
            data.append(content)
        try:
            proposal = reapply_bytes(*data)
        except UnicodeDecodeError as error:
            raise BlockedError("fixture reapplication requires UTF-8 text files") from error
        scratch = confined(self.store.paths.cache_root, "tmp")
        scratch.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=scratch) as temporary:
            path = Path(temporary) / "proposal"
            path.write_bytes(proposal)
            effective = candidate_outputs | {port: File.read(path)}
            reports = self.receipts(node.checks, inputs, effective)
            _, result = self.store.record(
                node.key, descriptor, {"main": path}, kind="reconciliation", persistent=True
            )
        return {
            **candidate_entry(node, result, reports), "purpose": "reapply", "file": name,
            "base_candidate": read_lock(node)["steps"][node.key.step]["candidate"],
        }


def reapply_bytes(old: bytes, edit: bytes, new: bytes) -> bytes:
    """Apply non-overlapping text edits using the three fixture versions."""
    old_lines = old.decode("utf-8").splitlines(keepends=True)
    edit_lines = edit.decode("utf-8").splitlines(keepends=True)
    new_lines = new.decode("utf-8").splitlines(keepends=True)
    user_changes = [
        (start, end, edit_lines[first:last])
        for operation, start, end, first, last in SequenceMatcher(None, old_lines, edit_lines).get_opcodes()
        if operation != "equal"
    ]
    upstream_changes = [
        (start, end, new_lines[first:last])
        for operation, start, end, first, last in SequenceMatcher(None, old_lines, new_lines).get_opcodes()
        if operation != "equal"
    ]
    combined = upstream_changes.copy()
    for start, end, lines in user_changes:
        if (start, end, lines) in combined:
            continue
        if any(
            max(start, left) < min(end, right)
            or (start == end and left <= start < right)
            or (left == right and start <= left < end)
            for left, right, _ in combined
        ):
            raise BlockedError("fixture reapplication needs non-overlapping UTF-8 line edits")
        combined.append((start, end, lines))
    merged = old_lines.copy()
    for start, end, lines in sorted(combined, reverse=True):
        merged[start:end] = lines
    return "".join(merged).encode("utf-8")


def conflict_report(context: dict) -> dict:
    return {
        **{key: context[key] for key in ("asset", "step", "file")},
        **{
            key: {"path": str(item.path), "sha256": item.digest} if item else None
            for key, item in context.items() if key in ("old_base", "edit", "new_base")
        },
    }
