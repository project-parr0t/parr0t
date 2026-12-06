"""Prepare receipt-bound translation successors without reopening other targets."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from .control_plane import require_control_plane_ready
from .models import Segment
from .native_pass import (
    REPAIRABLE_WORKER_OUTPUT_ISSUES,
    _atomic_json,
    _atomic_jsonl,
    _bound_manifest_content_source_policy,
    _imported_native_waves,
    _load_task_manifest,
    _manifest_shard_path,
    _native_control_plan_fingerprint,
    _read_jsonl,
    _read_structurally_bound_result,
    _validate_manifest_task_file,
    _validate_manifest_rows,
    _validated_native_wave_relay_receipt,
    _wave_relay_dispatch_path,
    _wave_receipt_path,
    prepare_native_tasks,
)
from .native_runtime import (
    MODEL_FAILURE_CODES,
    _load_launch_evidence,
    _translation_suffix_checkpoint,
    _translation_suffix_checkpoint_path,
    _unstarted_launch_ledger,
    active_execution_environment_policy,
    native_launch_summary,
    require_native_workers_ended,
)
from .store import exclusive_file_lock, stable_hash, stable_hash_sequence


def _require_zero_start_admissions(work_dir: Path, dispatch: Path, contract: dict, issue: str) -> None:
    dispatch_digest = sha256(dispatch.read_bytes()).hexdigest()
    admissions = work_dir / ".game-l10n/native/omp-launch-admissions"
    for task in contract["tasks"]:
        key = sha256(f"{dispatch_digest}\0{task}".encode()).hexdigest()
        path = admissions / f"{key}.json"
        for evidence in ([path] if path.is_file() else []) + list(admissions.glob(f"{path.name}.failed-*")):
            record = json.loads(evidence.read_bytes())
            if (record.get("schema") != "parr0t.omp-native-admission.v1"
                    or record.get("relay_sha256") != dispatch_digest or record.get("task") != task
                    or record.get("state") != "failed" or record.get("worker_id") is not None):
                raise ValueError(issue)


def prepare_zero_start_translation_successor(
    work_dir: Path, dispatch: Path, route_plan: list[dict[str, Any]],
) -> dict[str, Any]:
    work_dir, dispatch = work_dir.resolve(), dispatch.resolve()
    dispatch.relative_to(work_dir)
    payload, contract, ledger = _load_launch_evidence(work_dir, dispatch)
    summary = native_launch_summary(work_dir, dispatch)
    failure = summary["model_failure_code"]
    if summary["issue_codes"] == ["E_NATIVE_DISPATCH_UNAVAILABLE"]:
        raise ValueError(
            "E_NATIVE_OPERATIONAL_CAPABILITY_REPAIR_REQUIRED: "
            "resume the ended relay after restoring its dispatch capability, not a model-route successor"
        )
    if (
        payload.get("pass_kind") != "translation"
        or contract.get("host") != "omp"
        or not contract.get("worker_dispatches")
        or ledger["workers"]
        or summary["legacy_unverified_results"]
        or summary["issue_codes"] != ["E_NATIVE_WORKER_MODEL_UNAVAILABLE"]
        or failure not in MODEL_FAILURE_CODES
    ):
        raise ValueError("E_NATIVE_OPERATIONAL_WAVE_NOT_ZERO_START")
    require_native_workers_ended(work_dir, dispatch)
    _require_zero_start_admissions(work_dir, dispatch, contract, "E_NATIVE_OPERATIONAL_WAVE_NOT_ZERO_START")
    manifest_path = (work_dir / payload["manifest"]).resolve()
    manifest_path.relative_to(work_dir)
    manifest = _load_task_manifest(work_dir, manifest_path)
    wave = payload["wave"]
    plan = _native_control_plan_fingerprint(manifest)
    original = manifest.get("route_binding")
    policy = _bound_manifest_content_source_policy(manifest)
    if (
        manifest["pass_kind"] != "translation" or not original or policy is None
        or payload["manifest_contract_fingerprint"] != manifest["contract_fingerprint"]
        or payload["plan_fingerprint"] != plan or payload["route_binding"] != original
        or _wave_relay_dispatch_path(work_dir, plan, wave).resolve() != dispatch
        or manifest.get("translation_predecessor") is not None
    ):
        raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")
    receipt = _validated_native_wave_relay_receipt(
        work_dir, plan, wave, manifest=manifest, allow_runtime_repair=True, launch_evidence=summary,
    )
    if receipt["issue_codes"] != summary["issue_codes"]:
        raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")

    environment = active_execution_environment_policy(work_dir)
    cause = "execution_guard_denied" if failure == "host_dispatch_denied" else "provider_operational_error"
    position = next((i for i, route in enumerate(route_plan)
                     if (route["provider"], route["model"]) == (original["provider"], original["model"])), None)
    if (environment is None or cause not in environment["fallback_on"]
            or position is None or position + 1 == len(route_plan)):
        raise ValueError("E_NATIVE_OPERATIONAL_SUCCESSOR_NOT_AUTHORIZED")
    next_route = route_plan[position + 1]
    successor = {"provider": next_route["provider"], "model": next_route["model"], "attempt": 1}
    if successor["model"] == original["model"]:
        raise ValueError("E_NATIVE_OPERATIONAL_SUCCESSOR_NOT_AUTHORIZED")

    picked = []
    tasks = [task for task in manifest["tasks"] if task["wave"] == wave]
    bindings = payload["task_bindings"]
    if not tasks or len(tasks) != len(bindings):
        raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")
    for task, binding in zip(tasks, bindings, strict=True):
        expected_ids = _validate_manifest_task_file(manifest_path, manifest, task)
        task_path = (manifest_path.parent / task["file"]).resolve()
        result_path = (work_dir / binding["result"]).resolve()
        result_path.relative_to(work_dir)
        if (binding["task"] != task_path.relative_to(work_dir).as_posix()
                or binding["records"] != task["records"] or result_path.exists()):
            raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")
        rows = _read_jsonl(task_path)
        if ([row["target_id"] for row in rows] != expected_ids
                or any(row["segment"]["id"] != row["target_id"] for row in rows)):
            raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")
        picked.extend((row["ordinal"], Segment(**row["segment"])) for row in rows)
    return {
        **_prepare_bound_successor(work_dir, manifest, picked, successor, policy,
                                  "operational-successors", receipt["receipt_fingerprint"]),
        "status": "ready", "failure_code": failure, "parent_wave": wave,
        "parent_receipt_fingerprint": receipt["receipt_fingerprint"],
        "semantic_attempts_consumed": 0, "previous_route": original,
    }


def _prepare_bound_successor(
    work_dir, manifest, picked, successor, policy, namespace, fingerprint, *, material=None, max_records=None,
):
    limits = manifest["execution_contract"]
    budget = limits["bulk_budget_gate"]
    if budget["active"] or limits["control_turn_budget_user_approved"]:
        raise ValueError("E_NATIVE_SUCCESSOR_BUDGET_REQUIRES_BOUND_RETRY_STATE")
    picked.sort(key=lambda item: item[0])
    if len({ordinal for ordinal, _ in picked}) != len(picked):
        raise ValueError("E_NATIVE_SUCCESSOR_BINDING_CHANGED")
    segments = [segment for _, segment in picked]
    root = work_dir / ".game-l10n/native" / namespace / fingerprint
    if root.resolve() != root:
        raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")
    root.mkdir(parents=True, exist_ok=True)
    source = root / "cohort.jsonl"
    if source.is_file():
        if stable_hash_sequence(_read_jsonl(source)) != stable_hash_sequence(asdict(row) for row in segments):
            raise ValueError("E_NATIVE_OPERATIONAL_WAVE_BINDING_CHANGED")
    else:
        _atomic_jsonl(source, (asdict(row) for row in segments))
    cap = manifest["max_records"] if max_records is None else max_records
    prepared = prepare_native_tasks(
        work_dir, source, segments, root / "tasks", pass_kind="translation",
        max_records=cap, min_records=min(manifest["min_records"], cap),
        max_workers=manifest["max_workers"], max_material_tokens=material or manifest["max_material_tokens"],
        provider_cost_unmetered=bool(budget["provider_cost_unmetered"]),
        route_binding=successor, language_binding=manifest["language_binding"],
        _content_source_policy=policy,
    )
    return {
        **prepared,
        "successor": successor, "input": source.relative_to(work_dir).as_posix(),
        "results_dir": (root / "results").relative_to(work_dir).as_posix(),
    }


def prepare_translation_refusal_successor(
    work_dir: Path, manifest_path: Path, wave: int, route_plan: list[dict[str, Any]],
) -> dict[str, Any]:
    """Export only semantic refusals from one checked imported wave."""
    work_dir, manifest_path = work_dir.resolve(), manifest_path.resolve()
    manifest_path.relative_to(work_dir)
    require_control_plane_ready(work_dir)
    manifest = _load_task_manifest(work_dir, manifest_path)
    original = manifest.get("route_binding")
    policy = _bound_manifest_content_source_policy(manifest)
    if (manifest["pass_kind"] != "translation" or not original or policy is None
            or manifest.get("translation_predecessor") is not None):
        raise ValueError("E_NATIVE_REFUSAL_WAVE_BINDING_CHANGED")
    tasks = [task for task in manifest["tasks"] if task["wave"] == wave]
    if not tasks or not _wave_receipt_path(work_dir, manifest, tasks, wave).is_file():
        raise ValueError("E_NATIVE_REFUSAL_WAVE_NOT_IMPORTED")
    imported, _ = _imported_native_waves(work_dir, manifest_path, manifest)
    if wave not in imported:
        raise ValueError("E_NATIVE_REFUSAL_WAVE_NOT_IMPORTED")
    receipt = _validated_native_wave_relay_receipt(
        work_dir, _native_control_plan_fingerprint(manifest), wave, manifest=manifest,
    )
    if receipt["issue_codes"]:
        raise ValueError("E_NATIVE_REFUSAL_WAVE_BINDING_CHANGED")
    picked = [
        (source["ordinal"], Segment(**source["segment"]))
        for _, source, row in _sealed_translation_rows(work_dir, manifest_path, manifest, tasks, receipt)
        if row["status"] == "refused"
    ]

    evidence = {"parent_wave": wave, "parent_receipt_fingerprint": receipt["receipt_fingerprint"],
                "previous_route": original, "refused_targets": len(picked)}
    if not picked:
        return {"status": "no_refusals", **evidence}
    position = next((i for i, route in enumerate(route_plan)
                     if (route["provider"], route["model"]) == (original["provider"], original["model"])), None)
    if position is None or not 1 <= original["attempt"] <= 1 + route_plan[position]["max_retries"]:
        raise ValueError("E_NATIVE_REFUSAL_WAVE_ROUTE_CHANGED")
    attempt = original["attempt"] + 1
    if attempt > 1 + route_plan[position]["max_retries"]:
        position += 1
        attempt = 1
    if position == len(route_plan):
        return {"status": "no_configured_successor", **evidence}
    route = route_plan[position]
    successor = {"provider": route["provider"], "model": route["model"], "attempt": attempt}
    return {
        **_prepare_bound_successor(work_dir, manifest, picked, successor, policy,
                                  "semantic-successors", receipt["receipt_fingerprint"]),
        "status": "ready", **evidence,
    }


def _sealed_translation_rows(work_dir, manifest_path, manifest, tasks, receipt):
    dispatch = (work_dir / receipt["dispatch"]).resolve()
    dispatch.relative_to(work_dir)
    result_bindings = {Path(row["task"]).name: row["result"]
                       for row in json.loads(dispatch.read_bytes())["task_bindings"]}
    bound_segments = {}
    for task in tasks:
        expected = _validate_manifest_task_file(manifest_path, manifest, task)
        result = _validate_manifest_rows(
            work_dir, manifest, _read_jsonl(_manifest_shard_path(work_dir, manifest, task)),
            bound_segments=bound_segments,
        )
        sealed_result = (work_dir / result_bindings[task["file"]]).resolve()
        sealed_result.relative_to(work_dir)
        if result != _validate_manifest_rows(work_dir, manifest, _read_jsonl(sealed_result),
                                             bound_segments=bound_segments):
            raise ValueError("E_NATIVE_SEALED_WAVE_BINDING_CHANGED")
        task_rows = _read_jsonl(manifest_path.parent / task["file"])
        if [row["target_id"] for row in result] != expected or len(task_rows) != len(result):
            raise ValueError("E_NATIVE_SEALED_WAVE_BINDING_CHANGED")
        for source, row in zip(task_rows, result, strict=True):
            if source["target_id"] != row["target_id"] or source["segment"]["id"] != row["target_id"]:
                raise ValueError("E_NATIVE_SEALED_WAVE_BINDING_CHANGED")
            yield task["records"], source, row


def prepare_translation_output_repair(
    work_dir: Path, manifest_path: Path, wave: int, route_plan: list[dict[str, Any]],
) -> dict[str, Any]:
    """Recover a sealed wave's missing or invalid output without replaying valid rows."""
    work_dir, manifest_path = work_dir.resolve(), manifest_path.resolve()
    relative = manifest_path.relative_to(work_dir)
    require_control_plane_ready(work_dir)
    manifest = _load_task_manifest(work_dir, manifest_path)
    original = manifest.get("route_binding")
    policy = _bound_manifest_content_source_policy(manifest)
    if (manifest["pass_kind"] != "translation" or not original or policy is None
            or manifest.get("translation_predecessor") is not None
            or manifest.get("execution_namespace") != relative.parent.as_posix()):
        raise ValueError("E_NATIVE_OUTPUT_REPAIR_BINDING_CHANGED")
    if not any(
        (route["provider"], route["model"]) == (original["provider"], original["model"])
        and 1 <= original["attempt"] <= 1 + route["max_retries"] for route in route_plan
    ):
        raise ValueError("E_NATIVE_OUTPUT_REPAIR_ROUTE_CHANGED")
    tasks = [task for task in manifest["tasks"] if task["wave"] == wave]
    if not tasks or not _wave_receipt_path(work_dir, manifest, tasks, wave).is_file():
        raise ValueError("E_NATIVE_OUTPUT_REPAIR_WAVE_NOT_IMPORTED")
    imported, _ = _imported_native_waves(work_dir, manifest_path, manifest)
    if wave not in imported:
        raise ValueError("E_NATIVE_OUTPUT_REPAIR_WAVE_NOT_IMPORTED")
    receipt = _validated_native_wave_relay_receipt(
        work_dir, _native_control_plan_fingerprint(manifest), wave, manifest=manifest,
    )
    if receipt["issue_codes"]:
        raise ValueError("E_NATIVE_OUTPUT_REPAIR_BINDING_CHANGED")
    picked = []
    largest_failed_task = 0
    for task_records, source, row in _sealed_translation_rows(work_dir, manifest_path, manifest, tasks, receipt):
        if (row["status"] == "error" and row["provider"] == "native-control"
                and len(row.get("issues", [])) == 1 and row["issues"][0] in REPAIRABLE_WORKER_OUTPUT_ISSUES):
            picked.append((source["ordinal"], Segment(**source["segment"])))
            largest_failed_task = max(largest_failed_task, task_records)
    evidence = {
        "parent_wave": wave, "parent_receipt_fingerprint": receipt["receipt_fingerprint"],
        "previous_route": original, "failed_targets": len(picked), "semantic_attempts_consumed": 0,
    }
    if not picked:
        return {"status": "no_output_failures", **evidence}
    namespace = "worker-output-repairs"
    if relative.parts[:3] == (".game-l10n", "native", namespace) and largest_failed_task == 1:
        return {"status": "held_at_single_record", **evidence}
    cap = max(1, largest_failed_task // 2)
    return {
        **_prepare_bound_successor(work_dir, manifest, picked, original, policy, namespace,
                                  receipt["receipt_fingerprint"], max_records=cap),
        "status": "ready", **evidence,
    }


def prepare_unstarted_translation_rebatch(
    work_dir, manifest_path, route_plan, material, *, after_operational_successor: Path | None = None,
    retain_approved: Path | None = None,
):
    """Repack only never-admitted waves after the validated completed prefix."""
    if retain_approved is not None and after_operational_successor is not None:
        raise ValueError("E_NATIVE_REBATCH_BINDING")
    lock = (exclusive_file_lock(work_dir / ".game-l10n/native/launch.lock",
                                issue_code="E_NATIVE_LAUNCH_BUSY", blocking=True)
            if retain_approved is not None else nullcontext())
    with lock:
        return _prepare_unstarted_translation_rebatch(
            work_dir, manifest_path, route_plan, material, after_operational_successor, retain_approved,
        )


def _prepare_unstarted_translation_rebatch(
    work_dir, manifest_path, route_plan, material, after_operational_successor, retain_approved,
):
    work_dir, manifest_path = work_dir.resolve(), manifest_path.resolve()
    manifest_path.relative_to(work_dir)
    require_control_plane_ready(work_dir)
    manifest = _load_task_manifest(work_dir, manifest_path)
    route = manifest.get("route_binding")
    policy = _bound_manifest_content_source_policy(manifest)
    if (manifest["pass_kind"] != "translation" or not route or policy is None or material <= 0
            or manifest.get("translation_predecessor") is not None
            or not any((item["provider"], item["model"]) == (route["provider"], route["model"])
                       and 1 <= route["attempt"] <= 1 + item["max_retries"] for item in route_plan)):
        raise ValueError("E_NATIVE_REBATCH_BINDING")
    imported, _ = _imported_native_waves(work_dir, manifest_path, manifest)
    prefix = max(imported, default=0)
    if (set(imported) != set(range(1, prefix + 1))
            or (not prefix and after_operational_successor is None and retain_approved is None)):
        raise ValueError("E_NATIVE_REBATCH_REQUIRES_IMPORTED_PREFIX")
    plan = _native_control_plan_fingerprint(manifest)
    approved_path = retain_approved.resolve().relative_to(work_dir).as_posix() if retain_approved else None
    checkpoint = _translation_suffix_checkpoint(work_dir, plan)
    if checkpoint is not None:
        if approved_path is None or (approved_path, material) != (checkpoint.get("approved"), checkpoint.get("material")):
            raise ValueError("E_NATIVE_TRANSLATION_SUFFIX_REBATCHED: continue the bound successor")
        result = checkpoint["result"]
        if result["status"] == "ready":
            successor_manifest = (work_dir / result["manifest"]).resolve()
            successor_manifest.relative_to(work_dir)
            successor = _load_task_manifest(work_dir, successor_manifest)
            if successor["route_binding"] != route or successor["records"] != result["unstarted_targets"]:
                raise ValueError("E_NATIVE_TRANSLATION_SUFFIX_CHECKPOINT_INVALID")
        return result
    boundary = prefix
    recovery_fingerprint = ""
    if after_operational_successor is not None:
        from .native_followup import _bound_translation_segments, _merged_native_translation_successes

        recovered_manifest = after_operational_successor.resolve()
        recovered_manifest.relative_to(work_dir)
        denied_dispatch = _wave_relay_dispatch_path(work_dir, plan, prefix + 1)
        expected = prepare_zero_start_translation_successor(work_dir, denied_dispatch, route_plan)
        if recovered_manifest != Path(expected["manifest"]).resolve():
            raise ValueError("E_NATIVE_REBATCH_OPERATIONAL_SUCCESSOR_BINDING")
        recovered = _load_task_manifest(work_dir, recovered_manifest)
        segments = _bound_translation_segments(work_dir, recovered_manifest, recovered)
        successes, summary = _merged_native_translation_successes(work_dir, segments, recovered_manifest, recovered)
        if not summary["complete"] or len(successes) != expected["records"]:
            raise ValueError("E_NATIVE_REBATCH_OPERATIONAL_SUCCESSOR_INCOMPLETE")
        boundary = expected["parent_wave"]
        recovery_fingerprint = expected["parent_receipt_fingerprint"]
    future = [task for task in manifest["tasks"] if task["wave"] > boundary]
    for wave in sorted({task["wave"] for task in future}):
        dispatch = _wave_relay_dispatch_path(work_dir, plan, wave)
        if dispatch.is_file():
            payload, contract, ledger = _load_launch_evidence(work_dir, dispatch)
            bound_segments = {}
            existing_results = 0
            valid_results = 0
            for binding in payload["task_bindings"]:
                result = work_dir / binding["result"]
                if result.is_file():
                    existing_results += 1
                    if _read_structurally_bound_result(
                        work_dir / binding["task"], result,
                        validate_rows=lambda rows: _validate_manifest_rows(
                            work_dir, manifest, rows, bound_segments=bound_segments,
                        ),
                    ) is not None:
                        valid_results += 1
            if existing_results:
                # Collection owns both successful output and deterministic output repair.
                # Neither may be replayed merely because launch telemetry is absent.
                return {
                    "status": "existing_results", "action": "collect_existing_wave_results",
                    "wave": wave, "dispatch": dispatch.relative_to(work_dir).as_posix(),
                    "manifest": manifest_path.relative_to(work_dir).as_posix(),
                    "existing_results": existing_results, "valid_results": valid_results,
                }
            summary = native_launch_summary(work_dir, dispatch)
            if summary["started_workers"] or summary["legacy_unverified_results"]:
                raise ValueError("E_NATIVE_REBATCH_WAVE_ALREADY_OBSERVED")
            if ledger["workers"]:
                raise ValueError("E_NATIVE_REBATCH_WAVE_ALREADY_OBSERVED")
            if summary["launch_observed"] is not False and summary["issue_codes"]:
                if retain_approved is None or summary["issue_codes"] != ["E_NATIVE_DISPATCH_UNAVAILABLE"]:
                    raise ValueError("E_NATIVE_REBATCH_WAVE_ALREADY_OBSERVED")
                _unstarted_launch_ledger(work_dir, dispatch, payload)
                _validated_native_wave_relay_receipt(
                    work_dir, plan, wave, manifest=manifest, launch_evidence=summary,
                )
            require_native_workers_ended(work_dir, dispatch, require_terminal_evidence=True)
            _require_zero_start_admissions(work_dir, dispatch, contract,
                                           "E_NATIVE_REBATCH_WAVE_ALREADY_OBSERVED")
    retained = {}
    if retain_approved is not None:
        from .native_followup import _locked_native_review_sources

        retained = _locked_native_review_sources(work_dir, work_dir / approved_path)
    retained_count = 0
    picked = []
    for task in future:
        if _manifest_shard_path(work_dir, manifest, task).exists():
            raise ValueError("E_NATIVE_REBATCH_WAVE_ALREADY_OBSERVED")
        expected = _validate_manifest_task_file(manifest_path, manifest, task)
        rows = _read_jsonl(manifest_path.parent / task["file"])
        if ([item["target_id"] for item in rows] != expected
                or any(item["target_id"] != item["segment"]["id"] for item in rows)):
            raise ValueError("E_NATIVE_REBATCH_BINDING")
        for item in rows:
            if item["target_id"] in retained and retained[item["target_id"]] == item["segment"]["source"]:
                retained_count += 1
            else:
                picked.append((item["ordinal"], Segment(**item["segment"])))
    if not picked and not retained_count:
        return {"status": "no_unstarted_targets"}
    fingerprint = sha256(f"{plan}\0{prefix}\0{material}".encode()).hexdigest()
    if recovery_fingerprint:
        fingerprint = sha256(f"{fingerprint}\0{recovery_fingerprint}".encode()).hexdigest()
    if approved_path is not None:
        fingerprint = sha256(f"{fingerprint}\0{stable_hash_sequence(ordinal for ordinal, _ in picked)}".encode()).hexdigest()
    if not picked:
        prepared = {"status": "no_unstarted_targets", "unstarted_targets": 0}
    else:
        prepared = {
            **_prepare_bound_successor(work_dir, manifest, picked, route, policy,
                                      "unstarted-successors", fingerprint, material=material),
            "status": "ready", "imported_prefix": prefix, "unstarted_targets": len(picked),
            **({"operational_wave_completed": boundary} if recovery_fingerprint else {}),
        }
    if approved_path is not None:
        prepared["retained_approved"] = retained_count
        checkpoint = {
            "schema": "parr0t.translation-suffix-checkpoint.v1", "parent_plan": plan,
            "after_wave": boundary, "approved": approved_path, "material": material, "result": prepared,
        }
        _atomic_json(_translation_suffix_checkpoint_path(work_dir, plan), {
            **checkpoint, "fingerprint": stable_hash(checkpoint),
        })
    return prepared
