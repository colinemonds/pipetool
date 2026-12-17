"""Read the file formats used at provider boundaries."""

import gzip
import json
from pathlib import Path
import struct
import zlib


def png(path: Path) -> bool:
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    has_data = False
    first = True
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data):
            return False
        chunk = data[offset + 8:end]
        if zlib.crc32(data[offset + 4:end]) != struct.unpack_from(">I", data, end)[0]:
            return False
        if first:
            if kind != b"IHDR" or size != 13 or not all(struct.unpack_from(">II", chunk)):
                return False
            first = False
        if kind == b"IDAT" and size:
            has_data = True
        if kind == b"IEND":
            return size == 0 and end + 4 == len(data) and has_data
        offset = end + 4
    return False


def jpeg(path: Path) -> bool:
    if path.stat().st_size < 5:
        return False
    with path.open("rb") as stream:
        if stream.read(3) != b"\xff\xd8\xff":
            return False
        stream.seek(-2, 2)
        return stream.read(2) == b"\xff\xd9"


def glb(path: Path) -> bool:
    with path.open("rb") as stream:
        header = stream.read(20)
        if len(header) != 20:
            return False
        magic, version, total, length, kind = struct.unpack("<4sIII4s", header)
        if (
            magic != b"glTF" or version != 2 or total != path.stat().st_size
            or kind != b"JSON" or length > min(total - 20, 32 * 1024 * 1024) or length % 4
        ):
            return False
        try:
            document = json.loads(stream.read(length))
        except (UnicodeError, ValueError):
            return False
        if not isinstance(document, dict) or not isinstance(document.get("asset"), dict):
            return False
        if document["asset"].get("version") != "2.0" or not document.get("meshes"):
            return False
        binary = stream.read(8)
        if len(binary) != 8:
            return False
        size, kind = struct.unpack("<I4s", binary)
        return kind == b"BIN\0" and size % 4 == 0 and size + stream.tell() == total


def blend(path: Path) -> bool:
    with path.open("rb") as stream:
        header = stream.read(16)
    if header.startswith(b"\x1f\x8b"):
        try:
            with gzip.open(path, "rb") as stream:
                header = stream.read(16)
        except (OSError, EOFError):
            return False
    return header.startswith(b"BLENDER") and len(header) >= 12 and len(header) < path.stat().st_size


def valid_output(path: Path, filename: str) -> bool:
    verifier = {".png": png, ".glb": glb, ".blend": blend}.get(Path(filename).suffix.lower())
    return bool(verifier and verifier(path))
