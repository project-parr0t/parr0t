from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import omp_bootstrap, omp_session

from .content_source_policy import create_content_source_grant
from .control_plane import (
    LEAK_INCIDENT_CODES,
    CONTROL_HANDOFF_PATH,
    ROLE_STAGES,
    INVENTORY_ISSUE_CODES,
    WORKER_ROLES,
    acknowledge_control_plane_rotation,
    accept_control_plane_exposure,
    control_plane_entry_state,
    control_plane_state,
    establish_control_plane_entry,
    public_control_plane_entry_state,
    public_control_plane_state,
    record_control_plane_leak,
    require_control_plane_entry,
    require_control_plane_ready,
    validate_control_envelope,
)
from .errors import ConfigurationError, GameL10nError, ToolExecutionError
from .framework_approval import read_framework_approval
from .framework_session import (
    change_framework_mode,
    diagnostic_log_bytes,
    framework_session_state,
)
from .user_request import record_user_request, user_request_binding
from .coverage import (
    COMPLETION_SCHEMA,
    completion_attestation,
    inventory_display_skip,
    record_inventory_display_skip,
    record_runtime_coverage,
    require_inventory_attestation,
    runtime_coverage_state,
    save_completion_attestation,
    save_inventory_attestation,
    verify_inventory_pair,
)
from .inventory_scope import ActiveControlStorageError
from .context_analysis import CONTEXT_STATE_SCHEMA, ContextAnalyzer, analyze_with_cache
from .corrections import apply_user_corrections
from .correction_ui import CorrectionWorkspace, serve_correction_ui
from .data_plane_task import (
    _PURPOSE_ROLES,
    DATA_PLANE_PROFILES,
    DATA_PLANE_RELAY_SCHEMA,
    DATA_PLANE_RECEIPT_SCHEMA,
    ENGINE_MEDIA_BINDINGS_PURPOSE,
    IMAGE_COHORT_REVIEW_PURPOSE,
    IMAGE_COHORT_REVISION_PURPOSE,
    _load_bound_data_plane_relay,
    accept_incomplete_context,
    claim_context_chunk,
    commit_context_fragment,
    current_data_plane_operational_failure,
    current_data_plane_receipt,
    current_locale_probe,
    current_inventory_constraint,
    data_plane_receipt_path,
    finalize_context_fragments,
    prepare_data_plane_task,
    record_data_plane_failure,
    record_data_plane_relay_event,
    run_bound_locale_inventory,
    seal_data_plane_task,
)
from .failure_queue import (
    FAILURE_QUEUE_SCHEMA,
    held_checkpoint_path,
    load_failure_queue,
    update_failure_queue,
)
from .formats import (
    load_dataclass_list,
    read_existing_translations,
    read_segments,
    read_translation_results,
    write_results,
)
from .image_localization import (
    public_image_localization_state,
    record_image_localization_policy,
    record_image_unreviewed_acceptance,
    verify_image_localization_results,
    verify_image_ui_inventory,
)
from .language_policy import (
    language_binding,
    public_target_language_policy,
    record_target_language_policy,
)
from .filesystem_package import build_filesystem_package, validate_filesystem_package
from .model_policy import NATIVE_ROLE_ROUTES, native_role_models
from .models import CharacterProfile, ContextMode, ContextPack, GlossaryEntry, ProjectContext
from .native_followup import DEFAULT_EXCHANGE_RECORDS, collect_native_followup, prepare_native_followup
from .native_translation_retry import (
    STATE_NAME as NATIVE_RETRY_STATE_NAME,
    _load_state as _load_native_retry_state,
    advance_native_translation_retries,
    export_native_translation_retry_cohort,
    repair_native_translation_retries,
    revise_native_translation_retry_content,
    require_pre_fallback_retry_state,
    native_translation_retry_route_plan,
    start_native_translation_retries,
)
from .native_runtime import (
    MODEL_FAILURE_CODES,
    bind_data_plane_launch, configure_native_runtime, native_runtime, record_native_launch,
    core_runtime as _core_runtime,
)
from .user_role_policy import read_user_role_policy
from .omp_isolation import runtime_isolation, tool_transport_contract
from .native_host import configure_native_host
from .native_broker import probe_native_host, run_native_broker
from .native_review import (collect_native_review, collect_native_rewrite,
                            collect_reviewed_candidates, process_native_review_followup)
from .instance_release import validate_instance_release
from .native_resume import native_resume_status, native_translation_failure_counts
from .native_pass import (
    DEFAULT_MAX_MATERIAL_TOKENS,
    DEFAULT_MAX_RECORDS,
    DEFAULT_MIN_RECORDS,
    DEFAULT_REVIEW_MAX_MATERIAL_TOKENS,
    DEFAULT_REVIEW_MAX_RECORDS,
    DEFAULT_REVIEW_MIN_RECORDS,
    _load_task_manifest,
    _bound_manifest_content_source_policy,
    import_native_shard,
    import_native_wave,
    merge_native_pass,
    native_control_step,
    prepare_native_tasks,
    seal_native_wave_relay,
)
from .orchestrator import LocalizationOrchestrator, OrchestratorConfig
from .privacy import is_within, require_external_workdir
from .progress_ui import live_processing_ui
from .providers import ProviderRegistry
from .provider_policy import (
    CODEX_APP_EXECUTION_MODE,
    DEFAULT_PROVIDER_PRESET,
    PROVIDER_PRESETS,
    effective_execution_mode,
    require_direct_provider_pipeline,
    validate_provider_policy,
)
from .runtime_approval import create_runtime_approval
from .release_checkpoint import CHECKPOINT_NAME, generate_local_release_integrity
from .third_party_approval import create_third_party_approval, require_third_party_approval
from .store import stable_hash, stable_hash_sequence
from .steam import build_steam_package, inspect_installed_state, validate_steam_package
from .translation_exchange import (
    FALLBACK_USAGE_RELATIVE,
    prepare_translation_exchange,
    process_translation_exchange,
    seal_translation_exchange,
    select_external_translation_block,
)
from .tooling import cached_tool_state, run_cached_tool
from .extractor_preparation import (
    ACTION as EXTRACTOR_PREPARATION_ACTION,
    PURPOSE as EXTRACTOR_PREPARATION_PURPOSE,
    apply_extractor_requirements,
    check_extractor_preparation,
    preparation_state,
    require_extractor_preparation,
)
from .locale_probe import PURPOSE as LOCALE_PROBE_PURPOSE
from .workspace import (
    initialize_workspace,
    refresh_sdk_inventory,
    load_config,
    prepare_sdk_profile,
    publish_sdk_profile,
    record_sdk_activation,
    record_sdk_evaluation,
    record_sdk_selection,
    require_sdk_activation,
    require_sdk_selection,
    update_failure_queue_policy,
    update_repository_policy,
    verify_sdk_promotion_commit,
)


def _analysis_contracts() -> dict[str, Any]:
    return {
        "contract_base": str(Path(__file__).resolve().parents[2]),
        "required_contracts": [
            "docs/control-plane-contract.md", "skills/framework-analysis/SKILL.md",
        ],
    }


STATUS_ACTION_CONTRACTS: dict[str, tuple[str, ...]] = {
    "stop_current_control_plane": ("docs/control-plane-contract.md",),
    "establish_text_free_control_plane": (
        "docs/control-plane-contract.md",
        "docs/provider-protocol.md",
        "docs/execution-budget.md",
    ),
    "ask_user_for_initial_git_choice": ("skills/request-scope-guard/SKILL.md",),
    "configure_game_root": (),
    "fix_missing_game_root": (),
    "inventory_sdk_branches": (
        "docs/sdk-selection.md",
        "docs/sdk-branch-contract.md",
    ),
    "register_portable_sdk_snapshot": (
        "docs/sdk-selection.md",
        "docs/sdk-branch-contract.md",
    ),
    "record_target_identity_evaluate_and_select_sdk": (
        "docs/sdk-selection.md",
        "docs/sdk-branch-contract.md",
    ),
    "activate_selected_sdk_implementation": (
        "docs/sdk-selection.md",
        "docs/sdk-branch-contract.md",
    ),
    "prepare_and_validate_extractors": ("docs/sdk-selection.md",),
    "verify_locale_applicability": (
        "docs/sdk-selection.md", "docs/engine-static-scope.md", "docs/control-plane-contract.md",
    ),
    "unpack_and_extract_ordered_script": ("docs/coverage-gates.md",),
    "extract_independent_source_inventory": ("docs/coverage-gates.md",),
    "verify_independent_source_inventory": ("docs/coverage-gates.md",),
    "reconcile_inventory_identity_namespace": ("docs/coverage-gates.md",),
    "resolve_source_inventory_gaps": ("docs/coverage-gates.md",),
    "await_inventory_constraint_repair": (
        "docs/control-plane-contract.md",
        "docs/coverage-gates.md",
    ),
    "analyze_complete_script_context": (
        "docs/coverage-gates.md",
        "docs/provider-protocol.md",
        "docs/control-plane-contract.md",
    ),
    "reconcile_context_inventory_scope": (
        "docs/coverage-gates.md",
        "docs/provider-protocol.md",
        "docs/control-plane-contract.md",
    ),
    "resume_authorized_failure_queue": (
        "docs/coverage-gates.md",
        "docs/fallback-routing.md",
        "docs/control-plane-contract.md",
    ),
    "repair_failure_queue_continuation": (
        "docs/fallback-routing.md", "docs/control-plane-contract.md",
    ),
    "failure_queue_paused": ("docs/control-plane-contract.md",),
    "resolve_blocking_terminal_unresolved": (
        "docs/coverage-gates.md",
        "docs/fallback-routing.md",
        "docs/control-plane-contract.md",
    ),
    "repair_invalid_workspace_state": (
        "docs/coverage-gates.md",
        "docs/control-plane-contract.md",
    ),
    "reconcile_stale_failure_queue": (
        "docs/coverage-gates.md",
        "docs/fallback-routing.md",
        "docs/control-plane-contract.md",
    ),
    "run_primary_translation_review_pipeline": (
        "docs/coverage-gates.md",
        "docs/review-pipeline.md",
        "docs/fallback-routing.md",
        "docs/provider-protocol.md",
        "docs/control-plane-contract.md",
        "docs/execution-budget.md",
        "docs/detail-contract.md",
    ),
    "run_native_translation_review_pipeline": (
        "docs/coverage-gates.md",
        "docs/review-pipeline.md",
        "docs/fallback-routing.md",
        "docs/provider-protocol.md",
        "docs/control-plane-contract.md",
        "docs/execution-budget.md",
        "docs/detail-contract.md",
    ),
    "resolve_native_translation_review_gaps": (
        "docs/coverage-gates.md",
        "docs/review-pipeline.md",
        "docs/fallback-routing.md",
        "docs/provider-protocol.md",
        "docs/control-plane-contract.md",
        "docs/execution-budget.md",
        "docs/detail-contract.md",
    ),
    "resolve_translation_review_gaps": (
        "docs/coverage-gates.md",
        "docs/review-pipeline.md",
        "docs/fallback-routing.md",
        "docs/provider-protocol.md",
        "docs/control-plane-contract.md",
        "docs/execution-budget.md",
        "docs/detail-contract.md",
    ),
    "resume_native_checkpoint": (
        "docs/control-plane-contract.md",
        "docs/detail-contract.md",
        "docs/native-host-api.md",
    ),
    "select_native_checkpoint": (
        "docs/control-plane-contract.md",
        "docs/detail-contract.md",
    ),
    "repair_native_checkpoint_metadata": (
        "docs/control-plane-contract.md",
        "docs/detail-contract.md",
    ),
    "rebuild_current_inventory_translation_attestation": (
        "docs/coverage-gates.md",
        "docs/review-pipeline.md",
        "docs/control-plane-contract.md",
    ),
    "validate_and_pack_recoverable_patch": (
        "docs/coverage-gates.md",
        "docs/execution-budget.md",
    ),
    "verify_requested_ui_image_scope": (
        "docs/image-localization.md",
        "docs/control-plane-contract.md",
        "skills/request-scope-guard/SKILL.md",
    ),
    "run_requested_ui_image_localization": (
        "docs/image-localization.md",
        "docs/control-plane-contract.md",
        "docs/execution-budget.md",
    ),
    "local_patch_ready": (),
}

STATUS_DATA_PLANE_ROLES = {
    "record_target_identity_evaluate_and_select_sdk": "source_probe",
    "prepare_and_validate_extractors": "source_probe",
    "verify_locale_applicability": "source_probe",
    "unpack_and_extract_ordered_script": "primary_inventory",
    "extract_independent_source_inventory": "independent_inventory",
    "reconcile_inventory_identity_namespace": "inventory_reconciler",
    "resolve_source_inventory_gaps": "inventory_reconciler",
    "analyze_complete_script_context": "context_analyzer",
    "reconcile_context_inventory_scope": "context_analyzer",
    "verify_requested_ui_image_scope": "image_ui_inventory",
    "run_requested_ui_image_localization": "image_localizer",
}


def _status_data_plane_task(work_dir: Path, action: str) -> dict[str, Any] | None:
    role = STATUS_DATA_PLANE_ROLES.get(action)
    if role is None:
        return None
    purpose = {
        EXTRACTOR_PREPARATION_ACTION: EXTRACTOR_PREPARATION_PURPOSE,
        "verify_locale_applicability": LOCALE_PROBE_PURPOSE,
    }.get(action, "")
    receipt = current_data_plane_receipt(work_dir, role, purpose=purpose)
    task: dict[str, Any] = {
        "worker_role": role,
        "stage": DATA_PLANE_PROFILES[role]["stage"],
        "relay_schema": DATA_PLANE_RELAY_SCHEMA,
        "relay_role": "isolated_data_plane_relay",
        "prepare_command": (
            "game-l10n prepare-data-plane-task --workspace <workspace> "
            f"--worker-role {role}"
            + (f" --purpose {purpose}" if purpose else "")
        ),
        "seal_command": (
            "game-l10n seal-data-plane-task --workspace <workspace> "
            "--relay <relay-path> --worker-ended"
        ),
        "parent_response": "receipt_path_only",
        "dispatch": (
            "fresh_isolated_context_wave_relay"
            if role == "context_analyzer"
            else "fresh_isolated_relay_only"
        ),
        "job_terminal": False,
        "failure_action": "seal_then_follow_status",
        "private_artifact_access": "parent_forbidden_rotate_on_access",
        "unchanged_progress_limit_scope": "native_pass_wave_only",
        "runtime_setup_command": "game-l10n native-runtime --workspace <workspace> --host <codex|omp>",
        "launch_record_command": "game-l10n record-native-launch --workspace <workspace> --relay <relay-path>",
    }
    if purpose:
        task["purpose"] = purpose
        task["stage"] = "discovery"
    if role == "context_analyzer":
        task["parallelism"] = "core_bound_disjoint_chunks_up_to_configured_ceiling"
        task["merge_policy"] = "single_fresh_finalizer_source_order"
        task["execution_accounting"] = "core_recorded_slot_and_finalizer_lifecycle"
        task["implicit_timeout_policy"] = "forbidden"
        task["relay_event_command"] = (
            "game-l10n record-data-plane-relay-event --workspace <workspace> "
            "--relay <relay-path> --event <event> [--slot <slot>]"
        )
        if action == "reconcile_context_inventory_scope":
            task["dispatch_allowed"] = False
            task["prepare_command"] += " --context-reconcile-only"
            task["reconciliation_required"] = True
            task["reuse_policy"] = "validate_exact_fragments_then_dispatch_only_pending_chunks"
    if receipt is not None and receipt.get("status") != "success":
        task["last_receipt"] = receipt
        task["continuation_required"] = True
        if any(code.startswith("E_NATIVE_") for code in receipt.get("issue_codes", []) if isinstance(code, str)):
            task["failure_action"] = "repair_native_runtime_then_prepare_fresh_bound_task"
        if "inventory_display_scope_required" in receipt.get("issue_codes", []):
            task["failure_action"] = "repair_cached_inventory_display_bindings_then_retry"
    operational_failure = current_data_plane_operational_failure(work_dir, role, purpose=purpose)
    if operational_failure is not None:
        task["operational_failure"] = operational_failure
        if operational_failure["cancellation_required"]:
            task["failure_action"] = "cancel_owned_child_then_seal_before_replacement"
    if (
        receipt is not None
        and role == "inventory_reconciler"
        and "operational_error" in receipt.get("issue_codes", [])
        and (operational_failure is None or not operational_failure["cancellation_required"])
    ):
        task["failure_action"] = "prepare_next_configured_native_route_or_remain_pending"
    return task


def _inventory_pair_ready_for_comparison(
    work_dir: Path, receipts: dict[str, dict[str, Any] | None]
) -> bool:
    """Permit comparison of sealed partial work, never certify inventory readiness."""

    paths: list[Path] = []
    try:
        for role, receipt in receipts.items():
            if (
                receipt is None
                or receipt.get("status") not in {"success", "partial"}
                or not set(receipt.get("issue_codes", []))
                <= INVENTORY_ISSUE_CODES - {"sdk_identity_mismatch"}
                or receipt.get("execution", {}).get("complete") is not True
                or current_data_plane_operational_failure(work_dir, role) is not None
            ):
                return False
            task_dir = work_dir / ".game-l10n" / "data-plane" / role
            _, task = _load_bound_data_plane_relay(work_dir, task_dir / "relay.json")
            sealed = json.loads((task_dir / "receipt.json").read_text(encoding="utf-8"))
            artifact = DATA_PLANE_PROFILES[role]["artifact"]
            if (
                sealed.get("schema") != DATA_PLANE_RECEIPT_SCHEMA
                or sealed.get("task_id") != task["task_id"]
                or task.get("worker_role") != role
                or task.get("output_artifact") != artifact
                or artifact not in sealed.get("artifact_paths", [])
            ):
                return False
            path = (work_dir / artifact).resolve()
            if not is_within(path, work_dir):
                return False
            paths.append(path)
        verify_inventory_pair(*paths, required_display_scope=True)
    except (GameL10nError, OSError, UnicodeError, ValueError, TypeError, AttributeError, KeyError):
        return False
    return True


def _failed_inventory_data_plane_action(work_dir: Path) -> str | None:
    """Recover inventory failures, comparing safely sealed partial pairs first."""

    actions = {
        "primary_inventory": "unpack_and_extract_ordered_script",
        "independent_inventory": "extract_independent_source_inventory",
    }
    receipts = {role: current_data_plane_receipt(work_dir, role) for role in actions}
    failures = {
        role: receipt for role, receipt in receipts.items()
        if receipt is not None and receipt.get("status") != "success"
    }
    if any("sdk_identity_mismatch" in receipt.get("issue_codes", []) for receipt in failures.values()):
        return "record_target_identity_evaluate_and_select_sdk"
    if failures and _inventory_pair_ready_for_comparison(work_dir, receipts):
        return "verify_independent_source_inventory"
    for role in failures:
        return actions[role]
    return None


def _public_inventory_gate(state: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {"status": "not_checked"}
    reconciliation = state.get("reconciliation", {})
    issues = state.get("issue_codes", [])
    scope_disagreement = {}
    if "INVENTORY_SCOPE_CORRECTION_MISMATCH" in issues:
        proposals = state.get("scope_correction_proposals", [])
        has_primary = state.get("scope_correction") is not None
        scope_disagreement = {
            "primary_proposal": has_primary,
            "independent_proposal": len(proposals) > int(has_primary),
            "retired_counts": [item["retired_count"] for item in proposals],
        }
        if len(proposals) == 2:
            primary, independent = proposals
            methods = sorted([state[f"{role}_method"], state[f"{role}_implementation_fingerprint"]]
                             for role in ("primary", "independent"))
            scope_disagreement.update(
                correction_fingerprints_match=primary["fingerprint"] == independent["fingerprint"],
                canonical_bases_match=primary["basis_fingerprint"] == independent["basis_fingerprint"],
                methods_match=all(not item["methods"] or item["methods"] == methods for item in proposals),
                primary_basis_is_canonical=primary["canonical_method"] == state["primary_method"],
                primary_implementation_unchanged=(
                    primary["canonical_implementation"] == state["primary_implementation_fingerprint"]
                ),
            )
    return {
        "status": state.get("status"),
        "static_complete": state.get("static_complete") is True,
        "assurance_mode": state.get("assurance_mode", "independent"),
        "assurance_complete": state.get("assurance_complete", state.get("static_complete")) is True,
        "independent_verified": state.get("independent_verified", state.get("static_complete")) is True,
        "declared_complete": state.get("declared_complete", state.get("static_complete")) is True,
        "primary_segments": state.get("primary_segments", 0),
        "independent_segments": state.get("independent_segments", 0),
        "agreed_target_count": state.get("agreed_target_count", 0),
        **({"extraction_summary": state["extraction_summary"]}
           if "extraction_summary" in state else {}),
        "gap_score": state.get("gap_score", 0),
        "issue_codes": list(issues),
        **({"scope_disagreement": scope_disagreement} if scope_disagreement else {}),
        "identity_gate": dict(state.get("identity_gate", {})),
        "primary_identity_binding": dict(
            state.get("primary_identity_binding", {})
        ),
        "continuation_required": not (state.get("assurance_complete", state.get("static_complete")) is True),
        "reconciliation": {
            "generation": reconciliation.get("generation", 0),
            "progress_state": reconciliation.get("progress_state", "unknown"),
            "previous_gap_score": reconciliation.get("previous_gap_score"),
            "unchanged_observations": reconciliation.get(
                "unchanged_observations", 0
            ),
            "terminal": False,
        },
    }


def _status_contracts(action: str) -> list[str]:
    return list(STATUS_ACTION_CONTRACTS[action])


def _status_contract_set(
    contract_base: str | None,
    action: str,
    control_generation: int,
) -> dict[str, Any]:
    paths = _status_contracts(action)
    digest = hashlib.sha256()
    base = Path(contract_base).resolve() if contract_base else None
    for relative in paths:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        path = base / relative if base is not None else None
        digest.update(path.read_bytes() if path is not None and path.is_file() else b"<missing>")
        digest.update(b"\0")
    return {
        "schema": "parr0t.contract-set.v1",
        "digest": digest.hexdigest(),
        "control_generation": control_generation,
        "reload_policy": "digest_change_or_new_control_generation_only",
    }


def _read_status_object(
    path: Path, *, label: str, expected_schema: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, f"{label}_UNREADABLE"
    if not isinstance(payload, dict):
        return None, f"{label}_NOT_OBJECT"
    if expected_schema is not None and payload.get("schema") != expected_schema:
        return None, f"{label}_SCHEMA_INVALID"
    return payload, None


def _context_state_valid(
    payload: dict[str, Any],
    context_path: Path,
    source_segments_digest: str | None,
    source_inventory_fingerprint: str,
) -> bool:
    if payload.get("schema") not in {None, CONTEXT_STATE_SCHEMA}:
        return False
    execution = payload.get("execution")
    if payload.get("status") == "user_accepted_partial":
        skip = payload.get("user_context_skip")
        if not isinstance(execution, dict) or not isinstance(skip, dict):
            return False
        total, completed = execution.get("total_parts"), execution.get("completed_parts")
        parts, skipped = execution.get("parts"), skip.get("skipped_binding_ids")
        if (
            payload.get("schema") != CONTEXT_STATE_SCHEMA
            or execution.get("status") != "user_accepted_partial"
            or skip.get("authority") != "user_requested"
            or payload.get("source_inventory_fingerprint") != source_inventory_fingerprint
            or type(total) is not int or type(completed) is not int or not 0 < completed < total
            or not isinstance(skipped, list) or len(skipped) != total - completed
            or not isinstance(parts, list) or len(parts) != completed
            or not all(isinstance(item, dict) and item.get("status") == "success" for item in parts)
            or not context_path.is_file()
        ):
            return False
        output_body = context_path.read_bytes()
        return (payload.get("output_sha256") == hashlib.sha256(output_body).hexdigest()
                and payload.get("output_size") == len(output_body))
    if payload.get("status") != "success" or not isinstance(execution, dict):
        return False
    total = execution.get("total_parts")
    completed = execution.get("completed_parts")
    parts = execution.get("parts")
    deterministic_count = execution.get("deterministic_segment_count", 0)
    if not context_path.is_file():
        return False
    output_body = context_path.read_bytes()
    recorded_inventory = payload.get("source_inventory_fingerprint")
    if "source_inventory_fingerprint" in payload:
        source_binding_valid = bool(
            isinstance(recorded_inventory, str)
            and recorded_inventory == source_inventory_fingerprint
        )
    else:
        source_binding_valid = bool(
            source_segments_digest is not None
            and payload.get("source_segments_digest") == source_segments_digest
        )
    return bool(
        execution.get("status") == "success"
        and isinstance(total, int)
        and total >= 0
        and (
            total > 0
            or (
                isinstance(deterministic_count, int)
                and not isinstance(deterministic_count, bool)
                and deterministic_count > 0
            )
        )
        and completed == total
        and isinstance(parts, list)
        and len(parts) == total
        and all(isinstance(item, dict) and item.get("status") == "success" for item in parts)
        and source_binding_valid
        and payload.get("output_sha256") == hashlib.sha256(output_body).hexdigest()
        and payload.get("output_size") == len(output_body)
    )


def _completion_state_valid(payload: dict[str, Any]) -> bool:
    source_inventory = payload.get("source_inventory")
    result_alignment = payload.get("result_alignment")
    target_scope = payload.get("target_scope")
    semantic_review = payload.get("semantic_review")
    target_language = payload.get("target_language")
    result_artifact = payload.get("result_artifact")
    structure_valid = bool(
        isinstance(source_inventory, dict)
        and isinstance(source_inventory.get("fingerprint"), str)
        and source_inventory.get("fingerprint")
        and isinstance(source_inventory.get("static_complete"), bool)
        and isinstance(result_alignment, dict)
        and isinstance(result_alignment.get("complete"), bool)
        and isinstance(target_scope, dict)
        and isinstance(target_scope.get("full_inventory"), bool)
        and isinstance(semantic_review, dict)
        and isinstance(semantic_review.get("complete"), bool)
        and isinstance(semantic_review.get("blocking_unresolved_count"), int)
        and semantic_review.get("blocking_unresolved_count", -1) >= 0
        and isinstance(semantic_review.get("terminal_unresolved_count"), int)
        and semantic_review.get("terminal_unresolved_count", -1) >= 0
        and isinstance(semantic_review.get("failed_count"), int)
        and semantic_review.get("failed_count", -1) >= 0
        and isinstance(target_language, dict)
        and target_language.get("enforced") is True
        and isinstance(target_language.get("binding"), dict)
        and isinstance(target_language.get("complete"), bool)
        and isinstance(target_language.get("mismatch_count"), int)
        and target_language.get("mismatch_count", -1) >= 0
        and isinstance(payload.get("accounting_complete"), bool)
        and isinstance(payload.get("semantic_completion"), bool)
        and isinstance(payload.get("target_completion"), bool)
        and isinstance(payload.get("static_completion"), bool)
        and isinstance(payload.get("issue_codes"), list)
        and isinstance(result_artifact, dict)
        and isinstance(result_artifact.get("path"), str)
        and bool(result_artifact.get("path"))
        and isinstance(result_artifact.get("sha256"), str)
        and len(result_artifact.get("sha256", "")) == 64
        and isinstance(result_artifact.get("size"), int)
        and result_artifact.get("size", -1) >= 0
    )
    if not structure_valid:
        return False
    accounting_complete = payload["accounting_complete"]
    target_completion = payload["target_completion"]
    static_completion = payload["static_completion"]
    blocking_unresolved = semantic_review["blocking_unresolved_count"]
    terminal_unresolved = semantic_review["terminal_unresolved_count"]
    expected_accounting = bool(
        result_alignment["complete"]
        and semantic_review["complete"]
        and semantic_review["failed_count"] == 0
        and target_language["complete"]
    )
    if accounting_complete != expected_accounting:
        return False
    if payload["semantic_completion"] != bool(
        accounting_complete and terminal_unresolved == 0
    ):
        return False
    if target_completion != bool(accounting_complete and blocking_unresolved == 0):
        return False
    if static_completion != bool(
        source_inventory["static_complete"]
        and result_alignment["complete"]
        and target_scope["full_inventory"]
        and target_completion
    ):
        return False
    if "assurance_completion" in payload:
        expected_assurance = bool(
            result_alignment["complete"] and target_scope["full_inventory"] and target_completion
            and (source_inventory["static_complete"] or (
                source_inventory.get("assurance_mode") == "primary_only"
                and source_inventory.get("declared_complete") is True
            ))
        )
        if payload["assurance_completion"] is not expected_assurance:
            return False
    return True


def _result_artifact_binding(work_dir: Path, path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    if not is_within(resolved, work_dir):
        raise ValueError("Result artifact must stay inside the agent work directory")
    body = resolved.read_bytes()
    return {
        "path": str(resolved),
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
    }


def _completion_result_issue(work_dir: Path, payload: dict[str, Any]) -> str | None:
    artifact = payload.get("result_artifact")
    if not isinstance(artifact, dict):
        return "COMPLETION_RESULT_BINDING_MISSING"
    path_value = artifact.get("path")
    if not isinstance(path_value, str) or not path_value:
        return "COMPLETION_RESULT_PATH_INVALID"
    path = Path(path_value).resolve()
    if not is_within(path, work_dir):
        return "COMPLETION_RESULT_OUTSIDE_WORKSPACE"
    if not path.is_file():
        return "COMPLETION_RESULT_MISSING"
    current = _result_artifact_binding(work_dir, path)
    if current["sha256"] != artifact.get("sha256") or current["size"] != artifact.get(
        "size"
    ):
        return "COMPLETION_RESULT_CHANGED"
    return None


def _sdk_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _path_in_workspace(work_dir: Path, value: str, *, must_exist: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = work_dir / path
    path = path.resolve()
    if not is_within(path, work_dir):
        raise ValueError(f"Data path must stay inside the agent work directory: {path}")
    if must_exist and not path.exists():
        raise ValueError(f"Path does not exist: {path}")
    return path


def _source_path(work_dir: Path, value: str, config: dict[str, Any]) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = work_dir / path
    path = path.resolve()
    allowed_roots = [work_dir, *(Path(item).resolve() for item in config.get("game_roots", []))]
    if not any(is_within(path, root) or path == root for root in allowed_roots):
        raise ValueError(f"Input is outside the workspace and configured read-only game roots: {path}")
    if not path.exists():
        raise ValueError(f"Path does not exist: {path}")
    return path


_load_dataclass_list = load_dataclass_list


def _context_localization_inputs(work_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Locked project facts plus user glossary and character profiles for context analysis."""
    file_config = config.get("files", {})
    return {
        "project": ProjectContext(**config["project"]),
        "glossary": _load_dataclass_list(
            _path_in_workspace(work_dir, file_config.get("glossary", "context/glossary.json")),
            GlossaryEntry,
        ),
        "characters": _load_dataclass_list(
            _path_in_workspace(work_dir, file_config.get("characters", "context/characters.json")),
            CharacterProfile,
        ),
    }


def _orchestrator(
    work_dir: Path,
    context_pack: ContextPack,
    *,
    progress_callback: Any | None = None,
    metadata_only: bool = False,
) -> LocalizationOrchestrator:
    config = load_config(work_dir)
    require_direct_provider_pipeline(config, "direct translation/review orchestration")
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    project = ProjectContext(**config["project"])
    routing = config["routing"]
    orchestrator_config = OrchestratorConfig(
        translator_chain=list(routing["translators"]),
        reviewer_chain=list(routing.get("reviewers", [])),
        translator_retries={
            str(name): int(attempts)
            for name, attempts in routing.get("translator_retries", {}).items()
        },
        review_triager_chain=list(routing.get("review_triagers", [])),
        rewriter_chain=list(routing.get("rewriters", [])),
        require_review=bool(routing.get("require_review", True)),
        review_max_rounds=int(routing.get("review_max_rounds", 2)),
        review_attempt_limits=dict(routing.get("review_attempt_limits", {})),
        **{key: routing.get(key) for key in ("triage_max_calls", "strong_max_calls", "review_max_workers", "triage_max_workers", "strong_max_workers")},
        max_workers=int(routing.get("max_workers", 1)),
        max_length_ratio=float(routing.get("max_length_ratio", 4.0)),
        extra_protected_patterns=list(routing.get("extra_protected_patterns", [])),
        use_style_memory=bool(routing.get("use_style_memory", True)),
        style_anchor_limit=int(routing.get("style_anchor_limit", 6)),
        retry_refusals_once=bool(routing.get("retry_refusals_once", True)),
        grace_retries=int(routing.get("grace_retries", 0)),
        grace_retry_codes=list(
            routing.get(
                "grace_retry_codes",
                [
                    "malformed_response",
                    "output_truncated",
                    "provider_error",
                    "rate_limited",
                    "timeout",
                    "integrity_invalid",
                ],
            )
        ),
        defer_fallbacks_until_primary_complete=bool(
            routing.get("defer_fallbacks_until_primary_complete", False)
        ),
        preserve_source_on_failure=bool(routing.get("preserve_source_on_failure", False)),
        review_refusal_policy=str(routing.get("review_refusal_policy", "fallback")),
        strong_review_sample_percent=float(
            routing.get("strong_review_sample_percent", 5.0)
        ),
        strong_review_high_risk_categories=list(
            routing.get(
                "strong_review_high_risk_categories",
                [
                    "allusion",
                    "critical_logic",
                    "parody",
                    "quest_title",
                    "script_sensitive",
                    "wordplay",
                ],
            )
        ),
    )
    file_config = config.get("files", {})
    glossary = _load_dataclass_list(
        _path_in_workspace(work_dir, file_config.get("glossary", "context/glossary.json")), GlossaryEntry
    )
    characters = _load_dataclass_list(
        _path_in_workspace(work_dir, file_config.get("characters", "context/characters.json")), CharacterProfile
    )
    registry = ProviderRegistry.from_config(config, work_dir)
    return LocalizationOrchestrator(
        registry=registry,
        config=orchestrator_config,
        project=project,
        glossary=glossary,
        characters=characters,
        context_pack=context_pack,
        work_dir=work_dir,
        progress_callback=progress_callback,
        metadata_only=metadata_only,
    )


def _initial_provider_routes(config: dict[str, Any]) -> set[str]:
    routing = config.get("routing", {})
    if not isinstance(routing, dict):
        return set()
    initial: set[str] = set()
    for role in (
        "context_analyzers",
        "translators",
        "review_triagers",
        "reviewers",
    ):
        chain = routing.get(role, [])
        if isinstance(chain, list) and chain and isinstance(chain[0], str):
            initial.add(chain[0])
    return initial


def _provider_credential(config: dict[str, Any], provider_name: str) -> tuple[str, bool]:
    provider = next(
        (
            item
            for item in config.get("providers", [])
            if isinstance(item, dict) and item.get("name") == provider_name
        ),
        None,
    )
    if provider is None:
        raise ConfigurationError(f"E_PROVIDER_MODE_DRIFT: provider {provider_name!r} is unavailable")
    env_name = provider.get("api_key_env")
    if not isinstance(env_name, str) or not env_name:
        return "", True
    return env_name, bool(os.environ.get(env_name))


def _require_provider_credential(config: dict[str, Any], provider_name: str) -> None:
    env_name, present = _provider_credential(config, provider_name)
    if not present:
        raise ConfigurationError(
            f"E_PROVIDER_CREDENTIAL_REQUIRED: {env_name} is required now because "
            f"the {provider_name} fallback queue contains executable work"
        )


def _analyze_context(
    work_dir: Path,
    segments: list,
    *,
    source_inventory_fingerprint: str | None = None,
    force: bool = False,
    context_mode: str | None = None,
) -> tuple[ContextPack, bool]:
    config = load_config(work_dir)
    require_direct_provider_pipeline(config, "direct context-provider execution")
    routing = config["routing"]
    chain = list(routing.get("context_analyzers") or routing["translators"])
    registry = ProviderRegistry.from_config(config, work_dir)
    from .context_analysis import CONTEXT_DEDUP_WINDOW_DEFAULT, parse_context_dedup_window

    try:
        dedup_window = parse_context_dedup_window(
            routing.get("context_dedup_window", CONTEXT_DEDUP_WINDOW_DEFAULT)
        )
    except ValueError:
        raise ConfigurationError("E_DATA_PLANE_TASK_ROUTE: context dedup window must be between 0 and 8") from None

    analyzer = ContextAnalyzer(
        registry,
        chain,
        max_chunk_chars=int(routing.get("context_chunk_chars", 30000)),
        max_workers=int(routing.get("context_max_workers", routing.get("max_workers", 1))),
        context_mode=context_mode or str(config.get("project", {}).get("context_mode", "auto")),
        dedup_window=dedup_window,
        **_context_localization_inputs(work_dir, config),
    )
    context_relative = config.get("files", {}).get("context_pack", "context/context-pack.json")
    return analyze_with_cache(
        analyzer=analyzer,
        segments=segments,
        output_path=_path_in_workspace(work_dir, context_relative),
        state_path=work_dir / ".game-l10n" / "context-state.json",
        source_inventory_fingerprint=source_inventory_fingerprint,
        force=force,
    )


def _api_continuation_status(
    work_dir: Path, config: dict[str, Any], segments: list, results: list,
) -> dict[str, dict[str, Any]] | None:
    if effective_execution_mode(config) == CODEX_APP_EXECUTION_MODE or (
        config.get("provider_preset") == "custom" and _native_translation_route_plan(config)
    ):
        return None
    pending = [item for item in results if item.status == "failed"]
    if not pending:
        return {}
    by_id = {item.id: item for item in segments}
    try:
        context_path = _path_in_workspace(
            work_dir, config.get("files", {}).get("context_pack", "context/context-pack.json"),
            must_exist=True,
        )
        context = ContextPack(**json.loads(context_path.read_text(encoding="utf-8-sig")))
        evaluator = _orchestrator(work_dir, context, metadata_only=True)
        return {item.segment_id: evaluator.continuation_status(by_id[item.segment_id], item)
                for item in pending}
    except (GameL10nError, OSError, ValueError, TypeError, KeyError):
        return {
            item.segment_id: {
                "eligible": False, "next_action": "repair", "route_binding": None,
                "issue_code": "E_CONTINUATION_STATE_REPAIR_REQUIRED",
            }
            for item in pending
        }


def _finalize_translation_results(
    *,
    work_dir: Path,
    target_segments: list,
    inventory_segments: list,
    results: list,
    destination: Path,
    inventory_state: dict[str, Any],
    review_required: bool,
    language_binding_state: dict[str, Any],
    user_accepted_delivery: bool = False,
) -> tuple[dict[str, Any], int]:
    config = load_config(work_dir)
    queue = update_failure_queue(
        work_dir,
        target_segments,
        results,
        inventory_fingerprint=inventory_state["primary_fingerprint"],
        continuation_status=_api_continuation_status(work_dir, config, target_segments, results),
    )
    allow_incomplete = config.get("failure_queue", {}).get("allow_incomplete_artifact") is True
    checkpoint = held_checkpoint_path(work_dir)
    runtime = runtime_coverage_state(work_dir, inventory_state["primary_fingerprint"])
    completion = completion_attestation(
        target_segments,
        results,
        inventory_segments=inventory_segments,
        inventory=inventory_state,
        runtime=runtime,
        review_required=review_required,
        target_language=language_binding_state["target_language"],
        language_binding=language_binding_state,
        allow_incomplete_artifact=allow_incomplete,
        user_accepted_delivery=user_accepted_delivery,
    )
    blocking = queue["blocking_count"] > 0 and not completion.get("incomplete_artifact_authorized", False)
    result_artifact = checkpoint if blocking else destination
    write_results(result_artifact, results)
    if queue["pending_count"] and not blocking:
        write_results(checkpoint, results)
    completion["result_artifact"] = _result_artifact_binding(work_dir, result_artifact)
    completion_path = save_completion_attestation(work_dir, completion)
    failed = sum(item.status == "failed" for item in results)
    source_preserved = sum(item.status == "source_preserved" for item in results)
    if blocking:
        return (
            {
                "status": "held",
                "segments": len(results),
                "failed": failed,
                "source_preserved": source_preserved,
                "failure_queue": {
                    "pending": queue["pending_count"],
                    "operational": queue["operational_count"],
                    "blocking": queue["blocking_count"],
                },
                "artifact_emitted": False,
                "held_checkpoint": str(checkpoint),
                "completion_attestation": str(completion_path),
                "target_completion": completion["target_completion"],
                "static_completion": completion["static_completion"],
                "runtime_completion": completion["runtime_completion"],
                "issue_codes": completion["issue_codes"],
            },
            3,
        )
    static_complete = completion["static_completion"]
    target_complete = completion["target_completion"]
    return (
        {
            "status": (
                "static_complete"
                if static_complete
                else "target_scope_complete"
                if target_complete
                else "authorized_incomplete_artifact"
                if completion.get("incomplete_artifact_authorized")
                else "incomplete"
            ),
            "segments": len(results),
            "failed": failed,
            "source_preserved": source_preserved,
            "failure_queue": {
                "pending": queue["pending_count"],
                "operational": queue["operational_count"],
                "blocking": queue["blocking_count"],
            },
            "artifact_emitted": True,
            "output": str(destination),
            "resume_checkpoint": str(checkpoint) if queue["pending_count"] else None,
            "completion_attestation": str(completion_path),
            "target_completion": target_complete,
            "static_completion": static_complete,
            "assurance_completion": completion.get("assurance_completion", static_complete),
            "artifact_assurance": completion.get("artifact_assurance"),
            "runtime_completion": completion["runtime_completion"],
            "issue_codes": completion["issue_codes"],
        },
        0 if target_complete or completion.get("incomplete_artifact_authorized") else 2,
    )


def cmd_init(args: argparse.Namespace) -> int:
    if args.git_choice == "enabled" and not getattr(
        args, "user_confirmed_git_choice", False
    ):
        raise ConfigurationError(
            "A non-pending game-workspace Git choice requires explicit user confirmation; "
            "do not infer it from SDK download or activation method"
        )
    initialize_workspace(
        Path(args.workspace),
        Path(args.sdk_root or _sdk_root()),
        git_choice=args.git_choice,
        game_roots=[Path(item) for item in args.game_root],
        provider_preset=args.provider_preset,
        target_language=args.target_language,
    )
    print(f"Initialized private agent workspace: {Path(args.workspace).resolve()}")
    print(
        "ACTION_REQUIRED: do not open or search the game root. Run `game-l10n status`, "
        "read its required control-plane contracts, and establish the text-free entry gate first."
    )
    return 0


def cmd_policy(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    if args.git_choice is not None and not getattr(
        args, "user_confirmed_git_choice", False
    ):
        raise ConfigurationError(
            "Recording a game-workspace Git choice requires explicit user confirmation"
        )
    publish = None
    if args.publish_approved is not None:
        publish = args.publish_approved == "yes"
    allow_incomplete_arg = getattr(args, "allow_incomplete_artifact", None)
    if args.git_choice is not None or publish is not None:
        update_repository_policy(work_dir, initial_choice=args.git_choice, publish_approved=publish)
    if allow_incomplete_arg is not None:
        from .antigravity_sdk import record_activity_event

        allow_incomplete = allow_incomplete_arg == "yes"
        state = update_failure_queue_policy(
            work_dir,
            allow_incomplete_artifact=allow_incomplete,
            user_requested=bool(getattr(args, "user_requested", False)),
        )
        try:
            record_activity_event(
                work_dir,
                stage="policy",
                event="allow_incomplete_artifact_updated",
                status="info",
                counts={"allow_incomplete_artifact": 1 if allow_incomplete else 0},
            )
        except Exception:
            pass
        if args.git_choice is None and publish is None:
            print(json.dumps(state, ensure_ascii=False))
            return 0
    print("Repository policy updated. This command does not initialize Git or publish anything.")
    return 0


def cmd_image_localization_policy(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    state = record_image_localization_policy(
        work_dir,
        requested=args.mode in {"requested", "inspect"},
        user_requested=bool(args.user_requested),
        requested_scope=args.scope,
        inspection_only=args.mode == "inspect",
    )
    print(json.dumps(state, ensure_ascii=False))
    return 0


def cmd_screen_review_policy(args: argparse.Namespace) -> int:
    from .screen_review_policy import record_screen_review_policy

    state = record_screen_review_policy(
        Path(args.workspace).resolve(), mode=args.mode, user_requested=args.user_requested,
    )
    print(json.dumps(state))
    return 0


def cmd_target_language_policy(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    state = record_target_language_policy(
        work_dir,
        target_language=args.target_language,
        user_requested=bool(args.user_requested),
    )
    print(json.dumps(state, ensure_ascii=False))
    return 0


def cmd_verify_image_ui_inventory(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    discovery_arg = args.candidate_discovery
    if getattr(args, "recover_snapshot_from", None):
        relay = _path_in_workspace(work_dir, args.recover_snapshot_from, must_exist=True)
        _, task = _load_bound_data_plane_relay(work_dir, relay)
        if (task["worker_role"] != "image_ui_inventory" or task.get("purpose")
                or task.get("image_inspection_requested_scope")
                or not task.get("input_image_inventory") or not task.get("input_image_candidates")
                or discovery_arg):
            raise ConfigurationError("E_IMAGE_SCOPE_RECOVERY_INVALID")
        inventory = _path_in_workspace(work_dir, task["input_image_inventory"], must_exist=True)
        discovery = _path_in_workspace(work_dir, task["input_image_candidates"], must_exist=True)
        if (hashlib.sha256(inventory.read_bytes()).hexdigest() != task["input_image_inventory_sha256"]
                or hashlib.sha256(discovery.read_bytes()).hexdigest() != task["input_image_candidates_sha256"]):
            raise ConfigurationError("E_IMAGE_SCOPE_RECOVERY_INVALID")
        discovery_arg = str(discovery)
    else:
        inventory = _path_in_workspace(work_dir, args.inventory, must_exist=True)
    candidate_discovery = None
    if discovery_arg:
        discovery_path = _path_in_workspace(
            work_dir, discovery_arg, must_exist=True,
        )
        candidate_discovery = json.loads(discovery_path.read_text(encoding="utf-8-sig"))
    result = verify_image_ui_inventory(
        work_dir,
        inventory,
        game_roots=[Path(item) for item in config.get("game_roots", [])],
        candidate_discovery=candidate_discovery,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_collect_image_cohorts(args: argparse.Namespace) -> int:
    from .data_plane_task import _collect_image_cohorts

    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = _collect_image_cohorts(
        work_dir, _path_in_workspace(work_dir, args.base_relay, must_exist=True),
        [_path_in_workspace(work_dir, path, must_exist=True) for path in args.relay],
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_image_draft_status(args: argparse.Namespace) -> int:
    from .data_plane_task import _png_draft_progress

    work_dir = Path(args.workspace).resolve()
    _, task = _load_bound_data_plane_relay(work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True))
    print(json.dumps(_png_draft_progress(work_dir, task), ensure_ascii=False))
    return 0


def cmd_seal_image_review_evidence(args: argparse.Namespace) -> int:
    from .windows_webp_review import _seal_review_evidence

    work_dir = Path(args.workspace).resolve()
    relay = _path_in_workspace(work_dir, args.relay, must_exist=True)
    print(json.dumps(_seal_review_evidence(work_dir, relay), ensure_ascii=True))
    return 0


def cmd_image_preview_status(args: argparse.Namespace) -> int:
    from .data_plane_task import _cached_preview_discovery
    from .windows_image_preview import _preview_index_status

    work_dir = Path(args.workspace).resolve()
    roots = [str(Path(root).resolve()) for root in load_config(work_dir).get("game_roots", [])]
    discovery, _ = _cached_preview_discovery(work_dir, roots)
    index = _path_in_workspace(work_dir, args.index, must_exist=True)
    print(json.dumps(_preview_index_status(work_dir, index, discovery["bound_local_assets"])))
    return 0


def cmd_image_original_scale_status(args: argparse.Namespace) -> int:
    from .data_plane_task import _data_plane_relay_receipt_path, _selected_image_candidates

    work = Path(args.workspace).resolve()
    relay, task = _load_bound_data_plane_relay(work, _path_in_workspace(work, args.relay, must_exist=True))
    renderer = str(Path(__file__).with_name("windows_image_preview.py").resolve())
    if (task["worker_role"] != "image_ui_inventory" or not task.get("image_cohort_observations")
            or not any(binding["argv"][0] == renderer and "--original-scale" in binding["argv"][1:]
                       for binding in task.get("offline_processing", []))):
        raise ConfigurationError("E_WINDOWS_IMAGE_PREVIEW_NOT_BOUND")
    selected = _selected_image_candidates(task)
    receipt_path = _data_plane_relay_receipt_path(work, relay, task)
    receipt = json.loads(receipt_path.read_bytes()) if receipt_path.is_file() else {}
    if receipt.get("task_id") != task["task_id"] or not receipt.get("execution", {}).get("complete"):
        print(json.dumps({"status": "awaiting_receipt", "selected_ordinals": len(selected)}))
        return 0
    index = work / ".game-l10n/data-plane/windows-image-detail" / task["task_id"] / "index.json"
    if index.resolve() != index:
        raise ConfigurationError("E_WINDOWS_IMAGE_PREVIEW_BINDING_INVALID")
    if not index.is_file():
        print(json.dumps({"status": "renderer_output_absent", "selected_ordinals": len(selected)}))
        return 0
    allowed = {"original_scale", "decode_failed", "changed", "too_large", "animated"}
    if any("--blank-proof" in binding["argv"] for binding in task["offline_processing"]):
        allowed |= {"constant_raster", "nonuniform_raster"}
    seen = set()
    counts = {}
    for row in json.loads(index.read_bytes())["assets"]:
        ordinal, status = row.get("ordinal"), row.get("status")
        if type(ordinal) is not int or ordinal not in selected or ordinal in seen or status not in allowed:
            raise ConfigurationError("E_WINDOWS_IMAGE_PREVIEW_BINDING_INVALID")
        seen.add(ordinal)
        if status == "original_scale":
            name = f"ordinal-{ordinal:04d}.png"
            path = index.parent / name
            if row.get("file") != name or path.resolve() != path or not path.is_file():
                status = "original_scale_file_missing"
        counts[status] = counts.get(status, 0) + 1
    if seen != selected.keys():
        raise ConfigurationError("E_WINDOWS_IMAGE_PREVIEW_BINDING_INVALID")
    print(json.dumps({"status": "rendered", "selected_ordinals": len(selected), "counts": counts}))
    return 0


def cmd_image_vector_preview_status(args: argparse.Namespace) -> int:
    from .data_plane_task import _data_plane_relay_receipt_path, _selected_image_candidates
    from .static_svg_preview import UNSUPPORTED_KINDS

    work = Path(args.workspace).resolve()
    relay, task = _load_bound_data_plane_relay(work, _path_in_workspace(work, args.relay, must_exist=True))
    renderer = str(Path(__file__).with_name("static_svg_preview.py").resolve())
    if (task["worker_role"] != "image_ui_inventory" or not task.get("image_candidate_ordinals")
            or not any(binding["argv"][0] == renderer for binding in task.get("offline_processing", []))):
        raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
    selected = _selected_image_candidates(task)
    receipt_path = _data_plane_relay_receipt_path(work, relay, task)
    receipt = json.loads(receipt_path.read_bytes()) if receipt_path.is_file() else {}
    if receipt.get("task_id") != task["task_id"] or not receipt.get("execution", {}).get("complete"):
        print(json.dumps({"status": "awaiting_receipt", "selected_ordinals": len(selected)}))
        return 0
    index = work / ".game-l10n/data-plane/static-svg-preview" / task["task_id"] / "index.json"
    if index.resolve() != index:
        raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
    if not index.is_file():
        print(json.dumps({"status": "renderer_output_absent", "selected_ordinals": len(selected)}))
        return 0
    data = json.loads(index.read_bytes())
    seen = set()
    rendered = set()
    counts = {}
    unsupported: dict[str, list[int]] = {}
    for row in data["assets"]:
        ordinal, status = row.get("ordinal"), row.get("status")
        if (type(ordinal) is not int or ordinal not in selected or ordinal in seen
                or status not in ("previewed", "unsupported_svg", "source_changed")):
            raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
        seen.add(ordinal)
        if status == "previewed":
            rendered.add(ordinal)
        if status == "unsupported_svg":
            reason = row.get("reason", "unspecified")
            if reason != "unspecified" and reason not in UNSUPPORTED_KINDS:
                raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
            unsupported.setdefault(reason, []).append(ordinal)
        counts[status] = counts.get(status, 0) + 1
    for i, sheet in enumerate(data["sheets"], 1):
        expected = f"sheet-{i:03d}.svg"
        path = index.parent / expected
        if (sheet.get("file") != expected or path.resolve() != path or not path.is_file()
                or not isinstance(sheet.get("ordinals"), list) or not 1 <= len(sheet["ordinals"]) <= 6):
            raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
        for ordinal in sheet["ordinals"]:
            if type(ordinal) is not int or ordinal not in rendered:
                raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
            rendered.remove(ordinal)
    if seen != selected.keys() or rendered:
        raise ConfigurationError("E_STATIC_SVG_PREVIEW_NOT_BOUND")
    print(json.dumps({"status": "rendered", "selected_ordinals": len(selected), "counts": counts,
                      "unsupported_ordinals_by_reason": unsupported}))
    return 0


def cmd_accept_unreviewed_images(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = record_image_unreviewed_acceptance(
        work_dir,
        asset_ids=list(args.asset_id),
        user_requested=bool(args.user_requested),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_verify_image_localization_results(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    result = verify_image_localization_results(
        work_dir,
        _path_in_workspace(work_dir, args.inventory, must_exist=True),
        _path_in_workspace(work_dir, args.results, must_exist=True),
        game_roots=[Path(item) for item in config.get("game_roots", [])],
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_translate(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_direct_provider_pipeline(config, "game-l10n translate")
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    destination = _path_in_workspace(work_dir, args.output)
    if destination == source:
        raise ValueError("Translation output must be a separate patch file; the source is read-only")
    segments = read_segments(source)
    context_source = _path_in_workspace(
        work_dir, args.context_input or args.input, must_exist=True
    )
    if destination == context_source:
        raise ValueError("Translation output must not overwrite the verified context inventory")
    inventory_state = require_inventory_attestation(work_dir, context_source)
    inventory_segments = (
        segments if context_source == source else read_segments(context_source)
    )
    with live_processing_ui(
        operation="translation_pipeline", total_records=len(segments)
    ) as progress:
        progress.update(stage="context")
        context_pack, context_cached = _analyze_context(
            work_dir,
            inventory_segments,
            source_inventory_fingerprint=inventory_state["primary_fingerprint"],
            force=args.force_context,
            context_mode=args.context_mode,
        )
        progress.update(stage="translation")
        orchestrator = _orchestrator(
            work_dir, context_pack, progress_callback=progress.apply_event
        )
        results = orchestrator.translate_many(segments, force=args.force)
        progress.update(stage="finalizing")
        summary, exit_code = _finalize_translation_results(
            work_dir=work_dir,
            target_segments=segments,
            inventory_segments=inventory_segments,
            results=results,
            destination=destination,
            inventory_state=inventory_state,
            review_required=bool(config.get("routing", {}).get("require_review", True)),
            language_binding_state=language_binding(work_dir, config),
        )
        summary.update(
            {
                "cached": sum(item.from_cache for item in results),
                "context_cached": context_cached,
                "context_mode": context_pack.context_mode,
            }
        )
    print(json.dumps(summary))
    return exit_code


def cmd_review_existing(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_direct_provider_pipeline(config, "game-l10n review-existing")
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    existing_path = _path_in_workspace(work_dir, args.existing, must_exist=True)
    destination = _path_in_workspace(work_dir, args.output)
    if destination in {source, existing_path}:
        raise ValueError("Full re-review output must be a new artifact")
    segments = read_segments(source)
    context_source = _path_in_workspace(
        work_dir, args.context_input or args.input, must_exist=True
    )
    if destination == context_source:
        raise ValueError("Full re-review output must not overwrite the verified context inventory")
    inventory_state = require_inventory_attestation(work_dir, context_source)
    inventory_segments = (
        segments if context_source == source else read_segments(context_source)
    )
    with live_processing_ui(
        operation="review_pipeline", total_records=len(segments)
    ) as progress:
        progress.update(stage="context")
        context_pack, context_cached = _analyze_context(
            work_dir,
            inventory_segments,
            source_inventory_fingerprint=inventory_state["primary_fingerprint"],
            force=args.force_context,
            context_mode=args.context_mode,
        )
        from .validators import empty_target_allowed
        candidates = read_existing_translations(
            existing_path,
            empty_allowed_ids={item.id for item in segments if empty_target_allowed(item)},
        )
        progress.update(stage="review")
        results = _orchestrator(
            work_dir, context_pack, progress_callback=progress.apply_event
        ).review_existing_many(segments, candidates)
        progress.update(stage="finalizing")
        summary, exit_code = _finalize_translation_results(
            work_dir=work_dir,
            target_segments=segments,
            inventory_segments=inventory_segments,
            results=results,
            destination=destination,
            inventory_state=inventory_state,
            review_required=True,
            language_binding_state=language_binding(work_dir, config),
        )
        summary.update(
            {
                "mode": "full_existing_candidate_review",
                "context_cached": context_cached,
                "context_mode": context_pack.context_mode,
            }
        )
    print(json.dumps(summary))
    return exit_code


def cmd_resume_failures(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_direct_provider_pipeline(config, "game-l10n resume-failures")
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    destination = _path_in_workspace(work_dir, args.output)
    context_source = _path_in_workspace(
        work_dir, args.context_input or args.input, must_exist=True
    )
    if destination in {source, context_source}:
        raise ValueError("Resumed output must not overwrite source or context inventory data")
    inventory_state = require_inventory_attestation(work_dir, context_source)
    queue = load_failure_queue(work_dir, inventory_state["primary_fingerprint"])
    retry_ids = {
        item["target_id"]
        for item in queue["entries"]
        if item.get("retryable") is True and item.get("continuation_authorized", True) is True
    }
    if not retry_ids:
        raise ValueError("Failure queue has no authorized retryable targets")
    segments = read_segments(source)
    segment_by_id = {item.id: item for item in segments}
    if not retry_ids <= set(segment_by_id):
        raise ValueError("Failure queue contains targets absent from the current source")
    checkpoint = held_checkpoint_path(work_dir)
    if not checkpoint.is_file():
        raise ValueError("Held result checkpoint is missing")
    previous = {item.segment_id: item for item in read_translation_results(checkpoint)}
    if set(previous) != set(segment_by_id):
        raise ValueError("Held result checkpoint does not match the current target set")
    inventory_segments = (
        segments if context_source == source else read_segments(context_source)
    )
    retry_segments = [item for item in segments if item.id in retry_ids]
    with live_processing_ui(
        operation="failure_queue_resume", total_records=len(retry_segments)
    ) as progress:
        progress.update(stage="context")
        context_pack, context_cached = _analyze_context(
            work_dir,
            inventory_segments,
            source_inventory_fingerprint=inventory_state["primary_fingerprint"],
            force=args.force_context,
            context_mode=args.context_mode,
        )
        orchestrator = _orchestrator(
            work_dir, context_pack, progress_callback=progress.apply_event,
        )
        continuations = {
            item.id: orchestrator.continuation_status(item, previous[item.id])
            for item in retry_segments
        }
        retry_segments = [item for item in retry_segments if continuations[item.id]["eligible"]]
        if not retry_segments:
            print(json.dumps({
                "status": "repair_required", "next_action": "repair_failure_queue_continuation",
                "resumed_targets": 0, "continuations": continuations,
            }, ensure_ascii=False))
            return 2
        before_attempts = sum(len(previous[item.id].attempts) for item in retry_segments)
        progress.update(stage="translation")
        retried = orchestrator.continue_many(
            retry_segments, {item.id: previous[item.id] for item in retry_segments},
        )
        new_attempt_records = sum(len(item.attempts) for item in retried) - before_attempts
        previous.update({item.segment_id: item for item in retried})
        merged = [previous[item.id] for item in segments]
        progress.update(stage="finalizing")
        summary, exit_code = _finalize_translation_results(
            work_dir=work_dir,
            target_segments=segments,
            inventory_segments=inventory_segments,
            results=merged,
            destination=destination,
            inventory_state=inventory_state,
            review_required=bool(config.get("routing", {}).get("require_review", True)),
            language_binding_state=language_binding(work_dir, config),
        )
        summary.update(
            {
                "mode": "failure_queue_resume",
                "resumed_targets": len(retried),
                "new_attempt_records": new_attempt_records,
                "context_cached": context_cached,
                "context_mode": context_pack.context_mode,
            }
        )
    print(json.dumps(summary))
    return exit_code


def cmd_apply_user_correction(args: argparse.Namespace) -> int:
    if not args.user_requested:
        raise ValueError("Exact correction requires explicit user-supplied or user-approved wording")
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    base_results = (
        _path_in_workspace(work_dir, args.existing, must_exist=True)
        if args.existing
        else None
    )
    checkpoint = _path_in_workspace(work_dir, args.checkpoint, must_exist=True)
    request = _path_in_workspace(work_dir, args.request, must_exist=True)
    destination = _path_in_workspace(work_dir, args.output)
    if destination in {source, checkpoint, request} or (
        base_results is not None and destination == base_results
    ):
        raise ValueError("Correction output must be a new workspace artifact")
    inventory_state = require_inventory_attestation(work_dir, source)
    summary = apply_user_corrections(
        segments=read_segments(source),
        base_results_path=base_results,
        checkpoint_path=checkpoint,
        request_path=request,
        output_path=destination,
        expected_inventory_fingerprint=inventory_state["primary_fingerprint"],
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def cmd_correction_ui(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    checkpoint = _path_in_workspace(work_dir, args.checkpoint, must_exist=True)
    base_results = (
        _path_in_workspace(work_dir, args.existing, must_exist=True)
        if args.existing
        else None
    )
    state = _path_in_workspace(work_dir, args.state)
    request_output = _path_in_workspace(work_dir, args.request_output)
    corrected_output = _path_in_workspace(work_dir, args.output)
    agent_task = _path_in_workspace(work_dir, args.agent_task)
    paths = [source, checkpoint, state, request_output, corrected_output, agent_task]
    if base_results is not None:
        paths.append(base_results)
    if len(set(paths)) != len(paths):
        raise ValueError("Correction UI inputs, state, task, request, and output must be distinct")
    inventory_state = require_inventory_attestation(work_dir, source)
    correction_workspace = CorrectionWorkspace.prepare(
        state_path=state,
        source_path=source,
        checkpoint_path=checkpoint,
        base_results_path=base_results,
        request_output_path=request_output,
        corrected_output_path=corrected_output,
        agent_task_path=agent_task,
        agent_task_size=args.agent_task_size,
        expected_inventory_fingerprint=inventory_state["primary_fingerprint"],
    )
    serve_correction_ui(correction_workspace, port=args.port)
    return 0


def cmd_verify_inventory(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    if args.current_pair:
        if args.primary or args.independent:
            raise ValueError("--current-pair cannot be combined with explicit paths")
        require_control_plane_ready(work_dir)
        saved = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
        primary, independent = (_path_in_workspace(work_dir, saved[f"{role}_path"], must_exist=True)
                                for role in ("primary", "independent"))
        bindings = saved["constraint_inputs"][:2]
        if [item["path"] for item in bindings] != [str(primary), str(independent)]:
            raise ConfigurationError("E_INVENTORY_CACHED_PAIR_STALE")
        for item, path in zip(bindings, (primary, independent), strict=True):
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != item["sha256"]:
                    raise ConfigurationError("E_INVENTORY_CACHED_PAIR_STALE")
    else:
        if not args.primary or not args.independent:
            raise ValueError("--primary and --independent are both required without --current-pair")
        primary = _path_in_workspace(work_dir, args.primary, must_exist=True)
        independent = _path_in_workspace(work_dir, args.independent, must_exist=True)
    if primary == independent:
        raise ValueError("Primary and independent inventory files must differ")
    state = save_inventory_attestation(work_dir, primary, independent)
    if args.accept_unresolved_display:
        state = {**state, "user_display_skip": record_inventory_display_skip(work_dir, state)}
    public = _public_inventory_gate(state) if args.current_pair else state
    if args.current_pair and "user_display_skip" in state:
        public.update(primary_path=str(primary), user_display_skip=state["user_display_skip"])
    print(json.dumps(public))
    return 0 if state["static_complete"] or "user_display_skip" in state else 1


def cmd_record_runtime_coverage(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    report = _path_in_workspace(work_dir, args.report, must_exist=True)
    state = record_runtime_coverage(work_dir, report)
    print(json.dumps(state))
    return 0 if state["runtime_complete"] else 1


def cmd_analyze_context(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_direct_provider_pipeline(config, "game-l10n analyze-context")
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    inventory_state = require_inventory_attestation(work_dir, source)
    context_pack, cached = _analyze_context(
        work_dir,
        read_segments(source),
        source_inventory_fingerprint=inventory_state["primary_fingerprint"],
        force=args.force,
        context_mode=args.context_mode,
    )
    config = load_config(work_dir)
    output = _path_in_workspace(
        work_dir, config.get("files", {}).get("context_pack", "context/context-pack.json")
    )
    print(
        json.dumps(
            {
                "cached": cached,
                "gate_status": "success",
                "output": str(output),
                "context_mode": context_pack.context_mode,
                "scenes": len(context_pack.scene_summaries),
                "characters": len(context_pack.character_guides),
                "screens": len(context_pack.screen_flows),
                "features": len(context_pack.feature_guides),
                "knowledge_nodes": len(context_pack.knowledge_nodes),
            }
        )
    )
    return 0


def cmd_run_tool(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    if args.stage == "unpack":
        require_extractor_preparation(work_dir, config, activation)
    if activation.get("workspace_tools") is None:
        raise ValueError(
            "The selected SDK owns its engine tools; run the adapter command from its activated checkout"
        )
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    command = config.get("tools", {}).get(args.stage)
    if not isinstance(command, list) or not command:
        raise ValueError(f"No command configured for tool stage: {args.stage}")
    result = run_cached_tool(
        stage=args.stage,
        command=[str(item) for item in command],
        input_path=_source_path(work_dir, args.input, config),
        output_path=_path_in_workspace(work_dir, args.output),
        work_dir=work_dir,
        force=args.force,
    )
    print(json.dumps(result))
    return 0


def cmd_import_native_shard(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    result = import_native_shard(work_dir, source, args.name, model=args.model)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_import_native_wave(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = import_native_wave(
        work_dir,
        _path_in_workspace(work_dir, args.manifest, must_exist=True),
        _path_in_workspace(work_dir, args.input_dir, must_exist=True),
        args.wave,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_native_pass_step(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = native_control_step(
        work_dir,
        _path_in_workspace(work_dir, args.manifest, must_exist=True),
        _path_in_workspace(work_dir, args.results_dir),
        usage_event_id=args.usage_event_id,
        input_tokens=args.input_tokens,
        provider_cost_usd=args.provider_cost_usd,
        require_relay_receipt=True,
        require_runtime=True,
        resume_relay=getattr(args, "resume_relay", False),
        confirm_rewrite_workers_stopped=args.confirm_rewrite_workers_stopped,
        omp_handoff_width=args.omp_handoff_width,
        closed_omp_relay_owner=getattr(args, "closed_omp_relay_owner", None),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_native_resume_status(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    manifest = (
        _path_in_workspace(work_dir, args.manifest, must_exist=True)
        if args.manifest else None
    )
    if args.failure_counts:
        if manifest is None:
            raise ValueError("E_NATIVE_RESUME_TRANSLATION_CHECKPOINT_REQUIRED")
        print(json.dumps(native_translation_failure_counts(work_dir, manifest)))
        return 0
    result = native_resume_status(work_dir, manifest_path=manifest)
    result["core_runtime"] = _core_runtime()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["status"] == "invalid" else 0


def cmd_seal_native_wave_relay(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    if not args.relay_ended and not args.ended_task:
        raise ValueError(
            "E_NATIVE_RELAY_TERMINAL_STATE_REQUIRED: use --relay-ended after "
            "the relay lifecycle ends, or name legacy ended tasks explicitly"
        )
    result = seal_native_wave_relay(
        work_dir,
        _path_in_workspace(work_dir, args.dispatch, must_exist=True),
        ended_tasks=tuple(args.ended_task or ()),
        relay_ended=bool(args.relay_ended),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_validate_control_envelope(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    result = validate_control_envelope(
        work_dir,
        source,
        expected_role=args.expected_role,
        expected_stage=args.expected_stage,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_check_extractor_preparation(args: argparse.Namespace) -> int:
    from .data_plane_task import _atomic_json

    work_dir = Path(args.workspace).resolve()
    relay_path = _path_in_workspace(work_dir, args.relay, must_exist=True)
    result = None
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    envelope_path = _path_in_workspace(work_dir, relay["expected_envelope"])
    if envelope_path != work_dir / task["output_envelope"]:
        raise ConfigurationError("E_EXTRACTOR_PREPARATION_PENDING")
    verification_only = task.get("display_inventory_preparation", {}).get("verification_only") is True
    if verification_only and ("launch_contract" in relay or envelope_path.exists()):
        raise ConfigurationError("E_EXTRACTOR_PREPARATION_PENDING: verification relay already used or has a worker")
    try:
        result = check_extractor_preparation(work_dir, relay_path)
    except ConfigurationError as exc:
        if not verification_only:
            raise
        failure = envelope_path.with_name(envelope_path.name.replace("control-envelope.", "preparation-failure.", 1))
        _atomic_json(failure, {"task_id": task["task_id"], "fixture_error": str(exc)})
        _atomic_json(envelope_path, {
            "schema": "parr0t.control-envelope.v2", "worker_role": task["worker_role"],
            "stage": task["stage"], "status": "error", "target_ids": [],
            "counts": {"total": 1, "success": 0, "error": 1, "pending": 0},
            "issue_codes": ["integrity_invalid"],
            "artifact_paths": [task["output_artifact"], failure.relative_to(work_dir).as_posix()],
            "queue_transitions": [], "route_evidence_path": "",
        })
    if result is not None and result["status"] == "ready":
        cases = result["counts"]["cases"]
        envelope = {
            "schema": "parr0t.control-envelope.v2", "worker_role": task["worker_role"],
            "stage": task["stage"], "status": "success", "target_ids": [],
            "counts": {"total": cases, "success": cases, "error": 0, "pending": 0},
            "issue_codes": [], "artifact_paths": [result["attestation_path"]],
            "queue_transitions": [], "route_evidence_path": "",
        }
        if envelope_path.is_file() and json.loads(envelope_path.read_bytes()) != envelope:
            raise ConfigurationError("E_EXTRACTOR_PREPARATION_PENDING")
        if not envelope_path.exists():
            _atomic_json(envelope_path, envelope)
    if verification_only:
        result = seal_data_plane_task(work_dir, relay_path, worker_ended=True)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_sdk_repair_scope_status(args: argparse.Namespace) -> int:
    from .sdk_repair import _END_GATES, _scope_defaults, repair_scope_status

    try:
        work = Path(args.workspace).resolve()
        result = repair_scope_status(work, _path_in_workspace(work, args.relay, must_exist=True))
    except (GameL10nError, OSError, ValueError, TypeError, KeyError, AttributeError):
        print(json.dumps(_scope_defaults()))
        return 1
    print(json.dumps(result))
    return 0 if all(result[key] for key in _END_GATES if key != "repair_artifact_absent") else 1


def cmd_recover_completed_sdk_repair_seal(args: argparse.Namespace) -> int:
    from .sdk_repair import _scope_defaults, recover_completed_repair_seal, repair_scope_status

    work = Path(args.workspace).resolve()
    relay = None
    try:
        relay = _path_in_workspace(work, args.relay, must_exist=True)
        result = recover_completed_repair_seal(work, relay)
    except (GameL10nError, OSError, ValueError, TypeError, KeyError, AttributeError):
        print(json.dumps(repair_scope_status(work, relay) if relay is not None else _scope_defaults()))
        return 1
    print(json.dumps(result))
    return 0


def cmd_prepare_sdk_repair_recovery_request(args: argparse.Namespace) -> int:
    from .sdk_repair import prepare_recovery_request

    work = Path(args.workspace).resolve()
    relay = _path_in_workspace(work, args.relay, must_exist=True)
    result = prepare_recovery_request(work, relay, output=args.output)
    print(json.dumps(result))
    return 0


def cmd_recover_image_candidate_check(args: argparse.Namespace) -> int:
    from .extractor_preparation import recover_image_candidate_check

    work_dir = Path(args.workspace).resolve()
    relay = _path_in_workspace(work_dir, args.relay, must_exist=True)
    result = recover_image_candidate_check(work_dir, relay, load_config(work_dir))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_prepare_data_plane_task(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    if getattr(args, "context_reconcile_only", False):
        from .data_plane_task import _context_reconciliation_report

        allowed = {"command", "func", "workspace", "worker_role", "output", "context_reconcile_only"}
        if (args.worker_role != "context_analyzer" or any(
                value not in (None, False, "", []) for key, value in vars(args).items() if key not in allowed)):
            raise ConfigurationError("E_CONTEXT_RECONCILIATION_OPTIONS: report only accepts a context task directory")
        output = _path_in_workspace(work_dir, args.output) if args.output else data_plane_receipt_path(
            work_dir, "context_analyzer").parent
        try:
            result = _context_reconciliation_report(work_dir, config, output)
        except (GameL10nError, ValueError, OSError, KeyError, TypeError):
            raise ConfigurationError("E_CONTEXT_RECONCILIATION_INVALID") from None
        print(json.dumps(result, ensure_ascii=False))
        return 0
    runtime_isolation(work_dir, native_runtime(work_dir, required=True))
    purpose = getattr(args, "purpose", "")
    if not purpose and getattr(args, "image_review_from", None):
        purpose = IMAGE_COHORT_REVIEW_PURPOSE
    if not purpose and getattr(args, "image_revision_from", None):
        purpose = IMAGE_COHORT_REVISION_PURPOSE
    if request_path := getattr(args, "sdk_request", None):
        from .sdk_operations import prepare_operation
        request = json.loads(_path_in_workspace(work_dir, request_path, must_exist=True).read_bytes())
        if isinstance(request, dict) and "repair" in request:
            from .sdk_repair import require_repair_sdk_identity
            activation = require_repair_sdk_identity(work_dir, config)
        else:
            activation = require_sdk_activation(work_dir, config)
        options = prepare_operation(work_dir, activation, request,
                                    {key: value for key, value in vars(args).items() if key != "func"})
        config = {**config, "_sdk_operation": options}
    if reviewed_input := getattr(args, "reviewed_text_input", None):
        from .data_plane_task import VERIFIED_PARTIAL_PACKAGE_PURPOSE

        if not (purpose == VERIFIED_PARTIAL_PACKAGE_PURPOSE
                or (purpose == EXTRACTOR_PREPARATION_PURPOSE and args.prepare_display_application)):
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_PURPOSE")
        config = {**config, "_reviewed_text_input": str(_path_in_workspace(work_dir, reviewed_input, must_exist=True))}
    repair = getattr(args, "reviewed_pack_repair_from", None)
    if repair:
        from .data_plane_task import VERIFIED_PARTIAL_PACKAGE_PURPOSE, _data_plane_relay_receipt_path

        if not (reviewed_input and purpose == EXTRACTOR_PREPARATION_PURPOSE and args.prepare_display_application):
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_PURPOSE")
        previous = _path_in_workspace(work_dir, repair, must_exist=True)
        relay, task = _load_bound_data_plane_relay(work_dir, previous)
        receipt_path = _data_plane_relay_receipt_path(work_dir, relay, task)
        receipt = json.loads(receipt_path.read_bytes())
        bound = json.loads(Path(config["_reviewed_text_input"]).read_bytes())
        package = task.get("verified_partial_package", {})
        if (task.get("purpose") != VERIFIED_PARTIAL_PACKAGE_PURPOSE or package.get("reviewed_only") is not True
                or receipt.get("task_id") != task["task_id"] or receipt.get("status") != "error"
                or receipt.get("execution", {}).get("complete") is not True
                or any(package.get(key) != value for key, value in bound.items())):
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_REPAIR_BINDING")
        config = {**config, "_reviewed_pack_repair": {
            "relay": previous.relative_to(work_dir).as_posix(),
            "receipt": receipt_path.relative_to(work_dir).as_posix(),
            "receipt_sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
            "artifact_present": _path_in_workspace(work_dir, task["output_artifact"]).is_file(),
        }}
    if getattr(args, "verify_locale_display_coverage", False):
        if purpose != LOCALE_PROBE_PURPOSE:
            raise ConfigurationError("E_LOCALE_DISPLAY_COVERAGE_PROBE_REQUIRED")
        config = {**config, "_verify_locale_display_coverage": True}
    if getattr(args, "prepare_display_inventory", False):
        if purpose != EXTRACTOR_PREPARATION_PURPOSE or args.prepare_locale_adapter or args.prepare_display_application:
            raise ConfigurationError("E_DISPLAY_INVENTORY_PREPARATION_PURPOSE")
        config = {**config, "_prepare_display_inventory": True}
    if family := getattr(args, "display_repair_family", None):
        if not args.prepare_display_inventory or args.verify_prepared_display_drivers:
            raise ConfigurationError("E_DISPLAY_REPAIR_FAMILY_REQUIRES_RESIDUAL_PREPARATION")
        config = {**config, "_display_repair_family": family}
    if getattr(args, "verify_prepared_display_drivers", False):
        if not args.prepare_display_inventory:
            raise ConfigurationError("E_DISPLAY_INVENTORY_PREPARATION_PURPOSE")
        config = {**config, "_verify_prepared_display_drivers": True}
    if dialogue_relay := getattr(args, "missing_dialogue_cohort_from", None):
        if args.worker_role != "context_analyzer" or purpose:
            raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
        config = {**config, "_missing_dialogue_cohort": _read_missing_dialogue_cohort(
            work_dir, _path_in_workspace(work_dir, dialogue_relay, must_exist=True))}
    if cached_context := getattr(args, "retain_priority_context_workset", None):
        cohort = config.get("_missing_dialogue_cohort")
        if not cohort:
            raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
        path = _path_in_workspace(work_dir, cached_context, must_exist=True)
        payload = json.loads(path.read_bytes())
        if payload.get("schema") != "parr0t.context-qualified-workset.v1":
            raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_INVALID")
        hashes = {row.id: hashlib.sha256(row.source.encode("utf-8")).hexdigest() for row in read_segments(path)}
        if any(cohort["targets"].get(key) != digest for key, digest in hashes.items()):
            raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_SOURCE_CHANGED")
        config = {**config, "_missing_dialogue_prior_context": hashes}
    if getattr(args, "residual_context_seeds", False):
        cohort = config.get("_missing_dialogue_cohort", {})
        if not cohort.get("surface_groups"):
            raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
        targets = _cohort_context_representatives(cohort, config.get("_missing_dialogue_prior_context", {}))
        if not targets:
            print(json.dumps({"status": "no_new_context_targets", "targets": 0}))
            return 0
        config = {**config, "_missing_dialogue_cohort": {
            **cohort, "targets": targets, "sha256": stable_hash([cohort["sha256"], "context-seeds", targets]),
        }, "_missing_dialogue_prior_context": {}}
    if proof := getattr(args, "context_recovery_wave", None):
        if args.worker_role != "context_analyzer" or purpose:
            raise ConfigurationError("E_CONTEXT_RECOVERY_PROOF_INVALID")
        config = {**config, "_context_recovery_wave": _path_in_workspace(work_dir, proof, must_exist=True)}
    if getattr(args, "compact_failed_context_input", False):
        if args.worker_role != "context_analyzer" or purpose or getattr(args, "context_recovery_wave", None):
            raise ConfigurationError("E_CONTEXT_INPUT_REPAIR_INVALID")
        config = {**config, "_compact_failed_context_input": True}
    if getattr(args, "user_requested_context_fallback", False):
        if (args.worker_role != "context_analyzer" or purpose or not config.get("_missing_dialogue_cohort")
                or config.get("_compact_failed_context_input")):
            raise ConfigurationError("E_CONTEXT_FALLBACK_SCOPE_INVALID")
        config = {**config, "_user_requested_context_fallback": True}
    if getattr(args, "run_deterministic_inventory_in_relay", False):
        config = {**config, "_run_deterministic_inventory_in_relay": True}
    if getattr(args, "context_agreed_work_cohort", False):
        if args.worker_role != "context_analyzer" or purpose:
            raise ConfigurationError("E_CONTEXT_TASK_INVALID: work-only cohorts are limited to context analysis")
        config = {**config, "_context_agreed_work_cohort": True}
    activation = None
    if args.worker_role != "source_probe" or purpose:
        if config.get("_sdk_operation", {}).get("repair_admission"):
            from .sdk_repair import require_repair_sdk_identity
            activation = require_repair_sdk_identity(work_dir, config)
        else:
            activation = require_sdk_activation(work_dir, config)
    default_output = data_plane_receipt_path(work_dir, args.worker_role, purpose=purpose).parent
    if getattr(args, "prepare_display_application", False):
        default_output = default_output.with_name("display_application_preparation")
    output_value = args.output or str(default_output)
    refresh_media = getattr(args, "refresh_engine_media_assets_from", None)
    if config.get("_sdk_operation", {}).get("inspection_assets"):
        inspection_assets = [_source_path(work_dir, path, config)
                             for path in config["_sdk_operation"]["inspection_assets"]]
    elif prior_media := (getattr(args, "reuse_engine_media_assets_from", None) or refresh_media):
        from .data_plane_task import _data_plane_relay_receipt_path

        if args.worker_role != "image_ui_inventory" or purpose != ENGINE_MEDIA_BINDINGS_PURPOSE:
            raise ConfigurationError("E_ENGINE_MEDIA_SEED_CANDIDATES_REQUIRED")
        prior = _path_in_workspace(work_dir, prior_media, must_exist=True)
        old_relay, old_task = _load_bound_data_plane_relay(work_dir, prior)
        receipt = json.loads(_data_plane_relay_receipt_path(work_dir, old_relay, old_task).read_bytes())
        if (old_task.get("purpose") != purpose or receipt.get("task_id") != old_task["task_id"]
                or not receipt.get("execution", {}).get("complete")
                or (not refresh_media and (receipt.get("status") not in {"partial", "success"}
                    or old_task["output_artifact"] not in receipt.get("artifact_paths", [])))):
            raise ConfigurationError("E_ENGINE_MEDIA_SEED_CANDIDATES_REQUIRED")
        if refresh_media and old_task["sdk_activation"].get("target") != activation.get("target"):
            raise ConfigurationError("E_ENGINE_MEDIA_SEED_SDK_MISMATCH")
        inspection_assets = [Path(row["path"]) for row in old_task["bound_local_assets"]]
        if any(path.resolve() != path or not path.is_file() for path in inspection_assets):
            raise ConfigurationError("E_ENGINE_MEDIA_BINDINGS_INVALID")
        if refresh_media:
            inspection_assets = [_source_path(work_dir, str(path), config) for path in inspection_assets]
        elif any(hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]
                 for path, row in zip(inspection_assets, old_task["bound_local_assets"], strict=True)):
            raise ConfigurationError("E_ENGINE_MEDIA_BINDINGS_INVALID")
    else:
        inspection_assets = (
            [_source_path(work_dir, value, config) for value in args.inspection_asset]
            if args.inspection_asset else None
        )
    result = prepare_data_plane_task(
        work_dir,
        _path_in_workspace(work_dir, output_value),
        worker_role=args.worker_role,
        config=config,
        sdk_activation=activation,
        purpose=purpose,
        content_source_grant=(
            _path_in_workspace(
                work_dir,
                getattr(args, "content_source_grant", None),
                must_exist=True,
            )
            if getattr(args, "content_source_grant", None)
            else None
        ),
        content_source_scope=getattr(args, "content_source_scope", None) or "",
        inspection_assets=inspection_assets,
        offline_processing=(
            json.loads(_path_in_workspace(work_dir, args.offline_processing, must_exist=True).read_text(encoding="utf-8"))
            if args.offline_processing else None
        ),
        discard_unverified_receipt=args.discard_unverified_receipt,
        deterministic_inventory_worker=getattr(args, "deterministic_inventory_worker", False),
        prepare_locale_adapter=getattr(args, "prepare_locale_adapter", False),
        prepare_display_application=getattr(args, "prepare_display_application", False),
        user_requested_partial_package=args.user_requested_partial_package,
        image_preview_index=_path_in_workspace(work_dir, args.image_preview_index, must_exist=True)
        if getattr(args, "image_preview_index", None) else None,
        image_preview_sheets=getattr(args, "image_preview_sheet", None),
        image_preview_ordinals=getattr(args, "image_preview_ordinal", None),
        image_candidate_ordinals=getattr(args, "image_candidate_ordinal", None),
        image_draft_plan_from=_path_in_workspace(work_dir, args.image_draft_plan_from, must_exist=True)
        if getattr(args, "image_draft_plan_from", None) else None,
        image_draft_asset_ordinals=getattr(args, "image_draft_asset_ordinal", None),
        image_review_from=_path_in_workspace(work_dir, args.image_review_from, must_exist=True)
        if getattr(args, "image_review_from", None) else None,
        image_revision_from=_path_in_workspace(work_dir, args.image_revision_from, must_exist=True)
        if getattr(args, "image_revision_from", None) else None,
    )
    if (
        args.worker_role == "image_ui_inventory"
        and result.get("dispatch_allowed") is False
        and result.get("next_action") == EXTRACTOR_PREPARATION_ACTION
    ):
        requirements_path = result.get("extractor_requirements_path")
        requirements_sha256 = result.get("extractor_requirements_sha256")
        if not isinstance(requirements_path, str) or not isinstance(requirements_sha256, str):
            raise ConfigurationError("E_IMAGE_EXTRACTOR_REPAIR_INVALID")
        apply_extractor_requirements(
            work_dir,
            _path_in_workspace(work_dir, requirements_path, must_exist=True),
            requirements_sha256,
        )
        result["extractor_requirements_applied"] = True
        result["data_plane_task"] = _status_data_plane_task(
            work_dir, EXTRACTOR_PREPARATION_ACTION,
        )
    if result.get("status") == "ready":
        result["relay_prompt_line"] = "PARR0T_OMP_RELAY=" + result["relay_path"]
        if "local_worker_argv" not in result:
            bind_data_plane_launch(work_dir, work_dir / result["relay_path"])
            result["worker_prompt_policy"] = "include_launch_contract_worker_prompt_and_any_worker_prompt_line_verbatim_in_each_task"
        runtime = native_runtime(work_dir)
        if runtime["host"] == "omp" and runtime.get("transport", "collaboration") == "collaboration":
            result["tool_transport"] = tool_transport_contract(
                prompt=runtime.get("omp_isolation") == "prompt"
            )
        if runtime.get("transport") == "native-host-api":
            result.update(
                executor="native-host-api",
                broker_command=[
                    "game-l10n", "run-native-broker", "--workspace",
                    str(work_dir), "--relay", result["relay_path"],
                ],
            )
    if repair:
        result["prior_pack_artifact_present"] = config["_reviewed_pack_repair"]["artifact_present"]
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _sealed_sdk_operation(work_dir: Path, relay_path: Path) -> tuple[dict, dict, Path]:
    from .data_plane_task import _data_plane_relay_receipt_path
    from .sdk_operations import operation_metadata

    require_control_plane_ready(work_dir)
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    receipt = json.loads(_data_plane_relay_receipt_path(work_dir, relay, task).read_bytes())
    if (not task.get("sdk_operation") or receipt.get("task_id") != task["task_id"]
            or receipt.get("status") not in {"success", "partial"}
            or receipt.get("execution", {}).get("complete") is not True
            or task["output_artifact"] not in receipt.get("artifact_paths", ())):
        raise ConfigurationError("E_SDK_OPERATION_RECOVERY_REQUIRED")
    artifact = _path_in_workspace(work_dir, task["output_artifact"], must_exist=True)
    metadata = operation_metadata(work_dir, task)
    if receipt.get("sdk_metadata_sha256") != stable_hash(metadata):
        raise ConfigurationError("E_SDK_OPERATION_METADATA_INVALID")
    return task, metadata, artifact


def cmd_sdk_operation_status(args: argparse.Namespace) -> int:
    _, metadata, artifact = _sealed_sdk_operation(
        Path(args.workspace).resolve(),
        _path_in_workspace(Path(args.workspace).resolve(), args.relay, must_exist=True),
    )
    print(json.dumps({"metadata": metadata, "artifact": str(artifact)}))
    return 0


def _cohort_context_representatives(cohort, qualified):
    sources = cohort["targets"]
    return {ids[0]: sources[ids[0]] for ids in cohort["surface_groups"].values()
            if not any(qualified.get(target) == sources[target] for target in ids)}


def _read_missing_dialogue_cohort(work_dir: Path, relay_path: Path) -> dict:
    require_control_plane_ready(work_dir)
    task, report, artifact = _sealed_sdk_operation(work_dir, relay_path)
    proof = report.get("work_cohort")
    if not proof:
        raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
    path = _path_in_workspace(work_dir, str(artifact.with_suffix(".missing-dialogue.json")), must_exist=True)
    raw = path.read_bytes()
    subset = json.loads(raw)
    state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
    if (hashlib.sha256(raw).hexdigest() != proof["sha256"] or subset["task_id"] != task["task_id"]
            or len(subset["targets"]) != proof["targets"]
            or str(_path_in_workspace(work_dir, subset["inventory"], must_exist=True)) != state["primary_path"]
            or subset["inventory_sha256"] != state["constraint_inputs"][0]["sha256"]):
        raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
    return {**subset, "sha256": proof["sha256"]}


def _reviewed_text_artifact_path(
    work_dir: Path, relay_path: Path, task: dict, receipt: dict, *, first_review: bool = False,
) -> Path | None:
    from zipfile import BadZipFile

    from .data_plane_task import _check_reviewed_text_archive, _check_reviewed_text_archive_integrity
    from .native_runtime import native_launch_evidence, require_native_workers_ended

    artifact = task["output_artifact"]
    if receipt["status"] == "success":
        if receipt.get("artifact_paths") != [artifact]:
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_BINDING")
        return _path_in_workspace(work_dir, artifact, must_exist=True)
    if receipt["status"] != "error":
        return None
    if receipt["issue_codes"] == ["E_NATIVE_WORKER_MODEL_UNAVAILABLE"]:
        launch = native_launch_evidence(work_dir, relay_path)
        if (launch["host"] != "omp" or launch["model_failure_code"] != "host_dispatch_denied"
                or launch["issue_codes"] != receipt["issue_codes"]
                or launch["started_workers"] != 1 or launch["expected_workers"] != 1):
            return None
    elif receipt["issue_codes"] != ["malformed_response"]:
        return None
    # A malformed worker envelope does not invalidate an independently bound
    # package. Recover only the verified artifact; preserve the error receipt.
    candidate = _path_in_workspace(work_dir, artifact)
    if not candidate.is_file():
        return None
    try:
        require_native_workers_ended(work_dir, relay_path, require_terminal_evidence=True)
        check = _check_reviewed_text_archive_integrity if first_review else _check_reviewed_text_archive
        check(work_dir, candidate, task["verified_partial_package"])
    except (BadZipFile, ConfigurationError, OSError, ValueError):
        return None
    return candidate


def cmd_reviewed_text_package_status(args: argparse.Namespace) -> int:
    from .data_plane_task import VERIFIED_PARTIAL_PACKAGE_PURPOSE, _data_plane_relay_receipt_path

    work_dir = Path(args.workspace).resolve()
    require_control_plane_ready(work_dir)
    relay_path = _path_in_workspace(work_dir, args.relay, must_exist=True)
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    receipt = json.loads(_data_plane_relay_receipt_path(work_dir, relay, task).read_bytes())
    if (task.get("purpose") != VERIFIED_PARTIAL_PACKAGE_PURPOSE
            or not (task.get("verified_partial_package", {}).get("reviewed_only")
                    or task.get("verified_partial_package", {}).get("user_accepted"))
            or receipt.get("task_id") != task["task_id"]
            or receipt.get("execution", {}).get("complete") is not True):
        raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_BINDING")
    output = {"status": receipt["status"], "issues": receipt["issue_codes"]}
    binding = task["verified_partial_package"]
    required_results = getattr(args, "required_reviewed_results", None)
    if required_results and binding.get("current_snapshot") is not True:
        raise ConfigurationError("E_REQUIRED_REVIEWED_COMPARE_SNAPSHOT_REQUIRED")
    package_path = _reviewed_text_artifact_path(work_dir, relay_path, task, receipt)
    if package_path is not None and receipt["status"] != "success":
        output.update(status="artifact_verified", receipt_status="error")
    if package_path is not None:
        with package_path.open("rb") as stream:
            package_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        # Report counts from the ZIP, not loosely related review queues.
        if binding.get("current_snapshot") is True:
            from zipfile import ZipFile
            from .release_checkpoint import CHECKPOINT_NAME

            with ZipFile(package_path) as archive:
                entries = json.loads(archive.read(CHECKPOINT_NAME))["entries"]
            reviewed = sum(row["status"] == "reviewed" for row in entries)
            output.update(package=str(package_path), sha256=package_sha256, reviewed=reviewed,
                          user_accepted=len(entries) - reviewed, unavailable_source_candidates=(
                              binding["reviewed"] + binding.get("user_accepted", 0) - len(entries)
                          ))
            if required_results:
                from .native_review import _approved_package_row
                from .release_checkpoint import _required_reviewed_counts

                required = read_translation_results(
                    _path_in_workspace(work_dir, required_results, must_exist=True))
                if (not required or len({row.segment_id for row in required}) != len(required)
                        or any(row.status != "reviewed" or not _approved_package_row(work_dir, row, {})
                               for row in required)):
                    raise ConfigurationError("E_REQUIRED_REVIEWED_RESULTS_INVALID")
                coverage = _required_reviewed_counts(entries, required)
                output.update(coverage)
                if coverage["required_applied"] != coverage["required_reviewed"]:
                    output.update(status="error", issues=[*output["issues"], "E_REQUIRED_REVIEWED_NOT_PACKAGED"])
        else:
            output.update(package=str(package_path), sha256=package_sha256, reviewed=binding["reviewed"])
            if user_accepted := binding.get("user_accepted"):
                output["user_accepted"] = user_accepted
    elif receipt["status"] == "error":
        path = _path_in_workspace(work_dir, task["output_envelope"]).with_name("pack-build-failure.json")
        if path.resolve() != path:
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_BINDING")
        if path.is_file():
            failure = json.loads(path.read_bytes())
            if failure.get("task_id") != task["task_id"]:
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            code = str(failure.get("detail", "")).partition(":")[0]
            allowed = {
                "E_REVIEWED_PACK_PATH", "E_REVIEWED_PACK_SOURCE_CHANGED", "E_REVIEWED_PACK_UNBOUND_ROUTE",
                "E_REVIEWED_PACK_INVENTORY_CHANGED", "E_REVIEWED_PACK_CANDIDATES_CHANGED",
                "E_REVIEWED_PACK_NO_VERIFIED_ORIGINALS",
                "E_REVIEWED_PACK_OPERAND", "E_REVIEWED_PACK_CONTROL_CHANGED", "E_REVIEWED_PACK_ROUNDTRIP",
                "E_REVIEWED_PACK_RELAY", "E_REVIEWED_PACK_POLICY", "E_REVIEWED_PACK_INVENTORY",
                "E_REVIEWED_PACK_SELECTION", "E_REVIEWED_PACK_APPROVAL", "E_REVIEWED_PACK_OUTPUT",
                "E_REVIEWED_PACK_SOURCE", "replacement is not an eligible display target",
                "protected control sequence changed",
            }
            output["build_failure"] = code if code in allowed else "unclassified_local_build_failure"
    print(json.dumps(output))
    return 0


def cmd_engine_media_bindings_status(args: argparse.Namespace) -> int:
    from .image_localization import _verify_engine_media_binding_probe, require_image_inspection_requested

    work_dir = Path(args.workspace).resolve()
    require_control_plane_ready(work_dir)
    require_image_inspection_requested(work_dir)
    relay_path = _path_in_workspace(work_dir, args.relay, must_exist=True)
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    purpose = ENGINE_MEDIA_BINDINGS_PURPOSE
    if task.get("purpose") != purpose:
        raise ConfigurationError("E_ENGINE_MEDIA_BINDINGS_INVALID")
    receipt_path = data_plane_receipt_path(work_dir, "image_ui_inventory", purpose=purpose)
    public = current_data_plane_receipt(work_dir, "image_ui_inventory", purpose=purpose)
    if public is None or public["status"] not in {"success", "partial"}:
        envelope = _path_in_workspace(work_dir, task["output_envelope"])
        artifact = _path_in_workspace(work_dir, task["output_artifact"])
        envelope_json_valid = False
        if envelope.is_file():
            try:
                json.loads(envelope.read_text(encoding="utf-8"))
                envelope_json_valid = True
            except json.JSONDecodeError:
                pass
        print(json.dumps({"status": "pending", "receipt": public, "probe_output": {
            "envelope_exists": envelope.is_file(), "envelope_json_valid": envelope_json_valid,
            "artifact_exists": artifact.is_file(),
            "receipt_matches_task": bool(public is not None and
                json.loads(receipt_path.read_text(encoding="utf-8")).get("task_id") == relay["task_id"]),
        }}, ensure_ascii=False))
        return 0
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    artifact = _path_in_workspace(work_dir, task["output_artifact"], must_exist=True)
    sidecar = _path_in_workspace(work_dir, str(artifact.with_suffix(".sha256.txt")), must_exist=True)
    if (receipt["task_id"] != relay["task_id"]
            or task["output_artifact"] not in receipt["artifact_paths"]
            or sidecar.read_text(encoding="ascii") != hashlib.sha256(artifact.read_bytes()).hexdigest()):
        raise ConfigurationError("E_ENGINE_MEDIA_BINDINGS_INVALID")
    metadata = _verify_engine_media_binding_probe(work_dir, artifact, task)
    verify_final_text = getattr(args, "verify_fonts_against_final_text", False)
    if args.verify_fonts or verify_final_text:
        from .font_coverage import _font_probe_counts, _text_codepoints
        import struct
        import zlib

        final_codepoints = None
        if verify_final_text:
            config = load_config(work_dir)
            completion, issue = _read_status_object(
                work_dir / ".game-l10n/completion-attestation.json",
                label="COMPLETION_ATTESTATION", expected_schema=COMPLETION_SCHEMA,
            )
            if (issue or completion is None or not _completion_state_valid(completion)
                    or not completion["static_completion"] or not completion["semantic_completion"]
                    or completion["target_language"]["binding"] != language_binding(work_dir, config)
                    or _completion_result_issue(work_dir, completion)):
                raise ConfigurationError("E_FONT_PROBE_REQUIRES_FINALIZED_TEXT")
            rows = read_translation_results(Path(completion["result_artifact"]["path"]))
            final_codepoints = _text_codepoints(row.text for row in rows)

        fonts = {}
        for item in metadata["references"]:
            if item["kind"] == "font" and item["exists"]:
                name = item["path"]
                try:
                    fonts[name] = {"status": "verified", **_font_probe_counts(Path(name), final_codepoints)}
                except (OSError, ValueError, struct.error, zlib.error):
                    fonts[name] = {"status": "format_unverified"}
        metadata["font_coverage"] = fonts
    print(json.dumps({**public, **metadata}, ensure_ascii=True))
    return 0


def cmd_native_runtime(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    show_operational_policy = getattr(args, "operational_policy", False)
    if show_operational_policy and args.host:
        raise ConfigurationError("E_NATIVE_RUNTIME_INVALID: --operational-policy is read-only")
    if args.host:
        models = {}
        for binding in args.model or []:
            route, separator, model = binding.partition("=")
            if not separator or route in models:
                raise ValueError("E_NATIVE_RUNTIME_INVALID: repeat --model route=exact-model once per route")
            models[route] = model
        role_models = {}
        for binding in getattr(args, "role_model", None) or []:
            role, separator, model = binding.partition("=")
            if not separator or role in role_models:
                raise ValueError("E_NATIVE_RUNTIME_INVALID: repeat --role-model role=exact-model once per role")
            role_models[role] = model
        result = configure_native_runtime(
            work_dir, args.host, models, transport=getattr(args, "transport", None),
            omp_isolation=getattr(args, "omp_isolation", None),
            role_models=role_models,
            user_requested_models=getattr(args, "user_requested_models", False),
            host_policy_fingerprint=getattr(args, "host_policy_fingerprint", None),
            retired_routes=tuple(getattr(args, "retire_route", ()) or ()),
        )
    else:
        if (args.model or getattr(args, "role_model", None)
                or getattr(args, "retire_route", None)
                or getattr(args, "user_requested_models", False)
                or getattr(args, "transport", None) or getattr(args, "omp_isolation", None)
                or getattr(args, "host_policy_fingerprint", None)):
            raise ValueError("E_NATIVE_RUNTIME_INVALID: model overrides require --host")
        result = native_runtime(work_dir, required=True)
        if show_operational_policy:
            from .native_runtime import active_execution_environment_policy

            result = {
                "host": result["host"],
                "omp_isolation": result.get("omp_isolation"),
                "execution_environment_policy": active_execution_environment_policy(work_dir),
                "translation_route_plan": _native_translation_retry_plan(work_dir, load_config(work_dir)),
            }
        role_policy = read_user_role_policy(work_dir)
        if role_policy["locked_roles"] or role_policy["denied_model_prefixes"]:
            result = {**result, "user_role_policy": role_policy}
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_native_model_match(args: argparse.Namespace) -> int:
    from .native_host import match_omp_model

    result = match_omp_model(Path(args.workspace).resolve(), args.requested or "",
                             provider=args.provider, eligible=args.eligible_model,
                             default_role=getattr(args, "default_role", None))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_configure_native_host(args: argparse.Namespace) -> int:
    from .native_host import HOST_PROTOCOL, NEON_OPENCODEX_PROTOCOL
    from .neon_host import DEFAULT_OPENCODEX_ENDPOINT

    protocol = (
        NEON_OPENCODEX_PROTOCOL
        if getattr(args, "protocol", "native-host-api") == "neon-opencodex-proxy"
        else HOST_PROTOCOL
    )
    endpoint = args.endpoint or (
        DEFAULT_OPENCODEX_ENDPOINT if protocol == NEON_OPENCODEX_PROTOCOL else None
    )
    if not endpoint:
        raise ConfigurationError("E_NATIVE_HOST_PROFILE_INVALID: --endpoint is required")
    result = configure_native_host(
        Path(args.workspace).resolve(), args.host, endpoint, args.api_key_env,
        protocol=protocol, max_workers=getattr(args, "max_workers", None),
    )
    print(json.dumps(result))
    return 0


def cmd_probe_native_host(args: argparse.Namespace) -> int:
    result = probe_native_host(Path(args.workspace).resolve(), args.route, live=args.live)
    print(json.dumps(result))
    return 0


def cmd_run_native_broker(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    # Discovery has no active SDK yet; all other task roles retain their gate.
    relay = _path_in_workspace(work_dir, args.relay, must_exist=True)
    from .native_broker import broker_progress_metadata
    metadata = broker_progress_metadata(work_dir, relay)
    if metadata["requires_sdk"]:
        require_sdk_activation(work_dir, load_config(work_dir))
    with live_processing_ui(operation="native_broker", total_records=metadata["records"]) as progress:
        result = run_native_broker(work_dir, relay, progress=progress.update)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_run_neon_pass(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    manifest = _path_in_workspace(work_dir, args.manifest, must_exist=True)
    results_dir = _path_in_workspace(work_dir, args.results_dir)
    max_waves = args.max_waves
    if max_waves is not None and max_waves < 1:
        raise ConfigurationError("E_NATIVE_NEON_MAX_WAVES_INVALID")
    waves_executed = 0
    receipts: list[dict[str, Any]] = []
    subagent_handoff: dict[str, Any] | None = None
    while True:
        step = native_control_step(
            work_dir, manifest, results_dir,
            require_relay_receipt=True, require_runtime=True,
        )
        relay_info = step.get("relay") or {}
        if step["action"] != "dispatch_isolated_wave_relay":
            break
        if relay_info.get("executor") != "native-host-api" or not relay_info.get("dispatch"):
            break
        if max_waves is not None and waves_executed >= max_waves:
            break
        relay_path = _path_in_workspace(work_dir, relay_info["dispatch"], must_exist=True)
        sealed = run_native_broker(work_dir, relay_path, poll_seconds=0)
        if sealed.get("status") == "subagent_dispatch_required":
            subagent_handoff = sealed
            break
        receipts.append({
            "wave": step["wave"],
            "receipt": sealed.get("receipt"),
            "status": sealed.get("status"),
            "issue_codes": sealed.get("issue_codes", []),
            "timing": sealed.get("timing"),
        })
        waves_executed += 1
        if sealed.get("status") == "pending" or sealed.get("issue_codes"):
            step = native_control_step(
                work_dir, manifest, results_dir,
                require_relay_receipt=True, require_runtime=True,
            )
            break
    payload = {
        "schema": "parr0t.neon-pass-run.v1",
        "waves_executed": waves_executed,
        "receipts": receipts,
        "final_step": step,
    }
    if subagent_handoff is not None:
        payload["subagent_dispatch_required"] = subagent_handoff
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if subagent_handoff is not None or step["action"] in {"aggregate_completed_pass", "dispatch_isolated_wave_relay"} else 1


def cmd_render_native_task_view(args: argparse.Namespace) -> int:
    from .neon_host import render_native_task_view

    work_dir = Path(args.workspace).resolve()
    load_config(work_dir)
    manifest = _path_in_workspace(work_dir, args.manifest, must_exist=True)
    task = _path_in_workspace(work_dir, args.task, must_exist=True)
    output = _path_in_workspace(work_dir, args.output) if getattr(args, "output", None) else None
    result = render_native_task_view(work_dir, manifest, task, output_path=output)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


def cmd_validate_native_task_result(args: argparse.Namespace) -> int:
    from .neon_host import validate_native_task_result

    work_dir = Path(args.workspace).resolve()
    load_config(work_dir)
    manifest = _path_in_workspace(work_dir, args.manifest, must_exist=True)
    task = _path_in_workspace(work_dir, args.task, must_exist=True)
    result_path = _path_in_workspace(work_dir, args.result)
    report = validate_native_task_result(work_dir, manifest, task, result_path)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("valid") else 1


def cmd_compile_terminology_guidance(args: argparse.Namespace) -> int:
    from .terminology_guidance import audit_review_context_readiness, compile_terminology_guidance

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    if args.check_only:
        payload = audit_review_context_readiness(work_dir)
    else:
        payload = compile_terminology_guidance(
            work_dir,
            resolve_conflicts_via_sol=bool(args.resolve_conflicts_via_sol),
            extract_proper_nouns_via_sol=bool(args.extract_proper_nouns_via_sol),
            promote_safe_glossary=bool(args.promote_safe_glossary),
        )
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_filter_rewrite_queue(args: argparse.Namespace) -> int:
    from .terminology_guidance import filter_rewrite_queues

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    payload = filter_rewrite_queues(
        work_dir,
        [Path(p) for p in args.input],
        max_concurrency=int(args.max_concurrency),
    )
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_render_progress_dashboard(args: argparse.Namespace) -> int:
    from .antigravity_sdk import record_activity_event, render_progress_dashboard

    work_dir = Path(args.workspace).resolve()
    if args.log_stage and args.log_event:
        record_activity_event(
            work_dir,
            stage=args.log_stage,
            event=args.log_event,
            status=args.log_status,
        )
    elif args.log_stage or args.log_event:
        raise ConfigurationError("E_ANTIGRAVITY_ACTIVITY_ARGS: provide both --log-stage and --log-event")
    result = render_progress_dashboard(
        work_dir,
        html_out=(Path(args.html_out).resolve() if args.html_out else None),
        md_out=(Path(args.md_out).resolve() if args.md_out else None),
        state_out=(Path(args.state_out).resolve() if args.state_out else None),
        log_out=(Path(args.log_out).resolve() if args.log_out else None),
        state_url=args.state_url,
        log_url=args.log_url,
        api_url=args.api_url,
        api_logs_url=args.api_logs_url,
        api_limits_url=args.api_limits_url,
        api_streams_url=args.api_streams_url,
        poll_ms=int(args.poll_ms),
        refresh_unique=bool(args.refresh_unique_cache),
        approved_binding=(Path(args.approved_binding) if args.approved_binding else None),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_watch_progress_dashboard(args: argparse.Namespace) -> int:
    from .antigravity_sdk import watch_progress_dashboard

    work_dir = Path(args.workspace).resolve()
    state_out = Path(args.state_out).resolve() if args.state_out else None
    log_out = Path(args.log_out).resolve() if args.log_out else None
    html_out = Path(args.html_out).resolve() if args.html_out else None
    md_out = Path(args.md_out).resolve() if args.md_out else None

    def _emit_start(payload: dict[str, object]) -> None:
        if args.max_ticks == 0:
            print(json.dumps(payload, ensure_ascii=False), flush=True)

    result = watch_progress_dashboard(
        work_dir,
        state_out=state_out,
        log_out=log_out,
        html_out=html_out,
        md_out=md_out,
        interval_seconds=float(args.interval_seconds),
        resume_refresh_seconds=float(args.resume_refresh_seconds),
        max_ticks=int(args.max_ticks),
        serve_http=bool(args.serve_http),
        http_port=int(args.http_port),
        on_start=_emit_start,
    )
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def cmd_record_native_launch(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = record_native_launch(
        work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True),
        event=args.event, task=args.task, worker_id=args.worker_id,
        model=args.model, observed_model=args.observed_model, failure_code=args.failure_code,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0



def cmd_record_data_plane_failure(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = record_data_plane_failure(
        work_dir,
        _path_in_workspace(work_dir, args.relay, must_exist=True),
        failure_code=args.failure_code,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0
def cmd_record_data_plane_relay_event(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = record_data_plane_relay_event(
        work_dir,
        _path_in_workspace(work_dir, args.relay, must_exist=True),
        event=args.event,
        slot=args.slot,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_claim_context_chunk(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = claim_context_chunk(
        work_dir,
        _path_in_workspace(work_dir, args.task, must_exist=True),
        slot=args.slot,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_commit_context_fragment(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = commit_context_fragment(
        work_dir,
        _path_in_workspace(work_dir, args.task, must_exist=True),
        _path_in_workspace(work_dir, args.claim, must_exist=True),
        _path_in_workspace(work_dir, args.result, must_exist=True),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _verified_completed_review_sources(work_dir: Path, config: dict) -> dict[str, str]:
    completion, issue = _read_status_object(
        work_dir / ".game-l10n/completion-attestation.json", label="COMPLETION_ATTESTATION",
        expected_schema=COMPLETION_SCHEMA,
    )
    if (issue or completion is None or not _completion_state_valid(completion)
            or not completion["semantic_completion"]
            or completion["target_language"]["binding"] != language_binding(work_dir, config)
            or _completion_result_issue(work_dir, completion)):
        raise ConfigurationError("E_CONTEXT_WORKSET_PRIOR_REVIEW_UNVERIFIED")
    results = read_translation_results(Path(completion["result_artifact"]["path"]))
    return {row.segment_id: row.source for row in results
            if row.status == "reviewed" and row.acceptance_authority == "reviewer"
            and row.candidate_digest == stable_hash(row.text)}


def _retained_review_sources(args, work_dir, config):
    from .data_plane_task import _reviewed_package_binding
    from .native_review import _approved_package_row

    retained = (_verified_completed_review_sources(work_dir, config)
                if getattr(args, "retain_completed_review", False) else {})
    for name in getattr(args, "retain_approved_results", ()):
        path = _path_in_workspace(work_dir, name, must_exist=True)
        binding = _reviewed_package_binding(work_dir, path.with_suffix(".binding.json"))
        if work_dir / binding["result"] != path or binding.get("user_accepted"):
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
        rows = read_translation_results(path)
        if len(rows) != binding["reviewed"] or len({row.segment_id for row in rows}) != len(rows):
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
        for row in rows:
            if row.status != "reviewed" or not _approved_package_row(work_dir, row, {}):
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
            if row.segment_id in retained and retained[row.segment_id] != row.source:
                raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_SOURCE_CHANGED")
            retained[row.segment_id] = row.source
    return retained


def cmd_export_context_workset(args: argparse.Namespace) -> int:
    from .data_plane_task import export_context_workset, export_deterministic_ui_workset
    from .native_followup import verified_native_translation_sources

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    if relay := getattr(args, "missing_dialogue_cohort_from", None):
        if args.deterministic_ui_only:
            raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
        config = {**config, "_missing_dialogue_cohort": _read_missing_dialogue_cohort(
            work_dir, _path_in_workspace(work_dir, relay, must_exist=True))}
    if context_relay := getattr(args, "context_relay", None):
        config = {**config, "_context_workset_relay": _path_in_workspace(work_dir, context_relay, must_exist=True)}
    retained = _retained_review_sources(args, work_dir, config)
    for value in getattr(args, "previous_native_pass", ()):
        manifest = _path_in_workspace(work_dir, value, must_exist=True)
        for target, source in verified_native_translation_sources(work_dir, manifest).items():
            if target in retained and retained[target] != source:
                raise ConfigurationError("E_CONTEXT_WORKSET_PREDECESSOR_SOURCE_CHANGED")
            retained[target] = source
    output = _path_in_workspace(work_dir, args.output)
    previous = [_path_in_workspace(work_dir, path, must_exist=True) for path in args.previous]
    if args.deterministic_ui_only:
        final = export_deterministic_ui_workset(
            work_dir, output, retained=retained, previous=previous,
            context_relay=config.get("_context_workset_relay"),
        )
    else:
        final = export_context_workset(
            work_dir, output, retained=retained, previous=previous, config=config,
            include_committed_active=args.include_committed_active,
        )
    print(json.dumps(final, ensure_ascii=False))
    return 0




def cmd_finalize_context_fragments(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = finalize_context_fragments(
        work_dir,
        _path_in_workspace(work_dir, args.task, must_exist=True),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"success", "partial"} else 1


def cmd_accept_incomplete_context(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = accept_incomplete_context(work_dir, expected_missing=args.expected_missing)
    print(json.dumps(result, ensure_ascii=False))
    return 0




def _cmd_context_claim_status(args: argparse.Namespace) -> int:
    from .data_plane_task import _context_claim_status

    work_dir = Path(args.workspace).resolve()
    relay = _path_in_workspace(work_dir, args.relay, must_exist=True)
    print(json.dumps(_context_claim_status(work_dir, relay)))
    return 0


def cmd_seal_data_plane_task(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = seal_data_plane_task(
        work_dir,
        _path_in_workspace(work_dir, args.relay, must_exist=True),
        worker_ended=args.worker_ended,
    )
    print(json.dumps(result, ensure_ascii=False))
    # ``--worker-ended`` is a categorical close operation.  An error receipt is
    # a successfully recorded outcome, not a CLI failure that authorizes a
    # relay to improvise prose or retry outside the core contract.
    return 0 if args.worker_ended or result["status"] in {"success", "partial"} else 1


def cmd_run_bound_locale_inventory(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = run_bound_locale_inventory(work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_control_plane_status(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    print(
        json.dumps(
            {
                "control_plane": public_control_plane_state(control_plane_state(work_dir)),
                "entry_gate": public_control_plane_entry_state(
                    control_plane_entry_state(work_dir)
                ),
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_enter_control_plane(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    if not args.contracts_read or not args.source_unopened:
        raise ConfigurationError(
            "E_CONTROL_PLANE_ENTRY_ASSERTION_REQUIRED: confirm the required contracts were "
            "read and the parent has not opened or searched game content"
        )
    result = establish_control_plane_entry(work_dir)
    print(json.dumps(public_control_plane_entry_state(result), ensure_ascii=False))
    return 0


def cmd_record_control_plane_leak(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    result = record_control_plane_leak(work_dir, args.incident_code)
    print(json.dumps(public_control_plane_state(result), ensure_ascii=False))
    return 0


def cmd_resume_control_plane(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    if (
        not args.fresh_session_confirmed
        or not args.contracts_read
        or not args.source_unopened
    ):
        raise ConfigurationError(
            "E_CONTROL_PLANE_FRESH_SESSION_REQUIRED: resume requires a newly started "
            "metadata-only control plane that has read the contracts and not opened source"
        )
    handoff = Path(args.handoff_receipt)
    if not handoff.is_absolute():
        handoff = work_dir / handoff
    result = acknowledge_control_plane_rotation(work_dir, handoff)
    entry = establish_control_plane_entry(work_dir)
    print(
        json.dumps(
            {
                "control_plane": public_control_plane_state(result),
                "entry_gate": public_control_plane_entry_state(entry),
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_accept_control_plane_exposure(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    handoff = Path(args.handoff_receipt)
    if not handoff.is_absolute():
        handoff = work_dir / handoff
    result = accept_control_plane_exposure(
        work_dir,
        handoff,
        user_confirmed=args.user_confirmed_exposure_acceptance,
        contracts_read=args.contracts_read,
    )
    print(json.dumps({
        "control_plane": public_control_plane_state(result),
        "entry_gate": public_control_plane_entry_state(control_plane_entry_state(work_dir)),
    }, ensure_ascii=False))
    return 0


def cmd_user_request(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    if args.input:
        binding = record_user_request(
            work_dir, Path(args.input), user_requested=args.user_requested,
            text_free_confirmed=args.text_free_confirmed,
        )
    else:
        binding = user_request_binding(work_dir)
    print(json.dumps({"status": "recorded", **binding}, ensure_ascii=False))
    return 0


def cmd_framework_status(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    payload: dict[str, Any] = {
        "framework_session": framework_session_state(work_dir),
        "core_runtime": _core_runtime(),
    }
    role_policy = read_user_role_policy(work_dir)
    if role_policy["locked_roles"] or role_policy["denied_model_prefixes"]:
        payload["user_role_policy"] = role_policy
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_framework_mode(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    neon_session = getattr(args, "neon_root_session", None)
    if neon_session is not None and (args.approval_stdin or args.omp_subagent):
        raise ConfigurationError(
            "E_FRAMEWORK_APPROVAL_INVALID: --neon-root-session cannot be combined with OMP approval options"
        )
    logs = [Path(value) for value in args.log]
    temp_record: Path | None = None
    if neon_session is not None:
        if not args.user_requested:
            raise ConfigurationError("E_FRAMEWORK_USER_REQUEST_REQUIRED: explicit user request required")
        from .neon_host import issue_neon_framework_approval

        approval, temp_record = issue_neon_framework_approval(
            work_dir, args.mode, session_id=neon_session, logs=logs,
        )
    else:
        approval = read_framework_approval(getattr(sys.stdin, "buffer", sys.stdin)) if args.approval_stdin else None
    try:
        result = change_framework_mode(
            work_dir, args.mode,
            user_requested=args.user_requested,
            logs=logs,
            omp_subagents=args.omp_subagent,
            approval=approval,
        )
    finally:
        if temp_record is not None:
            temp_record.unlink(missing_ok=True)
    result["core_runtime"] = _core_runtime()
    if args.mode == "analysis":
        result.update(_analysis_contracts())
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_diagnostic_log(args: argparse.Namespace) -> int:
    data = diagnostic_log_bytes(Path(args.workspace).resolve(), Path(args.input))
    sys.stdout.buffer.write(data)
    return 0


def _prepare_native_pass(args: argparse.Namespace) -> dict[str, Any]:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    retained = _retained_review_sources(args, work_dir, config)
    export_pending = getattr(args, "export_pending_input", None)
    segments = None
    if retained or export_pending:
        review_input = args.pass_kind in {"triage", "strong_review", "review", "rewrite"}
        if review_input:
            from .models import Segment
            from .native_followup import _read_jsonl
            serialized = (_read_jsonl(source) if source.suffix == ".jsonl"
                          else json.loads(source.read_bytes())["segments"])
            segments = [Segment(**row) for row in serialized]
        else:
            segments = read_segments(source)
        if export_pending:
            if not review_input or not getattr(args, "retain_approved_results", ()):
                raise ConfigurationError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
            from .native_review import _review_admission
            _review_admission(work_dir, segments, config.get("routing", {}), stage=None)
        original_count = len(segments)
        segments = [row for row in segments if retained.get(row.id) != row.source]
        if export_pending:
            from .native_followup import _atomic_json
            pending_path = _path_in_workspace(work_dir, export_pending)
            if pending_path.exists() or pending_path.suffix != ".json":
                raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
            _atomic_json(pending_path, {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                        "segments": [asdict(row) for row in segments]})
            return {"workset": pending_path.relative_to(work_dir).as_posix(), "records": len(segments),
                    "retained_reviewed_targets": original_count - len(segments), "dispatch_ready": False}
        if not segments:
            return {"status": "no_pending_targets", "records": 0, "tasks": 0, "dispatch_ready": False,
                    "retained_reviewed_targets": original_count}
    extra_fallback = getattr(args, "user_requested_additional_fallback_review", False)
    extra_rewrite = getattr(args, "user_requested_additional_fallback_rewrite", False)
    packing_only = getattr(args, "packing_only", False)
    output = None if extra_fallback or extra_rewrite or packing_only else _path_in_workspace(work_dir, args.output)
    execution = config.get("execution", {})
    requested_pass_kind = args.pass_kind
    if requested_pass_kind in {"triage", "strong_review"}:
        exact_tier = "triage" if requested_pass_kind == "triage" else "strong"
        if args.review_tier not in {None, exact_tier}:
            raise ConfigurationError("E_NATIVE_REVIEW_TIER_INVALID")
        args.review_tier = exact_tier
        pass_kind = "review"
    else:
        pass_kind = requested_pass_kind
    content_source_task_kind = (
        "triage"
        if pass_kind == "review" and args.review_tier == "triage"
        else "strong_review"
        if pass_kind == "review" and args.review_tier == "strong"
        else pass_kind
    )
    route_binding = None
    codex_app_mode = effective_execution_mode(config) == CODEX_APP_EXECUTION_MODE
    custom_native_mode = config.get("provider_preset") == "custom"
    declared_native_roles = native_role_models(config)
    ordered_native_review = bool(declared_native_roles) and pass_kind in {"review", "rewrite"}
    if segments is None:
        segments = read_segments(source)
    if pass_kind == "review" and not (extra_fallback or extra_rewrite or packing_only):
        from .native_review import _current_context_first_review_task_output
        canonical = _current_context_first_review_task_output(work_dir, source, segments)
        if canonical is not None:
            output = canonical
    if packing_only:
        if pass_kind != "rewrite":
            raise ConfigurationError("Packing-only measurement currently requires --pass-kind rewrite")
        from .native_pass import _pack_native_batches
        from .native_review import _review_admission, _review_candidate_locked, _review_queue_superseded

        _review_admission(work_dir, segments, config["routing"], stage="review-rewrite")
        pending = [segment for segment in segments
                   if not _review_candidate_locked(work_dir, segment)
                   and not _review_queue_superseded(work_dir, segment)]
        max_records = (args.max_records if args.max_records is not None
                       else int(execution.get("native_review_shard_records", DEFAULT_REVIEW_MAX_RECORDS)))
        min_records = (args.min_records if args.min_records is not None
                       else min(int(execution.get("native_review_shard_min_records", DEFAULT_REVIEW_MIN_RECORDS)), max_records))
        max_material_tokens = (args.max_material_tokens if args.max_material_tokens is not None
                               else int(execution.get("native_review_shard_material_tokens", DEFAULT_REVIEW_MAX_MATERIAL_TOKENS)))
        if (type(max_records) is not int or max_records < 1
                or type(min_records) is not int or not 1 <= min_records <= max_records
                or type(max_material_tokens) is not int or max_material_tokens < 1):
            raise ConfigurationError("Packing bounds must be positive with min_records <= max_records")
        batches = _pack_native_batches(
            pending, pass_kind=pass_kind, task_max_records=max_records,
            task_min_records=min_records, task_max_material_tokens=max_material_tokens,
        )
        sizes = [len(batch) for batch in batches]
        return {"mode": "packing_only", "dispatch_ready": False,
                "route_admission": "not_evaluated", "records": len(pending),
                "skipped_locked_or_superseded": len(segments) - len(pending),
                "tasks": len(batches), "task_sizes": sizes,
                "max_records": max_records, "min_records": min_records,
                "max_material_tokens": max_material_tokens, "started_model_workers": 0}
    review_selection = None
    review_queue_routes: dict[str, str] = {}
    tone_review = False
    if pass_kind in {"review", "rewrite"}:
        from .native_review import REVIEW_STATE_KEY, _PACKAGED_DRAFT_REVIEW, _review_admission

        stage = ("review-rewrite" if pass_kind == "rewrite"
                 else "review-triage" if args.review_tier == "triage" else "review")
        review_selection = _review_admission(
            work_dir, segments, config.get("routing", {}), stage=stage, queue_routes=review_queue_routes,
        )
        tone_flags = [
            (segment.metadata.get(REVIEW_STATE_KEY, {}).get("metadata", {})
             .get(_PACKAGED_DRAFT_REVIEW, {}).get("kind") == "dialogue-tone")
            for segment in segments
        ]
        tone_review = any(tone_flags)
        if tone_review and (not all(tone_flags) or stage == "review-triage" or extra_fallback or extra_rewrite
                            or not config["routing"].get("review_triagers")):
            raise ConfigurationError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    if (extra_fallback or extra_rewrite) and (
        (pass_kind != "rewrite" if extra_rewrite else pass_kind != "review" or args.review_tier != "strong")
        or not ordered_native_review
        or (args.native_provider is not None and not extra_rewrite) or args.route_attempt is not None
        or args.content_source_grant is not None or args.content_source_scope is not None
    ):
        raise ConfigurationError("E_ADDITIONAL_FALLBACK_SCOPE_INVALID")
    retry_state = None
    retry_state_path = None
    predecessor_receipt = (
        _path_in_workspace(work_dir, args.predecessor_receipt, must_exist=True)
        if getattr(args, "predecessor_receipt", None) else None
    )
    if getattr(args, "retry_state", None):
        retry_state_path = _path_in_workspace(
            work_dir, args.retry_state, must_exist=True
        )
        if retry_state_path.name != NATIVE_RETRY_STATE_NAME:
            raise ConfigurationError("Native retry state path is not canonical")
        retry_state = _load_native_retry_state(
            work_dir, retry_state_path.parent
        )
        if (
            retry_state["next_action"] != "native_retry"
            or (work_dir / retry_state["pending_artifact"]).resolve() != source
            or pass_kind != "translation"
            or getattr(args, "content_source_grant", None)
            or getattr(args, "content_source_scope", None)
        ):
            raise ConfigurationError("E_CONTENT_SOURCE_POLICY_IMMUTABLE")
        descriptor = (retry_state.get("primary_lineage") or {}).get("translation_predecessor")
        if descriptor:
            bound_receipt = _path_in_workspace(work_dir, descriptor["receipt"], must_exist=True)
            if predecessor_receipt is not None and predecessor_receipt != bound_receipt:
                raise ConfigurationError("E_TRANSLATION_PREDECESSOR_INVALID")
            predecessor_receipt = bound_receipt
    if custom_native_mode or codex_app_mode or ordered_native_review:
        runtime_models = native_runtime(work_dir, required=True)["models"]
        if pass_kind == "translation":
            plan = _native_translation_retry_plan(
                work_dir, config, predecessor_receipt=predecessor_receipt,
                retry_state_path=retry_state_path,
            )
            provider = args.native_provider or (plan[0]["provider"] if plan else "")
            limits = {item["provider"]: 1 + item["max_retries"] for item in plan}
            attempt = args.route_attempt or 1
            if args.review_tier is not None or provider not in limits or not 1 <= attempt <= limits[provider]:
                raise ConfigurationError("E_NATIVE_ROUTE_INVALID: translation route/attempt is not configured")
        else:
            from .native_review import _capped_confirmation_ids, partition_native_review_routes
            routing = config.get("routing", {})
            if pass_kind == "review":
                if args.review_tier not in {"triage", "strong"}:
                    raise ConfigurationError("E_NATIVE_REVIEW_TIER_INVALID")
                role = "review_triagers" if args.review_tier == "triage" else "reviewers"
                stage = "review-triage" if args.review_tier == "triage" else "review"
                tier_limit = routing.get(f"{args.review_tier}_max_calls")
            else:
                if args.review_tier is not None:
                    raise ConfigurationError("E_NATIVE_REVIEW_TIER_INVALID")
                role, stage, tier_limit = "rewriters", "review-rewrite", None
            route_models = {
                **{item["name"]: item["model"] for item in config.get("providers", [])
                   if isinstance(item.get("model"), str) and item["model"]},
                **runtime_models,
            }
            groups = partition_native_review_routes(
                segments, routing.get(role, []), stage=stage, route_models=route_models,
                attempt_limits=routing.get("review_attempt_limits", {}), tier_limit=tier_limit,
                candidate_model_routes=routing.get("review_candidate_model_routes"),
                model_limits=routing.get("review_model_call_limits", {}),
            )
            judge_fallback = NATIVE_ROLE_ROUTES["review-fallback"]
            capped_confirmations = _capped_confirmation_ids(
                groups.get(judge_fallback, []), review_queue_routes, judge_fallback, routing, route_models,
            ) if stage == "review" else set()
            if capped_confirmations and not extra_fallback:
                raise ConfigurationError("E_NATIVE_CONFIRMATION_MODEL_LIMIT_REACHED")
            if extra_fallback or extra_rewrite:
                from .review_policy import _record_additional_fallback_review
                from .native_review import (
                    _review_candidate_locked, _review_failed_route, _review_queue_superseded,
                    _rewrite_failed_route, _round_limited_rewrite,
                )

                routes = routing.get("rewriters", []) if extra_rewrite else routing.get("reviewers", [])[1:]
                if extra_rewrite and args.native_provider is not None and args.native_provider not in routes:
                    raise ConfigurationError("E_ADDITIONAL_FALLBACK_SCOPE_INVALID")
                fallback = (
                    args.native_provider
                    if extra_rewrite and args.native_provider in routes
                    else (NATIVE_ROLE_ROUTES["rewrite"] if extra_rewrite else judge_fallback)
                )
                failed_route = _rewrite_failed_route if extra_rewrite else _review_failed_route
                model = runtime_models.get(fallback, "")
                exhausted = list(groups) == [""] and all(failed_route(item, fallback, model) for item in segments)
                round_limited = extra_rewrite and list(groups) == [fallback] and all(
                    _round_limited_rewrite(item, fallback, model, routing, runtime_models) for item in segments
                )
                capped_confirmation = extra_fallback and len(capped_confirmations) == len(segments)
                if (not segments or fallback not in routes or not model
                        or not (exhausted or round_limited or capped_confirmation)
                        or (routing.get("review_triagers")
                            and any(_review_candidate_locked(work_dir, item)
                                    or _review_queue_superseded(work_dir, item)
                                    for item in segments))):
                    raise ConfigurationError("E_ADDITIONAL_FALLBACK_SCOPE_INVALID: require exhausted targets and a bound fallback")
                output = _record_additional_fallback_review(
                    work_dir, segments, fallback, runtime_models[fallback], pass_kind=pass_kind,
                )
                groups = {fallback: segments}
            if args.route_attempt not in {None, 1}:
                raise ConfigurationError("E_NATIVE_ROUTE_INVALID: review attempts follow current candidate evidence")
            if args.native_provider is not None and args.native_provider not in groups:
                raise ConfigurationError("E_NATIVE_ROUTE_INVALID: requested route is not a next candidate route")
            if len(groups) != 1 or not next(iter(groups), "").startswith("native-"):
                partitions = []
                for provider, selected in groups.items():
                    key = stable_hash({
                        "provider": provider, "model": runtime_models.get(provider),
                        "source": stable_hash_sequence(asdict(item) for item in selected),
                        "tier": args.review_tier, "execution": execution,
                    })
                    directory = output / "routes" / key
                    directory.mkdir(parents=True, exist_ok=True)
                    partition_source = directory / "input.jsonl"
                    if partition_source.exists():
                        if stable_hash_sequence(asdict(item) for item in read_segments(partition_source)) != stable_hash_sequence(asdict(item) for item in selected):
                            raise ConfigurationError("E_NATIVE_PARTITION_IMMUTABLE")
                    else:
                        with partition_source.open("x", encoding="utf-8") as handle:
                            for item in selected:
                                handle.write(json.dumps(asdict(item), ensure_ascii=False, sort_keys=True) + "\n")
                    metadata = {
                        "provider": provider, "count": len(selected),
                        "input": str(partition_source.relative_to(work_dir)),
                    }
                    if provider.startswith("native-") and args.native_provider in {None, provider}:
                        child = argparse.Namespace(**vars(args))
                        child.input = str(partition_source)
                        child.output = str(directory / "tasks")
                        child.native_provider = provider
                        child.route_attempt = 1
                        try:
                            metadata.update(status="native_pass_ready", prepared=_prepare_native_pass(child))
                        except (GameL10nError, ValueError) as error:
                            code = str(error).partition(":")[0]
                            if not code.startswith("E_") or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for c in code):
                                code = "E_NATIVE_PARTITION_PREPARATION_FAILED"
                            metadata.update(status="repair_required", issue_code=code,
                                            next_action="repair_native_partition")
                    else:
                        metadata.update(
                            status=("native_route_pending" if provider.startswith("native-")
                                    else "external_route_required" if provider else "routes_exhausted"),
                            next_action=("prepare_native_pass" if provider.startswith("native-")
                                         else "process_configured_review_fallback" if provider
                                         else "collect_reviewed_candidates"),
                        )
                    partitions.append(metadata)
                return {"status": "partitioned" if partitions else "complete",
                        "pass_kind": pass_kind, "partitions": partitions,
                        "review_selection": review_selection}
            provider = next(iter(groups))
            attempt = 1
        if provider not in runtime_models:
            raise ConfigurationError("E_NATIVE_RUNTIME_INVALID: native route has no exact model")
        route_binding = {"provider": provider, "attempt": attempt}
    elif args.native_provider is not None or args.route_attempt is not None or args.review_tier is not None:
        raise ConfigurationError("Native route selection requires a configured native workflow")
    if route_binding is not None:
        runtime_models = native_runtime(work_dir, required=True)["models"]
        model = runtime_models.get(route_binding["provider"])
        if not isinstance(model, str) or not model:
            raise ConfigurationError(
                "E_NATIVE_RUNTIME_INVALID: native route has no exact model"
            )
        route_binding["model"] = model
    if retry_state is not None and (
        route_binding is None
        or route_binding["provider"] != retry_state["next_provider"]
        or route_binding["attempt"] != retry_state["next_attempt"]
    ):
        raise ConfigurationError("E_CONTENT_SOURCE_POLICY_IMMUTABLE")
    stored_records = execution.get("native_shard_records")
    stored_material = execution.get("native_shard_material_tokens")
    legacy_default = int(execution.get("native_shard_policy_version", 1)) < 2 and (
        (stored_records == 256 and stored_material is None)
        or (stored_records == 32 and stored_material == 12_000)
    )
    review_workload = pass_kind in {"review", "rewrite"}
    configured_records = (
        execution.get("native_review_shard_records", DEFAULT_REVIEW_MAX_RECORDS)
        if review_workload
        else execution.get("native_shard_records", DEFAULT_MAX_RECORDS)
    )
    max_records = (
        args.max_records
        if args.max_records is not None
        else (
            DEFAULT_MAX_RECORDS
            if legacy_default and not review_workload
            else int(configured_records)
        )
    )
    if retry_state is not None:
        from .native_translation_retry import _pending_output_repair_cap

        repair_cap = _pending_output_repair_cap(retry_state)
        if repair_cap is not None:
            max_records = min(max_records, repair_cap)
    configured_material = (
        execution.get(
            "native_review_shard_material_tokens",
            DEFAULT_REVIEW_MAX_MATERIAL_TOKENS,
        )
        if review_workload
        else execution.get(
            "native_shard_material_tokens", DEFAULT_MAX_MATERIAL_TOKENS
        )
    )
    max_material_tokens = (
        args.max_material_tokens
        if args.max_material_tokens is not None
        else (
            DEFAULT_MAX_MATERIAL_TOKENS
            if legacy_default and not review_workload
            else int(configured_material)
        )
    )
    configured_min_records = (
        execution.get("native_review_shard_min_records", DEFAULT_REVIEW_MIN_RECORDS)
        if review_workload
        else execution.get("native_shard_min_records", DEFAULT_MIN_RECORDS)
    )
    min_records = (
        args.min_records
        if args.min_records is not None
        else min(
            int(configured_min_records),
            max_records,
        )
    )
    if retry_state is not None and repair_cap is not None:
        min_records = min(min_records, max_records)
    max_elapsed_minutes = (
        args.max_elapsed_minutes
        if args.max_elapsed_minutes is not None
        else execution.get("bulk_max_elapsed_minutes")
    )
    max_input_tokens = (
        args.max_input_tokens
        if args.max_input_tokens is not None
        else execution.get("bulk_max_input_tokens")
    )
    max_provider_cost_usd = (
        args.max_provider_cost_usd
        if args.max_provider_cost_usd is not None
        else execution.get("bulk_max_provider_cost_usd")
    )
    provider_cost_unmetered = bool(
        args.provider_cost_unmetered
        or execution.get("bulk_provider_cost_unmetered", False)
    )
    user_approved_budget = bool(
        args.user_approved_budget
        or execution.get("bulk_budget_user_approved", False)
    )
    control_turn_budget_user_approved = bool(
        getattr(args, "user_approved_control_turn_budget", False)
        or execution.get("control_turn_budget_user_approved", False)
    )
    max_root_model_calls_per_wave = (
        getattr(args, "max_root_model_calls_per_wave", None)
        if getattr(args, "max_root_model_calls_per_wave", None) is not None
        else execution.get("max_root_model_calls_per_wave")
    )
    max_root_model_calls_per_turn = (
        getattr(args, "max_root_model_calls_per_turn", None)
        if getattr(args, "max_root_model_calls_per_turn", None) is not None
        else execution.get("max_root_model_calls_per_turn")
    )
    max_root_input_tokens_per_turn = (
        getattr(args, "max_root_input_tokens_per_turn", None)
        if getattr(args, "max_root_input_tokens_per_turn", None) is not None
        else execution.get("max_root_input_tokens_per_turn")
    )
    result = prepare_native_tasks(
        work_dir,
        source,
        segments,
        output,
        pass_kind=pass_kind,
        max_records=max_records,
        min_records=min_records,
        max_material_tokens=max_material_tokens,
        max_workers=(config["routing"].get("review_max_workers")
                     if tone_review and args.max_workers is None else args.max_workers),
        max_elapsed_minutes=max_elapsed_minutes,
        max_input_tokens=max_input_tokens,
        max_provider_cost_usd=max_provider_cost_usd,
        provider_cost_unmetered=provider_cost_unmetered,
        user_approved_budget=user_approved_budget,
        max_root_model_calls_per_wave=max_root_model_calls_per_wave,
        max_root_model_calls_per_turn=max_root_model_calls_per_turn,
        max_root_input_tokens_per_turn=max_root_input_tokens_per_turn,
        control_turn_budget_user_approved=control_turn_budget_user_approved,
        review_split_max_depth=0 if extra_fallback or extra_rewrite or tone_review else int(execution.get("native_review_split_max_depth", 11)),
        review_split_max_record_amplification=execution.get("native_review_split_max_record_amplification"),
        review_tier=args.review_tier,
        route_binding=route_binding,
        predecessor_receipt=predecessor_receipt,
        language_binding=language_binding(work_dir, config),
        content_source_grant=(
            _path_in_workspace(
                work_dir,
                getattr(args, "content_source_grant", None),
                must_exist=True,
            )
            if getattr(args, "content_source_grant", None)
            else None
        ),
        content_source_scope=getattr(args, "content_source_scope", None) or "",
        content_source_task_kind=content_source_task_kind,
        _content_source_policy=(
            retry_state.get("active_content_source_policy", retry_state["content_source_policy"])
            if retry_state is not None
            else None
        ),
    )
    if extra_fallback or extra_rewrite:
        result["additional_calls_per_target"] = 1
    return result


def cmd_prepare_native_pass(args: argparse.Namespace) -> int:
    print(json.dumps(_prepare_native_pass(args), ensure_ascii=False))
    return 0


def cmd_prepare_native_operational_successor(args: argparse.Namespace) -> int:
    from .native_operational_wave import prepare_zero_start_translation_successor

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    result = prepare_zero_start_translation_successor(
        work_dir, _path_in_workspace(work_dir, args.dispatch, must_exist=True),
        _native_translation_retry_plan(work_dir, config),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_prepare_native_output_repair(args: argparse.Namespace) -> int:
    from .native_operational_wave import prepare_translation_output_repair

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    result = prepare_translation_output_repair(
        work_dir, _path_in_workspace(work_dir, args.manifest, must_exist=True), args.wave,
        _native_translation_retry_plan(work_dir, config),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_prepare_native_refusal_successor(args: argparse.Namespace) -> int:
    from .native_operational_wave import prepare_translation_refusal_successor

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    manifest = _path_in_workspace(work_dir, args.manifest, must_exist=True)
    plan = _native_translation_retry_plan(work_dir, config)
    if getattr(args, "user_requested_translation_fallback", False):
        from .model_policy import model_selection_authorization

        original = _load_task_manifest(work_dir, manifest).get("route_binding") or {}
        fallback = NATIVE_ROLE_ROUTES["translation-fallback"]
        plan = _requested_refusal_fallback_plan(plan, original, fallback)
        if model_selection_authorization(config, fallback, plan[-1]["model"])["source"] != "user_prompt":
            raise ConfigurationError("E_NATIVE_REFUSAL_WAVE_ROUTE_CHANGED")
    result = prepare_translation_refusal_successor(
        work_dir, manifest, args.wave, plan,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _requested_refusal_fallback_plan(plan, original, provider):
    current = next((i for i, row in enumerate(plan)
                    if (row["provider"], row["model"]) == (original.get("provider"), original.get("model"))), None)
    fallback = next((i for i, row in enumerate(plan) if row["provider"] == provider), None)
    if (current is None or fallback is None or current >= fallback
            or original.get("attempt") != 1 + plan[current]["max_retries"]
            or plan[current]["model"] == plan[fallback]["model"]):
        raise ConfigurationError("E_NATIVE_REFUSAL_WAVE_ROUTE_CHANGED")
    return [plan[current], plan[fallback]]


def cmd_rebatch_unstarted_native_translation(args: argparse.Namespace) -> int:
    from .native_operational_wave import prepare_unstarted_translation_rebatch

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    result = prepare_unstarted_translation_rebatch(
        work_dir, _path_in_workspace(work_dir, args.manifest, must_exist=True),
        _native_translation_retry_plan(work_dir, config), args.max_material_tokens,
        after_operational_successor=(
            _path_in_workspace(work_dir, args.after_operational_successor, must_exist=True)
            if args.after_operational_successor else None
        ),
        retain_approved=_path_in_workspace(work_dir, args.retain_approved, must_exist=True)
        if getattr(args, "retain_approved", None) else None,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_merge_native_pass(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    destination = _path_in_workspace(work_dir, args.output)
    manifest_arg = getattr(args, "manifest", None)
    manifest = (
        _path_in_workspace(work_dir, manifest_arg, must_exist=True)
        if manifest_arg
        else None
    )
    result = merge_native_pass(
        work_dir,
        read_segments(source),
        destination,
        manifest_path=manifest,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["complete"] else 1


def cmd_prepare_native_followup(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    primary_results = _path_in_workspace(
        work_dir, args.primary_results, must_exist=True
    )
    retry_summary = None
    if args.retry_state or effective_execution_mode(config) == CODEX_APP_EXECUTION_MODE or (
        config.get("provider_preset") == "custom" and _native_translation_route_plan(config)
    ):
        if not args.retry_state:
            raise ConfigurationError(
                "E_NATIVE_PRE_FALLBACK_RETRY_REQUIRED: bind the configured native retry "
                "state or its independently ready immutable cohort receipt"
            )
        retry_summary = require_pre_fallback_retry_state(
            work_dir,
            _path_in_workspace(work_dir, args.retry_state, must_exist=True),
            source,
            primary_results,
            route_plan=_native_translation_retry_plan(
                work_dir, config,
                retry_state_path=_path_in_workspace(work_dir, args.retry_state, must_exist=True),
            ),
        )
        source = work_dir / retry_summary["cohort_input"]
        primary_results = work_dir / retry_summary["cohort_results"]
    result = prepare_native_followup(
        work_dir,
        source,
        read_segments(source),
        primary_results,
        _path_in_workspace(work_dir, args.output),
        exchange_prefix=args.exchange_prefix,
        cohort_lineage=(retry_summary.get("cohort_lineage") if retry_summary is not None else None),
        exchange_max_records=(
            args.exchange_max_records if args.exchange_max_records is not None
            else config.get("execution", {}).get("translation_exchange_max_records", DEFAULT_EXCHANGE_RECORDS)
        ),
        external_fallback=(config.get("provider_preset") != "custom" or
                           len(_native_translation_route_plan(config)) <
                           len(config.get("routing", {}).get("translators", []))),
        content_source_policy=(
            retry_summary["content_source_policy"]
            if retry_summary is not None
            else None
        ),
        retry_lineage=(
            retry_summary.get("primary_lineage")
            if retry_summary is not None
            else None
        ),
        retry_route_plan=(
            retry_summary["route_plan"]
            if retry_summary is not None
            else None
        ),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _native_translation_route_plan(config: dict[str, Any]) -> list[dict[str, Any]]:
    routing = config.get("routing", {})
    retries = routing.get("translator_retries", {})
    routes = []
    adapters = {item["name"] for item in config.get("providers", [])}
    for route in routing.get("translators", []):
        if not isinstance(route, str) or route in adapters:
            break  # Never promote a native route ahead of an earlier external route.
        routes.append(route)
    return [
        {"provider": route, "max_retries": int(retries.get(route, 0))}
        for route in routes
    ]

def _native_translation_retry_plan(
    work_dir: Path, config: dict[str, Any], *,
    predecessor_receipt: Path | None = None, retry_state_path: Path | None = None,
) -> list[dict[str, Any]]:
    return native_translation_retry_route_plan(
        work_dir, config, predecessor_receipt=predecessor_receipt,
        retry_state_path=retry_state_path,
    )


def cmd_start_native_translation_retries(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    if (effective_execution_mode(config) != CODEX_APP_EXECUTION_MODE
            and config.get("provider_preset") != "custom"):
        raise ConfigurationError(
            "E_PROVIDER_MODE_DRIFT: native retries require configured native translation routes"
        )
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    segments = read_segments(source)
    content_policy = None
    primary_lineage = None
    predecessor_receipt = None
    if getattr(args, "content_source_manifest", None):
        manifest_path = _path_in_workspace(
            work_dir, args.content_source_manifest, must_exist=True
        )
        policy_manifest = _load_task_manifest(work_dir, manifest_path)
        source_fingerprint = stable_hash_sequence(
            asdict(segment) for segment in segments
        )
        expected_namespace = manifest_path.parent.resolve().relative_to(
            work_dir
        ).as_posix()
        manifest_source = (
            work_dir / str(policy_manifest.get("source_artifact", ""))
        ).resolve()
        bound_policy = _bound_manifest_content_source_policy(policy_manifest)
        if (
            policy_manifest.get("pass_kind", "translation") != "translation"
            or policy_manifest.get("source_fingerprint") != source_fingerprint
            or manifest_source != source
            or policy_manifest.get("execution_namespace") != expected_namespace
            or bound_policy is None
        ):
            raise ConfigurationError(
                "E_CONTENT_SOURCE_POLICY_IMMUTABLE: manifest is unrelated to "
                "the retry input lineage"
            )
        content_policy = bound_policy
        primary_lineage = {
            "manifest": manifest_path.relative_to(work_dir).as_posix(),
            "manifest_contract_fingerprint": policy_manifest[
                "contract_fingerprint"
            ],
            "source_fingerprint": source_fingerprint,
            "execution_namespace": expected_namespace,
            "content_source_policy_digest": content_policy["policy_digest"],
            "route_binding": policy_manifest.get("route_binding"),
        }
        if "translation_predecessor" in policy_manifest:
            primary_lineage["translation_predecessor"] = policy_manifest["translation_predecessor"]
            predecessor_receipt = _path_in_workspace(
                work_dir, policy_manifest["translation_predecessor"]["receipt"], must_exist=True,
            )
    result = start_native_translation_retries(
        work_dir,
        source,
        segments,
        _path_in_workspace(work_dir, args.results, must_exist=True),
        _path_in_workspace(work_dir, args.output),
        route_plan=_native_translation_retry_plan(work_dir, config, predecessor_receipt=predecessor_receipt),
        content_policy=content_policy,
        primary_lineage=primary_lineage,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_advance_native_translation_retries(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    if (effective_execution_mode(config) != CODEX_APP_EXECUTION_MODE
            and config.get("provider_preset") != "custom"):
        raise ConfigurationError(
            "E_PROVIDER_MODE_DRIFT: native retries require configured native translation routes"
        )
    state = _path_in_workspace(work_dir, args.state, must_exist=True)
    if state.name != NATIVE_RETRY_STATE_NAME:
        raise ConfigurationError("Native retry state path is not canonical")
    result = advance_native_translation_retries(
        work_dir,
        state.parent,
        _path_in_workspace(work_dir, args.results, must_exist=True),
        route_plan=_native_translation_retry_plan(work_dir, config, retry_state_path=state),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_repair_native_translation_retries(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    state_dir = _path_in_workspace(work_dir, args.state_dir, must_exist=True)
    result = repair_native_translation_retries(
        work_dir, state_dir,
        route_plan=_native_translation_retry_plan(work_dir, config, retry_state_path=state_dir / NATIVE_RETRY_STATE_NAME),
        retry_failed_output=args.retry_failed_output,
        incomplete_output_max_records=args.incomplete_output_max_records,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_revise_native_retry_content(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = revise_native_translation_retry_content(
        work_dir, _path_in_workspace(work_dir, args.state_dir, must_exist=True),
        grant_path=_path_in_workspace(work_dir, args.content_source_grant, must_exist=True),
        scope_id=args.content_source_scope,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_export_native_retry_cohort(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = export_native_translation_retry_cohort(
        work_dir, _path_in_workspace(work_dir, args.state_dir, must_exist=True),
        cohort=args.cohort,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_materialize_delivery_candidates(args: argparse.Namespace) -> int:
    from .native_review import materialize_delivery_candidates
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    inventory = _path_in_workspace(work_dir, args.input, must_exist=True)
    destination = _path_in_workspace(work_dir, args.output)
    result = materialize_delivery_candidates(
        work_dir, inventory,
        _path_in_workspace(work_dir, args.approved, must_exist=True),
        [_path_in_workspace(work_dir, p, must_exist=True) for p in args.pending],
        _path_in_workspace(work_dir, args.translation_failures, must_exist=True),
        destination, include_unreviewed=args.include_unreviewed,
        report=_path_in_workspace(work_dir, args.report) if args.report else None,
        recovery_dir=_path_in_workspace(work_dir, args.recovery_dir)
        if getattr(args, "recovery_dir", None) else None,
        target_language=str(config.get("project", {}).get("target_language", "")),
        **_native_review_integrity_options(work_dir, config),
    )
    if args.finalize_for_pack:
        if result["included"] != result["records"]:
            raise ConfigurationError("E_NATIVE_DELIVERY_NOT_FULL")
        segments = read_segments(inventory)
        summary, exit_code = _finalize_translation_results(
            work_dir=work_dir, target_segments=segments, inventory_segments=segments,
            results=read_translation_results(destination), destination=destination,
            inventory_state=require_inventory_attestation(work_dir, inventory),
            review_required=True, language_binding_state=language_binding(work_dir, config),
            user_accepted_delivery=args.include_unreviewed,
        )
        print(json.dumps({**result, "completion": summary}, ensure_ascii=False))
        return exit_code
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_collect_translation_exchange_candidates(args: argparse.Namespace) -> int:
    from .native_followup import collect_translation_exchange_candidates
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    review = _path_in_workspace(work_dir, args.review_output)
    unresolved = _path_in_workspace(work_dir, args.unresolved_output)
    if source in {review, unresolved}:
        raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    result = collect_translation_exchange_candidates(
        work_dir, read_segments(source),
        _path_in_workspace(work_dir, args.bundle, must_exist=True), review, unresolved,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_resume_native_review_queues(args: argparse.Namespace) -> int:
    from .native_review import _resume_review_queues

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    language_retranslation = None
    if args.user_requested_language_retranslation:
        provider = NATIVE_ROLE_ROUTES["translation-fallback"]
        route = next((item for item in _native_translation_retry_plan(work_dir, config)
                      if item["provider"] == provider), None)
        if route is None:
            raise ConfigurationError("E_NATIVE_TRANSLATION_RECOVERY_SCOPE_INVALID")
        language_retranslation = (provider, route["model"])
    result = _resume_review_queues(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
        _path_in_workspace(work_dir, args.approved, must_exist=True),
        [_path_in_workspace(work_dir, path, must_exist=True) for path in args.queue],
        _path_in_workspace(work_dir, args.output),
        account_model=getattr(args, "account_model", None),
        language_retranslation=language_retranslation,
        repair_provider=getattr(args, "user_requested_repair_provider", None),
        replan_primary=getattr(args, "user_requested_primary_replan", False),
        refresh_private_findings=getattr(args, "refresh_private_findings", False),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_collect_native_translation_candidates(args: argparse.Namespace) -> int:
    from .native_followup import collect_native_translation_candidates

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    bound_history = getattr(args, "bound_history", False)
    if bound_history and not getattr(args, "retain_approved_results", ()):
        raise ConfigurationError("E_NATIVE_TRANSLATION_HISTORY_INPUT_INVALID")
    result = collect_native_translation_candidates(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
        _path_in_workspace(work_dir, args.manifest, must_exist=True) if args.manifest else None,
        _path_in_workspace(work_dir, args.output),
        retry_cohort=_path_in_workspace(work_dir, args.retry_cohort, must_exist=True)
        if args.retry_cohort else None,
        previous=(_path_in_workspace(work_dir, path, must_exist=True) for path in args.previous),
        pending_output=_path_in_workspace(work_dir, args.pending_output)
        if getattr(args, "pending_output", None) else None,
        recovery_integrity={**_native_review_integrity_options(work_dir, config),
                            "target_language": config["project"]["target_language"],
                            **({"engine_controls": _reviewed_text_engine_controls(work_dir, activation)}
                               if bound_history else {})}
        if bound_history or getattr(args, "verify_recovery_integrity", False) else None,
        retained_reviewed=_retained_review_sources(args, work_dir, config)
        if getattr(args, "retain_completed_review", False) or getattr(args, "retain_approved_results", ()) else None,
        bound_history=bound_history,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_pool_residual_native_candidates(args: argparse.Namespace) -> int:
    from .native_followup import _pool_residual_native_candidates

    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    cohort = _read_missing_dialogue_cohort(
        work_dir, _path_in_workspace(work_dir, args.relay, must_exist=True),
    )
    if not cohort.get("surface_groups"):
        raise ConfigurationError("E_CONTEXT_COHORT_BINDING")
    manifests = [_path_in_workspace(work_dir, item, must_exist=True) for item in args.manifest]
    excluded = [_path_in_workspace(work_dir, item, must_exist=True) for item in args.excluded]
    result = _pool_residual_native_candidates(
        work_dir, cohort, manifests, excluded, _path_in_workspace(work_dir, args.output),
    )
    print(json.dumps(result))
    return 0


def cmd_pool_native_triage_candidates(args: argparse.Namespace) -> int:
    from .native_followup import _pool_native_triage_candidates

    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    require_control_plane_ready(work_dir)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    require_inventory_attestation(work_dir, source, config=config)
    result = _pool_native_triage_candidates(
        work_dir, source, [_path_in_workspace(work_dir, name, must_exist=True) for name in args.manifest],
        _path_in_workspace(work_dir, args.approved, must_exist=True), _path_in_workspace(work_dir, args.output),
    )
    print(json.dumps(result))
    return 0


def cmd_prepare_native_failed_triage_same_model(args: argparse.Namespace) -> int:
    from .native_review import _prepare_failed_triage_same_model

    if not args.user_requested:
        raise ConfigurationError("E_NATIVE_TRIAGE_FALLBACK_REQUIRES_USER_REQUEST")
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    require_control_plane_ready(work_dir)
    result = _prepare_failed_triage_same_model(
        work_dir, _path_in_workspace(work_dir, args.manifest, must_exist=True),
        _path_in_workspace(work_dir, args.dispatch, must_exist=True),
        work_dir / ".game-l10n/native/same-model-review",
        config,
    )
    print(json.dumps(result))
    return 0


def cmd_stage_native_same_model_disposition(args: argparse.Namespace) -> int:
    from .data_plane_task import (
        VERIFIED_PARTIAL_PACKAGE_PURPOSE, _check_reviewed_text_archive, _data_plane_relay_receipt_path,
    )
    from .native_review import _stage_same_model_disposition

    if not args.user_requested:
        raise ConfigurationError("E_SAME_MODEL_DISPOSITION_REQUIRES_USER_REQUEST")
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    require_control_plane_ready(work_dir)
    relay_path = _path_in_workspace(work_dir, args.base_relay, must_exist=True)
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    receipt = json.loads(_data_plane_relay_receipt_path(work_dir, relay, task).read_bytes())
    base = task.get("verified_partial_package", {})
    if (task.get("purpose") != VERIFIED_PARTIAL_PACKAGE_PURPOSE
            or not (base.get("reviewed_only") or base.get("user_accepted"))
            or receipt.get("task_id") != task["task_id"]
            or receipt.get("execution", {}).get("complete") is not True):
        raise ConfigurationError("E_SAME_MODEL_DISPOSITION_BASE_PACKAGE")
    artifact = _reviewed_text_artifact_path(work_dir, relay_path, task, receipt)
    if artifact is None:
        raise ConfigurationError("E_SAME_MODEL_DISPOSITION_BASE_PACKAGE")
    with artifact.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != args.base_sha256:
        raise ConfigurationError("E_SAME_MODEL_DISPOSITION_BASE_PACKAGE")
    if receipt["status"] == "success":
        _check_reviewed_text_archive(work_dir, artifact, base)
    result = _stage_same_model_disposition(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
        _path_in_workspace(work_dir, args.manifest, must_exist=True), base, task["output_artifact"], args.base_sha256,
        _path_in_workspace(work_dir, args.output),
        expected_accepted=args.accept, expected_rewrites=args.rewrite,
        confirmation_records=args.confirmation_records, rewrite_only=args.rewrite_only,
        target_language=config["project"]["target_language"],
        engine_controls=_reviewed_text_engine_controls(work_dir, activation),
        **_native_review_integrity_options(work_dir, config),
    )
    print(json.dumps(result))
    return 0


def cmd_prepare_native_host_denied_triage_fallback(args: argparse.Namespace) -> int:
    from .native_review import _prepare_host_denied_triage_fallback

    if not args.user_requested:
        raise ConfigurationError("E_NATIVE_TRIAGE_FALLBACK_REQUIRES_USER_REQUEST")
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    require_control_plane_ready(work_dir)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    require_inventory_attestation(work_dir, source, config=config)
    output = _prepare_host_denied_triage_fallback(
        work_dir, source, [_path_in_workspace(work_dir, name, must_exist=True) for name in args.manifest],
        _path_in_workspace(work_dir, args.approved, must_exist=True),
        _path_in_workspace(work_dir, args.denied_dispatch, must_exist=True), config, expected_records=args.records,
    )
    print(json.dumps(output))
    return 0


def cmd_prepare_native_same_model_confirmation(args: argparse.Namespace) -> int:
    from .native_review import _prepare_same_model_confirmation

    if not args.user_requested:
        raise ConfigurationError("E_SAME_MODEL_CONFIRMATION_REQUIRES_USER_REQUEST")
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    require_control_plane_ready(work_dir)
    result = _prepare_same_model_confirmation(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True), config, expected_records=args.records,
        denied_dispatch=(_path_in_workspace(work_dir, args.denied_dispatch, must_exist=True)
                         if args.denied_dispatch else None),
    )
    print(json.dumps(result))
    return 0


def cmd_prepare_held_approval_confirmation(args: argparse.Namespace) -> int:
    from .held_approval import prepare_held_approval_confirmation

    if not args.user_requested:
        raise ConfigurationError("E_HELD_APPROVAL_CONFIRMATION_REQUIRES_USER_REQUEST")
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    try:
        payload = json.loads(source.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    state_path = work_dir / ".game-l10n" / "inventory-attestation.json"
    if (isinstance(payload, dict) and payload.get("schema") == "parr0t.context-qualified-workset.v1"
            and payload.get("adjacency") == "bound" and state_path.is_file()):
        try:
            primary_value = json.loads(state_path.read_text(encoding="utf-8")).get("primary_path")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            primary_value = None
        if not isinstance(primary_value, str) or not primary_value:
            require_inventory_attestation(work_dir, source, config=config)
        else:
            primary = Path(primary_value)
            require_inventory_attestation(work_dir, primary, config=config)
            primary_sources = {segment.id: segment.source for segment in read_segments(primary)}
            for segment in read_segments(source):
                if primary_sources.get(segment.id) != segment.source:
                    raise ConfigurationError("E_HELD_APPROVAL_CONFIRMATION_SCOPE")
    else:
        require_inventory_attestation(work_dir, source, config=config)
    result = prepare_held_approval_confirmation(
        work_dir, source, _path_in_workspace(work_dir, args.accepted, must_exist=True),
        expected_records=args.records, config=config, user_requested=True,
        target_language=language_binding(work_dir, config)["target_language"],
        engine_controls=_reviewed_text_engine_controls(work_dir, activation),
        lineage_manifests=[_path_in_workspace(work_dir, path, must_exist=True) for path in args.lineage_manifest],
        **_native_review_integrity_options(work_dir, config),
    )
    print(json.dumps(result))
    return 0


def cmd_prepare_packaged_draft_review(args: argparse.Namespace) -> int:
    from .data_plane_task import (
        VERIFIED_PARTIAL_PACKAGE_PURPOSE, _check_reviewed_text_archive, _data_plane_relay_receipt_path,
    )
    from .native_review import _expand_dialogue_tone_approvals, _prepare_dialogue_tone_review, _prepare_packaged_draft_review

    if not args.user_requested:
        raise ConfigurationError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    work_dir = Path(args.workspace).resolve()
    require_control_plane_ready(work_dir)
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    relay_path = _path_in_workspace(work_dir, args.base_relay, must_exist=True)
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    receipt = json.loads(_data_plane_relay_receipt_path(work_dir, relay, task).read_bytes())
    if (task.get("purpose") != VERIFIED_PARTIAL_PACKAGE_PURPOSE
            or receipt.get("task_id") != task["task_id"]
            or receipt.get("execution", {}).get("complete") is not True):
        raise ConfigurationError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    selection_mode = getattr(args, "current_context_selection", "strict")
    if (selection_mode not in {"strict", "intersect-package"}
            or (selection_mode != "strict" and (not args.qualified_workset or getattr(args, "dialogue_tone", False)))):
        raise ConfigurationError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    first_review = bool(args.qualified_workset) and not getattr(args, "dialogue_tone", False)
    artifact = _reviewed_text_artifact_path(work_dir, relay_path, task, receipt, first_review=first_review)
    if artifact is None:
        raise ConfigurationError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    with artifact.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != args.base_sha256:
        raise ConfigurationError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    binding = task["verified_partial_package"]
    if receipt["status"] == "success" and not first_review:
        _check_reviewed_text_archive(work_dir, artifact, binding)
    if getattr(args, "dialogue_tone", False):
        if args.records is not None or args.max_calls is not None:
            raise ConfigurationError("E_DIALOGUE_TONE_REVIEW_SCOPE")
        if args.tone_cohort and args.accepted:
            result = _expand_dialogue_tone_approvals(
                work_dir, binding, digest, _path_in_workspace(work_dir, args.tone_cohort, must_exist=True),
                [_path_in_workspace(work_dir, path, must_exist=True) for path in args.accepted],
                _path_in_workspace(work_dir, args.output), config=config,
                target_language=language_binding(work_dir, config)["target_language"],
                engine_controls=_reviewed_text_engine_controls(work_dir, activation),
                lineage_manifests=[_path_in_workspace(work_dir, path, must_exist=True)
                                   for path in getattr(args, "lineage_manifest", ())],
                **_native_review_integrity_options(work_dir, config),
            )
        elif not args.tone_cohort and not args.accepted and not getattr(args, "lineage_manifest", ()):
            result = _prepare_dialogue_tone_review(
                work_dir, artifact, binding, _path_in_workspace(work_dir, args.output), archive_sha256=digest,
                worksets=[_path_in_workspace(work_dir, path, must_exist=True) for path in args.qualified_workset],
                config=config,
            )
        else:
            raise ConfigurationError("E_DIALOGUE_TONE_REVIEW_SCOPE")
        print(json.dumps(result))
        return 0
    if (args.records is None or args.max_calls is None or getattr(args, "tone_cohort", None)
            or getattr(args, "accepted", None)
            or getattr(args, "lineage_manifest", None)):
        raise ConfigurationError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    result = _prepare_packaged_draft_review(
        work_dir, artifact, binding, _path_in_workspace(work_dir, args.output), archive_sha256=digest,
        expected_records=args.records, max_calls=args.max_calls, config=config,
        target_language=language_binding(work_dir, config)["target_language"],
        engine_controls=_reviewed_text_engine_controls(work_dir, activation),
        worksets=[_path_in_workspace(work_dir, path, must_exist=True) for path in args.qualified_workset],
        current_context_selection=selection_mode,
        **_native_review_integrity_options(work_dir, config),
    )
    print(json.dumps(result))
    return 0


def cmd_collect_native_review(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    routing = config.get("routing", {})
    result = collect_native_review(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
        _path_in_workspace(work_dir, args.manifest, must_exist=True),
        _path_in_workspace(work_dir, args.output), tier=args.tier,
        sample_percent=routing.get("strong_review_sample_percent", 5.0),
        high_risk_categories=routing.get("strong_review_high_risk_categories", []),
        target_language=str(config.get("project", {}).get("target_language", "")),
        reference_cues=_context_reference_cues(work_dir, config),
        dialogue_contexts=_context_dialogue_contexts(work_dir, config),
        primary_translator=str((routing.get("translators") or [""])[0]),
        user_requested_model_replan=getattr(args, "user_requested_model_replan", False),
        packaged_engine_controls=lambda: _reviewed_text_engine_controls(work_dir, activation),
        **_native_review_integrity_options(work_dir, config),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _context_reference_cues(work_dir: Path, config: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """Analyzed cues for review routing; an absent pack simply contributes no reasons."""
    path = _path_in_workspace(
        work_dir, config.get("files", {}).get("context_pack", "context/context-pack.json")
    )
    if not path.is_file():
        return ()
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    cues = payload.get("reference_cues", []) if isinstance(payload, dict) else []
    return tuple(cue for cue in cues if isinstance(cue, dict))

def _context_dialogue_contexts(
    work_dir: Path, config: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Target-bound dialogue evidence for deterministic strong-review routing."""

    path = _path_in_workspace(
        work_dir, config.get("files", {}).get("context_pack", "context/context-pack.json")
    )
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    contexts = payload.get("dialogue_contexts", {}) if isinstance(payload, dict) else {}
    if not isinstance(contexts, dict):
        return {}
    return {
        str(target_id): context
        for target_id, context in contexts.items()
        if isinstance(target_id, str) and isinstance(context, dict)
    }


def cmd_collect_native_rewrite(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    result = collect_native_rewrite(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
        _path_in_workspace(work_dir, args.manifest, must_exist=True),
        _path_in_workspace(work_dir, args.output),
        review_max_rounds=int(config.get("routing", {}).get("review_max_rounds", 2)),
        target_language=config["project"]["target_language"],
        awaiting_input=_path_in_workspace(work_dir, args.awaiting_input, must_exist=True)
        if args.awaiting_input is not None else None,
        language_integrity_recovery=args.user_requested_language_integrity_recovery,
        **_native_review_integrity_options(work_dir, config),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_process_native_review_followup(args: argparse.Namespace) -> int:
    if (args.budget_started_at_epoch is None) != (args.max_elapsed_minutes is None):
        raise ConfigurationError(
            "E_REVIEW_FALLBACK_BUDGET_INVALID: elapsed ceiling needs both start and minutes"
        )
    deadline_epoch = (
        None if args.max_elapsed_minutes is None
        else args.budget_started_at_epoch + args.max_elapsed_minutes * 60
    )
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    role = "judge_fallback" if args.operation == "judge" else "selective_rewrite"
    from .native_review import _review_admission, partition_native_review_routes
    routing = config.get("routing", {})
    route_key = "reviewers" if args.operation == "judge" else "rewriters"
    stage = "review" if args.operation == "judge" else "review-rewrite"
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    output = _path_in_workspace(work_dir, args.output)
    segments = read_segments(source)
    total_records = len(segments)
    review_selection = _review_admission(work_dir, segments, routing, stage=stage)
    route_models = {
        item["name"]: item["model"] for item in config.get("providers", [])
        if isinstance(item.get("model"), str) and item["model"]
    }
    route_models.update((native_runtime(work_dir) or {}).get("models", {}))
    groups = partition_native_review_routes(
        segments, routing.get(route_key, []), stage=stage,
        route_models=route_models,
        attempt_limits=routing.get("review_attempt_limits", {}),
        tier_limit=routing.get("strong_max_calls") if args.operation == "judge" else None,
        candidate_model_routes=routing.get("review_candidate_model_routes"),
        model_limits=routing.get("review_model_call_limits", {}),
    )
    if any(provider.startswith("native-") for provider in groups):
        print(json.dumps({
            "status": "route_partition_required", "action": "prepare_native_pass",
            "issue_code": "E_NATIVE_REVIEW_NATIVE_FALLBACK_REQUIRED",
            "routes": [{"provider": provider, "count": len(items)} for provider, items in groups.items()],
            "review_selection": review_selection,
            "command_argv": [
                "game-l10n", "prepare-native-pass", "--workspace", str(work_dir),
                "--input", args.input, "--output", args.output,
                "--pass-kind", "review" if args.operation == "judge" else "rewrite",
                *(["--review-tier", "strong"] if args.operation == "judge" else []),
            ],
        }))
        return 1
    cached_path = output / "results.json"
    cached_records = (
        len(read_translation_results(cached_path)) if cached_path.is_file() else 0
    )
    orchestrator = _configured_fallback_orchestrator(work_dir, role=role)
    orchestrator.config.retry_refusals_once = False
    orchestrator.config.grace_retries = 0
    from .review_policy import review_call_limit
    routing = config.get("routing", {})
    orchestrator.config.reviewer_chain = list(routing.get("reviewers", []))
    primary_review_provider = (routing.get("reviewers") or [""])[0]
    primary_review_limit = review_call_limit(
        primary_review_provider, routing.get("reviewers", []),
        routing.get("review_attempt_limits", {}),
        model=(native_runtime(work_dir) or {}).get("models", {}).get(primary_review_provider, ""),
        tier_limit=routing.get("strong_max_calls"),
    )
    with live_processing_ui(
        operation="review_fallback", total_records=total_records
    ) as progress:
        progress.update(stage="review_fallback", cached_records=cached_records)
        result = process_native_review_followup(
            work_dir,
            source,
            output,
            orchestrator,
            operation=args.operation,
            deadline_epoch=deadline_epoch,
            wave_size=args.wave_size,
            progress_callback=progress.apply_event,
            primary_review_provider=primary_review_provider,
            primary_review_limit=primary_review_limit,
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _reviewed_text_engine_controls(work_dir: Path, activation: dict[str, Any]):
    """Read the selected SDK's activated declarative control metadata."""
    from .sdk_operations import engine_controls

    return engine_controls(work_dir, activation)


def cmd_collect_reviewed_candidates(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    reuse_exact_context = getattr(args, "reuse_exact_context", False)
    retained_relays = getattr(args, "retain_pack_relay", ())
    pending_output = getattr(args, "emit_missing_workset", None)
    extra_approved = getattr(args, "include_approved_results", None) or ()
    resolve_conflicts = bool(getattr(args, "resolve_approved_conflicts_prefer_latest", False))
    propagate_by_source = bool(getattr(args, "propagate_approved_by_source", False))
    scan_accepted = bool(getattr(args, "scan_accepted_batches", False))
    if not args.scan_collected_batches and not scan_accepted and not args.results:
        raise ConfigurationError("E_NATIVE_REVIEW_ACCEPTED_RESULT_INVALID")
    if scan_accepted and args.scan_collected_batches:
        raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    if (reuse_exact_context or retained_relays or pending_output) and not (
        args.scan_collected_batches and args.include_current_safe_drafts
    ):
        raise ConfigurationError("E_DELIVERY_SNAPSHOT_USER_REQUEST_REQUIRED")
    if (extra_approved or resolve_conflicts or propagate_by_source) and not (
        args.scan_collected_batches and args.user_requested
    ):
        raise ConfigurationError("E_DELIVERY_SNAPSHOT_USER_REQUEST_REQUIRED")
    if args.scan_collected_batches:
        if (args.include_current_safe_drafts or args.reopen_japanese_mixed) and not args.user_requested:
            raise ConfigurationError("E_DELIVERY_SNAPSHOT_USER_REQUEST_REQUIRED")
        from .native_review import collect_locked_reviewed_text
        from .data_plane_task import _data_plane_relay_receipt_path

        previous_packages = []
        for name in retained_relays or ():
            path = _path_in_workspace(work_dir, name, must_exist=True)
            relay, task = _load_bound_data_plane_relay(work_dir, path)
            receipt = json.loads(_data_plane_relay_receipt_path(work_dir, relay, task).read_bytes())
            binding = task.get("verified_partial_package")
            if (not binding or receipt.get("task_id") != task["task_id"]
                    or receipt.get("execution", {}).get("complete") is not True
                    or binding["inventory"] != _path_in_workspace(work_dir, args.input).relative_to(work_dir).as_posix()):
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            archive = _reviewed_text_artifact_path(work_dir, path, task, receipt)
            if archive is None:
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            previous_packages.append((archive, binding))

        out_path = _path_in_workspace(work_dir, args.output)
        result = collect_locked_reviewed_text(
            work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
            out_path,
            target_language=language_binding(work_dir, config)["target_language"],
            engine_controls=_reviewed_text_engine_controls(work_dir, activation),
            include_current_safe_drafts=args.include_current_safe_drafts,
            reopen_japanese_mixed=args.reopen_japanese_mixed,
            reuse_exact_context=reuse_exact_context,
            prior_packages=previous_packages,
            retained_results=[_path_in_workspace(work_dir, name, must_exist=True) for name in args.results or ()],
            additional_approved_results=[_path_in_workspace(work_dir, name, must_exist=True) for name in extra_approved],
            resolve_approved_conflicts_prefer_latest=resolve_conflicts,
            propagate_approved_by_source=propagate_by_source,
            pending_output=_path_in_workspace(work_dir, pending_output) if pending_output is not None else None,
            **_native_review_integrity_options(work_dir, config),
        )
        _refresh_unique_summary_approved(work_dir, out_path)
        print(json.dumps(result))
        return 0
    if args.include_current_safe_drafts or args.reopen_japanese_mixed:
        raise ConfigurationError("E_DELIVERY_SNAPSHOT_REQUIRES_COLLECTED_BATCH_SCAN")
    result_paths: list[Path] = []
    if scan_accepted:
        batches_dir = (work_dir / "batches").resolve()
        if batches_dir.is_dir() and batches_dir.is_relative_to(work_dir):
            for candidate in sorted(batches_dir.rglob("accepted.json")):
                if candidate.is_symlink() or candidate.resolve() != candidate or not candidate.is_relative_to(batches_dir):
                    raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
                result_paths.append(candidate)
    for path in args.results or ():
        resolved_path = _path_in_workspace(work_dir, path, must_exist=True)
        if resolved_path not in result_paths:
            result_paths.append(resolved_path)
    if not result_paths:
        raise ConfigurationError("E_NATIVE_REVIEW_ACCEPTED_RESULT_INVALID")
    out_path = _path_in_workspace(work_dir, args.output)
    result = collect_reviewed_candidates(
        work_dir, _path_in_workspace(work_dir, args.input, must_exist=True),
        result_paths,
        out_path,
        target_language=str(config.get("project", {}).get("target_language", "")),
        **_native_review_integrity_options(work_dir, config),
    )
    _refresh_unique_summary_approved(work_dir, out_path)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _refresh_unique_summary_approved(work_dir: Path, approved_output: Path) -> None:
    """Refresh cached unique-inventory approved metrics after review collection."""
    try:
        from .antigravity_sdk import compute_inventory_unique_summary

        if approved_output.is_file():
            compute_inventory_unique_summary(work_dir, approved_binding=approved_output)
    except Exception:
        pass


def _native_review_integrity_options(work_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    routing = config.get("routing", {})
    glossary_path = _path_in_workspace(
        work_dir, config.get("files", {}).get("glossary", "context/glossary.json"),
        must_exist=True,
    )
    source_language = str((config.get("project") or {}).get("source_language") or "")
    return {"glossary": _load_dataclass_list(glossary_path, GlossaryEntry),
            "extra_patterns": list(routing.get("extra_protected_patterns", [])),
            "max_length_ratio": float(routing.get("max_length_ratio", 4.0)),
            **({"default_source_language": source_language}
               if source_language and source_language != "und" else {})}


def _configured_fallback_orchestrator(
    work_dir: Path, *, role: str, translation_routes: list[str] | None = None,
) -> LocalizationOrchestrator:
    config = load_config(work_dir)
    validate_provider_policy(config)
    if role not in {"translation_fallback", "judge_fallback", "selective_rewrite"}:
        raise ConfigurationError("E_PROVIDER_MODE_DRIFT: unknown fallback role")
    native = config.get("native_workflow", {})
    declared = native.get("external_provider_roles")
    if declared is not None and role not in declared:
        raise ConfigurationError("E_PROVIDER_MODE_DRIFT: fallback role is not authorized")
    routing = config["routing"]
    role_key = {"translation_fallback": "translators", "judge_fallback": "reviewers",
                "selective_rewrite": "rewriters"}[role]
    adapters = {item["name"]: item for item in config.get("providers", [])}
    if role == "translation_fallback":
        if translation_routes is None:
            raise ConfigurationError("E_TRANSLATION_CONTINUATION_REQUIRED")
        selected = translation_routes
    else:
        selected = [route for route in routing.get(role_key, []) if route in adapters]
    if not selected:
        raise ConfigurationError("E_PROVIDER_MODE_DRIFT: no configured external fallback route")
    for route in selected:
        adapter = adapters.get(route)
        if adapter is None or ("allowed_roles" in adapter and role not in adapter["allowed_roles"]):
            raise ConfigurationError("E_PROVIDER_MODE_DRIFT: adapter is not authorized for this fallback role")
    file_config = config.get("files", {})
    context_path = _path_in_workspace(
        work_dir,
        file_config.get("context_pack", "context/context-pack.json"),
        must_exist=True,
    )
    context_payload = json.loads(context_path.read_text(encoding="utf-8-sig"))
    if not isinstance(context_payload, dict):
        raise ValueError("Context pack is malformed")
    context_pack = ContextPack(**context_payload)
    routing = config["routing"]
    registry = ProviderRegistry.from_config(config, work_dir)
    glossary = _load_dataclass_list(
        _path_in_workspace(
            work_dir, file_config.get("glossary", "context/glossary.json")
        ),
        GlossaryEntry,
    )
    characters = _load_dataclass_list(
        _path_in_workspace(
            work_dir, file_config.get("characters", "context/characters.json")
        ),
        CharacterProfile,
    )
    orchestrator = LocalizationOrchestrator(
        registry=registry,
        config=OrchestratorConfig(
            translator_chain=selected if role == "translation_fallback" else [],
            reviewer_chain=selected if role == "judge_fallback" else [],
            rewriter_chain=selected if role == "selective_rewrite" else [],
            translator_retries={route: routing.get("translator_retries", {}).get(route, 0)
                                for route in selected} if role == "translation_fallback" else {},
            review_attempt_limits=dict(routing.get("review_attempt_limits", {})),
            **{key: routing.get(key) for key in ("triage_max_calls", "strong_max_calls", "review_max_workers", "triage_max_workers", "strong_max_workers")},
            require_review=False,
            max_workers=int(routing.get("max_workers", 1)),
            max_length_ratio=float(routing.get("max_length_ratio", 4.0)),
            extra_protected_patterns=list(
                routing.get("extra_protected_patterns", [])
            ),
            use_style_memory=False,
            retry_refusals_once=bool(routing.get("retry_refusals_once", True)),
            grace_retries=int(routing.get("grace_retries", 0)),
            grace_retry_codes=list(
                routing.get(
                    "grace_retry_codes",
                    [
                        "malformed_response",
                        "output_truncated",
                        "provider_error",
                        "rate_limited",
                        "timeout",
                        "integrity_invalid",
                    ],
                )
            ),
            preserve_source_on_failure=False,
        ),
        project=ProjectContext(**config["project"]),
        glossary=glossary,
        characters=characters,
        context_pack=context_pack,
        work_dir=work_dir,
    )
    if role == "judge_fallback":
        orchestrator.config.reviewer_chain = list(routing.get("reviewers", []))
    elif role == "selective_rewrite":
        orchestrator.config.rewriter_chain = list(routing.get("rewriters", []))
    return orchestrator


def cmd_process_translation_exchange(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    execution = config.get("execution", {})
    unlimited = bool(getattr(args, "input_tokens_unlimited", False))
    max_input_tokens = (
        args.max_input_tokens
        if args.max_input_tokens is not None
        else execution.get("bulk_max_input_tokens")
    )
    if unlimited:
        if args.max_input_tokens is not None or args.usage_baseline_input_tokens is not None:
            raise ConfigurationError("E_FALLBACK_UNLIMITED_POLICY_INVALID")
        max_input_tokens = None
    if (
        not unlimited
        and max_input_tokens is not None
        and not (work_dir / FALLBACK_USAGE_RELATIVE).is_file()
        and args.usage_baseline_input_tokens is None
    ):
        raise ConfigurationError("E_FALLBACK_BUDGET_BASELINE_REQUIRED")
    max_elapsed_minutes = (
        args.max_elapsed_minutes
        if args.max_elapsed_minutes is not None
        else execution.get("bulk_max_elapsed_minutes")
    )
    bundle = _path_in_workspace(work_dir, args.bundle, must_exist=True)
    preflight = seal_translation_exchange(work_dir, bundle)
    executable_fallbacks = preflight["pending_count"] + (
        preflight["failure_count"] if args.retry_failures else 0
    )
    selection = select_external_translation_block(work_dir, bundle, config)
    route_models = selection["route_models"]
    orchestrator = _configured_fallback_orchestrator(
        work_dir, role="translation_fallback", translation_routes=list(route_models),
    )
    fallback_route = next(iter(route_models))
    fallback_model = route_models[fallback_route]
    with live_processing_ui(
        operation="fallback_processing", total_records=executable_fallbacks
    ) as progress:
        progress.update(stage="translation_fallback")
        result = process_translation_exchange(
            work_dir,
            bundle,
            lambda segments: orchestrator.translate_many(segments),
            route=fallback_route,
            model=fallback_model,
            route_models=route_models,
            full_route_plan=selection["full_route_plan"],
            resume_translator=orchestrator.continue_many,
            continuation_status=orchestrator.continuation_status,
            retry_failures=bool(args.retry_failures),
            max_input_tokens=(
                int(max_input_tokens) if max_input_tokens is not None else None
            ),
            baseline_input_tokens=args.usage_baseline_input_tokens,
            max_elapsed_minutes=(
                int(max_elapsed_minutes) if max_elapsed_minutes is not None else None
            ),
            started_at_epoch=args.budget_started_at_epoch,
            resolve_uncertain_input_tokens=args.resolve_uncertain_input_tokens,
            wave_size=int(config["routing"].get("max_workers", 1)),
            input_tokens_unlimited=unlimited,
            progress_callback=progress.apply_event,
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "complete" or result.get("native_continuation") else 1


def cmd_collect_native_followup(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    followup = _path_in_workspace(work_dir, args.followup, must_exist=True)
    segments = read_segments(source)
    review_output = _path_in_workspace(work_dir, args.review_output)
    unresolved_output = _path_in_workspace(work_dir, args.unresolved_output)
    if any(
        output == source or (output.is_file() and output.samefile(source))
        for output in (review_output, unresolved_output)
    ) or review_output == unresolved_output or (
        review_output.is_file() and unresolved_output.is_file()
        and review_output.samefile(unresolved_output)
    ):
        raise ConfigurationError(
            "E_NATIVE_FOLLOWUP_OUTPUT_PATH: outputs must be distinct and must not overwrite input"
        )
    successors = getattr(args, "successor_followup", None) or []
    if successors or getattr(args, "collect_chain", False):
        from .native_followup import collect_native_followup_chain
        followups = [followup]
        for successor in successors:
            followups.append(_path_in_workspace(work_dir, successor, must_exist=True))
        result = collect_native_followup_chain(
            work_dir, followups,
            segments,
            review_output=review_output,
            unresolved_output=unresolved_output,
        )
    else:
        result = collect_native_followup(
            work_dir, followup, segments, review_output, unresolved_output,
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["translation_barrier_complete"] else 1


def cmd_prepare_translation_exchange(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    source = _path_in_workspace(work_dir, args.input, must_exist=True)
    result = prepare_translation_exchange(
        work_dir,
        read_segments(source),
        _path_in_workspace(work_dir, args.output),
        exchange_id=args.exchange_id,
        mode=args.mode,
        source_queue=args.source_queue,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_seal_translation_exchange(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    require_sdk_activation(work_dir, load_config(work_dir))
    result = seal_translation_exchange(
        work_dir,
        _path_in_workspace(work_dir, args.bundle, must_exist=True),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "complete" else 1


def cmd_status(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    session = framework_session_state(work_dir)
    if not session["instructions_active"]:
        print(json.dumps({
            "workspace": str(work_dir),
            "framework_session": session,
            "core_runtime": _core_runtime(),
            "next_actions": [
                {"analysis": "analyze_framework_logs", "pause": "framework_paused", "shutdown": "framework_shutdown"}[session["mode"]]
            ],
            **(_analysis_contracts() if session["mode"] == "analysis"
               else {"required_contracts": ["docs/control-plane-contract.md"]}),
        }, ensure_ascii=False))
        return 0
    config = load_config(work_dir)
    context_checkpoint = None
    target_language_policy = public_target_language_policy(work_dir, config)
    image_localization = public_image_localization_state(work_dir)
    contract_base = config.get("sdk_root")
    control_state = control_plane_state(work_dir)
    if control_state["status"] == "rotation_required":
        action = "stop_current_control_plane"
        print(
            json.dumps(
                {
                    "workspace": str(work_dir),
                    "core_runtime": _core_runtime(),
                    "control_plane": public_control_plane_state(control_state),
                    "contract_base": contract_base,
                    "next_actions": [action],
                    "required_contracts": _status_contracts(action),
                    "contract_set": _status_contract_set(
                        contract_base, action, int(control_state.get("generation", 0))
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    entry_state = control_plane_entry_state(work_dir)
    if entry_state["status"] != "ready":
        action = "establish_text_free_control_plane"
        print(
            json.dumps(
                {
                    "workspace": str(work_dir),
                    "core_runtime": _core_runtime(),
                    "control_plane": public_control_plane_state(control_state),
                    "entry_gate": public_control_plane_entry_state(entry_state),
                    "contract_base": contract_base,
                    "next_actions": [action],
                    "required_contracts": _status_contracts(action),
                    "contract_set": _status_contract_set(
                        contract_base, action, int(control_state.get("generation", 0))
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    policy = config.get("repository", {})
    visible_policy = {"initial_choice": policy.get("initial_choice", "pending")}
    if policy.get("publish_approved") is True:
        visible_policy["publish_approved"] = True
    action: str | None = None
    state_issue_codes: list[str] = []
    local_artifact: dict[str, Any] = {"status": "not_checked"}
    inventory_gate: dict[str, Any] = {"status": "not_checked"}
    extractor_preparation: dict[str, Any] = {"status": "not_checked"}
    inventory_verified = False
    queue_pending = False
    queue = None
    game_roots = [Path(item) for item in config.get("game_roots", [])]
    missing_roots = [str(path) for path in game_roots if not path.exists()]
    if action is None and not game_roots:
        action = "configure_game_root"
    elif action is None and missing_roots:
        action = "fix_missing_game_root"
    sdk_selection = config.get("sdk_selection", {})
    sdk_activation: dict[str, Any] = {"status": "not_checked"}
    if action is None and sdk_selection.get("status") == "selected":
        discovery_receipt = current_data_plane_receipt(work_dir, "source_probe")
        if discovery_receipt is not None and discovery_receipt.get("status") != "success":
            action = "record_target_identity_evaluate_and_select_sdk"
    if action is None and sdk_selection.get("status") != "selected":
        if sdk_selection.get("inventory_source") == "portable_unidentified":
            action = "register_portable_sdk_snapshot"
        elif not sdk_selection.get("inventory_fingerprint"):
            action = "inventory_sdk_branches"
        else:
            action = "record_target_identity_evaluate_and_select_sdk"
    elif action is None:
        try:
            active = require_sdk_activation(work_dir, config)
            sdk_activation = {
                "status": "active",
                "mode": active.get("mode"),
                "target": active.get("target"),
                "runtime_commit": active.get("runtime", {}).get("commit")
                or active.get("candidate_commit"),
                "runtime_binding": active.get("runtime", {}).get("kind"),
                "workspace_tools_bound": active.get("workspace_tools") is not None,
            }
        except (GameL10nError, OSError, ValueError, json.JSONDecodeError):
            sdk_activation = {"status": "required"}
            action = "activate_selected_sdk_implementation"
    image_action = {
        "scope_required": "verify_requested_ui_image_scope",
        "scope_incomplete": "verify_requested_ui_image_scope",
        "localization_required": "run_requested_ui_image_localization",
    }.get(image_localization.get("status"))
    image_requirements = config.get("extractor_requirements") or {}
    image_source_metadata = (
        image_requirements.get("source_metadata", {})
        if isinstance(image_requirements, dict) else {}
    )
    if (
        sdk_activation.get("status") == "active"
        and image_localization.get("status") in {"scope_required", "scope_incomplete"}
        and isinstance(image_source_metadata, dict)
        and isinstance(image_source_metadata.get("image_candidate_discovery"), dict)
    ):
        image_preparation = preparation_state(work_dir, config, active)
        image_localization["extractor_preparation"] = image_preparation
        if image_preparation["status"] == "pending":
            image_action = EXTRACTOR_PREPARATION_ACTION
    locale_probe = None
    if sdk_activation["status"] == "active":
        locale_probe = current_locale_probe(work_dir, config, active)
    if action is None:
        # Existing inventory pairs and downstream checkpoints remain untouched.
        # Every new inventory dispatch independently enforces current readiness.
        pair_present = (work_dir / "inputs" / "primary-inventory.json").is_file() and (
            config.get("coverage", {}).get("require_independent_inventory") is False
            or (work_dir / "inputs" / "independent-inventory.json").is_file()
        )
        historical_attestation = (work_dir / ".game-l10n" / "inventory-attestation.json").is_file()
        if not pair_present and not historical_attestation:
            extractor_preparation = preparation_state(work_dir, config, active)
            if extractor_preparation["status"] == "pending":
                action = EXTRACTOR_PREPARATION_ACTION
        else:
            extractor_preparation = {"status": "existing_inventory_evidence_preserved"}
    if action is None:
        primary_inventory_path = work_dir / "inputs" / "primary-inventory.json"
        independent_inventory_path = (
            work_dir / "inputs" / "independent-inventory.json"
        )
        inventory_state_path = work_dir / ".game-l10n" / "inventory-attestation.json"
        failed_inventory_action = (
            None
            if inventory_state_path.is_file()
            else _failed_inventory_data_plane_action(work_dir)
        )
        if failed_inventory_action is not None:
            action = failed_inventory_action
        elif not (
            primary_inventory_path.is_file()
            or independent_inventory_path.is_file()
            or inventory_state_path.is_file()
        ):
            action = "unpack_and_extract_ordered_script"
        elif (
            primary_inventory_path.is_file()
            and not independent_inventory_path.is_file()
            and config.get("coverage", {}).get("require_independent_inventory") is not False
        ):
            action = "extract_independent_source_inventory"
        elif (
            independent_inventory_path.is_file()
            and not primary_inventory_path.is_file()
        ):
            action = "unpack_and_extract_ordered_script"
        else:
            inventory_verified = False
            inventory_state, inventory_issue = _read_status_object(
                inventory_state_path,
                label="INVENTORY_ATTESTATION",
                expected_schema="parr0t.inventory-attestation.v1",
            )
            if config.get("coverage", {}).get("require_independent_inventory") is False:
                try:
                    inventory_state = require_inventory_attestation(
                        work_dir, primary_inventory_path, config=config,
                    )
                    inventory_issue = None
                except (GameL10nError, OSError, ValueError, json.JSONDecodeError):
                    inventory_issue = "PRIMARY_INVENTORY_NOT_VERIFIED"
            if inventory_issue:
                state_issue_codes.append(inventory_issue)
                action = "repair_invalid_workspace_state"
            elif inventory_state is None:
                action = "verify_independent_source_inventory"
            else:
                inventory_gate = _public_inventory_gate(inventory_state)
                from .antigravity_sdk import load_cached_unique_summary

                cached_unique = load_cached_unique_summary(work_dir, inventory_state)
                if cached_unique is not None:
                    inventory_gate["unique_summary"] = cached_unique
                display_skip = inventory_display_skip(work_dir, inventory_state)
                if display_skip is not None:
                    inventory_gate["user_display_skip"] = display_skip
                constraint = current_inventory_constraint(
                    work_dir, config=config, sdk_activation=active
                )
                inventory_verified = bool(
                    (
                        display_skip is not None
                        or (inventory_state.get("status") in {"static_verified", "primary_only"}
                            and (inventory_state.get("static_complete") is True
                                 or inventory_state.get("assurance_complete") is True))
                    )
                    and isinstance(inventory_state.get("primary_fingerprint"), str)
                    and inventory_state.get("primary_fingerprint")
                    and isinstance(inventory_state.get("primary_path"), str)
                    and inventory_state.get("primary_path")
                    and constraint is None
                )
                if constraint is not None:
                    action = "await_inventory_constraint_repair"
                    inventory_gate["constraint_repair"] = constraint
                    inventory_gate["static_complete"] = False
                    inventory_gate["continuation_required"] = True
                elif not inventory_verified:
                    action = (
                        "reconcile_inventory_identity_namespace"
                        if "INVENTORY_IDENTITY_NAMESPACE_MISMATCH"
                        in inventory_state.get("issue_codes", [])
                        else "resolve_source_inventory_gaps"
                    )
                else:
                    try:
                        inventory_state = require_inventory_attestation(
                            work_dir, Path(inventory_state["primary_path"]), config=config,
                        )
                    except ActiveControlStorageError:
                        inventory_verified = False
                        inventory_gate.update(
                            status="incomplete",
                            static_complete=False,
                            assurance_complete=False,
                            independent_verified=False,
                            continuation_required=True,
                        )
                        inventory_gate["issue_codes"].append(ActiveControlStorageError.code)
                        action = "resolve_source_inventory_gaps"
                    except (GameL10nError, OSError, ValueError, json.JSONDecodeError):
                        inventory_verified = False
                        state_issue_codes.append("INVENTORY_ATTESTATION_STALE")
                        action = "verify_independent_source_inventory"
            if inventory_verified and action is None:
                failure_queue_path = work_dir / ".game-l10n" / "failure-queue.json"
                queue_pending = False
                queue_blocking_terminal = False
                queue, queue_issue = _read_status_object(
                    failure_queue_path,
                    label="FAILURE_QUEUE",
                    expected_schema=FAILURE_QUEUE_SCHEMA,
                )
                if queue_issue:
                    state_issue_codes.append(queue_issue)
                    action = "repair_invalid_workspace_state"
                elif queue is not None:
                    pending_count = queue.get("pending_count")
                    terminal_count = queue.get("terminal_count", 0)
                    if (
                        not isinstance(pending_count, int)
                        or pending_count < 0
                        or not isinstance(terminal_count, int)
                        or terminal_count < 0
                    ):
                        state_issue_codes.append("FAILURE_QUEUE_COUNT_INVALID")
                        action = "repair_invalid_workspace_state"
                    elif (
                        pending_count + terminal_count > 0
                        and queue.get("inventory_fingerprint")
                        != inventory_state.get("primary_fingerprint")
                    ):
                        state_issue_codes.append("FAILURE_QUEUE_STALE")
                        action = "reconcile_stale_failure_queue"
                    elif not isinstance(queue.get("entries"), list) or len(
                        queue["entries"]
                    ) != pending_count:
                        state_issue_codes.append("FAILURE_QUEUE_ENTRIES_INVALID")
                        action = "repair_invalid_workspace_state"
                    elif not isinstance(queue.get("terminal_entries", []), list) or len(
                        queue.get("terminal_entries", [])
                    ) != terminal_count:
                        state_issue_codes.append("FAILURE_QUEUE_TERMINAL_ENTRIES_INVALID")
                        action = "repair_invalid_workspace_state"
                    else:
                        queue_pending = pending_count > 0
                        queue_blocking_terminal = any(
                            isinstance(item, dict) and item.get("blocking") is True
                            for item in queue.get("terminal_entries", [])
                        )
                if action is None:
                    context_path = _path_in_workspace(
                        work_dir,
                        config.get("files", {}).get(
                            "context_pack", "context/context-pack.json"
                        ),
                    )
                    context_state_path = work_dir / ".game-l10n" / "context-state.json"
                    context_state, context_issue = _read_status_object(
                        context_state_path, label="CONTEXT_ATTESTATION"
                    )
                    source_segments_digest = None
                    if (
                        context_state is not None
                        and not isinstance(
                            context_state.get("source_inventory_fingerprint"), str
                        )
                    ):
                        source_segments_digest = stable_hash_sequence(
                            asdict(item)
                            for item in read_segments(
                                Path(inventory_state["primary_path"])
                            )
                        )
                    if context_issue:
                        state_issue_codes.append(context_issue)
                        action = "repair_invalid_workspace_state"
                    elif (
                        context_state is not None
                        and isinstance(context_state.get("source_inventory_fingerprint"), str)
                        and context_state["source_inventory_fingerprint"] != inventory_state["primary_fingerprint"]
                        and _context_state_valid(
                            context_state, context_path, None,
                            context_state["source_inventory_fingerprint"],
                        )
                    ):
                        # This is completed work for another scope, not missing
                        # analysis or proof of coverage of the active inventory.
                        context_checkpoint = {
                            "status": ("partial_other_inventory_scope"
                                       if context_state["status"] == "user_accepted_partial"
                                       else "completed_other_inventory_scope"),
                            "source_inventory_fingerprint": context_state["source_inventory_fingerprint"],
                            "active_inventory_fingerprint": inventory_state["primary_fingerprint"],
                            "completed_parts": context_state["execution"]["completed_parts"],
                            "total_parts": context_state["execution"]["total_parts"],
                            "analyzed_segments": context_state.get("attestation", {}).get("segment_count"),
                            "active_inventory_segments": inventory_state.get("primary_segments"),
                            "dispatch_allowed": False,
                        }
                        state_issue_codes.append("CONTEXT_INVENTORY_SCOPE_MISMATCH")
                        action = "reconcile_context_inventory_scope"
                    elif (
                        context_state is None
                        or not _context_state_valid(
                            context_state,
                            context_path,
                            source_segments_digest,
                            inventory_state["primary_fingerprint"],
                        )
                    ):
                        action = "analyze_complete_script_context"
                    else:
                        completion_path = (
                            work_dir / ".game-l10n" / "completion-attestation.json"
                        )
                        completion, completion_issue = _read_status_object(
                            completion_path,
                            label="COMPLETION_ATTESTATION",
                            expected_schema=COMPLETION_SCHEMA,
                        )
                        if completion_issue:
                            state_issue_codes.append(completion_issue)
                            action = "repair_invalid_workspace_state"
                        elif completion is None:
                            action = "run_primary_translation_review_pipeline"
                        elif not _completion_state_valid(completion):
                            state_issue_codes.append(
                                "COMPLETION_ATTESTATION_STRUCTURE_INVALID"
                            )
                            action = "repair_invalid_workspace_state"
                        elif completion["target_language"].get("binding") != language_binding(
                            work_dir, config
                        ):
                            state_issue_codes.append(
                                "COMPLETION_TARGET_LANGUAGE_POLICY_STALE"
                            )
                            action = "rebuild_current_inventory_translation_attestation"
                        elif completion["source_inventory"].get("fingerprint") != (
                            inventory_state.get("primary_fingerprint")
                        ):
                            state_issue_codes.append("COMPLETION_ATTESTATION_STALE")
                            action = "rebuild_current_inventory_translation_attestation"
                        elif completion["source_inventory"].get("user_display_skip") != inventory_state.get("user_display_skip"):
                            state_issue_codes.append("COMPLETION_ATTESTATION_STALE")
                            action = "rebuild_current_inventory_translation_attestation"
                        elif result_issue := _completion_result_issue(work_dir, completion):
                            state_issue_codes.append(result_issue)
                            action = "rebuild_current_inventory_translation_attestation"
                        elif not (completion.get("assurance_completion", completion["static_completion"])
                                  or completion.get("incomplete_artifact_authorized")):
                            terminal_only = (
                                queue_blocking_terminal and not queue_pending
                                and completion["target_scope"].get("full_inventory") is True
                                and completion["semantic_review"].get("complete") is True
                                and completion["semantic_review"].get("failed_count") == 0
                            )
                            action = ("resolve_blocking_terminal_unresolved"
                                      if terminal_only else "resolve_translation_review_gaps")
                        else:
                            image_status = image_localization.get("status")
                            if image_status == "invalid":
                                state_issue_codes.extend(
                                    str(item)
                                    for item in image_localization.get("issue_codes", [])
                                )
                                action = "repair_invalid_workspace_state"
                            elif image_status in {"scope_required", "scope_incomplete"}:
                                action = image_action
                            elif image_status == "localization_required":
                                action = "run_requested_ui_image_localization"
                            else:
                                pack_command = config.get("tools", {}).get("pack")
                                local_artifact = cached_tool_state(
                                    work_dir, "pack",
                                    command=[str(item) for item in pack_command] if isinstance(pack_command, list) else [],
                                )
                                if local_artifact.get("status") != "valid":
                                    verified_pkg = _verified_filesystem_package_state(work_dir)
                                    if verified_pkg.get("status") == "valid":
                                        local_artifact = verified_pkg
                                action = (
                                    "local_patch_ready"
                                    if local_artifact.get("status") == "valid"
                                    else "validate_and_pack_recoverable_patch"
                                )
                                issue_code = local_artifact.get("issue_code")
                                if isinstance(issue_code, str):
                                    state_issue_codes.append(issue_code)
    if action in {"unpack_and_extract_ordered_script", "extract_independent_source_inventory"}:
        extractor_preparation = preparation_state(work_dir, config, active)
        if extractor_preparation["status"] == "pending":
            action = EXTRACTOR_PREPARATION_ACTION
        elif locale_probe is not None and locale_probe["inventory_status"] not in {"applicable", "unavailable"}:
            action = "verify_locale_applicability"
    if config.get("extractor_requirements"):
        from .extractor_preparation import display_preparation_failure_status

        display_failure = display_preparation_failure_status(work_dir)
        if display_failure:
            extractor_preparation["sealed_display_check_failure"] = display_failure
        local_display_failures = {}
        for role in ("primary_inventory", "independent_inventory", "inventory_reconciler"):
            failed = current_data_plane_receipt(work_dir, role)
            if failed and "display_failure" in failed:
                local_display_failures[role] = failed["display_failure"]
        if local_display_failures:
            extractor_preparation["sealed_display_inventory_failures"] = local_display_failures
    action = action or "run_primary_translation_review_pipeline"
    failure_resume = None
    if inventory_verified and queue_pending:
        checkpoint = held_checkpoint_path(work_dir)
        continuation = None
        direct_api = effective_execution_mode(config) != CODEX_APP_EXECUTION_MODE and not (
            config.get("provider_preset") == "custom" and _native_translation_route_plan(config)
        )
        if direct_api and checkpoint.is_file():
            try:
                continuation = _api_continuation_status(
                    work_dir, config, read_segments(Path(inventory_state["primary_path"])),
                    read_translation_results(checkpoint),
                )
            except (GameL10nError, OSError, ValueError, TypeError):
                state_issue_codes.append("FAILURE_QUEUE_CHECKPOINT_REPAIR_REQUIRED")
        queue = load_failure_queue(
            work_dir, inventory_state["primary_fingerprint"], continuation_status=continuation,
        )
        authorized = [item for item in queue["entries"]
                      if item.get("retryable") is True
                      and item.get("continuation_authorized", True) is True
                      and item.get("continuation_eligible") is True]
        automatic = config.get("failure_queue", {}).get("automatic_resume", True) and queue.get("paused") is not True
        failure_resume = {
            "pending_count": len(queue["entries"]), "authorized_count": len(authorized),
            "automatic_resume": automatic, "checkpoint": str(held_checkpoint_path(work_dir)),
            "repair_count": sum(item.get("continuation_eligible") is not True for item in queue["entries"]),
            "continuations": [{"target_id": item["target_id"], **item.get("continuation", {})}
                              for item in queue["entries"]],
        }
        if direct_api and action in {"run_primary_translation_review_pipeline", "resolve_translation_review_gaps"}:
            action = (
                "resume_authorized_failure_queue" if authorized and automatic
                else "failure_queue_paused" if not automatic
                else "repair_failure_queue_continuation"
            )
    if config.get("provider_preset") == "custom" and _native_translation_route_plan(config):
        action = {
            "run_primary_translation_review_pipeline": "run_native_translation_review_pipeline",
            "resolve_translation_review_gaps": "resolve_native_translation_review_gaps",
        }.get(action, action)
    native_resume = None
    if effective_execution_mode(config) == CODEX_APP_EXECUTION_MODE or (
        config.get("provider_preset") == "custom" and _native_translation_route_plan(config)
    ):
        manifest_arg = getattr(args, "native_manifest", None)
        manifest = (
            _path_in_workspace(work_dir, manifest_arg, must_exist=True)
            if manifest_arg else None
        )
        native_resume = native_resume_status(work_dir, manifest_path=manifest)
        if action in {
            "run_primary_translation_review_pipeline", "run_native_translation_review_pipeline",
            "resolve_translation_review_gaps", "resolve_native_translation_review_gaps",
        }:
            selected = native_resume["selected"]
            if native_resume["status"] == "ready" and selected and selected["compatible"]:
                action = "resume_native_checkpoint"
            elif native_resume["status"] == "selection_required":
                action = "select_native_checkpoint"
            elif native_resume["status"] == "invalid":
                action = "repair_native_checkpoint_metadata"
                state_issue_codes.extend(native_resume["issue_codes"])
    parallel_work = []
    if (action in {"analyze_complete_script_context", "reconcile_context_inventory_scope"}
            and sdk_activation.get("status") == "active" and native_resume is not None):
        # Prepared manifests retain their own input/context bindings. A missing
        # global context checkpoint must not hide independently runnable cohorts.
        try:
            runtime_models = (native_runtime(work_dir) or {}).get("models", {})
        except ValueError:
            runtime_models = {}
            state_issue_codes.append("E_NATIVE_RUNTIME_INVALID")
        choices = ([native_resume["selected"]] if native_resume.get("selected")
                   else native_resume.get("candidates", []))
        for candidate in choices:
            binding = (candidate.get("current_child") or candidate).get("route_binding") or {}
            model = runtime_models.get(binding.get("provider"))
            if (not candidate.get("compatible") or not candidate.get("step_command")
                    or candidate.get("state") not in {"unfinished", "missing"}
                    or model is None or binding.get("model") not in {None, model}):
                continue
            parallel_work.append({
                "action": "resume_native_checkpoint", "native_checkpoint": candidate,
                "required_contracts": _status_contracts("resume_native_checkpoint"),
                "contract_set": _status_contract_set(
                    contract_base, "resume_native_checkpoint", int(control_state.get("generation", 0)),
                ),
            })
    if sdk_activation.get("status") == "active" and image_action and image_action != action:
        parallel_work.append({
            "action": image_action,
            "data_plane_task": _status_data_plane_task(work_dir, image_action),
            "required_contracts": _status_contracts(image_action),
            "contract_set": _status_contract_set(
                contract_base, image_action, int(control_state.get("generation", 0)),
            ),
        })
    print(
        json.dumps(
            {
                "workspace": str(work_dir),
                "core_runtime": _core_runtime(),
                "sdk_root": contract_base,
                "game_roots": [str(path) for path in game_roots],
                "missing_game_roots": missing_roots,
                "repository": visible_policy,
                "provider_preset": config.get("provider_preset"),
                "execution_mode": config.get("execution_mode"),
                "native_workflow": config.get("native_workflow"),
                "native_routes": ({
                    "translators": _native_translation_route_plan(config),
                    "review_triagers": config.get("routing", {}).get("review_triagers", []),
                    "reviewers": config.get("routing", {}).get("reviewers", []),
                    "rewriters": config.get("routing", {}).get("rewriters", []),
                    "prepare_command": "game-l10n prepare-native-pass",
                    "step_command": "game-l10n native-pass-step",
                } if config.get("provider_preset") == "custom" and _native_translation_route_plan(config)
                  else None),
                "sdk_selection": sdk_selection,
                "sdk_activation": sdk_activation,
                "extractor_preparation": extractor_preparation,
                **({"locale_applicability": {
                    "status": locale_probe["status"], "issue_code": locale_probe["issue_code"],
                    "inventory_status": locale_probe["inventory_status"],
                    **({"checks": locale_probe["checks"]} if "checks" in locale_probe else {}),
                }} if locale_probe is not None else {}),
                "execution": config.get("execution", {}),
                "runtime": config.get("runtime", {"default_policy": "deny"}),
                **(
                    {"user_role_policy": role_policy}
                    if (
                        (role_policy := read_user_role_policy(work_dir))["locked_roles"]
                        or role_policy["denied_model_prefixes"]
                    )
                    else {}
                ),
                "target_language_policy": target_language_policy,
                "image_localization": image_localization,
                "control_plane": public_control_plane_state(control_state),
                "entry_gate": public_control_plane_entry_state(entry_state),
                "local_artifact": local_artifact,
                "native_resume": native_resume,
                "inventory_gate": inventory_gate,
                "context_checkpoint": context_checkpoint,
                "failure_queue": failure_resume,
                "state_issue_codes": state_issue_codes,
                "data_plane_task": _status_data_plane_task(work_dir, action),
                "contract_base": contract_base,
                "next_actions": [action],
                "parallel_work": parallel_work,
                "required_contracts": _status_contracts(action),
                "contract_set": _status_contract_set(
                    contract_base, action, int(control_state.get("generation", 0))
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return (
        1
        if action
        in {
            "fix_missing_game_root",
            "repair_invalid_workspace_state",
            "reconcile_stale_failure_queue",
            "repair_native_checkpoint_metadata",
        }
        else 0
    )


def cmd_sdk_inventory(args: argparse.Namespace) -> int:
    selection = refresh_sdk_inventory(
        Path(args.workspace).resolve(),
        refresh_remote=args.refresh_remote,
        remote=args.remote,
        runtime_root=(
            Path(args.runtime_root).resolve() if args.runtime_root else None
        ),
        portable_branch=args.portable_branch,
        portable_commit=args.portable_commit,
    )
    print(json.dumps(selection, ensure_ascii=False, indent=2))
    return 0


def cmd_sdk_evaluate(args: argparse.Namespace) -> int:
    evaluation = record_sdk_evaluation(
        Path(args.workspace).resolve(),
        args.branch,
        args.result,
        args.reason,
        args.evidence_path,
        target_engine=args.target_engine,
        target_version=args.target_version,
    )
    print(json.dumps({"branch": args.branch, **evaluation}, ensure_ascii=False))
    return 0


def cmd_sdk_select(args: argparse.Namespace) -> int:
    decision = record_sdk_selection(
        Path(args.workspace).resolve(),
        args.mode,
        branch=args.branch,
        target_engine=args.target_engine,
        target_version=args.target_version,
    )
    print(json.dumps(decision, ensure_ascii=False))
    return 0


def cmd_sdk_activate(args: argparse.Namespace) -> int:
    state = record_sdk_activation(
        Path(args.workspace).resolve(),
        runtime_root=(Path(args.runtime_root).resolve() if args.runtime_root else None),
        reference_checkout=(
            Path(args.reference_checkout).resolve() if args.reference_checkout else None
        ),
    )
    print(
        json.dumps(
            {
                "schema": state["schema"],
                "mode": state["mode"],
                "target": state["target"],
                "runtime_commit": state["runtime"]["commit"]
                or state.get("candidate_commit"),
                "runtime_binding": state["runtime"].get("kind"),
                "reference_commit": (
                    state["reference"]["commit"] if state.get("reference") else None
                ),
                "workspace_tools_bound": state.get("workspace_tools") is not None,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    export_root = prepare_sdk_profile(
        work_dir,
        args.engine,
        args.version,
        user_confirmed_success=args.user_confirmed_success,
    )
    print(f"Sanitized profile prepared: {export_root}")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    if args.push and not args.commit:
        raise ValueError("--push requires --commit")
    branch = publish_sdk_profile(
        Path(args.workspace).resolve(),
        Path(args.sdk_root).resolve(),
        Path(args.profile).resolve(),
        commit=args.commit,
        push=args.push,
    )
    print(json.dumps({"branch": branch, "committed": args.commit, "pushed": args.push}))
    return 0


def cmd_verify_sdk_promotion(args: argparse.Namespace) -> int:
    result = verify_sdk_promotion_commit(
        Path(args.sdk_root).resolve(), args.branch, args.commit or "HEAD",
        working_tree=args.working_tree,
        planned_paths=args.planned_path,
        expected_main=args.expected_main,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _prepare_local_package_spec(work_dir: Path, config: dict[str, Any], spec_path: Path) -> Path:
    spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    if not isinstance(spec, dict) or "local_checkpoint" not in spec:
        return spec_path
    if config.get("release_checkpoint", {}).get("required_for_distribution", False):
        raise ConfigurationError("E_RELEASE_CHECKPOINT_DISTRIBUTION_REQUIRED")
    if spec.get("checkpoint_file"):
        raise ConfigurationError("E_RELEASE_CHECKPOINT_AMBIGUOUS: select existing or generated checkpoint")
    request = spec.pop("local_checkpoint")
    if not isinstance(request, dict) or set(request) != {"inventory", "results", "ownership"}:
        raise ConfigurationError("E_LOCAL_CHECKPOINT_REQUEST_INVALID")
    ownership = request["ownership"]
    if not isinstance(ownership, dict) or set(ownership) != {"owner", "license"}:
        raise ConfigurationError("E_LOCAL_CHECKPOINT_OWNERSHIP_REQUIRED")
    inventory_path = _path_in_workspace(work_dir, request["inventory"], must_exist=True)
    result_path = _path_in_workspace(work_dir, request["results"], must_exist=True)
    from .tooling import _require_pack_input_binding, user_accepted_delivery_authorized

    attestation_path = work_dir / ".game-l10n" / "completion-attestation.json"
    attestation = json.loads(attestation_path.read_bytes()) if attestation_path.is_file() else {}
    accepted_for_pack = user_accepted_delivery_authorized(attestation)
    if accepted_for_pack:
        _require_pack_input_binding(work_dir, result_path)
    integrity = _native_review_integrity_options(work_dir, config)
    project = config.get("project", {})
    checkpoint, evidence = generate_local_release_integrity(
        work_dir, inventory_path, read_translation_results(result_path),
        patch_id=spec["patch_id"], release_id=spec["release_id"],
        owner=ownership["owner"], license_name=ownership["license"],
        source_language=project["source_language"], target_language=project["target_language"],
        review_required=config.get("routing", {}).get("require_review", True),
        allow_incomplete_artifact=config.get("failure_queue", {}).get("allow_incomplete_artifact", False),
        user_accepted_delivery=accepted_for_pack,
        **integrity,
    )
    directory = work_dir / ".game-l10n" / "local-packages" / stable_hash({
        "spec": spec, "checkpoint": checkpoint, "evidence": evidence,
    })
    directory.mkdir(parents=True, exist_ok=True)
    spec["checkpoint_file"] = CHECKPOINT_NAME
    for name, payload in (
        ("integrity-evidence.json", evidence),
        (CHECKPOINT_NAME, checkpoint),
        ("spec.json", spec),
    ):
        path = directory / name
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if path.exists():
            if path.read_text(encoding="utf-8") != body:
                raise ConfigurationError("E_LOCAL_CHECKPOINT_IMMUTABLE")
        else:
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(body, encoding="utf-8")
            temporary.replace(path)
    return directory / "spec.json"


def cmd_steam_package(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    result = build_steam_package(
        _path_in_workspace(work_dir, args.payload, must_exist=True),
        _prepare_local_package_spec(work_dir, config, _path_in_workspace(work_dir, args.spec, must_exist=True)),
        _path_in_workspace(work_dir, args.output),
        required_for_distribution=bool(config.get("release_checkpoint", {}).get("required_for_distribution", False)),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_verify_steam_package(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    result = validate_steam_package(_path_in_workspace(work_dir, args.package, must_exist=True))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_filesystem_package(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    result = build_filesystem_package(
        _path_in_workspace(work_dir, args.payload, must_exist=True),
        _prepare_local_package_spec(work_dir, config, _path_in_workspace(work_dir, args.spec, must_exist=True)),
        _path_in_workspace(work_dir, args.output),
        required_for_distribution=bool(config.get("release_checkpoint", {}).get("required_for_distribution", False)),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


_VERIFIED_FS_PACKAGE_SCHEMA = "parr0t.verified-filesystem-package.v1"
_VERIFIED_FS_PACKAGE_REL = ".game-l10n/verified-filesystem-package.json"


def _record_verified_filesystem_package(work_dir: Path, package_path: Path, result: dict[str, Any]) -> None:
    if result.get("status") != "valid":
        return
    attestation_path = work_dir / ".game-l10n" / "completion-attestation.json"
    attestation_hash = (
        hashlib.sha256(attestation_path.read_bytes()).hexdigest()
        if attestation_path.is_file()
        else ""
    )
    record = {
        "schema": _VERIFIED_FS_PACKAGE_SCHEMA,
        "package": package_path.resolve().relative_to(work_dir.resolve()).as_posix(),
        "sha256": str(result.get("sha256") or ""),
        "bytes": int(result.get("bytes") or 0),
        "files": int(result.get("files") or 0),
        "patch_id": str(result.get("patch_id") or ""),
        "release_id": str(result.get("release_id") or ""),
        "artifact_fingerprint": str(result.get("artifact_fingerprint") or ""),
        "completion_attestation_hash": attestation_hash,
    }
    target = work_dir / _VERIFIED_FS_PACKAGE_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)


def _verified_filesystem_package_state(work_dir: Path) -> dict[str, Any]:
    target = work_dir / _VERIFIED_FS_PACKAGE_REL
    if not target.is_file():
        return {"status": "missing"}
    try:
        record = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "invalid", "issue_code": "VERIFIED_PACKAGE_STATE_UNREADABLE"}
    if not isinstance(record, dict) or record.get("schema") != _VERIFIED_FS_PACKAGE_SCHEMA:
        return {"status": "invalid", "issue_code": "VERIFIED_PACKAGE_STATE_INVALID"}
    pkg_rel = record.get("package")
    if not isinstance(pkg_rel, str) or not pkg_rel:
        return {"status": "invalid", "issue_code": "VERIFIED_PACKAGE_PATH_MISSING"}
    pkg_path = (work_dir / pkg_rel).resolve()
    try:
        pkg_path.relative_to(work_dir.resolve())
    except ValueError:
        return {"status": "invalid", "issue_code": "VERIFIED_PACKAGE_OUTSIDE_WORKSPACE"}
    if not pkg_path.is_file():
        return {"status": "stale", "issue_code": "VERIFIED_PACKAGE_MISSING"}
    actual_sha = hashlib.sha256(pkg_path.read_bytes()).hexdigest()
    if actual_sha != record.get("sha256"):
        return {"status": "stale", "issue_code": "VERIFIED_PACKAGE_CHANGED"}
    attestation_path = work_dir / ".game-l10n" / "completion-attestation.json"
    current_att_hash = (
        hashlib.sha256(attestation_path.read_bytes()).hexdigest()
        if attestation_path.is_file()
        else ""
    )
    if not current_att_hash or record.get("completion_attestation_hash") != current_att_hash:
        return {"status": "stale", "issue_code": "COMPLETION_ATTESTATION_CHANGED"}
    return {
        "status": "valid",
        "kind": "filesystem_package",
        "package": pkg_rel,
        "sha256": actual_sha,
        "bytes": int(record.get("bytes") or 0),
        "files": int(record.get("files") or 0),
        "patch_id": str(record.get("patch_id") or ""),
        "release_id": str(record.get("release_id") or ""),
        "artifact_fingerprint": str(record.get("artifact_fingerprint") or ""),
    }


def cmd_verify_filesystem_package(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    package_path = _path_in_workspace(work_dir, args.package, must_exist=True)
    result = validate_filesystem_package(package_path)
    _record_verified_filesystem_package(work_dir, package_path, result)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_instance_release_gate(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    result = validate_instance_release(
        _path_in_workspace(work_dir, args.instance_root, must_exist=True),
        _path_in_workspace(work_dir, args.package, must_exist=True),
        user_confirmed_success=args.user_confirmed_success,
        user_approved_publication=args.user_approved_publication,
    )
    gate_path = work_dir / ".game-l10n" / "instance-release-gate.json"
    gate_path.parent.mkdir(parents=True, exist_ok=True)
    gate_path.write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({**result, "gate_path": str(gate_path)}, ensure_ascii=False))
    return 0


def cmd_inspect_installed_state(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    target = _source_path(work_dir, args.target, config)
    configured_roots = {Path(item).resolve() for item in config.get("game_roots", [])}
    if target not in configured_roots:
        raise ValueError(f"Target is not a configured game root: {target}")
    if not target.is_dir():
        raise ValueError(f"Target is not a directory: {target}")
    result = inspect_installed_state(target)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_approve_runtime(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    require_sdk_activation(work_dir, config)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    ttl_minutes = args.ttl_minutes
    if ttl_minutes is None:
        ttl_minutes = int(config.get("runtime", {}).get("approval_ttl_minutes", 30))
    approval_path, approval = create_runtime_approval(
        work_dir,
        action=args.action,
        artifact_path=_path_in_workspace(work_dir, args.artifact, must_exist=True),
        target_path=Path(args.target),
        executable_path=Path(args.executable) if args.executable else None,
        ttl_minutes=ttl_minutes,
        user_confirmed=args.user_confirmed,
        workflow_reuse=bool(args.workflow_reuse),
    )
    print(
        json.dumps(
            {
                "approval": str(approval_path),
                "action": approval["action"],
                "expires_at_utc": approval["expires_at_utc"],
                "artifact_sha256": approval["artifact"]["sha256"],
                "status": "recorded_not_executed",
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_grant_content_source(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    grant_path, grant = create_content_source_grant(
        work_dir,
        authority=args.authority,
        scope_id=args.scope_id,
        task_kinds=args.task_kind,
        routes=args.route,
        external_sources=args.external_source,
        user_confirmed=bool(args.user_confirmed),
        validation_contract=(
            _path_in_workspace(work_dir, args.validation_contract, must_exist=True)
            if args.validation_contract
            else None
        ),
    )
    print(
        json.dumps(
            {
                "grant": grant_path.relative_to(work_dir).as_posix(),
                "grant_id": grant["grant_id"],
                "authority": grant["authority"],
                "scope_id": grant["scope_id"],
                "status": "recorded_not_used",
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_approve_third_party(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    ttl_minutes = args.ttl_minutes
    if ttl_minutes is None:
        ttl_minutes = int(config.get("third_party", {}).get("approval_ttl_minutes", 30))
    approval_path, approval = create_third_party_approval(
        work_dir,
        action=args.action,
        name=args.name,
        publisher=args.publisher,
        source=args.source,
        version=args.version,
        digest=args.digest,
        license_name=args.license,
        purpose=args.purpose,
        data_scope=args.data_scope,
        ttl_minutes=ttl_minutes,
        risk_disclosed=args.risk_disclosed,
        user_confirmed=args.user_confirmed,
        workflow_reuse=bool(args.workflow_reuse),
    )
    print(
        json.dumps(
            {
                "approval": str(approval_path),
                "action": approval["action"],
                "name": approval["name"],
                "version": approval["version"],
                "digest": approval["digest"],
                "expires_at_utc": approval["expires_at_utc"],
                "status": "recorded_not_used",
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_consume_third_party_approval(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    approval = require_third_party_approval(
        work_dir,
        _path_in_workspace(work_dir, args.approval, must_exist=True),
        action=args.action,
        name=args.name,
        publisher=args.publisher,
        source=args.source,
        version=args.version,
        digest=args.digest,
        purpose=args.purpose,
        data_scope=args.data_scope,
        consume=True,
    )
    print(
        json.dumps(
            {
                "approval": args.approval,
                "action": approval["action"],
                "name": approval["name"],
                "status": "consumed_for_immediate_action",
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    issues: list[str] = []
    deferred_credentials: list[str] = []
    initial_routes = _initial_provider_routes(config)
    for provider in config.get("providers", []):
        if provider.get("model") == "CHANGE_ME":
            issues.append(f"provider {provider.get('name')}: model is still CHANGE_ME")
        env_name = provider.get("api_key_env")
        if env_name and not os.environ.get(env_name):
            message = (
                f"provider {provider.get('name')}: environment variable {env_name} "
                "is not set"
            )
            if provider.get("name") in initial_routes:
                issues.append(message)
            else:
                deferred_credentials.append(
                    message + "; required only when its fallback queue is non-empty"
                )
        if provider.get("type") == "command":
            executable = (provider.get("command") or [""])[0]
            if executable and not shutil.which(executable):
                issues.append(f"provider {provider.get('name')}: command not found: {executable}")
    policy = config.get("repository", {})
    print(
        json.dumps(
            {
                "ok": not issues,
                "issues": issues,
                "deferred_credentials": deferred_credentials,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if issues else 0


def cmd_review_policy(args: argparse.Namespace) -> int:
    from .review_policy import REVIEW_SETTING_FIELDS, configure_review_policy, review_policy_status
    work_dir = Path(args.workspace).resolve()
    settings = {key: getattr(args, key) for key in REVIEW_SETTING_FIELDS if getattr(args, key) is not None}
    model_call_limit = None
    if args.native_model_call_limit:
        model, separator, count = args.native_model_call_limit.rpartition("=")
        if not separator or not count.isascii() or not count.isdigit():
            raise ConfigurationError("E_REVIEW_CALL_POLICY_INVALID")
        model_call_limit = (model, int(count))
    if args.fallback_model is None and args.max_calls is None and not settings and model_call_limit is None:
        result = review_policy_status(load_config(work_dir), work_dir)
    else:
        result = configure_review_policy(
            work_dir, model=args.fallback_model, max_calls=args.max_calls, settings=settings,
            provider=args.fallback_provider, user_requested=args.user_requested,
            model_call_limit=model_call_limit,
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_omp_session(args: argparse.Namespace) -> int:
    return omp_session.run_session(args)




def cmd_prepare_historical_catalog_reconciliation(args: argparse.Namespace) -> int:
    from .historical_catalog import prepare_historical_catalog_reconciliation
    work = Path(args.workspace).resolve()
    report = json.loads((work / args.catalog_report).read_bytes())
    result = prepare_historical_catalog_reconciliation(
        work, work / args.binding, binding_sha256=args.binding_sha256,
        diagnostics=report["evidence_diagnostics"], destination=work / args.output)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_run_historical_catalog_reconciliation(args: argparse.Namespace) -> int:
    from .historical_catalog import run_historical_catalog_reconciliation
    work = Path(args.workspace).resolve()
    result = run_historical_catalog_reconciliation(
        work, work / args.request, request_sha256=args.request_sha256)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="game-l10n", description="Parr0t game localization agent framework")
    sub = parser.add_subparsers(dest="command", required=True)

    omp_entry = sub.add_parser("omp-session", help="Start the official request-bound OMP controller")
    omp_session.add_session_arguments(omp_entry)
    omp_entry.set_defaults(func=cmd_omp_session)

    bootstrap = sub.add_parser("omp-bootstrap", help="Check or, with consent, install the first-party OMP entry tools")
    omp_bootstrap.add_bootstrap_arguments(bootstrap)
    bootstrap.set_defaults(func=omp_bootstrap.run_bootstrap)

    init = sub.add_parser("init-workspace", help="Create a private workspace outside the SDK repository")
    init.add_argument("workspace")
    init.add_argument("--sdk-root")
    init.add_argument(
        "--game-root",
        action="append",
        default=[],
        help="Read-only source game folder; may be provided more than once",
    )
    init.add_argument("--git-choice", choices=["pending", "enabled", "disabled"], default="disabled")
    init.add_argument("--target-language", default="ko", help="Explicit target language for the initialized workspace")
    init.add_argument(
        "--user-confirmed-git-choice",
        action="store_true",
        help=(
            "Assert that the user explicitly chose the game workspace Git policy; "
            "this is unrelated to obtaining or activating an SDK"
        ),
    )
    init.add_argument(
        "--provider-preset",
        choices=PROVIDER_PRESETS,
        default=DEFAULT_PROVIDER_PRESET,
        help=(
            "Native workers without an implicit external fallback (default), explicit "
            "DeepSeek presets, or a manually configured provider chain"
        ),
    )
    init.set_defaults(func=cmd_init)

    policy = sub.add_parser("policy", help="Record explicit user Git/publish choices")
    policy.add_argument("--workspace", required=True)
    policy.add_argument("--git-choice", choices=["pending", "enabled", "disabled"])
    policy.add_argument(
        "--user-confirmed-git-choice",
        action="store_true",
        help="Assert that the user explicitly chose this game-workspace Git policy",
    )
    policy.add_argument("--publish-approved", choices=["yes", "no"])
    policy.add_argument(
        "--allow-incomplete-artifact",
        choices=["yes", "no"],
        help="Record explicit user authorization for local packaging with remaining unreviewed/source-preserved targets",
    )
    policy.add_argument(
        "--user-requested",
        action="store_true",
        help="Assert that the user explicitly requested this workspace policy update",
    )
    policy.set_defaults(func=cmd_policy)
    from .review_policy import REVIEW_SETTING_FIELDS
    review_policy = sub.add_parser("review-policy", help="Inspect or record the user's exact fallback-review model and call limit")
    review_policy.add_argument("--workspace", required=True)
    review_policy.add_argument("--fallback-model")
    review_policy.add_argument("--fallback-provider")
    review_policy.add_argument("--max-calls", type=int)
    review_policy.add_argument("--native-model-call-limit", metavar="EXACT_MODEL=COUNT",
                               help="Record a total judge and rewrite ceiling per target across routes using this model")
    review_policy.add_argument("--user-requested", action="store_true")
    for key in REVIEW_SETTING_FIELDS:
        review_policy.add_argument("--" + key.replace("_", "-"), type=int)
    review_policy.set_defaults(func=cmd_review_policy)



    image_policy = sub.add_parser(
        "image-localization-policy",
        help="Record an explicit user request to enable or disable the optional UI-image route",
    )
    image_policy.add_argument("--workspace", required=True)
    image_policy.add_argument("--mode", choices=["requested", "inspect", "disabled"], required=True)
    image_policy.add_argument(
        "--scope",
        default="player_visible_ui_text_assets",
        help="User-requested image-localization scope; ignored when disabled",
    )
    image_policy.add_argument(
        "--user-requested",
        action="store_true",
        required=True,
        help="Assert that the user explicitly requested this image-localization policy change",
    )
    image_policy.set_defaults(func=cmd_image_localization_policy)

    language_policy = sub.add_parser(
        "target-language-policy",
        help="Change the locked target language only after an explicit user request",
    )
    language_policy.add_argument("--workspace", required=True)
    language_policy.add_argument("--target-language", required=True)
    language_policy.add_argument(
        "--user-requested",
        action="store_true",
        required=True,
        help="Assert that the user explicitly requested this exact target language",
    )
    language_policy.set_defaults(func=cmd_target_language_policy)

    image_inventory = sub.add_parser(
        "verify-image-ui-inventory",
        help="Verify requested player-visible image text scope and bound assets",
    )
    image_inventory.add_argument("--workspace", required=True)
    image_report = image_inventory.add_mutually_exclusive_group(required=True)
    image_report.add_argument("--inventory")
    image_report.add_argument("--recover-snapshot-from", metavar="IMAGE_RELAY",
                              help="Revalidate an immutable full-scope input report from the exact inventory relay")
    image_inventory.add_argument(
        "--candidate-discovery",
        help="Core-generated workspace image/font candidate discovery JSON",
    )
    image_inventory.set_defaults(func=cmd_verify_image_ui_inventory)

    image_cohorts = sub.add_parser("collect-image-cohorts", help="Join sealed visual reports without re-inspecting their assets")
    image_cohorts.add_argument("--workspace", required=True)
    image_cohorts.add_argument("--base-relay", required=True, help="Canonical full candidate inventory relay")
    image_cohorts.add_argument("--relay", action="append", required=True, help="Exact sealed scoped relay; repeat for all cohorts")
    image_cohorts.set_defaults(func=cmd_collect_image_cohorts)

    image_candidates = sub.add_parser("recover-image-candidate-check", help="Salvage the exact validated image candidate check from a closed extractor relay")
    image_candidates.add_argument("--workspace", required=True)
    image_candidates.add_argument("--relay", required=True)
    image_candidates.set_defaults(func=cmd_recover_image_candidate_check)

    image_draft_status = sub.add_parser("image-cohort-draft-status", help="Read metadata-only PNG draft progress")
    image_draft_status.add_argument("--workspace", required=True)
    image_draft_status.add_argument("--relay", required=True)
    image_draft_status.set_defaults(func=cmd_image_draft_status)

    image_review_evidence = sub.add_parser("seal-image-review-evidence", help="Revalidate a closed visual review report")
    image_review_evidence.add_argument("--workspace", required=True)
    image_review_evidence.add_argument("--relay", required=True)
    image_review_evidence.set_defaults(func=cmd_seal_image_review_evidence)

    image_preview_status = sub.add_parser("image-preview-status", help="Read sheet and ordinal availability without opening images")
    image_preview_status.add_argument("--workspace", required=True)
    image_preview_status.add_argument("--index", required=True)
    image_preview_status.set_defaults(func=cmd_image_preview_status)

    image_original_status = sub.add_parser("image-original-scale-status", help="Read categorical renderer availability for one closed relay")
    image_original_status.add_argument("--workspace", required=True)
    image_original_status.add_argument("--relay", required=True)
    image_original_status.set_defaults(func=cmd_image_original_scale_status)

    vector_status = sub.add_parser("image-vector-preview-status", help="Read categorical SVG renderer availability for a closed relay")
    vector_status.add_argument("--workspace", required=True)
    vector_status.add_argument("--relay", required=True)
    vector_status.set_defaults(func=cmd_image_vector_preview_status)

    image_acceptance = sub.add_parser(
        "accept-unreviewed-images",
        help="Record explicit user acceptance for exact unreviewed UI-image assets",
    )
    image_acceptance.add_argument("--workspace", required=True)
    image_acceptance.add_argument(
        "--asset-id",
        action="append",
        required=True,
        help="Exact verified image asset ID; repeat for each accepted asset",
    )
    image_acceptance.add_argument(
        "--user-requested",
        action="store_true",
        required=True,
        help="Assert that the user explicitly accepted these exact unreviewed assets",
    )
    image_acceptance.set_defaults(func=cmd_accept_unreviewed_images)

    image_results = sub.add_parser(
        "verify-image-localization-results",
        help="Bind localized UI images to their verified scope and integrity evidence",
    )
    image_results.add_argument("--workspace", required=True)
    image_results.add_argument("--inventory", required=True)
    image_results.add_argument("--results", required=True)
    image_results.set_defaults(func=cmd_verify_image_localization_results)

    translate = sub.add_parser("translate", help="Translate and independently review segment data")
    translate.add_argument("--workspace", required=True)
    translate.add_argument("--input", required=True)
    translate.add_argument(
        "--context-input",
        help="Complete ordered source inventory used for context analysis; defaults to --input",
    )
    translate.add_argument(
        "--context-mode",
        choices=[mode.value for mode in ContextMode],
        help="Override project.context_mode for this run",
    )
    translate.add_argument("--output", required=True)
    translate.add_argument("--force", action="store_true")
    translate.add_argument("--force-context", action="store_true")
    translate.set_defaults(func=cmd_translate)

    review_existing = sub.add_parser(
        "review-existing",
        help="Triage every reused candidate and selectively strong-review it in current context",
    )
    review_existing.add_argument("--workspace", required=True)
    review_existing.add_argument("--input", required=True, help="Current ordered source targets")
    review_existing.add_argument("--existing", required=True, help="Prior result artifact")
    review_existing.add_argument(
        "--context-input",
        help="Verified complete ordered inventory; defaults to --input",
    )
    review_existing.add_argument(
        "--context-mode",
        choices=[mode.value for mode in ContextMode],
        help="Override project.context_mode for this run",
    )
    review_existing.add_argument("--output", required=True)
    review_existing.add_argument("--force-context", action="store_true")
    review_existing.set_defaults(func=cmd_review_existing)

    resume = sub.add_parser(
        "resume-failures",
        help="Continue authorized retryable failures without replaying successful targets",
    )
    resume.add_argument("--workspace", required=True)
    resume.add_argument("--input", required=True, help="Current ordered source targets")
    resume.add_argument(
        "--context-input",
        help="Verified complete ordered inventory; defaults to --input",
    )
    resume.add_argument(
        "--context-mode",
        choices=[mode.value for mode in ContextMode],
        help="Override project.context_mode for this run",
    )
    resume.add_argument("--output", required=True)
    resume.add_argument("--force-context", action="store_true")
    resume.set_defaults(func=cmd_resume_failures)

    correction = sub.add_parser(
        "apply-user-correction",
        help="Apply exact user-specified target wording without model calls or broad re-review",
    )
    correction.add_argument("--workspace", required=True)
    correction.add_argument("--input", required=True, help="Verified current source inventory")
    correction.add_argument(
        "--existing",
        help="Released full result artifact; omit to materialize candidates from the checkpoint",
    )
    correction.add_argument("--checkpoint", required=True, help="Matching release checkpoint")
    correction.add_argument("--request", required=True, help="Private exact-correction request JSON")
    correction.add_argument("--output", required=True, help="New corrected full result artifact")
    correction.add_argument(
        "--user-requested",
        action="store_true",
        required=True,
        help="Assert that the user explicitly supplied or approved the exact replacement wording",
    )
    correction.set_defaults(func=cmd_apply_user_correction)

    correction_ui = sub.add_parser(
        "correction-ui",
        help="Open a local, file-backed UI for bounded user and agent corrections",
    )
    correction_ui.add_argument("--workspace", required=True)
    correction_ui.add_argument("--input", required=True, help="Verified current source inventory")
    correction_ui.add_argument(
        "--existing",
        help="Released full result artifact; omit to use checkpoint candidates",
    )
    correction_ui.add_argument("--checkpoint", required=True, help="Matching release checkpoint")
    correction_ui.add_argument(
        "--state",
        default="translations/user-interpretation.sqlite3",
        help="Single private SQLite state file inside the workspace",
    )
    correction_ui.add_argument(
        "--request-output",
        default="translations/user-correction-request.json",
        help="New exact-correction request written after user approval",
    )
    correction_ui.add_argument(
        "--output",
        default="translations/user-corrected-results.jsonl",
        help="New corrected full result artifact",
    )
    correction_ui.add_argument(
        "--agent-task",
        default="translations/user-interpretation-task.json",
        help="Private batch manifest for bounded semantic-agent tasks",
    )
    correction_ui.add_argument(
        "--agent-task-size",
        type=int,
        default=32,
        help="Positive record bound per exported agent task; default: 32",
    )
    correction_ui.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback port; 0 selects an available port",
    )
    correction_ui.set_defaults(func=cmd_correction_ui)

    inventory = sub.add_parser(
        "verify-inventory",
        help="Cross-check two independently produced complete source inventories",
    )
    inventory.add_argument("--workspace", required=True)
    inventory.add_argument("--primary")
    inventory.add_argument("--independent")
    inventory.add_argument("--current-pair", action="store_true",
                           help="Revalidate the previously byte-bound pair; output metadata only")
    inventory.add_argument(
        "--accept-unresolved-display", action="store_true",
        help="Record explicit user authorization to deliver only the agreed targets of this incomplete pair",
    )
    inventory.set_defaults(func=cmd_verify_inventory)

    runtime_coverage = sub.add_parser(
        "record-runtime-coverage",
        help="Validate metadata-only runtime observations without launching the game",
    )
    runtime_coverage.add_argument("--workspace", required=True)
    runtime_coverage.add_argument("--report", required=True)
    runtime_coverage.set_defaults(func=cmd_record_runtime_coverage)

    context = sub.add_parser("analyze-context", help="Analyze complete source context before translation")
    context.add_argument("--workspace", required=True)
    context.add_argument("--input", required=True)
    context.add_argument(
        "--context-mode",
        choices=[mode.value for mode in ContextMode],
        help="Override project.context_mode for this run",
    )
    context.add_argument("--force", action="store_true")
    context.set_defaults(func=cmd_analyze_context)

    tool = sub.add_parser("run-tool", help="Run cached unpack/pack tooling")
    tool.add_argument("stage", choices=["unpack", "pack"])
    tool.add_argument("--workspace", required=True)
    tool.add_argument("--input", required=True)
    tool.add_argument("--output", required=True)
    tool.add_argument("--force", action="store_true")
    tool.set_defaults(func=cmd_run_tool)

    native_prepare = sub.add_parser(
        "prepare-native-pass",
        help="Create cached exclusive bound-segment task payloads for native workers",
    )
    native_prepare.add_argument("--workspace", required=True)
    native_prepare.add_argument("--input", required=True, help="Ordered source segment file")
    native_prepare.add_argument("--retain-approved-results", action="append", default=[],
                                help="Omit exact target/source matches in this immutable binding-backed approved baseline")
    native_output = native_prepare.add_mutually_exclusive_group(required=True)
    native_output.add_argument("--output", help="Private task directory")
    native_output.add_argument("--export-pending-input", metavar="NEW_JSON",
                               help="Export only unapproved signed review rows without preparing or dispatching tasks")
    native_output.add_argument(
        "--packing-only", action="store_true",
        help="Measure correction batch sizes without creating task artifacts or admitting dispatch",
    )
    native_output.add_argument(
        "--user-requested-additional-fallback-review", action="store_true",
        help="After explicit consent, allow one more call on the configured fallback for exactly this exhausted cohort",
    )
    native_output.add_argument(
        "--user-requested-additional-fallback-rewrite", action="store_true",
        help="After explicit consent, make one more call on the configured rewrite model for this exhausted cohort",
    )
    native_prepare.add_argument(
        "--pass-kind",
        choices=["translation", "triage", "strong_review", "review", "rewrite"],
        default="translation",
        help=(
            "Use triage or strong_review for exact review-grant scope; legacy "
            "review remains accepted only with --review-tier"
        ),
    )
    native_prepare.add_argument(
        "--native-provider",
        help="Bind a native pass to its configured native route and exact runtime model",
    )
    native_prepare.add_argument(
        "--route-attempt",
        type=int,
        help="Bind a native translation pass to its configured attempt ordinal",
    )
    native_prepare.add_argument(
        "--retry-state",
        help=(
            "Canonical native retry state whose exact pending input, route, "
            "attempt, and content-source policy are inherited"
        ),
    )
    native_prepare.add_argument(
        "--predecessor-receipt",
        help="Immutable Core receipt proving eligible failure-only continuation after an API block",
    )
    native_prepare.add_argument(
        "--review-tier",
        choices=["triage", "strong"],
        help=(
            "Bind native review to the configured triage or strong-review chain"
        ),
    )
    native_prepare.add_argument("--max-records", type=int)
    native_prepare.add_argument(
        "--min-records",
        type=int,
        help="Preferred minimum records per native task when bounds allow",
    )
    native_prepare.add_argument(
        "--max-material-tokens",
        type=int,
        help="Estimated private input-material cap per fresh native worker task",
    )
    native_prepare.add_argument(
        "--max-workers",
        type=int,
        help="Maximum direct root-to-worker dispatches active in one wave",
    )
    native_prepare.add_argument(
        "--max-elapsed-minutes",
        type=int,
        help="User-approved elapsed-time ceiling for a gated bulk pass",
    )
    native_prepare.add_argument(
        "--max-input-tokens",
        type=int,
        help="User-approved aggregate input-token ceiling for a gated bulk pass",
    )
    cost_group = native_prepare.add_mutually_exclusive_group()
    cost_group.add_argument(
        "--max-provider-cost-usd",
        type=float,
        help="User-approved provider-cost ceiling for a metered bulk pass",
    )
    cost_group.add_argument(
        "--provider-cost-unmetered",
        action="store_true",
        help="Declare that the selected route has no measurable provider charge",
    )
    native_prepare.add_argument(
        "--user-approved-budget",
        action="store_true",
        help="Assert that the user supplied the bound bulk time, token, and cost policy",
    )
    native_prepare.add_argument(
        "--max-root-model-calls-per-wave",
        type=int,
        help="User-specified root model-call ceiling for one native wave",
    )
    native_prepare.add_argument(
        "--max-root-model-calls-per-turn",
        type=int,
        help="User-specified root model-call ceiling for one Codex turn",
    )
    native_prepare.add_argument(
        "--max-root-input-tokens-per-turn",
        type=int,
        help="User-specified root input-token ceiling for one Codex turn",
    )
    native_prepare.add_argument(
        "--user-approved-control-turn-budget",
        action="store_true",
        help="Assert that the user explicitly requested the supplied control-turn limit",
    )
    native_prepare.add_argument(
        "--content-source-grant",
        help="Exact immutable external content-source grant for this new task namespace",
    )
    native_prepare.add_argument(
        "--content-source-scope",
        help="Exact scope ID bound by --content-source-grant",
    )
    native_prepare.set_defaults(func=cmd_prepare_native_pass)

    native_step = sub.add_parser(
        "native-pass-step",
        help="Advance one native pass using the deterministic core wave controller",
    )
    native_step.add_argument("--workspace", required=True)
    native_step.add_argument("--manifest", required=True)
    native_step.add_argument(
        "--results-dir",
        required=True,
        help="Private directory where workers write task-named results",
    )
    native_step.add_argument(
        "--usage-event-id",
        help="Stable unique ID for one aggregate provider-usage observation",
    )
    native_step.add_argument("--input-tokens", type=int, default=0)
    native_step.add_argument("--provider-cost-usd", type=float, default=0.0)
    native_step.add_argument("--resume-relay", action="store_true",
                             help="Assert the prior relay ended; recover its missing receipt or legacy launch binding after host repair; preserve results and attempt")
    native_step.add_argument("--closed-omp-relay-owner", metavar="OWNER",
                             help="With --resume-relay, release only never-started reservations owned by this observed-ended OMP translation relay")
    native_step.add_argument("--omp-handoff-width", type=int, metavar="COUNT",
                             help="Send at most COUNT unstarted OMP slots per sequential tool call in this relay")
    native_step.add_argument(
        "--confirm-rewrite-workers-stopped", action="store_true",
        help="With --resume-relay, confirm the interrupted OMP rewrite relay and all its workers stopped",
    )
    native_step.set_defaults(func=cmd_native_pass_step)

    native_resume = sub.add_parser(
        "native-resume-status",
        help="Locate existing native checkpoint commands without opening private task or result text",
    )
    native_resume.add_argument("--workspace", required=True)
    native_resume.add_argument("--manifest", help="Select one existing bound checkpoint by manifest path")
    native_resume.add_argument(
        "--failure-counts", action="store_true",
        help="With --manifest, report only categorical counts from imported translation waves",
    )
    native_resume.set_defaults(func=cmd_native_resume_status)

    operational = sub.add_parser("prepare-native-operational-successor",
                                 help="Prepare an approved successor for an exact sealed zero-start translation wave")
    operational.add_argument("--workspace", required=True)
    operational.add_argument("--dispatch", required=True)
    operational.set_defaults(func=cmd_prepare_native_operational_successor)

    output_repair = sub.add_parser("prepare-native-output-repair",
                                  help="Prepare smaller tasks for an imported wave's failed worker output only")
    output_repair.add_argument("--workspace", required=True)
    output_repair.add_argument("--manifest", required=True)
    output_repair.add_argument("--wave", required=True, type=int)
    output_repair.set_defaults(func=cmd_prepare_native_output_repair)

    refusal = sub.add_parser("prepare-native-refusal-successor",
                             help="Prepare only imported semantic refusals while other translation waves continue")
    refusal.add_argument("--workspace", required=True)
    refusal.add_argument("--manifest", required=True)
    refusal.add_argument("--wave", required=True, type=int)
    refusal.add_argument("--user-requested-translation-fallback", action="store_true",
                         help="Use the exact user-bound native translation fallback for this refusal cohort")
    refusal.set_defaults(func=cmd_prepare_native_refusal_successor)

    rebatch = sub.add_parser("rebatch-unstarted-native-translation",
                             help="Repack only an unadmitted translation suffix at the same route and attempt")
    rebatch.add_argument("--workspace", required=True)
    rebatch.add_argument("--manifest", required=True)
    rebatch.add_argument("--max-material-tokens", type=int, required=True)
    rebatch_scope = rebatch.add_mutually_exclusive_group()
    rebatch_scope.add_argument("--after-operational-successor", metavar="MANIFEST",
                         help="Skip a sealed zero-start wave only after its exact successor fully succeeded")
    rebatch_scope.add_argument("--retain-approved", metavar="RESULTS",
                               help="Keep verified reviewer approvals and supersede the unstarted original suffix")
    rebatch.set_defaults(func=cmd_rebatch_unstarted_native_translation)

    native_host = sub.add_parser("native-runtime", help="Bind or inspect the native host and exact worker models")
    native_host.add_argument("--workspace", required=True)
    native_host.add_argument("--host", help="codex, omp, neon, or an explicitly registered native API host")
    native_host.add_argument("--transport", choices=["collaboration", "native-host-api"])
    native_host.add_argument("--omp-isolation", choices=["prompt", "guarded"],
                             help="OMP collaboration separation; preserve existing mode, otherwise prompt unless a guard is active")
    native_host.add_argument("--model", action="append", help="Exact native-route=model-id override; repeatable")
    native_host.add_argument("--role-model", action="append", help="Exact role=model-id override; repeatable")
    native_host.add_argument("--retire-route", action="append",
                             help="Remove an explicitly withdrawn, unconfigured native route binding")
    native_host.add_argument("--user-requested-models", action="store_true",
                             help="Record role overrides explicitly selected in the initial user prompt")
    native_host.add_argument("--host-policy-fingerprint",
                             help="Bind changed, revalidated OMP operator policy identity; never grants a model")
    native_host.add_argument("--operational-policy", action="store_true",
                             help="Inspect validated host fallback authorization and configured translation order")
    native_host.set_defaults(func=cmd_native_runtime)

    native_match = sub.add_parser("native-model-match", help="Find an exact OMP selector or candidates requiring confirmation")
    native_match.add_argument("--workspace", required=True)
    from .model_policy import NATIVE_ROLE_FAMILIES
    model_request = native_match.add_mutually_exclusive_group(required=True)
    model_request.add_argument("--requested", help="Exact user model request; never replaced by a newer default")
    model_request.add_argument("--default-role", choices=sorted(NATIVE_ROLE_FAMILIES),
                               help="Resolve an unspecified role from approved compatible catalog versions; no fallback default")
    native_match.add_argument("--provider", help="Restrict results to this exact OMP provider")
    native_match.add_argument("--eligible-model", action="append", default=[],
                              help="Exact selector observed in effective operator grants; repeat to restrict candidates")
    native_match.set_defaults(func=cmd_native_model_match)

    register_host = sub.add_parser("configure-native-host", help="Register an existing native worker API service")
    register_host.add_argument("--workspace", required=True)
    register_host.add_argument("--host", required=True)
    register_host.add_argument("--endpoint")
    register_host.add_argument("--api-key-env")
    register_host.add_argument(
        "--protocol",
        choices=["native-host-api", "neon-opencodex-proxy"],
        default="native-host-api",
        help="Host API transport protocol; neon-opencodex-proxy uses localhost OpenCodex in-process",
    )
    register_host.add_argument("--max-workers", type=int, help="Explicit worker concurrency cap for the host profile")
    register_host.set_defaults(func=cmd_configure_native_host)

    probe_host = sub.add_parser("probe-native-host", help="Verify native API capabilities and optionally one synthetic worker")
    probe_host.add_argument("--workspace", required=True)
    probe_host.add_argument("--route", default="native-luna")
    probe_host.add_argument("--live", action="store_true")
    probe_host.set_defaults(func=cmd_probe_native_host)

    broker = sub.add_parser("run-native-broker", help="Execute a bound relay through the selected native API service")
    broker.add_argument("--workspace", required=True)
    broker.add_argument("--relay", required=True)
    broker.set_defaults(func=cmd_run_native_broker)

    neon_pass = sub.add_parser("run-neon-pass", help="Advance a native-host-api pass across waves deterministically")
    neon_pass.add_argument("--workspace", required=True)
    neon_pass.add_argument("--manifest", required=True)
    neon_pass.add_argument("--results-dir", required=True)
    neon_pass.add_argument("--max-waves", type=int, help="Optional limit on waves executed in this invocation")
    neon_pass.set_defaults(func=cmd_run_neon_pass)

    render_task_view = sub.add_parser(
        "render-native-task-view",
        help="Render a compact deduplicated task view for an isolated semantic worker (never call from root)",
    )
    render_task_view.add_argument("--workspace", required=True)
    render_task_view.add_argument("--manifest", required=True)
    render_task_view.add_argument("--task", required=True)
    render_task_view.add_argument("--output", help="Optional workspace path inside the task namespace for a text-free receipt")
    render_task_view.set_defaults(func=cmd_render_native_task_view)

    validate_task_result = sub.add_parser(
        "validate-native-task-result",
        help="Deterministically validate one native worker JSONL result and emit text-free status counts",
    )
    validate_task_result.add_argument("--workspace", required=True)
    validate_task_result.add_argument("--manifest", required=True)
    validate_task_result.add_argument("--task", required=True)
    validate_task_result.add_argument("--result", required=True)
    validate_task_result.set_defaults(func=cmd_validate_native_task_result)

    compile_guidance = sub.add_parser(
        "compile-terminology-guidance",
        help="Normalize fragment terminology rules, define slots, and audit review context readiness",
    )
    compile_guidance.add_argument("--workspace", required=True)
    compile_guidance.add_argument("--resolve-conflicts-via-sol", action="store_true")
    compile_guidance.add_argument("--extract-proper-nouns-via-sol", action="store_true")
    compile_guidance.add_argument("--promote-safe-glossary", action="store_true")
    compile_guidance.add_argument("--check-only", action="store_true")
    compile_guidance.set_defaults(func=cmd_compile_terminology_guidance)

    filter_rw = sub.add_parser(
        "filter-rewrite-queue",
        help="Screen unexecuted rewrite-input.jsonl queues via sol to suppress ungrounded rewrites",
    )
    filter_rw.add_argument("--workspace", required=True)
    filter_rw.add_argument("--input", action="append", required=True)
    filter_rw.add_argument("--max-concurrency", type=int, default=6)
    filter_rw.set_defaults(func=cmd_filter_rewrite_queue)

    dashboard = sub.add_parser(
        "render-progress-dashboard",
        help="Render the Antigravity SDK text-free HTML/Markdown progress dashboard and activity log",
    )
    dashboard.add_argument("--workspace", required=True)
    dashboard.add_argument("--html-out")
    dashboard.add_argument("--md-out")
    dashboard.add_argument("--state-out")
    dashboard.add_argument("--log-out")
    dashboard.add_argument("--state-url")
    dashboard.add_argument("--log-url")
    dashboard.add_argument("--api-url")
    dashboard.add_argument("--api-logs-url")
    dashboard.add_argument("--api-limits-url")
    dashboard.add_argument("--api-streams-url")
    dashboard.add_argument("--poll-ms", type=int, default=15000)
    dashboard.add_argument("--refresh-unique-cache", action="store_true")
    dashboard.add_argument("--approved-binding")
    dashboard.add_argument("--log-stage")
    dashboard.add_argument("--log-event")
    dashboard.add_argument("--log-status", default="info")
    dashboard.set_defaults(func=cmd_render_progress_dashboard)

    watch_dashboard = sub.add_parser(
        "watch-progress-dashboard",
        help="Silently update dedicated state JSON and JSONL log files in-place without rewriting HTML/MD artifacts",
    )
    watch_dashboard.add_argument("--workspace", required=True)
    watch_dashboard.add_argument("--state-out")
    watch_dashboard.add_argument("--log-out")
    watch_dashboard.add_argument("--html-out")
    watch_dashboard.add_argument("--md-out")
    watch_dashboard.add_argument("--interval-seconds", type=float, default=15.0)
    watch_dashboard.add_argument("--resume-refresh-seconds", type=float, default=60.0)
    watch_dashboard.add_argument("--max-ticks", type=int, default=0)
    watch_dashboard.add_argument("--serve-http", action="store_true")
    watch_dashboard.add_argument("--http-port", type=int, default=0)
    watch_dashboard.set_defaults(func=cmd_watch_progress_dashboard)

    native_launch = sub.add_parser("record-native-launch", help="Record relay preflight or actual worker spawn metadata")
    native_launch.add_argument("--workspace", required=True)
    native_launch.add_argument("--relay", required=True)
    native_launch.add_argument("--event", required=True, choices=[
        "capability-available", "capability-unavailable", "model-unavailable", "worker-started",
    ])
    native_launch.add_argument("--task")
    native_launch.add_argument("--worker-id")
    native_launch.add_argument("--model")
    native_launch.add_argument("--observed-model")
    native_launch.add_argument("--failure-code", choices=MODEL_FAILURE_CODES,
                               help="Observed execution-layer failure; not absence from a model advertisement")
    native_launch.set_defaults(func=cmd_record_native_launch)

    native_relay = sub.add_parser(
        "seal-native-wave-relay",
        help="Seal categorical completion for one exact isolated native wave relay",
    )
    native_relay.add_argument("--workspace", required=True)
    native_relay.add_argument("--dispatch", required=True)
    native_relay.add_argument(
        "--ended-task",
        action="append",
        help=(
            "Record a bound worker that ended without a result as an operational "
            "failure; never overwrite an existing result"
        ),
    )
    native_relay.add_argument(
        "--relay-ended",
        action="store_true",
        help=(
            "Seal every still-missing bound task as an operational failure after "
            "the isolated relay lifecycle has ended"
        ),
    )
    native_relay.set_defaults(func=cmd_seal_native_wave_relay)

    native_import = sub.add_parser(
        "import-native-shard",
        help="Import one exclusive native-agent result shard into the private workspace",
    )
    native_import.add_argument("--workspace", required=True)
    native_import.add_argument("--input", required=True)
    native_import.add_argument("--name", required=True)
    native_import.add_argument("--model", help="Exact model for a standalone shard without runtime binding")
    native_import.set_defaults(func=cmd_import_native_shard)

    native_wave_import = sub.add_parser(
        "import-native-wave",
        help="Validate and import every exclusive native result in one completed wave",
    )
    native_wave_import.add_argument("--workspace", required=True)
    native_wave_import.add_argument("--manifest", required=True)
    native_wave_import.add_argument(
        "--input-dir",
        required=True,
        help="Private directory containing result files named like the manifest task files",
    )
    native_wave_import.add_argument("--wave", required=True, type=int)
    native_wave_import.set_defaults(func=cmd_import_native_wave)

    native_merge = sub.add_parser(
        "merge-native-pass",
        help="Merge exclusive native-agent shards in stable source order",
    )
    native_merge.add_argument("--workspace", required=True)
    native_merge.add_argument("--input", required=True, help="Ordered source segment file")
    native_merge.add_argument("--output", required=True)
    native_merge.add_argument(
        "--manifest",
        help="Prepared task manifest; when provided, ignore unrelated or stale shard files",
    )
    native_merge.set_defaults(func=cmd_merge_native_pass)

    delivery = sub.add_parser("materialize-delivery-candidates")
    delivery.add_argument("--workspace", required=True)
    delivery.add_argument("--input", required=True)
    delivery.add_argument("--approved", required=True)
    delivery.add_argument("--pending", action="append", required=True)
    delivery.add_argument("--translation-failures", required=True)
    delivery.add_argument("--output", required=True)
    delivery.add_argument("--report")
    delivery.add_argument("--recovery-dir", help="Export only integrity rejections and the unchanged accepted pending candidates")
    delivery.add_argument("--include-unreviewed", action="store_true")
    delivery.add_argument("--finalize-for-pack", action="store_true", help="Attest the aligned native delivery for the offline pack tool")
    delivery.set_defaults(func=cmd_materialize_delivery_candidates)

    exchange_collect = sub.add_parser("collect-translation-exchange-candidates")
    exchange_collect.add_argument("--workspace", required=True)
    exchange_collect.add_argument("--input", required=True)
    exchange_collect.add_argument("--bundle", required=True)
    exchange_collect.add_argument("--review-output", required=True)
    exchange_collect.add_argument("--unresolved-output", required=True)
    exchange_collect.set_defaults(func=cmd_collect_translation_exchange_candidates)

    translation_collect = sub.add_parser("collect-native-translation-candidates")
    translation_collect.add_argument("--workspace", required=True)
    translation_collect.add_argument("--input", required=True)
    translation_binding = translation_collect.add_mutually_exclusive_group(required=True)
    translation_binding.add_argument("--manifest")
    translation_binding.add_argument("--retry-cohort", help="Immutable exported successful retry lineage")
    translation_binding.add_argument("--bound-history", action="store_true",
                                     help="Recover exact authored candidates before exporting proven no-evidence targets; requires frozen approvals and JSON outputs")
    translation_collect.add_argument("--output", required=True, help="New ordered review input")
    translation_collect.add_argument("--previous", action="append", default=[],
                                     help="Earlier review input from the same manifest; repeat to skip its targets")
    translation_collect.add_argument("--pending-output",
                                     help="Export unsuccessful or unstarted targets for a newly authorized model pass")
    translation_collect.add_argument("--verify-recovery-integrity", action="store_true",
                                     help="Require language and format integrity for a delivery recovery cohort")
    translation_collect.add_argument("--retain-completed-review", action="store_true",
                                     help="Omit source-matched targets already reviewed in the verified completion")
    translation_collect.add_argument("--retain-approved-results", action="append", default=[],
                                     help="Omit exact target/source matches in this immutable binding-backed approved baseline")
    translation_collect.set_defaults(func=cmd_collect_native_translation_candidates)

    triage_pool = sub.add_parser("pool-native-triage-candidates", help="Group sealed successes not yet weak-reviewed")
    triage_pool.add_argument("--workspace", required=True)
    triage_pool.add_argument("--input", required=True, help="Independently verified primary inventory")
    triage_pool.add_argument("--manifest", action="append", required=True, help="Terminal translation pass awaiting triage")
    triage_pool.add_argument("--approved", required=True, help="Current Core-collected locked approval snapshot")
    triage_pool.add_argument("--output", required=True)
    triage_pool.set_defaults(func=cmd_pool_native_triage_candidates)

    residual_pool = sub.add_parser("pool-residual-native-candidates", help="Reuse imported residual candidates across passes")
    residual_pool.add_argument("--workspace", required=True)
    residual_pool.add_argument("--relay", required=True, help="Sealed residual package audit")
    residual_pool.add_argument("--manifest", action="append", required=True)
    residual_pool.add_argument("--excluded", action="append", default=[], help="Earlier exact review input")
    residual_pool.add_argument("--output", required=True)
    residual_pool.set_defaults(func=_cmd_pool_residual_native_candidates)

    same_model = sub.add_parser("prepare-native-failed-triage-same-model", help="Prepare non-independent fallback for one failed triage wave")
    same_model.add_argument("--workspace", required=True)
    same_model.add_argument("--manifest", required=True, help="Root triage manifest")
    same_model.add_argument("--dispatch", required=True, help="Latest sealed and imported triage wave")
    same_model.add_argument("--user-requested", action="store_true")
    same_model.set_defaults(func=cmd_prepare_native_failed_triage_same_model)

    disposition = sub.add_parser("stage-native-same-model-disposition", help="Stage exact user-approved rows and Qwen corrections")
    disposition.add_argument("--workspace", required=True)
    disposition.add_argument("--input", required=True)
    disposition.add_argument("--manifest", required=True)
    disposition.add_argument("--base-relay", required=True)
    disposition.add_argument("--base-sha256", required=True)
    disposition.add_argument("--accept", required=True, type=int)
    disposition.add_argument("--rewrite", required=True, type=int)
    disposition.add_argument("--confirmation-records", type=int, default=0,
                             help="Accept only passing rows from this exact confirmation cohort")
    disposition.add_argument("--rewrite-only", action="store_true",
                             help="Stage only flagged corrections without accepting prior passing rows again")
    disposition.add_argument("--output", required=True)
    disposition.add_argument("--user-requested", action="store_true")
    disposition.set_defaults(func=cmd_stage_native_same_model_disposition)

    confirmation = sub.add_parser("prepare-native-same-model-confirmation",
                                  help="Prepare explicitly requested same-model checks of exact corrected candidates")
    confirmation.add_argument("--workspace", required=True)
    confirmation.add_argument("--input", required=True)
    confirmation.add_argument("--records", required=True, type=int)
    confirmation.add_argument("--denied-dispatch", help="Exact sealed zero-start strong-confirmation host denial")
    confirmation.add_argument("--user-requested", action="store_true")
    confirmation.set_defaults(func=cmd_prepare_native_same_model_confirmation)

    denied_fallback = sub.add_parser("prepare-native-host-denied-triage-fallback",
                                     help="Use the explicit advisory fallback for a sealed zero-start triage denial")
    denied_fallback.add_argument("--workspace", required=True)
    denied_fallback.add_argument("--input", required=True)
    denied_fallback.add_argument("--manifest", action="append", required=True)
    denied_fallback.add_argument("--approved", required=True)
    denied_fallback.add_argument("--denied-dispatch", required=True)
    denied_fallback.add_argument("--records", type=int, required=True)
    denied_fallback.add_argument("--user-requested", action="store_true")
    denied_fallback.set_defaults(func=cmd_prepare_native_host_denied_triage_fallback)

    native_review = sub.add_parser("collect-native-review")
    native_review.add_argument("--workspace", required=True)
    native_review.add_argument("--input", required=True)
    native_review.add_argument("--manifest", required=True)
    native_review.add_argument("--output", required=True)
    native_review.add_argument("--tier", choices=["triage", "strong"], required=True)
    native_review.add_argument("--user-requested-model-replan", action="store_true",
        help="After all workers end, retain historical dialogue approvals and rebind only pending dialogue to the current exact model")
    native_review.set_defaults(func=cmd_collect_native_review)

    held_confirmation = sub.add_parser("prepare-held-approval-confirmation",
        help="Prepare an explicitly selected ordinary legacy held cohort for fresh confirmation without changing old authority or call limits")
    held_confirmation.add_argument("--workspace", required=True)
    held_confirmation.add_argument("--input", required=True)
    held_confirmation.add_argument("--accepted", required=True)
    held_confirmation.add_argument("--records", type=int, required=True)
    held_confirmation.add_argument("--lineage-manifest", action="append", default=[])
    held_confirmation.add_argument("--user-requested", action="store_true")
    held_confirmation.set_defaults(func=cmd_prepare_held_approval_confirmation)

    packaged_draft_review = sub.add_parser("prepare-packaged-draft-review",
        help="Bind only user-accepted rows actually present in a verified local ZIP to the configured native fallback reviewer")
    packaged_draft_review.add_argument("--workspace", required=True)
    packaged_draft_review.add_argument("--base-relay", required=True)
    packaged_draft_review.add_argument("--base-sha256", required=True)
    packaged_draft_review.add_argument("--records", type=int)
    packaged_draft_review.add_argument("--max-calls", type=int)
    packaged_draft_review.add_argument("--dialogue-tone", action="store_true",
                                       help="Reopen previously reviewed dialogue and review exact duplicates together")
    packaged_draft_review.add_argument("--qualified-workset", action="append", default=[],
        help="Exact Core-exported current context for a new first review of unreviewed packaged drafts, or tone work")
    packaged_draft_review.add_argument("--current-context-selection", choices=("strict", "intersect-package"),
        default="strict", help="Validate the entire qualified workset, then select exact shipped unreviewed drafts; "
        "strict requires every qualified row to be in that package cohort")
    packaged_draft_review.add_argument("--tone-cohort")
    packaged_draft_review.add_argument("--accepted", action="append", default=[])
    packaged_draft_review.add_argument("--lineage-manifest", action="append", default=[],
                                       help="Exact immutable successor manifest for a historical omitted lineage locator")
    packaged_draft_review.add_argument("--output", required=True)
    packaged_draft_review.add_argument("--user-requested", action="store_true")
    packaged_draft_review.set_defaults(func=cmd_prepare_packaged_draft_review)

    native_rewrite = sub.add_parser("collect-native-rewrite")
    native_rewrite.add_argument("--workspace", required=True)
    native_rewrite.add_argument("--input", required=True)
    native_rewrite.add_argument("--manifest", required=True)
    native_rewrite.add_argument(
        "--awaiting-input",
        help="Collect only the ordered targets still awaiting results in an earlier collection",
    )
    native_rewrite.add_argument(
        "--user-requested-language-integrity-recovery", action="store_true",
        help="Collect a bound native retranslation of sealed language-integrity rejections, retaining review history",
    )
    native_rewrite.add_argument("--output", required=True)
    native_rewrite.set_defaults(func=cmd_collect_native_rewrite)

    reviewed_collect = sub.add_parser("collect-reviewed-candidates")
    reviewed_collect.add_argument("--workspace", required=True)
    reviewed_collect.add_argument("--input", required=True, help="Independently verified primary inventory")
    reviewed_inputs = reviewed_collect.add_argument_group("Reviewed candidate inputs")
    reviewed_inputs.add_argument("--results", action="append",
                                 help="Approved results; with --scan-collected-batches, retain exact frozen binding-backed approvals and append disjoint approvals")
    reviewed_inputs.add_argument("--scan-collected-batches", action="store_true",
                                 help="Seal a partial package input from locked batch approvals only")
    reviewed_inputs.add_argument("--scan-accepted-batches", action="store_true",
                                 help="Automatically discover and join sorted batches/**/accepted.json files for full-assurance inventories")
    reviewed_collect.add_argument("--include-current-safe-drafts", action="store_true",
                                  help="Bind integrity-verified, unreviewed drafts for a separate local snapshot")
    reviewed_collect.add_argument("--reuse-exact-context", action="store_true",
                                  help="Map unambiguous translations to matching display roles and dialogue context")
    reviewed_collect.add_argument("--retain-pack-relay", action="append",
                                  help="Preserve still-safe results actually shipped by this sealed package")
    reviewed_collect.add_argument("--emit-missing-workset",
                                  help="Emit only currently unmapped, writable display targets in source order")
    reviewed_collect.add_argument("--reopen-japanese-mixed", action="store_true",
                                  help="Requeue historical Korean approvals containing rendered Japanese kana")
    reviewed_collect.add_argument("--include-approved-results", action="append",
                                  help="Include additional v2-receipt-backed approved result files when scanning collected batches (requires --user-requested)")
    reviewed_collect.add_argument("--resolve-approved-conflicts-prefer-latest", action="store_true",
                                  help="Deterministically select the strongest/highest-generation verified v2 candidate when multiple approved batch candidates conflict (requires --user-requested)")
    reviewed_collect.add_argument("--propagate-approved-by-source", action="store_true",
                                  help="Propagate verified v2-approved translations to identical active display targets as user-accepted rows (requires --scan-collected-batches and --user-requested)")
    reviewed_collect.add_argument("--user-requested", action="store_true")
    reviewed_collect.add_argument("--output", required=True)
    reviewed_collect.set_defaults(func=cmd_collect_reviewed_candidates)

    review_queues = sub.add_parser(
        "resume-native-review-queues",
        help="Recover unapproved targets and group ready review work by its next exact route",
    )
    review_queues.add_argument("--workspace", required=True)
    review_queues.add_argument("--input", required=True, help="Independently verified primary inventory")
    review_queues.add_argument("--approved", required=True, help="Core-collected approved results")
    review_queues.add_argument("--queue", action="append", required=True)
    review_queues.add_argument("--output", required=True, help="New private continuation directory")
    review_queues.add_argument("--account-model", help="Partition audited queues by cumulative judge and rewrite calls to this exact native model")
    review_queues.add_argument("--user-requested-language-retranslation", action="store_true",
                               help="Separate exhausted language-risk rewrites for the exact configured translation fallback")
    review_queues.add_argument("--user-requested-repair-provider",
                               help="Authorize one scoped correction on this already-bound native route for exhausted language-risk rewrites")
    review_queues.add_argument("--user-requested-primary-replan", action="store_true",
                               help="Rebind only pending packaged candidates to the exact configured primary and fallback roles; preserve all prior calls")
    review_queues.add_argument("--refresh-private-findings", action="store_true",
                               help="Reconfirm only pending corrections missing candidate-bound concrete findings")
    review_queues.set_defaults(func=cmd_resume_native_review_queues)

    review_followup = sub.add_parser("process-native-review-followup")
    review_followup.add_argument("--workspace", required=True)
    review_followup.add_argument("--input", required=True)
    review_followup.add_argument("--output", required=True)
    review_followup.add_argument("--operation", choices=["judge", "rewrite"], required=True)
    review_followup.add_argument("--wave-size", type=int, default=8)
    review_followup.add_argument(
        "--budget-started-at-epoch", type=float, help="Only with a user-requested elapsed ceiling"
    )
    review_followup.add_argument(
        "--max-elapsed-minutes", type=float, help="Optional user-requested whole-job ceiling"
    )
    review_followup.set_defaults(func=cmd_process_native_review_followup)

    native_followup = sub.add_parser(
        "prepare-native-followup",
        help=(
            "Bind merged native translation results to fixed fallback exchanges and "
            "candidate review input"
        ),
    )
    native_followup.add_argument("--workspace", required=True)
    native_followup.add_argument(
        "--input", required=True, help="Original ordered source segment file"
    )
    native_followup.add_argument(
        "--primary-results", required=True, help="Complete manifest-bound native merge"
    )
    native_followup.add_argument(
        "--output", required=True, help="New or matching private follow-up directory"
    )
    native_followup.add_argument(
        "--exchange-prefix", required=True, help="Stable safe prefix for fallback bundles"
    )
    native_followup.add_argument(
        "--retry-state",
        help=(
            "Canonical retry-state.json or immutable Core cohort lineage.json receipt"
        ),
    )
    native_followup.add_argument("--exchange-max-records", type=int)
    native_followup.set_defaults(func=cmd_prepare_native_followup)

    native_retry_start = sub.add_parser(
        "start-native-translation-retries",
        help="Lock primary successes and begin configured failed-only native retries",
    )
    native_retry_start.add_argument("--workspace", required=True)
    native_retry_start.add_argument("--input", required=True)
    native_retry_start.add_argument("--results", required=True)
    native_retry_start.add_argument("--output", required=True)
    native_retry_start.add_argument(
        "--content-source-manifest",
        help=(
            "Prepared native translation manifest whose immutable content-source "
            "policy is preserved across retries"
        ),
    )
    native_retry_start.set_defaults(func=cmd_start_native_translation_retries)

    native_retry_advance = sub.add_parser(
        "advance-native-translation-retries",
        help="Import one bound native retry result and advance only its failed targets",
    )
    native_retry_advance.add_argument("--workspace", required=True)
    native_retry_advance.add_argument("--state", required=True)
    native_retry_advance.add_argument("--results", required=True)
    native_retry_advance.set_defaults(func=cmd_advance_native_translation_retries)

    native_retry_repair = sub.add_parser(
        "repair-native-translation-retries",
        help="Recover operationally unfinished native translation targets",
    )
    native_retry_repair.add_argument("--workspace", required=True)
    native_retry_repair.add_argument("--state-dir", required=True)
    native_retry_repair.add_argument("--retry-failed-output", action="store_true",
                                     help="Explicitly retry receipt-backed missing or rejected worker outputs")
    native_retry_repair.add_argument("--incomplete-output-max-records", type=int,
                                     help="Bind a smaller task size when explicitly retrying failed output")
    native_retry_repair.set_defaults(func=cmd_repair_native_translation_retries)

    native_retry_content = sub.add_parser(
        "revise-native-retry-content",
        help="Bind a versioned approved source grant to future unfinished retry work",
    )
    native_retry_content.add_argument("--workspace", required=True)
    native_retry_content.add_argument("--state-dir", required=True)
    native_retry_content.add_argument("--content-source-grant", required=True)
    native_retry_content.add_argument("--content-source-scope", required=True)
    native_retry_content.set_defaults(func=cmd_revise_native_retry_content)

    native_retry_cohort = sub.add_parser(
        "export-native-translation-retry-cohort",
        help="Freeze independently ready successes or genuinely exhausted native targets",
    )
    native_retry_cohort.add_argument("--workspace", required=True)
    native_retry_cohort.add_argument("--state-dir", required=True)
    native_retry_cohort.add_argument("--cohort", choices=["successful", "native_exhausted", "all"], required=True)
    native_retry_cohort.set_defaults(func=cmd_export_native_retry_cohort)

    native_followup_collect = sub.add_parser(
        "collect-native-followup",
        help=(
            "Collect sealed fallback candidates into native review input without "
            "reopening primary successes"
        ),
    )
    native_followup_collect.add_argument("--workspace", required=True)
    native_followup_collect.add_argument(
        "--input", required=True, help="Original ordered source segment file"
    )
    native_followup_collect.add_argument(
        "--followup", required=True, help="Prepared native follow-up directory"
    )
    native_followup_collect.add_argument(
        "--collect-chain", action="store_true",
        help="Collect verified predecessor/root successes even when there is only one native follow-up",
    )
    native_followup_collect.add_argument(
        "--successor-followup", action="append", default=[],
        help="Core-bound successor follow-up directory; repeat in route order to collect the full chain",
    )
    native_followup_collect.add_argument("--review-output", required=True)
    native_followup_collect.add_argument("--unresolved-output", required=True)
    native_followup_collect.set_defaults(func=cmd_collect_native_followup)

    exchange_prepare = sub.add_parser(
        "prepare-translation-exchange",
        help="Create the fixed private manual/fallback translation exchange bundle",
    )
    exchange_prepare.add_argument("--workspace", required=True)
    exchange_prepare.add_argument("--input", required=True, help="Ordered source segment file")
    exchange_prepare.add_argument("--output", required=True, help="New private exchange directory")
    exchange_prepare.add_argument("--exchange-id", required=True)
    exchange_prepare.add_argument("--mode", choices=["manual", "fallback"], required=True)
    exchange_prepare.add_argument(
        "--source-queue",
        choices=["primary_pending", "translation_fallback_pending"],
        required=True,
    )
    exchange_prepare.set_defaults(func=cmd_prepare_translation_exchange)

    exchange_seal = sub.add_parser(
        "seal-translation-exchange",
        help="Validate a fixed exchange and emit only its metadata-only receipt and control envelope",
    )
    exchange_seal.add_argument("--workspace", required=True)
    exchange_seal.add_argument("--bundle", required=True)
    exchange_seal.set_defaults(func=cmd_seal_translation_exchange)

    exchange_process = sub.add_parser(
        "process-translation-exchange",
        help=(
            "Run the locked Codex App translation-fallback adapter on one fixed "
            "exchange bundle"
        ),
    )
    exchange_process.add_argument("--workspace", required=True)
    exchange_process.add_argument("--bundle", required=True)
    exchange_process.add_argument(
        "--input-tokens-unlimited", action="store_true",
        help="User explicitly removed the input-token ceiling; preserve historical usage and enforce the original deadline",
    )
    exchange_process.add_argument(
        "--max-input-tokens",
        type=int,
        help="User-approved whole-job input-token ceiling",
    )
    exchange_process.add_argument(
        "--usage-baseline-input-tokens",
        type=int,
        help=(
            "Confirmed cumulative input tokens before the first fallback call; "
            "required only when the workspace fallback ledger does not exist"
        ),
    )
    exchange_process.add_argument(
        "--max-elapsed-minutes",
        type=int,
        help="User-approved whole-job elapsed-minute ceiling",
    )
    exchange_process.add_argument(
        "--budget-started-at-epoch",
        type=float,
        help="Original whole-job start time as a Unix timestamp",
    )
    exchange_process.add_argument(
        "--resolve-uncertain-input-tokens",
        type=int,
        help=(
            "Exact total input tokens for the single interrupted fallback event, "
            "only after user-authorized reconciliation"
        ),
    )
    exchange_process.add_argument(
        "--retry-failures",
        action="store_true",
        help="Continue eligible recorded failures within the original authorized scope",
    )
    exchange_process.set_defaults(func=cmd_process_translation_exchange)

    screen_review = sub.add_parser(
        "screen-review-policy",
        help="Record explicit permission for additional text screen review; does not change extraction eligibility",
    )
    screen_review.add_argument("--workspace", required=True)
    screen_review.add_argument("--mode", choices=["required", "skip"], required=True)
    screen_review.add_argument("--user-requested", action="store_true")
    screen_review.set_defaults(func=cmd_screen_review_policy)

    data_plane_prepare = sub.add_parser(
        "prepare-data-plane-task",
        help="Create one core-bound isolated discovery, inventory, or context relay task",
    )
    data_plane_prepare.add_argument("--workspace", required=True)
    data_plane_prepare.add_argument(
        "--worker-role", choices=sorted(DATA_PLANE_PROFILES), required=True
    )
    data_plane_prepare.add_argument(
        "--purpose", choices=sorted(_PURPOSE_ROLES.keys() - {"image_cohort_visual_review", "image_cohort_revision"}),
        default="",
        help="Bind an exact media, locale, extractor-preparation or local package task",
    )
    data_plane_prepare.add_argument(
        "--user-requested-partial-package", action="store_true",
        help="Record explicit approval to omit unverified targets from a separately labeled local package",
    )
    data_plane_prepare.add_argument("--reviewed-text-input", help="Exact Core-bound reviewed-only partial package input")
    data_plane_prepare.add_argument("--reviewed-pack-repair-from", metavar="ENDED_PACK_RELAY",
                                    help="Bind a failed reviewed-text pack to exact adapter repair")
    data_plane_prepare.add_argument(
        "--output",
        help="Private task directory; defaults under .game-l10n/data-plane",
    )
    data_plane_prepare.add_argument(
        "--discard-unverified-receipt", metavar="TASK_ID",
        help="Retire the exact incomplete reconciler receipt after Core verifies the stale relay was never admitted",
    )
    data_plane_prepare.add_argument(
        "--deterministic-inventory-worker", action="store_true",
        help="Bind the activated workspace inventory runner as the only prompt OMP worker command",
    )
    data_plane_prepare.add_argument(
        "--run-deterministic-inventory-in-relay", action="store_true",
        help="Invoke the already bound deterministic reconciler directly inside its isolated relay",
    )
    data_plane_prepare.add_argument(
        "--prepare-locale-adapter", action="store_true",
        help="Bind missing locale inventory and reversible apply tooling to a sealed applicable probe",
    )
    data_plane_prepare.add_argument(
        "--prepare-display-application", action="store_true",
        help="Verify the activated adapter can apply and reverse exact finalized display values",
    )
    data_plane_prepare.add_argument(
        "--verify-locale-display-coverage", action="store_true",
        help="Recheck catalog coverage after a user reports missing display text or dialogue",
    )
    data_plane_prepare.add_argument(
        "--prepare-display-inventory", action="store_true",
        help="Prepare exact independent full-display drivers after the user reports a scope omission",
    )
    data_plane_prepare.add_argument("--display-repair-family",
                                    help="Constrain residual repair to one family pending in both inventories")
    data_plane_prepare.add_argument(
        "--verify-prepared-display-drivers", action="store_true",
        help="Run only the existing activated display SDK checks in the bound relay, without a model worker",
    )
    data_plane_prepare.add_argument("--residual-context-seeds", action="store_true",
                                    help="Prepare one context seed per unrepresented residual string")
    data_plane_prepare.add_argument("--missing-dialogue-cohort-from", metavar="SEALED_AUDIT_RELAY")
    data_plane_prepare.add_argument("--retain-priority-context-workset", metavar="QUALIFIED_WORKSET")
    data_plane_prepare.add_argument("--context-recovery-wave", metavar="SEALED_NATIVE_WAVE",
                                    help="Use newer exact-model host admission to recover a zero-start context relay")
    data_plane_prepare.add_argument("--compact-failed-context-input", action="store_true",
                                    help="Repartition a sealed no-progress context task into smaller inputs")
    data_plane_prepare.add_argument("--user-requested-context-fallback", action="store_true",
                                    help="Use the exact user-bound fallback on the closed incomplete context cohort")
    data_plane_prepare.add_argument(
        "--context-agreed-work-cohort", action="store_true",
        help="Analyze agreed eligible rows while unrelated unresolved display bindings stay held; does not enable delivery",
    )
    data_plane_prepare.add_argument(
        "--context-reconcile-only", action="store_true",
        help="Report exact reusable and pending context coverage without preparing or dispatching workers",
    )
    data_plane_prepare.add_argument(
        "--content-source-grant",
        help="Exact immutable external content-source grant for this new task namespace",
    )
    data_plane_prepare.add_argument(
        "--content-source-scope",
        help="Exact scope ID bound by --content-source-grant",
    )
    data_plane_prepare.add_argument("--image-preview-index", help="Exact existing Windows contact-sheet index")
    data_plane_prepare.add_argument("--image-preview-sheet", type=int, action="append",
                                    help="Inspect one 1-based sheet without closing the full image scope")
    data_plane_prepare.add_argument("--image-preview-ordinal", type=int, action="append",
                                   help="Restrict selected sheets to these exact 1-based candidate ordinals")
    data_plane_prepare.add_argument("--image-draft-plan-from", help="Reuse an unchanged prior draft plan without retranslating")
    data_plane_prepare.add_argument("--image-draft-asset-ordinal", type=int, action="append",
                                   help="Replay only these exact verified assets from the unchanged draft plan")
    data_plane_prepare.add_argument("--image-review-from", help="Independently inspect an exact closed, pixel-checked PNG or WebP draft")
    data_plane_prepare.add_argument("--image-revision-from", help="Revise only the rejected assets of an exact visual review")
    data_plane_prepare.set_defaults(func=cmd_prepare_data_plane_task)
    media_seed = data_plane_prepare.add_mutually_exclusive_group()
    media_seed.add_argument("--inspection-asset", action="append", help="Exact approved local image/font inspection asset")
    media_seed.add_argument("--reuse-engine-media-assets-from", metavar="MEDIA_RELAY",
                            help="Reuse unchanged assets from an exact closed media binding relay")
    media_seed.add_argument("--refresh-engine-media-assets-from", metavar="MEDIA_RELAY",
                            help="Rebind current bytes of the exact prior sealed seed paths on the same SDK target")
    media_seed.add_argument("--image-candidate-ordinal", type=int, action="append",
                            help="Bind exact candidate assets from the verified snapshot even without a decoded preview")
    data_plane_prepare.add_argument("--offline-processing", help="Workspace JSON manifest of approved exact offline argv bindings")
    data_plane_prepare.add_argument("--sdk-request", help="Private typed request for an activated SDK operation")

    media_status = sub.add_parser("engine-media-bindings-status", help="Read sealed media binding metadata")
    media_status.add_argument("--workspace", required=True)
    media_status.add_argument("--relay", required=True)
    media_status.add_argument("--verify-fonts", action="store_true")
    media_status.add_argument("--verify-fonts-against-final-text", action="store_true",
                              help="Compare sealed font references with the finalized glyph set without changing bindings")
    media_status.set_defaults(func=cmd_engine_media_bindings_status)

    sdk_status = sub.add_parser("sdk-operation-status", help="Read sealed SDK categorical/count metadata")
    sdk_status.add_argument("--workspace", required=True)
    sdk_status.add_argument("--relay", required=True)
    sdk_status.set_defaults(func=cmd_sdk_operation_status)

    historical_prepare = sub.add_parser(
        "prepare-historical-catalog-reconciliation", help="Bind exact historical catalog diagnostics for isolated reconciliation")
    historical_prepare.add_argument("--workspace", required=True)
    historical_prepare.add_argument("--binding", required=True)
    historical_prepare.add_argument("--binding-sha256", required=True)
    historical_prepare.add_argument("--catalog-report", required=True)
    historical_prepare.add_argument("--output", required=True)
    historical_prepare.set_defaults(func=cmd_prepare_historical_catalog_reconciliation)
    historical_run = sub.add_parser(
        "run-historical-catalog-reconciliation", help="Run the bound Core reconciliation in an isolated process")
    historical_run.add_argument("--workspace", required=True)
    historical_run.add_argument("--request", required=True)
    historical_run.add_argument("--request-sha256", required=True)
    historical_run.set_defaults(func=cmd_run_historical_catalog_reconciliation)

    reviewed_pack_status = sub.add_parser("reviewed-text-package-status", help="Read only bound categorical pack metadata")
    reviewed_pack_status.add_argument("--workspace", required=True)
    reviewed_pack_status.add_argument("--relay", required=True)
    reviewed_pack_status.add_argument("--required-reviewed-results",
                                     help="Require these locked reviewed candidates in the current-snapshot ZIP")
    reviewed_pack_status.set_defaults(func=cmd_reviewed_text_package_status)

    extractor_check = sub.add_parser(
        "check-extractor-preparation", help="Run bound local format checks inside the isolated preparation worker",
    )
    extractor_check.add_argument("--workspace", required=True)
    extractor_check.add_argument("--relay", required=True)
    extractor_check.set_defaults(func=cmd_check_extractor_preparation)

    repair_scope = sub.add_parser(
        "sdk-repair-scope-status", help="Read only fixed scope gates/counts of an immutable ended SDK repair")
    repair_scope.add_argument("--workspace", required=True)
    repair_scope.add_argument("--relay", required=True)
    repair_scope.set_defaults(func=cmd_sdk_repair_scope_status)

    completed_repair = sub.add_parser(
        "recover-completed-sdk-repair-seal", help="Seal an already checked SDK repair with missing control delivery; never rerun checks")
    completed_repair.add_argument("--workspace", required=True)
    completed_repair.add_argument("--relay", required=True)
    completed_repair.set_defaults(func=cmd_recover_completed_sdk_repair_seal)

    repair_recovery = sub.add_parser(
        "prepare-sdk-repair-recovery-request", help="Bind an exact payload-free recovery request without replaying a repair")
    repair_recovery.add_argument("--workspace", required=True)
    repair_recovery.add_argument("--relay", required=True)
    repair_recovery.add_argument("--output", required=True)
    repair_recovery.set_defaults(func=cmd_prepare_sdk_repair_recovery_request)

    data_plane_failure = sub.add_parser(
        "record-data-plane-failure",
        help="Record an observed operational failure for the current started relay task",
    )
    data_plane_failure.add_argument("--workspace", required=True)
    data_plane_failure.add_argument("--relay", required=True)
    data_plane_failure.add_argument(
        "--failure-code",
        choices=["provider_operational_error", "execution_guard_denied"],
        required=True,
    )
    data_plane_failure.set_defaults(func=cmd_record_data_plane_failure)

    data_plane_event = sub.add_parser(
        "record-data-plane-relay-event",
        help="Record one categorical context-relay lifecycle event",
    )
    data_plane_event.add_argument("--workspace", required=True)
    data_plane_event.add_argument("--relay", required=True)
    data_plane_event.add_argument(
        "--event",
        choices=[
            "worker-started",
            "worker-ended",
            "finalizer-started",
            "finalizer-ended",
        ],
        required=True,
    )
    data_plane_event.add_argument(
        "--slot",
        type=int,
        help="Required numeric slot for worker events; omitted for finalizer events",
    )
    data_plane_event.set_defaults(func=cmd_record_data_plane_relay_event)

    context_claim = sub.add_parser(
        "claim-context-chunk",
        help="Atomically claim one core-bound context-analysis chunk",
    )
    context_claim.add_argument("--workspace", required=True)
    context_claim.add_argument("--task", required=True)
    context_claim.add_argument("--slot", type=int, required=True)
    context_claim.set_defaults(func=cmd_claim_context_chunk)

    context_commit = sub.add_parser(
        "commit-context-fragment",
        help="Validate and commit one exact context-analysis fragment",
    )
    context_commit.add_argument("--workspace", required=True)
    context_commit.add_argument("--task", required=True)
    context_commit.add_argument("--claim", required=True)
    context_commit.add_argument("--result", required=True)
    context_commit.set_defaults(func=cmd_commit_context_fragment)
    context_claim_status = sub.add_parser("context-claim-status", help="Report categorical context claim counts")
    context_claim_status.add_argument("--workspace", required=True)
    context_claim_status.add_argument("--relay", required=True)
    context_claim_status.set_defaults(func=_cmd_context_claim_status)
    context_workset = sub.add_parser("export-context-workset", help="Export targets qualified by committed context for native work")
    context_workset.add_argument("--workspace", required=True)
    context_workset.add_argument("--output", required=True)
    context_workset.add_argument("--previous", action="append", default=[])
    context_workset.add_argument("--retain-completed-review", action="store_true")
    context_workset.add_argument("--retain-approved-results", action="append", default=[],
                                 help="Omit exact target/source matches in this immutable binding-backed approved baseline")
    context_workset.add_argument("--missing-dialogue-cohort-from", metavar="SEALED_AUDIT_RELAY")
    context_workset.add_argument("--context-relay", metavar="BOUND_CONTEXT_RELAY",
                                 help="Export committed claims from this exact scoped context relay")
    context_workset.add_argument("--previous-native-pass", action="append", default=[],
                                 help="Omit exact imported translation successes from this bound manifest")
    context_workset_kind = context_workset.add_mutually_exclusive_group()
    context_workset_kind.add_argument("--deterministic-ui-only", action="store_true",
                                      help="Export only exact static UI rows already qualified by context preflight")
    context_workset_kind.add_argument("--include-committed-active", action="store_true",
                                      help="Include validated committed claims from admitted active slots")
    context_workset.set_defaults(func=cmd_export_context_workset)


    context_finalize = sub.add_parser(
        "finalize-context-fragments",
        help="Deterministically merge committed context-analysis fragments",
    )
    context_finalize.add_argument("--workspace", required=True)
    context_finalize.add_argument("--task", required=True)
    context_finalize.set_defaults(func=cmd_finalize_context_fragments)

    context_skip = sub.add_parser(
        "accept-incomplete-context", help="Use only committed fragments after explicit approval to skip pending analysis",
    )
    context_skip.add_argument("--workspace", required=True)
    context_skip.add_argument("--expected-missing", required=True, type=int)
    context_skip.add_argument("--user-requested", required=True, action="store_true")
    context_skip.set_defaults(func=cmd_accept_incomplete_context)

    data_plane_seal = sub.add_parser(
        "seal-data-plane-task",
        help="Validate one exact isolated discovery, inventory, or context task result",
    )
    data_plane_seal.add_argument("--workspace", required=True)
    data_plane_seal.add_argument("--relay", required=True)
    data_plane_seal.add_argument(
        "--worker-ended",
        action="store_true",
        help=(
            "Categorically seal a bound worker that ended without a valid result; "
            "never inspect or forward its response"
        ),
    )
    data_plane_seal.set_defaults(func=cmd_seal_data_plane_task)

    locale_inventory = sub.add_parser(
        "run-bound-locale-inventory", help="Execute and seal the isolated SDK locale inventory task",
    )
    locale_inventory.add_argument("--workspace", required=True)
    locale_inventory.add_argument("--relay", required=True)
    locale_inventory.set_defaults(func=cmd_run_bound_locale_inventory)

    control_validate = sub.add_parser(
        "validate-control-envelope",
        help="Validate and sanitize a data-plane worker result before the parent uses it",
    )
    control_validate.add_argument("--workspace", required=True)
    control_validate.add_argument("--input", required=True)
    control_validate.add_argument("--expected-role", choices=sorted(WORKER_ROLES))
    control_validate.add_argument(
        "--expected-stage",
        choices=sorted({stage for stages in ROLE_STAGES.values() for stage in stages}),
    )
    control_validate.set_defaults(func=cmd_validate_control_envelope)

    control_status = sub.add_parser(
        "control-plane-status",
        help="Report the text-free control-plane generation and rotation state",
    )
    control_status.add_argument("--workspace", required=True)
    control_status.set_defaults(func=cmd_control_plane_status)

    control_enter = sub.add_parser(
        "enter-control-plane",
        help="Establish the text-free parent entry gate before any game-content operation",
    )
    control_enter.add_argument("--workspace", required=True)
    control_enter.add_argument(
        "--contracts-read",
        action="store_true",
        required=True,
        help="Assert that every contract returned by status was read",
    )
    control_enter.add_argument(
        "--source-unopened",
        action="store_true",
        required=True,
        help="Assert that this parent has not listed, opened, searched, or classified game content",
    )
    control_enter.set_defaults(func=cmd_enter_control_plane)

    control_leak = sub.add_parser(
        "record-control-plane-leak",
        help="Quarantine a top-level agent after data-plane or semantic content crossed the boundary",
    )
    control_leak.add_argument("--workspace", required=True)
    control_leak.add_argument("--incident-code", choices=sorted(LEAK_INCIDENT_CODES), required=True)
    control_leak.set_defaults(func=cmd_record_control_plane_leak)

    control_resume = sub.add_parser(
        "resume-control-plane",
        help="Acknowledge a recorded incident from a fresh metadata-only control plane",
    )
    control_resume.add_argument("--workspace", required=True)
    control_resume.add_argument(
        "--fresh-session-confirmed",
        action="store_true",
        help="Assert this is a newly started metadata-only control plane",
    )
    control_resume.add_argument(
        "--handoff-receipt",
        default=CONTROL_HANDOFF_PATH,
        help="Canonical core-generated metadata receipt; arbitrary handoff files are rejected",
    )
    control_resume.add_argument("--contracts-read", action="store_true")
    control_resume.add_argument("--source-unopened", action="store_true")
    control_resume.set_defaults(func=cmd_resume_control_plane)

    control_accept = sub.add_parser(
        "accept-control-plane-exposure",
        help="Record explicit user acceptance of one incident without claiming a text-free session",
    )
    control_accept.add_argument("--workspace", required=True)
    control_accept.add_argument("--handoff-receipt", default=CONTROL_HANDOFF_PATH)
    control_accept.add_argument("--contracts-read", action="store_true")
    control_accept.add_argument(
        "--user-confirmed-exposure-acceptance",
        action="store_true",
        help="Assert the user explicitly accepted this incident and reduced isolation",
    )
    control_accept.set_defaults(func=cmd_accept_control_plane_exposure)

    user_request = sub.add_parser(
        "user-request", help="Bind or verify the immutable original text-free user request",
    )
    user_request.add_argument("--workspace", required=True)
    user_request.add_argument("--input", help="Original UTF-8 request staged inside the workspace, never a transcript")
    user_request.add_argument("--user-requested", action="store_true")
    user_request.add_argument("--text-free-confirmed", action="store_true")
    user_request.set_defaults(func=cmd_user_request)

    framework_status = sub.add_parser("framework-status", help="Report framework instruction lifecycle")
    framework_status.add_argument("--workspace", required=True)
    framework_status.set_defaults(func=cmd_framework_status)

    framework_mode = sub.add_parser(
        "framework-mode", help="Withdraw localization instructions for shutdown or private analysis",
    )
    framework_mode.add_argument("--workspace", required=True)
    framework_mode.add_argument("--mode", choices=["pause", "analysis", "shutdown", "localization"], required=True)
    framework_mode.add_argument("--user-requested", action="store_true")
    framework_mode.add_argument("--approval-stdin", action="store_true", help="Private host approval proof on stdin")
    framework_mode.add_argument(
        "--neon-root-session",
        help="Explicit non-OMP Neon top-level root session identifier for user-requested lifecycle changes",
    )
    framework_mode.add_argument("--log", action="append", default=[], help="Exact user-approved log file")
    framework_mode.add_argument("--omp-subagent", action="append", default=[],
                                help="Exact OMP child ID in the host-bound analysis approval")
    framework_mode.set_defaults(func=cmd_framework_mode)

    diagnostic_log = sub.add_parser(
        "diagnostic-log", help="Read one approved, integrity-checked log snapshot in analysis mode",
    )
    diagnostic_log.add_argument("--workspace", required=True)
    diagnostic_log.add_argument("--input", required=True, help="Approved snapshot path from framework-mode")
    diagnostic_log.set_defaults(func=cmd_diagnostic_log)

    sdk_inventory = sub.add_parser(
        "sdk-inventory",
        help="Refresh the read-only inventory of existing sdk-* branches",
    )
    sdk_inventory.add_argument("--workspace", required=True)
    sdk_inventory.add_argument(
        "--refresh-remote",
        action="store_true",
        help="Fetch only sdk-* tracking refs before inventorying them",
    )
    sdk_inventory.add_argument("--remote", default="origin")
    sdk_inventory.add_argument(
        "--runtime-root",
        help="Git checkout/worktree or extracted portable SDK snapshot to inventory",
    )
    sdk_inventory.add_argument(
        "--portable-branch",
        help="Authenticated sdk-* branch identity for a non-Git runtime root",
    )
    sdk_inventory.add_argument(
        "--portable-commit",
        help="Authenticated full commit ID for a non-Git runtime root",
    )
    sdk_inventory.set_defaults(func=cmd_sdk_inventory)

    sdk_evaluate = sub.add_parser(
        "sdk-evaluate",
        help="Record a compatibility evaluation for one inventoried SDK branch",
    )
    sdk_evaluate.add_argument("--workspace", required=True)
    sdk_evaluate.add_argument("--branch", required=True)
    sdk_evaluate.add_argument("--target-engine", required=True)
    sdk_evaluate.add_argument(
        "--target-version",
        required=True,
        help="Target SDK compatibility line used in sdk-<engine>-<version>",
    )
    sdk_evaluate.add_argument(
        "--result",
        choices=["compatible", "partial", "reference", "incompatible"],
        required=True,
    )
    sdk_evaluate.add_argument(
        "--reason",
        choices=[
            "public_contract_match",
            "reusable_with_extension",
            "reusable_for_new_identity",
            "engine_mismatch",
            "format_mismatch",
            "version_incompatible",
            "missing_required_capability",
            "uninspectable_contract",
        ],
        required=True,
    )
    sdk_evaluate.add_argument(
        "--evidence-path",
        action="append",
        default=[],
        help="Inspected path from the candidate's public_contract_paths; repeat when needed",
    )
    sdk_evaluate.set_defaults(func=cmd_sdk_evaluate)

    sdk_select = sub.add_parser(
        "sdk-select",
        help="Select reuse, extension, derived new identity, or a private new adapter after evaluation",
    )
    sdk_select.add_argument("--workspace", required=True)
    sdk_select.add_argument(
        "--mode", choices=["reuse", "extend", "derive-new", "private-new"], required=True
    )
    sdk_select.add_argument("--branch")
    sdk_select.add_argument("--target-engine", required=True)
    sdk_select.add_argument(
        "--target-version",
        required=True,
        help="Target SDK compatibility line used in sdk-<engine>-<version>",
    )
    sdk_select.set_defaults(func=cmd_sdk_select)

    sdk_activate = sub.add_parser(
        "sdk-activate",
        help="Bind the selected SDK decision to the implementation that will execute it",
    )
    sdk_activate.add_argument("--workspace", required=True)
    sdk_activate.add_argument(
        "--runtime-root",
        help="Explicit selected SDK checkout/worktree or extracted portable snapshot",
    )
    sdk_activate.add_argument(
        "--reference-checkout",
        help="Optional repository containing the selected derive-new reference commit; its HEAD is not executed",
    )
    sdk_activate.set_defaults(func=cmd_sdk_activate)

    status = sub.add_parser("status", help="Report the next safe action for a Codex orchestrator")
    status.add_argument("--workspace", required=True)
    status.add_argument("--native-manifest", help="Select an existing native checkpoint when several are pending")
    status.set_defaults(func=cmd_status)

    promote = sub.add_parser("promote-sdk", help="Prepare a game-data-free engine SDK profile")
    promote.add_argument("--workspace", required=True)
    promote.add_argument("--engine", required=True)
    promote.add_argument("--version", required=True)
    promote.add_argument("--user-confirmed-success", action="store_true", required=True)
    promote.set_defaults(func=cmd_promote)

    publish = sub.add_parser("publish-sdk", help="Create an approved sdk-<engine>-<version> branch")
    publish.add_argument("--workspace", required=True)
    publish.add_argument("--sdk-root", required=True)
    publish.add_argument("--profile", required=True)
    publish.add_argument("--commit", action="store_true")
    publish.add_argument("--push", action="store_true")
    publish.set_defaults(func=cmd_publish)

    promotion_scope = sub.add_parser(
        "verify-sdk-promotion",
        help="Check SDK path ownership before implementation or on a final commit",
    )
    promotion_scope.add_argument("--sdk-root", required=True)
    promotion_scope.add_argument("--branch", required=True)
    promotion_mode = promotion_scope.add_mutually_exclusive_group()
    promotion_mode.add_argument("--commit", help="Final promotion commit (default: HEAD)")
    promotion_mode.add_argument("--working-tree", action="store_true", help="Read-only preflight before implementation")
    promotion_scope.add_argument("--planned-path", action="append", default=[], help="Planned repository-relative file; repeatable, preflight only")
    promotion_scope.add_argument("--expected-main", help="Full base hash returned by the first preflight; reject drift")
    promotion_scope.set_defaults(func=cmd_verify_sdk_promotion)

    steam_package = sub.add_parser(
        "steam-package",
        help="Build a minimal Steam-aware install package from a private workspace payload",
    )
    steam_package.add_argument("--workspace", required=True)
    steam_package.add_argument("--payload", required=True, help="Patch payload directory inside the workspace")
    steam_package.add_argument("--spec", required=True, help="Steam package JSON spec inside the workspace")
    steam_package.add_argument("--output", required=True, help="New ZIP path inside the workspace")
    steam_package.set_defaults(func=cmd_steam_package)

    verify_steam = sub.add_parser(
        "verify-steam-package",
        help="Verify a Parr0t Steam package without installing it",
    )
    verify_steam.add_argument("--workspace", required=True)
    verify_steam.add_argument("--package", required=True)
    verify_steam.set_defaults(func=cmd_verify_steam_package)

    filesystem_package = sub.add_parser(
        "filesystem-package",
        help="Build a launcher-neutral package that asks for an explicit game folder",
    )
    filesystem_package.add_argument("--workspace", required=True)
    filesystem_package.add_argument("--payload", required=True)
    filesystem_package.add_argument("--spec", required=True)
    filesystem_package.add_argument("--output", required=True)
    filesystem_package.set_defaults(func=cmd_filesystem_package)

    verify_filesystem = sub.add_parser(
        "verify-filesystem-package",
        help="Verify a launcher-neutral Parr0t package without installing it",
    )
    verify_filesystem.add_argument("--workspace", required=True)
    verify_filesystem.add_argument("--package", required=True)
    verify_filesystem.set_defaults(func=cmd_verify_filesystem_package)

    instance_release = sub.add_parser(
        "instance-release-gate",
        help="Validate a committed per-game instance before any push, tag, release, or upload",
    )
    instance_release.add_argument("--workspace", required=True)
    instance_release.add_argument(
        "--instance-root", required=True, help="Committed instance repository inside the workspace"
    )
    instance_release.add_argument(
        "--package", required=True, help="Exact verified Release asset outside the instance repository"
    )
    instance_release.add_argument("--user-confirmed-success", action="store_true", required=True)
    instance_release.add_argument("--user-approved-publication", action="store_true", required=True)
    instance_release.set_defaults(func=cmd_instance_release_gate)

    inspect_installed = sub.add_parser(
        "inspect-installed-state",
        help="Classify a configured game root from Parr0t receipt hashes without changing it",
    )
    inspect_installed.add_argument("--workspace", required=True)
    inspect_installed.add_argument("--target", required=True, help="Exact configured game root")
    inspect_installed.set_defaults(func=cmd_inspect_installed_state)

    content_source_grant = sub.add_parser(
        "grant-content-source",
        help="Record an exact user or validation-session grant for external content sources",
    )
    content_source_grant.add_argument("--workspace", required=True)
    content_source_grant.add_argument(
        "--authority",
        choices=["explicit_user", "validation_session"],
        required=True,
    )
    content_source_grant.add_argument("--scope-id", required=True)
    content_source_grant.add_argument(
        "--task-kind",
        action="append",
        choices=[
            "translation",
            "rewrite",
            "triage",
            "strong_review",
            "dialogue_review",
            "terminology_review",
            "localization_context",
            "image_localization",
        ],
        required=True,
    )
    content_source_grant.add_argument("--route", action="append", required=True)
    content_source_grant.add_argument(
        "--external-source", action="append", required=True
    )
    content_source_grant.add_argument("--user-confirmed", action="store_true")
    content_source_grant.add_argument("--validation-contract")
    content_source_grant.set_defaults(func=cmd_grant_content_source)

    approve_runtime = sub.add_parser(
        "approve-runtime",
        help="Record one exact user-approved real install, update, remove, or launch action",
    )
    approve_runtime.add_argument("--workspace", required=True)
    approve_runtime.add_argument(
        "--action", choices=["install", "update", "remove", "launch"], required=True
    )
    approve_runtime.add_argument(
        "--artifact", required=True, help="Exact patch artifact inside the workspace"
    )
    approve_runtime.add_argument("--target", required=True, help="Exact configured game root")
    approve_runtime.add_argument(
        "--executable", help="Exact executable inside the game root; required only for launch"
    )
    approve_runtime.add_argument("--ttl-minutes", type=int)
    approve_runtime.add_argument("--workflow-reuse", action="store_true", help="Record explicit permission to reuse this exact bounded action")
    approve_runtime.add_argument(
        "--user-confirmed",
        action="store_true",
        required=True,
        help="Assert that the user explicitly requested this exact external action",
    )
    approve_runtime.set_defaults(func=cmd_approve_runtime)

    third_party_actions = [
        "download",
        "clone",
        "install",
        "execute",
        "vendor",
        "add-dependency",
        "add-submodule",
        "use-service",
        "send-data",
    ]
    approve_third_party = sub.add_parser(
        "approve-third-party",
        help="Record exact, risk-disclosed user consent for one third-party action",
    )
    approve_third_party.add_argument("--workspace", required=True)
    approve_third_party.add_argument("--action", choices=third_party_actions, required=True)
    approve_third_party.add_argument("--name", required=True)
    approve_third_party.add_argument("--publisher", required=True)
    approve_third_party.add_argument("--source", required=True)
    approve_third_party.add_argument("--version", required=True)
    approve_third_party.add_argument("--digest", required=True)
    approve_third_party.add_argument("--license", required=True)
    approve_third_party.add_argument("--purpose", required=True)
    approve_third_party.add_argument("--data-scope", required=True)
    approve_third_party.add_argument("--ttl-minutes", type=int)
    approve_third_party.add_argument("--workflow-reuse", action="store_true", help="Record explicit reusable consent for this exact purpose and data scope")
    approve_third_party.add_argument("--risk-disclosed", action="store_true", required=True)
    approve_third_party.add_argument("--user-confirmed", action="store_true", required=True)
    approve_third_party.set_defaults(func=cmd_approve_third_party)

    consume_third_party = sub.add_parser(
        "consume-third-party-approval",
        help="Consume one exact approval immediately before its third-party action",
    )
    consume_third_party.add_argument("--workspace", required=True)
    consume_third_party.add_argument("--approval", required=True)
    consume_third_party.add_argument("--action", choices=third_party_actions, required=True)
    consume_third_party.add_argument("--name", required=True)
    consume_third_party.add_argument("--publisher", required=True)
    consume_third_party.add_argument("--source", required=True)
    consume_third_party.add_argument("--version", required=True)
    consume_third_party.add_argument("--digest", required=True)
    consume_third_party.add_argument("--purpose")
    consume_third_party.add_argument("--data-scope")
    consume_third_party.set_defaults(func=cmd_consume_third_party_approval)

    doctor = sub.add_parser("doctor", help="Check workspace configuration without sending game data")
    doctor.add_argument("--workspace", required=True)
    doctor.set_defaults(func=cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        recovery_commands = {
            cmd_init,
            cmd_status,
            cmd_doctor,
            cmd_control_plane_status,
            cmd_enter_control_plane,
            cmd_record_control_plane_leak,
            cmd_resume_control_plane,
            cmd_accept_control_plane_exposure,
            cmd_framework_status,
            cmd_framework_mode,
            cmd_diagnostic_log,
            cmd_user_request,
            cmd_omp_session,
            cmd_policy,
            cmd_native_runtime,
            cmd_configure_native_host,
            cmd_review_policy,
            cmd_image_localization_policy,
            cmd_target_language_policy,
            cmd_grant_content_source,
            cmd_approve_third_party,
            cmd_consume_third_party_approval,
            cmd_approve_runtime,
        }
        if args.func not in recovery_commands:
            workspace = getattr(args, "workspace", None)
            if workspace is not None:
                require_control_plane_ready(Path(workspace).resolve())
                require_control_plane_entry(Path(workspace).resolve())
        return int(args.func(args))
    except ToolExecutionError:
        print("error: E_TOOL_EXECUTION_FAILED", file=sys.stderr)
        return 2
    except (GameL10nError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
