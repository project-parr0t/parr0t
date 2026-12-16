"""Stage and seal an independent visual review of a pixel-checked image draft."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ERROR = "E_WEBP_VISUAL_REVIEW_BINDING_INVALID"
SCHEMA = "parr0t.webp-visual-review.v1"


def _read(path: Path, limit: int = 8 * 1024 * 1024) -> bytes:
    from game_l10n.errors import ConfigurationError

    if path.resolve() != path or not path.is_file():
        raise ConfigurationError(ERROR)
    with path.open("rb") as stream:
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise ConfigurationError(ERROR)
    return body


def _binding(work: Path, relay_path: Path) -> dict:
    from game_l10n.data_plane_task import _data_plane_relay_receipt_path, _load_bound_data_plane_relay
    from game_l10n.errors import ConfigurationError
    from game_l10n.image_localization import _validate_inventory
    from game_l10n.image_region_pixels import _MAX_FILE
    from game_l10n.native_runtime import native_launch_evidence, require_native_workers_ended

    relay, draft = _load_bound_data_plane_relay(work, relay_path)
    if draft.get("purpose") not in {"image_cohort_draft", "image_cohort_revision"} or "launch_contract" not in relay:
        raise ConfigurationError(ERROR)
    require_native_workers_ended(work, relay_path)
    if native_launch_evidence(work, relay_path)["issue_codes"]:
        raise ConfigurationError(ERROR)
    receipt = json.loads(_read(_data_plane_relay_receipt_path(work, relay, draft)))
    output = work / draft["output_image_root"]
    artifact = work / draft["output_artifact"]
    inventory = work / draft["input_image_inventory"]
    if (receipt.get("task_id") != draft["task_id"] or receipt.get("execution", {}).get("complete") is not True
            or receipt.get("worker_role") != "image_localizer"
            or hashlib.sha256(_read(inventory)).hexdigest() != draft["input_image_inventory_sha256"]):
        raise ConfigurationError(ERROR)
    _, report, _, sources = _validate_inventory(work, inventory, [Path(root) for root in draft["source_roots"]])
    if report["assets"] and all(asset["format"].casefold() in {"png", "image/png"} for asset in report["assets"]):
        draft_body = _read(artifact)
        proof = json.loads(_read(artifact.with_suffix(".draft-attestation.json")))
        rows = json.loads(draft_body)["assets"]
        if (receipt.get("status") != "partial" or draft["output_artifact"] not in receipt.get("artifact_paths", [])
                or proof.get("status") != "awaiting_independent_review"
                or proof.get("inventory_sha256") != draft["input_image_inventory_sha256"]
                or proof.get("result_sha256") != hashlib.sha256(draft_body).hexdigest()
                or proof.get("target_count") != len(rows) or len(rows) != len(report["assets"])):
            raise ConfigurationError(ERROR)
        assets = []
        for ordinal, (asset, row) in enumerate(zip(report["assets"], rows, strict=True), 1):
            original = sources.roots[asset["source_root_index"]] / asset["relative_path"]
            edited = output / f"asset-{ordinal:04d}.png"
            if (row.get("id") != asset["id"] or row.get("source_sha256") != asset["source_sha256"]
                    or row.get("review_status") != "pending"
                    or row.get("output_path") != edited.relative_to(work).as_posix()
                    or row.get("output_sha256") != hashlib.sha256(_read(edited, _MAX_FILE)).hexdigest()):
                raise ConfigurationError(ERROR)
            assets.append({"ordinal": ordinal, "id": asset["id"], "original": str(original),
                           "original_sha256": asset["source_sha256"], "edited": row["output_path"],
                           "edited_sha256": row["output_sha256"], "dimensions": [asset["width"], asset["height"]],
                           "regions": asset["text_regions"], "format": "png"})
        return {"draft_task_id": draft["task_id"], "inventory_sha256": draft["input_image_inventory_sha256"],
                "assets": assets}
    processing = json.loads(_read(output / "webp-encoding-status.json"))
    if processing.get("task_id") != draft["task_id"] or processing.get("status") != "pixel_checked_not_visually_reviewed":
        raise ConfigurationError(ERROR)
    assets = []
    for ordinal, asset in enumerate(report["assets"], 1):
        if asset["format"].casefold() not in {"webp", "image/webp"}:
            raise ConfigurationError(ERROR)
        original = sources.roots[asset["source_root_index"]] / asset["relative_path"]
        edited = output / f"asset-{ordinal:04d}.webp"
        if draft.get("purpose") == "image_cohort_revision" and not os.path.lexists(edited):
            continue  # Only this independently processed subset is eligible for visual review.
        assets.append({"ordinal": ordinal, "id": asset["id"], "original": str(original),
                       "original_sha256": asset["source_sha256"], "edited": edited.relative_to(work).as_posix(),
                       "edited_sha256": hashlib.sha256(_read(edited, _MAX_FILE)).hexdigest(),
                       "dimensions": [asset["width"], asset["height"]], "regions": asset["text_regions"]})
    if not assets or processing.get("encoded_webp", 0) + processing.get("reused_webp", 0) != len(assets):
        raise ConfigurationError(ERROR)
    return {"draft_task_id": draft["task_id"], "inventory_sha256": draft["input_image_inventory_sha256"],
            "assets": assets, **({"unencoded_assets": len(report["assets"]) - len(assets)}
                                if len(assets) != len(report["assets"]) else {})}


def _review_counts(work: Path, task: dict, path: Path) -> dict:
    from game_l10n.errors import ConfigurationError
    from game_l10n.image_region_pixels import _MAX_FILE

    evidence = task["webp_visual_review"]
    output = work / task["webp_visual_review_png_root"]
    pairs = json.loads(_read(output / "pairs.json"))
    report = json.loads(_read(path))
    assets = evidence["assets"]
    if (set(report) != {"schema", "task_id", "draft_task_id", "records"} or report["schema"] != SCHEMA
            or report["task_id"] != task["task_id"] or report["draft_task_id"] != evidence["draft_task_id"]
            or not isinstance(report["records"], list) or len(report["records"]) != len(assets)
            or pairs.get("task_id") != task["task_id"] or len(pairs.get("pairs", [])) != len(assets)):
        raise ConfigurationError(ERROR)
    counts = dict.fromkeys(("success", "error", "pending"), 0)
    statuses = {"approved": "success", "revise": "error", "unresolved": "pending"}
    for asset, row, pair in zip(assets, report["records"], pairs["pairs"], strict=True):
        ordinal = asset["ordinal"]
        if (not isinstance(row, dict) or set(row) != {"ordinal", "status"} or type(row["ordinal"]) is not int
                or row["ordinal"] != ordinal or row["status"] not in statuses or pair.get("ordinal") != ordinal):
            raise ConfigurationError(ERROR)
        for variant in ("source", "edited"):
            png = output / f"asset-{ordinal:04d}.{variant}.png"
            if hashlib.sha256(_read(png, _MAX_FILE)).hexdigest() != pair.get(variant + "_sha256"):
                raise ConfigurationError(ERROR)
        if hashlib.sha256(_read(work / asset["edited"], _MAX_FILE)).hexdigest() != asset["edited_sha256"]:
            raise ConfigurationError(ERROR)
        counts[statuses[row["status"]]] += 1
    return {"total": len(assets), **counts}


def _seal_review_evidence(work: Path, relay_path: Path) -> dict:
    from game_l10n.data_plane_task import (
        _atomic_json, _load_bound_data_plane_relay, _relay_execution_summary, data_plane_receipt_path,
    )
    from game_l10n.errors import ConfigurationError
    from game_l10n.native_runtime import native_launch_evidence, require_native_workers_ended

    relay, task = _load_bound_data_plane_relay(work, relay_path)
    if not task.get("webp_visual_review") or "launch_contract" not in relay:
        raise ConfigurationError(ERROR)
    require_native_workers_ended(work, relay_path)
    if native_launch_evidence(work, relay_path)["issue_codes"]:
        raise ConfigurationError(ERROR)
    receipt_path = data_plane_receipt_path(work, relay["worker_role"], purpose=task["purpose"])
    receipt_body = _read(receipt_path)
    receipt = json.loads(receipt_body)
    artifact = work / task["output_artifact"]
    if (receipt.get("task_id") != task["task_id"] or not receipt.get("execution", {}).get("complete")
            or _relay_execution_summary(work, relay) != receipt["execution"]):
        raise ConfigurationError(ERROR)
    report_digest = hashlib.sha256(_read(artifact)).hexdigest()
    recovering = receipt["status"] == "error" and receipt["issue_codes"] in (
        ["task_incomplete"], ["malformed_response"], ["malformed_response", "invalid_envelope_issue_codes"],
    ) and not receipt["artifact_paths"]
    if not recovering and (receipt["status"] not in {"success", "partial"}
            or task["output_artifact"] not in receipt["artifact_paths"]
            or _read(artifact.with_suffix(".sha256.txt"), 64) != report_digest.encode("ascii")):
        raise ConfigurationError(ERROR)
    counts = _review_counts(work, task, artifact)
    if hashlib.sha256(_read(artifact)).hexdigest() != report_digest:
        raise ConfigurationError(ERROR)
    result = {"schema": "parr0t.webp-visual-review-evidence.v1", "task_id": task["task_id"],
              "draft_task_id": task["webp_visual_review"]["draft_task_id"],
              "status": "approved" if counts["success"] == counts["total"] else "partial",
              "receipt_sha256": hashlib.sha256(receipt_body).hexdigest(), "report_sha256": report_digest,
              "counts": counts, "recovered_from_rejected_envelope": recovering}
    evidence = artifact.with_suffix(".evidence.json")
    if evidence.resolve() != evidence or (evidence.exists() and json.loads(_read(evidence)) != result):
        raise ConfigurationError(ERROR)
    _atomic_json(evidence, result)
    return result


def _revision_scope(work: Path, relay_path: Path, roots: list[Path]) -> tuple[dict, dict]:
    from game_l10n.data_plane_task import _atomic_json, _load_bound_data_plane_relay
    from game_l10n.errors import ConfigurationError
    from game_l10n.image_localization import _current_scope, _validate_inventory

    evidence = _seal_review_evidence(work, relay_path)
    _, review = _load_bound_data_plane_relay(work, relay_path)
    artifact = work / review["output_artifact"]
    body = _read(artifact)
    if hashlib.sha256(body).hexdigest() != evidence["report_sha256"] or not evidence["counts"]["error"]:
        raise ConfigurationError(ERROR)
    scope = _current_scope(work)
    if not scope or scope["status"] not in {"scope_incomplete", "verified_targets"}:
        raise ConfigurationError(ERROR)
    _, inventory, _, _ = _validate_inventory(work, work / scope["inventory_path"], roots)
    seen = {item["id"]: item for item in inventory["assets"]}
    rows, inputs = [], []
    png_root = work / review["webp_visual_review_png_root"]
    pairs = json.loads(_read(png_root / "pairs.json"))["pairs"]
    for row, prior, pair in zip(json.loads(body)["records"], review["webp_visual_review"]["assets"], pairs, strict=True):
        if row["status"] != "revise":
            continue
        current = seen.get(prior["id"])
        if (not current or current["source_sha256"] != prior["original_sha256"]
                or current["text_regions"] != prior["regions"]):
            raise ConfigurationError(ERROR)
        rows.append(current)
        ordinal = row["ordinal"]
        inputs.append({"id": prior["id"], "before": str(png_root / f"asset-{ordinal:04d}.source.png"),
                       "after": str(png_root / f"asset-{ordinal:04d}.edited.png"),
                       "before_sha256": pair["source_sha256"], "after_sha256": pair["edited_sha256"]})
    subset = {**inventory, "assets": rows, "coverage": {
        "declared_complete": False,
        "candidate_asset_count": len(rows), "confirmed_ui_text_asset_count": len(rows),
        "non_ui_asset_count": 0, "uncertain_asset_count": 0, "unexamined_asset_count": 0,
    }}
    if "requested_scope" in inventory["coverage"]:
        subset["coverage"]["requested_scope"] = inventory["coverage"]["requested_scope"]
    revision_key = evidence["report_sha256"] + "-" + scope["inventory_sha256"]
    path = work / ".game-l10n/image-cohort-revisions" / (revision_key + ".json")
    if path.resolve() != path or (path.exists() and json.loads(_read(path)) != subset):
        raise ConfigurationError(ERROR)
    _atomic_json(path, subset)
    subset_scope = {**scope, "status": "scope_incomplete", "inventory_path": path.relative_to(work).as_posix(),
                    "inventory_sha256": hashlib.sha256(_read(path)).hexdigest(), "target_count": len(rows),
                    "region_count": sum(len(row["text_regions"]) for row in rows)}
    return subset_scope, {"review_task_id": review["task_id"], "report_sha256": evidence["report_sha256"], "failed": inputs}


def _make_pairs(work: Path, task: dict) -> None:
    from game_l10n.bound_webp_encode import _check_pixels, _dimensions, _png, _read_webp
    from game_l10n.data_plane_task import _atomic_json
    from game_l10n.errors import ConfigurationError
    from game_l10n.image_region_pixels import _MAX_FILE
    from game_l10n.image_region_pixels import verify_rgba_png_preservation

    output = work / task["webp_visual_review_png_root"]
    if output.resolve() != output:
        raise ConfigurationError(ERROR)
    output.mkdir(parents=True, exist_ok=False)
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
    pairs = []
    for asset in task["webp_visual_review"]["assets"]:
        original = _read(Path(asset["original"]), _MAX_FILE)
        edited = _read(work / asset["edited"], _MAX_FILE)
        dimensions = tuple(asset["dimensions"])
        if (hashlib.sha256(original).hexdigest() != asset["original_sha256"]
                or hashlib.sha256(edited).hexdigest() != asset["edited_sha256"]):
            raise ConfigurationError(ERROR)
        regions = [region["bbox"] for region in asset["regions"]]
        if asset.get("format") == "png":
            verify_rgba_png_preservation(Path(asset["original"]), work / asset["edited"], asset["original_sha256"],
                                         asset["edited_sha256"], dimensions, regions)
            variants = (("source", original), ("edited", edited))
        else:
            if _dimensions(edited) != dimensions:
                raise ConfigurationError(ERROR)
            before = _read_webp(original, dimensions, env, output)
            after = _read_webp(edited, dimensions, env, output)
            width, height = dimensions
            _check_pixels(before, after, width, regions)
            stride = width * 4
            encoded = []
            for variant, pixels in (("source", before), ("edited", after)):
                scanlines = bytearray((stride + 1) * height)
                for row in range(height):
                    offset = row * (stride + 1) + 1
                    scanlines[offset:offset + stride] = pixels[row * stride:(row + 1) * stride]
                encoded.append((variant, _png(scanlines, dimensions)))
            variants = encoded
        ordinal = asset["ordinal"]
        pair = {"ordinal": ordinal}
        for variant, body in variants:
            (output / f"asset-{ordinal:04d}.{variant}.png").write_bytes(body)
            pair[variant + "_sha256"] = hashlib.sha256(body).hexdigest()
        pairs.append(pair)
    _atomic_json(output / "pairs.json", {"task_id": task["task_id"], "pairs": pairs})
    print(json.dumps({"pairs": len(pairs), "preview_dir": output.relative_to(work).as_posix()}))


def _enlarge_region(scanlines: bytearray, width: int, region: list[int]) -> bytes:
    from game_l10n.bound_webp_encode import _png

    x, y, w, h = region
    scale = max(1, min(4, 1200 // max(w, h)))
    source_stride, target_stride = width * 4 + 1, w * scale * 4 + 1
    enlarged = bytearray(target_stride * h * scale)
    for row in range(h):
        start = (y + row) * source_stride + x * 4 + 1
        line = b"\0" + b"".join(scanlines[pos:pos + 4] * scale for pos in range(start, start + w * 4, 4))
        base = row * target_stride * scale
        enlarged[base:base + target_stride * scale] = line * scale
    return _png(enlarged, (w * scale, h * scale))


def _make_revision_crops(work: Path, task: dict) -> None:
    from game_l10n.data_plane_task import _atomic_bytes
    from game_l10n.errors import ConfigurationError
    from game_l10n.image_region_pixels import _decode_png, _MAX_FILE

    binding = task["webp_revision"]
    output = work / binding["crop_root"]
    inventory = work / task["input_image_inventory"]
    body = _read(inventory)
    if (output.resolve() != output or not output.is_relative_to(work) or output.exists()
            or hashlib.sha256(body).hexdigest() != task["input_image_inventory_sha256"]):
        raise ConfigurationError(ERROR)
    assets = json.loads(body)["assets"]
    count = 0
    for asset_num, (asset, prior) in enumerate(zip(assets, binding["failed"], strict=True), 1):
        if asset["id"] != prior["id"]:
            raise ConfigurationError(ERROR)
        dimensions = (asset["width"], asset["height"])
        for role in ("before", "after"):
            path = Path(prior[role])
            if not path.is_relative_to(work):
                raise ConfigurationError(ERROR)
            png = _read(path, _MAX_FILE)
            if hashlib.sha256(png).hexdigest() != prior[role + "_sha256"]:
                raise ConfigurationError(ERROR)
            pixels = _decode_png(png, dimensions)
            for ordinal, region in enumerate(asset["text_regions"], 1):
                _atomic_bytes(output / f"asset-{asset_num:04d}-region-{ordinal:03d}.{role}.png",
                              _enlarge_region(pixels, dimensions[0], region["bbox"]))
                count += 1
    print(json.dumps({"region_crops": count, "preview_dir": output.relative_to(work).as_posix()}))


def _match_approved_transcripts(assets, results):
    wanted = {region["source_text_sha256"] for asset in assets for region in asset["text_regions"]}
    matches = {}
    conflicting = set()
    for row in results:
        if row.review_outcome != "approved" or not row.source or not row.text or row.source == row.text:
            continue
        digest = hashlib.sha256(row.source.encode("utf-8")).hexdigest()
        if digest not in wanted:
            continue
        pair = (row.source, row.text)
        if matches.setdefault(digest, pair) != pair:
            conflicting.add(digest)
    return [
        {"asset_ordinal": n, "region_ordinal": m, "source": matches[digest][0], "text": matches[digest][1]}
        for n, asset in enumerate(assets, 1)
        for m, region in enumerate(asset["text_regions"], 1)
        if (digest := region["source_text_sha256"]) in matches and digest not in conflicting
    ]


def _match_final_display(work: Path, task: dict) -> None:
    from game_l10n.data_plane_task import _atomic_json
    from game_l10n.errors import ConfigurationError
    from game_l10n.formats import read_translation_results
    from game_l10n.tooling import _require_pack_input_binding

    binding = task["webp_revision"]["final_display_matches"]
    source = work / binding["input"]
    output = work / binding["output"]
    inventory = _read(work / task["input_image_inventory"])
    if (output.resolve() != output or not output.is_relative_to(work) or output.exists()
            or source.resolve() != source or not source.is_relative_to(work)
            or _require_pack_input_binding(work, source) != binding["sha256"]
            or hashlib.sha256(inventory).hexdigest() != task["input_image_inventory_sha256"]):
        raise ConfigurationError(ERROR)
    matches = _match_approved_transcripts(json.loads(inventory)["assets"], read_translation_results(source))
    if hashlib.sha256(_read(source, 64 * 1024 * 1024)).hexdigest() != binding["sha256"]:
        raise ConfigurationError(ERROR)
    _atomic_json(output, {"task_id": task["task_id"], "matches": matches})
    print(json.dumps({"exact_approved_matches": len(matches), "match_file": binding["output"]}))


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from game_l10n.data_plane_task import _load_bound_data_plane_relay
    from game_l10n.errors import ConfigurationError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--relay", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--revision-crops", action="store_true")
    mode.add_argument("--match-final-display", action="store_true")
    args = parser.parse_args()
    work = args.workspace.resolve()
    _, task = _load_bound_data_plane_relay(work, (work / args.relay).resolve())
    script = Path(__file__).resolve()
    binding_key = "webp_revision" if args.revision_crops or args.match_final_display else "webp_visual_review"
    if (os.name != "nt" or not task.get(binding_key)
            or not any(row["argv"] == [str(script), *sys.argv[1:]]
                       and row["sha256"] == hashlib.sha256(script.read_bytes()).hexdigest()
                       for row in task.get("offline_processing", []))):
        raise SystemExit(ERROR)
    try:
        if args.match_final_display:
            _match_final_display(work, task)
        elif args.revision_crops:
            _make_revision_crops(work, task)
        else:
            _make_pairs(work, task)
    except (ConfigurationError, OSError, ValueError, KeyError, TypeError):
        raise SystemExit(ERROR) from None


if __name__ == "__main__":
    main()
