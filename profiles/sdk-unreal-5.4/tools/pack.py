from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from unreal_profile import (
    TOOLS_ROOT,
    add_vendor_path,
    apply_reviewed_results,
    copy_overlay,
    file_sha256,
    get_workspace,
    load_locmeta,
    load_locres,
    load_reviewed_rows,
    require_external_tool,
    require_safe_component,
    require_safe_relative,
    require_workspace_path,
    run_logged,
    same_file_content,
    write_json,
)


SCHEMA = "parr0t.unreal-5.4.pack/v1"


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _resolve_request_path(
    raw: str, base_dir: Path, workspace: Path, field: str
) -> Path:
    candidate = Path(raw)
    if not candidate.is_absolute():
        anchored = (base_dir / candidate).resolve()
        candidate = anchored if anchored.exists() else (workspace / candidate).resolve()
    return require_workspace_path(candidate, field, workspace=workspace)


def _ensure_game_l10n_importable(workspace: Path) -> None:
    try:
        import game_l10n  # noqa: F401
        return
    except ImportError:
        pass
    candidates: list[Path] = []
    config = _load_json_dict(workspace / "game-l10n.json")
    if isinstance(config, dict) and isinstance(config.get("sdk_root"), str):
        candidates.append(Path(config["sdk_root"]).resolve() / "src")
    candidates.append(TOOLS_ROOT.parents[2] / "src")
    for src_root in candidates:
        if (src_root / "game_l10n").is_dir():
            value = str(src_root)
            if value not in sys.path:
                sys.path.insert(0, value)
            return


def _parr0t_workspace_active(workspace: Path) -> bool:
    return (workspace / "game-l10n.json").is_file()


def _enforce_parr0t_preconditions(
    workspace: Path, reviewed_path: Path, *, has_accepted_unreviewed: bool
) -> dict[str, Any] | None:
    if not _parr0t_workspace_active(workspace):
        if has_accepted_unreviewed:
            raise RuntimeError("accepted_unreviewed_requires_parr0t_workspace")
        return None

    _ensure_game_l10n_importable(workspace)
    import game_l10n
    from game_l10n.coverage import require_inventory_attestation
    from game_l10n.extractor_preparation import require_extractor_preparation
    from game_l10n.tooling import (
        _require_pack_input_binding,
        require_incomplete_artifact,
        user_accepted_delivery_authorized,
    )
    from game_l10n.workspace import load_config, require_sdk_activation

    config = load_config(workspace)
    runtime_root = Path(game_l10n.__file__).resolve().parents[2]
    activation = require_sdk_activation(workspace, config, runtime_root=runtime_root)
    require_extractor_preparation(workspace, config, activation)
    _require_pack_input_binding(workspace, reviewed_path)

    if has_accepted_unreviewed:
        inv_state = _load_json_dict(workspace / ".game-l10n" / "inventory-attestation.json")
        if not inv_state or not isinstance(inv_state.get("primary_path"), str):
            raise RuntimeError("accepted_unreviewed_inventory_attestation_missing")
        inventory = require_inventory_attestation(
            workspace, Path(inv_state["primary_path"]), config=config
        )
        require_incomplete_artifact(workspace, inventory, result_path=reviewed_path)

        completion = _load_json_dict(
            workspace / ".game-l10n" / "completion-attestation.json"
        )
        queue_path = workspace / ".game-l10n" / "failure-queue.json"
        if queue_path.is_file():
            queue = json.loads(queue_path.read_text(encoding="utf-8"))
            if queue.get("schema") not in {"parr0t.failure-queue.v1", "parr0t.failure-queue.v2"}:
                raise RuntimeError("failure_queue_schema_unsupported")
            if queue.get("inventory_fingerprint") != inventory["primary_fingerprint"]:
                raise RuntimeError("failure_queue_stale")
            if int(queue.get("blocking_count", 0)) > 0 or int(queue.get("pending_count", 0)) > 0:
                raise RuntimeError("failure_queue_blocking_items_remain")
        elif not (completion and user_accepted_delivery_authorized(completion)):
            raise RuntimeError("accepted_unreviewed_failure_queue_missing")

    return {"workspace": workspace}


def _record_parr0t_pack(
    workspace: Path, reviewed_path: Path, output: Path, verifier_fingerprint: str
) -> None:
    if not _parr0t_workspace_active(workspace):
        return
    _ensure_game_l10n_importable(workspace)
    from game_l10n.tooling import record_verified_pack_artifact

    record_verified_pack_artifact(
        input_path=reviewed_path,
        output_path=output,
        work_dir=workspace,
        verifier_fingerprint=verifier_fingerprint,
    )


def _parse_args(argv: list[str], workspace: Path) -> tuple[dict[str, Any], Path, Path | None, Path]:
    parser = argparse.ArgumentParser(prog="pack.py", add_help=True)
    parser.add_argument("primary", nargs="?")
    parser.add_argument("secondary", nargs="?")
    parser.add_argument("--request", dest="request_file")
    parser.add_argument("--input", dest="input_file")
    parser.add_argument("--output", dest="output_dir")
    parsed = parser.parse_args(argv)

    output_raw = parsed.output_dir or parsed.secondary
    primary_raw = parsed.primary
    if not output_raw or (not primary_raw and not (parsed.request_file and parsed.input_file)):
        raise SystemExit(
            "usage: pack.py <request-json|reviewed-input> <output-directory>"
        )

    output = require_workspace_path(Path(output_raw).resolve(), "output", workspace=workspace)

    request_path: Path | None = None
    explicit_reviewed: Path | None = None
    if parsed.request_file:
        request_path = require_workspace_path(
            Path(parsed.request_file).resolve(), "request", workspace=workspace
        )
        if parsed.input_file or primary_raw:
            explicit_reviewed = require_workspace_path(
                Path(parsed.input_file or primary_raw).resolve(),
                "reviewed_path",
                workspace=workspace,
            )
    else:
        primary_path = require_workspace_path(
            Path(primary_raw).resolve(), "request", workspace=workspace
        )
        payload = _load_json_dict(primary_path)
        if payload is not None and payload.get("schema") == SCHEMA:
            request_path = primary_path
        else:
            explicit_reviewed = require_workspace_path(
                primary_path, "reviewed_path", workspace=workspace
            )
            env_req = os.environ.get("GAME_L10N_UNREAL_PACK_REQUEST", "").strip()
            candidates = [
                Path(env_req) if env_req else None,
                workspace / "unreal-pack-request.json",
                workspace / "pack-request.json",
            ]
            for candidate in candidates:
                if candidate is not None:
                    resolved = require_workspace_path(
                        (candidate if candidate.is_absolute() else workspace / candidate).resolve(),
                        "request",
                        workspace=workspace,
                    )
                    if resolved.is_file():
                        request_path = resolved
                        break

    if request_path is not None:
        payload = _load_json_dict(request_path)
        if payload is None or payload.get("schema") != SCHEMA:
            raise RuntimeError("unsupported_pack_request")
        base_dir = request_path.parent
        request = payload
    else:
        config = _load_json_dict(workspace / "game-l10n.json") or {}
        embedded = config.get("unreal_5_4")
        if not isinstance(embedded, dict) or embedded.get("schema") != SCHEMA:
            raise RuntimeError("unsupported_pack_request")
        base_dir = workspace
        request = embedded

    return request, base_dir, explicit_reviewed, output


def main() -> int:
    workspace = get_workspace()
    request, request_base, explicit_reviewed, output = _parse_args(sys.argv[1:], workspace)

    extraction_root = _resolve_request_path(
        str(request["extraction_root"]), request_base, workspace, "extraction_root"
    )
    reviewed_path = (
        explicit_reviewed
        if explicit_reviewed is not None
        else _resolve_request_path(
            str(request["reviewed_path"]), request_base, workspace, "reviewed_path"
        )
    )
    project_name = require_safe_component(str(request["project_name"]), "project_name")
    localization_target = require_safe_component(
        str(request.get("localization_target", "Game")), "localization_target"
    )
    target_locale = require_safe_component(str(request["target_locale"]), "target_locale")
    pak_name = require_safe_component(str(request["pak_name"]), "pak_name")
    if not pak_name.casefold().endswith("_p.pak"):
        raise RuntimeError("pak_name_must_be_additive_patch")
    path_hash_seed = str(request["path_hash_seed"])
    if not path_hash_seed.isdecimal():
        raise RuntimeError("path_hash_seed_invalid")
    compression = str(request.get("compression", "Zlib"))
    if compression not in {"Zlib", "None"}:
        raise RuntimeError("compression_invalid")

    rows = load_reviewed_rows(reviewed_path)
    has_accepted_unreviewed = any(
        isinstance(row, dict) and str(row.get("status", "")) == "accepted_unreviewed"
        for row in rows
    )
    _enforce_parr0t_preconditions(
        workspace, reviewed_path, has_accepted_unreviewed=has_accepted_unreviewed
    )

    source_locres_path = extraction_root / "source-localization" / "source.locres"
    source_locmeta_path = extraction_root / "source-localization" / "source.locmeta"
    if not source_locres_path.is_file() or not source_locmeta_path.is_file():
        raise RuntimeError("source_localization_missing")

    add_vendor_path()
    from pylocres import LocmetaVersion

    locres = load_locres(source_locres_path)
    translated, preserved = apply_reviewed_results(
        locres,
        reviewed_path,
        allow_accepted_unreviewed=has_accepted_unreviewed,
        require_source=True,
    )
    locmeta = load_locmeta(source_locmeta_path)
    cultures = list(locmeta.compiled_cultures or [])
    if locmeta.version < LocmetaVersion.V1:
        locmeta.version = LocmetaVersion.V1
        if locmeta.native_culture and locmeta.native_culture not in cultures:
            cultures.append(locmeta.native_culture)
    if target_locale not in cultures:
        cultures.append(target_locale)
    locmeta.compiled_cultures = cultures

    if output.exists() and any(output.iterdir()):
        raise RuntimeError("output_directory_must_be_empty")
    output.mkdir(parents=True, exist_ok=True)
    staging = output / "staging"
    locale_root = staging / project_name / "Content" / "Localization" / localization_target
    culture_root = locale_root / target_locale
    culture_root.mkdir(parents=True, exist_ok=True)
    locres_dest = culture_root / f"{localization_target}.locres"
    locmeta_dest = locale_root / f"{localization_target}.locmeta"
    locres.write(locres_dest)
    locmeta.write(str(locmeta_dest))

    overlays = request.get("overlays", [])
    if not isinstance(overlays, list):
        raise RuntimeError("overlays_must_be_list")
    destinations: set[str] = {
        locres_dest.relative_to(staging).as_posix().casefold(),
        locmeta_dest.relative_to(staging).as_posix().casefold(),
    }
    for item in overlays:
        if not isinstance(item, dict):
            raise RuntimeError("overlay_entry_invalid")
        source = _resolve_request_path(
            str(item["source"]), request_base, workspace, "overlay_source"
        )
        destination = require_safe_relative(str(item["destination"]), "overlay_destination")
        folded = destination.casefold()
        if folded in destinations:
            raise RuntimeError("overlay_destination_duplicate")
        destinations.add(folded)
        copy_overlay(source, staging / Path(destination))

    repak = require_external_tool("GAME_L10N_REPAK", "repak")
    patch_pak = output / pak_name
    command = [str(repak), "pack", str(staging), str(patch_pak), "--version", "V11"]
    if compression != "None":
        command += ["--compression", compression]
    command += ["--path-hash-seed", path_hash_seed, "--quiet"]
    run_logged(command, output / "repak-pack.log")

    roundtrip = output / "roundtrip"
    run_logged(
        [
            str(repak),
            "unpack",
            str(patch_pak),
            "--output",
            str(roundtrip),
            "--force",
            "--quiet",
        ],
        output / "repak-roundtrip.log",
    )
    staged_files = sorted(path for path in staging.rglob("*") if path.is_file())
    roundtrip_files = sorted(path for path in roundtrip.rglob("*") if path.is_file())
    if len(staged_files) != len(roundtrip_files):
        raise RuntimeError("pak_roundtrip_count_mismatch")
    for staged in staged_files:
        unpacked = roundtrip / staged.relative_to(staging)
        if not unpacked.is_file() or not same_file_content(staged, unpacked):
            raise RuntimeError("pak_roundtrip_content_mismatch")

    report = {
        "schema": "parr0t.unreal-5.4.pack-report/v1",
        "engine": "unreal",
        "engine_version": "5.4",
        "package_format": "pak-v11-additive",
        "pak_name": pak_name,
        "pak_bytes": patch_pak.stat().st_size,
        "pak_sha256": file_sha256(patch_pak),
        "roundtrip_files": len(staged_files),
        "translated": translated,
        "source_preserved": preserved,
        "overlay_files": len(overlays),
        "target_locale": target_locale,
    }
    write_json(output / "pack-report.json", report)
    _record_parr0t_pack(workspace, reviewed_path, output, report["pak_sha256"])
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
