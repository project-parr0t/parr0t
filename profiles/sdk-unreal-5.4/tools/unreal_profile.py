from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


SUPPORTED_ENGINE_VERSION = "5.4"
TOOLS_ROOT = Path(__file__).resolve().parent
SDK_PROFILE_ROOT = TOOLS_ROOT.parent.resolve()
VENDOR_ROOT = TOOLS_ROOT / "vendor"
_ENGINE_VERSION_ASCII_RE = re.compile(rb"\+\+UE5\+Release-(\d+\.\d+)")
_ENGINE_VERSION_UTF16_RE = re.compile(
    rb"\+\x00\+\x00U\x00E\x005\x00\+\x00R\x00e\x00l\x00e\x00a\x00s\x00e\x00-\x00"
    rb"((?:\d\x00)+\.\x00(?:\d\x00)+)"
)


def get_workspace() -> Path:
    configured = os.environ.get("GAME_L10N_WORKDIR", "").strip()
    if not configured:
        raise RuntimeError("workspace_not_configured")
    resolved = Path(configured).resolve()
    if resolved == SDK_PROFILE_ROOT or SDK_PROFILE_ROOT in resolved.parents:
        raise RuntimeError("workspace_inside_sdk_profile")
    return resolved


def add_vendor_path() -> None:
    if not VENDOR_ROOT.is_dir():
        raise RuntimeError("pylocres_vendor_missing")
    value = str(VENDOR_ROOT)
    if value not in sys.path:
        sys.path.insert(0, value)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            count += 1
    return count


def require_external_tool(env_name: str, executable: str) -> Path:
    configured = os.environ.get(env_name)
    resolved = Path(configured).resolve() if configured else None
    if resolved is None:
        found = shutil.which(executable)
        resolved = Path(found).resolve() if found else None
    if resolved is None or not resolved.is_file():
        raise RuntimeError(f"external_tool_missing:{env_name}")
    return resolved


def run_logged(command: list[str], log_path: Path) -> str:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cwd = (
        get_workspace()
        if os.environ.get("GAME_L10N_WORKDIR", "").strip()
        else log_path.resolve().parent
    )
    completed = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    log_path.write_text(completed.stdout, encoding="utf-8")
    if completed.returncode:
        raise RuntimeError(
            f"external_tool_failed:{Path(command[0]).name}:{completed.returncode}"
        )
    return completed.stdout


def _select_candidate(paths: list[Path], env_name: str, error_name: str) -> Path:
    configured = os.environ.get(env_name)
    if configured:
        selected = Path(configured).resolve()
        if selected not in [path.resolve() for path in paths]:
            raise RuntimeError(f"configured_{error_name}_not_discovered")
        return selected
    if len(paths) != 1:
        raise RuntimeError(f"{error_name}_ambiguous:{len(paths)}")
    return paths[0]


def find_game_layout(game_root: Path) -> dict[str, Any]:
    manifests = sorted(game_root.glob("Manifest_UFSFiles_*.txt"))
    if os.environ.get("GAME_L10N_UNREAL_MANIFEST"):
        manifests = [
            _select_candidate(manifests, "GAME_L10N_UNREAL_MANIFEST", "manifest")
        ]
    shipping = sorted(
        path
        for path in game_root.glob("*/Binaries/Win64/*-Win64-Shipping.exe")
        if path.name.casefold() != "crashreportclient-win64-shipping.exe"
        and path.parents[2].name.casefold() != "engine"
    )
    if not shipping:
        raise RuntimeError("unsupported_game_layout")
    shipping_exe = _select_candidate(
        shipping, "GAME_L10N_UNREAL_EXE", "shipping_exe"
    )
    project_root = shipping_exe.parents[2]
    paks_root = project_root / "Content" / "Paks"
    utocs = sorted(
        path for path in paks_root.glob("*.utoc") if path.name.casefold() != "global.utoc"
    )
    paks = sorted(paks_root.glob("*.pak"))
    return {
        "manifest": manifests[0] if manifests else None,
        "manifests": manifests,
        "shipping_exe": shipping_exe,
        "project_name": project_root.name,
        "paks_root": paks_root,
        "utoc": _select_candidate(utocs, "GAME_L10N_UNREAL_UTOC", "utoc"),
        "pak": _select_candidate(paks, "GAME_L10N_UNREAL_PAK", "pak"),
    }


def _scan_engine_version_buffer(
    buffer: bytes, *, final: bool
) -> str | None:
    limit = len(buffer) if final else max(0, len(buffer) - 16)
    for pattern, encoding in (
        (_ENGINE_VERSION_ASCII_RE, "ascii"),
        (_ENGINE_VERSION_UTF16_RE, "utf-16le"),
    ):
        for match in pattern.finditer(buffer):
            if match.end() <= limit:
                return match.group(1).decode(encoding)
    return None


def detect_engine_version(shipping_exe: Path) -> str:
    chunk_size = 1024 * 1024
    overlap = 128
    tail = b""
    with shipping_exe.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                if tail:
                    found = _scan_engine_version_buffer(tail, final=True)
                    if found is not None:
                        return found
                break
            buffer = tail + chunk
            found = _scan_engine_version_buffer(buffer, final=False)
            if found is not None:
                return found
            tail = buffer[-overlap:]
    raise RuntimeError("engine_version_not_detected")


def parse_manifest(path: Path) -> list[str]:
    values: list[str] = []
    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for raw in handle:
            value = raw.rstrip("\r\n").split("\t", 1)[0].replace("\\", "/")
            if value:
                values.append(value)
    return values


def parse_manifests(paths: Iterable[Path]) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for path in paths:
        for value in parse_manifest(path):
            if value not in seen:
                seen.add(value)
                values.append(value)
    return values


def localization_paths(paths: list[str]) -> list[str]:
    selected: list[str] = []
    for path in paths:
        normalized = path.replace("\\", "/").lstrip("/")
        folded = normalized.casefold()
        if "/content/localization/" not in folded:
            continue
        if (
            folded.startswith("engine/content/localization/")
            or "/engine/content/localization/" in folded
        ):
            continue
        if PurePosixPath(normalized).suffix.casefold() in {".locres", ".locmeta"}:
            selected.append(path)
    return sorted(selected)


def target_locale_exists(paths: list[str], locale: str) -> bool:
    aliases = {locale.casefold()}
    if locale.casefold() == "ko":
        aliases.update({"ko-kr", "korean"})
    for path in localization_paths(paths):
        parts = {part.casefold() for part in PurePosixPath(path).parts}
        if parts.intersection(aliases):
            return True
    return False


def select_source_locres(loose_root: Path, locale: str) -> Path:
    configured = os.environ.get("GAME_L10N_UNREAL_LOCRES")
    candidates = sorted(loose_root.rglob("*.locres"))
    if configured:
        selected = (loose_root / require_safe_relative(configured, "source_locres")).resolve()
        if selected not in [path.resolve() for path in candidates]:
            raise RuntimeError("configured_source_locres_not_discovered")
        return selected
    selected = [
        path
        for path in candidates
        if "localization" in {part.casefold() for part in path.parts}
        and locale.casefold() in {part.casefold() for part in path.parts}
        and "engine" not in {part.casefold() for part in path.parts}
    ]
    if len(selected) != 1:
        raise RuntimeError(f"source_locres_ambiguous:{len(selected)}")
    return selected[0]


def stable_id(namespace: str, key: str) -> str:
    digest = hashlib.sha256((namespace + "\0" + key).encode("utf-8")).hexdigest()[:24]
    return f"ue-locres-{digest}"


def load_locres(path: Path):
    add_vendor_path()
    from pylocres import LocresFile

    value = LocresFile()
    value.read(path)
    return value


def load_locmeta(path: Path):
    add_vendor_path()
    from pylocres import LocmetaFile

    value = LocmetaFile()
    value.read(str(path))
    return value


def _build_segment_rows(
    locres: Any, source_digest: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    order = 0
    for namespace in locres:
        for entry in namespace:
            order += 1
            target_id = stable_id(namespace.name, entry.key)
            if target_id in seen:
                raise RuntimeError("stable_id_collision")
            seen.add(target_id)
            source_sha256 = hashlib.sha256(entry.translation.encode("utf-8")).hexdigest()
            evidence_fp = hashlib.sha256(
                f"{source_digest}\0{namespace.name}\0{entry.key}".encode("utf-8")
            ).hexdigest()
            rows.append(
                {
                    "id": target_id,
                    "source": entry.translation,
                    "speaker": "",
                    "scene": namespace.name,
                    "metadata": {
                        "format": "unreal_locres",
                        "namespace": namespace.name,
                        "key": entry.key,
                        "source_hash": entry.hash,
                        "source_order": order,
                        "locres_version": int(locres.version),
                        "storage_role": "locale_value",
                        "display_binding_id": f"ue-locres:{target_id}",
                        "display_scope_evidence": {
                            "kind": "locale_value",
                            "binding_basis": "locale_catalog",
                            "source_sha256": source_sha256,
                            "evidence_fingerprint": evidence_fp,
                        },
                    },
                }
            )
    return rows, {
        "locres_version": int(locres.version),
        "namespace_count": len(locres),
    }


def extract_segments(source_locres: Path, output_path: Path) -> tuple[int, dict[str, Any]]:
    locres = load_locres(source_locres)
    source_digest = file_sha256(source_locres)
    rows, metadata = _build_segment_rows(locres, source_digest)
    return write_jsonl(output_path, rows), metadata


def build_source_inventory(
    source_locres: Path, *, source_digest: str | None = None
) -> dict[str, Any]:
    locres = load_locres(source_locres)
    digest = source_digest or file_sha256(source_locres)
    rows, _ = _build_segment_rows(locres, digest)
    scope_fingerprint = hashlib.sha256(
        json.dumps(
            [row["id"] for row in rows],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema": "parr0t.source-inventory.v1",
        "method": "unreal-5.4-locres-catalog",
        "implementation_fingerprint": "unreal-5.4-locres-catalog-v1",
        "coverage": {
            "declared_complete": False,
            "exclusions": [
                {
                    "reason_code": "non_locres_user_visible_assets",
                    "affects_user_visible_text": True,
                },
                {
                    "reason_code": "runtime_generated_text",
                    "affects_user_visible_text": True,
                },
            ],
            "text_source": {
                "route": "locale_data",
                "locale_probe": "applicable",
                "screen_review": "not_applicable",
                "pending_display_count": 0,
                "evidence_fingerprint": digest,
            },
            "display_scope": {
                "schema": "parr0t.display-scope.v1",
                "raw_occurrence_count": len(rows),
                "display_candidate_count": len(rows),
                "control_only_count": 0,
                "unclassified_count": 0,
                "evidence_fingerprint": scope_fingerprint,
            },
        },
        "segments": rows,
    }


def load_reviewed_rows(path: Path) -> list[dict[str, Any]]:
    if path.suffix.casefold() == ".jsonl":
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8-sig").splitlines()
            if line.strip()
        ]
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("results", "segments"):
            if isinstance(payload.get(key), list):
                return payload[key]
    raise RuntimeError("unsupported_reviewed_payload")


def apply_reviewed_results(
    locres: Any,
    reviewed_path: Path,
    *,
    allow_accepted_unreviewed: bool = False,
    require_source: bool = False,
) -> tuple[int, int]:
    entries = {
        stable_id(namespace.name, entry.key): entry
        for namespace in locres
        for entry in namespace
    }
    original_sources = {
        target_id: entry.translation for target_id, entry in entries.items()
    }
    rows = load_reviewed_rows(reviewed_path)
    seen: set[str] = set()
    translated = 0
    preserved = 0
    allowed_statuses = {"reviewed", "source_preserved"}
    if allow_accepted_unreviewed:
        allowed_statuses.add("accepted_unreviewed")
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("reviewed_row_invalid")
        target_id = str(row.get("id") or row.get("segment_id") or "")
        if not target_id or target_id in seen or target_id not in entries:
            raise RuntimeError("reviewed_id_invalid")
        status = str(row.get("status", ""))
        if status not in allowed_statuses:
            raise RuntimeError(f"reviewed_status_invalid:{status}")
        expected_source = original_sources[target_id]
        if "source" in row:
            if not isinstance(row["source"], str) or row["source"] != expected_source:
                raise RuntimeError("reviewed_source_mismatch")
        elif require_source:
            raise RuntimeError("reviewed_source_missing")
        text = row.get("text")
        if not isinstance(text, str):
            raise RuntimeError("reviewed_text_missing")
        if status == "source_preserved" and text != expected_source:
            raise RuntimeError("source_preserved_text_mismatch")
        entries[target_id].translation = text
        seen.add(target_id)
        if status == "source_preserved":
            preserved += 1
        else:
            translated += 1
    if seen != set(entries):
        raise RuntimeError(f"reviewed_set_incomplete:{len(entries) - len(seen)}")
    return translated, preserved


def classify_manifest_paths(paths: list[str], project_name: str) -> dict[str, list[str]]:
    prefix = f"{project_name}/Content/".casefold()
    content = [path for path in paths if path.casefold().startswith(prefix)]
    font_re = re.compile(r"(?i)(?:/font/|font|\.ttf$|\.otf$|\.ufont$)")
    image_re = re.compile(r"(?i)(title|tutorial|warning|credits|menu|text)")
    return {
        "localization_resources": localization_paths(paths),
        "font_assets": sorted(path for path in content if font_re.search(path)),
        "image_text_candidates": sorted(
            path
            for path in content
            if image_re.search(Path(path).stem)
            and Path(path).suffix.casefold() in {".uasset", ".uexp", ".ubulk", ".png"}
        ),
    }


def require_workspace_path(
    path: Path, field: str, *, workspace: Path | None = None
) -> Path:
    ws = get_workspace() if workspace is None else workspace.resolve()
    resolved = path.resolve()
    if resolved != ws and ws not in resolved.parents:
        raise RuntimeError(f"{field}_outside_workspace")
    return resolved


def require_safe_component(value: str, field: str) -> str:
    if not value or value in {".", ".."} or any(char in value for char in ("/", "\\", ":")):
        raise RuntimeError(f"{field}_invalid")
    if any(ord(char) < 32 for char in value):
        raise RuntimeError(f"{field}_invalid")
    return value


def require_safe_relative(value: str, field: str) -> str:
    normalized = value.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if (
        not normalized
        or pure.is_absolute()
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise RuntimeError(f"{field}_invalid")
    if ":" in normalized or any(ord(char) < 32 for char in normalized):
        raise RuntimeError(f"{field}_invalid")
    return pure.as_posix()


def copy_overlay(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise RuntimeError("overlay_source_missing")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def same_file_content(left: Path, right: Path) -> bool:
    return left.stat().st_size == right.stat().st_size and file_sha256(left) == file_sha256(right)
