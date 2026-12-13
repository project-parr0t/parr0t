"""Addressables binary catalog (catalog.bin) parser, verifier, and rehasher."""
from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path
from typing import Any

import unity_raw as raw_reader

CATALOG_MAGIC = 0x0DE38942
CATALOG_VERSION = 3
ASSET_BUNDLE_PROVIDER = "UnityEngine.ResourceManagement.ResourceProviders.AssetBundleProvider"
_DYNAMIC_FLAG = 0x40000000
_UNICODE_FLAG = 0x80000000
_OFFSET_MASK = 0x3FFFFFFF
_NULL_OFFSET = 0xFFFFFFFF


class CatalogError(ValueError):
    """Categorical failure for Addressables binary catalog parsing or rehashing."""


def _u32(buf: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(buf):
        raise CatalogError("ADDRESSABLES_CATALOG_BOUNDS_INVALID")
    return struct.unpack_from("<I", buf, offset)[0]


def _read_auto_string(buf: bytes, off: int) -> str | None:
    if off == _NULL_OFFSET:
        return None
    is_unicode = bool(off & _UNICODE_FLAG)
    pos = off & _OFFSET_MASK
    if pos < 4 or pos > len(buf):
        raise CatalogError("ADDRESSABLES_STRING_BOUNDS_INVALID")
    blen = _u32(buf, pos - 4)
    if pos + blen > len(buf):
        raise CatalogError("ADDRESSABLES_STRING_BOUNDS_INVALID")
    try:
        return buf[pos:pos + blen].decode("utf-16-le" if is_unicode else "utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogError("ADDRESSABLES_STRING_ENCODING_INVALID") from exc


def _read_string(buf: bytes, off: int, sep: str | None = None) -> str | None:
    if off == _NULL_OFFSET:
        return None
    if sep is not None and (off & _DYNAMIC_FLAG):
        parts: list[str] = []
        cur = off
        seen: set[int] = set()
        while cur != _NULL_OFFSET:
            pos = cur & _OFFSET_MASK
            if pos in seen or len(seen) > 128 or pos + 8 > len(buf):
                raise CatalogError("ADDRESSABLES_DYNAMIC_STRING_INVALID")
            seen.add(pos)
            str_id, next_id = struct.unpack_from("<II", buf, pos)
            parts.append(_read_auto_string(buf, str_id) or "")
            cur = next_id
        return sep.join(reversed(parts))
    return _read_auto_string(buf, off)


def _decode_bundle_entry(
    buf: bytes, loff: int, seen_locs: dict[int, dict[str, Any]]
) -> dict[str, Any] | None:
    pos = loff & _OFFSET_MASK
    if pos in seen_locs:
        return seen_locs[pos]
    if pos + 28 > len(buf):
        raise CatalogError("ADDRESSABLES_LOCATION_BOUNDS_INVALID")
    pk_off, iid_off, prov_off, _dep_off, _dep_hash, extra_off, _type_id = struct.unpack_from("<IIIIiII", buf, pos)
    prov = _read_string(buf, prov_off, ".")
    if prov != ASSET_BUNDLE_PROVIDER or extra_off == _NULL_OFFSET:
        seen_locs[pos] = None  # type: ignore[assignment]
        return None
    epos = extra_off & _OFFSET_MASK
    if epos + 8 > len(buf):
        raise CatalogError("ADDRESSABLES_EXTRA_BOUNDS_INVALID")
    _obj_type_id, obj_id = struct.unpack_from("<II", buf, epos)
    if obj_id == _NULL_OFFSET:
        seen_locs[pos] = None  # type: ignore[assignment]
        return None
    spos = obj_id & _OFFSET_MASK
    if spos + 20 > len(buf):
        raise CatalogError("ADDRESSABLES_BUNDLE_OPTIONS_BOUNDS_INVALID")
    hash_id, bname_id, crc, bsize, common_id = struct.unpack_from("<IIIII", buf, spos)
    if hash_id == _NULL_OFFSET:
        raise CatalogError("ADDRESSABLES_BUNDLE_HASH_MISSING")
    hpos = hash_id & _OFFSET_MASK
    if hpos + 16 > len(buf):
        raise CatalogError("ADDRESSABLES_BUNDLE_HASH_BOUNDS_INVALID")
    cpos = common_id & _OFFSET_MASK
    if common_id == _NULL_OFFSET or cpos + 8 > len(buf):
        raise CatalogError("ADDRESSABLES_BUNDLE_COMMON_BOUNDS_INVALID")
    timeout, redir, retry, cflags = struct.unpack_from("<hBBi", buf, cpos)
    primary_key = _read_string(buf, pk_off, "/") or ""
    internal_id = _read_string(buf, iid_off, "/") or ""
    bundle_name = _read_string(buf, bname_id, "_") or ""
    record = {
        "location_offset": pos,
        "options_offset": spos,
        "hash_offset": hpos,
        "primary_key": primary_key,
        "internal_id": internal_id,
        "bundle_name": bundle_name,
        "hash128": buf[hpos:hpos + 16].hex(),
        "crc": crc,
        "bundle_size": bsize,
        "flags": cflags,
        "timeout": timeout,
        "redirect_limit": redir,
        "retry_count": retry,
    }
    seen_locs[pos] = record
    return record


def parse_catalog_bin(raw: bytes, *, method: str = "primary") -> dict[str, Any]:
    """Parse Unity Addressables v3 BinaryContentCatalogData using two independent passes."""
    if method not in {"primary", "independent"}:
        raise CatalogError("INVENTORY_METHOD_INVALID")
    if len(raw) < 36:
        raise CatalogError("ADDRESSABLES_CATALOG_TOO_SMALL")
    magic, ver, keys_off, id_off, _inst_off, _scene_off, _init_off, build_hash_off = struct.unpack_from("<8I", raw, 0)
    if magic != CATALOG_MAGIC or ver != CATALOG_VERSION:
        raise CatalogError("ADDRESSABLES_CATALOG_HEADER_UNSUPPORTED")
    keys_pos = keys_off & _OFFSET_MASK
    if keys_pos < 36 or keys_pos > len(raw):
        raise CatalogError("ADDRESSABLES_KEYS_BOUNDS_INVALID")
    keys_blen = _u32(raw, keys_pos - 4)
    if keys_blen % 8 != 0 or keys_pos + keys_blen > len(raw):
        raise CatalogError("ADDRESSABLES_KEYS_BOUNDS_INVALID")
    locator_id = _read_auto_string(raw, id_off) or ""
    build_result_hash = _read_auto_string(raw, build_hash_off) or ""
    seen_locs: dict[int, dict[str, Any]] = {}
    bundles: list[dict[str, Any]] = []
    if method == "primary":
        for index in range(keys_blen // 8):
            _kname_off, locset_off = struct.unpack_from("<II", raw, keys_pos + index * 8)
            if locset_off == _NULL_OFFSET:
                continue
            lpos = locset_off & _OFFSET_MASK
            llen = _u32(raw, lpos - 4)
            if llen % 4 != 0 or lpos + llen > len(raw):
                raise CatalogError("ADDRESSABLES_LOCSET_BOUNDS_INVALID")
            for j in range(llen // 4):
                loff = _u32(raw, lpos + j * 4)
                pos = loff & _OFFSET_MASK
                already = pos in seen_locs
                rec = _decode_bundle_entry(raw, loff, seen_locs)
                if rec is not None and not already:
                    bundles.append(rec)
    else:
        loc_offsets: set[int] = set()
        for index in range(keys_blen // 8):
            _kname_off, locset_off = struct.unpack_from("<II", raw, keys_pos + index * 8)
            if locset_off == _NULL_OFFSET:
                continue
            lpos = locset_off & _OFFSET_MASK
            llen = _u32(raw, lpos - 4)
            if llen % 4 != 0 or lpos + llen > len(raw):
                raise CatalogError("ADDRESSABLES_LOCSET_BOUNDS_INVALID")
            for j in range(llen // 4):
                loc_offsets.add(_u32(raw, lpos + j * 4))
        for loff in sorted(loc_offsets, key=lambda v: v & _OFFSET_MASK):
            rec = _decode_bundle_entry(raw, loff, seen_locs)
            if rec is not None:
                bundles.append(rec)
    bundles.sort(key=lambda item: item["location_offset"])
    return {
        "magic": magic,
        "version": ver,
        "locator_id": locator_id,
        "build_result_hash": build_result_hash,
        "key_count": keys_blen // 8,
        "bundles": bundles,
    }


def scan_catalog_bin(path: Path, relative_path: str, *, method: str = "primary") -> dict[str, Any]:
    """Scan catalog.bin into non-display inventory metadata and proof bindings."""
    raw = path.read_bytes()
    parsed = parse_catalog_bin(raw, method=method)
    digest = hashlib.sha256(raw).hexdigest()
    proof_id = f"addressables_catalog:{method}:{digest}"
    occurrences = [
        {
            "kind": "addressables_bundle",
            "file": relative_path,
            "location": {
                "location_offset": item["location_offset"],
                "options_offset": item["options_offset"],
                "internal_id": item["internal_id"],
            },
            "source": item["internal_id"],
            "classification": "non_display",
            "reason": "ADDRESSABLES_BUNDLE_CATALOG_ENTRY",
            "proof": {
                "ref": proof_id,
                "crc": item["crc"],
                "bundle_size": item["bundle_size"],
                "hash128": item["hash128"],
            },
        }
        for item in parsed["bundles"]
    ]
    return {
        "occurrences": occurrences,
        "types": {},
        "dependencies": [],
        "pending": [],
        "proofs": {
            "catalog": {
                "id": proof_id,
                "method": method,
                "file": relative_path,
                "file_sha256": digest,
                "bundle_count": len(parsed["bundles"]),
                "locator_id": parsed["locator_id"],
            }
        },
    }


def _match_bundle_record(bundles: list[dict[str, Any]], key: str) -> dict[str, Any]:
    norm = key.replace("\\", "/").lstrip("/")
    exact = [b for b in bundles if b["internal_id"].replace("\\", "/") == norm]
    if len(exact) == 1:
        return exact[0]
    suffix = [
        b for b in bundles
        if b["internal_id"].replace("\\", "/").endswith("/" + norm)
        or b["internal_id"].replace("\\", "/").split("}/", 1)[-1] == norm
    ]
    if len(suffix) == 1:
        return suffix[0]
    base = norm.rsplit("/", 1)[-1]
    by_name = [b for b in bundles if b["internal_id"].replace("\\", "/").rsplit("/", 1)[-1] == base]
    if len(by_name) == 1:
        return by_name[0]
    raise CatalogError("ADDRESSABLES_BUNDLE_BINDING_AMBIGUOUS_OR_MISSING")


def rehash_catalog_bin(catalog_raw: bytes, bundle_updates: dict[str, bytes]) -> tuple[bytes, list[dict[str, Any]]]:
    """Update bundle CRC32 (decompressed UnityFS payload), bundle_size, and MD5 Hash128 in-place."""
    if not bundle_updates:
        return catalog_raw, []
    parsed = parse_catalog_bin(catalog_raw, method="primary")
    out = bytearray(catalog_raw)
    updated: list[dict[str, Any]] = []
    seen_options: set[int] = set()
    for key, bundle_bytes in sorted(bundle_updates.items()):
        if not isinstance(bundle_bytes, bytes) or not bundle_bytes:
            raise CatalogError("ADDRESSABLES_BUNDLE_BYTES_INVALID")
        record = _match_bundle_record(parsed["bundles"], key)
        spos = record["options_offset"]
        if spos in seen_options:
            raise CatalogError("ADDRESSABLES_BUNDLE_UPDATE_DUPLICATE")
        seen_options.add(spos)
        archive = raw_reader.bundle(bundle_bytes)
        new_crc = zlib.crc32(archive["payload"]) & 0xFFFFFFFF
        new_size = len(bundle_bytes)
        new_hash = hashlib.md5(bundle_bytes).digest()
        struct.pack_into("<II", out, spos + 8, new_crc, new_size)
        out[record["hash_offset"]:record["hash_offset"] + 16] = new_hash
        updated.append({
            "internal_id": record["internal_id"],
            "old_crc": record["crc"],
            "new_crc": new_crc,
            "old_size": record["bundle_size"],
            "new_size": new_size,
            "old_hash128": record["hash128"],
            "new_hash128": new_hash.hex(),
        })
    rebuilt = bytes(out)
    verify = parse_catalog_bin(rebuilt, method="independent")
    by_opt = {item["options_offset"]: item for item in verify["bundles"]}
    for item in updated:
        record = _match_bundle_record(verify["bundles"], item["internal_id"])
        check = by_opt[record["options_offset"]]
        if (check["crc"], check["bundle_size"], check["hash128"]) != (
            item["new_crc"], item["new_size"], item["new_hash128"]
        ):
            raise CatalogError("ADDRESSABLES_REHASH_ROUNDTRIP_MISMATCH")
    return rebuilt, updated


def build_synthetic_catalog_bin(bundle_entries: list[tuple[str, str, bytes]]) -> bytes:
    """Build a minimal valid v3 BinaryContentCatalogData buffer for synthetic tests.

    bundle_entries: list of (primary_key, internal_id, bundle_bytes).
    """
    if not bundle_entries:
        raise CatalogError("ADDRESSABLES_SYNTHETIC_EMPTY")
    buf = bytearray(32)  # Header reserved at [0:32]

    def write_bytes_block(payload: bytes) -> int:
        buf.extend(struct.pack("<I", len(payload)))
        off = len(buf)
        buf.extend(payload)
        return off

    def write_utf8(text: str) -> int:
        return write_bytes_block(text.encode("utf-8"))

    # Reserve KeyData array (8 bytes per key) right after header length prefix
    keys_len = len(bundle_entries) * 8
    keys_off = write_bytes_block(bytes(keys_len))
    id_off = write_utf8("SyntheticCatalog")
    inst_off = _NULL_OFFSET
    scene_off = _NULL_OFFSET
    init_off = _NULL_OFFSET
    build_hash_off = write_utf8("0" * 32)
    prov_off = write_utf8(ASSET_BUNDLE_PROVIDER)
    type_off = _NULL_OFFSET

    for index, (primary_key, internal_id, bundle_bytes) in enumerate(bundle_entries):
        archive = raw_reader.bundle(bundle_bytes)
        crc = zlib.crc32(archive["payload"]) & 0xFFFFFFFF
        bsize = len(bundle_bytes)
        hash128 = hashlib.md5(bundle_bytes).digest()
        hash_off = len(buf)
        buf.extend(hash128)
        bname_off = write_utf8(f"synthetic_bundle_{index}")
        common_off = len(buf)
        buf.extend(struct.pack("<hBBi", 0, 32, 0, 0x4))  # useCrcForCachedBundle = True
        sdata_off = len(buf)
        buf.extend(struct.pack("<IIIII", hash_off, bname_off, crc, bsize, common_off))
        extra_off = len(buf)
        buf.extend(struct.pack("<II", 0, sdata_off))
        pk_off = write_utf8(primary_key)
        iid_off = write_utf8(internal_id)
        loc_off = len(buf)
        buf.extend(struct.pack("<IIIIiII", pk_off, iid_off, prov_off, _NULL_OFFSET, 0, extra_off, type_off))
        locset_off = write_bytes_block(struct.pack("<I", loc_off))
        struct.pack_into("<II", buf, keys_off + index * 8, pk_off, locset_off)

    struct.pack_into("<8I", buf, 0, CATALOG_MAGIC, CATALOG_VERSION, keys_off, id_off,
                     inst_off, scene_off, init_off, build_hash_off)
    return bytes(buf)
