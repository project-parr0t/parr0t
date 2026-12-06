"""Read-only validation of explicitly located fresh current-context approvals.

These private helpers run inside the admitted isolated operation, not in an SDK
controller. They never discover collections, issue receipts, or upgrade history.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

from .formats import read_segments, read_translation_results
from .models import ReviewVerdict, Segment
from .native_followup import CANDIDATE_METADATA_KEY, _read_jsonl
from .native_pass import (
    _load_review_split_chain, _load_task_manifest, _manifest_shard_path,
    _native_control_plan_fingerprint, _read_native_pass, _review_split_chain_path,
    _wave_receipt_path,
)
from .native_review import (
    REVIEW_STATE_KEY, _PACKAGED_DRAFT_REVIEW, _SAME_MODEL_FALLBACK,
    _approval_context, _bound_result, _compact_verdict,
    _current_context_first_review_task_output, _delivery_catalog_path,
    _historical_review_approval_input, _pending_segment,
    _qualified_packaged_review_contexts, _review_admission, _review_approval_path,
    _review_approval_state, _review_receipt_path,
)
from .store import stable_hash


def _validate_current_context_approval_collections(
    work_dir: Path, collections, *, current_source: Path, qualified_worksets, config: dict,
) -> dict:
    """Return exact target metadata and a fenced bound-file map, or reject.

    Collection locators may be outside ``batches`` and arbitrarily nested (for
    example a rewrite confirmation's accepted.json). The authoritative context
    is the reproduced qualified workset, never the old packaged inventory.
    Duplicate collection locators/receipts are counted once in the target set.
    This grants no authority to caller-supplied baseline approval IDs: a consumer
    must validate its baseline independently before taking an actual set union.
    """
    work_dir = work_dir.resolve()
    files, manifests, roots, proofs, documents = {}, {}, {}, {}, {}

    def invalid():
        raise ValueError("E_NATIVE_CURRENT_CONTEXT_APPROVAL_COLLECTION_INVALID")

    def pin(path, expected=None, *, refresh=False):
        path = _delivery_catalog_path(work_dir, path)
        name = path.relative_to(work_dir).as_posix()
        if name in files and not refresh:
            if expected is not None and files[name] != expected:
                invalid()
            return path
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if (expected is not None and digest != expected) or (name in files and files[name] != digest):
            invalid()
        files[name] = digest
        return path

    def document(path, expected=None):
        path = pin(path, expected)
        if path not in documents:
            documents[path] = json.loads(path.read_bytes())
        return documents[path]

    if document("game-l10n.json") != config:
        invalid()
    attestation = document(".game-l10n/inventory-attestation.json")
    current_source = pin(current_source)
    if current_source != _delivery_catalog_path(work_dir, attestation["primary_path"]):
        invalid()
    worksets = tuple(pin(path) for path in qualified_worksets)
    registry = document(".game-l10n/native/current-context-first-review/bindings.json")

    def manifest_evidence(path):
        path = pin(path)
        if path in manifests:
            return manifests[path]
        manifest = _load_task_manifest(work_dir, path)
        source = pin(manifest["source_artifact"])
        segments = ([Segment(**row) for row in _read_jsonl(source)]
                    if (manifest.get("review_split") or {}).get("depth", 0) else read_segments(source))
        for task in manifest["tasks"]:
            pin(path.parent / task["file"], task["sha256"])
            shard = _manifest_shard_path(work_dir, manifest, task)
            if shard.is_file():
                pin(shard)
        for wave in {task["wave"] for task in manifest["tasks"]}:
            receipt = _wave_receipt_path(work_dir, manifest,
                [task for task in manifest["tasks"] if task["wave"] == wave], wave)
            if receipt.is_file():
                pin(receipt)
        plan = _native_control_plan_fingerprint(manifest)
        chain = _load_review_split_chain(work_dir, path, plan) if manifest["pass_kind"] == "review" else None
        if chain is not None:
            pin(_review_split_chain_path(work_dir, plan))
            for name in chain["manifests"][1:]:
                manifest_evidence(name)
        native, _ = _read_native_pass(work_dir, segments, manifest_path=path)
        ancestry = {}
        _review_admission(work_dir, segments, config["routing"], stage="review",
            require_receipts=True, queue_ancestry=ancestry)
        by_id = {segment.id: segment for segment in segments}
        approvals = {}
        for item in native:
            if item["status"] == "success" and _compact_verdict(item["text"]).verdict is ReviewVerdict.OK:
                approvals.setdefault(item["target_id"], []).append(
                    (by_id[item["target_id"]], manifest["route_binding"], item))
        manifests[path] = manifest, stable_hash(manifest), ancestry, approvals
        return manifests[path]

    def root_evidence(reference):
        name = reference["authority"]
        if name in proofs:
            if files[name] != reference["sha256"]:
                invalid()
            return proofs[name]
        proof = document(name, reference["sha256"])
        mode = proof.get("selection_mode")
        if (proof.get("kind") != "new_current_context_first_review"
                or proof.get("original_authored_context_claimed") is not False
                or mode not in {"strict", "intersect-package"}):
            invalid()
        prior_path = pin(proof["result"], proof["result_sha256"])
        prior_rows = read_translation_results(prior_path)
        prior = {row.segment_id: row for row in prior_rows if row.status == "accepted_unreviewed"}
        if len({row.segment_id for row in prior_rows}) != len(prior_rows):
            invalid()
        acceptance = proof["acceptance_receipt"]
        pin(acceptance["path"], acceptance["sha256"])
        qualified, reproduced = _qualified_packaged_review_contexts(
            work_dir, worksets, set(prior), config, selection_mode=mode)
        if reproduced != proof["current_context"]:
            invalid()
        for path, digest in reproduced["files"].items():
            pin(path, digest)
        proofs[name] = proof, prior, qualified
        return proofs[name]

    def canonical_root(target, reference, ancestry, *, manifest_path, manifest_source, current_receipt):
        proof, prior, qualified = root_evidence(reference)
        if target not in prior or target not in qualified:
            invalid()
        old = prior[target]
        key = stable_hash([target, old.source, old.candidate_generation, old.candidate_digest])
        entry = registry[key]
        queue = pin(entry["input"], entry["input_sha256"])
        if queue not in roots:
            initial = read_segments(queue)
            _review_admission(work_dir, initial, config["routing"], stage="review", require_receipts=True)
            if _current_context_first_review_task_output(work_dir, queue, initial) != queue.parent / "tasks":
                invalid()
            roots[queue] = {row.id: row for row in initial}
        initial = roots[queue][target]
        scope = initial.metadata[REVIEW_STATE_KEY]["metadata"][_PACKAGED_DRAFT_REVIEW]
        if scope.get("current_context_first_review") != reference:
            invalid()
        expected_scope = stable_hash([stable_hash(old.to_dict()), asdict(qualified[target]),
            scope["provider"], scope["model"], scope["max_calls"], proof["selection_mode"]])
        candidate = {"text": old.text, "generation": old.candidate_generation, "digest": old.candidate_digest,
            "provider": old.translator, **{k: old.metadata[k] for k in
                ("content_provenance", "content_provenance_lineage") if k in old.metadata}}
        saved = replace(old, metadata={**old.metadata, _PACKAGED_DRAFT_REVIEW: scope})
        saved.metadata.pop(_SAME_MODEL_FALLBACK, None)
        expected = _pending_segment(replace(qualified[target], metadata={**qualified[target].metadata,
            CANDIDATE_METADATA_KEY: candidate}), saved)
        unsealed = replace(initial, metadata={**initial.metadata,
            REVIEW_STATE_KEY: {k: v for k, v in initial.metadata[REVIEW_STATE_KEY].items() if k != "queue_receipt"}})
        root_key = initial.metadata[REVIEW_STATE_KEY]["queue_receipt"]
        receipt = document(_review_receipt_path(work_dir, root_key))
        if (old.acceptance_authority != "user_policy" or old.candidate_digest != stable_hash(old.text)
                or entry["scope_sha256"] != expected_scope or unsealed != expected
                or root_key not in ancestry or receipt["predecessor"] != stable_hash(proof)):
            invalid()
        if current_receipt == root_key and (
                _delivery_catalog_path(work_dir, manifest_source) != queue
                or _delivery_catalog_path(work_dir, manifest_path) != queue.parent / "tasks" / "manifest.json"):
            invalid()
        return qualified[target]

    targets, receipts, records, seen_collections = set(), set(), 0, set()
    for collection in collections:
        path = pin(collection)
        if path in seen_collections:
            continue
        seen_collections.add(path)
        rows = read_translation_results(path)
        if len({row.segment_id for row in rows}) != len(rows):
            invalid()
        for row in rows:
            records += 1
            state, receipt = _review_approval_state(work_dir, row)
            if (state != "valid" or row.status != "reviewed" or row.acceptance_authority != "reviewer"
                    or receipt["provenance"].get("kind") != "native_review"
                    or receipt["provenance"].get("review_tier") != "strong"):
                invalid()
            pin(_review_approval_path(work_dir, row.segment_id, row.source,
                row.candidate_generation, row.candidate_digest))
            provenance = receipt["provenance"]
            manifest, manifest_digest, ancestry, approvals = manifest_evidence(provenance["manifest"])
            if (manifest_digest != provenance["manifest_fingerprint"]
                    or manifest["pass_kind"] != "review"
                    or manifest.get("execution_contract", {}).get("review_tier") != "strong"):
                invalid()
            original = _historical_review_approval_input(row, {"approvals": approvals})
            scope = _bound_result(original).metadata[_PACKAGED_DRAFT_REVIEW]
            current = canonical_root(row.segment_id, scope["current_context_first_review"], ancestry[row.segment_id],
                manifest_path=provenance["manifest"], manifest_source=manifest["source_artifact"],
                current_receipt=original.metadata[REVIEW_STATE_KEY]["queue_receipt"])
            if receipt["context"] != _approval_context(current):
                invalid()
            for key in ancestry[row.segment_id]:
                pin(_review_receipt_path(work_dir, key))
            targets.add(row.segment_id)
            receipts.add(receipt["receipt_sha256"])
    # Fence every input after reconstruction. Consumers pin this map and rerun
    # this validator at execution; a previous report alone grants no authority.
    for name, digest in list(files.items()):
        pin(name, digest, refresh=True)
    return {"schema": "parr0t.current-context-approval-collections.v1",
        "approved_target_ids": sorted(targets), "approved_targets": len(targets),
        "validated_records": records, "unique_approval_receipts": len(receipts),
        "overlapping_records": records - len(targets), "collections": len(seen_collections),
        "files": dict(sorted(files.items())), "legacy_approvals_promoted": 0,
        "receipts_rewritten": 0, "model_calls": 0}
