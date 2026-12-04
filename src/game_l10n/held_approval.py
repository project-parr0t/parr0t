"""Explicit, bounded fresh confirmation of preserved ordinary legacy candidates."""
from dataclasses import asdict, replace
import hashlib
import json

from .control_plane import require_control_plane_ready
from .formats import read_segments, read_translation_results
from .native_followup import CANDIDATE_METADATA_KEY, _atomic_json
from .native_review import (
    REVIEW_STATE_KEY, _HELD_APPROVAL_CONFIRMATION, _PACKAGED_DRAFT_REVIEW,
    _SAME_MODEL_FALLBACK, _approval_context, _bound_result, _dialogue_tone_history,
    _historical_review_approval_input, _historical_review_approval_current_input,
    _issue_review_queue, _pending_segment,
    _review_approval_path, _review_approval_state, partition_native_review_routes,
)
from .native_runtime import native_runtime
from .review_selection import target_language_review_reasons
from .store import exclusive_file_lock, stable_hash
from .validators import validate_integrity


def prepare_held_approval_confirmation(
    work_dir, source, approved, *, expected_records, config, target_language,
    engine_controls, lineage_manifests=(), user_requested=False, **integrity,
):
    """Prepare only an explicitly selected cohort; never dispatch or recover old authority.

    A new review generation keeps the original candidate and every prior attempt.
    Its approval, if eventually earned, is new evidence, not a legacy receipt upgrade.
    The enrollment ledger prevents changing cohort names/subsets from reissuing it.
    """
    if not user_requested:
        raise ValueError("E_HELD_APPROVAL_CONFIRMATION_REQUIRES_USER_REQUEST")
    require_control_plane_ready(work_dir)
    work_dir = work_dir.resolve()
    for path in (source, approved, *lineage_manifests):
        if path.resolve() != path or not path.is_relative_to(work_dir):
            raise ValueError("E_HELD_APPROVAL_CONFIRMATION_SCOPE")
    segments = read_segments(source)
    rows = read_translation_results(approved)
    by_id = {segment.id: segment for segment in segments}
    if (type(expected_records) is not int or expected_records < 1
            or len(rows) != expected_records or len(by_id) != len(segments)
            or len({row.segment_id for row in rows}) != len(rows)
            or set(by_id) != {row.segment_id for row in rows}):
        raise ValueError("E_HELD_APPROVAL_CONFIRMATION_SCOPE")
    ordered = {row.segment_id: row for row in rows}
    rows = [ordered[segment.id] for segment in segments]
    routing = config["routing"]
    if not routing.get("review_triagers"):
        raise ValueError("E_HELD_APPROVAL_CONFIRMATION_SCOPE")
    models = {item["name"]: item["model"] for item in config.get("providers", ()) if item.get("model")}
    models.update(native_runtime(work_dir, required=True)["models"])
    history = _dialogue_tone_history(work_dir, lineage_manifests, routing, audit_all_review_routes=True)
    with approved.open("rb") as stream:
        approved_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    selected, counts = [], {}

    def held(reason):
        counts[reason] = counts.get(reason, 0) + 1

    for row in rows:
        segment = by_id[row.segment_id]
        if (row.source != segment.source or row.status != "reviewed"
                or row.acceptance_authority != "reviewer"
                or row.candidate_digest != stable_hash(row.text)
                or type(row.candidate_generation) is not int or row.candidate_generation < 1
                or CANDIDATE_METADATA_KEY in segment.metadata or REVIEW_STATE_KEY in segment.metadata):
            raise ValueError("E_HELD_APPROVAL_CONFIRMATION_SCOPE")
        state, receipt = _review_approval_state(work_dir, row, segment=segment)
        if state == "valid":
            held("already_locked")
            continue
        if state not in {"legacy_context_held", "context_mismatch_held"}:
            held("held_" + state)
            continue
        try:
            original, applicable = _historical_review_approval_current_input(
                row, history, segment, current_source_verified=True,
            )
        except ValueError:
            applicable = False
        if (applicable and (state == "legacy_context_held"
                            or receipt["context"] == _approval_context(original))):
            held("original_review_context_proven")
            continue
        # Packaged/same-model dispositions have their own exact immutable scopes.
        # They cannot be stripped to turn a lineage mismatch into an ordinary review.
        if row.metadata.get(_PACKAGED_DRAFT_REVIEW) or row.metadata.get(_SAME_MODEL_FALLBACK):
            held("held_distinct_review_scope")
            continue
        lineage = row.metadata.get("content_provenance_lineage") or [row.metadata.get("content_provenance", {})]
        if not lineage[-1].get("model"):
            held("held_author_model_unbound")
            continue
        if (engine_controls.findall(row.source) != engine_controls.findall(row.text)
                or target_language_review_reasons(row.text, target_language, segment.metadata)
                or validate_integrity(segment, row.text, **integrity)):
            held("held_candidate_integrity")
            continue
        receipt = _review_approval_path(work_dir, row.segment_id, row.source,
                                        row.candidate_generation, row.candidate_digest)
        next_generation = row.candidate_generation + 1
        while _review_approval_path(work_dir, row.segment_id, row.source,
                                    next_generation, row.candidate_digest).exists():
            next_generation += 1
        candidate = {"text": row.text, "generation": next_generation,
                     "digest": row.candidate_digest, "provider": row.translator,
                     **{key: row.metadata[key] for key in ("content_provenance", "content_provenance_lineage")
                        if key in row.metadata}}
        proof = {"original_result_sha256": stable_hash(row.to_dict()),
                 "original_generation": row.candidate_generation,
                 "original_receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
                 "accepted": approved.relative_to(work_dir).as_posix(), "accepted_sha256": approved_sha256,
                 "authority": "user_requested_fresh_confirmation_not_historical_acceptance"}
        result = replace(row, candidate_generation=candidate["generation"],
                         metadata={**row.metadata, "review_tier": "strong_pending",
                                   _HELD_APPROVAL_CONFIRMATION: proof})
        bound = _pending_segment(replace(segment, metadata={**segment.metadata,
                                 CANDIDATE_METADATA_KEY: candidate}), result)
        groups = partition_native_review_routes(
            [bound], routing.get("reviewers", []), stage="review", route_models=models,
            attempt_limits=routing.get("review_attempt_limits", {}),
            model_limits=routing.get("review_model_call_limits", {}),
            tier_limit=routing.get("strong_max_calls"),
            candidate_model_routes=routing.get("review_candidate_model_routes"),
        )
        route = next(iter(groups))
        if not route:
            held("held_configured_calls_exhausted")
        elif not route.startswith("native-"):
            held("held_configured_route_not_native")
        elif ((routing.get("review_candidate_model_routes") or {}).get(lineage[-1]["model"]) == route
              and models.get(route) == lineage[-1]["model"]):
            held("held_configured_route_advisory")
        else:
            selected.append((receipt.stem, bound, route))

    root = work_dir / ".game-l10n/native/held-approval-confirmations"
    ledger_path = root / "enrollments.json"
    queues, operations, enrolled = [], [], 0
    with exclusive_file_lock(root / ".issuance.lock", issue_code="E_HELD_APPROVAL_CONFIRMATION_BUSY", blocking=True):
        ledger = json.loads(ledger_path.read_bytes()) if ledger_path.exists() else {}
        fresh = []
        prior_inputs = {}
        poisoned_inputs = {}
        for key, segment, route in selected:
            binding = stable_hash([asdict(segment), route, models[route]])
            existing = ledger.get(key)
            if existing is not None:
                old_manifest = work_dir / existing["operation"]["output"] / "manifest.json"
                input_key = existing["input"]
                if not old_manifest.exists():
                    if input_key not in prior_inputs:
                        old_input = work_dir / input_key
                        prior_inputs[input_key] = (
                            {item.id: item for item in read_segments(old_input)}
                            if old_input.is_file() else {}
                        )
                        poisoned_inputs[input_key] = any(
                            _review_approval_state(
                                work_dir, _bound_result(item), segment=item, match_result=False,
                            )[0] == "legacy_context_held"
                            for item in prior_inputs[input_key].values()
                        )
                if existing["binding"] != binding:
                    if old_manifest.exists():
                        raise ValueError("E_HELD_APPROVAL_CONFIRMATION_ALREADY_BOUND")
                    old_seg = prior_inputs[input_key].get(segment.id)
                    if (old_seg is None or _review_approval_state(
                            work_dir, _bound_result(old_seg), segment=old_seg, match_result=False
                    )[0] != "legacy_context_held"):
                        raise ValueError("E_HELD_APPROVAL_CONFIRMATION_ALREADY_BOUND")
                    fresh.append((key, segment, route, binding))
                    continue
                if not old_manifest.exists() and poisoned_inputs.get(input_key):
                    fresh.append((key, segment, route, binding))
                    continue
                enrolled += 1
                if input_key not in queues:
                    queues.append(input_key)
                    operations.append(existing["operation"])
            else:
                fresh.append((key, segment, route, binding))
        if fresh:
            cohort = stable_hash([(key, binding) for key, _, _, binding in fresh])
            # Separate exact routes, retaining source order within each bounded input.
            for route in dict.fromkeys(route for _, _, route, _ in fresh):
                group = [item for item in fresh if item[2] == route]
                path = root / cohort / (stable_hash(route) + "/strong-input.json")
                picked = [segment for _, segment, _, _ in group]
                manifest = path.parent / "pass/manifest.json"
                relative_manifest = manifest.relative_to(work_dir).as_posix()
                for segment in picked:
                    segment.metadata[REVIEW_STATE_KEY]["metadata"][_HELD_APPROVAL_CONFIRMATION].update(
                        initial_manifest=relative_manifest, initial_provider=route, initial_model=models[route])
                _issue_review_queue(work_dir, picked, "escalation", cohort, {})
                payload = {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                           "segments": [asdict(segment) for segment in picked]}
                if path.exists():
                    if json.loads(path.read_bytes()) != payload:
                        raise ValueError("E_HELD_APPROVAL_CONFIRMATION_ALREADY_BOUND")
                else:
                    _atomic_json(path, payload)
                relative = path.relative_to(work_dir).as_posix()
                queues.append(relative)
                operation = {"input": relative, "output": manifest.parent.relative_to(work_dir).as_posix(),
                             "native_provider": route, "model": models[route], "pass_kind": "review", "review_tier": "strong"}
                operations.append(operation)
                for key, _, _, binding in group:
                    ledger[key] = {"binding": binding, "input": relative, "operation": operation}
            _atomic_json(ledger_path, ledger)
    return {"records": expected_records, "queued": len(selected) - enrolled,
            "previously_prepared": enrolled, "counts": counts, "inputs": queues, "operations": operations,
            "receipts_rewritten": 0, "model_calls": 0,
            "next_operation": "prepare_or_resume_canonical_native_pass" if queues else "retain_held_checkpoint"}


def audit_preserved_held_alternatives(
    work_dir, held_rows, alternative_rows, current_segments, *, lineage_manifests=(), routing,
    target_language, engine_controls, **integrity,
):
    """Inspect explicitly bound preserved rows, without equating mismatched lineages.

    The admitted data-plane caller must bind every alternative artifact before
    reading it. This function never scans for unbound files or creates an approval.
    A valid alternative is a separate result, not authority for the held original.
    """
    current = {segment.id: segment for segment in current_segments}
    originals = {(row.segment_id, row.source): row for row in held_rows}
    history = _dialogue_tone_history(work_dir, lineage_manifests, routing, audit_all_review_routes=True)
    eligible, examined, rejected = {}, set(), set()

    def identity(row):
        return stable_hash([row.source, row.text, row.candidate_generation, row.candidate_digest,
                            row.translator, row.metadata.get("content_provenance"),
                            row.metadata.get("content_provenance_lineage")])

    for row in alternative_rows:
        key = (row.segment_id, row.source)
        original, segment = originals.get(key), current.get(row.segment_id)
        if original is None or segment is None or segment.source != row.source:
            continue
        examined.add(row.segment_id)
        if (row.status != "reviewed" or row.acceptance_authority != "reviewer"
                or row.candidate_digest != stable_hash(row.text)
                or engine_controls.findall(row.source) != engine_controls.findall(row.text)
                or target_language_review_reasons(row.text, target_language, segment.metadata)
                or validate_integrity(segment, row.text, **integrity)):
            rejected.add(row.segment_id)
            continue
        state, _ = _review_approval_state(work_dir, row, segment=segment)
        if state == "legacy_context_held":
            try:
                authored = _historical_review_approval_input(row, history)
            except ValueError:
                authored = None
            if authored is not None and _approval_context(authored) == _approval_context(segment):
                state = "original_review_context_proven"
        if state not in {"valid", "original_review_context_proven"}:
            rejected.add(row.segment_id)
            continue
        # Deduplicate only exact full results. Never splice call histories or
        # normalize packaged scope, generation, model replans or candidate text.
        eligible.setdefault(row.segment_id, {})[stable_hash(row.to_dict())] = identity(row) == identity(original)
    unique = {target: next(iter(values.values())) for target, values in eligible.items() if len(values) == 1}
    return {"examined_targets": len(examined), "independently_validated_exact_candidate_alternative_targets": sum(unique.values()),
            "independently_validated_different_candidate_alternative_targets": len(unique) - sum(unique.values()),
            "ambiguous_validated_alternative_targets": sum(len(values) > 1 for values in eligible.values()),
            "targets_without_validated_alternative": len(originals) - len(eligible),
            "targets_with_rejected_alternative_evidence": len(rejected),
            "original_held_authority_changed": False, "automatic_candidate_selection": False,
            "receipts_rewritten": 0, "model_calls": 0}
