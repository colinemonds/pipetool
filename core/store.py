"""Canonical fingerprints, immutable local objects, and a derived SQLite lookup."""

from contextlib import contextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import NamedTemporaryFile
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, ValidationError

from core.config import ConfigError, Key, Model, asset_id, confined, identifier, relative_parts
from core.paths import WorkspacePaths


class ArtifactError(ValueError):
    """Stored bytes fail integrity verification."""


class RestoreRequired(ArtifactError):
    """A persistent result must be restored before it can be used."""


class BlockedError(ValueError):
    """Work needs an operator decision or a prerequisite."""


def canonical(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def fingerprint(descriptor: dict) -> str:
    return sha256(canonical(descriptor)).hexdigest()


def hash_file(path: Path) -> tuple[str, int]:
    digest = sha256()
    size = 0
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            if size == 0 and chunk.startswith(b"version https://git-lfs.github.com/spec/v1"):
                raise ArtifactError(f"{path}: unresolved Git LFS pointer")
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError) as error:
        raise ArtifactError(f"{path}: {error}") from error


@contextmanager
def atomic_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        yield temporary
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, data) -> None:
    with atomic_file(path) as temporary:
        temporary.write_bytes(canonical(data) + b"\n")


def verified_copy(source: Path, destination: Path, expected: tuple[str, int]) -> None:
    with atomic_file(destination) as temporary:
        shutil.copyfile(source, temporary)
        if hash_file(temporary) != expected:
            raise ArtifactError(f"{source}: changed while copying")


class Output(Model):
    filename: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(ge=0)

    @property
    def integrity(self) -> tuple[str, int]:
        return self.sha256, self.size


@dataclass(frozen=True)
class File:
    path: Path
    digest: str
    size: int

    @classmethod
    def read(cls, path: Path):
        digest, size = hash_file(path)
        return cls(path, digest, size)

    def output(self, filename: str) -> Output:
        return Output(filename=filename, sha256=self.digest, size=self.size)


class Origin(Model):
    asset: str
    step: str


class Descriptor(Model):
    version: Literal[1]
    processor: str
    revision: str
    settings: dict
    inputs: dict[str, str]
    outputs: dict[str, str]
    dependencies: dict[str, str] = Field(default_factory=dict)
    tools: dict[str, str] = Field(default_factory=dict)


class Result(Model):
    version: Literal[1]
    result_id: str
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    descriptor: Descriptor
    created_at: str
    kind: str
    origin: Origin
    outputs: dict[str, Output]
    provider: str | None = None
    task_id: str | None = None
    usage: dict | None = None
    provider_refs: dict[str, str] | None = None
    provenance: dict[str, str] | None = None


SCHEMA = """
CREATE TABLE objects (
  hash TEXT PRIMARY KEY CHECK(length(hash)=64),
  size INTEGER NOT NULL CHECK(size>=0),
  storage TEXT NOT NULL CHECK(storage IN ('persistent','local'))
);
CREATE TABLE results (
  id TEXT PRIMARY KEY,
  fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
  manifest TEXT NOT NULL UNIQUE,
  processor TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX lookup ON results(fingerprint, created_at, id);
CREATE TABLE outputs (
  result_id TEXT NOT NULL REFERENCES results(id) ON DELETE CASCADE,
  port TEXT NOT NULL,
  filename TEXT NOT NULL,
  hash TEXT NOT NULL REFERENCES objects(hash),
  PRIMARY KEY(result_id, port)
);
CREATE INDEX consumers_of_object ON outputs(hash);
CREATE TABLE selections (
  asset TEXT NOT NULL,
  step TEXT NOT NULL,
  result_id TEXT NOT NULL REFERENCES results(id),
  lock_hash TEXT NOT NULL,
  PRIMARY KEY(asset, step)
);
PRAGMA user_version = 1;
"""


class Store:
    def __init__(self, paths: WorkspacePaths):
        self.paths = paths
        self.local_records = paths.cache_root / "artifacts" / "records"
        self.persistent_records = paths.data_root / "records"

    def record_paths(self, fp: str | None = None) -> list[Path]:
        pattern = f"{fp[:2]}/{fp}/*.json" if fp else "*/*/*.json"
        return [
            path for root in (self.persistent_records, self.local_records)
            for path in sorted(root.glob(pattern))
        ]

    def object_path(self, digest: str, *, persistent: bool = False) -> Path:
        root = self.paths.data_root if persistent else self.paths.cache_root
        return confined(root, f"artifacts/{digest[:2]}/{digest}")

    def output_path(self, output: Output, *, persistent_only: bool = False) -> Path:
        for persistent in (True,) if persistent_only else (True, False):
            path = self.object_path(output.sha256, persistent=persistent)
            try:
                integrity = hash_file(path)
            except FileNotFoundError:
                continue
            if integrity != output.integrity:
                raise ArtifactError(f"{path}: artifact hash or size mismatch")
            return path
        raise FileNotFoundError(f"missing artifact {output.sha256}")

    def verify(self, path: Path) -> Result:
        try:
            persistent = path.is_relative_to(self.persistent_records)
            root = self.persistent_records if persistent else self.local_records
            confined(root.parent, path.relative_to(root.parent).as_posix())
            result = Result.model_validate(read_json(path))
            fp = result.fingerprint
            descriptor = result.descriptor
            if (
                str(UUID(result.result_id)) != result.result_id
                or path.relative_to(root).as_posix() != f"{fp[:2]}/{fp}/{result.result_id}.json"
                or fingerprint(descriptor.model_dump()) != fp
            ):
                raise ArtifactError("manifest identity or descriptor hash mismatch")
            asset_id(result.origin.asset)
            identifier(result.origin.step)
            if "main" not in result.outputs or descriptor.outputs != {
                port: output.filename for port, output in result.outputs.items()
            }:
                raise ArtifactError("manifest output contract mismatch")
            for port, output in result.outputs.items():
                identifier(port)
                relative_parts(output.filename)
                try:
                    self.output_path(output, persistent_only=persistent)
                except FileNotFoundError as error:
                    if persistent:
                        raise RestoreRequired(f"{path}: restore persistent artifact {output.sha256}") from error
                    raise
            return result
        except RestoreRequired:
            raise
        except (ValueError, ValidationError) as error:
            raise ArtifactError(f"{path}: {error}") from error

    def find(self, fp: str, connection: sqlite3.Connection | None = None) -> list[Result]:
        files = self.record_paths(fp)
        if connection is not None:
            current_files = {path.relative_to(self.paths.repo_root).as_posix(): path for path in files}
            indexed = self.indexed(connection, fp)
            for filename in indexed:
                if filename not in current_files:
                    connection.execute("DELETE FROM selections WHERE result_id IN "
                                       "(SELECT id FROM results WHERE manifest = ?)", (filename,))
                    connection.execute("DELETE FROM results WHERE manifest = ?", (filename,))
            files = [current_files[name] for name in indexed if name in current_files]
            files.extend(path for name, path in current_files.items() if name not in indexed)
        results = {}
        for path in files:
            try:
                result = self.verify(path)
            except FileNotFoundError:
                continue
            if connection is not None:
                self.index_result(connection, path, result)
            if results.get(result.result_id, result) != result:
                raise ArtifactError(f"{path}: conflicting manifest for {result.result_id}")
            results[result.result_id] = result
        return sorted(results.values(), key=lambda result: (result.created_at, result.result_id))

    def get(self, fp: str, result_id: str) -> tuple[Path, Result] | None:
        try:
            valid_id = str(UUID(result_id)) == result_id
        except (ValueError, AttributeError, TypeError):
            valid_id = False
        if (
            not valid_id or not isinstance(fp, str) or len(fp) != 64
            or any(char not in "0123456789abcdef" for char in fp)
        ):
            raise ConfigError("invalid result UUID or fingerprint in asset lock")
        relative = f"{fp[:2]}/{fp}/{result_id}.json"
        for root in (self.persistent_records, self.local_records):
            path = confined(root.parent, f"{root.name}/{relative}")
            try:
                return path, self.verify(path)
            except FileNotFoundError:
                continue
        return None

    def record(
        self, key: Key, descriptor: Descriptor, staged: dict[str, Path], *,
        kind: str = "deterministic", persistent: bool = False,
        result_id: str | None = None, provider: str | None = None, task_id: str | None = None,
        usage: dict | None = None, provider_refs: dict[str, str] | None = None,
        provenance: dict[str, str] | None = None,
    ) -> tuple[Path, Result]:
        fp = fingerprint(descriptor.model_dump())
        outputs = {
            port: Output(filename=descriptor.outputs[port], sha256=digest, size=size)
            for port, path in staged.items()
            for digest, size in (hash_file(path),)
        }
        for port, output in outputs.items():
            try:
                self.output_path(output, persistent_only=persistent)
            except FileNotFoundError:
                verified_copy(
                    staged[port], self.object_path(output.sha256, persistent=persistent),
                    output.integrity,
                )
        result = Result(
            version=1, result_id=result_id or str(uuid4()), fingerprint=fp, descriptor=descriptor,
            created_at=datetime.now(timezone.utc).isoformat(), kind=kind,
            origin=Origin(asset=key.asset, step=key.step), outputs=outputs,
            provider=provider, task_id=task_id, usage=usage, provider_refs=provider_refs,
            provenance=provenance,
        )
        path = self.manifest_path(result, persistent=persistent)
        write_json(path, result.model_dump(exclude_none=True))
        return path, result

    def manifest_path(self, result: Result, *, persistent: bool) -> Path:
        fp = result.fingerprint
        root = self.paths.data_root if persistent else self.paths.cache_root
        label = "records" if persistent else "artifacts/records"
        return confined(root, f"{label}/{fp[:2]}/{fp}/{result.result_id}.json")

    def persist_file(self, source: Path, output: Output) -> Path:
        path = self.object_path(output.sha256, persistent=True)
        try:
            return self.output_path(output, persistent_only=True)
        except FileNotFoundError:
            verified_copy(source, path, output.integrity)
            return path

    def persist_result(self, result: Result) -> None:
        for output in result.outputs.values():
            self.persist_file(self.output_path(output), output)
        path = self.manifest_path(result, persistent=True)
        if path.exists():
            if self.verify(path) != result:
                raise ArtifactError(f"{path}: conflicting persistent result")
        else:
            write_json(path, result.model_dump(exclude_none=True))

    @staticmethod
    def connect(path: Path) -> sqlite3.Connection:
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @staticmethod
    def indexed(connection: sqlite3.Connection, fp: str) -> list[str]:
        rows = connection.execute(
            "SELECT manifest FROM results WHERE fingerprint = ? ORDER BY created_at, id", (fp,)
        )
        return [row[0] for row in rows]

    def index_result(self, connection: sqlite3.Connection, path: Path, result: Result) -> None:
        location = path.relative_to(self.paths.repo_root).as_posix()
        existing = connection.execute(
            "SELECT manifest FROM results WHERE id = ?", (result.result_id,)
        ).fetchone()
        if existing and existing[0] != location:
            old_path = confined(self.paths.repo_root, existing[0])
            if old_path.exists() and self.verify(old_path) != result:
                raise ArtifactError(f"{path}: conflicting manifest for {result.result_id}")
            if old_path.exists() and old_path.is_relative_to(self.persistent_records):
                location = existing[0]
        connection.execute(
            "INSERT INTO results VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "fingerprint=excluded.fingerprint, manifest=excluded.manifest, "
            "processor=excluded.processor, created_at=excluded.created_at "
            "WHERE manifest != excluded.manifest",
            (result.result_id, result.fingerprint, location, result.descriptor.processor, result.created_at),
        )
        for port, output in result.outputs.items():
            storage = "persistent" if self.object_path(output.sha256, persistent=True).exists() else "local"
            connection.execute(
                "INSERT INTO objects VALUES (?, ?, ?) ON CONFLICT(hash) DO UPDATE SET "
                "size=excluded.size, storage=excluded.storage WHERE storage != excluded.storage",
                (output.sha256, output.size, storage),
            )
            connection.execute(
                "INSERT INTO outputs VALUES (?, ?, ?, ?) ON CONFLICT(result_id, port) DO NOTHING",
                (result.result_id, port, output.filename, output.sha256),
            )

    @staticmethod
    def index_selections(connection: sqlite3.Connection, path: Path, asset: str) -> None:
        try:
            data = read_json(path)
        except FileNotFoundError:
            return
        if not isinstance(data, dict) or data.get("asset") != asset or not isinstance(data.get("steps"), dict):
            return
        digest, _ = hash_file(path)
        connection.execute("DELETE FROM selections WHERE asset = ? AND lock_hash != ?", (asset, digest))
        for step, selection in data["steps"].items():
            candidate = selection.get("candidate") if isinstance(selection, dict) else None
            if isinstance(candidate, str):
                connection.execute(
                    "INSERT INTO selections SELECT ?, ?, id, ? FROM results "
                    "WHERE id = ? AND fingerprint = ? ON CONFLICT(asset, step) DO NOTHING",
                    (asset, step, digest, candidate, str(selection.get("fingerprint"))),
                )

    def rebuild(self) -> tuple[int, list[str]]:
        issues = []
        ids = set()
        with atomic_file(self.paths.database) as temporary:
            with closing(self.connect(temporary)) as connection, connection:
                connection.executescript(SCHEMA)
                for path in self.record_paths():
                    try:
                        result = self.verify(path)
                        self.index_result(connection, path, result)
                    except (ArtifactError, ConfigError, OSError) as error:
                        issues.append(f"{path}: {error}")
                    else:
                        ids.add(result.result_id)
                for path in sorted(self.paths.assets_root.rglob("asset.lock.json")):
                    try:
                        asset = asset_id(path.parent.relative_to(self.paths.assets_root).as_posix())
                        confined(self.paths.data_root, path.relative_to(self.paths.data_root).as_posix())
                        self.index_selections(connection, path, asset)
                    except (ArtifactError, ConfigError, OSError) as error:
                        issues.append(f"{path}: {error}")
        return len(ids), issues

    def ensure_index(self) -> None:
        path = self.paths.database
        if path.exists():
            try:
                with closing(self.connect(path)) as connection:
                    if (
                        connection.execute("PRAGMA user_version").fetchone() == (1,)
                        and connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
                    ):
                        for table in ("objects", "results", "outputs", "selections"):
                            connection.execute(f"SELECT * FROM {table} LIMIT 0")
                        return
            except sqlite3.DatabaseError:
                pass
        self.rebuild()
