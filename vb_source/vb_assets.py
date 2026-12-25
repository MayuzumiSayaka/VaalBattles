"""Unified loader for disk assets and `vaalbattles.pak` (VAALPAK1) binary archives."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import threading
import zlib

from PIL import Image

ASSET_URI_PREFIX = "asset://"
PAK_FILENAME = "vaalbattles.pak"
PAK_MAGIC = b"VAALPAK1"
_PAK_HEADER_STRUCT = struct.Struct("<8sQI")

_PACK_LOCK = threading.Lock()
_PACK_LOADED = False
_PACK_MANIFEST: dict[str, str] = {}
_PACK_DIRS: dict[str, tuple[str, ...]] = {}
_PAK_PATH = ""
_PAK_INDEX: dict[str, tuple[int, int]] = {}
_PAK_FILE = None
_PAK_READ_LOCK = threading.Lock()


def _normalize_rel(rel_path: str | os.PathLike) -> str:
    text = str(rel_path).replace("\\", "/")
    if text.startswith(ASSET_URI_PREFIX):
        text = text[len(ASSET_URI_PREFIX):]
    parts = [p for p in text.split("/") if p and p != "."]
    return "/".join(parts)


def is_asset_uri(value) -> bool:
    return isinstance(value, str) and value.startswith(ASSET_URI_PREFIX)


def asset_uri(rel_path: str | os.PathLike) -> str:
    return ASSET_URI_PREFIX + _normalize_rel(rel_path)


def _candidate_pak_paths() -> list[str]:
    candidates: list[str] = []
    env_pak = os.environ.get("VAALBATTLES_ASSET_PAK", "").strip()
    if env_pak:
        candidates.append(env_pak)
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(os.path.dirname(sys.executable), PAK_FILENAME))
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(os.path.join(meipass, PAK_FILENAME))
    mod_file = globals().get("__file__")
    if mod_file:
        base = os.path.dirname(os.path.abspath(mod_file))
        while base and not os.path.isdir(base):
            parent = os.path.dirname(base)
            if parent == base:
                break
            base = parent
        if base:
            if os.path.basename(base) == "vb_source" and os.path.isfile(os.path.join(base, "vb_battles.py")):
                base = os.path.dirname(base)
            candidates.append(os.path.join(base, PAK_FILENAME))
    candidates.append(os.path.join(os.getcwd(), PAK_FILENAME))
    return list(dict.fromkeys(candidates))


def _load_pak_file(pak_path: str) -> bool:
    global _PAK_PATH, _PAK_INDEX, _PAK_FILE, _PACK_DIRS, _PACK_MANIFEST
    try:
        fh = open(pak_path, "rb")
        header = fh.read(_PAK_HEADER_STRUCT.size)
        if len(header) != _PAK_HEADER_STRUCT.size:
            fh.close()
            return False
        magic, index_offset, index_len = _PAK_HEADER_STRUCT.unpack(header)
        if magic != PAK_MAGIC or index_len <= 0:
            fh.close()
            return False
        fh.seek(index_offset)
        raw_index = zlib.decompress(fh.read(index_len))
        parsed = json.loads(raw_index.decode("utf-8"))
        entries = parsed.get("entries")
        dirs = parsed.get("dirs")
        if not isinstance(entries, dict) or not isinstance(dirs, dict):
            fh.close()
            return False
        _PAK_PATH = pak_path
        _PAK_INDEX = {str(k): (int(v[0]), int(v[1])) for k, v in entries.items()}
        _PACK_MANIFEST = {str(k): "__pak__" for k in _PAK_INDEX}
        _PACK_DIRS = {str(k): tuple(v) for k, v in dirs.items()}
        _PAK_FILE = fh
        return bool(_PAK_INDEX)
    except (OSError, ValueError, zlib.error, KeyError, TypeError):
        return False


def build_asset_pak(entries: list[tuple[str, Path]], target_pak: Path) -> tuple[int, int, str]:
    """Write a VAALPAK1 binary asset archive and return (count, raw_bytes, sha256_hex)."""
    target_pak.parent.mkdir(parents=True, exist_ok=True)
    tmp_pak = target_pak.with_suffix(".pak.tmp")
    index_entries: dict[str, list[int]] = {}
    dir_entries: dict[str, set[str]] = {}
    total_asset_bytes = 0

    with open(tmp_pak, "wb") as out:
        out.write(b"\x00" * _PAK_HEADER_STRUCT.size)
        for rel, src_path in sorted(entries, key=lambda pair: pair[0].casefold()):
            rel_norm = _normalize_rel(rel)
            raw = Path(src_path).read_bytes()
            offset = out.tell()
            out.write(raw)
            length = len(raw)
            total_asset_bytes += length
            index_entries[rel_norm] = [offset, length]
            parent, _, leaf = rel_norm.rpartition("/")
            dir_entries.setdefault(parent, set()).add(leaf)

        index_offset = out.tell()
        dir_index = {
            folder: sorted(names, key=str.casefold)
            for folder, names in sorted(dir_entries.items())
        }
        compressed_index = zlib.compress(
            json.dumps({"entries": index_entries, "dirs": dir_index}, separators=(",", ":")).encode("utf-8"),
            level=6,
        )
        out.write(compressed_index)
        out.seek(0)
        out.write(_PAK_HEADER_STRUCT.pack(PAK_MAGIC, index_offset, len(compressed_index)))

    os.replace(tmp_pak, target_pak)
    digest = hashlib.sha256()
    with open(target_pak, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return len(index_entries), total_asset_bytes, digest.hexdigest()


def _ensure_pack_loaded() -> bool:
    global _PACK_LOADED
    if _PACK_LOADED:
        return bool(_PACK_MANIFEST)
    with _PACK_LOCK:
        if _PACK_LOADED:
            return bool(_PACK_MANIFEST)
        for pak_path in _candidate_pak_paths():
            if os.path.isfile(pak_path) and _load_pak_file(pak_path):
                break
        _PACK_LOADED = True
        return bool(_PACK_MANIFEST)


def has_packed_assets() -> bool:
    return _ensure_pack_loaded()


def has_packed_asset(rel_path: str | os.PathLike) -> bool:
    if not _ensure_pack_loaded():
        return False
    return _normalize_rel(rel_path) in _PACK_MANIFEST


def list_packed_dir(rel_dir: str | os.PathLike) -> tuple[str, ...]:
    if not _ensure_pack_loaded():
        return ()
    return tuple(_PACK_DIRS.get(_normalize_rel(rel_dir), ()))


def read_asset_bytes(path_or_uri: str | os.PathLike) -> bytes:
    if is_asset_uri(path_or_uri):
        rel = _normalize_rel(path_or_uri)
        if not _ensure_pack_loaded() or rel not in _PACK_MANIFEST:
            raise FileNotFoundError(f"Packed asset not found: {path_or_uri}")
        entry = _PAK_INDEX.get(rel)
        if entry is None or _PAK_FILE is None:
            raise FileNotFoundError(f"Packed asset missing in {PAK_FILENAME}: {rel}")
        offset, length = entry
        with _PAK_READ_LOCK:
            _PAK_FILE.seek(offset)
            return _PAK_FILE.read(length)
    return Path(path_or_uri).read_bytes()


def read_asset_text(path_or_uri: str | os.PathLike, encoding: str = "utf-8-sig") -> str:
    return read_asset_bytes(path_or_uri).decode(encoding)


def open_asset_image(path_or_uri: str | os.PathLike) -> Image.Image:
    if is_asset_uri(path_or_uri):
        raw = read_asset_bytes(path_or_uri)
        return Image.open(io.BytesIO(raw))
    return Image.open(path_or_uri)


def asset_exists(path_or_uri: str | os.PathLike | None) -> bool:
    if not path_or_uri:
        return False
    if is_asset_uri(path_or_uri):
        return has_packed_asset(path_or_uri)
    return os.path.isfile(path_or_uri)


def resolve_asset(rel_path: str, *roots: str | os.PathLike) -> str | None:
    """Resolve a file from disk roots first (dev/override), then from vaalbattles.pak."""
    rel_norm = _normalize_rel(rel_path)
    for root in dict.fromkeys(roots):
        if not root:
            continue
        candidate = os.path.join(str(root), *rel_norm.split("/"))
        if os.path.isfile(candidate):
            return candidate
    if has_packed_asset(rel_norm):
        return asset_uri(rel_norm)
    return None
