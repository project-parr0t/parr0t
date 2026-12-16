"""MZ SDK command surface, using the current engine-neutral Core."""
from __future__ import annotations
import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from types import SimpleNamespace
from uuid import uuid4

from .errors import ConfigurationError
from .formats import read_segments
from .store import stable_hash
from .control_plane import require_control_plane_ready
from .workspace import load_config, require_sdk_activation
from .cli import _path_in_workspace, _load_bound_data_plane_relay, _read_missing_dialogue_cohort
from .data_plane_task import (EXTRACTOR_PREPARATION_PURPOSE, ENGINE_MEDIA_BINDINGS_PURPOSE,
    data_plane_receipt_path, current_data_plane_receipt, _active_data_plane_dir, _digest, _relative)

def _sealed_mz_common_event_audit(work_dir, relay_path):
    from .cli import _sealed_sdk_operation
    task, report, _ = _sealed_sdk_operation(work_dir, relay_path)
    if "mz_common_event_audit" not in task["sdk_operation"]["payload"]:
        raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_RECEIPT_REQUIRED")
    return {**task, **task["sdk_operation"]["payload"]}, report


def cmd_mz_common_event_audit_status(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    _, report = _sealed_mz_common_event_audit(
        work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True),
    )
    print(json.dumps({key: report[key] for key in ("counts", "callers", "catalog", "comment_consumers")
                      if key in report}))
    return 0

def cmd_measure_missing_dialogue_reuse(args: argparse.Namespace) -> int:
    from .mz_reviewed_package_audit import _dialogue_reuse_counts

    work_dir = Path(args.workspace).resolve()
    cohort = _read_missing_dialogue_cohort(
        work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True),
    )
    source = _path_in_workspace(work_dir, args.context_workset, must_exist=True)
    payload = json.loads(source.read_bytes())
    if (payload.get("schema") != "parr0t.context-qualified-workset.v1"
            or payload.get("adjacency") != "bound"):
        raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_INVALID")
    print(json.dumps(_dialogue_reuse_counts(read_segments(source), cohort["targets"])))
    return 0

def _cmd_select_residual_japanese_workset(args: argparse.Namespace) -> int:
    from .data_plane_task import _atomic_json
    from .mz_reviewed_package_audit import _residual_seed_rows
    from .native_followup import verified_native_translation_sources

    work_dir = Path(args.workspace).resolve()
    cohort = _read_missing_dialogue_cohort(
        work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True),
    )
    output = _path_in_workspace(work_dir, args.output)
    if not cohort.get("surface_groups") or output.suffix != ".json" or output.exists():
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")

    def qualified_worksets():
        for value in args.qualified_workset:
            path = _path_in_workspace(work_dir, value, must_exist=True)
            payload = json.loads(path.read_bytes())
            if payload.get("schema") != "parr0t.context-qualified-workset.v1" or payload.get("adjacency") != "bound":
                raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_INVALID")
            yield read_segments(path)

    retained = {}
    for value in args.previous_native_pass:
        manifest = _path_in_workspace(work_dir, value, must_exist=True)
        for target, source in verified_native_translation_sources(work_dir, manifest).items():
            if target in retained and retained[target] != source:
                raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_SOURCE_CHANGED")
            retained[target] = source
    seeds, reused = _residual_seed_rows(cohort, qualified_worksets(), retained)
    if seeds:
        _atomic_json(output, {
            "schema": "parr0t.context-qualified-workset.v1",
            "adjacency": "bound",
            "residual_cohort_sha256": cohort["sha256"],
            "segments": [asdict(row) for row in seeds],
        })
    print(json.dumps({"targets": len(seeds), "reused_surfaces": reused,
                      "remaining_surfaces": len(cohort["surface_groups"]) - reused - len(seeds),
                      "input": output.relative_to(work_dir).as_posix() if seeds else None}))
    return 0

def cmd_mz_reviewed_package_audit_status(args):
    from .cli import _sealed_sdk_operation
    work = Path(args.workspace).resolve()
    _, report, _ = _sealed_sdk_operation(work, _path_in_workspace(work, args.relay, must_exist=True))
    print(json.dumps(report))
    return 0

def _rpg_maker_mz_media_seeds(
    work_dir: Path, relay_path: Path, activation: dict[str, Any],
) -> list[Path]:
    """Bind the engine's media registries without walking or opening the source tree."""
    target = activation.get("target", {})
    if target.get("engine") != "rpg-maker-mz":
        raise ConfigurationError("E_ENGINE_MEDIA_SEED_SDK_MISMATCH")
    role = "image_ui_inventory"
    stage = data_plane_receipt_path(work_dir, role).parent
    if relay_path.resolve() != _active_data_plane_dir(stage) / "relay.json":
        raise ConfigurationError("E_ENGINE_MEDIA_SEED_CANDIDATES_REQUIRED")
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    public = current_data_plane_receipt(work_dir, role)
    if (not public or public["status"] not in {"success", "partial"}
            or json.loads((stage / "receipt.json").read_bytes())["task_id"] != relay["task_id"]
            or task.get("purpose") or task["sdk_activation"].get("target") != target
            or not task.get("input_image_candidates")):
        raise ConfigurationError("E_ENGINE_MEDIA_SEED_CANDIDATES_REQUIRED")
    roots = [Path(value) for value in task["source_roots"]]
    locations = set()
    for entry in task["bound_local_assets"]:
        asset = Path(entry["path"])
        for root in roots:
            if not asset.is_relative_to(root):
                continue
            for i, part in enumerate(asset.relative_to(root).parts[:-1]):
                if part.casefold() in {"img", "fonts"}:
                    locations.add(root.joinpath(*asset.relative_to(root).parts[:i]))
    matched = []
    for base in sorted(locations):
        required = [base / "data/System.json", base / "js/rmmz_core.js"]
        if not all(path.resolve() == path and path.is_file() for path in required):
            continue
        core_text = (base / "js/rmmz_core.js").read_text(encoding="utf-8-sig")
        name_match = re.search(r"""Utils\.RPGMAKER_NAME\s*=\s*(['"])([^'"]+)\1""", core_text)
        if name_match and name_match.group(2) != "MZ":
            continue
        ver_match = re.search(r"""Utils\.RPGMAKER_VERSION\s*=\s*(['"])([^'"]+)\1""", core_text)
        if ver_match and ver_match.group(2).split(".")[:2] != ["1", "8"]:
            continue
        optional_names = (
            "index.html",
            "js/plugins.js",
            "js/rmmz_managers.js",
            "js/rmmz_objects.js",
            "js/rmmz_windows.js",
            "fonts/gamefont.css",
        )
        seeds = list(required)
        for name in optional_names:
            candidate = base / name
            if candidate.resolve() == candidate and candidate.is_file():
                seeds.append(candidate)
        fonts_dir = base / "fonts"
        try:
            system_doc = json.loads((base / "data/System.json").read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            system_doc = None
        advanced = system_doc.get("advanced") if isinstance(system_doc, dict) else None
        if isinstance(advanced, dict):
            for role in ("mainFontFilename", "numberFontFilename"):
                filename = advanced.get(role)
                if (isinstance(filename, str) and filename and "/" not in filename
                        and "\\" not in filename and Path(filename).name == filename):
                    font_path = fonts_dir / filename
                    if font_path.resolve() == font_path and font_path.is_file():
                        seeds.append(font_path)
        gamefont = fonts_dir / "gamefont.css"
        if gamefont.resolve() == gamefont and gamefont.is_file():
            try:
                css_text = gamefont.read_bytes().decode("utf-8-sig")
            except (OSError, UnicodeDecodeError):
                css_text = ""
            for url_match in re.finditer(r"""url\(\s*(['"]?)([^)'"\r\n]+)\1\s*\)""", css_text, re.IGNORECASE):
                raw_ref = url_match.group(2).strip()
                if not raw_ref or re.match(r"^(?:data|https?):", raw_ref, re.IGNORECASE):
                    continue
                ref = raw_ref.split("?", 1)[0].split("#", 1)[0].strip()
                if not ref or "\\" in ref or ":" in ref:
                    continue
                posix_ref = PurePosixPath(ref)
                if posix_ref.is_absolute() or not posix_ref.parts or ".." in posix_ref.parts:
                    continue
                font_path = fonts_dir.joinpath(*posix_ref.parts)
                if font_path.resolve() == font_path and font_path.is_relative_to(fonts_dir) and font_path.is_file():
                    seeds.append(font_path)
        matched.append(list(dict.fromkeys(seeds)))
    if len(matched) != 1:
        raise ConfigurationError("E_ENGINE_MEDIA_SEED_ROOT_UNRESOLVED")
    return matched[0]

def prepare_options(work_dir, arguments, config, activation):
    if activation.get("target", {}).get("engine") != "rpg-maker-mz":
        raise ConfigurationError("E_MZ_OPERATION_SDK_MISMATCH")
    args = SimpleNamespace(**arguments)
    purpose = args.purpose or ""
    family = getattr(args, "display_repair_family", None)
    pack_audit = getattr(args, "audit_reviewed_mz_package_from", None)
    if not pack_audit and (args.audit_reviewed_mz_package_scope or args.audit_reviewed_mz_package_sha256):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
    if pack_audit:
        from .data_plane_task import VERIFIED_PARTIAL_PACKAGE_PURPOSE, _data_plane_relay_receipt_path
        from .mz_reviewed_package_audit import SLICES

        scope = args.audit_reviewed_mz_package_scope
        digest = args.audit_reviewed_mz_package_sha256
        residual = scope == "residual_japanese"
        if (purpose != EXTRACTOR_PREPARATION_PURPOSE or not args.verify_prepared_display_drivers
                or scope not in SLICES or not digest or getattr(args, "audit_mz_common_events_from", None)
                or (residual and not args.stage_missing_dialogue_cohort)):
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
        relay, task = _load_bound_data_plane_relay(
            work_dir, _path_in_workspace(work_dir, pack_audit, must_exist=True),
        )
        receipt = json.loads(_data_plane_relay_receipt_path(work_dir, relay, task).read_bytes())
        binding = task.get("verified_partial_package", {})
        if (task.get("purpose") != VERIFIED_PARTIAL_PACKAGE_PURPOSE
                or not (binding.get("reviewed_only") is True or (residual and binding.get("user_accepted")))
                or task["sdk_activation"].get("target", {}).get("engine") != "rpg-maker-mz"
                or receipt.get("task_id") != task["task_id"] or receipt.get("status") != "success"
                or receipt.get("execution", {}).get("complete") is not True
                or receipt.get("artifact_paths") != [task["output_artifact"]]):
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
        artifact = _path_in_workspace(work_dir, task["output_artifact"], must_exist=True)
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != digest:
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
        config = {**config, "_audit_mz_reviewed_package": {
            "scope": scope, "package": task["output_artifact"], "package_sha256": digest,
            "inventory": binding["inventory"], "inventory_sha256": binding["inventory_sha256"],
            "stage_missing_dialogue": args.stage_missing_dialogue_cohort,
            "source_roots": task["source_roots"],
        }}
    elif getattr(args, "stage_missing_dialogue_cohort", False):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
    if media_relay := getattr(args, "audit_mz_common_events_from", None):
        if not args.prepare_display_inventory or not args.verify_prepared_display_drivers:
            raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_REQUIRES_DETERMINISTIC_PREPARATION")
        from .data_plane_task import _data_plane_relay_receipt_path

        media_path = _path_in_workspace(work_dir, media_relay, must_exist=True)
        bound_relay, media = _load_bound_data_plane_relay(work_dir, media_path)
        receipt = json.loads(_data_plane_relay_receipt_path(work_dir, bound_relay, media).read_bytes())
        if (media.get("purpose") != ENGINE_MEDIA_BINDINGS_PURPOSE
                or media["sdk_activation"].get("target", {}).get("engine") != "rpg-maker-mz"
                or receipt.get("task_id") != media["task_id"]
                or not receipt.get("execution", {}).get("complete")
                or receipt.get("status") not in {"success", "partial"}
                or media["output_artifact"] not in receipt.get("artifact_paths", [])):
            raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_MEDIA_BINDING")
        candidates = [row for row in media["bound_local_assets"]
                      if Path(row["path"]).as_posix().endswith("/data/System.json")]
        if len(candidates) != 1:
            raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_MEDIA_BINDING")
        config = {**config, "_audit_mz_common_events": {
            **candidates[0], "trace_callers": args.trace_mz_numeric_callers,
            "trace_comment_consumers": args.trace_mz_comment_consumers,
        }}
        if args.compare_mz_attested_inventory:
            state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
            inputs = state["constraint_inputs"][:2]
            if (state.get("schema") != "parr0t.inventory-attestation.v1"
                    or [item["path"] for item in inputs] != [state["primary_path"], state["independent_path"]]
                    or any(set(item) != {"path", "sha256"} for item in inputs)):
                raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_INVENTORY_BINDING")
            config["_audit_mz_common_events"]["inventory_bindings"] = inputs
    elif (getattr(args, "trace_mz_numeric_callers", False) or getattr(args, "compare_mz_attested_inventory", False)
          or getattr(args, "trace_mz_comment_consumers", False)):
        raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_MEDIA_BINDING")
    if correction_audit := getattr(args, "repair_mz_comment_overcapture_from", None):
        if not args.prepare_display_inventory or args.verify_prepared_display_drivers or family:
            raise ConfigurationError("E_MZ_COMMENT_REPAIR_REQUIRES_ISOLATED_PREPARATION")
        audit_relay = _path_in_workspace(work_dir, correction_audit, must_exist=True)
        audit, report = _sealed_mz_common_event_audit(work_dir, audit_relay)
        state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
        slots = report.get("catalog", {})
        primary, independent = slots.get("primary", {}), slots.get("independent", {})
        count = primary.get("operand_slots", {}).get("408:0", {}).get("occurrences", 0)
        other = independent.get("operand_slots", {}).get("408:0", {}).get("occurrences", 0)
        same_operand = primary.get("active_same_operand_comment_projection_rows", 0)
        unresolved = primary.get("projection_constraints", 0)
        consumer_evidence = report.get("comment_consumer_evidence_sha256")
        stale_peers = primary.get("active_projection_with_non_display_peer", 0)
        if (count != other
                or same_operand != independent.get("active_same_operand_comment_projection_rows", 0)
                or unresolved != independent.get("projection_constraints", 0)
                or stale_peers != independent.get("active_projection_with_non_display_peer", 0)
                or not (count or stale_peers or (unresolved and consumer_evidence))
                or audit["mz_common_event_audit"].get("inventory_bindings") != state["constraint_inputs"][:2]):
            raise ConfigurationError("E_MZ_COMMENT_REPAIR_STALE_AUDIT")
        config = {**config, "_mz_comment_overcapture": {
            "report": audit["output_artifact"], "source_sha256": report["source_sha256"],
            "report_sha256": hashlib.sha256((work_dir / audit["output_artifact"]).read_bytes()).hexdigest(),
            "opcode": 408, "argument_index": 0, "observed_rows_per_method": count,
            "same_operand_projection_rows_per_method": same_operand,
            "projection_constraints_per_method": unresolved,
            "consumer_evidence_sha256": consumer_evidence,
            "active_non_display_peer_rows_per_method": stale_peers,
        }}
    elif map_audit := getattr(args, "repair_mz_map_projection_origins_from", None):
        if not args.prepare_display_inventory or args.verify_prepared_display_drivers or family:
            raise ConfigurationError("E_MZ_MAP_PROJECTION_REQUIRES_ISOLATED_PREPARATION")
        audit, report = _sealed_mz_common_event_audit(
            work_dir, _path_in_workspace(work_dir, map_audit, must_exist=True),
        )
        state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
        catalog = report.get("catalog", {})
        keys = ("projection_constraints", "projection_error_wrong_origin", "pending_map_origins")
        counts = [catalog.get(role, {}).get(key, 0)
                  for role in ("primary", "independent") for key in keys]
        if (not counts[0] or len(set(counts)) != 1
                or audit["mz_common_event_audit"].get("inventory_bindings") != state["constraint_inputs"][:2]):
            raise ConfigurationError("E_MZ_MAP_PROJECTION_STALE_AUDIT")
        config = {**config, "_mz_map_projection_origin": {
            "report": audit["output_artifact"],
            "report_sha256": hashlib.sha256((work_dir / audit["output_artifact"]).read_bytes()).hexdigest(),
            "projection_constraints_per_method": counts[0],
        }}
    elif script_audit := getattr(args, "repair_mz_residual_script_origins_from", None):
        if not args.prepare_display_inventory or args.verify_prepared_display_drivers or family:
            raise ConfigurationError("E_MZ_SCRIPT_ORIGINS_REQUIRES_ISOLATED_PREPARATION")
        audit, report = _sealed_mz_common_event_audit(
            work_dir, _path_in_workspace(work_dir, script_audit, must_exist=True),
        )
        state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
        catalog = report.get("catalog", {})
        primary, independent = (catalog.get(role, {}).get("residual_witnesses", {})
                                for role in ("primary", "independent"))
        if (not primary or primary != independent or "other" in primary
                or any(item["records"] != item["script_asset"] or not item["records"] for item in primary.values())
                or audit["mz_common_event_audit"].get("inventory_bindings") != state["constraint_inputs"][:2]):
            raise ConfigurationError("E_MZ_SCRIPT_ORIGINS_STALE_AUDIT")
        config = {**config, "_mz_residual_script_origins": {
            "report": audit["output_artifact"],
            "report_sha256": hashlib.sha256((work_dir / audit["output_artifact"]).read_bytes()).hexdigest(),
            "witness_counts_per_method": {reason: item["records"] for reason, item in primary.items()},
        }}
    payload = {key.removeprefix("_"): value for key, value in config.items()
               if key in {"_audit_mz_common_events", "_audit_mz_reviewed_package", "_mz_comment_overcapture",
                          "_mz_map_projection_origin", "_mz_residual_script_origins"}}
    # Preserve the task payload vocabulary inside the SDK, not in Core dispatch.
    if "audit_mz_common_events" in payload:
        payload["mz_common_event_audit"] = payload.pop("audit_mz_common_events")
    if "audit_mz_reviewed_package" in payload:
        payload["mz_reviewed_package_audit"] = payload.pop("audit_mz_reviewed_package")
    requirements = []
    if args.prepare_display_inventory:
        requirements.append("for_rpg_maker_mz_include_bound_map_events_common_events_troops_database_ui_and_actual_plugin_or_script_display_routes")
    if getattr(args, "verify_locale_display_coverage", False):
        requirements.append("for_rpg_maker_mz_follow_exact_active_engine_message_and_choice_consumers_to_bound_map_common_event_troop_or_custom_stores")
    comment = config.get("_mz_comment_overcapture", {})
    mapped = config.get("_mz_map_projection_origin", {})
    scripts = config.get("_mz_residual_script_origins", {})
    count = mapped.get("projection_constraints_per_method", 0) or (
        comment.get("projection_constraints_per_method", 0)
        if comment.get("consumer_evidence_sha256") or comment.get("active_non_display_peer_rows_per_method") else 0)
    result = {"payload": payload, "requirements": requirements,
              "repair_scope": {"projection_constraints": count, "required": bool(comment or mapped or scripts)}}
    if "mz_common_event_audit" in payload:
        result["artifact_name"] = "common-event-counts.json"
    if "mz_reviewed_package_audit" in payload:
        result["artifact_name"] = "reviewed-package-audit.json"
    if getattr(args, "rpg_maker_mz_media_from", None):
        if args.worker_role != "image_ui_inventory" or purpose != ENGINE_MEDIA_BINDINGS_PURPOSE:
            raise ConfigurationError("E_ENGINE_MEDIA_SEED_CANDIDATES_REQUIRED")
        result["inspection_assets"] = [str(path) for path in _rpg_maker_mz_media_seeds(
            work_dir, _path_in_workspace(work_dir, args.rpg_maker_mz_media_from, must_exist=True), activation)]
    payload["repair_config"] = {key: config[key] for key in (
        "_mz_comment_overcapture", "_mz_map_projection_origin", "_mz_residual_script_origins") if key in config}
    result["standalone"] = bool(payload.get("mz_common_event_audit") or payload.get("mz_reviewed_package_audit"))
    return result


def repair_policy(config, private_payload):
    focused_map = config.get("_mz_map_projection_origin") or {}
    focused_script = config.get("_mz_residual_script_origins") or {}
    if comment_repair := config.get("_mz_comment_overcapture"):
        if "display_adapter_repair" not in private_payload:
            raise ConfigurationError("E_MZ_COMMENT_REPAIR_REQUIRES_BOUND_INVENTORIES")
        private_payload["display_adapter_repair"]["comment_overcapture"] = comment_repair
        private_payload["requirements"].extend([
            "audit_the_common_events_opcode_408_argument_0_rows_named_by_the_bound_physical_report_first_do_not_repeat_other_residual_families",
            "prove_the_active_engine_command_108_408_comment_semantics_and_trace_exact_active_plugin_and_local_script_consumers_without_executing_them",
            "build_independent_forward_consumer_and_backward_display_sink_evidence_using_the_loaded_registry_and_exact_comment_command_owners",
            "if_any_comment_reaches_display_keep_its_exact_render_projection_and_keep_unresolved_consumers_pending_do_not_blanket_classify_all_comment_rows",
            "correct_both_display_extractors_to_keep_comment_storage_unmodified_and_require_positive_render_proof_before_emitting_it",
            "wire_independent_evidence_into_the_existing_deterministic_reconciler_and_emit_content_bound_scope_correction_keeping_historical_ids_sources_and_order",
            "add_synthetic_non_display_and_custom_rendered_comment_cases_to_existing_bound_checks",
            "produce_no_new_translations_or_patch_during_scope_correction",
        ])
        if comment_repair["same_operand_projection_rows_per_method"]:
            private_payload["requirements"].extend([
                "the_audited_active_projection_rows_share_the_same_physical_comment_operands_as_historical_rows",
                "a_second_id_on_the_same_operand_is_not_a_render_sink_prove_an_actual_player_visible_consumer_and_a_separate_renderer_application_binding",
                "for_comment_consumed_only_as_control_retire_the_exact_reintroduced_ids_with_independent_proof_and_preserve_both_generations_of_physical_rows_in_the_lineage",
                "where_the_consumer_is_unknown_keep_a_concrete_pending_binding_instead_of_recreating_the_same_projection",
                "classify_shared_comment_consumers_once_then_apply_exact_occurrence_witnesses_to_the_cached_pair",
                "target_the_reintroduced_comment_projection_family_in_the_cached_reconciler_do_not_rescan_all_events_or_repeat_unrelated_residual_checks",
                "add_a_synthetic_duplicate_id_same_comment_operand_regression_and_a_separate_actual_render_consumer_case",
            ])
        if comment_repair["consumer_evidence_sha256"] and comment_repair["projection_constraints_per_method"]:
            private_payload["requirements"].extend([
                "do_not_generate_another_projection_alias_or_rebuild_the_inventory_pair",
                "use_the_bound_runtime_root_and_match_the_active_plugin_registry_and_its_exact_script_bytes_to_the_sealed_consumer_evidence",
                "start_with_the_exact_script_with_both_explicit_comment_and_message_sink_markers_then_trace_general_event_list_readers_and_opaque_loaders",
                "lexical_cooccurrence_is_not_dataflow_never_classify_by_markers_alone",
                "resolve_only_existing_pending_chains_whose_preserved_historical_origin_is_common_events_opcode_408_operand_0",
                "leave_other_pending_projection_families_unchanged",
                "resolve_a_chain_using_independent_evidence_only_for_control_only_use_or_a_real_distinct_application_site_not_the_raw_comment_operand",
                "if_the_active_plugins_do_not_support_a_deterministic_proof_keep_exact_unresolved_chains_and_do_not_publish_false_success_or_repeat_an_unchanged_reconciliation",
            ])
        if comment_repair["active_non_display_peer_rows_per_method"]:
            private_payload["requirements"].extend([
                "the_bound_audit_counts_still_active_projection_rows_sharing_exact_source_and_recorded_origin_with_independently_proven_non_display_rows",
                "start_from_the_existing_two_cached_inventory_documents_and_successful_comment_consumer_proof_do_not_rescan_the_game_or_repeat_the_proof",
                "only_retire_a_peer_after_the_bound_sdk_application_runner_proves_it_has_no_distinct_player_visible_application_site_and_the_saved_two_proofs_cover_the_same_runtime_operand",
                "correct_the_historical_comment_origin_and_its_existing_alias_links_consistently_in_both_inventories_preserve_all_ids_original_source_and_relative_order",
                "do_not_add_or_generate_any_replacement_row_or_alias_this_attempt",
                "apply_the_targeted_cached_reconciler_rule_only_to_the_proven_comment_family_leave_the_other_projection_constraints_and_residual_route_families_unchanged",
                "add_one_regression_for_a_stale_active_peer_and_one_for_a_genuine_separate_display_site_that_must_not_be_retired",
            ])
    if focused_map:
        repair = private_payload.get("display_adapter_repair")
        if repair is None:
            raise ConfigurationError("E_MZ_MAP_PROJECTION_REQUIRES_BOUND_INVENTORIES")
        repair["map_projection_origin"] = focused_map
        private_payload["requirements"].extend([
            "exclusive_scope_existing_map_projection_wrong_origin_constraints_in_both_bound_documents",
            "start_from_the_existing_failed_projection_reference_and_active_binding_not_from_new_inventory_or_text_discovery",
            "trace_each_reference_through_any_historical_alias_to_the_original_physical_operand_and_actual_sdk_application_site",
            "fix_the_origin_reference_only_when_two_current_independent_proofs_confirm_the_original_site_do_not_repoint_by_repeated_source_text",
            "if_a_retained_historical_alias_is_not_a_distinct_render_site_prove_its_ineligibility_and_keep_the_original_id_and_order",
            "keep_distinct_actual_map_render_sites_separate_keep_unresolved_conflicts_pending",
            "do_not_generate_replacement_aliases_or_change_unrelated_common_event_or_residual_families",
            "implement_only_a_cached_reconciler_rule_and_verify_with_two_distinct_origins_and_a_valid_historical_alias_fixture",
        ])
    if script_repair := focused_script:
        repair = private_payload.get("display_adapter_repair")
        if repair is None or any(
            repair["residual_summary"].get(role, {}).get("pending_display_reason_counts")
            != script_repair["witness_counts_per_method"] for role in ("primary", "independent")
        ):
            raise ConfigurationError("E_MZ_SCRIPT_ORIGINS_REQUIRES_BOUND_INVENTORIES")
        repair["residual_script_origin"] = script_repair
        private_payload["requirements"].extend([
            "verify_actual_cached_witness_resolution_counts_rather_than_relying_on_parser_fixture_success",
            "resolve_the_exact_bound_cached_script_witnesses_as_one_cohort_grouped_by_loaded_script_handler_and_final_renderer_not_by_old_reason_label",
            "bind_each_witness_to_its_actual_loaded_registry_or_explicit_runtime_loader_before_drawing_any_conclusion",
            "trace_sink_arguments_back_to_authored_text_existing_covered_values_control_or_user_supplied_data_or_a_named_missing_runtime_producer",
            "replace_only_obsolete_pending_records_in_the_actual_cached_reconciler_execution_path_after_independent_positive_or_non_display_proof",
            "exercise_both_exact_bound_cached_witness_processing_paths_with_an_unchanged_witness_and_a_resolved_replacement_not_only_a_parser_fixture",
            "if_no_witness_can_be_resolved_do_not_rewrite_or_reconcile_an_identical_pair_keep_only_concrete_categorical_blocker_evidence",
            "do_not_generate_duplicate_aliases_or_alter_the_proven_map_and_comment_scope_history",
        ])



def bind_task(work_dir, task, inspection_assets):
    from .coverage import require_inventory_attestation
    from .tooling import _require_pack_input_binding
    from .data_plane_task import is_within
    private_payload = {**task, **task["sdk_operation"]["payload"], "requirements": []}
    config = load_config(work_dir)
    sdk_activation = task["sdk_activation"]
    purpose = task.get("purpose", "")
    roots = task["source_roots"]
    artifact = work_dir / task["output_artifact"]
    inspection_assets = [Path(path) for path in inspection_assets]
    repair_policy(private_payload.get("repair_config", {}), private_payload)
    private_payload.setdefault("offline_processing", [])
    font_script = str(Path(__file__).with_name("windows_mz_font_overlay.py").resolve())
    if any(Path(binding["argv"][0]).name == "windows_mz_font_overlay.py" and binding["argv"][0] != font_script
           for binding in private_payload["offline_processing"]):
        raise ConfigurationError("E_MZ_FONT_OVERLAY_NOT_BOUND")
    if any(binding["argv"][0] == font_script for binding in private_payload["offline_processing"]):
        from .tooling import _require_pack_input_binding

        if (purpose != ENGINE_MEDIA_BINDINGS_PURPOSE
                or (sdk_activation or {}).get("target", {}).get("engine") != "rpg-maker-mz"):
            raise ConfigurationError("E_MZ_FONT_OVERLAY_NOT_BOUND")
        completion = json.loads((work_dir / ".game-l10n/completion-attestation.json").read_bytes())
        final_path = Path(completion["result_artifact"]["path"])
        private_payload["windows_mz_font_overlay"] = {
            "result_path": str(final_path), "result_sha256": _require_pack_input_binding(work_dir, final_path),
            "report": _relative(work_dir, artifact.with_suffix(".font-overlay.json")),
        }
        private_payload["requirements"].extend([
            "run_bound_windows_mz_font_overlay_using_exact_python_executable_then_-I_-B_then_complete_offline_processing_argv",
            "include_the_font_overlay_report_in_artifact_paths_only_if_the_bound_offline_command_staged_it",
            "the_overlay_is_a_private_value_only_delta_for_pack_not_an_install_or_layout_approval",
        ])
        if any("--synthetic-layout" in binding["argv"][1:]
               for binding in private_payload["offline_processing"] if binding["argv"][0] == font_script):
            private_payload["requirements"].append(
                "collect_static_windows_typography_fixture_counts_keep_dynamic_layout_and_real_runtime_unverified"
            )
        if any("--verify-locale-merge" in binding["argv"][1:]
               for binding in private_payload["offline_processing"] if binding["argv"][0] == font_script):
            from .coverage import _inventory_document
            from .image_localization import _safe_relative

            state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
            inventory_path = Path(state["primary_path"]).resolve()
            if not is_within(inventory_path, work_dir):
                raise ConfigurationError("E_MZ_FONT_PACK_BINDING_MISMATCH")
            require_inventory_attestation(work_dir, inventory_path, config=config)
            document = _inventory_document(inventory_path)
            catalogs = {}
            for row in document.payload["coverage"]["source_bindings"]:
                relative = _safe_relative(row["relative_path"])
                order = row["source_root_index"]
                if type(order) is not int or not 0 <= order < len(roots):
                    raise ConfigurationError("E_MZ_FONT_PACK_BINDING_MISMATCH")
                path = Path(roots[order]) / relative
                if path.resolve() != path or path in catalogs or _digest(path) != row["sha256"]:
                    raise ConfigurationError("E_MZ_FONT_PACK_BINDING_MISMATCH")
                catalogs[path] = row["sha256"]
            if not catalogs:
                raise ConfigurationError("E_MZ_FONT_PACK_BINDING_MISMATCH")
            manifest = (sdk_activation.get("workspace_tools") or {}).get("manifest", [])
            apply_tools = {"locale_apply.py", "locale_inventory_primary.py", "locale_inventory_independent.py", "mz_adapter.py"}
            tool_hashes = {row["path"]: row["sha256"] for row in manifest if row["path"] in apply_tools}
            if tool_hashes.keys() != apply_tools:
                raise ConfigurationError("E_MZ_FONT_PACK_BINDING_MISMATCH")
            private_payload["windows_mz_font_overlay"]["locale_merge"] = {
                "inventory": _relative(work_dir, inventory_path), "inventory_sha256": document.sha256,
                "tools": tool_hashes,
            }
            inspection_assets = list(dict.fromkeys([*inspection_assets, *catalogs]))
            private_payload["requirements"].append(
                "run_the_bound_locale_and_font_byte_roundtrip_without_game_mutation_skip_manual_catalog_reads;"
                "report_counts_only_this_is_not_a_complete_patch_or_image_approval"
            )
    payload = dict(task["sdk_operation"]["payload"])
    policy = private_payload.get("display_adapter_repair", {})
    if private_payload.get("repair_config"):
        payload["display_adapter_repair"] = {key: policy[key] for key in (
            "comment_overcapture", "map_projection_origin", "residual_script_origin") if key in policy}
        private_payload["requirements"].append("apply_the_bound_sdk_operation_payload_display_adapter_repair_policy_to_the_existing_cached_inventory_pair")
    if "windows_mz_font_overlay" in private_payload:
        payload["windows_mz_font_overlay"] = private_payload["windows_mz_font_overlay"]
    return {"payload": payload, "requirements": private_payload["requirements"],
            "inspection_assets": [str(path) for path in inspection_assets]}


def main(argv=None):
    from . import cli as core
    parser = core.build_parser()
    sub = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    data_plane_prepare = sub.choices["prepare-data-plane-task"]
    data_plane_prepare.add_argument("--audit-mz-common-events-from", metavar="MEDIA_RELAY",
                                    help="Independently count physical CommonEvents dialogue operands in an isolated relay")
    data_plane_prepare.add_argument("--trace-mz-numeric-callers", action="store_true",
                                    help="Trace explicit CommonEvents links from fixed and registered engine sources")
    data_plane_prepare.add_argument("--trace-mz-comment-consumers", action="store_true",
                                    help="Triage candidate active comment consumers without running scripts")
    data_plane_prepare.add_argument("--compare-mz-attested-inventory", action="store_true",
                                    help="Compare exact sealed catalog accounting to physical CommonEvents operand types")
    data_plane_prepare.add_argument("--audit-reviewed-mz-package-from", metavar="SEALED_PACK_RELAY")
    data_plane_prepare.add_argument("--audit-reviewed-mz-package-sha256")
    from .mz_reviewed_package_audit import SLICES as reviewed_package_audit_scopes

    data_plane_prepare.add_argument("--audit-reviewed-mz-package-scope", choices=reviewed_package_audit_scopes)
    data_plane_prepare.add_argument("--stage-missing-dialogue-cohort", action="store_true")
    mz_repairs = data_plane_prepare.add_mutually_exclusive_group()
    mz_repairs.add_argument("--repair-mz-comment-overcapture-from", metavar="AUDIT_RELAY",
                            help="Repair only independently proven MZ comment overcapture from a sealed audit")
    mz_repairs.add_argument("--repair-mz-map-projection-origins-from", metavar="AUDIT_RELAY",
                            help="Repair only exact map projection origin disagreements from a sealed audit")
    mz_repairs.add_argument("--repair-mz-residual-script-origins-from", metavar="AUDIT_RELAY",
                            help="Reconcile a sealed residual cohort by actual loaded script producer and renderer")
    media_seed = next(group for group in data_plane_prepare._mutually_exclusive_groups
                      if any("--inspection-asset" in action.option_strings for action in group._group_actions))
    media_seed.add_argument("--rpg-maker-mz-media-from", metavar="IMAGE_RELAY",
                            help="Bind registries from the exact RPG Maker MZ root of a sealed image candidate relay")
    mz_audit_status = sub.add_parser("mz-common-event-audit-status", help="Read only sealed numeric MZ audit metadata")
    mz_audit_status.add_argument("--workspace", required=True)
    mz_audit_status.add_argument("--relay", required=True)
    mz_audit_status.set_defaults(func=cmd_mz_common_event_audit_status)

    mz_reviewed_audit = sub.add_parser("mz-reviewed-package-audit-status", help="Read only sealed reviewed ZIP coverage counts")
    mz_reviewed_audit.add_argument("--workspace", required=True)
    mz_reviewed_audit.add_argument("--relay", required=True)
    mz_reviewed_audit.set_defaults(func=cmd_mz_reviewed_package_audit_status)
    residual_workset = sub.add_parser(
        "select-residual-japanese-workset", help="Stage one context-qualified seed per exact residual string",
    )
    residual_workset.add_argument("--workspace", required=True)
    residual_workset.add_argument("--relay", required=True)
    residual_workset.add_argument("--qualified-workset", action="append", required=True)
    residual_workset.add_argument("--previous-native-pass", action="append", default=[])
    residual_workset.add_argument("--output", required=True)
    residual_workset.set_defaults(func=_cmd_select_residual_japanese_workset)

    reuse = sub.add_parser("measure-missing-dialogue-reuse", help="Count strict CommonEvents context matches only")
    reuse.add_argument("--workspace", required=True)
    reuse.add_argument("--relay", required=True, help="Sealed CommonEvents omission audit")
    reuse.add_argument("--context-workset", required=True)
    reuse.set_defaults(func=cmd_measure_missing_dialogue_reuse)
    stage = sub.add_parser("stage-mz-operations", help="Stage this local MZ SDK operation implementation before activation")
    stage.add_argument("--workspace", required=True)
    stage.set_defaults(func=cmd_stage_operations)
    args = parser.parse_args(argv)
    if args.func is core.cmd_prepare_data_plane_task:
        work = Path(args.workspace).resolve()
        names = ("audit_mz_common_events_from", "audit_reviewed_mz_package_from", "rpg_maker_mz_media_from",
                 "repair_mz_comment_overcapture_from", "repair_mz_map_projection_origins_from",
                 "repair_mz_residual_script_origins_from", "trace_mz_numeric_callers", "trace_mz_comment_consumers",
                 "compare_mz_attested_inventory", "stage_missing_dialogue_cohort", "audit_reviewed_mz_package_scope",
                 "audit_reviewed_mz_package_sha256", "prepare_display_inventory", "verify_locale_display_coverage")
        font = False
        if args.offline_processing:
            rows = json.loads(_path_in_workspace(work, args.offline_processing, must_exist=True).read_bytes())
            font = any(Path(row["argv"][0]).name == "windows_mz_font_overlay.py" for row in rows)
        if font or any(getattr(args, key, None) for key in names):
            path = work / ".game-l10n/sdk-requests" / (uuid4().hex + ".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            arguments = {key: value for key, value in vars(args).items() if key != "func"}
            path.write_text(json.dumps({"operation": "mz-task", "payload": {"arguments": arguments}}), encoding="utf-8")
            args.sdk_request = str(path)
    return args.func(args)


def cmd_stage_operations(args):
    import shutil
    work = Path(args.workspace).resolve()
    from .workspace import require_sdk_selection
    selection = require_sdk_selection(load_config(work))
    if selection.get("target", {}).get("engine") != "rpg-maker-mz":
        raise ConfigurationError("E_MZ_OPERATION_SDK_MISMATCH")
    source = Path(__file__).resolve().parent
    sdk_root = source.parents[1]
    target = work / "tools/mz_sdk"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("mz_cli.py", "mz_event_audit.py", "mz_reviewed_package_audit.py", "windows_mz_font_overlay.py"):
        shutil.copyfile(source / name, target / name)
    shutil.copyfile(sdk_root / "tools/mz_operation.py", work / "tools/mz_operation.py")
    shutil.copyfile(sdk_root / "tools/sdk-operations.json", work / "tools/sdk-operations.json")
    print(json.dumps({"status": "staged", "activation_required": True}))
    return 0
