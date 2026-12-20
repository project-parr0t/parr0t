"""Deterministic joins between native verdicts and existing candidate segments.

This module does no semantic work. It uses the existing Segment,
TranslationResult and native-pass formats, and never infers an approval from
file existence, transport success, or a missing judge response.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Iterable

from .control_plane import require_control_plane_ready
from .coverage import require_inventory_attestation
from .errors import ConfigurationError
from .formats import read_segments, read_translation_results, write_results
from .models import (
    AgentStatus,
    AttemptRecord,
    FailureCode,
    ReviewVerdict,
    Segment,
    TranslationResult,
)
from .native_followup import CANDIDATE_METADATA_KEY, _atomic_json, _atomic_jsonl, _read_jsonl
from .native_pass import _load_task_manifest, _require_candidate_bindings, merge_native_pass
from .orchestrator import LocalizationOrchestrator
from .providers import _parse_plain_review_verdict
from .review_selection import (
    DEFAULT_STRONG_REVIEW_CATEGORIES, JAPANESE_MIXED_REASON, dialogue_review_reasons,
    _has_rendered_japanese_kana,
    provenance_review_reasons, review_category, rewrite_issue_codes,
    strong_review_selection_reasons, target_language_review_reasons,
)
from .review_policy import (
    JUDGE_STAGES, _additional_fallback_review_budget, judge_calls, review_call_limit, review_worker_limit,
)
from .store import stable_hash, stable_hash_sequence
from .validators import validate_integrity

REVIEW_STATE_KEY = "_parr0t_review_state"
_SAME_MODEL_FALLBACK = "same_model_fallback"
_REVIEW_RECEIPTS = Path(".game-l10n/native/review-queue-receipts")
_REVIEW_TRANSITIONS = Path(".game-l10n/native/review-queue-transitions")
_REVIEW_APPROVALS = Path(".game-l10n/native/review-approvals")
_JAPANESE_REOPEN = "reopened_japanese_mixed"
_PACKAGED_DRAFT_REVIEW = "packaged_draft_review"
_LANGUAGE_REPAIR = "language_integrity_repair"
_HELD_APPROVAL_CONFIRMATION = "held_approval_confirmation"
_REVIEW_FOLLOWUP_CACHE = Path(".game-l10n/native/review-followup-cache")
_REVIEW_ROUTES = {
    "review": {"escalation", "confirmation", "judge_fallback", "advisory_confirmation"},
    "review-rewrite": {"rewrite", "rewrite_retry"},
}
_REVIEW_PARENTS = {
    "escalation": (),
    "confirmation": _REVIEW_ROUTES["review-rewrite"],
    "advisory_confirmation": {"confirmation"},
    "judge_fallback": _REVIEW_ROUTES["review"],
    "rewrite": _REVIEW_ROUTES["review"],
    "rewrite_retry": _REVIEW_ROUTES["review-rewrite"],
}
_SELECTION_REASONS = frozenset({
    "high_risk_category", "explicit_high_risk_flag", "deterministic_sample",
    "context_reference_cue", "fallback_translation", "dialogue_register_shift",
    "dialogue_consistency_risk", "dialogue_context_uncertain", "target_script_absent",
    "target_script_contamination", "triage_unresolved", "triage_flagged", "integrity_invalid",
    "host_triage_unavailable", JAPANESE_MIXED_REASON,
})


def _review_receipt_path(work_dir: Path, key: str, *, directory: Path = _REVIEW_RECEIPTS) -> Path:
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
    path = work_dir.resolve() / directory / (key + ".json")
    if path.resolve() != path:
        raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
    return path


def _review_queue_parents(segments: list[Segment]) -> dict[str, str]:
    return {segment.id: segment.metadata[REVIEW_STATE_KEY]["queue_receipt"] for segment in segments}


def _queue_transition_path(work_dir: Path, target: str, receipt: str) -> Path:
    return _review_receipt_path(work_dir, stable_hash([target, receipt]), directory=_REVIEW_TRANSITIONS)


def _review_queue_superseded(work_dir: Path, segment: Segment) -> bool:
    key = segment.metadata.get(REVIEW_STATE_KEY, {}).get("queue_receipt")
    return bool(key and _queue_transition_path(work_dir, segment.id, key).is_file())


def _issue_review_queue(
    work_dir: Path, segments: list[Segment], route: str, predecessor: str,
    parents: dict[str, str], *, predecessor_manifest: str | None = None,
) -> None:
    """Attest the exact collected rows, independently of the user-supplied queue path."""
    if not segments:
        return
    # Issuance must obey the same ancestry contract as admission. Otherwise an
    # immutable successor can supersede its parent while never being resumable.
    if route not in _REVIEW_PARENTS:
        raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
    ancestors = {}
    for segment in segments:
        current_route, parent = route, parents.get(segment.id)
        seen = set()
        while current_route != "escalation":
            if not isinstance(parent, str) or parent in seen:
                raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
            seen.add(parent)
            if parent not in ancestors:
                try:
                    ancestor = json.loads(_review_receipt_path(work_dir, parent).read_bytes())
                except (OSError, ValueError):
                    raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID") from None
                if (not isinstance(ancestor, dict) or stable_hash(ancestor) != parent
                        or ancestor.get("schema") != "parr0t.native-review-queue.v1"
                        or not isinstance(ancestor.get("entries"), dict)):
                    raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
                ancestors[parent] = ancestor
            ancestor = ancestors[parent]
            entry = ancestor["entries"].get(segment.id)
            if (ancestor.get("route") not in _REVIEW_PARENTS[current_route]
                    or not isinstance(entry, dict)):
                raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
            current_route, parent = ancestor["route"], entry.get("parent")
        if parent is not None:
            raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
    receipt = {
        "schema": "parr0t.native-review-queue.v1",
        "route": route,
        "predecessor": predecessor,
        **({"predecessor_manifest": predecessor_manifest} if predecessor_manifest else {}),
        "entries": {segment.id: {
            "binding": stable_hash(asdict(segment)), "parent": parents.get(segment.id),
            **({"dialogue_tone_scope": scope}
               if (scope := segment.metadata[REVIEW_STATE_KEY]["metadata"].get(_PACKAGED_DRAFT_REVIEW))
               and scope.get("kind") == "dialogue-tone" else {}),
        } for segment in segments},
    }
    key = stable_hash(receipt)
    path = _review_receipt_path(work_dir, key)
    if not path.exists():
        _atomic_json(path, receipt)
    for segment in segments:
        segment.metadata[REVIEW_STATE_KEY]["queue_receipt"] = key
        parent = parents.get(segment.id)
        if parent is not None:
            transition = _queue_transition_path(work_dir, segment.id, parent)
            if not transition.exists():
                _atomic_json(transition, {"first_successor": key})


def _review_admission(
    work_dir: Path, segments: list[Segment], routing: dict[str, Any], *, stage: str | None,
    queue_routes: dict[str, str] | None = None,
    queue_ancestry: dict[str, frozenset[str]] | None = None,
    require_receipts: bool = False,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, int]]:
    def record(gate, category, key=None, **details):
        if diagnostics is not None:
            try:
                receipt = _review_receipt_path(work_dir, key).relative_to(work_dir).as_posix()
            except (OSError, ValueError):
                receipt = None
            if gate.startswith("queue.ancestry."):
                details.setdefault("queue_route", route)
                details.setdefault("ancestry_child_route", previous_route)
            diagnostics.append({"gate": gate, "category": category, "receipt": receipt, **details})

    def invalid(gate, category, key=None, *, code="E_NATIVE_REVIEW_EVIDENCE_INVALID", **details):
        record(gate, category, key, **details)
        raise ValueError(code)

    try:
        _require_candidate_bindings(segments, "rewrite")
    except (KeyError, TypeError, ValueError, AttributeError, ConfigurationError):
        record("queue.candidate_binding", "invalid_row")
        raise
    route_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    receipts: dict[str, dict[str, Any]] = {}
    route = previous_route = None

    def load(key: str, *, ancestor=False) -> dict[str, Any]:
        prefix = "queue.ancestry.receipt" if ancestor else "queue.receipt"
        if key not in receipts:
            try:
                path = _review_receipt_path(work_dir, key)
            except (OSError, ValueError):
                invalid(prefix + ".path", "ancestry" if ancestor else "receipt_path", key)
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                invalid(prefix + ".content", "ancestry" if ancestor else "receipt_content", key)
            if not isinstance(receipt, dict):
                invalid(prefix + ".schema", "ancestry" if ancestor else "receipt_schema", key)
            if stable_hash(receipt) != key:
                invalid(prefix + ".sha256", "receipt_hash", key)
            if (receipt.get("schema") != "parr0t.native-review-queue.v1"
                    or not isinstance(receipt.get("entries"), dict)
                    or not isinstance(receipt.get("route"), str)
                    or receipt["route"] not in _REVIEW_PARENTS):
                invalid(prefix + ".schema", "ancestry" if ancestor else "receipt_schema", key)
            receipts[key] = receipt
        return receipts[key]

    def entry(receipt: dict[str, Any], target: str, key: str, *, ancestor=False) -> dict[str, Any]:
        value = receipt["entries"].get(target)
        if not isinstance(value, dict):
            invalid("queue.ancestry.entry" if ancestor else "queue.receipt.entry",
                    "ancestry" if ancestor else "queue_signature", key)
        return value

    for segment in segments:
        if not routing.get("review_triagers") and not require_receipts:
            route_counts["no_triage" if stage != "review-triage" else "triage"] += 1
            continue
        if stage == "review-triage":
            if REVIEW_STATE_KEY in segment.metadata:
                invalid("queue.triage_input", "invalid_row", code="E_NATIVE_REVIEW_TRIAGE_INPUT_INVALID")
            route_counts["triage"] += 1
            continue
        state = segment.metadata.get(REVIEW_STATE_KEY)
        key = state.get("queue_receipt") if isinstance(state, dict) else None
        if not isinstance(key, str):
            invalid("queue.receipt.required", "receipt_path", code="E_NATIVE_REVIEW_EVIDENCE_REQUIRED")
        receipt = load(key)
        route = receipt.get("route")
        unsealed = replace(segment, metadata={
            **segment.metadata,
            REVIEW_STATE_KEY: {k: v for k, v in state.items() if k != "queue_receipt"},
        })
        current = entry(receipt, segment.id, key)
        if stage is not None and route not in _REVIEW_ROUTES[stage]:
            invalid("queue.route", "queue_route", key)
        if current.get("binding") != stable_hash(asdict(unsealed)):
            invalid("queue.signature", "queue_signature", key)
        parent = current.get("parent")
        previous_route = route
        seen = {key}
        while previous_route != "escalation":
            if not isinstance(parent, str) or parent in seen:
                invalid("queue.ancestry.parent", "ancestry", key, queue_route=route,
                        ancestry_child_route=previous_route,
                        ancestry_failure="cycle" if isinstance(parent, str) and parent in seen else "missing_parent")
            seen.add(parent)
            ancestor = load(parent, ancestor=True)
            if ancestor["route"] not in _REVIEW_PARENTS[previous_route]:
                invalid("queue.ancestry.route", "ancestry", parent, queue_route=route,
                        ancestry_child_route=previous_route, ancestry_parent_route=ancestor["route"],
                        allowed_parent_routes=sorted(_REVIEW_PARENTS[previous_route]))
            previous_route = ancestor["route"]
            ancestor_key = parent
            parent = entry(ancestor, segment.id, ancestor_key, ancestor=True).get("parent")
        if parent is not None:
            invalid("queue.ancestry.root", "ancestry", key, queue_route=route,
                    ancestry_child_route=previous_route, ancestry_failure="root_has_parent")
        if queue_routes is not None:
            queue_routes[segment.id] = route
        if queue_ancestry is not None:
            queue_ancestry[segment.id] = frozenset(seen)
        route_counts[route] += 1
        reason_counts.update(reason for reason in state["metadata"].get("strong_review_reasons", ())
                             if reason in _SELECTION_REASONS)
    return {"routes": dict(sorted(route_counts.items())), "selection_reasons": dict(sorted(reason_counts.items()))}


def _review_approval_path(
    work_dir: Path, target: str, source: str, generation: int, digest: str,
) -> Path:
    return _review_receipt_path(
        work_dir, stable_hash([target, source, generation, digest]), directory=_REVIEW_APPROVALS,
    )


def _approval_context(segment):
    from dataclasses import fields

    metadata = {key: value for key, value in segment.metadata.items()
                if key not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}}
    return {field.name: stable_hash(metadata if field.name == "metadata" else getattr(segment, field.name))
            for field in fields(segment)}


_CONTEXT_METADATA_FIELDS = (
    "parr0t_focused_context", "parr0t_context_fragment_id", "delivery_context",
    "text_type", "ui_slot_role", "source_language_authority", "terminology_concept_ids",
    "source_location", "file", "storage_role", "display_binding_id",
    "display_scope_evidence", "display_projection_of",
    "dialogue_tone_priority",
)
_CONTEXT_FOCUS_FIELDS = (
    "localization_context", "narrative_context", "functional_context", "knowledge_context",
    "relevant_reference_cues", "character", "glossary",
)

# Only Core's typed preparation flag is construction-only. Unknown SDK/authored
# metadata is deliberately not classified by spelling, prefixes or truthiness.
_CONTEXT_WORKFLOW_FIELDS = {"dialogue_tone_priority": bool}
_CONTEXT_REVIEW_ENRICHMENT_FIELDS = frozenset({
    "parr0t_focused_context", "parr0t_context_fragment_id",
})


def _context_physical_locator(metadata):
    """Resolve exact SDK positions, never target IDs or source-text equality."""
    file = metadata.get("file")
    positions = []
    for name in ("source_location", "location"):
        if name not in metadata:
            continue
        location = metadata[name]
        if isinstance(location, dict):
            local_file = location.get("file", file)
            if file is not None and local_file != file:
                return None
            file = local_file
            path = location.get("path")
            if (not isinstance(path, list) or not path
                    or any(not (isinstance(part, str) and bool(part)
                               or type(part) is int and part >= 0) for part in path)):
                return None
            location = "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in path)
        if not isinstance(location, str) or not location or location != location.strip():
            return None
        # SDKs use field paths and typed offsets, optionally with exact nested
        # projections. An arbitrary opaque string is not a physical position.
        base = location.partition("#")[0]
        scheme, separator, offset = base.partition(":")
        if not (base.startswith("/") and len(base) > 1
                or separator and scheme.isidentifier() and offset.isascii() and offset.isdecimal()):
            return None
        positions.append(location)
    if (not isinstance(file, str) or not file.strip() or not positions
            or any(position != positions[0] for position in positions[1:])):
        return None
    if "source_root_index" in metadata:
        index = metadata["source_root_index"]
        if type(index) is not int or index < 0:
            return None
    return file, positions[0]


def _current_context_applicable(original, current, *, sealed_source_scope=False, current_source_verified=False):
    """Compare authored facts directionally without rewriting either record.

    ``sealed_source_scope`` is supplied only after reconstructing the exact
    result from an admitted, manifest-bound, sealed strong review. That original
    authored review scope is stronger evidence than a fragment reference: a
    copied reference or a self-declared workset never establishes it.
    """
    from dataclasses import fields

    if any(getattr(original, field.name) != getattr(current, field.name)
           for field in fields(original) if field.name != "metadata"):
        return False
    left, right = original.metadata, current.metadata
    changed = {name for name in left.keys() | right.keys()
               if name not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}
               and (name not in left or name not in right or stable_hash(left[name]) != stable_hash(right[name]))}
    if not changed:
        return True
    # A richer approved review can apply to a raw record only when the actual
    # current reader and the immutable original scope are independently bound.
    if not sealed_source_scope or not current_source_verified:
        return False
    location = _context_physical_locator(left)
    evidence = left.get("display_scope_evidence")
    if (location is None or location != _context_physical_locator(right)
            or not isinstance(left.get("storage_role"), str) or not left["storage_role"]
            or left.get("display_binding_id") != original.id
            or not isinstance(evidence, dict) or evidence.get("kind") != "positive_display_binding"
            or evidence.get("source_sha256") != hashlib.sha256(original.source.encode("utf-8")).hexdigest()):
        return False
    # These remain exact, including absence. No change in physical identity,
    # display projection, storage, conditions, source authority or unknown facts
    # can be hidden by the optional enrichment/workflow classification below.
    for name in changed:
        if name in _CONTEXT_WORKFLOW_FIELDS:
            expected_type = _CONTEXT_WORKFLOW_FIELDS[name]
            if any(name in metadata and type(metadata[name]) is not expected_type for metadata in (left, right)):
                return False
        elif name not in _CONTEXT_REVIEW_ENRICHMENT_FIELDS:
            return False
    if "parr0t_focused_context" in changed:
        before = left.get("parr0t_focused_context")
        after = right.get("parr0t_focused_context", {})
        # Only the fixed optional top-level projection may be absent in raw
        # inventory. Any present contradictory fact (including nested changes)
        # or unknown authored focus field remains held.
        if (not isinstance(before, dict) or not before or not isinstance(after, dict)
                or not set(before).issubset(_CONTEXT_FOCUS_FIELDS)
                or any(name not in before or stable_hash(value) != stable_hash(before[name]) for name, value in after.items())):
            return False
    if "parr0t_context_fragment_id" in changed:
        # References are provenance locators, never proof. Omission is allowed
        # under the stronger sealed scope; a newly copied/replaced ID is not.
        if ("parr0t_context_fragment_id" in right
                or not isinstance(left.get("parr0t_context_fragment_id"), str)
                or not left["parr0t_context_fragment_id"]):
            return False
    return True


def _context_metadata_changes(before, after):
    """Classify held changes without exposing arbitrary metadata names or values."""
    missing = object()
    left, right = before.metadata, after.metadata
    changed = {name for name in _CONTEXT_METADATA_FIELDS
               if left.get(name, missing) != right.get(name, missing)}
    if any(left.get(name, missing) != right.get(name, missing)
           for name in left.keys() | right.keys()
           if name not in _CONTEXT_METADATA_FIELDS and name not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}):
        changed.add("other")
    left_focus, right_focus = left.get("parr0t_focused_context"), right.get("parr0t_focused_context")
    if isinstance(left_focus, dict) and isinstance(right_focus, dict):
        changed.update("parr0t_focused_context." + name for name in _CONTEXT_FOCUS_FIELDS
                       if left_focus.get(name, missing) != right_focus.get(name, missing))
    return changed


def _triage_decision_valid(receipt):
    decision = receipt.get("collector_decision")
    if not isinstance(decision, dict):
        return False
    return (decision.get("schema") == "parr0t.triage-acceptance-decision.v1"
            and decision.get("result_sha256") == receipt.get("result_sha256")
            and decision.get("context") == receipt.get("context")
            and decision.get("manifest_fingerprint") == receipt.get("provenance", {}).get("manifest_fingerprint")
            and decision.get("verdict") == "ok" and decision.get("escalation_reasons") == []
            and decision.get("integrity_passed") is True and decision.get("language_passed") is True
            and isinstance(decision.get("policy"), dict)
            and set(decision["policy"]) == {"sample_percent", "high_risk_categories", "routing", "target_language",
                "glossary", "extra_patterns", "max_length_ratio", "reference_cues", "dialogue_contexts", "primary_translator"}
            and all(isinstance(value, str) and len(value) == 64 for value in decision["policy"].values())
            and isinstance(decision.get("route"), dict) and bool(decision["route"].get("provider"))
            and bool(decision["route"].get("model")))


def _review_approval_state(work_dir, row, *, segment=None, match_result=True):
    path = _review_approval_path(work_dir, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
    if not path.exists():
        return "missing", None
    try:
        receipt = json.loads(path.read_bytes())
        if not isinstance(receipt, dict):
            return "invalid_receipt", None
        if row.candidate_digest != stable_hash(row.text):
            return "invalid_receipt", None
        if receipt.get("schema") == "parr0t.native-review-approval.v1":
            if (set(receipt) - {"schema", "dialogue_tone_binding"}
                    or (match_result and "dialogue_tone_binding" in receipt
                        and receipt["dialogue_tone_binding"] != stable_hash(row.to_dict()))):
                return "invalid_receipt", None
            return "legacy_context_held", receipt
        unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
        candidate = {"target_id": row.segment_id, "source_sha256": hashlib.sha256(row.source.encode("utf-8")).hexdigest(),
                     "generation": row.candidate_generation, "digest": row.candidate_digest}
        context = receipt.get("context")
        if (receipt.get("schema") != "parr0t.native-review-approval.v2"
                or receipt.get("receipt_sha256") != stable_hash(unsigned)
                or receipt.get("candidate") != candidate
                or not isinstance(context, dict) or context.get("id") != stable_hash(row.segment_id)
                or context.get("source") != stable_hash(row.source)
                or not isinstance(receipt.get("provenance"), dict) or not receipt["provenance"].get("kind")
                or not isinstance(receipt.get("result_sha256"), str) or len(receipt["result_sha256"]) != 64
                or (match_result and receipt.get("result_sha256") != stable_hash(row.to_dict()))):
            return "invalid_receipt", None
        if ((receipt["provenance"].get("review_tier") == "triage" or "collector_decision" in receipt)
                and not _triage_decision_valid(receipt)):
            return "invalid_receipt", None
        if segment is not None and context != _approval_context(segment):
            return "context_mismatch_held", receipt
        return "valid", receipt
    except (OSError, ValueError, TypeError):
        return "invalid_receipt", None


def _review_candidate_locked(work_dir: Path, segment: Segment) -> bool:
    candidate = segment.metadata[CANDIDATE_METADATA_KEY]
    saved = segment.metadata.get(REVIEW_STATE_KEY, {})
    if (saved.get("metadata", {}).get(_JAPANESE_REOPEN) is True
            and JAPANESE_MIXED_REASON in target_language_review_reasons(candidate["text"], "ko", segment.metadata)):
        return False
    state, _ = _review_approval_state(work_dir, _bound_result(segment), segment=segment, match_result=False)
    if state in {"legacy_context_held", "context_mismatch_held"}:
        raise ValueError("E_NATIVE_REVIEW_APPROVAL_CONTEXT_HELD")
    if state == "invalid_receipt":
        raise ValueError("E_NATIVE_REVIEW_APPROVAL_RECEIPT_INVALID")
    return state == "valid"


def _last_review_attempt(result: TranslationResult) -> AttemptRecord | None:
    return next((a for a in reversed(result.attempts)
                 if a.stage in JUDGE_STAGES and a.operational is not True
                 and a.candidate_generation == result.candidate_generation), None)


def _review_failed_route(segment: Segment, provider: str, model: str) -> bool:
    result = _bound_result(segment)
    last = _last_review_attempt(result)
    return bool(last and last.provider == provider and (not model or last.model == model)
                and (last.status in {"error", "refused", "rewrite"}
                     or (last.status == "approved" and result.metadata.get("rewrite_issues"))))


def _rewrite_failed_route(segment: Segment, provider: str, model: str) -> bool:
    result = _bound_result(segment)
    return bool(result.metadata.get("rewrite_issues") and any(
        item.stage.startswith("review-rewrite") and item.provider == provider
        and item.model in {"", model} and item.operational is not True
        and item.candidate_generation == result.candidate_generation
        for item in result.attempts
    ))


def _review_model_call_counts(
    result: TranslationResult, model: str, route_models: dict[str, str],
) -> tuple[int, int, int]:
    def counts(entries):
        return (
            judge_calls(entries, "", model=model) + judge_calls(entries, "", model=model, stage_prefix="review-triage")
            + sum(a.stage.startswith("review-rewrite") and a.operational is not True for a in entries)
        )

    exact = [a for a in result.attempts if a.model == model]
    legacy = [replace(a, model=model) for a in result.attempts
              if not a.model and route_models.get(a.provider) == model]
    exact_judges = judge_calls(exact, "", model=model)
    exact_total = counts(exact)
    return max(exact_total, counts(exact + legacy)) if legacy else exact_total, exact_total, exact_judges


def _packaged_review_limit(scope: dict, model_limits: dict | None) -> int:
    return min(scope["max_calls"], (model_limits or {}).get(scope["model"], scope["max_calls"]))


def _native_rewrite_round_limit_reached(result: TranslationResult, max_rewrites: int) -> bool:
    return not result.metadata.get(_PACKAGED_DRAFT_REVIEW) and sum(
        a.stage.startswith("review-rewrite") and a.status == "success" for a in result.attempts
    ) >= max_rewrites


def _dialogue_tone_scope(result):
    scope = result.metadata.get(_PACKAGED_DRAFT_REVIEW)
    return scope if scope and scope.get("kind") == "dialogue-tone" else None


def _dialogue_tone_route(result, scope, stage, models, model_limits):
    primary, sol = scope["provider"], scope["model"]
    fallback, qwen = scope["fallback_provider"], scope["fallback_model"]
    if models.get(primary) != sol or models.get(fallback) != qwen:
        return None
    attempts = [a for a in result.attempts if a.candidate_generation >= scope["generation"]
                and a.operational is not True]
    if stage == "review-rewrite" and sum(
        a.stage == stage and a.status == "success" for a in attempts
    ) >= scope["max_rewrites"]:
        return ""
    primary_models = {sol, *scope.get("previous_primary_models", ())}
    failed = sum(a.model in primary_models and a.provider == primary
                 and (a.stage in JUDGE_STAGES or a.stage == "review-rewrite")
                 and a.status in {"error", "refused"} for a in attempts)
    route, model = (fallback, qwen) if failed >= 2 else (primary, sol)
    cap = (model_limits or {}).get(model)
    if cap is not None and _review_model_call_counts(result, model, models)[0] >= cap:
        return ""
    return route


def _primary_fallback_route(result, scope, stage, models, model_limits):
    primary, fallback = scope["model"], scope["fallback_model"]
    bindings = {scope["provider"]: primary, scope["rewrite_provider"]: primary,
                scope["fallback_provider"]: fallback}
    if any(models.get(provider) != model for provider, model in bindings.items()):
        return None
    failed = any(a.model == primary and a.operational is not True
                 and a.candidate_generation >= scope["generation"]
                 and (a.stage in JUDGE_STAGES or a.stage == "review-rewrite")
                 and a.status in {"error", "refused"} for a in result.attempts)
    primary_cap = min(scope["max_calls"], (model_limits or {}).get(primary, scope["max_calls"]))
    use_fallback = failed or _review_model_call_counts(result, primary, models)[0] >= primary_cap
    model = fallback if use_fallback else primary
    cap = min(scope["max_calls"], (model_limits or {}).get(model, scope["max_calls"]))
    if _review_model_call_counts(result, model, models)[0] >= cap:
        return ""
    return (scope["fallback_provider"] if use_fallback else
            scope["rewrite_provider"] if stage == "review-rewrite" else scope["provider"])


def _replan_packaged_primary(work_dir, segment, result, *, primary, rewriter, fallback, models):
    old = result.metadata.get(_PACKAGED_DRAFT_REVIEW)
    if not old or old.get("kind") == "dialogue-tone":
        return segment
    if old.get("kind") == "primary-fallback" and (old["provider"], old["model"]) == (primary, models[primary]):
        return segment
    previous = segment.metadata[REVIEW_STATE_KEY]["queue_receipt"]
    receipt = json.loads(_review_receipt_path(work_dir, previous).read_text(encoding="utf-8"))
    scope = {**old, "kind": "primary-fallback", "provider": primary, "model": models[primary],
             "rewrite_provider": rewriter, "fallback_provider": fallback,
             "fallback_model": models[fallback], "generation": result.candidate_generation,
             "previous_binding": {"provider": old["provider"], "model": old["model"], "receipt": previous},
             "authorization": "user_requested_primary_replan"}
    result.metadata[_PACKAGED_DRAFT_REVIEW] = scope
    segment = replace(segment, metadata={**segment.metadata, _PACKAGED_DRAFT_REVIEW: scope})
    segment = _pending_segment(segment, result)
    parent = receipt["entries"][segment.id]["parent"]
    _issue_review_queue(work_dir, [segment], receipt["route"], previous,
                        {segment.id: parent} if parent is not None else {})
    _atomic_json(_queue_transition_path(work_dir, segment.id, previous),
                 {"first_successor": segment.metadata[REVIEW_STATE_KEY]["queue_receipt"]})
    return segment


def _tone_dialogue(segment):
    return segment.metadata.get("dialogue_review") is True and _reviewed_display_operand(segment)


def _prepare_dialogue_tone_review(work_dir, archive, binding, output, *, archive_sha256, worksets, config):
    from zipfile import ZipFile
    from .native_runtime import native_runtime
    from .release_checkpoint import CHECKPOINT_NAME

    models = native_runtime(work_dir, required=True)["models"]
    primary, fallback = "native-dialogue-sol", "native-review-fallback"
    if (output.exists() or not config["routing"].get("review_triagers")
            or primary not in models or fallback not in models or models[primary] == models[fallback]):
        raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    with ZipFile(archive) as package:
        shipped = {row["id"] for row in json.loads(package.read(CHECKPOINT_NAME))["entries"]
                   if row["status"] == "reviewed"}
    base = {row.segment_id: row for row in read_translation_results(work_dir / binding["result"])
            if row.segment_id in shipped}
    if base.keys() != shipped:
        raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    context = {}
    for path in worksets:
        payload = json.loads(path.read_bytes())
        if payload.get("schema") != "parr0t.context-qualified-workset.v1" or payload.get("adjacency") != "bound":
            raise ValueError("E_CONTEXT_WORKSET_PREDECESSOR_INVALID")
        for row in payload["segments"]:
            old = base.get(row["id"])
            if (old and row["source"] == old.source and row["metadata"].get("parr0t_context_fragment_id")
                    and row["id"] not in context):
                context[row["id"]] = Segment(**row)
    groups, picked, group_keys = {}, [], {}
    positions = 0
    for raw in read_segments(work_dir / binding["inventory"]):
        row = base.get(raw.id)
        if row is None or not _reviewed_display_operand(raw):
            continue
        if type(raw.metadata.get("dialogue_review")) is not bool:
            raise ValueError("E_DIALOGUE_TONE_SDK_APPLICABILITY_REQUIRED")
        if not _tone_dialogue(raw):
            continue
        if row.source != raw.source or not _approved_package_row(work_dir, row, {}):
            raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
        segment = context.get(raw.id, raw)
        focus = segment.metadata.get("parr0t_focused_context") or {}
        narrative = focus.get("narrative_context") or {}
        local = narrative.get("current_dialogue_context") or {}
        register = {k: v for k, v in local.items()
                    if k not in {"target_id", "evidence_line_ids", "consistency_group_id"}}
        key = stable_hash([row.source, row.text, segment.speaker, segment.scene, segment.previous, segment.next,
                           register, focus.get("character"), focus.get("glossary"),
                           raw.metadata.get("terminology_concept_ids"), raw.metadata.get("source_language_authority")])
        positions += 1
        if key in group_keys:
            groups[group_keys[key]].append(raw.id)
            continue
        group_keys[key] = raw.id
        groups[raw.id] = [raw.id]
        generation = row.candidate_generation + 1
        scope = {"kind": "dialogue-tone", "archive_sha256": archive_sha256, "generation": generation,
                 "provider": primary, "model": models[primary],
                 "fallback_provider": fallback, "fallback_model": models[fallback],
                 "max_rewrites": max(0, config["routing"].get("review_max_rounds", 2) - 1)}
        candidate = {"text": row.text, "generation": generation, "digest": row.candidate_digest,
                     "provider": row.translator,
                     **{k: row.metadata[k] for k in ("content_provenance", "content_provenance_lineage")
                        if k in row.metadata}}
        metadata = {**raw.metadata, "dialogue_tone_priority": True, CANDIDATE_METADATA_KEY: candidate}
        if focus:
            metadata["parr0t_focused_context"] = focus
        saved = replace(row, candidate_generation=generation,
                        metadata={_PACKAGED_DRAFT_REVIEW: scope, "review_tier": "strong_pending"})
        picked.append(_pending_segment(replace(segment, metadata=metadata), saved))
    if not picked:
        return {"positions": 0, "records": 0, "input": None}
    proof = {"archive_sha256": archive_sha256, "result_sha256": binding["result_sha256"], "groups": groups}
    _issue_review_queue(work_dir, picked, "escalation", stable_hash(proof), {})
    input_path = output / "strong-input.json"
    _atomic_json(input_path, {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                              "segments": [asdict(row) for row in picked]})
    _atomic_json(output / "tone-groups.json", proof)
    return {"positions": positions, "records": len(picked), "duplicates": positions - len(picked),
            "model": models[primary], "fallback_model": models[fallback],
            "input": input_path.relative_to(work_dir).as_posix()}


def _dialogue_tone_replanned_scope(scope, model, predecessor):
    return {
        **scope, "model": model,
        "previous_primary_models": list(dict.fromkeys([
            *scope.get("previous_primary_models", ()), scope["model"],
        ])),
        "model_replans": [*scope.get("model_replans", ()), {
            "from": scope["model"], "to": model, "predecessor": predecessor,
        }],
    }


def _replan_dialogue_tone_pending(segments, models, predecessor):
    """Version pending scope only; keep candidate generations and exact attempt provenance."""
    planned = []
    for segment in segments:
        result = _bound_result(segment)
        scope = _dialogue_tone_scope(result)
        if not scope or not models.get(scope["provider"]) or models.get(scope["fallback_provider"]) != scope["fallback_model"]:
            raise ValueError("E_DIALOGUE_TONE_MODEL_REPLAN_SCOPE")
        model = models[scope["provider"]]
        result.metadata[_PACKAGED_DRAFT_REVIEW] = _dialogue_tone_replanned_scope(scope, model, predecessor)
        planned.append(_pending_segment(segment, result))
    return planned


def _dialogue_tone_history(work_dir, paths, routing, history=None, *, audit_all_review_routes=False):
    """Read explicitly located checkpoint evidence without upgrading old receipts."""
    from .native_pass import (
        _imported_native_waves, _load_review_split_chain, _native_control_plan_fingerprint,
        _wave_receipt_path,
    )

    if history is None:
        history = {"scopes": {}, "manifests": {}, "approvals": {}, "paths": {},
                   "route_counts": Counter(), "unproven_policy_candidates": {}}
    pending = [(path, None) for path in paths]
    while pending:
        path, expected = pending.pop()
        if path in history["paths"]:
            if expected is not None and history["paths"][path] != expected:
                raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
            continue
        manifest = _load_task_manifest(work_dir, path)
        digest = stable_hash(manifest)
        if expected is not None and digest != expected:
            raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
        history["paths"][path] = digest
        tier = manifest.get("execution_contract", {}).get("review_tier")
        if manifest.get("pass_kind") != "review" or (tier != "strong" and not audit_all_review_routes):
            raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
        source = work_dir / manifest["source_artifact"]
        if source.resolve() != source or not source.is_relative_to(work_dir):
            raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
        construction = {} if audit_all_review_routes else None
        # Core split sources are exact serialized Segment JSONL. The generic
        # reader can infer neighbors at blank seams; that is not their original
        # authored context and must never replace the manifest-bound values.
        if (manifest.get("review_split") or {}).get("depth", 0):
            segments = [Segment(**row) for row in _read_jsonl(source)]
            if construction is not None:
                construction = {s.id: {"scope": "manifest_serialized", "previous": "serialized_bound",
                                       "next": "serialized_bound"} for s in segments}
        else:
            # Capture the actual reader's construction, not a guess from the
            # resulting strings (an explicit neighbor can equal an inferred one).
            segments = read_segments(source, context_provenance=construction)
        if (len(segments) != manifest["records"]
                or stable_hash_sequence(asdict(s) for s in segments) != manifest["source_fingerprint"]):
            raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
        if construction is not None:
            history.setdefault("context_construction", {}).update(
                (id(segment), construction[segment.id]) for segment in segments)
        route_kind = "strong" if tier == "strong" else "triage" if tier == "triage" else "unspecified_review"
        history["route_counts"][route_kind] += 1
        if tier != "strong":
            # The historical manifest binds the tier and candidate, not the
            # collector's sampling/risk/context policy. An OK alone cannot
            # establish that escalation was unnecessary under that policy.
            history["manifests"][digest] = {s.id: s for s in segments}
            for segment in segments:
                history.setdefault("unproven_policy_candidates", {}).setdefault(segment.id, []).append(segment)
            continue
        _review_admission(work_dir, segments, routing, stage="review", require_receipts=True)
        by_id = {s.id: s for s in segments}
        history["manifests"][digest] = by_id
        for segment in segments:
            scope = _dialogue_tone_scope(_bound_result(segment))
            if scope is not None:
                key = (segment.metadata[REVIEW_STATE_KEY]["queue_receipt"], segment.id)
                if key in history["scopes"] and history["scopes"][key] != scope:
                    raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
                history["scopes"][key] = scope
        for key in {s.metadata[REVIEW_STATE_KEY]["queue_receipt"] for s in segments}:
            receipt = json.loads(_review_receipt_path(work_dir, key).read_bytes())
            if receipt.get("predecessor_manifest"):
                pending.append((work_dir / receipt["predecessor_manifest"], receipt["predecessor"]))
        # A predecessor may never have started. Do not synthesize its terminal
        # receipt through the legacy imported-wave upgrade path.
        waves = {task["wave"] for task in manifest["tasks"]}
        if not all(_wave_receipt_path(work_dir, manifest,
                                     [t for t in manifest["tasks"] if t["wave"] == wave], wave).is_file()
                   for wave in waves):
            continue
        _imported_native_waves(work_dir, path, manifest)
        chain = _load_review_split_chain(work_dir, path, _native_control_plan_fingerprint(manifest))
        if chain is not None:
            # A sealed failed-subset split is preserved review evidence, not a
            # reason to discard every OK in its root. Use the normal merged
            # reader so cumulative semantic ordinals remain exactly as collected.
            descendants = [work_dir / relative for relative in chain["manifests"][1:]]
            sealed = True
            for child_path in descendants:
                child = _load_task_manifest(work_dir, child_path)
                if (child.get("route_binding") != manifest.get("route_binding")
                        or child.get("execution_contract", {}).get("review_tier") != tier):
                    raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
                child_waves = {task["wave"] for task in child["tasks"]}
                if not all(_wave_receipt_path(work_dir, child,
                        [task for task in child["tasks"] if task["wave"] == wave], wave).is_file()
                           for wave in child_waves):
                    sealed = False
                    break
                _imported_native_waves(work_dir, child_path, child)
            if not sealed:
                continue
            pending.extend((child_path, None) for child_path in descendants)
        # The standard reader validates immutable task/shard/provenance bindings;
        # its only output goes to disposable scratch, never the checkpoint.
        with TemporaryDirectory() as directory:
            merged = Path(directory) / "verdicts.jsonl"
            merge_native_pass(work_dir, segments, merged, manifest_path=path)
            for native in _read_jsonl(merged):
                if native["status"] == "success" and _compact_verdict(native["text"]).verdict is ReviewVerdict.OK:
                    history["approvals"].setdefault(native["target_id"], []).append(
                        (by_id[native["target_id"]], manifest["route_binding"], native))
    return history


def _proof_failure(diagnostics, reason):
    if diagnostics is not None:
        diagnostics.add(reason)


def _proof_identity_failures(row, before, diagnostics):
    for name in ("source", "text", "candidate_generation", "candidate_digest", "translator"):
        if getattr(row, name) != getattr(before, name):
            _proof_failure(diagnostics, "candidate_" + name + "_mismatch")
    for name in ("content_provenance", "content_provenance_lineage", "delivery_context_fingerprint", "packaged_draft_review"):
        if row.metadata.get(name) != before.metadata.get(name):
            _proof_failure(diagnostics, "metadata_" + name + "_mismatch")


def _historical_dialogue_tone_input(row, history, *, diagnostics=None):
    matches = []
    if not history["approvals"].get(row.segment_id):
        _proof_failure(diagnostics, "no_sealed_ok_review_for_target")
    for segment, binding, native in history["approvals"].get(row.segment_id, ()):
        before = _bound_result(segment)
        scope = _dialogue_tone_scope(before)
        if (scope is None or _dialogue_tone_scope(row) != scope or row.source != before.source
                or row.text != before.text or row.candidate_generation != before.candidate_generation
                or row.candidate_digest != before.candidate_digest or row.translator != before.translator
                or row.reviewer != binding["provider"]
                or any(row.metadata.get(k) != before.metadata.get(k)
                       for k in ("content_provenance", "content_provenance_lineage"))):
            _proof_identity_failures(row, before, diagnostics)
            if scope is None or _dialogue_tone_scope(row) != scope:
                _proof_failure(diagnostics, "dialogue_scope_mismatch")
                before_scope, after_scope = scope or {}, _dialogue_tone_scope(row) or {}
                for field in ("kind", "provider", "model", "fallback_provider", "fallback_model", "generation",
                              "archive_sha256", "max_calls", "model_replans", "previous_binding", "authorization"):
                    if before_scope.get(field) != after_scope.get(field):
                        _proof_failure(diagnostics, "dialogue_scope_" + field + "_mismatch")
            if row.reviewer != binding["provider"]:
                _proof_failure(diagnostics, "reviewer_route_mismatch")
            if any(row.metadata.get(k) != before.metadata.get(k)
                   for k in ("content_provenance", "content_provenance_lineage")):
                _proof_failure(diagnostics, "content_provenance_mismatch")
            continue
        models = {scope["provider"]: scope["model"], scope["fallback_provider"]: scope["fallback_model"]}
        if (_dialogue_tone_route(before, scope, "review", models, None) != binding["provider"]
                or models.get(binding["provider"]) != binding["model"]):
            _proof_failure(diagnostics, "original_route_policy_mismatch")
            continue
        expected = AttemptRecord(
            "review", binding["provider"], "approved", model=binding["model"],
            candidate_generation=before.candidate_generation,
            ordinal=judge_calls(before.attempts, binding["provider"], model=binding["model"], stage_prefix="review")
                    + int(native.get("native_review_attempts", native.get("semantic_attempts", 1))),
        )
        if row.attempts == [*before.attempts, expected]:
            matches.append(segment)
        else:
            _proof_failure(diagnostics, "attempt_history_mismatch")
    if len(matches) != 1:
        if len(matches) > 1:
            _proof_failure(diagnostics, "ambiguous_original_dialogue_evidence")
        raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
    return matches[0]


def _historical_review_approval_input(row, history, *, diagnostics=None):
    if _dialogue_tone_scope(row) is not None:
        return _historical_dialogue_tone_input(row, history, diagnostics=diagnostics)
    matches = []
    if not history["approvals"].get(row.segment_id):
        _proof_failure(diagnostics, "no_sealed_ok_review_for_target")
    for segment, binding, native in history["approvals"].get(row.segment_id, ()):
        expected = _bound_result(segment)
        if (expected.metadata.get(_SAME_MODEL_FALLBACK)
                or not binding.get("model") or not binding.get("provider")):
            _proof_failure(diagnostics, "advisory_or_missing_original_route")
            continue
        packaged = expected.metadata.get(_PACKAGED_DRAFT_REVIEW)
        if packaged:
            if packaged.get("kind") == "primary-fallback":
                models = {packaged["provider"]: packaged["model"], packaged["rewrite_provider"]: packaged["model"],
                          packaged["fallback_provider"]: packaged["fallback_model"]}
                if (_primary_fallback_route(expected, packaged, "review", models, None) != binding["provider"]
                        or models.get(binding["provider"]) != binding["model"]):
                    _proof_failure(diagnostics, "original_route_policy_mismatch")
                    continue
            elif packaged.get("kind") or (packaged.get("provider"), packaged.get("model")) != (binding["provider"], binding["model"]):
                _proof_failure(diagnostics, "unsupported_packaged_scope" if packaged.get("kind")
                               else "packaged_route_binding_mismatch")
                continue
        verdict = _compact_verdict(native["text"])
        expected.attempts.append(AttemptRecord(
            "review", binding["provider"], "approved", issues=list(verdict.issues), model=binding["model"],
            candidate_generation=expected.candidate_generation,
            ordinal=judge_calls(expected.attempts, binding["provider"], model=binding["model"], stage_prefix="review")
                    + int(native.get("native_review_attempts", native.get("semantic_attempts", 1))),
        ))
        expected.metadata["review_category"] = review_category(segment)
        if packaged:
            _approve_packaged_draft(expected, binding["provider"], binding["model"])
        else:
            expected.status, expected.reviewer = "reviewed", binding["provider"]
            expected.review_outcome, expected.acceptance_authority = "approved", "reviewer"
            expected.metadata["review_tier"] = "strong"
        if expected.to_dict() == row.to_dict():
            matches.append(segment)
        else:
            _proof_identity_failures(row, expected, diagnostics)
            for name in ("status", "reviewer", "review_outcome", "acceptance_authority", "attempts", "errors", "metadata"):
                if getattr(row, name) != getattr(expected, name):
                    _proof_failure(diagnostics, "result_" + name + "_mismatch")
    if not matches or any(_approval_context(segment) != _approval_context(matches[0]) for segment in matches[1:]):
        if matches:
            _proof_failure(diagnostics, "incomparable_original_contexts")
        raise ValueError("E_NATIVE_REVIEW_ORIGINAL_CONTEXT_UNPROVEN")
    return matches[0]


def _historical_review_approval_current_input(row, history, current, *, current_source_verified=False,
                                             diagnostics=None):
    """Retain only authority proven against the immutable original strong scope."""
    original = _historical_review_approval_input(row, history, diagnostics=diagnostics)
    return original, _current_context_applicable(
        original, current, sealed_source_scope=True, current_source_verified=current_source_verified,
    )


def audit_review_approval_provenance(work_dir, rows, current_segments, *, lineage_manifests=(), routing,
                                    current_source=None):
    """Read explicit original evidence; never rewrite a legacy receipt or approve anew."""
    history = _dialogue_tone_history(work_dir, lineage_manifests, routing, audit_all_review_routes=True)
    current = {segment.id: segment for segment in current_segments}
    current_construction = {}
    if current_source is not None:
        if current_source.resolve() != current_source or not current_source.is_relative_to(work_dir.resolve()):
            raise ValueError("E_NATIVE_REVIEW_CURRENT_CONTEXT_INPUT_INVALID")
        bound_current = read_segments(current_source, context_provenance=current_construction)
        if (len(bound_current) != len(current)
                or any(s.id not in current or _approval_context(s) != _approval_context(current[s.id])
                       for s in bound_current)):
            raise ValueError("E_NATIVE_REVIEW_CURRENT_CONTEXT_INPUT_INVALID")
    counts, changed_fields = Counter(), Counter()
    proof_failures = Counter()
    metadata_changes, construction_counts, construction_pairs, identity_counts = Counter(), Counter(), Counter(), Counter()
    candidate_histories, approved_targets, reconstructed_targets, hold_reasons = {}, set(), set(), {}

    def held(target, reasons):
        if target in current:
            hold_reasons.setdefault(target, set()).update(reasons)
    original_targets = {target for segments in history["manifests"].values() for target in segments}
    for row in rows:
        segment = current.get(row.segment_id)
        if (segment is not None and segment.source == row.source
                and type(row.candidate_generation) is int and row.candidate_generation > 0
                and row.candidate_digest == stable_hash(row.text)):
            candidate_histories.setdefault(row.segment_id, set()).add(stable_hash(row.to_dict()))
        if row.status != "reviewed" or row.acceptance_authority != "reviewer":
            counts["not_reviewer_approved"] += 1
            held(row.segment_id, {"not_reviewer_approved"})
            continue
        state, receipt = _review_approval_state(work_dir, row, segment=segment)
        if segment is None or segment.source != row.source:
            counts["held_missing_or_changed_target"] += 1
            held(row.segment_id, {"held_missing_or_changed_target"})
            continue
        if state in {"legacy_context_held", "context_mismatch_held"}:
            diagnostics = set()
            try:
                original, applicable = _historical_review_approval_current_input(
                    row, history, segment, current_source_verified=current_source is not None, diagnostics=diagnostics,
                )
                if state == "context_mismatch_held" and receipt["context"] != _approval_context(original):
                    _proof_failure(diagnostics, "original_receipt_context_mismatch")
                    raise ValueError("E_NATIVE_REVIEW_ORIGINAL_CONTEXT_UNPROVEN")
            except ValueError:
                counts["held_unprovable_original_context"] += 1
                # Non-strong policy gaps may overlap a different strong lineage's
                # scope/history mismatch. Count only the same bound candidate,
                # never another target's equal wording or an inferred policy.
                for candidate in history.get("unproven_policy_candidates", {}).get(row.segment_id, ()):
                    mismatches = set()
                    _proof_identity_failures(row, _bound_result(candidate), mismatches)
                    if not mismatches:
                        diagnostics.discard("no_sealed_ok_review_for_target")
                        diagnostics.add("original_non_strong_acceptance_policy_unbound")
                        break
                if "no_sealed_ok_review_for_target" in diagnostics:
                    diagnostics.add("target_present_without_sealed_ok" if row.segment_id in original_targets
                                    else "target_absent_from_original_manifests")
                diagnostics = diagnostics or {"original_proof_validation_error"}
                proof_failures.update(diagnostics)
                held(row.segment_id, diagnostics)
                continue
            original_context = _approval_context(original)
            reconstructed_targets.add(row.segment_id)
            current_context = _approval_context(segment)
            original_build = history.get("context_construction", {}).get(id(original), {})
            current_build = current_construction.get(segment.id, {})
            for side, construction in (("original", original_build), ("current", current_build)):
                for field in ("scope", "previous", "next"):
                    construction_counts[side + "." + field + "." + construction.get(field, "unverified_caller_input")] += 1
            for field in ("previous", "next"):
                if original_context[field] != current_context[field]:
                    construction_pairs[field + "." + original_build.get(field, "unknown") + ".to."
                                       + current_build.get(field, "unverified_caller_input")] += 1
            missing = object()
            for field in ("id", "source", "source_location", "file", "storage_role", "display_binding_id", "display_projection_of"):
                before = getattr(original, field) if field in {"id", "source"} else original.metadata.get(field, missing)
                after = getattr(segment, field) if field in {"id", "source"} else segment.metadata.get(field, missing)
                state = ("absent_both" if before is missing and after is missing else
                         "missing_one_side" if before is missing or after is missing else
                         "equal" if before == after else "changed")
                identity_counts[field + "." + state] += 1
            if not applicable:
                counts["held_original_context_mismatch"] += 1
                changed_fields.update(key for key in original_context if original_context[key] != current_context.get(key))
                metadata_changes.update(_context_metadata_changes(original, segment))
                held(row.segment_id, {"held_original_context_mismatch"})
            else:
                counts["original_review_context_proven"] += 1
                approved_targets.add(row.segment_id)
        else:
            counts[state] += 1
            if state == "valid":
                approved_targets.add(row.segment_id)
            else:
                held(row.segment_id, {state})
    # These are occurrence/target partitions, not source-string work estimates.
    # A held history is positive candidate evidence, not proof of untranslated text.
    pending = current.keys() - approved_targets
    held_targets = pending & candidate_histories.keys()
    remaining_reasons, reason_combinations = Counter(), Counter()
    for target in pending:
        reasons = hold_reasons.get(target, {"no_bound_candidate_history"})
        remaining_reasons.update(reasons)
        reason_combinations["|".join(sorted(reasons))] += 1
    return {"counts": dict(counts), "changed_context_fields": dict(changed_fields),
            "original_proof_failure_counts": dict(proof_failures),
            "remaining_hold_reason_counts": dict(remaining_reasons),
            "remaining_hold_reason_combinations": dict(reason_combinations),
            "target_partition": {"current_targets": len(current), "approved_targets": len(approved_targets),
                                 "held_candidate_targets": len(held_targets),
                                 "missing_bound_candidate_history_targets": len(pending) - len(held_targets)},
            "pending_semantic_obligations": {
                "unresolved_targets": len(pending),
                "existing_candidate_history_targets": len(held_targets),
                "candidate_identity_validated_history_records": sum(len(candidate_histories[target]) for target in held_targets),
                "reconstructed_original_review_targets": len(pending & reconstructed_targets),
                "new_semantic_call_requirement": "not_established_by_provenance_audit",
                "untranslated_target_count": None,
            },
            "changed_context_metadata_fields": dict(metadata_changes),
            "context_construction_counts": dict(construction_counts),
            "changed_adjacency_construction_pairs": dict(construction_pairs),
            "physical_source_identity_field_counts": dict(identity_counts),
            "current_context_input": "source_reader_verified" if current_source is not None else "unverified_caller_input",
            "original_review_route_counts": dict(history["route_counts"]),
            "original_manifests_validated": len(history["paths"]), "receipts_rewritten": 0,
            "model_calls": 0, "dispatch_ready": False}


def _dialogue_tone_approval_scope(work_dir, segment, row, receipts, history):
    """Trace collector-sealed scope versions back to the immutable packaged group."""
    original = _dialogue_tone_scope(_bound_result(segment))
    scope = _dialogue_tone_scope(row)
    if original is None or scope is None or row.candidate_generation < original["generation"]:
        return False
    if scope == original and "dialogue_tone_queue_receipt" not in row.metadata:
        return True
    historical = "dialogue_tone_queue_receipt" not in row.metadata
    if historical:
        successor_input = _historical_dialogue_tone_input(row, history)
        key = successor_input.metadata[REVIEW_STATE_KEY]["queue_receipt"]
    else:
        try:
            approval = json.loads(_review_approval_path(
                work_dir, row.segment_id, row.source, row.candidate_generation, row.candidate_digest,
            ).read_bytes())
        except (OSError, ValueError):
            return False
        if not isinstance(approval, dict) or approval.get("dialogue_tone_binding") != stable_hash(row.to_dict()):
            return False
        key = row.metadata["dialogue_tone_queue_receipt"]
    origin = segment.metadata[REVIEW_STATE_KEY]["queue_receipt"]
    lineage, seen = [], set()
    while key != origin:
        if not isinstance(key, str) or key in seen:
            return False
        seen.add(key)
        if key not in receipts:
            try:
                receipt = json.loads(_review_receipt_path(work_dir, key).read_bytes())
            except (OSError, ValueError):
                return False
            if (not isinstance(receipt, dict) or stable_hash(receipt) != key
                    or receipt.get("schema") != "parr0t.native-review-queue.v1"
                    or receipt.get("route") not in _REVIEW_PARENTS):
                return False
            receipts[key] = receipt
        receipt = receipts[key]
        entries = receipt.get("entries")
        entry = entries.get(segment.id) if isinstance(entries, dict) else None
        if not isinstance(entry, dict):
            return False
        successor = entry.get("dialogue_tone_scope") or history["scopes"].get((key, segment.id))
        if not isinstance(successor, dict):
            return False
        lineage.append((successor, receipt.get("predecessor"), entry.get("parent")))
        key = entry.get("parent")
    expected = original
    for successor, predecessor, parent in reversed(lineage):
        if successor != expected:
            model = successor.get("model")
            if (not isinstance(model, str) or not model or not isinstance(predecessor, str)
                    or successor != _dialogue_tone_replanned_scope(expected, model, predecessor)):
                return False
            if historical:
                predecessor_input = history["manifests"].get(predecessor, {}).get(segment.id)
                if (predecessor_input is None
                        or predecessor_input.metadata[REVIEW_STATE_KEY]["queue_receipt"] != parent
                        or _dialogue_tone_scope(_bound_result(predecessor_input)) != expected):
                    raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED")
        expected = successor
    return scope == expected


def _expand_dialogue_tone_approvals(work_dir, binding, archive_sha256, source, accept_paths, output,
                                   *, config, target_language, engine_controls, lineage_manifests=(), **integrity):
    if output.exists() or engine_controls is None:
        raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    initial = read_segments(source / "strong-input.json")
    proof = json.loads((source / "tone-groups.json").read_bytes())
    if (not initial or proof.get("archive_sha256") != archive_sha256
            or proof.get("result_sha256") != binding["result_sha256"]):
        raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    _review_admission(work_dir, initial, config["routing"], stage="review")
    receipt = _review_receipt_path(work_dir, initial[0].metadata[REVIEW_STATE_KEY]["queue_receipt"])
    if json.loads(receipt.read_bytes()).get("predecessor") != stable_hash(proof):
        raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    reps = {segment.id: segment for segment in initial}
    approved = {}
    receipts = {}
    try:
        history = _dialogue_tone_history(work_dir, lineage_manifests, config["routing"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED") from exc
    for path in accept_paths:
        for row in read_translation_results(path):
            segment = reps.get(row.segment_id)
            if segment is None or row.source != segment.source:
                raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
            if "dialogue_tone_queue_receipt" not in row.metadata and row.metadata.get("dialogue_tone_manifest"):
                try:
                    _dialogue_tone_history(work_dir, [work_dir / row.metadata["dialogue_tone_manifest"]],
                                           config["routing"], history)
                except (OSError, KeyError, TypeError, ValueError) as exc:
                    raise ValueError("E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED") from exc
            if _review_approval_state(work_dir, row)[0] == "legacy_context_held":
                _historical_dialogue_tone_input(row, history)
            elif not _approved_package_row(work_dir, row, {}):
                raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
            if not _dialogue_tone_approval_scope(work_dir, segment, row, receipts, history):
                raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
            prior = approved.get(row.segment_id)
            if prior is not None and prior.candidate_generation == row.candidate_generation and prior.text != row.text:
                raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
            if prior is None or prior.candidate_generation < row.candidate_generation:
                approved[row.segment_id] = row
    aliases = {alias: key for key, members in proof["groups"].items() if key in approved
               for alias in members if alias != key}
    base = {row.segment_id: row for row in read_translation_results(work_dir / binding["result"])
            if row.segment_id in aliases}
    copied = []
    approval_contexts = []
    for segment in read_segments(work_dir / binding["inventory"]):
        if segment.id not in aliases:
            continue
        old, ref = base.get(segment.id), reps[aliases[segment.id]]
        reviewed = approved[ref.id]
        if (old is None or not _reviewed_display_operand(segment) or not _approved_package_row(work_dir, old, {})
                or old.source != segment.source or segment.source != ref.source
                or old.text != ref.metadata[CANDIDATE_METADATA_KEY]["text"]
                or engine_controls.findall(segment.source) != engine_controls.findall(reviewed.text)
                or target_language_review_reasons(reviewed.text, target_language, segment.metadata)
                or validate_integrity(segment, reviewed.text, **integrity)):
            raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
        copied.append(replace(
            reviewed, segment_id=segment.id, attempts=old.attempts,
            candidate_generation=old.candidate_generation + 1,
            metadata={**reviewed.metadata, "review_independence": "exact_context_group",
                      "reviewed_representative": ref.id, "representative_generation": reviewed.candidate_generation},
        ))
        approval_contexts.append(segment)
    if len(copied) != len(aliases):
        raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
    output.mkdir(parents=True)
    write_results(output / "accepted.json", copied)
    _lock_review_approvals(work_dir, copied, contexts=approval_contexts,
                           provenance={"kind": "exact_context_group", "archive_sha256": archive_sha256})
    return {"approved_groups": len(approved), "added_positions": len(copied),
            "awaiting_groups": len(reps) - len(approved)}


def _capped_confirmation_ids(
    segments: list[Segment], queue_routes: dict[str, str], provider: str,
    routing: dict[str, Any], route_models: dict[str, str],
) -> set[str]:
    model = route_models.get(provider)
    limit = routing.get("review_attempt_limits", {}).get(provider)
    if not model or limit is None:
        return set()
    capped = set()
    for segment in segments:
        if queue_routes.get(segment.id) != "confirmation":
            continue
        result = _bound_result(segment)
        if (not result.metadata.get(_PACKAGED_DRAFT_REVIEW)
                and _review_model_call_counts(result, model, route_models)[0] >= limit):
            capped.add(segment.id)
    return capped


def _round_limited_rewrite(
    segment: Segment, provider: str, model: str, routing: dict[str, Any], route_models: dict[str, str],
) -> bool:
    result = _bound_result(segment)
    last = _last_review_attempt(result)
    if not model or not last or last.status not in {"rewrite", "approved"}:
        return False
    rewrites = [a for a in result.attempts if a.stage.startswith("review-rewrite") and a.operational is not True]
    completed = [a for a in rewrites if a.status == "success"]
    if (not result.metadata.get("rewrite_issues") or len(completed) != routing.get("review_max_rounds", 2) - 1
            or not any(a.provider == provider and a.model == model
                       and a.candidate_generation < result.candidate_generation for a in completed)):
        return False
    limits = [limit for route, limit in routing.get("review_attempt_limits", {}).items()
              if route_models.get(route) == model]
    if not limits:
        return True
    spent, _, _ = _review_model_call_counts(result, model, route_models)
    return spent < min(limits)


def _lock_review_approvals(work_dir: Path, results: list[TranslationResult], *, contexts,
                           provenance: dict[str, Any], collector_decisions=None) -> None:
    from .store import exclusive_file_lock

    if not results:
        return
    contexts = {segment.id: segment for segment in contexts}
    with exclusive_file_lock(work_dir / _REVIEW_APPROVALS / ".issuance.lock",
                             issue_code="E_NATIVE_REVIEW_APPROVAL_BUSY", blocking=True):
        for result in results:
            segment = contexts.get(result.segment_id)
            if (segment is None or segment.source != result.source or result.status != "reviewed"
                    or result.acceptance_authority != "reviewer" or result.candidate_digest != stable_hash(result.text)
                    or not provenance.get("kind")):
                raise ValueError("E_NATIVE_REVIEW_APPROVAL_CONTEXT_REQUIRED")
            context = _approval_context(segment)
            result_digest = stable_hash(result.to_dict())
            receipt = {"schema": "parr0t.native-review-approval.v2",
                "candidate": {"target_id": result.segment_id,
                    "source_sha256": hashlib.sha256(result.source.encode("utf-8")).hexdigest(),
                    "generation": result.candidate_generation, "digest": result.candidate_digest},
                "context": context, "provenance": provenance, "result_sha256": result_digest,
                **({"dialogue_tone_binding": result_digest} if _dialogue_tone_scope(result) else {})}
            decision = (collector_decisions or {}).get(result.segment_id)
            if decision is not None:
                receipt["collector_decision"] = {**decision, "result_sha256": result_digest, "context": context}
            if provenance.get("review_tier") == "triage" and not _triage_decision_valid(receipt):
                raise ValueError("E_NATIVE_TRIAGE_DECISION_REQUIRED")
            receipt["receipt_sha256"] = stable_hash(receipt)
            path = _review_approval_path(work_dir, result.segment_id, result.source,
                                         result.candidate_generation, result.candidate_digest)
            if path.exists():
                state, existing = _review_approval_state(work_dir, result, segment=segment)
                if state == "legacy_context_held":
                    raise ValueError("E_NATIVE_REVIEW_APPROVAL_CONTEXT_HELD")
                if state != "valid" or existing != receipt:
                    raise ValueError("E_NATIVE_REVIEW_APPROVAL_RECEIPT_IMMUTABLE")
            else:
                _atomic_json(path, receipt)


def collect_reviewed_candidates(
    work_dir: Path, source: Path, result_paths: list[Path], destination: Path,
    *, glossary: list[Any] | None = None, extra_patterns: list[str] | None = None,
    max_length_ratio: float = 4.0, target_language: str = "",
    default_source_language: str | None = None,
) -> dict[str, Any]:
    """Join disjoint approved results in the original order, without reviewing again."""
    require_control_plane_ready(work_dir)
    work_dir = work_dir.resolve()
    for path in (source, destination, *result_paths):
        path.resolve().relative_to(work_dir)
    # The independent inventory remains authoritative after an old execution
    # contract has been superseded; do not regenerate any completed pass.
    require_inventory_attestation(work_dir, source)
    segments = read_segments(source)
    by_id = {s.id: s for s in segments}
    results = {}
    for path in result_paths:
        if destination.resolve() == path.resolve():
            raise ValueError("E_NATIVE_REVIEW_OUTPUT_INVALID")
        for result in read_translation_results(path):
            source_segment = by_id.get(result.segment_id)
            strong = result.metadata.get("review_tier") in {"strong", "strong_pending"}
            stages = {"review", "review-confirm", "review-grace-retry", "review-refusal-retry"}
            if not strong:
                stages |= {"review-triage", "review-triage-confirm", "review-triage-grace-retry",
                           "review-triage-refusal-retry"}
            approved = any(a.stage in stages and a.status == "approved" and
                           a.candidate_generation == result.candidate_generation
                           for a in result.attempts)
            if (source_segment is None or result.segment_id in results or
                    result.source != source_segment.source or result.status != "reviewed" or
                    result.acceptance_authority != "reviewer" or not approved or
                    result.candidate_digest != stable_hash(result.text) or
                    target_language_review_reasons(
                        result.text, target_language, source_segment.metadata
                    ) or
                    validate_integrity(source_segment, result.text, glossary or [],
                        extra_patterns=extra_patterns, max_length_ratio=max_length_ratio,
                        default_source_language=default_source_language)):
                raise ValueError("E_NATIVE_REVIEW_ACCEPTED_RESULT_INVALID")
            results[result.segment_id] = result
    ordered = [results[s.id] for s in segments if s.id in results]
    # A new standard result artifact; no queue entries or history are reset.
    payload = {"results": [item.to_dict() for item in ordered]}
    if destination.exists():
        if json.loads(destination.read_text(encoding="utf-8-sig")) != payload:
            raise ValueError("E_NATIVE_REVIEW_OUTPUT_ALREADY_EXISTS")
    else:
        _atomic_json(destination, payload)
    return {"reviewed": len(ordered), "unresolved": len(segments)-len(ordered),
            "records": len(segments), "artifact": destination.relative_to(work_dir).as_posix()}


def _reviewed_display_operand(segment: Segment) -> bool:
    from hashlib import sha256

    meta = segment.metadata
    evidence = meta.get("display_scope_evidence") or {}
    if (meta.get("display_binding_id") != segment.id or meta.get("storage_role") != "display_value"
            or evidence.get("kind") != "positive_display_binding"
            or evidence.get("source_sha256") != sha256(segment.source.encode("utf-8")).hexdigest()):
        return False
    return not meta.get("display_projection_of")


def _delivery_context_key(segment: Segment):
    meta = segment.metadata
    policy = meta.get("delivery_context")
    if not isinstance(policy, dict) or not isinstance(policy.get("role"), str) or not policy["role"]:
        return None
    role, mode = policy["role"], policy.get("mode")
    if mode not in {"role_only", "adjacent"}:
        return None
    if mode == "adjacent" and not (segment.previous or segment.next):
        return None
    authority = tuple(meta.get("terminology_concept_ids") or ())
    source_authority = meta.get("source_language_authority")
    context = () if mode == "role_only" else (segment.speaker, segment.scene, segment.previous, segment.next)
    return (
        segment.source, role, mode, context, meta.get("text_type"), meta.get("ui_slot_role"),
        authority, stable_hash(source_authority) if source_authority else "",
        stable_hash(meta.get("parr0t_focused_context")) if meta.get("parr0t_focused_context") else "",
    )


def _reuse_exact_delivery_context(segments, selected, excluded, *, engine_controls, target_language, integrity):
    seeds = {}
    for target, row in selected.items():
        if target in excluded:
            continue
        segment = segments[target]
        key = _delivery_context_key(segment)
        if (key is None or row.metadata.get("delivery_context_fingerprint") != stable_hash(key)
                or not _reviewed_display_operand(segment) or not row.text.strip() or row.text == row.source):
            continue
        if key not in seeds:
            seeds[key] = row
        elif seeds[key] is not None and seeds[key].text != row.text:
            seeds[key] = None

    reused = {}
    origin_fingerprints = {}
    for target, segment in segments.items():
        if target in selected or target in excluded:
            continue
        seed = seeds.get(_delivery_context_key(segment))
        if seed is None or not _reviewed_display_operand(segment):
            continue
        if (engine_controls.findall(seed.text) != engine_controls.findall(segment.source)
                or target_language_review_reasons(seed.text, target_language, segment.metadata)
                or validate_integrity(segment, seed.text, **integrity)):
            continue
        if seed.segment_id not in origin_fingerprints:
            origin_fingerprints[seed.segment_id] = stable_hash(seed.to_dict())
        reused[target] = TranslationResult(
            segment_id=target, source=segment.source, text=seed.text, translator=seed.translator,
            status="accepted_unreviewed", candidate_generation=1, candidate_digest=stable_hash(seed.text),
            acceptance_authority="user_policy", review_outcome="unresolved",
            metadata={"delivery_review_status": "not_approved", "delivery_inclusion_authority": "user",
                      "exact_context_reuse_from": seed.segment_id,
                      "exact_context_reuse_generation": seed.candidate_generation,
                      "exact_context_reuse_result_fingerprint": origin_fingerprints[seed.segment_id],
                      "delivery_context_fingerprint": seed.metadata["delivery_context_fingerprint"],
                      **{k: seed.metadata[k] for k in ("content_provenance", "content_provenance_lineage")
                         if k in seed.metadata}},
        )
    return reused


def _retain_delivery_frontier(frontiers, row, origin, ancestors=frozenset()):
    """Order only proven descendants; unrelated roots remain incomparable."""
    current = frontiers.setdefault(row.segment_id, [])
    if any(origin != old_origin and origin in old_ancestors for _, old_origin, old_ancestors in current):
        return
    current[:] = [entry for entry in current if entry[1] == origin or entry[1] not in ancestors]
    if not any(old_origin == origin and old == row for old, old_origin, _ in current):
        current.append((row, origin, ancestors))


def _approved_conflict_rank(row: TranslationResult) -> tuple[int, int, int, str]:
    """Rank verified v2 candidates by strong-tier approval, generation, attempts, and digest."""
    strong_approved = int(any(
        a.stage in {"review", "review-confirm", "review-grace-retry", "review-refusal-retry"}
        and a.status == "approved"
        and a.candidate_generation == row.candidate_generation
        for a in row.attempts
    ))
    return (strong_approved, int(row.candidate_generation), len(row.attempts), stable_hash(row.to_dict()))


def _delivery_frontier_selection(
    frontiers,
    retained=None,
    *,
    require_single_lineage=False,
    prefer_latest=False,
    resolved_out: set[str] | None = None,
):
    selected, incomparable = dict(retained or {}), set()
    def identity(row):
        candidate = (row.source, row.text, row.candidate_digest)
        return (*candidate, row.status, row.acceptance_authority)
    for target, entries in frontiers.items():
        if target in selected:
            # An explicitly selected immutable baseline is not a claim that
            # its candidate is newer than an unrelated historical branch.
            continue
        first = entries[0][0]
        key = identity(first)
        if (not require_single_lineage or len(entries) == 1) and all(identity(row) == key for row, _, _ in entries):
            selected[target] = first
        elif prefer_latest and not require_single_lineage:
            selected[target] = max((row for row, _, _ in entries), key=_approved_conflict_rank)
            if resolved_out is not None:
                resolved_out.add(target)
        else:
            incomparable.add(target)
    return selected, incomparable


def collect_locked_reviewed_text(
    work_dir: Path, source: Path, destination: Path, *, target_language: str,
    include_current_safe_drafts: bool = False, reopen_japanese_mixed: bool = False, **integrity: Any,
) -> dict[str, Any]:
    """Freeze locked approvals and, if authorized, safe current drafts for one local ZIP."""
    from hashlib import file_digest, sha256

    require_control_plane_ready(work_dir)
    if any(path.resolve() != path or not path.is_relative_to(work_dir) for path in (source, destination)):
        raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    state = require_inventory_attestation(work_dir, source)
    skip = state.get("user_display_skip")
    if not skip:
        raise ConfigurationError("E_REVIEWED_TEXT_DISPLAY_SKIP_REQUIRED")
    segments = {segment.id: segment for segment in read_segments(source)}
    approved_frontiers = {}
    kana_targets: set[str] = set()
    mixed_frontiers = {}
    rejected = 0
    engine_controls = integrity.pop("engine_controls", None)
    reuse_exact_context = integrity.pop("reuse_exact_context", False)
    prior_packages = integrity.pop("prior_packages", ())
    pending_output = integrity.pop("pending_output", None)
    retained_results = integrity.pop("retained_results", ())
    additional_approved_results = integrity.pop("additional_approved_results", ())
    resolve_conflicts = bool(integrity.pop("resolve_approved_conflicts_prefer_latest", False))
    propagate_by_source = bool(integrity.pop("propagate_approved_by_source", False))
    retained_approved = {}
    if retained_results:
        from .data_plane_task import _reviewed_package_binding

        for result_path in retained_results:
            if result_path.resolve() != result_path or not result_path.is_relative_to(work_dir):
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
            binding = _reviewed_package_binding(work_dir, result_path.with_suffix(".binding.json"))
            if (work_dir / binding["result"] != result_path or work_dir / binding["inventory"] != source
                    or binding.get("user_accepted")):
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
            baseline = read_translation_results(result_path)
            if len(baseline) != binding["reviewed"]:
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
            for row in baseline:
                segment = segments.get(row.segment_id)
                if (segment is None or row.segment_id in retained_approved or row.source != segment.source
                        or row.status != "reviewed" or not _approved_package_row(work_dir, row, {})
                        or target_language_review_reasons(row.text, target_language, segment.metadata)
                        or (engine_controls is not None
                            and engine_controls.findall(row.source) != engine_controls.findall(row.text))
                        or validate_integrity(segment, row.text, **integrity)):
                    raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
                retained_approved[row.segment_id] = row
    control_rejections = set()
    batches = work_dir / "batches"
    for path in sorted(batches.rglob("accepted.json")):
        if not path.is_relative_to(batches):
            raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
        if path.resolve() != path:
            raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
        for row in read_translation_results(path):
            segment = segments.get(row.segment_id)
            if (segment is None or row.source != segment.source or row.status != "reviewed"
                    or not _approved_package_row(work_dir, row, {})):
                continue
            if reopen_japanese_mixed and _has_rendered_japanese_kana(row.text):
                kana_targets.add(row.segment_id)
            reasons = target_language_review_reasons(row.text, target_language, segment.metadata)
            control_changed = (engine_controls is not None
                               and engine_controls.findall(row.source) != engine_controls.findall(row.text))
            problems = () if control_changed else validate_integrity(segment, row.text, **integrity)
            if reasons or control_changed or problems:
                if control_changed:
                    control_rejections.add(row.segment_id)
                if reopen_japanese_mixed and JAPANESE_MIXED_REASON in reasons:
                    row.metadata["rewrite_issues"] = rewrite_issue_codes(
                        ["formatting"] if control_changed else [], problems, language_risk=True,
                    )
                    _retain_delivery_frontier(mixed_frontiers, row, "approval:" + stable_hash(row.to_dict()))
                rejected += not control_changed
                continue
            _retain_delivery_frontier(approved_frontiers, row, "approval:" + stable_hash(row.to_dict()))
    for extra_path in additional_approved_results:
        if extra_path.resolve() != extra_path or not extra_path.is_relative_to(work_dir):
            raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
        for row in read_translation_results(extra_path):
            segment = segments.get(row.segment_id)
            if (segment is None or row.source != segment.source or row.status != "reviewed"
                    or not _approved_package_row(work_dir, row, {})
                    or target_language_review_reasons(row.text, target_language, segment.metadata)
                    or (engine_controls is not None
                        and engine_controls.findall(row.source) != engine_controls.findall(row.text))
                    or validate_integrity(segment, row.text, **integrity)):
                raise ConfigurationError("E_REVIEWED_TEXT_PACKAGE_INPUT")
            _retain_delivery_frontier(approved_frontiers, row, "approval:" + stable_hash(row.to_dict()))
    resolved_conflicts_set: set[str] = set()
    approved, conflicts = _delivery_frontier_selection(
        approved_frontiers,
        retained_approved,
        prefer_latest=resolve_conflicts,
        resolved_out=resolved_conflicts_set,
    )
    mixed, mixed_conflicts = _delivery_frontier_selection(mixed_frontiers, prefer_latest=resolve_conflicts)
    binding_path = destination.with_suffix(".binding.json")
    acceptance_path = destination.with_suffix(".acceptance.json")
    if destination.exists() or binding_path.exists() or destination == binding_path or destination.name == "accepted.json" or (
        (include_current_safe_drafts or propagate_by_source)
        and (acceptance_path.exists() or acceptance_path == destination)
    ):
        raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_ALREADY_EXISTS")
    if pending_output is not None and (pending_output in {source, destination, binding_path, acceptance_path}
            or pending_output.exists() or pending_output.suffix != ".json"
            or pending_output.resolve() != pending_output or not pending_output.is_relative_to(work_dir)):
        raise ValueError("E_REVIEWED_TEXT_PACKAGE_INPUT")
    mixed_output = destination.parent / "japanese-mixed-reopened" / "strong-input.jsonl"
    if reopen_japanese_mixed and mixed_output.exists():
        raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_ALREADY_EXISTS")

    drafts: dict[str, TranslationResult] = {}
    draft_conflicts: set[str] = set()
    draft_issues: Counter[str] = Counter()
    existing_candidates = set()
    draft_frontiers = {}
    if include_current_safe_drafts:
        if engine_controls is None:
            raise ConfigurationError("E_DELIVERY_SNAPSHOT_ENGINE_CONTROLS_REQUIRED")
        for row, origin, ancestors in _delivery_snapshot_candidates(work_dir, segments, approved.keys() | conflicts, draft_issues):
            if pending_output is not None:
                existing_candidates.add(row.segment_id)
            _retain_delivery_frontier(draft_frontiers, row, origin, ancestors)
        prior_targets = set()
        for row in _prior_package_candidates(work_dir, prior_packages):
            segment = segments.get(row.segment_id)
            if (segment is None or row.source != segment.source or not _reviewed_display_operand(segment)
                    or row.text == row.source or not row.text.strip()
                    or engine_controls.findall(row.source) != engine_controls.findall(row.text)
                    or target_language_review_reasons(row.text, target_language, segment.metadata)
                    or validate_integrity(segment, row.text, **integrity)):
                continue
            prior_targets.add(row.segment_id)
            frontier = approved_frontiers if row.status == "reviewed" else draft_frontiers
            _retain_delivery_frontier(frontier, row, "approval:" + stable_hash(row.to_dict()))
        approved, conflicts = _delivery_frontier_selection(
            approved_frontiers,
            retained_approved,
            prefer_latest=resolve_conflicts,
            resolved_out=resolved_conflicts_set,
        )
        drafts, draft_conflicts = _delivery_frontier_selection(draft_frontiers)
        rejected_targets = set()
        for target, row in drafts.items():
            segment = segments[target]
            if target in approved or target in conflicts:
                rejected_targets.add(target)
                continue
            if not _reviewed_display_operand(segment):
                draft_issues["unbound_display_operand"] += 1
                rejected_targets.add(target)
            elif (row.text == row.source or not row.text.strip()
                    or engine_controls.findall(row.source) != engine_controls.findall(row.text)
                    or target_language_review_reasons(row.text, target_language, segment.metadata)
                    or validate_integrity(segment, row.text, **integrity)):
                draft_issues["unsafe_or_unchanged_draft"] += 1
                rejected_targets.add(target)
        for target in rejected_targets:
            del drafts[target]
        drafts = {
            key: replace(row, status="accepted_unreviewed", acceptance_authority="user_policy",
                         review_outcome="unresolved", metadata={**row.metadata, "delivery_review_status": "not_approved",
                                                               "delivery_inclusion_authority": "user"})
            for key, row in drafts.items()
        }
        reuse_conflicts = conflicts | draft_conflicts
        retained = len(prior_targets & (approved.keys() | drafts.keys()))
        if reuse_exact_context:
            draft_issues["sdk_context_policy_required"] += sum(
                "delivery_context" not in segment.metadata and _reviewed_display_operand(segment)
                for segment in segments.values()
            )
        reused = _reuse_exact_delivery_context(
            segments, {**approved, **drafts}, reuse_conflicts, engine_controls=engine_controls,
            target_language=target_language, integrity=integrity,
        ) if reuse_exact_context else {}
        drafts.update(reused)
    propagated: dict[str, TranslationResult] = {}
    if propagate_by_source:
        propagated = _propagate_approved_by_source(
            segments,
            {**approved, **drafts},
            conflicts | draft_conflicts,
            engine_controls=engine_controls,
            target_language=target_language,
            integrity=integrity,
        )
        drafts.update(propagated)
    selected = {**approved, **drafts}
    rows = [selected[key] for key in segments if key in selected and key not in conflicts]
    remaining = []
    missing_with_candidates = 0
    if rows and pending_output is not None:
        claimed = set()
        for key, segment in segments.items():
            if (key in selected and key not in conflicts) or not _reviewed_display_operand(segment):
                continue
            if key in existing_candidates or key in conflicts:
                missing_with_candidates += 1
                continue
            group = _delivery_context_key(segment)
            if group is not None and group in claimed:
                continue
            if group is not None:
                claimed.add(group)
            remaining.append(segment)
        if remaining:
            _atomic_json(pending_output, {
                "schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                "segments": [asdict(segment) for segment in remaining],
            })
    if not rows:
        raise ConfigurationError("E_REVIEWED_TEXT_EMPTY")
    write_results(destination, rows)
    with destination.open("rb") as handle:
        result_digest = file_digest(handle, "sha256").hexdigest()
    binding = {
        "schema": "parr0t.reviewed-text-package-input.v1",
        "inventory": source.relative_to(work_dir).as_posix(),
        "inventory_fingerprint": state["primary_fingerprint"],
        "display_skip": skip,
        "result": destination.relative_to(work_dir).as_posix(),
        "result_sha256": result_digest,
        "reviewed": len(rows) - len(drafts),
    }
    if include_current_safe_drafts or propagate_by_source:
        binding["current_snapshot"] = True
        if reuse_exact_context or prior_packages or pending_output is not None:
            binding["require_selected_files"] = True
    if drafts:
        _atomic_json(acceptance_path, {
            "schema": "parr0t.integrity-snapshot-user-acceptance.v1",
            "inventory_fingerprint": binding["inventory_fingerprint"],
            "result_sha256": result_digest,
            "targets": {key: stable_hash(row.to_dict()) for key, row in drafts.items()},
        })
        binding.update(user_accepted=len(drafts), acceptance_receipt={
            "path": acceptance_path.relative_to(work_dir).as_posix(),
            "sha256": sha256(acceptance_path.read_bytes()).hexdigest(),
        })
    _atomic_json(binding_path, binding)
    reopened = []
    if reopen_japanese_mixed:
        for target, segment in segments.items():
            row = mixed.get(target)
            if row is None or target in mixed_conflicts or target in conflicts or target in approved:
                continue
            row.metadata.update({
                _JAPANESE_REOPEN: True, "review_tier": "strong_pending",
                "target_language_risk": [JAPANESE_MIXED_REASON],
                "strong_review_reasons": [JAPANESE_MIXED_REASON],
            })
            candidate = {"text": row.text, "generation": row.candidate_generation,
                         "digest": row.candidate_digest, "provider": row.translator}
            for key in ("content_provenance", "content_provenance_lineage"):
                if key in row.metadata:
                    candidate[key] = row.metadata[key]
            bound = replace(segment, metadata={**segment.metadata, CANDIDATE_METADATA_KEY: candidate})
            reopened.append(_pending_segment(bound, row))
        if reopened:
            _issue_review_queue(work_dir, reopened, "escalation", binding["inventory_fingerprint"], {})
            _atomic_jsonl(mixed_output, (asdict(row) for row in reopened))
    return {"reviewed": binding["reviewed"], "omitted_active": len(segments) - len(rows), "conflicts": len(conflicts),
            "integrity_rejections": rejected, "engine_control_rejections": len(control_rejections - approved.keys()),
            **({"retained_approved": len(retained_approved), "retained_alternative_targets": sum(
                any(row.candidate_digest != retained_approved[target].candidate_digest for row, _, _ in entries)
                for target, entries in approved_frontiers.items() if target in retained_approved)}
               if retained_results else {}),
            **({"accepted_unreviewed": len(drafts), "draft_conflicts": len(draft_conflicts),
                "draft_issue_counts": dict(draft_issues)} if include_current_safe_drafts else {}),
            **({"propagated_by_source": len(propagated)} if propagate_by_source else {}),
            **({"accepted_unreviewed": len(drafts)} if propagate_by_source and not include_current_safe_drafts else {}),
            **({"retained_previous_package_positions": retained} if include_current_safe_drafts and prior_packages else {}),
            **({"missing_workset": pending_output.relative_to(work_dir).as_posix() if remaining else None,
                "missing_workset_records": len(remaining),
                "missing_positions_with_existing_candidates": missing_with_candidates}
               if pending_output is not None else {}),
            **({"exact_context_reused": len(reused)} if include_current_safe_drafts and reuse_exact_context else {}),
            **({"approved_japanese_kana": len(kana_targets - approved.keys()),
                "japanese_mixed_reopened": len(reopened), "japanese_mixed_conflicts": len(mixed_conflicts),
                "review_queue": mixed_output.relative_to(work_dir).as_posix() if reopened else None}
               if reopen_japanese_mixed else {}),
            **({"resolved_conflicts": len(resolved_conflicts_set)} if resolve_conflicts else {}),
            "binding": binding_path.relative_to(work_dir).as_posix()}


def _propagate_approved_by_source(
    segments: dict[str, Segment],
    selected: dict[str, TranslationResult],
    excluded: set[str],
    *,
    engine_controls,
    target_language: str,
    integrity: dict[str, Any],
) -> dict[str, TranslationResult]:
    """Propagate verified v2-approved translations to identical active display targets as user_policy rows."""
    from hashlib import sha256

    by_src: dict[str, list[TranslationResult]] = {}
    by_fsp: dict[tuple[str, str, str], list[TranslationResult]] = {}
    by_sp: dict[tuple[str, str], list[TranslationResult]] = {}
    by_file: dict[tuple[str, str], list[TranslationResult]] = {}
    for target, row in selected.items():
        if target in excluded or row.status != "reviewed" or not row.text.strip() or row.text == row.source:
            continue
        seg = segments.get(target)
        if seg is None:
            continue
        file_name = str(seg.metadata.get("file", ""))
        by_src.setdefault(row.source, []).append(row)
        by_fsp.setdefault((row.source, file_name, seg.speaker), []).append(row)
        by_sp.setdefault((row.source, seg.speaker), []).append(row)
        by_file.setdefault((row.source, file_name), []).append(row)

    best_by_src = {k: max(v, key=_approved_conflict_rank) for k, v in by_src.items()}
    unambig_src = {k: best_by_src[k] for k, v in by_src.items() if len({r.text for r in v}) == 1}
    unambig_fsp = {k: max(v, key=_approved_conflict_rank) for k, v in by_fsp.items() if len({r.text for r in v}) == 1}
    unambig_sp = {k: max(v, key=_approved_conflict_rank) for k, v in by_sp.items() if len({r.text for r in v}) == 1}
    unambig_file = {k: max(v, key=_approved_conflict_rank) for k, v in by_file.items() if len({r.text for r in v}) == 1}

    has_target_scoped_glossary = any(
        getattr(entry, "target_ids", ()) for entry in (integrity.get("glossary") or ())
    )
    validation_cache: dict[tuple[Any, ...], bool] = {}
    origin_fingerprints: dict[str, str] = {}
    source_sha_cache: dict[str, str] = {}
    propagated: dict[str, TranslationResult] = {}

    for target, segment in segments.items():
        if target in selected or target in excluded or not segment.source.strip():
            continue
        meta = segment.metadata
        evidence = meta.get("display_scope_evidence") or {}
        src_sha = source_sha_cache.get(segment.source)
        if src_sha is None:
            src_sha = sha256(segment.source.encode("utf-8")).hexdigest()
            source_sha_cache[segment.source] = src_sha
        if (not isinstance(meta.get("display_binding_id"), str)
                or not meta.get("display_binding_id")
                or meta.get("storage_role") not in {"display_value", "display_text"}
                or evidence.get("kind") != "positive_display_binding"
                or evidence.get("source_sha256") != src_sha):
            continue
        seed = unambig_src.get(segment.source)
        if seed is None:
            if segment.source not in best_by_src:
                continue
            file_name = str(meta.get("file", ""))
            seed = (unambig_fsp.get((segment.source, file_name, segment.speaker))
                    or unambig_sp.get((segment.source, segment.speaker))
                    or unambig_file.get((segment.source, file_name))
                    or best_by_src[segment.source])
        if seed is None or not seed.text.strip() or seed.text == segment.source:
            continue
        src_auth = meta.get("source_language_authority")
        loc_auth = meta.get("localization_authority")
        cache_key = (
            segment.source,
            seed.text,
            meta.get("text_type"),
            tuple(meta.get("terminology_concept_ids") or ()),
            meta.get("ui_max_chars"),
            meta.get("ui_slot_role"),
            meta.get("ui_fixed_target_prefix"),
            meta.get("ui_fixed_target_suffix"),
            meta.get("target_language_exception"),
            meta.get("target_language_exception_evidence_sha256"),
            stable_hash(src_auth) if "source_language_authority" in meta else None,
            stable_hash(loc_auth) if "localization_authority" in meta else None,
            segment.id if has_target_scoped_glossary else None,
        )
        valid = validation_cache.get(cache_key)
        if valid is None:
            valid = not (
                (engine_controls is not None
                 and engine_controls.findall(segment.source) != engine_controls.findall(seed.text))
                or target_language_review_reasons(seed.text, target_language, meta)
                or validate_integrity(segment, seed.text, **integrity)
            )
            validation_cache[cache_key] = valid
        if not valid:
            continue
        origin_fp = origin_fingerprints.get(seed.segment_id)
        if origin_fp is None:
            origin_fp = stable_hash(seed.to_dict())
            origin_fingerprints[seed.segment_id] = origin_fp
        propagated[target] = TranslationResult(
            segment_id=target,
            source=segment.source,
            text=seed.text,
            status="accepted_unreviewed",
            candidate_generation=seed.candidate_generation,
            candidate_digest=stable_hash(seed.text),
            translator=seed.translator,
            acceptance_authority="user_policy",
            review_outcome="unresolved",
            metadata={
                **{k: seed.metadata[k] for k in ("content_provenance", "content_provenance_lineage")
                   if k in seed.metadata},
                "delivery_review_status": "not_approved",
                "delivery_inclusion_authority": "user",
                "exact_source_propagation_origin": seed.segment_id,
                "exact_source_propagation_origin_sha256": origin_fp,
            },
        )
    return propagated


def _prior_package_candidates(work_dir: Path, packages):
    from zipfile import ZipFile

    from .data_plane_task import _check_reviewed_text_archive, _package_user_approval_rows
    from .release_checkpoint import CHECKPOINT_NAME

    for archive, binding in packages:
        _check_reviewed_text_archive(work_dir, archive, binding)
        user_rows = _package_user_approval_rows(work_dir, binding)
        with ZipFile(archive) as package:
            ids = {entry["id"] for entry in json.loads(package.read(CHECKPOINT_NAME))["entries"]}
        for row in read_translation_results(work_dir / binding["result"]):
            if row.segment_id in ids and _approved_package_row(work_dir, row, user_rows):
                yield row


def _bound_delivery_snapshots(work_dir, issues, *, diagnostics=None, on_held_approval=None, approval_contexts=None,
                              origin_paths=None, historical_packages=None):
    """Traverse the existing locked approval and hash-bound package evidence."""
    from hashlib import file_digest
    from .data_plane_task import DATA_PLANE_TASK_SCHEMA, _package_user_approval_rows

    for path in sorted((work_dir / "batches").rglob("accepted.json")):
        try:
            if path.resolve() != path:
                raise ValueError("E_NATIVE_REVIEW_OUTPUT_INVALID")
            origin = {"kind": "approval_artifact", "path": path.relative_to(work_dir).as_posix()}
            for row in read_translation_results(path):
                if row.status != "reviewed" or row.acceptance_authority != "reviewer":
                    continue
                if origin_paths is not None:
                    origin_paths.setdefault("approval:" + stable_hash(row.to_dict()), origin)
                state, _ = _review_approval_state(work_dir, row,
                    segment=approval_contexts.get(row.segment_id) if approval_contexts is not None else None)
                if state == "valid":
                    yield row, True, origin
                elif on_held_approval is not None:
                    on_held_approval(row, state)
        except (OSError, KeyError, TypeError, ValueError, ConfigurationError):
            issues["unverified_approval_artifact"] += 1
    seen_packages = set()
    for path in sorted((work_dir / ".game-l10n/data-plane").rglob("task.json")):
        try:
            if path.resolve() != path:
                raise ValueError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            task = json.loads(path.read_bytes())
            if not isinstance(task, dict):
                raise ValueError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            binding = task.get("verified_partial_package")
            if not isinstance(binding, dict):
                continue
            identity = {key: value for key, value in task.items() if key != "task_id"}
            if (task.get("schema") != DATA_PLANE_TASK_SCHEMA
                    or task.get("task_id") != stable_hash(identity)
                    or binding.get("schema") != "parr0t.reviewed-text-package-input.v1"):
                raise ValueError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            result = work_dir / binding["result"]
            if result.resolve() != result or not result.is_relative_to(work_dir):
                raise ValueError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            key = (str(result), stable_hash(binding))
            if key in seen_packages:
                continue
            with result.open("rb") as handle:
                if file_digest(handle, "sha256").hexdigest() != binding["result_sha256"]:
                    raise ValueError("E_REVIEWED_TEXT_PACKAGE_BINDING")
            origin = {"kind": "package_input", "path": path.relative_to(work_dir).as_posix(),
                      "binding_field": "verified_partial_package", "result": result.relative_to(work_dir).as_posix()}
            mismatch_keys = []
            if historical_packages and origin["path"] in historical_packages:
                binding = {**binding, "current_snapshot": True}
            acceptance_valid = True
            try:
                user_rows = _package_user_approval_rows(work_dir, binding,
                    diagnostics=mismatch_keys if diagnostics is not None else None)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, ConfigurationError):
                issues["unverified_package_user_acceptance"] += 1
                user_rows, acceptance_valid = {}, False
                if diagnostics is not None:
                    def locator(reference):
                        name = reference.get("path") if isinstance(reference, dict) else None
                        if not isinstance(name, str) or not name:
                            return None
                        try:
                            return _delivery_catalog_path(work_dir, name).relative_to(work_dir).as_posix()
                        except (OSError, ValueError, ConfigurationError):
                            return None
                    diagnostics.append({**origin,
                        "issue": "unverified_package_user_acceptance",
                        "category": "package_user_acceptance",
                        "receipt": locator(binding.get("acceptance_receipt")),
                        "base_package": locator(binding.get("base_package")),
                        "mismatch_keys": mismatch_keys or ["acceptance_receipt.validation"]})
            for row in read_translation_results(result):
                if row.status == "reviewed" and row.acceptance_authority == "reviewer":
                    if origin_paths is not None:
                        origin_paths.setdefault("approval:" + stable_hash(row.to_dict()), origin)
                    state, _ = _review_approval_state(work_dir, row,
                        segment=approval_contexts.get(row.segment_id) if approval_contexts is not None else None)
                    if state == "valid":
                        yield row, True, origin
                    elif on_held_approval is not None:
                        on_held_approval(row, state)
                elif _approved_package_row(work_dir, row, user_rows):
                    yield row, False, origin
            if acceptance_valid:
                seen_packages.add(key)
        except (OSError, KeyError, TypeError, ValueError, ConfigurationError):
            issues["unverified_package_input"] += 1
    issues["validated_package_inputs"] += len(seen_packages)


_DELIVERY_CATALOG_SCHEMA = "parr0t.delivery-candidate-catalog-binding.v1"
_DELIVERY_CATALOG_ROOTS = ("batches", ".game-l10n/native", ".game-l10n/data-plane",
                           ".game-l10n/catalog-reconciliations")


def _delivery_catalog_path(work_dir, value):
    path = work_dir / value
    if path.resolve() != path or not path.is_relative_to(work_dir):
        raise ConfigurationError("E_DELIVERY_CATALOG_PATH_INVALID")
    return path


def _delivery_candidate_catalog(work_dir, source):
    """Pin discovery membership plus exact external dependencies, not source strings.

    The roots deliberately include malformed/unrecognized evidence: omitting an
    unreadable artifact would turn an incomplete scan into a claim of absence.
    Only metadata links are followed here; candidate admission remains in the
    existing snapshot traversals.
    """
    import os

    artifacts, members = {}, {}

    def pin(path):
        relative = path.relative_to(work_dir).as_posix()
        if relative in artifacts:
            return
        try:
            if path.resolve() != path:
                value = {"state": "unsafe"}
            elif not path.exists():
                value = {"state": "absent"}
            elif path.is_file():
                with path.open("rb") as handle:
                    value = {"state": "file", "sha256": hashlib.file_digest(handle, "sha256").hexdigest()}
            else:
                value = {"state": "not_file"}
        except OSError:
            value = {"state": "unreadable"}
        artifacts[relative] = value

    def tree(relative):
        root = _delivery_catalog_path(work_dir, relative)
        listing = []
        errors = []
        if root.exists():
            for directory, dirs, files in os.walk(root, followlinks=False, onerror=errors.append):
                base = Path(directory)
                for name in list(dirs):
                    child = base / name
                    if child.is_symlink() or getattr(child, "is_junction", lambda: False)():
                        dirs.remove(name)
                        listing.append(child.relative_to(work_dir).as_posix())
                        pin(child)
                for name in files:
                    child = base / name
                    listing.append(child.relative_to(work_dir).as_posix())
                    pin(child)
        members[relative] = {"state": "unreadable" if errors else "directory" if root.is_dir()
                             else "not_directory" if root.exists() else "absent", "members": sorted(listing)}

    for root in _DELIVERY_CATALOG_ROOTS:
        if root == ".game-l10n/catalog-reconciliations" and not (work_dir / root).exists():
            continue
        tree(root)
    for path in (source, work_dir / "game-l10n.json"):
        pin(path)

    # These are path links only. Their validation/selection is performed by
    # native_resume_status and _bound_delivery_snapshots, never by this catalog.
    pending = [name for name in artifacts if name.endswith(("/task.json", "/chain.json", "/manifest.json"))
               or (name.startswith((".game-l10n/native/relay/", ".game-l10n/catalog-reconciliations/"))
                   and name.endswith(".json"))]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        if artifacts[name]["state"] != "file":
            continue
        try:
            payload = json.loads((work_dir / name).read_bytes())
            if not isinstance(payload, dict):
                continue
            links = []
            if name.startswith(".game-l10n/catalog-reconciliations/"):
                reference = payload.get("catalog_binding")
                if isinstance(reference, dict):
                    links.append(reference.get("path"))
            if name.endswith("/task.json"):
                binding = payload.get("verified_partial_package")
                if isinstance(binding, dict):
                    links.append(binding.get("inventory"))
                    links.append(binding.get("result"))
                    for field in ("acceptance_receipt", "base_package"):
                        reference = binding.get(field)
                        if isinstance(reference, dict):
                            links.append(reference.get("path"))
            elif name.endswith("/manifest.json"):
                links.append(payload.get("source_artifact"))
                for task in payload.get("tasks", []):
                    links.append((Path(name).parent / task["file"]).as_posix())
            else:
                links.extend([payload.get("manifest"), *payload.get("manifests", [])])
                links.extend([payload.get("root_manifest"), payload.get("current_manifest")])
                for item in payload.get("task_bindings", []):
                    links.append(item.get("result"))
            for link in links:
                if not isinstance(link, str) or not link:
                    continue
                path = _delivery_catalog_path(work_dir, link)
                pin(path)
                if path.name == "manifest.json":
                    pending.append(path.relative_to(work_dir).as_posix())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ConfigurationError):
            # Invalid metadata is still pinned and will make the actual scan
            # incomplete. Do not hide independently admissible artifacts.
            continue
    return {"roots": members, "artifacts": dict(sorted(artifacts.items()))}


def prepare_delivery_candidate_catalog(work_dir: Path, source: Path, destination: Path) -> dict[str, Any]:
    """Bind the complete existing candidate discovery catalog before any scan.

    Store the binding outside the discovery roots. Keep its returned SHA-256 in
    the controller request; a self-declared digest is not an immutable binding.
    No translation, approval, queue or source-containing report is produced.
    """
    if work_dir.resolve() != work_dir:
        raise ConfigurationError("E_DELIVERY_CATALOG_PATH_INVALID")
    for path in (source, destination):
        _delivery_catalog_path(work_dir, path.relative_to(work_dir))
    if destination.exists() or any(destination.is_relative_to(work_dir / root) for root in _DELIVERY_CATALOG_ROOTS):
        raise ConfigurationError("E_DELIVERY_CATALOG_OUTPUT_INVALID")
    catalog = _delivery_candidate_catalog(work_dir, source)
    binding = {"schema": _DELIVERY_CATALOG_SCHEMA, "source": source.relative_to(work_dir).as_posix(),
               "catalog": catalog, "catalog_sha256": stable_hash(catalog)}
    if catalog != _delivery_candidate_catalog(work_dir, source):
        raise ConfigurationError("E_DELIVERY_CATALOG_CHANGED")
    _atomic_json(destination, binding)
    return {"binding": destination.relative_to(work_dir).as_posix(),
            "binding_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
            "catalog_sha256": binding["catalog_sha256"], "artifact_count": len(catalog["artifacts"]),
            "candidate_scan_performed": False}


def _read_delivery_candidate_binding(work_dir, path, expected_sha256):
    _delivery_catalog_path(work_dir, path.relative_to(work_dir))
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != expected_sha256:
        raise ConfigurationError("E_DELIVERY_CATALOG_BINDING_CHANGED")
    binding = json.loads(body)
    if (binding.get("schema") != _DELIVERY_CATALOG_SCHEMA
            or binding.get("catalog_sha256") != stable_hash(binding.get("catalog"))):
        raise ConfigurationError("E_DELIVERY_CATALOG_BINDING_INVALID")
    _validate_delivery_candidate_catalog(work_dir, binding)
    return binding


def _validate_delivery_candidate_catalog(work_dir, binding):
    source = _delivery_catalog_path(work_dir, binding["source"])
    if binding["catalog"] != _delivery_candidate_catalog(work_dir, source):
        raise ConfigurationError("E_DELIVERY_CATALOG_CHANGED")


def _review_queue_diagnostic_counts(diagnostics):
    return {
        "gates": dict(Counter(row["gate"] for row in diagnostics)),
        "categories": dict(Counter(row["category"] for row in diagnostics)),
        "queue_routes": dict(Counter(row["queue_route"] for row in diagnostics if "queue_route" in row)),
        "checkpoint_routes": dict(Counter(row["checkpoint_route"] for row in diagnostics if "checkpoint_route" in row)),
        "ancestry_edges": dict(Counter(
            row["ancestry_child_route"] + "<-" + row["ancestry_parent_route"]
            for row in diagnostics if "ancestry_parent_route" in row)),
    }


def _scan_delivery_candidate_catalog(work_dir, current, retained=()):
    """The single full evidence traversal, shared by binding and continuation."""
    retained = set(retained)
    observed, frontiers, authored, origins, issues = set(), {}, {}, {}, Counter()
    held_approvals, held_states, diagnostics, queue_diagnostics = set(), {}, [], []
    recovery_confirmations = {}
    from .historical_catalog import load_reconciliations
    historical_packages, superseded_queue_rows = load_reconciliations(work_dir, issues)

    def hold(row, state):
        if state == "invalid_receipt":
            issues["unverified_approval_receipt"] += 1
        segment = current.get(row.segment_id)
        if segment is not None and segment.source == row.source:
            observed.add(row.segment_id)
            held_approvals.add(row.segment_id)
            held_states.setdefault(row.segment_id, set()).add(state)
            issues["approval_" + state] += 1
            origin = "approval:" + stable_hash(row.to_dict())
            _retain_delivery_frontier(frontiers, row, origin)

    def retain(row, origin, ancestors=frozenset(), approved=False):
        segment = current.get(row.segment_id)
        if segment is None or segment.source != row.source:
            return
        observed.add(row.segment_id)
        if row.candidate_digest != stable_hash(row.text):
            issues["candidate_digest_mismatch"] += 1
            return
        if approved:
            retained.add(row.segment_id)
        _retain_delivery_frontier(frontiers, row, origin, ancestors)

    for row, approved, descriptor in _bound_delivery_snapshots(
            work_dir, issues, diagnostics=diagnostics, on_held_approval=hold, approval_contexts=current,
            origin_paths=origins, historical_packages=historical_packages):
        origin = "approval:" + stable_hash(row.to_dict())
        origins.setdefault(origin, descriptor)
        retain(row, origin, approved=approved)
    for row, origin, ancestors in _delivery_snapshot_candidates(
            work_dir, current, set(), issues, authored_segments=authored, origin_paths=origins,
            diagnostics=queue_diagnostics, superseded_queue_rows=superseded_queue_rows,
            recovery_confirmations=recovery_confirmations):
        retain(row, origin, ancestors)
    return {"observed": observed, "retained": retained, "frontiers": frontiers, "authored": authored,
            "origins": origins, "issues": issues, "held_approvals": held_approvals,
            "held_states": held_states, "diagnostics": diagnostics, "queue_diagnostics": queue_diagnostics,
            "recovery_confirmations": recovery_confirmations}


def _delivery_catalog_scan_complete(scan, binding=None):
    if any(key.startswith("unverified_") for key in scan["issues"]):
        return False
    if binding is None:
        return True
    return (all(value["state"] not in {"unsafe", "unreadable", "not_file"}
                for value in binding["catalog"]["artifacts"].values())
            and all(root["state"] in {"directory", "absent"} for root in binding["catalog"]["roots"].values()))


def _delivery_authored_context(segment):
    return replace(segment, metadata={key: value for key, value in segment.metadata.items()
                                     if key not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}})


def _delivery_catalog_identity_states(current, scan, complete):
    selected, incomparable = _delivery_frontier_selection(scan["frontiers"], require_single_lineage=True)
    identities = []
    for target, segment in current.items():
        context_state = "absent"
        original_context = None
        for row, origin, _ in scan["frontiers"].get(target, ()):
            authored = scan["authored"].get((target, origin, stable_hash(row.to_dict())))
            if authored is None:
                continue
            context_state = "changed"
            if original_context is None:
                original_context = _delivery_authored_context(segment)
            if _delivery_authored_context(authored) == original_context:
                context_state = "matching"
                break
        if target in scan["retained"]:
            state = "review_approved"
        elif target in scan["held_approvals"]:
            state = "held_review_approval"
        elif target in incomparable:
            state = "incomparable_candidates"
        elif target in selected:
            state = "existing_candidate"
        elif target in scan["observed"]:
            state = "held_existing_candidate"
        else:
            state = "absent" if complete else "unknown"
        identities.append({"identity_sha256": stable_hash(target), "segment_sha256": stable_hash(asdict(segment)),
                           "source_sha256": hashlib.sha256(segment.source.encode("utf-8")).hexdigest(),
                           "state": state, "frontier_count": len(scan["frontiers"].get(target, ())),
                           "frontier_comparable": target in selected,
                           "authored_context_state": context_state,
                           "held_approval_states": sorted(scan["held_states"].get(target, ()))})
    return identities


def run_delivery_candidate_catalog(
    work_dir: Path, binding_path: Path, *, binding_sha256: str, private_output: Path,
) -> dict[str, Any]:
    """Read only pinned existing evidence; emit source-free identity accounting.

    Original Segment objects and authored candidate contexts go solely to the
    private output. That artifact must not be returned to a parent/controller as
    text; the returned report contains only paths, hashes, states and counts.
    """
    binding = _read_delivery_candidate_binding(work_dir, binding_path, binding_sha256)
    _delivery_catalog_path(work_dir, private_output.relative_to(work_dir))
    if (private_output.exists() or private_output == binding_path
            or any(private_output.is_relative_to(work_dir / root) for root in _DELIVERY_CATALOG_ROOTS)):
        raise ConfigurationError("E_DELIVERY_CATALOG_OUTPUT_INVALID")
    segments = read_segments(work_dir / binding["source"])
    current = {segment.id: segment for segment in segments}
    if len(current) != len(segments):
        raise ConfigurationError("E_DELIVERY_CATALOG_DUPLICATE_IDENTITY")
    scan = _scan_delivery_candidate_catalog(work_dir, current)
    complete = _delivery_catalog_scan_complete(scan, binding)
    identities = _delivery_catalog_identity_states(current, scan, complete)
    private = {"schema": "parr0t.delivery-candidate-catalog-private.v1",
               "catalog_sha256": binding["catalog_sha256"], "segments": [asdict(row) for row in segments],
               "candidates": [{"identity_sha256": stable_hash(target), "result": row.to_dict(),
                               "origin": origin, "ancestors": sorted(ancestors),
                               "artifact": scan["origins"].get(origin),
                               "authored_segment": asdict(authored) if (authored := scan["authored"].get(
                                   (target, origin, stable_hash(row.to_dict())))) is not None else None}
                              for target, entries in scan["frontiers"].items() for row, origin, ancestors in entries]}
    _validate_delivery_candidate_catalog(work_dir, binding)
    _atomic_json(private_output, private)
    with private_output.open("rb") as handle:
        private_digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"schema": "parr0t.delivery-candidate-catalog-state.v1", "catalog_sha256": binding["catalog_sha256"],
            "binding": binding_path.relative_to(work_dir).as_posix(), "binding_sha256": binding_sha256,
            "private_artifact": private_output.relative_to(work_dir).as_posix(),
            "private_artifact_sha256": private_digest,
            "bound_evidence_scan_complete": complete, "identities": identities,
            "state_counts": dict(Counter(row["state"] for row in identities)), "issue_counts": dict(scan["issues"]),
            "evidence_diagnostics": {"package_user_acceptance": scan["diagnostics"],
                                     "review_queue": scan["queue_diagnostics"],
                                     "review_queue_counts": _review_queue_diagnostic_counts(scan["queue_diagnostics"])},
            "branch_order_rule": "validated_queue_ancestry_or_manifest_bound_recovery_only",
            "source_only_reuse_performed": False, "acceptance_or_approval_created": False}


def measure_delivery_candidate_coverage(
    work_dir: Path, source: Path, *, target_language: str, engine_controls, **integrity: Any,
) -> dict[str, Any]:
    """Count bound historical evidence without accepting, reusing or emitting candidates."""
    from .coverage import _inventory_document, inventory_fingerprint

    if source.resolve() != source or not source.is_relative_to(work_dir):
        raise ConfigurationError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    document = _inventory_document(source)
    state = json.loads((work_dir / ".game-l10n/inventory-attestation.json").read_bytes())
    if (state.get("primary_path") != str(source)
            or state.get("primary_fingerprint") != inventory_fingerprint(document.payload)):
        raise ConfigurationError("E_DELIVERY_COVERAGE_INVENTORY_CHANGED")
    del document
    segments = {row.id: row for row in read_segments(source)}
    issues: Counter[str] = Counter()
    latest: dict[str, TranslationResult] = {}
    conflicts: set[str] = set()
    approved_targets: set[str] = set()
    branch_frontiers = {}

    def retain(row: TranslationResult, *, approved: bool = False, origin=None, ancestors=frozenset()) -> None:
        segment = segments.get(row.segment_id)
        if segment is None or segment.source != row.source:
            return
        if row.candidate_digest != stable_hash(row.text):
            issues["candidate_digest_mismatch"] += 1
            return
        _retain_delivery_frontier(branch_frontiers, row,
                                  origin or "approval:" + stable_hash(row.to_dict()), ancestors)
        if approved:
            approved_targets.add(row.segment_id)
        previous = latest.get(row.segment_id)
        if previous is None or row.candidate_generation > previous.candidate_generation:
            latest[row.segment_id] = row
            conflicts.discard(row.segment_id)
        elif row.candidate_generation == previous.candidate_generation and row.candidate_digest != previous.candidate_digest:
            conflicts.add(row.segment_id)

    held_targets, held_states = set(), Counter()

    def retain_held(row, state):
        segment = segments.get(row.segment_id)
        if segment is not None and segment.source == row.source:
            held_targets.add(row.segment_id)
            held_states[state] += 1
            retain(row)

    for row, approved, _ in _bound_delivery_snapshots(work_dir, issues, on_held_approval=retain_held,
                                                     approval_contexts=segments):
        retain(row, approved=approved)
    for row, origin, ancestors in _delivery_snapshot_candidates(work_dir, segments, set(), issues):
        retain(row, origin=origin, ancestors=ancestors)

    safe = set()
    for target, row in latest.items():
        segment = segments[target]
        if target in conflicts:
            continue
        if (not _reviewed_display_operand(segment) or row.text == row.source or not row.text.strip()
                or engine_controls.findall(row.source) != engine_controls.findall(row.text)
                or target_language_review_reasons(row.text, target_language, segment.metadata)
                or validate_integrity(segment, row.text, **integrity)):
            issues["latest_candidate_not_delivery_safe"] += 1
        else:
            safe.add(target)
    branch_selected, branch_incomparable = _delivery_frontier_selection(branch_frontiers)
    all_sources = {row.source for row in segments.values()}
    covered_sources = {segments[target].source for target in latest}
    safe_sources = {segments[target].source for target in safe}
    context_keys = {target: _delivery_context_key(row) for target, row in segments.items()}
    return {
        "schema": "parr0t.delivery-candidate-coverage.v1",
        "inventory_fingerprint": state["primary_fingerprint"],
        "active_positions": len(segments), "unique_sources": len(all_sources),
        "exact_target_source_evidence_positions": len(latest),
        "immutable_review_approval_positions": len(approved_targets),
        "held_review_approval_positions": len(held_targets - approved_targets),
        "held_review_approval_states": dict(held_states),
        "maximum_observed_generation_safe_positions": len(safe),
        "maximum_observed_generation_conflicting_positions": len(conflicts),
        "generation_comparison_scope": "numeric_only_cross_branch_order_not_established",
        "branch_comparable_candidate_positions": len(branch_selected),
        "incomparable_candidate_positions": len(branch_incomparable),
        "branch_order_rule": "validated_queue_ancestry_or_manifest_bound_recovery_only",
        "positions_without_bound_evidence": len(segments) - len(latest),
        "unique_sources_with_bound_evidence": len(covered_sources),
        "unique_sources_without_bound_evidence": len(all_sources - covered_sources),
        "unique_sources_with_safe_maximum_generation_candidate": len(safe_sources),
        "context_qualification_layer": "current_inventory",
        "context_qualified_positions": sum(key is not None for key in context_keys.values()),
        "context_qualified_units": len({key for key in context_keys.values() if key is not None}),
        "positions_missing_context_policy": sum(key is None for key in context_keys.values()),
        "validated_package_inputs": issues.pop("validated_package_inputs", 0),
        "issue_counts": dict(sorted(issues.items())),
        "bound_evidence_scan_complete": not any(key.startswith("unverified_") for key in issues),
        "semantic_deficit_established": False,
        "semantic_workset_authorized": False, "source_only_reuse_performed": False,
        "acceptance_or_approval_created": False,
    }


def _delivery_native_checkpoints(work_dir, issues):
    from .native_resume import native_resume_status
    from .native_pass import _manifest_shard_path

    checkpoint = native_resume_status(work_dir)
    candidates = checkpoint.get("candidates", [])
    # Controller discovery intentionally covers only relays and split chains.
    # Directly imported native tasks have neither; retain their manifests too,
    # without using this path to bypass a controller that failed validation.
    controlled = set()
    paths = [*(work_dir / ".game-l10n/native/relay").glob("*-wave-*.json"),
             *(work_dir / ".game-l10n/native/review-splits").glob("*/chain.json")]
    for path in paths:
        if path.name.endswith(("-receipt.json", "-launch.json", "-worker-contract.json")):
            continue
        try:
            if path.resolve() != path:
                continue
            payload = json.loads(path.read_bytes())
            names = [payload.get("manifest"), payload.get("root_manifest"), payload.get("current_manifest"),
                     *payload.get("manifests", [])]
            for name in names:
                if isinstance(name, str):
                    controlled.add(_delivery_catalog_path(work_dir, name))
        except (OSError, ValueError, TypeError, AttributeError, ConfigurationError):
            continue
    if checkpoint["status"] == "invalid":
        issues["unverified_native_checkpoint_catalog"] += 1
        candidates = []
        for path in sorted(controlled):
            scoped = native_resume_status(work_dir, manifest_path=path)
            if scoped["status"] != "invalid":
                candidates.extend(scoped.get("candidates", []))
    seen = set()
    pending = list(candidates)
    while pending:
        item = pending.pop()
        if item["manifest"] in seen:
            continue
        seen.add(item["manifest"])
        if item.get("current_child"):
            pending.append(item["current_child"])
        yield item
    for root in (work_dir / "batches", work_dir / ".game-l10n/native"):
        for path in sorted(root.rglob("manifest.json")):
            if path in controlled or path.relative_to(work_dir).as_posix() in seen:
                continue
            try:
                if path.resolve() != path:
                    raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
                payload = json.loads(path.read_bytes())
                if not isinstance(payload, dict) or not {
                        "version", "source_artifact", "source_fingerprint", "tasks"}.issubset(payload):
                    continue
                manifest = _load_task_manifest(work_dir, path)
                imported = sum(_manifest_shard_path(work_dir, manifest, task).is_file()
                               for task in manifest["tasks"])
                if imported:
                    # The caller validates task digests, the complete ordered
                    # source fingerprint, and each imported result binding.
                    yield {"manifest": path.relative_to(work_dir).as_posix(),
                           "pass_kind": manifest.get("pass_kind", "translation"),
                           "counts": {"imported_tasks": imported}}
            except (OSError, KeyError, TypeError, ValueError, ConfigurationError):
                issues["unverified_native_checkpoint_catalog"] += 1


def _delivery_snapshot_candidates(
    work_dir: Path, source: dict[str, Segment], excluded: set[str], issues: Counter[str], *,
    authored_segments: dict | None = None,
    origin_paths: dict | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
    superseded_queue_rows: set | None = None,
    recovery_confirmations: dict | None = None,
) -> Iterable[tuple[TranslationResult, str, frozenset[str]]]:
    from .native_followup import _bound_translation_segments, _candidate_segment, _retranslated_candidate
    from .native_pass import _read_native_pass

    def emit(segment, origin, ancestors, artifact):
        result = _bound_result(segment)
        if authored_segments is not None:
            authored_segments[(segment.id, origin, stable_hash(result.to_dict()))] = segment
        if origin_paths is not None and origin not in origin_paths:
            origin_paths[origin] = {"kind": "native_manifest" if origin.startswith("native:") else "review_queue",
                                    "path": artifact.relative_to(work_dir).as_posix()}
            receipt = segment.metadata.get(REVIEW_STATE_KEY, {}).get("queue_receipt")
            if receipt is not None:
                origin_paths[origin]["receipt"] = _review_receipt_path(work_dir, receipt).relative_to(work_dir).as_posix()
        return result, origin, ancestors

    def eligible(segment: Segment) -> bool:
        original = source.get(segment.id)
        return original is not None and segment.id not in excluded and original.source == segment.source

    def admit_native(segments, path, stage, ancestry, checkpoint_route):
        failures = [] if diagnostics is not None else None
        try:
            _review_admission(work_dir, segments, {**routing, "review_triagers": True}, stage=stage,
                              queue_ancestry=ancestry, diagnostics=failures)
        except (OSError, KeyError, TypeError, ValueError, AttributeError, ConfigurationError):
            if diagnostics is not None:
                diagnostics.extend({"issue": "unverified_translation_checkpoint" if checkpoint_route == "translation_recovery"
                                    else "unverified_review_checkpoint", "kind": "native_manifest",
                                    "path": path.relative_to(work_dir).as_posix(),
                                    "checkpoint_route": checkpoint_route, **failure}
                                   for failure in failures or [{"gate": "queue.row", "category": "invalid_row"}])
            raise

    config_path = work_dir / "game-l10n.json"
    try:
        routing = json.loads(config_path.read_bytes()).get("routing", {}) if config_path.is_file() else {}
        if not isinstance(routing, dict):
            raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
    except (OSError, ValueError, AttributeError):
        issues["unverified_candidate_routing"] += 1
        routing = {}
    queue_stages = {
        name + suffix: stage
        for names, stage in (
            (("strong-input", "confirmation-input", "fallback-input", "judge"), "review"),
            (("rewrite-input", "unresolved-input", "rewrite", "rewrite_retry", "review-rewrite"), "review-rewrite"),
        )
        for name in names for suffix in (".json", ".jsonl")
    }
    for directory in (work_dir / "batches", work_dir / ".game-l10n/native"):
        for path in sorted(directory.rglob("*.json*")):
            if path.name not in queue_stages:
                continue
            queue_invalid = False
            gate, category = "queue.path", "queue_path"

            def report(gate, category, *, row_index=None, receipt=None, **details):
                if diagnostics is not None:
                    try:
                        locator = _delivery_catalog_path(work_dir, path).relative_to(work_dir).as_posix()
                    except (OSError, ValueError, ConfigurationError):
                        locator = None
                    diagnostics.append({"issue": "unverified_review_queue", "kind": "review_queue",
                        "path": locator, "gate": gate, "category": category, "receipt": receipt,
                        **({"row_index": row_index} if row_index is not None else {}), **details})

            try:
                if path.resolve() != path:
                    raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
                # Queue receipts sign serialized adjacency, including intentional
                # blank neighbors. Disabled current routing does not erase them.
                gate, category = "queue.content", "queue_format"
                if path.suffix == ".json":
                    payload = json.loads(path.read_bytes())
                    gate = "queue.schema"
                    if (not isinstance(payload, dict)
                            or payload.get("schema") != "parr0t.native-review-queue.v1"
                            or payload.get("adjacency") != "bound"):
                        raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
                    gate = "queue.rows"
                    if not isinstance(payload["segments"], list):
                        raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
                    serialized = payload["segments"]
                else:
                    serialized = path.read_text(encoding="utf-8-sig").splitlines()
                candidates, row_indices = [], []
                for index, obj in enumerate(serialized):
                    try:
                        if path.suffix == ".jsonl":
                            if not obj.strip():
                                continue
                            obj = json.loads(obj)
                        row = Segment(**obj)
                        if superseded_queue_rows and (path.relative_to(work_dir).as_posix(), index,
                                                     stable_hash(asdict(row))) in superseded_queue_rows:
                            issues["reconciled_superseded_queue_rows"] += 1
                            continue
                        if eligible(row):
                            candidates.append(row)
                            row_indices.append(index)
                    except (KeyError, TypeError, ValueError, AttributeError):
                        queue_invalid = True
                        report("queue.row", "invalid_row", row_index=index)
                ancestry = {}
                try:
                    _review_admission(work_dir, candidates, routing, stage=queue_stages[path.name],
                                      queue_ancestry=ancestry, require_receipts=True)
                except (OSError, KeyError, TypeError, ValueError, AttributeError, ConfigurationError):
                    queue_invalid = True
                    valid = []
                    for index, row in zip(row_indices, candidates):
                        failures = [] if diagnostics is not None else None
                        try:
                            _review_admission(work_dir, [row], routing, stage=queue_stages[path.name],
                                              queue_ancestry=ancestry, require_receipts=True,
                                              diagnostics=failures)
                            valid.append(row)
                        except (OSError, KeyError, TypeError, ValueError, AttributeError, ConfigurationError):
                            for failure in failures or [{"gate": "queue.row", "category": "invalid_row"}]:
                                report(**failure, row_index=index)
                    candidates = valid
                if queue_invalid:
                    issues["unverified_review_queue"] += 1
                gate, category = "queue.row", "invalid_row"
                for row in candidates:
                    yield emit(row, row.metadata[REVIEW_STATE_KEY]['queue_receipt'], ancestry[row.id], path)
            except (OSError, KeyError, TypeError, ValueError, AttributeError, ConfigurationError):
                if not queue_invalid:
                    issues["unverified_review_queue"] += 1
                report(gate, category)

    for item in _delivery_native_checkpoints(work_dir, issues):
        if item["pass_kind"] not in {"translation", "review", "rewrite"}:
            continue
        if item["pass_kind"] == "translation" and not item["counts"]["imported_tasks"]:
            continue
        path = work_dir / item["manifest"]
        try:
            manifest = _load_task_manifest(work_dir, path)
            segments = _bound_translation_segments(work_dir, path, manifest)
            current = [row for row in segments if eligible(row)]
            if item["pass_kind"] != "translation":
                # Registered reviews can retain signed queues at other filenames.
                # Their inputs are evidence, never newly inferred verdicts.
                current = [row for row in current if REVIEW_STATE_KEY in row.metadata]
                ancestry = {}
                admit_native(current, path,
                             "review-rewrite" if item["pass_kind"] == "rewrite" else "review",
                             ancestry, item["pass_kind"])
                for row in current:
                    yield emit(row, row.metadata[REVIEW_STATE_KEY]['queue_receipt'], ancestry[row.id], path)
                continue
            if current:
                rows, _ = _read_native_pass(work_dir, segments, manifest_path=path)
                successes = {row["target_id"]: row for row in rows if row["status"] == "success"}
                native_origin = "native:" + stable_hash(manifest)
                recovery = [row for row in current if row.id in successes and CANDIDATE_METADATA_KEY in row.metadata]
                if recovery:
                    from .model_policy import NATIVE_ROLE_ROUTES

                    if (manifest.get("route_binding", {}).get("provider") != NATIVE_ROLE_ROUTES["translation-fallback"]
                            or any(not _language_retranslation_candidate(_bound_result(row)) for row in recovery)):
                        issues["unverified_recovery_confirmation_checkpoint"] += 1
                        recovery = []
                    else:
                        ancestry = {}
                        admit_native(recovery, path, "review-rewrite", ancestry, "translation_recovery")
                    for row in recovery:
                        base = replace(row, metadata={key: value for key, value in row.metadata.items()
                                                      if key not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}})
                        candidate = _retranslated_candidate(row, _candidate_segment(base, successes[row.id]))
                        if recovery_confirmations is not None:
                            recovery_confirmations[(row.id, native_origin)] = {
                                "predecessor": stable_hash(manifest),
                                "parent": row.metadata[REVIEW_STATE_KEY]["queue_receipt"],
                            }
                        yield emit(candidate, native_origin, ancestry[row.id], path)
                for row in current:
                    if row.id in successes and CANDIDATE_METADATA_KEY not in row.metadata:
                        yield emit(_candidate_segment(row, successes[row.id]), native_origin, frozenset(), path)
        except (OSError, KeyError, TypeError, ValueError, ConfigurationError):
            issues["unverified_translation_checkpoint" if item["pass_kind"] == "translation"
                   else "unverified_review_checkpoint"] += 1


def _language_retranslation_candidate(result: TranslationResult) -> bool:
    return bool(result.metadata.get("target_language_risk")) and any(
        attempt.stage == "review-rewrite" and attempt.status == "error"
        and attempt.operational is not True and attempt.candidate_generation == result.candidate_generation
        for attempt in result.attempts
    )


def _resume_review_queues(
    work_dir: Path, source: Path, approved: Path, queues: list[Path], output: Path,
    *, account_model: str | None = None, language_retranslation: tuple[str, str] | None = None,
    repair_provider: str | None = None,
    replan_primary: bool = False,
    refresh_private_findings: bool = False,
) -> dict[str, Any]:
    """Recover unambiguous evidence and coalesce ready targets on their next exact route."""
    require_control_plane_ready(work_dir)
    work_dir = work_dir.resolve()
    if (replan_primary or refresh_private_findings) and output.exists():
        raise ValueError("E_NATIVE_REVIEW_OUTPUT_ALREADY_EXISTS")
    output = output.resolve()
    for path in (source, approved, output, *queues):
        path.resolve().relative_to(work_dir)
    require_inventory_attestation(work_dir, source)
    remaining = {segment.id: segment.source for segment in read_segments(source)}
    for result in read_translation_results(approved):
        if (remaining.get(result.segment_id) != result.source or result.status != "reviewed"
                or result.acceptance_authority != "reviewer"
                or result.candidate_digest != stable_hash(result.text)):
            raise ValueError("E_NATIVE_REVIEW_ACCEPTED_RESULT_INVALID")
        del remaining[result.segment_id]

    queue_kinds = {
        "strong-input.jsonl": "strong", "rewrite-input.jsonl": "rewrite",
        "confirmation-input.jsonl": "confirmation", "fallback-input.jsonl": "fallback",
        "unresolved-input.jsonl": "rewrite_retry", "awaiting-input.jsonl": "awaiting",
    }
    combined = {"judge", "review-rewrite"}
    queue_kinds.update({kind + ".jsonl": kind for kind in (*queue_kinds.values(), *combined)})
    rewrite_kinds = {"rewrite", "rewrite_retry", "review-rewrite"}
    config_path = work_dir / "game-l10n.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    routing = config.get("routing", {})
    audited = bool(routing.get("review_triagers"))
    if language_retranslation is not None and not audited:
        raise ValueError("E_NATIVE_TRANSLATION_RECOVERY_SCOPE_INVALID")
    if repair_provider is not None and not audited:
        raise ValueError("E_NATIVE_LANGUAGE_REPAIR_SCOPE_INVALID")
    if (replan_primary or refresh_private_findings) and not audited:
        raise ValueError("E_NATIVE_REVIEW_EVIDENCE_INVALID")
    receipt_kinds = {"escalation": "strong", "judge_fallback": "fallback",
                     "confirmation": "confirmation", "advisory_confirmation": "confirmation",
                     "rewrite": "rewrite", "rewrite_retry": "rewrite_retry"}
    mixed_stages = {"judge.jsonl": "review", "review-rewrite.jsonl": "review-rewrite"}

    def operation_for(kind: str) -> str:
        return "rewrite" if kind in rewrite_kinds else "judge"

    def supersedes(a, b) -> bool:
        return b[3] is not None and a[3] != b[3] and b[3] in a[4]

    latest: dict[str, list[tuple[str, Segment, TranslationResult, str | None, frozenset[str]]]] = {}
    for path in queues:
        name = path.with_suffix(".jsonl").name if path.suffix == ".json" else path.name
        kind = queue_kinds.get(name)
        mixed_stage = mixed_stages.get(name) if audited else None
        if mixed_stage is not None:
            kind = None
        if (kind is None and mixed_stage is None) or output.resolve() == path.resolve().parent:
            raise ValueError("E_NATIVE_REVIEW_QUEUE_INVALID")
        queued = [segment for segment in read_segments(path) if segment.id in remaining]
        queue_routes: dict[str, str] | None = {} if mixed_stage else None
        ancestry = {}
        if audited and kind != "awaiting":
            stage = mixed_stage or ("review-rewrite" if kind in {"rewrite", "rewrite_retry"} else "review")
            receipt_counts = _review_admission(
                work_dir, queued, routing, stage=stage, queue_routes=queue_routes, queue_ancestry=ancestry,
            )["routes"]
            if mixed_stage is None and any(receipt_kinds[route] != kind for route in receipt_counts):
                raise ValueError("E_NATIVE_REVIEW_QUEUE_INVALID")
        elif audited:
            signed = [segment for segment in queued if REVIEW_STATE_KEY in segment.metadata]
            if signed:
                _review_admission(work_dir, signed, routing, stage=None, queue_ancestry=ancestry)
        for segment in queued:
            row_kind = receipt_kinds[queue_routes[segment.id]] if queue_routes is not None else kind
            if (segment.source != remaining[segment.id]
                    or (row_kind != "awaiting" and REVIEW_STATE_KEY not in segment.metadata)):
                raise ValueError("E_NATIVE_REVIEW_QUEUE_INVALID")
            if not audited or row_kind == "awaiting":
                _require_candidate_bindings([segment], "rewrite")
            if audited and (_review_candidate_locked(work_dir, segment)
                            or _review_queue_superseded(work_dir, segment)):
                continue
            result = _bound_result(segment)
            origin = segment.metadata[REVIEW_STATE_KEY]["queue_receipt"] if segment.id in ancestry else None
            candidate = (row_kind, segment, result, origin, ancestry.get(segment.id, frozenset()))
            states = latest.setdefault(segment.id, [])

            if any(supersedes(previous, candidate) for previous in states):
                continue
            states[:] = [previous for previous in states if not supersedes(candidate, previous)]
            if audited:
                if not any(stage == row_kind and item == segment for stage, item, *_ in states):
                    states.append(candidate)
            else:
                operation = operation_for(kind)
                if kind in combined:
                    if any(item == segment and stage != "awaiting" and operation_for(stage) == operation
                           for stage, item, *_ in states):
                        continue
                elif kind != "awaiting":
                    states[:] = [entry for entry in states
                                 if not (entry[0] in combined and entry[1] == segment
                                         and operation_for(entry[0]) == operation)]
                if not any(stage == kind and item == segment for stage, item, *_ in states):
                    states.append(candidate)

    selected: list[tuple[str, Segment, TranslationResult]] = []
    conflicting, missing = 0, 0
    for target in remaining:
        states = latest.get(target, [])
        if not states:
            missing += 1
            continue
        ready = [entry for entry in states if entry[0] != "awaiting"]
        if (len(ready) == 1 and all(entry[1] == ready[0][1] for entry in states)
                or len(states) == 1):
            kind, segment, result, *_ = (ready or states)[0]
            # An exact copy in an awaiting artifact is already attached to a
            # pending pass. A newer receipt can still supersede that evidence.
            selected.append(("awaiting" if len(ready) != len(states) else kind, segment, result))
        else:
            conflicting += 1

    groups: dict[str, tuple[Path, dict[str, Any], list[Segment]]] = {}
    adapters = {item["name"]: item for item in config.get("providers", [])}
    external_roles = config.get("native_workflow", {}).get("external_provider_roles")
    route_models = {name: item["model"] for name, item in adapters.items()
                    if isinstance(item.get("model"), str) and item["model"]}
    max_rewrites = max(0, routing.get("review_max_rounds", 2) - 1)
    if audited:
        from .model_policy import NATIVE_ROLE_ROUTES, native_role_bindings
        from .native_runtime import native_runtime

        native_models = (native_runtime(work_dir) or {}).get("models", {})
        requested_models = native_role_bindings(config)
        route_models.update(native_models)
        if account_model is not None and account_model not in native_models.values():
            raise ValueError("E_NATIVE_REVIEW_ACCOUNT_MODEL_INVALID")
        attempt_limits = routing.get("review_attempt_limits", {})
        candidate_model_routes = routing.get("review_candidate_model_routes")
        model_limits = routing.get("review_model_call_limits", {})
        if language_retranslation is not None:
            recovery_provider, recovery_model = language_retranslation
            if (recovery_provider not in routing.get("translators", [])
                    or native_models.get(recovery_provider) != recovery_model):
                raise ValueError("E_NATIVE_TRANSLATION_RECOVERY_SCOPE_INVALID")
            recovery_limit = model_limits.get(recovery_model)
        repair_model = native_models.get(repair_provider) if repair_provider else None
        if repair_provider is not None and (
            not repair_provider.startswith("native-") or not repair_model
            or requested_models.get(repair_provider, repair_model) != repair_model
        ):
            raise ValueError("E_NATIVE_LANGUAGE_REPAIR_SCOPE_INVALID")
        repair_parents: dict[str, str] = {}
        if replan_primary:
            primary = NATIVE_ROLE_ROUTES["strong-review"]
            rewriter = NATIVE_ROLE_ROUTES["rewrite"]
            fallback = NATIVE_ROLE_ROUTES["review-fallback"]
            if (primary not in routing.get("reviewers", [])
                    or rewriter not in routing.get("rewriters", [])
                    or fallback not in routing.get("reviewers", [])
                    or fallback not in routing.get("rewriters", [])
                    or any(not native_models.get(route) or requested_models.get(route) != native_models[route]
                           for route in (primary, rewriter, fallback))
                    or native_models[primary] != native_models[rewriter]):
                raise ValueError("E_NATIVE_REVIEW_PRIMARY_REPLAN_BINDING_REQUIRED")

        def cohort(kind: str, result: TranslationResult) -> tuple[str, Path, dict[str, Any]]:
            if kind == "awaiting":
                return kind, Path("awaiting.jsonl"), {"status": "awaiting"}
            rewrite = kind in {"rewrite", "rewrite_retry"}
            operation = "rewrite" if rewrite else "judge"
            stage = "review-rewrite" if rewrite else "review"
            routes = routing.get("rewriters" if rewrite else "reviewers", [])
            details = {"operation": operation}
            if rewrite and _native_rewrite_round_limit_reached(result, max_rewrites):
                status = "routes_exhausted"
            elif rewrite and not result.metadata.get("rewrite_issues"):
                status = "repair_required"
            else:
                provider = _next_native_review_route(
                    result, routes, stage=stage, route_models=route_models,
                    attempt_limits=attempt_limits, tier_limit=None if rewrite else routing.get("strong_max_calls"),
                    candidate_model_routes=candidate_model_routes,
                    model_limits=routing.get("review_model_call_limits", {}),
                )
                model = route_models.get(provider) if provider else None
                if provider is None:
                    status = "repair_required"
                elif not provider:
                    if (kind == "rewrite_retry" and language_retranslation is not None
                            and _language_retranslation_candidate(result)
                            and (recovery_limit is None or _review_model_call_counts(
                                result, recovery_model, route_models,
                            )[0] < recovery_limit)):
                        if any(
                            attempt.stage == "review-rewrite"
                            and (attempt.provider, attempt.model) == (recovery_provider, recovery_model)
                            and attempt.candidate_generation == result.candidate_generation
                            and attempt.operational is not True
                            and attempt.status in {"error", "refused"}
                            for attempt in result.attempts
                        ):
                            return (
                                "repair_required:language_retranslation",
                                Path("repair-required/language-retranslation.jsonl"),
                                {"operation": "translation", "status": "repair_required",
                                 "reason": "unchanged_failed_language_recovery",
                                 "provider": recovery_provider, "model": recovery_model},
                            )
                        return (
                            "language_integrity_retranslation",
                            Path("language-integrity-retranslation/unresolved-input.jsonl"),
                            {"operation": "translation", "status": "language_integrity_retranslation",
                             "provider": recovery_provider, "model": recovery_model},
                        )
                    status = "routes_exhausted"
                elif provider.startswith("native-"):
                    status = ("native_route_pending" if provider in native_models
                              and requested_models.get(provider, model) == model else "repair_required")
                else:
                    role = "selective_rewrite" if rewrite else "judge_fallback"
                    adapter = adapters.get(provider, {})
                    authorized = (
                        provider in routes and (external_roles is None or role in external_roles)
                        and ("allowed_roles" not in adapter or role in adapter["allowed_roles"])
                    )
                    status = "external_route_required" if model and authorized else "repair_required"
                if status in {"native_route_pending", "external_route_required"}:
                    key = stable_hash([operation, provider, model])
                    filename = "review-rewrite.jsonl" if rewrite else "judge.jsonl"
                    return key, Path(key) / filename, {
                        **details, "status": status, "provider": provider, "model": model,
                    }
            # Retain unusable evidence separately for repair or explicit fallback approval.
            return f"{status}:{kind}", Path(status) / (kind + ".jsonl"), {**details, "status": status}

        for kind, segment, result in selected:
            if (refresh_private_findings and kind in {"rewrite", "rewrite_retry"}
                    and not result.metadata.get("rewrite_findings")):
                parents = _review_queue_parents([segment])
                segment = _pending_segment(segment, result)
                sealed = [segment]
                _issue_review_queue(work_dir, sealed, "confirmation", "private_findings_contract_upgrade", parents)
                segment = sealed[0]
                kind = "confirmation"
            if replan_primary and kind != "awaiting":
                segment = _replan_packaged_primary(
                    work_dir, segment, result, primary=primary, rewriter=rewriter,
                    fallback=fallback, models=native_models,
                )
            if (repair_model and kind == "rewrite_retry" and _language_retranslation_candidate(result)
                    and not _dialogue_tone_scope(result) and _LANGUAGE_REPAIR not in result.metadata
                    and _next_native_review_route(
                        result, routing.get("rewriters", []), stage="review-rewrite", route_models=route_models,
                        attempt_limits=attempt_limits, tier_limit=None, candidate_model_routes=candidate_model_routes,
                        model_limits=model_limits,
                    ) == ""):
                spent = _review_model_call_counts(result, repair_model, route_models)[0]
                if model_limits.get(repair_model) is None or spent < model_limits[repair_model]:
                    repair_parents.update(_review_queue_parents([segment]))
                    result.metadata[_LANGUAGE_REPAIR] = {
                        "provider": repair_provider, "model": repair_model, "prior_calls": spent,
                        "authorization": "user_requested",
                    }
                    segment = _pending_segment(segment, result)
            key, path, details = cohort(kind, result)
            if details.get("operation") == "translation" and "delivery_integrity_recovery" not in segment.metadata:
                from .language_policy import DEFAULT_TARGET_LANGUAGE

                parents = _review_queue_parents([segment])
                segment = _pending_segment(segment, result)
                segment = replace(segment, metadata={**segment.metadata, "delivery_integrity_recovery": {
                    "target_language": config.get("project", {}).get("target_language", DEFAULT_TARGET_LANGUAGE),
                    "instruction": "Translate original visible wording into the locked language; preserve protected identifiers. Do not copy the source as a successful translation.",
                }})
                sealed = [segment]
                _issue_review_queue(work_dir, sealed, "rewrite_retry", "language_integrity_retranslation", parents)
                segment = sealed[0]
            if account_model is not None:
                conservative_calls, exact_calls, exact_judge_calls = _review_model_call_counts(
                    result, account_model, route_models,
                )
                suffix = f"model-calls-{conservative_calls}-exact-{exact_calls}-judge-{exact_judge_calls}"
                key = f"{key}:{suffix}"
                path = path.parent / suffix / path.name
                details = {**details, "model_calls": conservative_calls, "exact_model_calls": exact_calls,
                           "exact_judge_calls": exact_judge_calls}
            groups.setdefault(key, (path, details, []))[2].append(segment)
    else:
        if account_model is not None:
            raise ValueError("E_NATIVE_REVIEW_ACCOUNT_EVIDENCE_REQUIRED")
        routes = {"judge": routing.get("reviewers"), "rewrite": routing.get("rewriters")}
        native_models, requested_models = {}, {}
        if any(routes.values()):
            from .model_policy import native_role_bindings
            from .native_runtime import native_runtime

            native_models = (native_runtime(work_dir) or {}).get("models", {})
            requested_models = native_role_bindings(config)
        route_models.update(native_models)
        eligible: dict[str, list[Segment]] = {"judge": [], "rewrite": []}
        holds: dict[str, str] = {}
        for kind, segment, result in selected:
            if kind == "awaiting":
                continue
            operation = operation_for(kind)
            if routes[operation] is None:
                continue  # Keep legacy queues usable when no route policy was supplied.
            if not routes[operation]:
                holds[segment.id] = "routes_exhausted"
                continue
            if operation == "rewrite":
                if _native_rewrite_round_limit_reached(result, max_rewrites):
                    holds[segment.id] = "routes_exhausted"
                    continue
                if not result.metadata.get("rewrite_issues"):
                    holds[segment.id] = "repair_required"
                    continue
            eligible[operation].append(segment)

        next_routes = {
            segment.id: provider
            for operation, segments in eligible.items() if segments
            for provider, items in partition_native_review_routes(
                segments, routes[operation], route_models=route_models,
                stage="review" if operation == "judge" else "review-rewrite",
                attempt_limits=routing.get("review_attempt_limits", {}),
                tier_limit=routing.get("strong_max_calls") if operation == "judge" else None,
                model_limits=routing.get("review_model_call_limits", {}),
            ).items()
            for segment in items
        }
        for kind, segment, _ in selected:
            key, path, details = kind, Path(kind + ".jsonl"), {}
            if kind == "awaiting":
                details = {"status": "awaiting"}
            else:
                operation = operation_for(kind)
                if routes[operation] is not None:
                    status = holds.get(segment.id)
                    provider = next_routes.get(segment.id, "")
                    model = route_models.get(provider, "")
                    if status is None:
                        if not provider:
                            status = "routes_exhausted"
                        elif provider.startswith("native-"):
                            status = ("native_route_pending" if provider in native_models
                                      and requested_models.get(provider, model) == model else "repair_required")
                        else:
                            role = "selective_rewrite" if operation == "rewrite" else "judge_fallback"
                            adapter = adapters.get(provider, {})
                            authorized = ((external_roles is None or role in external_roles)
                                          and ("allowed_roles" not in adapter or role in adapter["allowed_roles"]))
                            status = "external_route_required" if model and authorized else "repair_required"
                    details = {"operation": operation, "status": status}
                    if status in {"native_route_pending", "external_route_required"}:
                        key = stable_hash([operation, provider, model])
                        path = Path(key) / ("review-rewrite.jsonl" if operation == "rewrite" else "judge.jsonl")
                        details.update(provider=provider, model=model)
                    else:
                        key, path = f"{status}:{kind}", Path(status) / path
            groups.setdefault(key, (path, details, []))[2].append(segment)
    if output.exists():
        raise ValueError("E_NATIVE_REVIEW_OUTPUT_ALREADY_EXISTS")
    output.mkdir(parents=True)
    actions = {}
    for key, (relative, details, segments) in groups.items():
        authorized = [segment for segment in segments if segment.id in repair_parents] if audited else []
        if authorized:
            _issue_review_queue(work_dir, authorized, "rewrite_retry", "user_requested_language_repair",
                                {segment.id: repair_parents[segment.id] for segment in authorized})
        # Preserve real blank neighbors without dividing a compatible route.
        bound_adjacency = any(
            (not previous.next and current.source) or (not current.previous and previous.source)
            for previous, current in zip(segments, segments[1:])
        )
        path = output / relative
        if bound_adjacency:
            path = path.with_suffix(".json")
            _atomic_json(path, {
                "schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                "segments": [asdict(segment) for segment in segments],
            })
        else:
            _atomic_jsonl(path, (asdict(segment) for segment in segments))
        actions[key] = {"count": len(segments), "input": path.relative_to(work_dir).as_posix(), **details}
    return {"unreviewed": len(remaining), "missing": missing, "conflicting": conflicting, "queues": actions}


def materialize_delivery_candidates(
    work_dir: Path, source: Path, approved: Path, pending: list[Path],
    translation_failures: Path, output: Path, *, include_unreviewed: bool = False,
    report: Path | None = None, glossary: list[Any] | None = None,
    extra_patterns: list[str] | None = None, max_length_ratio: float = 4.0,
    target_language: str = "", recovery_dir: Path | None = None,
    default_source_language: str | None = None,
) -> dict[str, Any]:
    """Materialize explicit delivery decisions without approving candidates.

    Original review results, failure queues, generations and attempts are never
    changed. Pending candidates are included only with explicit authorization;
    exhausted or deterministically unsafe targets preserve their exact source.
    """
    require_control_plane_ready(work_dir)
    work_dir = work_dir.resolve()
    paths = [source, approved, translation_failures, output, *pending]
    if report is not None:
        paths.append(report)
    for path in paths:
        path.resolve().relative_to(work_dir)
    if output.resolve() in {
        p.resolve() for p in (source, approved, translation_failures, *pending)
    }:
        raise ValueError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    if report is not None and (
        report.resolve() in {path.resolve() for path in paths if path != report}
    ):
        raise ValueError("E_DELIVERY_REPORT_INVALID")
    if recovery_dir is not None:
        recovery_dir = recovery_dir.resolve()
        recovery_dir.relative_to(work_dir)
        if not include_unreviewed or recovery_dir.exists() or any(
            p.resolve().is_relative_to(recovery_dir) for p in paths
        ):
            raise ValueError("E_DELIVERY_RECOVERY_OUTPUT_INVALID")
    require_inventory_attestation(work_dir, source)
    segments = read_segments(source)
    by_id = {s.id: s for s in segments}
    results = {}
    pending_results: dict[str, TranslationResult] = {}
    pending_segments: dict[str, Segment] = {}
    for result in read_translation_results(approved):
        original = by_id.get(result.segment_id)
        if (original is None or result.segment_id in results or result.source != original.source
                or result.status != "reviewed" or result.acceptance_authority != "reviewer"
                or result.candidate_digest != stable_hash(result.text)
                or not any(a.stage in {"review", "review-confirm", "review-triage"}
                           and a.status == "approved"
                           and a.candidate_generation == result.candidate_generation
                           for a in result.attempts)):
            raise ValueError("E_NATIVE_REVIEW_ACCEPTED_RESULT_INVALID")
        results[result.segment_id] = result
    for path in pending:
        candidates = read_segments(path)
        _require_candidate_bindings(candidates, "rewrite")
        for segment in candidates:
            original = by_id.get(segment.id)
            if (
                original is None
                or segment.id in results
                or segment.id in pending_results
                or segment.source != original.source
            ):
                raise ValueError("E_DELIVERY_CANDIDATE_SET_INVALID")
            result = _bound_result(segment)
            if not result.text.strip() or result.candidate_digest != stable_hash(result.text):
                raise ValueError("E_NATIVE_REVIEW_CANDIDATE_STALE")
            result.status = "accepted_unreviewed"
            result.acceptance_authority = "user_policy"
            result.review_outcome = "unresolved"
            result.metadata["delivery_review_status"] = "not_approved"
            result.metadata["delivery_inclusion_authority"] = "user"
            pending_results[segment.id] = result
            if recovery_dir is not None:
                pending_segments[segment.id] = segment

    covered_ids = set(results) | set(pending_results)
    failures = read_segments(translation_failures)
    failure_ids = {s.id for s in failures}
    if (len(failure_ids) != len(failures)
            or failure_ids != set(by_id) - covered_ids
            or any(s.source != by_id[s.id].source for s in failures)):
        raise ValueError("E_DELIVERY_TRANSLATION_QUEUE_MISMATCH")
    if include_unreviewed:
        results.update(pending_results)

    safe_results: dict[str, TranslationResult] = {}
    integrity_rejections: list[dict[str, Any]] = []
    issue_counts: dict[str, int] = {}
    for segment in segments:
        result = results.get(segment.id)
        if result is None:
            continue
        issues = validate_integrity(
            segment,
            result.text,
            glossary or [],
            extra_patterns=extra_patterns,
            max_length_ratio=max_length_ratio,
            default_source_language=default_source_language,
        )
        language_issues = target_language_review_reasons(
            result.text, target_language, segment.metadata
        )
        if not issues and not language_issues:
            safe_results[segment.id] = result
            continue
        codes = list(
            dict.fromkeys(
                [issue.code for issue in issues] + language_issues
            )
        )
        integrity_rejections.append({"target_id": segment.id, "issue_codes": codes})
        for code in codes:
            issue_counts[code] = issue_counts.get(code, 0) + 1
        preserved = replace(result)
        preserved.text = segment.source
        preserved.status = "source_preserved"
        preserved.candidate_digest = stable_hash(segment.source)
        preserved.review_outcome = "unresolved"
        preserved.acceptance_authority = "integrity_gate"
        preserved.resolution_code = FailureCode.INTEGRITY_INVALID.value
        preserved.metadata = {
            **result.metadata,
            "delivery_review_status": "source_preserved",
            "integrity_issue_codes": codes,
        }
        preserved.attempts = [
            *result.attempts,
            AttemptRecord(
                stage="delivery-integrity",
                provider="core",
                status="rejected",
                issues=codes,
                issue_code=FailureCode.INTEGRITY_INVALID.value,
                candidate_generation=result.candidate_generation,
            ),
        ]
        safe_results[segment.id] = preserved

    for segment in failures:
        safe_results[segment.id] = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text=segment.source,
            status="source_preserved",
            candidate_digest=stable_hash(segment.source),
            review_outcome="unresolved",
            acceptance_authority="route_exhaustion",
            resolution_code=FailureCode.SOURCE_PRESERVED.value,
            metadata={
                **{
                    key: value
                    for key, value in segment.metadata.items()
                    if key not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}
                },
                "delivery_review_status": "source_preserved",
            },
        )

    ordered = [safe_results[s.id] for s in segments if s.id in safe_results]
    reviewed_included = sum(result.status == "reviewed" for result in ordered)
    report_payload = {
        "schema": "parr0t.delivery-selection.v1",
        "records": len(segments),
        "included": len(ordered),
        "reviewed": reviewed_included,
        "included_unreviewed": sum(
            result.status == "accepted_unreviewed" for result in ordered
        ),
        "translation_failed": len(failures),
        "integrity_rejected": len(integrity_rejections),
        "source_preserved_total": sum(
            result.status == "source_preserved" for result in ordered
        ),
        "integrity_issue_counts": dict(sorted(issue_counts.items())),
        "integrity_rejections": integrity_rejections,
    }
    output_payload = {"results": [item.to_dict() for item in ordered]}
    cached = output.exists()
    if cached:
        if json.loads(output.read_text(encoding="utf-8-sig")) != output_payload:
            raise ValueError("E_DELIVERY_OUTPUT_ALREADY_EXISTS")
    if report is not None and report.exists():
        if json.loads(report.read_text(encoding="utf-8-sig")) != report_payload:
            raise ValueError("E_DELIVERY_REPORT_ALREADY_EXISTS")
    if not cached:
        write_results(output, ordered)
    if report is not None and not report.exists():
        _atomic_json(report, report_payload)
    if recovery_dir is not None:
        rejected = {row["target_id"]: row["issue_codes"] for row in integrity_rejections}
        recover = recovery_dir / "integrity-rejected.jsonl"
        carry = recovery_dir / "carried-user-candidates.jsonl"
        recovery_dir.mkdir(parents=True, exist_ok=False)
        _atomic_jsonl(recover, (
            asdict(replace(segment, metadata={
                **segment.metadata, "delivery_integrity_recovery": {
                    "target_language": target_language, "issue_codes": rejected[segment.id],
                    "instruction": "Translate from the original into natural target-language text. "
                                   "Do not return a source copy or romanization; preserve protected tokens.",
                },
            })) for segment in segments if segment.id in rejected
        ))
        _atomic_jsonl(carry, (
            asdict(pending_segments[segment.id]) for segment in segments
            if segment.id in pending_segments and segment.id not in rejected
        ))
        recovery_summary = {"recovery_input": recover.relative_to(work_dir).as_posix(),
                            "carried_candidates": carry.relative_to(work_dir).as_posix()}
    else:
        recovery_summary = {}
    return {
        **{key: value for key, value in report_payload.items() if key != "integrity_rejections"},
        "cached": cached,
        "artifact": output.relative_to(work_dir).as_posix(),
        "report": report.relative_to(work_dir).as_posix() if report is not None else None,
        **recovery_summary,
    }


def _compact_verdict(text: str) -> Any:
    stripped = text.strip()
    raw = json.loads(stripped) if stripped.startswith("{") else _parse_plain_review_verdict(text)
    if not isinstance(raw, dict) or set(raw) - {"verdict", "issues", "findings"}:
        raise ValueError("E_NATIVE_REVIEW_VERDICT_INVALID")
    return LocalizationOrchestrator._review_verdict_envelope(raw)


def _qualified_packaged_review_contexts(work_dir, worksets, shipped, config, *, selection_mode="strict"):
    """Validate every qualified row before applying the explicit package selection."""
    from .context_analysis import CONTEXT_DISPOSITION_DETERMINISTIC_UI, build_context_preflight, merge_context_parts
    from .data_plane_task import (
        _chunk_localization, _context_binding, _context_fragment_index, _context_localization, _find_context_fragment,
        _load_context_manifest, _load_one_context_chunk, _segment_from_context_row, context_contract_fingerprints,
    )
    from .prompts import _shared_context

    references = {}

    def document(path):
        _delivery_catalog_path(work_dir, path.relative_to(work_dir))
        body = path.read_bytes()
        references[path.relative_to(work_dir).as_posix()] = hashlib.sha256(body).hexdigest()
        return json.loads(body)

    def unfocused(row):
        return replace(row, metadata={key: value for key, value in row.metadata.items()
                                     if key not in _CONTEXT_REVIEW_ENRICHMENT_FIELDS})

    for name in ("game-l10n.json", config.get("files", {}).get("glossary", "context/glossary.json"),
                 config.get("files", {}).get("characters", "context/characters.json")):
        if (work_dir / name).is_file():
            document(work_dir / name)

    attestation = document(work_dir / ".game-l10n/inventory-attestation.json")
    source = Path(attestation["primary_path"])
    state = require_inventory_attestation(work_dir, source, config=config, allow_agreed_work_cohort=True)
    document(source)
    if state.get("independent_path"):
        document(Path(state["independent_path"]))
    current = {row.id: row for row in read_segments(source)}
    deterministic = {row["target_id"] for row in build_context_preflight(list(current.values()))["overrides"]
                     if row["disposition"] == CONTEXT_DISPOSITION_DETERMINISTIC_UI}
    localization = _context_localization(work_dir, config)
    characters = {item.name: item for item in localization["characters"]}
    fragments = _context_fragment_index(work_dir)
    fragment_bindings = {}
    for binding_id, candidates in fragments.items():
        for _, fragment in candidates:
            if isinstance(fragment.get("result_id"), str):
                fragment_bindings.setdefault(fragment["result_id"], set()).add(binding_id)
    qualified, wanted, inputs_by_path = {}, {}, []
    for path in worksets:
        payload = document(path)
        manifest_id = payload.get("context_manifest_id")
        if (payload.get("schema") != "parr0t.context-qualified-workset.v1"
                or payload.get("adjacency") != "bound"
                or not isinstance(manifest_id, str) or len(manifest_id) != 64
                or any(c not in "0123456789abcdef" for c in manifest_id)):
            raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
        rows = read_segments(path)
        for row in rows:
            if row.id in qualified or (selection_mode == "strict" and row.id not in shipped):
                raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
            qualified[row.id] = row
        wanted.setdefault(manifest_id, set()).update(row.id for row in rows)
        inputs_by_path.append((manifest_id, rows))
    if not qualified:
        raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
    projections = {}
    for manifest_id, targets in wanted.items():
        manifest_path = work_dir / ".game-l10n/context-progress/manifests" / (manifest_id + ".json")
        manifest = document(manifest_path)
        _, manifest = _load_context_manifest(work_dir, {
            "input_context_manifest": manifest_path.relative_to(work_dir).as_posix(),
            "context_manifest_id": manifest_id,
            "context_source_policies": manifest.get("content_source_policies"),
            "content_source_policy": manifest.get("content_source_policy"),
        }, expand_chunks=False)
        if manifest["context_contract_fingerprints"] != context_contract_fingerprints():
            raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
        projected = {}
        bound_chunks = {binding_id for target in targets
                        if isinstance(fragment_id := qualified[target].metadata.get("parr0t_context_fragment_id"), str)
                        for binding_id in fragment_bindings.get(fragment_id, ())}
        for entry in manifest["chunks"]:
            if entry["binding_id"] not in bound_chunks:
                continue
            chunk = _load_one_context_chunk(work_dir, entry)
            rows = [_segment_from_context_row(row) for row in chunk["rows"]]
            if not any(row.id in targets for row in rows):
                continue
            if "payload_sha256" in entry:
                document(work_dir / ".game-l10n/context-progress/chunks" / (entry["payload_sha256"] + ".json"))
            if any(row.id not in current or unfocused(row) != unfocused(current[row.id]) for row in rows):
                raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
            inputs = _chunk_localization(rows, localization).get("localization_inputs")
            if (chunk["binding"].get("source_digest") != stable_hash([asdict(row) for row in rows])
                    or (stable_hash(inputs) if inputs else None) != chunk["binding"].get("localization_inputs_digest")):
                raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
            policy = next((item for item in manifest.get("content_source_policies", [])
                           if item["policy_digest"] == chunk["binding"].get("content_source_policy_digest")),
                          manifest.get("content_source_policy"))
            if (chunk["binding"].get("content_source_policy_digest") is not None and policy is None
                    or _context_binding(rows,
                        source_inventory_fingerprint=chunk["binding"]["source_inventory_fingerprint"],
                        resolved_context_mode=manifest["resolved_context_mode"],
                        contract_fingerprints=context_contract_fingerprints(), localization=localization,
                        content_source_policy=policy, semantic_route=chunk["binding"].get("semantic_route", ""),
                        runtime_model=chunk["binding"].get("runtime_model", "")) != chunk["binding"]):
                raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
            found = _find_context_fragment(fragments, binding=chunk["binding"], rows=chunk["rows"],
                                           content_source_policy=policy)
            if found is None:
                continue
            fragment_path, fragment = found
            document(fragment_path)
            pack = merge_context_parts([fragment["context_part"]], manifest["resolved_context_mode"])
            for row in rows:
                if row.id not in targets:
                    continue
                if row.id in projected:
                    raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
                focus = _shared_context(localization["project"], row, localization["glossary"],
                                        characters.get(row.speaker), pack, focused=True)
                evidence = {key: focus[key] for key in _CONTEXT_FOCUS_FIELDS if focus[key]}
                projected[row.id] = replace(row, metadata={**row.metadata,
                    "parr0t_focused_context": evidence, "parr0t_context_fragment_id": fragment["result_id"]})
        projections[manifest_id] = projected
    for manifest_id, rows in inputs_by_path:
        for row in rows:
            original = current.get(row.id)
            raw = replace(row, metadata={key: value for key, value in row.metadata.items()
                                        if key not in _CONTEXT_REVIEW_ENRICHMENT_FIELDS})
            baseline = (replace(original, metadata={key: value for key, value in original.metadata.items()
                                                    if key not in _CONTEXT_REVIEW_ENRICHMENT_FIELDS})
                        if original is not None else None)
            if (raw != baseline
                    or not _reviewed_display_operand(row)
                    or (row != projections[manifest_id].get(row.id)
                        and not (row.id in deterministic and row == original))):
                raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_INVALID")
    selected = {key: qualified[key] for key in current if key in qualified and key in shipped}
    return selected, {
        "selection_mode": selection_mode, "total_qualified": len(qualified),
        "selected": len(selected), "nonpackage_pending": len(qualified) - len(selected),
        "qualified_targets_digest": stable_hash(sorted(qualified)),
        "selected_targets_digest": stable_hash(sorted(selected)),
        "inventory_fingerprint": state["primary_fingerprint"], "files": references}


def _prepare_current_context_draft_review(work_dir, archive, binding, *, archive_sha256, shipped, prior,
                                          worksets, provider, model, max_calls, config, target_language,
                                          engine_controls, integrity, models, selection_mode):
    from .data_plane_task import _package_user_approval_rows
    from .store import exclusive_file_lock

    def digest(path):
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    result_path = _delivery_catalog_path(work_dir, binding["result"])
    if digest(result_path) != binding["result_sha256"] or digest(archive) != archive_sha256:
        raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    acceptance = _package_user_approval_rows(work_dir, binding)
    contexts, context_proof = _qualified_packaged_review_contexts(
        work_dir, worksets, shipped, config, selection_mode=selection_mode)
    proof = {"kind": "new_current_context_first_review", "archive_sha256": archive_sha256,
             "result": binding["result"], "result_sha256": binding["result_sha256"],
             "acceptance_receipt": binding["acceptance_receipt"], "current_context": context_proof,
             "selection_mode": selection_mode, "original_authored_context_claimed": False}
    selection = {key: context_proof[key] for key in
                 ("selection_mode", "total_qualified", "selected", "nonpackage_pending")}
    counts = Counter()
    held = set()
    approved = {row.segment_id for row, is_approved, _ in _bound_delivery_snapshots(
        work_dir, Counter(), approval_contexts=contexts, on_held_approval=lambda row, state: held.add(row.segment_id))
                if is_approved} if contexts else set()
    prepared, keys, scopes, existing = [], [], {}, set()
    root = work_dir / ".game-l10n/native/current-context-first-review"
    root.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(root / "preparation.lock", issue_code="E_PACKAGED_DRAFT_FIRST_REVIEW_BUSY"):
        registry_path = root / "bindings.json"
        registry = json.loads(registry_path.read_bytes()) if registry_path.exists() else {}
        checked_queues = set()
        proof_path = root / "authorities" / (stable_hash(proof) + ".json")
        if not proof_path.exists():
            _atomic_json(proof_path, proof)
        elif json.loads(proof_path.read_bytes()) != proof:
            raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_BINDING_CHANGED")
        proof_reference = {"authority": proof_path.relative_to(work_dir).as_posix(), "sha256": digest(proof_path)}
        for target, segment in contexts.items():
            row = prior[target]
            if row.source != segment.source or row.candidate_digest != stable_hash(row.text):
                raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
            if (row.status != "accepted_unreviewed" or row.acceptance_authority != "user_policy"
                    or not _approved_package_row(work_dir, row, acceptance)):
                raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
            approval_state, _ = _review_approval_state(work_dir, row, segment=segment, match_result=False)
            if approval_state != "missing" or target in approved or target in held or any(
                    item.stage in JUDGE_STAGES and item.status in {"approved", "advisory_ok"}
                    and item.operational is not True for item in row.attempts):
                counts["already_reviewed_or_held"] += 1
                continue
            key = stable_hash([target, row.source, row.candidate_generation, row.candidate_digest])
            scope = stable_hash([stable_hash(row.to_dict()), asdict(segment), provider, model, max_calls, selection_mode])
            if key in registry:
                previous = registry[key]
                if previous["scope_sha256"] != scope:
                    raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_ALREADY_BOUND")
                if previous["input"] not in checked_queues:
                    queue = _delivery_catalog_path(work_dir, previous["input"])
                    if digest(queue) != previous["input_sha256"]:
                        raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_BINDING_CHANGED")
                    checked_queues.add(previous["input"])
                existing.add(previous["input"])
                counts["already_queued"] += 1
                continue
            if _review_model_call_counts(row, model, models)[0] >= max_calls:
                counts["model_limit"] += 1
                continue
            if (target_language_review_reasons(row.text, target_language, segment.metadata)
                    or engine_controls.findall(row.source) != engine_controls.findall(row.text)
                    or validate_integrity(segment, row.text, **integrity)):
                counts["unsafe_candidate"] += 1
                continue
            candidate = {"text": row.text, "generation": row.candidate_generation,
                         "digest": row.candidate_digest, "provider": row.translator,
                         **{name: row.metadata[name] for name in ("content_provenance", "content_provenance_lineage")
                            if name in row.metadata}}
            saved = replace(row, metadata={**row.metadata, _PACKAGED_DRAFT_REVIEW: {
                "archive_sha256": archive_sha256, "provider": provider, "model": model, "max_calls": max_calls,
                "current_context_first_review": proof_reference}})
            saved.metadata.pop(_SAME_MODEL_FALLBACK, None)
            bound = replace(segment, metadata={**segment.metadata, CANDIDATE_METADATA_KEY: candidate})
            prepared.append(_pending_segment(bound, saved))
            keys.append(key)
            scopes[key] = scope
        # Fence every original input before publishing any new review authority.
        for name, expected in context_proof["files"].items():
            if digest(_delivery_catalog_path(work_dir, name)) != expected:
                raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_CHANGED")
        if (digest(result_path) != binding["result_sha256"] or digest(archive) != archive_sha256
                or _package_user_approval_rows(work_dir, binding) != acceptance):
            raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
        input_path = None
        if prepared:
            destination = root / "queues" / stable_hash([selection_mode, sorted(keys)])
            input_path = destination / "strong-input.json"
            _issue_review_queue(work_dir, prepared, "escalation", stable_hash(proof), {})
            _atomic_json(input_path, {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                      "segments": [asdict(row) for row in prepared]})
            write_results(destination / "accepted.json", [])
            queue_digest = digest(input_path)
            for key in keys:
                registry[key] = {"scope_sha256": scopes[key], "input": input_path.relative_to(work_dir).as_posix(),
                                 "input_sha256": queue_digest}
            _atomic_json(registry_path, registry)
    return {"records": len(shipped), **selection, "queued": len(prepared), "prior_approved": 0,
            "status": ("no_package_overlap" if not contexts else "review_queued" if prepared
                       else "already_queued" if existing else "no_review_queued"),
            **counts, "model": model, "max_calls": max_calls,
            "input": input_path.relative_to(work_dir).as_posix() if input_path else None,
            "existing_review_inputs": sorted(existing), "original_authored_context_claimed": False,
            "current_context_bound": True}


def _current_context_first_review_task_output(work_dir, source, segments):
    """Keep an initial first-review receipt on one canonical native manifest."""
    initial, authorities, receipts = [], {}, {}
    for segment in segments:
        state = segment.metadata.get(REVIEW_STATE_KEY, {})
        scope = state.get("metadata", {}).get(_PACKAGED_DRAFT_REVIEW, {})
        reference = scope.get("current_context_first_review")
        if reference is None:
            initial.append(False)
            continue
        name = reference["authority"]
        if name not in authorities:
            body = _delivery_catalog_path(work_dir, name).read_bytes()
            proof = json.loads(body)
            authorities[name] = (hashlib.sha256(body).hexdigest(), stable_hash(proof), proof)
        if authorities[name][0] != reference["sha256"]:
            raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_BINDING_CHANGED")
        key = state["queue_receipt"]
        if key not in receipts:
            receipts[key] = json.loads(_review_receipt_path(work_dir, key).read_bytes())
        receipt = receipts[key]
        initial.append(receipt["route"] == "escalation" and receipt["predecessor"] == authorities[name][1])
    if not any(initial):
        return None
    if not all(initial):
        raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_BINDING_CHANGED")
    checked = set()
    for _, _, proof in authorities.values():
        for name, expected_digest in proof["current_context"]["files"].items():
            if name in checked:
                continue
            with _delivery_catalog_path(work_dir, name).open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != expected_digest:
                    raise ValueError("E_PACKAGED_DRAFT_CURRENT_CONTEXT_CHANGED")
            checked.add(name)
    registry = json.loads((work_dir / ".game-l10n/native/current-context-first-review/bindings.json").read_bytes())
    expected = set()
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    for segment in segments:
        candidate = segment.metadata[CANDIDATE_METADATA_KEY]
        entry = registry[stable_hash([segment.id, segment.source, candidate["generation"], candidate["digest"]])]
        if (source != _delivery_catalog_path(work_dir, entry["input"])
                or source_digest != entry["input_sha256"]):
            raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_BINDING_CHANGED")
        expected.add(entry["input"])
    if len(expected) != 1:
        raise ValueError("E_PACKAGED_DRAFT_FIRST_REVIEW_BINDING_CHANGED")
    return source.parent / "tasks"


def _prepare_packaged_draft_review(
    work_dir: Path, archive: Path, binding: dict, output: Path, *, archive_sha256: str,
    expected_records: int, max_calls: int, config: dict, target_language: str, engine_controls: Any,
    worksets: Iterable[Path] = (), current_context_selection: str = "strict",
    **integrity: Any,
) -> dict[str, Any]:
    from zipfile import ZipFile

    from .data_plane_task import _check_reviewed_text_archive_integrity
    from .model_policy import NATIVE_ROLE_ROUTES, native_role_bindings
    from .native_runtime import native_runtime
    from .release_checkpoint import CHECKPOINT_NAME

    routing = config["routing"]
    provider = NATIVE_ROLE_ROUTES["review-fallback"]
    models = native_runtime(work_dir, required=True)["models"]
    model = models.get(provider)
    worksets = tuple(worksets)
    if (current_context_selection not in {"strict", "intersect-package"}
            or (current_context_selection != "strict" and not worksets)):
        raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    if ((output.exists() and not worksets) or expected_records < 1 or max_calls < 1 or not model
            or native_role_bindings(config).get(provider) != model
            or provider not in routing["reviewers"]
            or not routing.get("review_triagers")
            or max_calls > routing.get("review_model_call_limits", {}).get(model, 0)):
        raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    if worksets:
        # First review admits an immutable archive, not its legacy review authority.
        # Each selected draft still needs its exact acceptance and current context below.
        _check_reviewed_text_archive_integrity(work_dir, archive, binding)
    with ZipFile(archive) as source:
        entries = json.loads(source.read(CHECKPOINT_NAME))["entries"]
    shipped = {row["id"] for row in entries if row["status"] == "accepted_unreviewed"}
    if len(shipped) != expected_records:
        raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    prior = {row.segment_id: row for row in read_translation_results(work_dir / binding["result"])
             if row.segment_id in shipped}
    if set(prior) != shipped:
        raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    if worksets:
        return _prepare_current_context_draft_review(
            work_dir, archive, binding, archive_sha256=archive_sha256, shipped=shipped, prior=prior,
            worksets=worksets, provider=provider, model=model, max_calls=max_calls, config=config,
            target_language=target_language, engine_controls=engine_controls, integrity=integrity, models=models,
            selection_mode=current_context_selection)
    picked = []
    counts: Counter[str] = Counter()
    for segment in read_segments(work_dir / binding["inventory"]):
        row = prior.pop(segment.id, None)
        if row is None:
            continue
        if row.source != segment.source or row.candidate_digest != stable_hash(row.text):
            raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
        candidate = {"text": row.text, "generation": row.candidate_generation,
                     "digest": row.candidate_digest, "provider": row.translator}
        for key in ("content_provenance", "content_provenance_lineage"):
            if key in row.metadata:
                candidate[key] = row.metadata[key]
        bound = replace(segment, metadata={**segment.metadata, CANDIDATE_METADATA_KEY: candidate})
        if _review_candidate_locked(work_dir, bound):
            counts["already_locked"] += 1
            continue
        row.metadata.pop(_SAME_MODEL_FALLBACK, None)
        row.metadata[_PACKAGED_DRAFT_REVIEW] = {
            "archive_sha256": archive_sha256, "provider": provider, "model": model, "max_calls": max_calls,
        }
        prior_ok = _packaged_draft_review_ok(row)
        if (prior_ok and not target_language_review_reasons(row.text, target_language, segment.metadata)
                and engine_controls.findall(row.source) == engine_controls.findall(row.text)
                and not validate_integrity(segment, row.text, **integrity)):
            counts["unproven_original_review_context"] += 1
        elif _review_model_call_counts(row, model, models)[0] >= max_calls:
            counts["model_limit"] += 1
        else:
            picked.append(_pending_segment(bound, row))
    if prior:
        raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
    output.mkdir(parents=True)
    write_results(output / "accepted.json", [])
    # A prior verdict without its original context is held, not reapproved or replayed.
    input_path = output / "strong-input.json"
    if picked:
        _issue_review_queue(work_dir, picked, "escalation", archive_sha256, {})
        _atomic_json(input_path, {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                  "segments": [asdict(row) for row in picked]})
    return {"records": expected_records, "queued": len(picked), "prior_approved": 0, **counts,
            "model": model, "max_calls": max_calls,
            "input": input_path.relative_to(work_dir).as_posix() if picked else None}


def _packaged_draft_review_ok(result: TranslationResult) -> AttemptRecord | None:
    scope = result.metadata.get(_PACKAGED_DRAFT_REVIEW)
    if not scope:
        return None
    return next((
        attempt for attempt in reversed(result.attempts)
        if attempt.stage in JUDGE_STAGES and attempt.operational is not True
        and attempt.candidate_generation == result.candidate_generation
        and (attempt.provider, attempt.model) == (scope["provider"], scope["model"])
        and attempt.status in {"approved", "advisory_ok"}
    ), None)


def _approve_packaged_draft(result: TranslationResult, provider: str, model: str) -> None:
    lineage = result.metadata.get("content_provenance_lineage") or [result.metadata.get("content_provenance", {})]
    author = lineage[-1].get("model")
    result.status = "reviewed"
    result.reviewer = provider
    result.review_outcome = "approved"
    result.acceptance_authority = "reviewer"
    result.metadata.pop("delivery_review_status", None)
    result.metadata.pop("delivery_inclusion_authority", None)
    result.metadata.update(review_tier="strong", review_independence=(
        "same_model" if author == model else "different_model" if author else "not_established"
    ))


def _bound_result(segment: Segment) -> TranslationResult:
    candidate = segment.metadata[CANDIDATE_METADATA_KEY]
    metadata = {
        key: value
        for key, value in segment.metadata.items()
        if key not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY, _SAME_MODEL_FALLBACK}
    }
    context_key = _delivery_context_key(segment)
    if context_key is None:
        metadata.pop("delivery_context_fingerprint", None)
    else:
        metadata["delivery_context_fingerprint"] = stable_hash(context_key)
    if "content_provenance" in candidate:
        provenance = candidate["content_provenance"]
        if not isinstance(provenance, dict):
            raise ValueError("E_OUTPUT_PROVENANCE_INVALID")
        metadata["content_provenance"] = dict(provenance)
    lineage = candidate.get("content_provenance_lineage")
    if lineage is not None:
        if (
            not isinstance(lineage, list)
            or not lineage
            or not all(isinstance(item, dict) for item in lineage)
        ):
            raise ValueError("E_OUTPUT_PROVENANCE_INVALID")
        metadata["content_provenance_lineage"] = [
            dict(item) for item in lineage
        ]
    result = TranslationResult(
        segment_id=segment.id,
        source=segment.source,
        text=candidate["text"],
        translator=candidate["provider"],
        candidate_generation=candidate["generation"],
        candidate_digest=candidate["digest"],
        metadata=metadata,
    )
    saved = segment.metadata.get(REVIEW_STATE_KEY)
    if saved is not None:
        if not isinstance(saved, dict):
            raise ValueError("E_NATIVE_REVIEW_STATE_INVALID")
        if (
            saved.get("candidate_digest") != candidate["digest"]
            or saved.get("candidate_generation") != candidate["generation"]
        ):
            raise ValueError("E_NATIVE_REVIEW_STATE_STALE")
        result.attempts = [AttemptRecord(**item) for item in saved.get("attempts", [])]
        result.metadata.update(saved.get("metadata", {}))
        result.errors = list(saved.get("errors", []))
    return result


def _pending_segment(segment: Segment, result: TranslationResult) -> Segment:
    # Carry only review history and categorical selection, never another copy
    # of source, candidate, or context inside metadata.
    state = {
        "candidate_generation": result.candidate_generation,
        "candidate_digest": result.candidate_digest,
        "attempts": [asdict(item) for item in result.attempts],
        "errors": result.errors,
        "metadata": {key: result.metadata[key] for key in (
            "review_tier", "review_category", "strong_review_reasons", "rewrite_issues", "rewrite_findings",
            "target_language_risk", "native_confirmation_pending", _SAME_MODEL_FALLBACK,
            _JAPANESE_REOPEN, _PACKAGED_DRAFT_REVIEW,
            _LANGUAGE_REPAIR, _HELD_APPROVAL_CONFIRMATION,
        ) if key in result.metadata},
    }
    finding = state["metadata"].get("rewrite_findings")
    if finding and (finding["candidate_generation"], finding["candidate_digest"]) != (
        result.candidate_generation, result.candidate_digest,
    ):
        state["metadata"].pop("rewrite_findings")
    return replace(segment, metadata={**segment.metadata, REVIEW_STATE_KEY: state})


def partition_native_review_routes(
    segments: list[Segment], routes: list[str], *, stage: str,
    route_models: dict[str, str] | None = None,
    attempt_limits: dict[str, int] | None = None,
    model_limits: dict[str, int] | None = None,
    tier_limit: int | None = None,
    candidate_model_routes: dict[str, str] | None = None,
) -> dict[str, list[Segment]]:
    """Partition pending candidates in configured route order, preserving source order.

    The empty route denotes exhaustion; external routes remain visible rather
    than being skipped to reach a native adapter.
    """
    groups: dict[str, list[Segment]] = {route: [] for route in routes}
    groups[""] = []
    models = route_models if route_models is not None else {}
    limits = attempt_limits if attempt_limits is not None else {}
    for segment in segments:
        selected = _next_native_review_route(
            _bound_result(segment), routes, stage=stage, route_models=models,
            attempt_limits=limits, tier_limit=tier_limit, candidate_model_routes=candidate_model_routes,
            model_limits=model_limits,
        )
        if selected is None:
            raise ValueError("E_INDEPENDENT_REVIEW_ROUTE_INVALID")
        groups.setdefault(selected, []).append(segment)
    return {route: items for route, items in groups.items() if items}


def _language_repair_route(
    result: TranslationResult, route_models: dict[str, str], model_limits: dict[str, int] | None = None,
) -> str | None:
    repair = result.metadata.get(_LANGUAGE_REPAIR)
    if not repair:
        return None
    provider, model = repair["provider"], repair["model"]
    if route_models.get(provider) != model:
        return ""
    spent = _review_model_call_counts(result, model, route_models)[0]
    if spent > repair["prior_calls"]:
        return None  # Consumed authorization; do not reset it for another candidate.
    if (spent != repair["prior_calls"] or not _language_retranslation_candidate(result)
            or (model_limits and model in model_limits and spent >= model_limits[model])):
        return ""
    return provider


def _next_native_review_route(
    result: TranslationResult, routes: list[str], *, stage: str, route_models: dict[str, str],
    attempt_limits: dict[str, int], tier_limit: int | None,
    candidate_model_routes: dict[str, str] | None,
    model_limits: dict[str, int] | None = None,
) -> str | None:
    scope = result.metadata.get(_PACKAGED_DRAFT_REVIEW)
    if scope and scope.get("kind") == "primary-fallback":
        route = _primary_fallback_route(result, scope, stage, route_models, model_limits)
        return route if not route or route in routes else None
    if scope := _dialogue_tone_scope(result):
        return _dialogue_tone_route(result, scope, stage, route_models, model_limits)
    if stage == "review-rewrite":
        repair_route = _language_repair_route(result, route_models, model_limits)
        if repair_route is not None:
            return repair_route
    if stage == "review":
        if packaged := result.metadata.get(_PACKAGED_DRAFT_REVIEW):
            provider, model = packaged["provider"], packaged["model"]
            if provider not in routes or route_models.get(provider) != model:
                return None
            return provider if _review_model_call_counts(result, model, route_models)[0] < (
                _packaged_review_limit(packaged, model_limits)
            ) else ""
        last = _last_review_attempt(result)
        if last and last.status == "approved" and not result.metadata.get("rewrite_issues"):
            return ""
        if same_model := result.metadata.get(_SAME_MODEL_FALLBACK):
            provider, model = same_model["provider"], same_model["model"]
            if provider not in routes or route_models.get(provider) != model:
                return None
            limit = review_call_limit(provider, routes, attempt_limits, model=model, tier_limit=tier_limit)
            if model_limits and model in model_limits:
                limit = min(limit, model_limits[model]) if limit is not None else model_limits[model]
            spent, _, _ = _review_model_call_counts(result, model, route_models)
            return provider if spent == same_model.get("prior_calls", 0) and (limit is None or limit > spent) else ""
        if candidate_model_routes:
            lineage = result.metadata.get("content_provenance_lineage") or [
                result.metadata.get("content_provenance", {})
            ]
            authored_model = lineage[-1].get("model")
            if authored_model in candidate_model_routes:
                override = candidate_model_routes[authored_model]
                override_model = route_models.get(override)
                if not override_model:
                    return None
                routes = [override]
    packaged_rewrite = result.metadata.get(_PACKAGED_DRAFT_REVIEW) if stage == "review-rewrite" else None
    if packaged_rewrite:
        model = packaged_rewrite["model"]
        routes = [route for route in routes if route.startswith("native-") and route_models.get(route) == model]
        if not routes:
            return None
        if _review_model_call_counts(result, model, route_models)[0] >= _packaged_review_limit(
            packaged_rewrite, model_limits,
        ):
            return ""
    current_attempts = [
        item for item in result.attempts
        if item.candidate_generation == result.candidate_generation
    ]
    _refusal_language_issues = frozenset({"target_script_absent", "target_script_contamination"})
    for idx, route in enumerate(routes):
        model = route_models.get(route, "")
        has_later_alt_model = any(
            route_models.get(later, "") != model
            for later in routes[idx + 1:]
        )
        if any(
            item.provider == route and model and item.model == model
            and item.candidate_generation < result.candidate_generation
            and item.operational is not True and item.status in {"error", "refused"}
            and (item.stage in JUDGE_STAGES if stage == "review"
                 else item.stage == stage or item.stage.startswith(stage + "-"))
            for item in result.attempts
        ):
            continue
        if (
            stage == "review"
            and model
            and has_later_alt_model
            and any(
                item.model == model
                and item.stage == "review-rewrite"
                and item.candidate_generation <= result.candidate_generation
                and item.operational is not True
                and item.status in {"error", "refused"}
                and (
                    not item.issues
                    or bool(_refusal_language_issues.intersection(item.issues))
                )
                for item in result.attempts
            )
        ):
            continue
        if (
            stage == "review-rewrite"
            and model
            and has_later_alt_model
            and any(
                item.model == model
                and item.candidate_generation <= result.candidate_generation
                and item.operational is not True
                and (
                    (item.stage in JUDGE_STAGES and item.status == "refused")
                    or (
                        item.stage == "review-rewrite"
                        and item.status in {"error", "refused"}
                        and (
                            not item.issues
                            or bool(_refusal_language_issues.intersection(item.issues))
                        )
                    )
                )
                for item in result.attempts
            )
        ):
            continue
        if model_limits and model in model_limits and (
            _review_model_call_counts(result, model, route_models)[0] >= model_limits[model]
        ):
            continue
        attempts = [item for item in current_attempts
                    if item.provider == route
                    and (not model or not item.model or item.model == model)
                    and (item.stage in JUDGE_STAGES if stage == "review"
                         else item.stage == stage or item.stage.startswith(stage + "-"))]
        if stage == "review":
            limit = review_call_limit(route, routes, attempt_limits, model=model, tier_limit=tier_limit)
            exhausted = limit is not None and judge_calls(result.attempts, route, model=model) >= limit
            # A failed route advances to its successor; a flagged candidate
            # may return for confirmation within its configured call policy.
            failed = bool(attempts and attempts[-1].status in {"error", "refused"})
            unavailable = exhausted or failed
        elif packaged_rewrite:
            last_rewrite = max((i for i, item in enumerate(current_attempts)
                if item.stage.startswith("review-rewrite") and item.operational is not True), default=-1)
            unavailable = not any(
                item.stage in JUDGE_STAGES and item.operational is not True
                and (item.provider, item.model) == (packaged_rewrite["provider"], model)
                and item.status in {"rewrite", "approved"}
                for item in current_attempts[last_rewrite + 1:]
            )
        elif stage == "review-rewrite":
            spent = [item for item in attempts if item.operational is not True]
            # A recorded success in the current generation did not change the
            # candidate. Retry once only if a later judgment left a language finding.
            language_noop = (len(spent) == 1 and spent[0].status == "success"
                             and result.metadata.get("target_language_risk")
                             and any(item.stage in JUDGE_STAGES
                                     for item in current_attempts[current_attempts.index(spent[0]) + 1:]))
            unavailable = bool(spent) and not language_noop
        else:
            unavailable = bool(attempts)
        if not unavailable:
            return route
    return ""


def select_native_review_route(
    segments: list[Segment], routes: list[str], *, stage: str,
    route_models: dict[str, str] | None = None,
    attempt_limits: dict[str, int] | None = None,
    tier_limit: int | None = None,
    candidate_model_routes: dict[str, str] | None = None,
) -> str:
    groups = partition_native_review_routes(
        segments, routes, stage=stage, route_models=route_models,
        attempt_limits=attempt_limits, tier_limit=tier_limit,
        candidate_model_routes=candidate_model_routes,
    )
    if len(groups) != 1:
        raise ValueError("E_NATIVE_ROUTE_PARTITION_REQUIRED: partition pending role routes before dispatch")
    provider = next(iter(groups))
    if not provider.startswith("native-"):
        raise ValueError("E_NATIVE_ROUTE_INVALID: next role route is external or exhausted")
    return provider


def collect_native_review(
    work_dir: Path, source: Path, manifest_path: Path, output: Path, *, tier: str,
    sample_percent: float = 5.0,
    high_risk_categories: list[str] | tuple[str, ...] = DEFAULT_STRONG_REVIEW_CATEGORIES,
    target_language: str = "",
    glossary: list[Any] | None = None, extra_patterns: list[str] | None = None,
    max_length_ratio: float = 4.0,
    reference_cues: tuple[dict[str, Any], ...] = (),
    dialogue_contexts: dict[str, dict[str, Any]] | None = None,
    primary_translator: str = "",
    packaged_engine_controls: Callable[[], Any] | None = None,
    user_requested_model_replan: bool = False,
    default_source_language: str | None = None,
) -> dict[str, Any]:
    """Collect validated independent cohorts while preserving unfinished siblings."""
    require_control_plane_ready(work_dir)
    if tier not in {"triage", "strong"}:
        raise ValueError("E_NATIVE_REVIEW_TIER_INVALID")
    work_dir = work_dir.resolve()
    for path in (source, manifest_path, output):
        path.resolve().relative_to(work_dir)
    segments = read_segments(source)
    _require_candidate_bindings(segments, "review")
    manifest = _load_task_manifest(work_dir, manifest_path)
    if manifest.get("pass_kind") != "review":
        raise ValueError("E_NATIVE_REVIEW_PASS_REQUIRED")
    bound_tier = manifest.get("execution_contract", {}).get("review_tier")
    if bound_tier is not None and tier != bound_tier:
        raise ValueError("E_NATIVE_REVIEW_TIER_INVALID: preserve the bound review tier")
    review_policy = manifest.get("content_source_policy")
    expected_task_kind = "triage" if tier == "triage" else "strong_review"
    if isinstance(review_policy, dict) and (
        review_policy.get("task_kind") != expected_task_kind
        and not (
            review_policy.get("task_kind") == "review"
            and review_policy.get("authorization") == "default_deny"
        )
    ):
        raise ValueError("E_CONTENT_SOURCE_POLICY_IMMUTABLE")
    config_path = work_dir / "game-l10n.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    routing = config.get("routing", {})
    if routing.get("review_triagers"):
        if tier == "triage" and bound_tier != "triage":
            raise ValueError("E_NATIVE_REVIEW_TIER_INVALID")
        # New dispatch validates the current route; collection preserves the
        # immutable manifest's historical provider/model provenance.
        _review_admission(work_dir, segments, routing,
                          stage="review-triage" if tier == "triage" else "review")
    if user_requested_model_replan:
        from .native_pass import _native_control_plan_fingerprint, _wave_relay_dispatch_path
        from .native_runtime import require_native_workers_ended

        if tier != "strong" or not all(_dialogue_tone_scope(_bound_result(s)) for s in segments):
            raise ValueError("E_DIALOGUE_TONE_MODEL_REPLAN_SCOPE")
        plan = _native_control_plan_fingerprint(manifest)
        for wave in sorted({task["wave"] for task in manifest["tasks"]}):
            dispatch = _wave_relay_dispatch_path(work_dir, plan, wave)
            if dispatch.exists():
                require_native_workers_ended(work_dir, dispatch, require_terminal_evidence=True)
    controls = None
    if any(segment.metadata.get(REVIEW_STATE_KEY, {}).get("metadata", {}).get(_PACKAGED_DRAFT_REVIEW)
           for segment in segments):
        if tier != "strong" or not routing.get("review_triagers") or packaged_engine_controls is None:
            raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
        controls = packaged_engine_controls()
    # No overwrite of any prepared input or prior result. Repeated collection
    # is deterministic and never starts a worker or consumes another attempt.
    if output.resolve() in {source.resolve().parent, manifest_path.resolve().parent}:
        raise ValueError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    output.mkdir(parents=True, exist_ok=True)
    merged = output / "native-verdicts.jsonl"
    summary = merge_native_pass(work_dir, segments, merged, manifest_path=manifest_path)
    rows = _read_jsonl(merged)
    accepted: list[TranslationResult] = []
    collector_decisions = {}
    triage_policy = ({key: stable_hash(value) for key, value in {
        "sample_percent": sample_percent, "high_risk_categories": high_risk_categories,
        "routing": routing, "target_language": target_language,
        "glossary": [asdict(item) for item in glossary or []], "extra_patterns": extra_patterns,
        "max_length_ratio": max_length_ratio, "reference_cues": reference_cues,
        "dialogue_contexts": dialogue_contexts, "primary_translator": primary_translator,
    }.items()} if tier == "triage" else None)
    strong: list[Segment] = []
    rewrite: list[Segment] = []
    fallback: list[Segment] = []
    awaiting: list[Segment] = []
    same_model_results: list[TranslationResult] = []
    invalid_verdicts = 0
    verdict_counts: Counter[str] = Counter()
    issue_counts: Counter[str] = Counter()
    from .native_runtime import native_runtime
    runtime = native_runtime(work_dir)
    route_models = dict((runtime or {}).get("models", {}))
    route_models.update({
        item["name"]: item["model"] for item in config.get("providers", [])
        if isinstance(item.get("model"), str) and item["model"]
    })
    routes = routing.get("review_triagers" if tier == "triage" else "reviewers", [])
    current_route_models = dict(route_models)
    # Collection judges immutable historical evidence, not the route selected for new work.
    binding = manifest.get("route_binding") or {}
    if binding.get("model"):
        route_models[binding["provider"]] = binding["model"]
    rows_by_id = {row["target_id"]: row for row in rows}
    for segment in segments:
        row = rows_by_id.get(segment.id)
        if row is None or (row["status"] != "success" and not summary["review_split_complete"]):
            awaiting.append(segment)
            continue
        if (routing.get("review_triagers") and row["status"] != "success"
                and row.get("issues") == ["worker_not_started"]):
            awaiting.append(segment)
            continue
        result = _bound_result(segment)
        if result.candidate_digest != stable_hash(result.text):
            raise ValueError("E_NATIVE_REVIEW_CANDIDATE_STALE")
        provider = (manifest.get("route_binding") or {}).get("provider") or (
            row.get("provider") or next(iter(routes), "native-worker")
        )
        model = (manifest.get("route_binding") or {}).get("model") or route_models.get(provider, "")
        packaged = result.metadata.get(_PACKAGED_DRAFT_REVIEW)
        if packaged and packaged.get("kind") == "primary-fallback":
            if _primary_fallback_route(result, packaged, "review", route_models,
                                       routing.get("review_model_call_limits")) != provider:
                raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
        if packaged and packaged.get("kind") == "dialogue-tone":
            if _dialogue_tone_route(result, packaged, "review", route_models,
                                    routing.get("review_model_call_limits")) != provider:
                raise ValueError("E_DIALOGUE_TONE_REVIEW_SCOPE")
            if row.get("provider") == "native-control" and row.get("issues") == ["worker_interrupted"]:
                awaiting.append(segment)
                continue
        elif packaged and packaged.get("kind") != "primary-fallback" and (packaged["provider"], packaged["model"]) != (provider, model):
            raise ValueError("E_PACKAGED_DRAFT_REVIEW_SCOPE")
        control_changed = bool(packaged and controls.findall(segment.source) != controls.findall(result.text))
        stage = "review-triage" if tier == "triage" else "review"
        verdict = None
        if row["status"] == "success":
            try:
                verdict = _compact_verdict(row["text"])
                if (manifest.get("execution_contract", {}).get("private_review_findings") == "candidate-bound-v1"
                        and verdict.verdict is ReviewVerdict.REWRITE):
                    findings = verdict.raw.get("findings")
                    if (not isinstance(findings, list) or len(findings) != len(verdict.issues)
                            or any(not isinstance(item, dict) or set(item) != {"issue", "candidate_span", "instruction"}
                                   or any(not isinstance(value, str) or not value.strip() or len(value) > 4000
                                          for value in item.values())
                                   or item["candidate_span"] not in result.text for item in findings)
                            or {item["issue"] for item in findings} != set(verdict.issues)):
                        raise ValueError("E_PRIVATE_REVIEW_FINDINGS_REQUIRED")
                    result.metadata["rewrite_findings"] = {
                        "candidate_generation": result.candidate_generation,
                        "candidate_digest": result.candidate_digest, "items": findings,
                    }
            except (ValueError, TypeError):
                verdict = None
                invalid_verdicts += 1
            except Exception:
                verdict = None
                # Protocol errors remain private and pending, never approvals.
                invalid_verdicts += 1
        status = ("approved" if verdict and verdict.verdict is ReviewVerdict.OK
                  else verdict.verdict.value if verdict else "error")
        issues = list(verdict.issues) if verdict else []
        if control_changed and "formatting" not in issues:
            issues.append("formatting")
        if tier == "strong" and not packaged and not result.metadata.get(_SAME_MODEL_FALLBACK):
            lineage = result.metadata.get("content_provenance_lineage") or [
                result.metadata.get("content_provenance", {})
            ]
            if lineage[-1].get("model") == model and (routing.get("review_candidate_model_routes") or {}).get(model) == provider:
                result.metadata[_SAME_MODEL_FALLBACK] = {"provider": provider, "model": model}
        if status == "approved" and not packaged and result.metadata.get(_SAME_MODEL_FALLBACK):
            status = "advisory_ok"
        verdict_counts[status] += 1
        issue_counts.update(dict.fromkeys(issues, 1))
        result.attempts.append(AttemptRecord(
            stage, provider, status, issues=issues,
            ordinal=judge_calls(result.attempts, provider, model=model, stage_prefix=stage)
                    + int(row.get("native_review_attempts", row.get("semantic_attempts", 1))),
            candidate_generation=result.candidate_generation,
            model=model,
        ))
        integrity = validate_integrity(segment, result.text, glossary or [],
            extra_patterns=extra_patterns, max_length_ratio=max_length_ratio,
            default_source_language=default_source_language)
        if integrity:
            result.attempts.append(AttemptRecord(
                "integrity", "deterministic-validator", "rejected",
                issues=[item.code for item in integrity],
                candidate_generation=result.candidate_generation,
            ))
        if not packaged and (advisory := result.metadata.get(_SAME_MODEL_FALLBACK)):
            # The user may accept an advisory result; the review itself
            # cannot lock an approval or advance a delivery queue.
            result.status = "failed"
            result.review_outcome = "fallback_advisory_review" if "host_denial" in advisory else "same_model_review"
            result.reviewer = provider
            language = target_language_review_reasons(result.text, target_language, segment.metadata)
            result.metadata["same_model_verdict"] = (
                "needs_correction" if integrity or language or verdict and verdict.verdict is ReviewVerdict.REWRITE
                else "no_issue_found" if verdict and verdict.verdict is ReviewVerdict.OK else "no_valid_verdict"
            )
            if result.metadata["same_model_verdict"] == "needs_correction":
                result.metadata["rewrite_issues"] = rewrite_issue_codes(issues, integrity, language_risk=bool(language))
                if language:
                    result.metadata["target_language_risk"] = language
            same_model_results.append(result)
            continue
        result.metadata["review_category"] = review_category(segment)
        limit = review_call_limit(
            provider, routes or [provider], routing.get("review_attempt_limits", {}),
            model=model,
            tier_limit=routing.get("triage_max_calls" if tier == "triage" else "strong_max_calls"),
        )
        limit_reached = not packaged and limit is not None and judge_calls(
            result.attempts, provider, model=model, stage_prefix=stage,
        ) >= limit
        result.status = "failed"
        if tier == "triage":
            reasons = strong_review_selection_reasons(
                segment, sample_percent=sample_percent, high_risk_categories=high_risk_categories,
            )
            origin = segment.metadata.get(CANDIDATE_METADATA_KEY, {}).get("provider", "")
            reasons.extend(provenance_review_reasons(
                segment.id, reference_cues,
                non_primary_translation=bool(primary_translator)
                and origin not in {"", "native-worker", primary_translator},
            ))
            reasons.extend(dialogue_review_reasons(segment.id, dialogue_contexts))
            language_reasons = target_language_review_reasons(
                result.text, target_language, segment.metadata
            )
            if language_reasons:
                result.metadata["target_language_risk"] = language_reasons
                reasons.extend(language_reasons)
            if verdict is None or verdict.verdict in {ReviewVerdict.ERROR, ReviewVerdict.REFUSED}:
                reasons.insert(0, "triage_unresolved")
            elif verdict.verdict is ReviewVerdict.REWRITE:
                reasons.insert(0, "triage_flagged")
            if integrity:
                reasons.insert(0, "integrity_invalid")
            if reasons:
                result.metadata["review_tier"] = "strong_pending"
                result.metadata["strong_review_reasons"] = list(dict.fromkeys(reasons))
                strong.append(_pending_segment(segment, result))
                continue
        elif verdict is None or verdict.verdict in {ReviewVerdict.ERROR, ReviewVerdict.REFUSED}:
            result.metadata["review_tier"] = "strong_pending"
            fallback.append(_pending_segment(segment, result))
            continue
        language_reasons = target_language_review_reasons(
            result.text, target_language, segment.metadata
        )
        if language_reasons:
            result.metadata["target_language_risk"] = language_reasons
        if tier == "strong" and language_reasons:
            result.metadata["review_tier"] = "strong_pending"
            result.metadata["rewrite_issues"] = rewrite_issue_codes(
                issues, integrity, language_risk=True
            )
            (fallback if limit_reached else rewrite).append(_pending_segment(segment, result))
            continue
        if verdict.verdict is ReviewVerdict.REWRITE or integrity or control_changed:
            result.metadata["review_tier"] = "strong_pending"
            result.metadata["rewrite_issues"] = rewrite_issue_codes(issues, integrity)
            (fallback if limit_reached else rewrite).append(_pending_segment(segment, result))
            continue
        # Only a parsed current-candidate OK and clean integrity can approve.
        if verdict is None or verdict.verdict is not ReviewVerdict.OK or integrity:
            raise ValueError("E_NATIVE_REVIEW_APPROVAL_INVALID")
        if packaged:
            _approve_packaged_draft(result, provider, model)
            if _dialogue_tone_scope(result):
                result.metadata["dialogue_tone_queue_receipt"] = segment.metadata[REVIEW_STATE_KEY]["queue_receipt"]
                result.metadata["dialogue_tone_manifest"] = manifest_path.relative_to(work_dir).as_posix()
        else:
            result.status = "reviewed"
            result.reviewer = provider
            result.review_outcome = "approved"
            result.acceptance_authority = "reviewer"
            result.metadata["review_tier"] = tier
        if tier == "triage":
            collector_decisions[result.segment_id] = {
                "schema": "parr0t.triage-acceptance-decision.v1", "policy": triage_policy,
                "manifest_fingerprint": stable_hash(manifest), "route": {"provider": provider, "model": model},
                "verdict": "ok", "escalation_reasons": list(reasons),
                "integrity_passed": not integrity, "language_passed": not language_reasons,
            }
        accepted.append(result)
    if user_requested_model_replan:
        predecessor = stable_hash(manifest)
        awaiting = _replan_dialogue_tone_pending(awaiting, current_route_models, predecessor)
        rewrite = _replan_dialogue_tone_pending(rewrite, current_route_models, predecessor)
        fallback = _replan_dialogue_tone_pending(fallback, current_route_models, predecessor)
    write_results(output / "accepted.json", accepted)
    if same_model_results:
        write_results(output / "same-model-review.json", same_model_results)
    if routing.get("review_triagers"):
        _lock_review_approvals(work_dir, accepted, contexts=segments,
                               provenance={"kind": "native_review", "manifest": manifest_path.relative_to(work_dir).as_posix(),
                                           "manifest_fingerprint": stable_hash(manifest), "review_tier": tier},
                               collector_decisions=collector_decisions)
        predecessor = stable_hash(manifest)
        parents = {} if tier == "triage" else _review_queue_parents(segments)
        locator = {"predecessor_manifest": manifest_path.relative_to(work_dir).as_posix()} if user_requested_model_replan else {}
        _issue_review_queue(work_dir, strong, "escalation", predecessor, parents)
        _issue_review_queue(work_dir, rewrite, "rewrite", predecessor, parents, **locator)
        _issue_review_queue(work_dir, fallback, "judge_fallback", predecessor, parents, **locator)
        if user_requested_model_replan:
            _issue_review_queue(work_dir, awaiting, "judge_fallback", predecessor, parents, **locator)
    for name, items in (("strong-input.jsonl", strong), ("rewrite-input.jsonl", rewrite),
                        ("fallback-input.jsonl", fallback), ("awaiting-input.jsonl", awaiting)):
        _atomic_jsonl(output / name, (asdict(item) for item in items))
    # Observational drift signal for batch-size effects on judges (fewer issues per record
    # in large batches). Never a stop, scope-reduction or pass criterion; private data plane.
    _atomic_json(output / "review-metrics.json", {
        "schema": "parr0t.native-review-metrics.v1", "tier": tier, "records": len(segments),
        "task_max_records": manifest.get("task_max_records"),
        "task_max_material_tokens": manifest.get("task_max_material_tokens"),
        "verdicts": dict(sorted(verdict_counts.items())), "invalid_verdicts": invalid_verdicts,
        "issue_code_counts": dict(sorted(issue_counts.items())),
    })
    return {
        "records": len(segments), "accepted": len(accepted), "strong_pending": len(strong),
        "rewrite_pending": len(rewrite), "fallback_pending": len(fallback),
        "awaiting": len(awaiting), "complete": summary["complete"],
        **({"same_model_results": len(same_model_results), "same_model_verdicts": dict(Counter(
            item.metadata["same_model_verdict"] for item in same_model_results
        ))} if same_model_results else {}),
        "invalid_verdicts": invalid_verdicts, "output": output.relative_to(work_dir).as_posix(),
    }


def _prepare_failed_triage_same_model(
    work_dir: Path, root_path: Path, dispatch_path: Path, output: Path, config: dict[str, Any],
) -> dict[str, Any]:
    """Bind an explicit, non-approving same-model check of the latest imported triage wave."""
    from .model_policy import NATIVE_ROLE_ROUTES
    from .native_pass import (
        _imported_native_waves, _load_review_split_chain, _manifest_task_segments, _manifest_shard_path,
        _native_control_plan_fingerprint, _validated_native_wave_relay_receipt, _wave_relay_dispatch_path,
        prepare_native_tasks,
    )
    from .native_runtime import _load_launch_evidence, native_launch_summary, native_runtime, require_native_workers_ended

    root = _load_task_manifest(work_dir, root_path)
    payload, _, _ = _load_launch_evidence(work_dir, dispatch_path)
    child_path = work_dir / payload["manifest"]
    child = _load_task_manifest(work_dir, child_path)
    chain = _load_review_split_chain(work_dir, root_path, _native_control_plan_fingerprint(root))
    plan = _native_control_plan_fingerprint(child)
    wave = payload["wave"]
    contract = root["execution_contract"]
    if (root["pass_kind"] != "review" or contract.get("review_tier") != "triage"
            or contract["bulk_budget_gate"].get("user_approved") or contract.get("control_turn_budget_user_approved")
            or not chain or chain["current_manifest"] != payload["manifest"]
            or dispatch_path != _wave_relay_dispatch_path(work_dir, plan, wave).resolve()):
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_BINDING")
    imported, _ = _imported_native_waves(work_dir, child_path, child)
    if not imported or imported[-1] != wave:
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_BINDING")
    launch = native_launch_summary(work_dir, dispatch_path)
    if launch["issue_codes"]:
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_BINDING")
    receipt = _validated_native_wave_relay_receipt(work_dir, plan, wave, manifest=child, launch_evidence=launch)
    require_native_workers_ended(work_dir, dispatch_path, require_terminal_evidence=True)
    if receipt["issue_codes"]:
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_BINDING")

    routing = config.get("routing", {})
    triage = child["route_binding"]
    provider = NATIVE_ROLE_ROUTES["review-fallback"]
    runtime = native_runtime(work_dir, required=True)
    model = runtime["models"].get(provider)
    if (not model or provider not in routing.get("reviewers", ())
            or triage["provider"] != next(iter(routing.get("review_triagers", ())), None)
            or triage["model"] == model):
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_UNAVAILABLE")
    target_ids = {
        row["target_id"]
        for task in child["tasks"] if task["wave"] == wave
        for row in _read_jsonl(_manifest_shard_path(work_dir, child, task))
        if row["status"] != "success" and row.get("issues") != ["worker_not_started"]
    }
    segments = _manifest_task_segments(root_path, root)
    with TemporaryDirectory(dir=work_dir / ".game-l10n/native") as temporary:
        merged = Path(temporary) / "merged.jsonl"
        merge_native_pass(work_dir, segments, merged, manifest_path=root_path)
        failures = {row["target_id"]: row for row in _read_jsonl(merged) if row["target_id"] in target_ids}
    if failures.keys() != target_ids or any(row["status"] == "success" for row in failures.values()):
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_BINDING")
    picked = []
    for segment in segments:
        if segment.id not in failures or _review_candidate_locked(work_dir, segment):
            continue
        result = _bound_result(segment)
        if result.metadata.get("content_provenance", {}).get("model") != model:
            raise ValueError("E_NATIVE_TRIAGE_FALLBACK_NOT_SAME_MODEL")
        row = failures[segment.id]
        result.attempts.append(AttemptRecord("review-triage", triage["provider"],
            "refused" if row["status"] == "refused" else "error",
            ordinal=row["native_review_attempts"], model=triage["model"],
            candidate_generation=result.candidate_generation))
        result.metadata.update({"review_tier": "strong_pending", "strong_review_reasons": ["triage_unresolved"],
                                _SAME_MODEL_FALLBACK: {"provider": provider, "model": model}})
        picked.append(_pending_segment(segment, result))
    if not picked:
        return {"records": 0}
    output = output / receipt["receipt_fingerprint"]
    source = output / "same-model-input.json"
    _issue_review_queue(work_dir, picked, "escalation", receipt["receipt_fingerprint"], {})
    bound = {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound", "segments": [asdict(s) for s in picked]}
    if source.exists():
        if json.loads(source.read_bytes()) != bound:
            raise ValueError("E_NATIVE_TRIAGE_FALLBACK_BINDING")
    else:
        _atomic_json(source, bound)
    prepared = prepare_native_tasks(
        work_dir, source, picked, output / "tasks", pass_kind="review", review_tier="strong",
        route_binding={"provider": provider, "model": model, "attempt": 1},
        max_workers=1, max_material_tokens=65536, review_split_max_depth=0,
    )
    return {"records": len(picked), "input": source.relative_to(work_dir).as_posix(),
            "manifest": prepared["manifest"], "results_dir": (output / "results").relative_to(work_dir).as_posix(),
            "model": model}


def _approved_package_row(work_dir: Path, row: TranslationResult, user_rows: dict[str, Any]) -> bool:
    if row.candidate_digest != stable_hash(row.text):
        return False
    if row.status == "accepted_unreviewed":
        return (
            row.acceptance_authority == "user_policy"
            and row.metadata.get("delivery_inclusion_authority") == "user"
            and user_rows.get(row.segment_id) == stable_hash(row.to_dict())
        )
    return (row.status == "reviewed" and row.acceptance_authority == "reviewer"
            and _review_approval_state(work_dir, row)[0] == "valid")


def _prepare_host_denied_triage_fallback(
    work_dir: Path, source: Path, manifests: list[Path], approved: Path, denied: Path,
    config: dict[str, Any], *, expected_records: int,
) -> dict[str, Any]:
    from .model_policy import NATIVE_ROLE_ROUTES
    from .native_followup import _pool_native_triage_candidates
    from .native_pass import (
        _native_control_plan_fingerprint, _validated_native_wave_relay_receipt,
        _wave_relay_dispatch_path, prepare_native_tasks,
    )
    from .native_runtime import (
        _load_launch_evidence, native_launch_summary, native_runtime, require_native_workers_ended,
    )

    runtime = native_runtime(work_dir, required=True)
    routing = config.get("routing", {})
    first = next(iter(routing.get("review_triagers", ())), "")
    provider = NATIVE_ROLE_ROUTES["review-fallback"]
    model = runtime["models"].get(provider)
    payload, contract, _ = _load_launch_evidence(work_dir, denied)
    manifest = _load_task_manifest(work_dir, work_dir / payload["manifest"])
    plan = _native_control_plan_fingerprint(manifest)
    wave = payload["wave"]
    launch = native_launch_summary(work_dir, denied)
    if (expected_records < 1 or not model or provider not in routing.get("reviewers", ())
            or manifest["execution_contract"].get("review_tier") != "triage"
            or manifest.get("route_binding") != {"provider": first, "attempt": 1, "model": runtime["models"].get(first)}
            or model == launch["model"] or launch["started_workers"]
            or launch["model_failure_code"] != "host_dispatch_denied"
            or launch["issue_codes"] != ["E_NATIVE_WORKER_MODEL_UNAVAILABLE"]
            or contract["host"] != runtime["host"]
            or contract.get("host_policy_fingerprint") != runtime.get("host_policy_fingerprint")
            or denied != _wave_relay_dispatch_path(work_dir, plan, wave).resolve()):
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_DENIAL_UNVERIFIED")
    require_native_workers_ended(work_dir, denied, require_terminal_evidence=True)
    receipt = _validated_native_wave_relay_receipt(
        work_dir, plan, wave, manifest=manifest, launch_evidence=launch, allow_runtime_repair=True,
    )
    if receipt["issue_codes"] != launch["issue_codes"]:
        raise ValueError("E_NATIVE_TRIAGE_FALLBACK_DENIAL_UNVERIFIED")
    with TemporaryDirectory(dir=work_dir / ".game-l10n/native") as scratch:
        pooled = Path(scratch) / "pool.json"
        counts = _pool_native_triage_candidates(work_dir, source, manifests, approved, pooled)
        if counts["records"] != expected_records:
            raise ValueError("E_SAME_MODEL_DISPOSITION_SCOPE")
        segments = read_segments(pooled)
    picked = []
    for segment in segments:
        result = _bound_result(segment)
        result.metadata.update({"review_tier": "strong_pending", "strong_review_reasons": ["host_triage_unavailable"],
            _SAME_MODEL_FALLBACK: {"provider": provider, "model": model, "host_denial": receipt["receipt_fingerprint"]}})
        picked.append(_pending_segment(segment, result))
    output = work_dir / ".game-l10n/native/host-denied-triage" / stable_hash_sequence(asdict(s) for s in picked)
    input_path = output / "fallback-input.json"
    _issue_review_queue(work_dir, picked, "escalation", receipt["receipt_fingerprint"], {})
    bound = {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
             "segments": [asdict(segment) for segment in picked]}
    if input_path.exists():
        if json.loads(input_path.read_bytes()) != bound:
            raise ValueError("E_NATIVE_TRIAGE_FALLBACK_DENIAL_UNVERIFIED")
    else:
        _atomic_json(input_path, bound)
    prepared = prepare_native_tasks(work_dir, input_path, picked, output / "tasks", pass_kind="review",
        review_tier="strong", route_binding={"provider": provider, "model": model, "attempt": 1},
        max_records=24, max_workers=2, max_material_tokens=65536, review_split_max_depth=0)
    return {"records": len(picked), "tasks": prepared["tasks"], "model": model,
            "input": input_path.relative_to(work_dir).as_posix(),
            "manifest": prepared["manifest"], "results_dir": (output / "results").relative_to(work_dir).as_posix()}


def _same_model_confirmation_denial(work_dir, source, denied, runtime, fallback_model, segments):
    from .native_pass import (
        _bound_manifest_content_source_policy, _native_control_plan_fingerprint, _validate_manifest_task_file,
        _validated_native_wave_relay_receipt, _wave_relay_dispatch_path,
    )
    from .native_runtime import _load_launch_evidence, native_launch_summary, require_native_workers_ended

    issue = "E_SAME_MODEL_CONFIRMATION_DENIAL_UNVERIFIED"
    payload, contract, ledger = _load_launch_evidence(work_dir, denied)
    if payload.get("schema") != "parr0t.native-wave-relay.v1" or ledger["workers"]:
        raise ValueError(issue)
    manifest_path = (work_dir / payload["manifest"]).resolve()
    manifest_path.relative_to(work_dir.resolve())
    manifest = _load_task_manifest(work_dir, manifest_path)
    plan, wave = _native_control_plan_fingerprint(manifest), payload["wave"]
    launch = native_launch_summary(work_dir, denied)
    policy = _bound_manifest_content_source_policy(manifest)
    if (manifest["pass_kind"] != "review" or manifest["execution_contract"].get("review_tier") != "strong"
            or not policy or manifest["source_fingerprint"] != stable_hash_sequence(asdict(row) for row in segments)
            or (work_dir / manifest["source_artifact"]).resolve() != source.resolve()
            or contract["host"] != "omp" or runtime["host"] != "omp"
            or contract.get("host_policy_fingerprint") != runtime.get("host_policy_fingerprint")
            or denied.resolve() != _wave_relay_dispatch_path(work_dir, plan, wave).resolve()
            or launch["model"] == fallback_model or launch["started_workers"] or launch["legacy_unverified_results"]
            or launch["model_failure_code"] != "host_dispatch_denied"
            or launch["issue_codes"] != ["E_NATIVE_WORKER_MODEL_UNAVAILABLE"]):
        raise ValueError(issue)
    require_native_workers_ended(work_dir, denied, require_terminal_evidence=True)
    receipt = _validated_native_wave_relay_receipt(
        work_dir, plan, wave, manifest=manifest, launch_evidence=launch, allow_runtime_repair=True,
    )
    if receipt["issue_codes"] != launch["issue_codes"]:
        raise ValueError(issue)
    ids = {
        target for task in manifest["tasks"] if task["wave"] == wave
        for target in _validate_manifest_task_file(manifest_path, manifest, task)
    }
    return [segment for segment in segments if segment.id in ids], receipt["receipt_fingerprint"], policy


def _prepare_same_model_confirmation(
    work_dir: Path, source: Path, config: dict[str, Any], *, expected_records: int,
    denied_dispatch: Path | None = None,
) -> dict[str, Any]:
    from .model_policy import NATIVE_ROLE_ROUTES
    from .native_pass import prepare_native_tasks
    from .native_runtime import native_runtime

    # The collector's signed neighbors include explicit blanks; do not infer
    # adjacency between the few rows that happened to need a correction.
    segments = (read_segments(source) if denied_dispatch is not None or source.suffix == ".json"
                else [Segment(**row) for row in _read_jsonl(source)])
    routing = config.get("routing", {})
    routes = {}
    _review_admission(work_dir, segments, routing, stage="review", queue_routes=routes)
    if set(routes.values()) != {"confirmation"}:
        raise ValueError("E_SAME_MODEL_CONFIRMATION_SCOPE")
    runtime = native_runtime(work_dir, required=True)
    models = runtime["models"]
    provider = NATIVE_ROLE_ROUTES["review-fallback"]
    rewrite_route = NATIVE_ROLE_ROUTES["rewrite"]
    model = models.get(provider)
    reviewers = routing.get("reviewers", [])
    if not model or model != models.get(rewrite_route) or provider not in reviewers:
        raise ValueError("E_SAME_MODEL_CONFIRMATION_ROUTE")
    denial, content_policy = None, None
    if denied_dispatch is not None:
        segments, denial, content_policy = _same_model_confirmation_denial(
            work_dir, source, denied_dispatch, runtime, model, segments,
        )
    if expected_records < 1 or len(segments) != expected_records:
        raise ValueError("E_SAME_MODEL_CONFIRMATION_SCOPE")
    limit = review_call_limit(provider, reviewers, routing.get("review_attempt_limits", {}),
                              model=model, tier_limit=routing.get("strong_max_calls"))
    picked = []
    held = Counter()
    for segment in segments:
        result = _bound_result(segment)
        last = result.attempts[-1] if result.attempts else None
        spent, _, _ = _review_model_call_counts(result, model, models)
        if (last is None or _review_candidate_locked(work_dir, segment) or not result.metadata.get("content_provenance")
                or result.metadata["content_provenance"].get("model") != model
                or last.stage != "review-rewrite" or last.status != "success" or last.model != model
                or last.candidate_generation not in {result.candidate_generation, result.candidate_generation - 1}
                or (denial is None and (last.provider != rewrite_route
                    or not any(a.stage == "review" and a.provider == provider and a.model == model
                               and a.status in {"rewrite", "advisory_ok"} for a in result.attempts)))):
            raise ValueError("E_SAME_MODEL_CONFIRMATION_SCOPE")
        if last.candidate_generation == result.candidate_generation and denial is None:
            held["unchanged"] += 1
            continue
        model_limit = routing.get("review_model_call_limits", {}).get(model)
        route_spent = judge_calls(result.attempts, provider, model=model) if denial else spent
        if (limit is not None and route_spent >= limit) or (model_limit is not None and spent >= model_limit):
            held["model_limit"] += 1
            continue
        result.metadata[_SAME_MODEL_FALLBACK] = {"provider": provider, "model": model, "prior_calls": spent}
        if denial:
            result.metadata[_SAME_MODEL_FALLBACK]["host_denial"] = denial
        picked.append(_pending_segment(segment, result))
    if not picked:
        return {"records": 0, "held": dict(held)}
    fingerprint = denial or stable_hash_sequence(asdict(segment) for segment in segments)
    output = work_dir / ".game-l10n/native/same-model-confirmations" / fingerprint
    prior = _review_queue_parents(segments)
    _issue_review_queue(work_dir, picked, "advisory_confirmation", fingerprint, prior)
    input_path = output / "confirmation-input.json"
    bound = {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound", "segments": [asdict(s) for s in picked]}
    if input_path.exists():
        if json.loads(input_path.read_bytes()) != bound:
            raise ValueError("E_SAME_MODEL_CONFIRMATION_SCOPE")
    else:
        _atomic_json(input_path, bound)
    prepared = prepare_native_tasks(
        work_dir, input_path, picked, output / "tasks", pass_kind="review", review_tier="strong",
        route_binding={"provider": provider, "model": model, "attempt": 1}, max_records=24, max_workers=2,
        max_material_tokens=65536, review_split_max_depth=0,
        _content_source_policy=content_policy,
    )
    return {"records": len(picked), "held": dict(held), "model": model,
            "input": input_path.relative_to(work_dir).as_posix(),
            "manifest": prepared["manifest"], "results_dir": (output / "results").relative_to(work_dir).as_posix()}


def _stage_same_model_disposition(
    work_dir: Path, source: Path, manifest: Path, base: dict[str, Any], previous_zip: str,
    previous_zip_sha256: str, output: Path, *, expected_accepted: int, expected_rewrites: int,
    target_language: str, engine_controls: Any, confirmation_records: int = 0, rewrite_only: bool = False,
    **integrity: Any,
) -> dict[str, Any]:
    from hashlib import sha256
    from .data_plane_task import _package_user_approval_rows
    from .model_policy import NATIVE_ROLE_ROUTES
    from .native_runtime import native_runtime

    if (output.exists() or expected_accepted < 1 or engine_controls is None
            or (confirmation_records and (expected_rewrites != 0 or expected_accepted > confirmation_records))
            or (rewrite_only and confirmation_records)
            or (not confirmation_records and expected_rewrites < 1)):
        raise ValueError("E_SAME_MODEL_DISPOSITION_SCOPE")
    collection = output / "same-model-evidence"
    summary = collect_native_review(
        work_dir, source, manifest, collection, tier="strong", target_language=target_language, **integrity,
    )
    verdicts = summary.get("same_model_verdicts", {})
    expected_total = confirmation_records or expected_accepted + expected_rewrites
    if (not summary["complete"] or summary["accepted"] != 0 or summary["awaiting"] != 0
            or summary.get("same_model_results") != expected_total
            or verdicts.get("no_issue_found", 0) != expected_accepted
            or (not confirmation_records and verdicts.get("needs_correction", 0) != expected_rewrites)):
        raise ValueError("E_SAME_MODEL_DISPOSITION_SCOPE")
    segments = {segment.id: segment for segment in read_segments(source)}
    rows = read_translation_results(collection / "same-model-review.json")
    rewrite_model = native_runtime(work_dir, required=True)["models"].get(NATIVE_ROLE_ROUTES["rewrite"])
    inventory = work_dir / base["inventory"]
    existing = read_translation_results(work_dir / base["result"])
    retained_user_rows = _package_user_approval_rows(work_dir, base)
    combined = {row.segment_id: row for row in existing}
    additions, corrections = [], []
    control_rejected = 0
    for row in rows:
        segment = segments[row.segment_id]
        model = row.metadata.pop(_SAME_MODEL_FALLBACK)["model"]
        if rewrite_only and row.metadata["same_model_verdict"] != "needs_correction":
            continue
        if confirmation_records and row.metadata["same_model_verdict"] != "no_issue_found":
            continue
        if row.segment_id in combined or _review_candidate_locked(work_dir, segment):
            raise ValueError("E_SAME_MODEL_DISPOSITION_ALREADY_ACCEPTED")
        if row.metadata["same_model_verdict"] == "needs_correction":
            if model != rewrite_model or not row.metadata.get("rewrite_issues"):
                raise ValueError("E_SAME_MODEL_DISPOSITION_REWRITE_ROUTE")
            corrections.append(_pending_segment(segment, row))
            continue
        if engine_controls.findall(row.source) != engine_controls.findall(row.text):
            if confirmation_records:
                control_rejected += 1
                continue
            raise ValueError("E_SAME_MODEL_DISPOSITION_ENGINE_CONTROL_CHANGED")
        row.status = "accepted_unreviewed"
        row.acceptance_authority = "user_policy"
        row.metadata["delivery_inclusion_authority"] = "user"
        combined[row.segment_id] = row
        additions.append(row)
    result_counts = {"user_accepted": len(additions), "rewrite": len(corrections),
                     "engine_control_rejections": control_rejected}
    if corrections:
        rewrite = output / "rewrite-input.json"
        _issue_review_queue(work_dir, corrections, "rewrite", stable_hash(summary), _review_queue_parents(list(segments.values())))
        _atomic_json(rewrite, {
            "schema": "parr0t.native-review-queue.v1", "adjacency": "bound", "segments": [asdict(s) for s in corrections],
        })
        result_counts["rewrite_input"] = rewrite.relative_to(work_dir).as_posix()
    if not additions:
        return result_counts
    ordered = [combined[segment.id] for segment in read_segments(inventory) if segment.id in combined]
    if len(ordered) != len(existing) + len(additions):
        raise ValueError("E_SAME_MODEL_DISPOSITION_SCOPE")
    if not additions:
        return {"user_accepted": 0, "engine_control_rejections": control_rejected}
    result = output / "patch-results.json"
    write_results(result, ordered)
    approval = output / "explicit-user-acceptance.json"
    _atomic_json(approval, {
        "schema": "parr0t.same-model-user-acceptance.v1",
        "manifest": manifest.relative_to(work_dir).as_posix(),
        "targets": {**retained_user_rows, **{row.segment_id: stable_hash(row.to_dict()) for row in additions}},
        "appended": [row.segment_id for row in additions],
    })
    binding_path = result.with_suffix(".binding.json")
    binding = {key: base[key] for key in ("schema", "inventory", "inventory_fingerprint", "display_skip", "reviewed")}
    _atomic_json(binding_path, {
        **binding, "result": result.relative_to(work_dir).as_posix(), "result_sha256": sha256(result.read_bytes()).hexdigest(),
        "user_accepted": len(retained_user_rows) + len(additions),
        "acceptance_receipt": {"path": approval.relative_to(work_dir).as_posix(), "sha256": sha256(approval.read_bytes()).hexdigest()},
        "base_package": {"path": previous_zip, "sha256": previous_zip_sha256},
    })
    return {**result_counts, "binding": binding_path.relative_to(work_dir).as_posix()}


def collect_native_rewrite(
    work_dir: Path, source: Path, manifest_path: Path, output: Path, *,
    glossary: list[Any] | None = None, extra_patterns: list[str] | None = None,
    max_length_ratio: float = 4.0, review_max_rounds: int = 2,
    awaiting_input: Path | None = None,
    language_integrity_recovery: bool = False,
    target_language: str = "",
    default_source_language: str | None = None,
) -> dict[str, Any]:
    """Bind native corrections to their history, requiring a separate judge next.

    This collector starts no provider and grants no provider-role exception.
    An explicitly authorized retranslation may repair a sealed language-integrity failure.
    """
    require_control_plane_ready(work_dir)
    work_dir = work_dir.resolve()
    for path in (source, manifest_path, output):
        path.resolve().relative_to(work_dir)
    ordered_source = read_segments(source)
    segments = ordered_source
    if awaiting_input is not None:
        awaiting_input.resolve().relative_to(work_dir)
        segments = read_segments(awaiting_input)
        pending_ids = {segment.id for segment in segments}
        if segments != [segment for segment in ordered_source if segment.id in pending_ids]:
            raise ValueError("E_NATIVE_REWRITE_AWAITING_INPUT_INVALID")
        if output.resolve() == awaiting_input.resolve().parent:
            raise ValueError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    _require_candidate_bindings(segments, "rewrite")
    manifest = _load_task_manifest(work_dir, manifest_path)
    expected_pass = "translation" if language_integrity_recovery else "rewrite"
    if manifest.get("pass_kind") != expected_pass:
        raise ValueError("E_NATIVE_REWRITE_PASS_REQUIRED")
    additional_rewrite = _additional_fallback_review_budget(work_dir, manifest_path, manifest) or 0
    config_path = work_dir / "game-l10n.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    routing = config.get("routing", {})
    admission = _review_admission(work_dir, ordered_source, routing, stage="review-rewrite")
    if language_integrity_recovery and (
        not ordered_source
        or not target_language
        or admission["routes"] != {"rewrite_retry": len(ordered_source)}
        or (manifest.get("route_binding") or {}).get("provider") not in routing.get("translators", [])
    ):
        raise ValueError("E_NATIVE_TRANSLATION_RECOVERY_SCOPE_INVALID")
    if output.resolve() in {source.resolve().parent, manifest_path.resolve().parent}:
        raise ValueError("E_NATIVE_REVIEW_OUTPUT_INVALID")
    initial = []
    for segment in segments:
        result = _bound_result(segment)
        if result.candidate_digest != stable_hash(result.text):
            raise ValueError("E_NATIVE_REVIEW_CANDIDATE_STALE")
        native = [a for a in result.attempts if a.stage in JUDGE_STAGES
                  and a.candidate_generation == result.candidate_generation]
        if not native or not result.metadata.get("rewrite_issues"):
            raise ValueError("E_NATIVE_REVIEW_REWRITE_NOT_FLAGGED")
        if language_integrity_recovery and (
            not _language_retranslation_candidate(result)
            or _review_candidate_locked(work_dir, segment)
        ):
            raise ValueError("E_NATIVE_TRANSLATION_RECOVERY_SCOPE_INVALID")
        if _native_rewrite_round_limit_reached(result, max(0, review_max_rounds - 1) + additional_rewrite):
            raise ValueError("E_NATIVE_REWRITE_LIMIT_REACHED")
        initial.append(result)
    output.mkdir(parents=True, exist_ok=True)
    merged = output / "native-corrections.jsonl"
    summary = merge_native_pass(work_dir, ordered_source, merged, manifest_path=manifest_path)
    rows = _read_jsonl(merged)
    route_binding = manifest.get("route_binding") or {}
    provider, model = route_binding.get("provider"), route_binding.get("model", "")
    confirmation, unresolved, results, awaiting = [], [], [], []
    rejection_counts: dict[str, int] = {}
    integrity_issue_counts: Counter[str] = Counter()
    rows_by_id = {row["target_id"]: row for row in rows}
    for segment, result in zip(segments, initial, strict=True):
        row = rows_by_id.get(segment.id)
        if row is None:
            awaiting.append(segment)
            results.append(result)
            continue
        row_provider = provider or row.get("provider") or "native-worker"
        packaged = result.metadata.get(_PACKAGED_DRAFT_REVIEW)
        integrity = (validate_integrity(segment, row["text"], glossary or [],
                     extra_patterns=extra_patterns, max_length_ratio=max_length_ratio,
                     default_source_language=default_source_language)
                     if row["status"] == "success" else [])
        language = (target_language_review_reasons(row["text"], target_language, segment.metadata)
                    if row["status"] == "success" and (
                        packaged or language_integrity_recovery or result.metadata.get("target_language_risk")
                    ) else [])
        integrity_issue_counts.update(item.code for item in integrity)
        integrity_issue_counts.update(language)
        unchanged = packaged and row["status"] == "success" and row["text"] == result.text
        valid = row["status"] == "success" and not integrity and not language and not unchanged
        interrupted = row["provider"] == "native-control" and row.get("issues") in (
            ["worker_not_started"], ["worker_interrupted"],
        )
        if not valid:
            reason = ("worker_not_started_or_interrupted" if interrupted else
                      "integrity_validation_failed" if integrity or language else
                      "unchanged_candidate" if unchanged else "fallback_required")
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
        result.attempts.append(AttemptRecord(
            "review-rewrite", row_provider, "success" if valid else "error",
            issues=([item.code for item in integrity] + language if integrity or language else
                    ["rewrite_unchanged"] if unchanged else list(row.get("issues", []))),
            ordinal=1 + sum(a.stage == "review-rewrite" and a.provider == row_provider
                            and a.operational is not True for a in result.attempts),
            candidate_generation=result.candidate_generation,
            model=model,
            operational=True if interrupted else None,
        ))
        result.status = "failed"
        result.acceptance_authority = ""
        result.review_outcome = ""
        if valid:
            LocalizationOrchestrator._set_candidate(result, row["text"])
            result.text = row["text"]
            while _review_approval_state(
                work_dir, result, segment=segment, match_result=False
            )[0] in {"legacy_context_held", "context_mismatch_held"}:
                result.candidate_generation += 1
            result.metadata["review_tier"] = "strong_pending"
            result.metadata["native_confirmation_pending"] = True
            rewritten_candidate = {
                "text": result.text,
                "generation": result.candidate_generation,
                "digest": result.candidate_digest,
                "provider": row_provider,
            }
            if "content_provenance" in row:
                current_provenance = dict(row["content_provenance"])
                prior_lineage = segment.metadata.get(
                    CANDIDATE_METADATA_KEY, {}
                ).get("content_provenance_lineage", [])
                rewritten_candidate["content_provenance"] = current_provenance
                rewritten_candidate["content_provenance_lineage"] = [
                    *[dict(item) for item in prior_lineage],
                    current_provenance,
                ]
                result.metadata["content_provenance"] = current_provenance
                result.metadata["content_provenance_lineage"] = list(
                    rewritten_candidate["content_provenance_lineage"]
                )
            bound = replace(
                segment,
                metadata={
                    **segment.metadata,
                    CANDIDATE_METADATA_KEY: rewritten_candidate,
                },
            )
            confirmation.append(_pending_segment(bound, result))
        elif unchanged and not integrity and not language:
            result.metadata["review_tier"] = "strong_pending"
            result.metadata["native_confirmation_pending"] = True
            confirmation.append(_pending_segment(segment, result))
        else:
            if integrity or language:
                result.metadata["rewrite_issues"] = list(dict.fromkeys([
                    *rewrite_issue_codes(integrity=integrity, language_risk=bool(language)),
                    *result.metadata.get("rewrite_issues", []),
                ]))
            unresolved.append(_pending_segment(segment, result))
        results.append(result)
    write_results(output / "results.json", results)
    if routing.get("review_triagers"):
        predecessor = stable_hash(manifest)
        parents = _review_queue_parents(segments)
        _issue_review_queue(work_dir, confirmation, "confirmation", predecessor, parents)
        _issue_review_queue(work_dir, unresolved, "rewrite_retry", predecessor, parents)
    for name, items in (("confirmation-input.jsonl", confirmation),
                        ("unresolved-input.jsonl", unresolved), ("awaiting-input.jsonl", awaiting)):
        _atomic_jsonl(output / name, (asdict(item) for item in items))
    return {"records": len(segments), "confirmation_pending": len(confirmation),
            "unresolved": len(unresolved), "accepted": 0,
            "rejection_counts": rejection_counts,
            "integrity_issue_counts": dict(integrity_issue_counts),
            "awaiting": len(awaiting), "complete": summary["complete"],
            "output": output.relative_to(work_dir).as_posix()}


def process_native_review_followup(
    work_dir: Path, source: Path, output: Path, orchestrator: Any, *, operation: str,
    deadline_epoch: float | None = None, wave_size: int = 8,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    primary_review_provider: str = "", primary_review_limit: int | None = None,
) -> dict[str, Any]:
    """Run only the locked external review role, with durable per-wave results.

    Provider requests, focused prompts, integrity checks, refusal handling and
    usage audit use the existing provider-neutral adapter. This cannot perform
    primary translation, native triage, or native strong review.
    """
    require_control_plane_ready(work_dir)
    if operation not in {"judge", "rewrite"} or not isinstance(wave_size, int) or isinstance(wave_size, bool) or wave_size < 1:
        raise ValueError("E_NATIVE_REVIEW_FOLLOWUP_INVALID")
    work_dir = work_dir.resolve()
    source.resolve().relative_to(work_dir)
    output.resolve().relative_to(work_dir)
    segments = read_segments(source)
    _require_candidate_bindings(segments, "review")
    routes = (orchestrator.config.reviewer_chain if operation == "judge"
              else orchestrator.config.rewriter_chain)
    if not routes:
        raise ValueError("E_NATIVE_REVIEW_ROUTE_REQUIRED: configure the requested review role")
    wave_size = review_worker_limit(asdict(orchestrator.config), wave_size, tier="strong")
    from .native_runtime import native_runtime
    from .model_policy import NATIVE_ROLE_ROUTES, native_role_models
    runtime_models = dict((native_runtime(work_dir) or {}).get("models", {}))
    config_path = work_dir / "game-l10n.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    configured_reviewers = config.get("routing", {}).get("reviewers", [])
    configured_models = {
        item["name"]: item["model"] for item in config.get("providers", [])
        if isinstance(item.get("model"), str) and item["model"]
    }
    runtime_models.update(configured_models)
    model_bindings = getattr(orchestrator.registry, "model_bindings", None)
    if callable(model_bindings):
        actual_models = model_bindings()
        if any(route in configured_models and configured_models[route] != model
               for route, model in actual_models.items()):
            raise ValueError("E_MODEL_POLICY_BINDING_CONFLICT: rebuild adapters from the changed configured model")
        runtime_models.update(actual_models)
    if not primary_review_provider:
        if configured_reviewers:
            primary_review_provider = configured_reviewers[0]
        elif "strong-review" in native_role_models(config):
            primary_review_provider = NATIVE_ROLE_ROUTES["strong-review"]
    primary_model = runtime_models.get(primary_review_provider, "")
    stage = "review" if operation == "judge" else "review-rewrite"
    routing = config.get("routing", {})
    audited = bool(routing.get("review_triagers"))
    approval_provenance = ({"kind": "api_review",
        "input_fingerprint": stable_hash_sequence(asdict(segment) for segment in segments)} if audited else None)
    review_selection = _review_admission(work_dir, segments, routing, stage=stage)
    if audited:
        routes = routing.get("reviewers" if operation == "judge" else "rewriters", [])
        if not routes:
            raise ValueError("E_NATIVE_REVIEW_ROUTE_REQUIRED: configure the requested review role")

    def next_route(segment: Segment, result: TranslationResult) -> str:
        groups = partition_native_review_routes(
            [_pending_segment(segment, result)], routes, stage=stage,
            route_models=runtime_models,
            attempt_limits=(routing.get("review_attempt_limits", {}) if audited
                            else orchestrator.config.review_attempt_limits),
            tier_limit=(routing.get("strong_max_calls") if audited
                        else orchestrator.config.strong_max_calls) if operation == "judge" else None,
            candidate_model_routes=routing.get("review_candidate_model_routes"),
            model_limits=routing.get("review_model_call_limits", {}),
        )
        return next(iter(groups))

    def needs_rewrite(result: TranslationResult, route: str) -> bool:
        if not result.metadata.get("rewrite_issues") or not route:
            return False
        last = _last_review_attempt(result)
        return last is not None and last.provider == route

    def external_provider(route: str) -> Any:
        if route.startswith("native-") and audited:
            raise ValueError("E_NATIVE_REVIEW_NATIVE_FALLBACK_REQUIRED: prepare the configured native role route")
        try:
            return orchestrator.registry.get(route)
        except ConfigurationError:
            if route.startswith("native-"):
                raise ValueError("E_NATIVE_REVIEW_NATIVE_FALLBACK_REQUIRED: prepare the configured native role route") from None
            raise

    results_path = output / "results.json"
    cache_path = (_review_receipt_path(
        work_dir, stable_hash(output.resolve().relative_to(work_dir).as_posix()),
        directory=_REVIEW_FOLLOWUP_CACHE,
    ) if audited else results_path)
    saved = read_translation_results(cache_path) if cache_path.is_file() else []
    cached = {item.segment_id: item for item in saved}
    if len(cached) != len(saved) or not set(cached) <= {s.id for s in segments}:
        raise ValueError("E_NATIVE_REVIEW_FOLLOWUP_CACHE_INVALID")
    providers: dict[str, Any] = {}
    prepared: list[tuple[Segment, TranslationResult, str]] = []
    blocked = 0
    for segment in segments:
        result = _bound_result(segment)
        native = [a for a in result.attempts
                  if a.provider == primary_review_provider
                  and a.stage in JUDGE_STAGES
                  and a.candidate_generation == result.candidate_generation
                  and (not primary_model or a.model == primary_model)]
        if not audited and (not native or result.status == "reviewed"):
            raise ValueError("E_NATIVE_REVIEW_PRIMARY_BARRIER_REQUIRED")
        if operation == "rewrite" and not result.metadata.get("rewrite_issues"):
            raise ValueError("E_NATIVE_REVIEW_REWRITE_NOT_FLAGGED")
        if (not audited and operation == "judge" and native[-1].status not in {"error", "refused"}
                and (primary_review_limit is None
                     or judge_calls(native, primary_review_provider) < primary_review_limit)):
            raise ValueError("E_NATIVE_REVIEW_FALLBACK_NOT_FAILED")
        if (not audited and operation == "judge" and native[-1].status == "approved"
                and not result.metadata.get("rewrite_issues")):
            raise ValueError("E_NATIVE_REVIEW_FALLBACK_NOT_FAILED")
        prior = cached.get(segment.id)
        if audited and (
            (_review_candidate_locked(work_dir, segment) and (prior is None or prior.status != "reviewed"))
            or (prior is None and _review_queue_superseded(work_dir, segment))
        ):
            blocked += 1
            continue
        route = next_route(segment, result)
        provider = external_provider(route) if route else None
        fingerprint = stable_hash({
            "segment": asdict(segment), "operation": operation,
            "provider": provider.fingerprint() if provider is not None else None,
            "context": asdict(orchestrator.context_pack) if orchestrator.context_pack is not None else None,
        })
        if prior and (prior.source != segment.source or
                      prior.metadata.get("native_review_request_fingerprint") != fingerprint):
            raise ValueError("E_NATIVE_REVIEW_FOLLOWUP_CACHE_STALE")
        if prior is not None:
            result = prior
            if result.status == "reviewed" or result.metadata.get("native_confirmation_pending") is True:
                # A locked success keeps its original provider and candidate.
                route = ""
            else:
                route = next_route(segment, result)
                if audited and operation == "judge" and needs_rewrite(result, route):
                    route = ""
                provider = external_provider(route) if route else None
        providers[segment.id] = provider
        prepared.append((segment, result, fingerprint))
    output.mkdir(parents=True, exist_ok=True)

    def run(item: tuple[Segment, TranslationResult, str]) -> TranslationResult | None:
        segment, original, fingerprint = item
        result = (replace(original, metadata=dict(original.metadata), attempts=list(original.attempts),
                          errors=list(original.errors)) if segment.id in cached else original)
        prior_attempts = len(result.attempts)
        result.metadata.pop("provider_authentication_blocked", None)
        provider = providers[segment.id]
        # Do not retransmit internal review history or duplicate the candidate
        # inside metadata. The adapter receives one focused target request.
        clean = replace(segment, metadata={k: v for k, v in segment.metadata.items()
                        if k not in {CANDIDATE_METADATA_KEY, REVIEW_STATE_KEY}})
        result.metadata["native_review_request_fingerprint"] = fingerprint
        if audited and operation == "judge":
            result.metadata.pop("rewrite_issues", None)
        result.status = "failed"
        if operation == "judge":
            verdict = orchestrator._judge_with_refusal_retry(
                result, provider, clean, result.text, [],
            )
            integrity = validate_integrity(clean, result.text, orchestrator.glossary,
                extra_patterns=orchestrator.config.extra_protected_patterns,
                max_length_ratio=orchestrator.config.max_length_ratio)
            language_reasons = target_language_review_reasons(
                result.text, orchestrator.project.target_language, segment.metadata
            )
            if language_reasons:
                result.metadata["target_language_risk"] = language_reasons
            if verdict and verdict.verdict is ReviewVerdict.OK and not integrity and not language_reasons:
                result.status = "reviewed"
                result.reviewer = provider.name
                result.review_outcome = "approved"
                result.acceptance_authority = "reviewer"
                result.metadata["review_tier"] = "strong"
            elif verdict and verdict.verdict in {ReviewVerdict.OK, ReviewVerdict.REWRITE}:
                # Approval cannot waive integrity or the locked target language.
                result.metadata["rewrite_issues"] = rewrite_issue_codes(
                    verdict.issues, integrity, language_risk=bool(language_reasons)
                )
        else:
            rewrites_done = sum(a.stage.startswith("review-rewrite") and a.status == "success"
                                for a in result.attempts)
            limit_reached = rewrites_done >= max(0, orchestrator.config.review_max_rounds - 1)
            if limit_reached:
                result.metadata["native_rewrite_limit_reached"] = True
                return result
            response = orchestrator._rewrite_with_refusal_retry(
                result, provider, clean, result.text, result.metadata["rewrite_issues"], [],
            )
            if response and response.status is AgentStatus.SUCCESS:
                orchestrator._set_candidate(result, response.text)
                result.text = response.text
                prior_provenance = result.metadata.pop(
                    "content_provenance", None
                )
                if isinstance(prior_provenance, dict):
                    lineage = result.metadata.get(
                        "content_provenance_lineage", []
                    )
                    normalized_lineage = (
                        [dict(item) for item in lineage]
                        if isinstance(lineage, list)
                        else []
                    )
                    if (
                        not normalized_lineage
                        or normalized_lineage[-1] != prior_provenance
                    ):
                        normalized_lineage.append(dict(prior_provenance))
                    result.metadata["content_provenance_lineage"] = (
                        normalized_lineage
                    )
                result.metadata["review_tier"] = "strong_pending"
                result.metadata["native_confirmation_pending"] = True
        if (result.metadata.get("provider_authentication_blocked") is True
                and len(result.attempts) == prior_attempts):
            return None
        return result

    pending = [
        item for item in prepared
        if providers[item[0].id] is not None
        and item[1].status != "reviewed"
        and item[1].metadata.get("native_confirmation_pending") is not True
    ]
    executed = authentication_pending = 0
    if progress_callback is not None:
        try:
            progress_callback(
                {
                    "stage": "review_fallback",
                    "completed_records": len(saved),
                    "review_completed": sum(
                        item.status == "reviewed" for item in saved
                    ),
                    "fallback_pending": len(pending),
                    "attempts": 0,
                }
            )
        except (TypeError, ValueError, OSError):
            pass
    for offset in range(0, len(pending), wave_size):
        # Only a user-requested ceiling binds a deadline (AGENTS rule 16).
        if deadline_epoch is not None and time.time() >= deadline_epoch:
            break
        chunk = pending[offset:offset + wave_size]
        with ThreadPoolExecutor(max_workers=wave_size) as pool:
            outcomes = list(pool.map(run, chunk))
        completed = [result for result in outcomes if result is not None]
        authentication_pending += len(outcomes) - len(completed)
        if not completed:
            continue
        for result in completed:
            cached[result.segment_id] = result
        executed += len(completed)
        payload = {"results": [cached[s.id].to_dict() for s in segments if s.id in cached]}
        _atomic_json(cache_path, payload)
        if audited:
            _lock_review_approvals(work_dir, [item for item in completed if item.status == "reviewed"],
                                   contexts=(item[0] for item in chunk), provenance=approval_provenance)
            _atomic_json(results_path, payload)
        if progress_callback is not None:
            try:
                progress_callback(
                    {
                        "stage": "review_fallback",
                        "completed_records": len(saved) + executed,
                        "review_completed": sum(
                            item.status == "reviewed" for item in cached.values()
                        ),
                        "fallback_pending": max(0, len(pending) - executed),
                        "failed_records": sum(
                            item.status == "failed" for item in cached.values()
                        ),
                        "attempts": executed,
                    }
                )
            except (TypeError, ValueError, OSError):
                pass
    if audited and saved and not executed:
        # The Core cache is the authority even if its public projection was
        # interrupted between the two atomic writes.
        _atomic_json(results_path, {"results": [item.to_dict() for item in saved]})
    accepted, rewrite, confirmation, unresolved = [], [], [], []
    fallback = []
    awaiting = []
    for segment, _, _ in prepared:
        result = cached.get(segment.id)
        if result is None:
            (awaiting if audited else unresolved).append(segment)
            continue
        if result.status == "reviewed" and target_language_review_reasons(
            result.text, orchestrator.project.target_language, segment.metadata
        ):
            # A cached approval from before the language gate must not reach collection.
            result.status = "failed"
            result.metadata["rewrite_issues"] = rewrite_issue_codes(language_risk=True)
        if result.status == "reviewed":
            accepted.append(result)
            continue
        if result.metadata.get("native_confirmation_pending") is True:
            metadata = dict(segment.metadata)
            fallback_candidate = {
                "text": result.text,
                "generation": result.candidate_generation,
                "digest": result.candidate_digest,
                "provider": next(
                    (attempt.provider for attempt in reversed(result.attempts)
                     if attempt.stage.startswith("review-rewrite") and attempt.status == "success"),
                    result.translator,
                ),
            }
            current = result.metadata.get("content_provenance")
            prior = segment.metadata.get(CANDIDATE_METADATA_KEY, {}).get(
                "content_provenance"
            )
            prior_lineage = segment.metadata.get(
                CANDIDATE_METADATA_KEY, {}
            ).get("content_provenance_lineage", [])
            lineage = (
                [dict(item) for item in prior_lineage]
                if isinstance(prior_lineage, list)
                else []
            )
            if not lineage and isinstance(prior, dict):
                lineage = [dict(prior)]
            if isinstance(current, dict):
                fallback_candidate["content_provenance"] = dict(current)
                if not lineage or lineage[-1] != current:
                    lineage.append(dict(current))
            if lineage:
                fallback_candidate["content_provenance_lineage"] = lineage
                result.metadata["content_provenance_lineage"] = [
                    dict(item) for item in lineage
                ]
            metadata[CANDIDATE_METADATA_KEY] = fallback_candidate
            confirmation.append(
                _pending_segment(replace(segment, metadata=metadata), result)
            )
        elif operation == "judge":
            if not audited:
                (rewrite if result.metadata.get("rewrite_issues") else unresolved).append(
                    _pending_segment(segment, result)
                )
            elif needs_rewrite(result, next_route(segment, result)):
                rewrite.append(_pending_segment(segment, result))
            else:
                fallback.append(_pending_segment(segment, result))
        else:
            unresolved.append(_pending_segment(segment, result))
    write_results(output / "accepted.json", accepted)
    if audited:
        _lock_review_approvals(work_dir, accepted, contexts=segments,
                               provenance=approval_provenance)
        predecessor = approval_provenance["input_fingerprint"]
        parents = _review_queue_parents(segments)
        _issue_review_queue(work_dir, rewrite, "rewrite", predecessor, parents)
        _issue_review_queue(work_dir, confirmation, "confirmation", predecessor, parents)
        _issue_review_queue(work_dir, fallback, "judge_fallback", predecessor, parents)
        _issue_review_queue(work_dir, unresolved, "rewrite_retry", predecessor, parents)
        _atomic_jsonl(output / "awaiting-input.jsonl", (asdict(item) for item in awaiting))
        _atomic_jsonl(output / "fallback-input.jsonl", (asdict(item) for item in fallback))
    for name, items in (("rewrite-input.jsonl", rewrite),
                        ("confirmation-input.jsonl", confirmation),
                        ("unresolved-input.jsonl", unresolved)):
        _atomic_jsonl(output / name, (asdict(item) for item in items))
    return {"records": len(segments), "executed": executed, "cached": len(saved),
            "accepted": len(accepted), "rewrite_pending": len(rewrite),
            **({"fallback_pending": len(fallback), "awaiting": len(awaiting),
                "locked_or_superseded": blocked,
                "review_selection": review_selection} if audited else {}),
            "confirmation_pending": len(confirmation), "unresolved": len(unresolved) + len(awaiting),
            "deadline_pending": len(pending) - executed - authentication_pending,
            "authentication_pending": authentication_pending,
            "output": output.relative_to(work_dir).as_posix()}
