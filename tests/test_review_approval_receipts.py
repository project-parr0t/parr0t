from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from game_l10n.models import Segment, TranslationResult
from game_l10n.native_followup import CANDIDATE_METADATA_KEY
from game_l10n.native_review import (
    _approved_package_row, _lock_review_approvals, _review_approval_path,
    _review_candidate_locked, audit_review_approval_provenance,
)
from game_l10n.store import stable_hash


class ApprovalReceiptTests(unittest.TestCase):
    def test_content_bound_approval_rejects_mutation_and_changed_context(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = Segment("synthetic", "SOURCE", previous="BEFORE", metadata={"context_policy": "fixture-policy"})
            row = TranslationResult(segment.id, segment.source, "TARGET", "reviewed", candidate_generation=1,
                                    candidate_digest=stable_hash("TARGET"), acceptance_authority="reviewer")
            provenance = {"kind": "synthetic_fixture", "model": "fixture/reviewer"}
            _lock_review_approvals(root, [row], contexts=[segment], provenance=provenance)
            path = _review_approval_path(root, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
            original = path.read_bytes()
            for private in (b"SOURCE", b"TARGET", b"BEFORE", b"fixture-policy"):
                self.assertNotIn(private, original)
            self.assertTrue(_approved_package_row(root, row, {}))
            candidate = replace(segment, metadata={**segment.metadata, CANDIDATE_METADATA_KEY: {
                "text": row.text, "generation": 1, "digest": row.candidate_digest, "provider": "fixture"}})
            self.assertTrue(_review_candidate_locked(root, candidate))
            with self.assertRaisesRegex(ValueError, "APPROVAL_CONTEXT_HELD"):
                _review_candidate_locked(root, replace(candidate, previous="CHANGED"))
            with self.assertRaisesRegex(ValueError, "APPROVAL_RECEIPT_IMMUTABLE"):
                _lock_review_approvals(root, [replace(row, reviewer="another-model")], contexts=[segment], provenance=provenance)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(_approved_package_row(root, replace(row, metadata={"invented": "provenance"}), {}))
            for invalid in (b"not json", b"[]", b"{}"):
                path.write_bytes(invalid)
                self.assertFalse(_approved_package_row(root, row, {}))
                with self.assertRaisesRegex(ValueError, "APPROVAL_RECEIPT_INVALID"):
                    _review_candidate_locked(root, candidate)
            receipt = json.loads(original)
            receipt["provenance"]["model"] = "relabeled/model"
            path.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertFalse(_approved_package_row(root, row, {}))

    def test_legacy_receipt_is_held_without_rewriting_or_reapproval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = Segment("synthetic", "SOURCE")
            row = TranslationResult(segment.id, segment.source, "TARGET", "reviewed", candidate_generation=1,
                                    candidate_digest=stable_hash("TARGET"), acceptance_authority="reviewer")
            path = _review_approval_path(root, row.segment_id, row.source, 1, row.candidate_digest)
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"schema": "parr0t.native-review-approval.v1"}), encoding="utf-8")
            original = path.read_bytes()
            self.assertFalse(_approved_package_row(root, row, {}))
            with self.assertRaisesRegex(ValueError, "APPROVAL_CONTEXT_HELD"):
                _lock_review_approvals(root, [row], contexts=[segment], provenance={"kind": "synthetic_fixture"})
            measured = audit_review_approval_provenance(root, [row], [segment], routing={})
            self.assertEqual(measured["counts"], {"held_unprovable_original_context": 1})
            self.assertEqual(measured["original_proof_failure_counts"], {
                "no_sealed_ok_review_for_target": 1, "target_absent_from_original_manifests": 1})
            self.assertEqual(path.read_bytes(), original)
            import re
            from dataclasses import asdict
            from game_l10n.control_plane import establish_control_plane_entry
            from game_l10n.formats import write_results
            from game_l10n.native_followup import _collect_bound_history_candidates, _locked_native_review_sources

            establish_control_plane_entry(root)
            accepted = root / "batches/legacy/accepted.json"
            write_results(accepted, [row])
            with self.assertRaisesRegex(ValueError, "APPROVAL_CONTEXT_HELD"):
                _locked_native_review_sources(root, accepted)
            source = root / "qualified.json"
            source.write_text(json.dumps({"schema": "parr0t.context-qualified-workset.v1", "adjacency": "bound",
                                          "segments": [asdict(segment)]}), encoding="utf-8")
            held = _collect_bound_history_candidates(root, source, root / "candidates.json", root / "pending.json", {},
                {"engine_controls": re.compile(r"\\!"), "target_language": "en", "glossary": []})
            self.assertEqual(held["held_existing_targets"], 1)
            self.assertEqual(held["new_candidates"], 0)
            self.assertEqual(held["unproven_absence_targets"], 0)
            self.assertEqual(held["issue_counts"]["approval_legacy_context_held"], 1)
            self.assertEqual(path.read_bytes(), original)

    def test_pending_obligations_partition_targets_not_repeated_source_strings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segments = [Segment(name, "REPEATED SOURCE") for name in ("approved", "held", "candidate", "missing")]
            row = TranslationResult("approved", "REPEATED SOURCE", "TARGET", "reviewed", candidate_generation=1,
                                    candidate_digest=stable_hash("TARGET"), acceptance_authority="reviewer")
            _lock_review_approvals(root, [row], contexts=[segments[0]], provenance={"kind": "synthetic_fixture"})
            held = replace(row, segment_id="held")
            receipt = _review_approval_path(root, held.segment_id, held.source, 1, held.candidate_digest)
            receipt.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")
            candidate = replace(row, segment_id="candidate", status="translated", acceptance_authority="")
            measured = audit_review_approval_provenance(root,
                [held, held, replace(held, reviewer="other-history"), candidate, replace(row, reviewer="invalid-alternative"), row],
                segments, routing={})
            self.assertEqual(measured["target_partition"], {"current_targets": 4, "approved_targets": 1,
                "held_candidate_targets": 2, "missing_bound_candidate_history_targets": 1})
            self.assertEqual(measured["pending_semantic_obligations"], {
                "unresolved_targets": 3, "existing_candidate_history_targets": 2,
                "candidate_identity_validated_history_records": 3, "reconstructed_original_review_targets": 0,
                "new_semantic_call_requirement": "not_established_by_provenance_audit", "untranslated_target_count": None})
            self.assertEqual(measured["remaining_hold_reason_counts"], {
                "no_sealed_ok_review_for_target": 1, "target_absent_from_original_manifests": 1,
                "not_reviewer_approved": 1, "no_bound_candidate_history": 1})
            self.assertEqual(sum(measured["remaining_hold_reason_combinations"].values()), 3)
            self.assertNotIn("REPEATED SOURCE", json.dumps(measured))

    def test_legacy_context_recovery_requires_actual_sealed_native_review(self):
        from dataclasses import asdict
        from game_l10n.formats import read_translation_results
        from game_l10n.native_pass import import_native_wave
        from game_l10n.native_review import _bound_result, _pending_segment, _issue_review_queue, collect_native_review
        from tests.test_native_pass import prepare_native_tasks, review_segment, write_semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = review_segment("synthetic", "SOURCE", "TARGET")
            pending = _pending_segment(segment, _bound_result(segment))
            _issue_review_queue(root, [pending], "escalation", "synthetic-predecessor", {})
            source = root / "source.json"
            source.write_text(json.dumps({"adjacency": "bound", "segments": [asdict(pending)]}), encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, [pending], tasks, pass_kind="review", review_tier="strong",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": pending.id, "status": "success", "text": "OK", "issues": []}])
            manifest = tasks / "manifest.json"
            import_native_wave(root, manifest, results, 1)
            collect_native_review(root, source, manifest, root / "collected", tier="strong", target_language="en")
            row = read_translation_results(root / "collected/accepted.json")[0]
            receipt = _review_approval_path(root, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
            receipt.parent.mkdir(parents=True, exist_ok=True)
            receipt.write_text(json.dumps({"schema": "parr0t.native-review-approval.v1"}), encoding="utf-8")
            original = receipt.read_bytes()
            measured = audit_review_approval_provenance(root, [row], [pending], lineage_manifests=[manifest], routing={})
            self.assertEqual(measured["counts"], {"original_review_context_proven": 1})
            self.assertEqual(measured["original_proof_failure_counts"], {})
            self.assertEqual(receipt.read_bytes(), original)
            # A reordered/expanded inventory may infer different neighbors even
            # though the original review input and candidate never changed.
            from game_l10n.formats import read_segments
            inventory = root / "inventory.json"
            inventory_rows = [asdict(Segment("head", "PRIVATE HEAD")), asdict(pending),
                              asdict(Segment("tail", "PRIVATE TAIL"))]
            inventory.write_text(json.dumps(inventory_rows), encoding="utf-8")
            current = read_segments(inventory)
            representation = audit_review_approval_provenance(
                root, [row], current, lineage_manifests=[manifest], routing={}, current_source=inventory)
            self.assertEqual(representation["counts"], {"held_original_context_mismatch": 1})
            self.assertEqual(representation["changed_context_fields"], {"previous": 1, "next": 1})
            self.assertEqual(representation["changed_adjacency_construction_pairs"], {
                "previous.serialized_empty.to.inferred_record_neighbor": 1,
                "next.serialized_empty.to.inferred_record_neighbor": 1})
            self.assertEqual(representation["current_context_input"], "source_reader_verified")
            self.assertEqual(representation["pending_semantic_obligations"]["reconstructed_original_review_targets"], 1)
            self.assertEqual(representation["target_partition"], {"current_targets": 3, "approved_targets": 0,
                "held_candidate_targets": 1, "missing_bound_candidate_history_targets": 2})
            self.assertEqual(representation["physical_source_identity_field_counts"]["source.equal"], 1)
            with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_INPUT_INVALID"):
                audit_review_approval_provenance(root, [row], [pending], lineage_manifests=[manifest],
                                                 routing={}, current_source=inventory)
            # Explicit bound serialization prevents inventory-order enrichment;
            # this does not change what the original review actually approved.
            bound_document = {"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                              "segments": inventory_rows}
            inventory.write_text(json.dumps(bound_document), encoding="utf-8")
            representation = audit_review_approval_provenance(root, [row], read_segments(inventory),
                lineage_manifests=[manifest], routing={}, current_source=inventory)
            self.assertEqual(representation["counts"], {"original_review_context_proven": 1})
            bound_document["segments"][1]["metadata"].update({"file": "PRIVATE LOCATION", "PRIVATE KEY": "PRIVATE VALUE"})
            inventory.write_text(json.dumps(bound_document), encoding="utf-8")
            representation = audit_review_approval_provenance(root, [row], read_segments(inventory),
                lineage_manifests=[manifest], routing={}, current_source=inventory)
            self.assertEqual(representation["counts"], {"held_original_context_mismatch": 1})
            self.assertEqual(representation["changed_context_metadata_fields"], {"file": 1, "other": 1})
            self.assertEqual(representation["physical_source_identity_field_counts"]["file.missing_one_side"], 1)
            for private in ("PRIVATE HEAD", "PRIVATE TAIL", "PRIVATE LOCATION", "PRIVATE KEY", "PRIVATE VALUE", pending.id):
                self.assertNotIn(private, json.dumps(representation))
            self.assertEqual(receipt.read_bytes(), original)
            from game_l10n.native_review import REVIEW_STATE_KEY, _review_receipt_path
            queue_receipt = _review_receipt_path(root, pending.metadata[REVIEW_STATE_KEY]["queue_receipt"])
            original_queue = queue_receipt.read_bytes()
            queue_receipt.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "E_NATIVE_REVIEW_EVIDENCE_INVALID"):
                audit_review_approval_provenance(root, [row], [pending], lineage_manifests=[manifest], routing={})
            queue_receipt.write_bytes(original_queue)
            relabeled = replace(row, attempts=[replace(row.attempts[-1], model="fixture/never-called")])
            measured = audit_review_approval_provenance(root, [relabeled], [pending], lineage_manifests=[manifest], routing={})
            self.assertEqual(measured["counts"], {"held_unprovable_original_context": 1})
            self.assertEqual(measured["original_proof_failure_counts"], {"result_attempts_mismatch": 1})
            different = replace(row, text="DIFFERENT CANDIDATE", candidate_digest=stable_hash("DIFFERENT CANDIDATE"))
            different_receipt = _review_approval_path(root, different.segment_id, different.source,
                                                     different.candidate_generation, different.candidate_digest)
            different_receipt.write_bytes(original)
            measured = audit_review_approval_provenance(root, [different], [pending], lineage_manifests=[manifest], routing={})
            self.assertEqual(measured["original_proof_failure_counts"], {
                "candidate_text_mismatch": 1, "candidate_candidate_digest_mismatch": 1})
            for private in ("DIFFERENT CANDIDATE", "fixture/never-called", pending.id):
                self.assertNotIn(private, json.dumps(measured))
            triage_source = root / "triage-source.json"
            triage_source.write_text(json.dumps({"adjacency": "bound", "segments": [asdict(segment)]}), encoding="utf-8")
            triage_tasks = root / "triage-tasks"
            prepare_native_tasks(root, triage_source, [segment], triage_tasks, pass_kind="review", review_tier="triage",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            measured = audit_review_approval_provenance(root, [row], [segment],
                lineage_manifests=[triage_tasks / "manifest.json"], routing={})
            self.assertEqual(measured["original_review_route_counts"], {"triage": 1})
            self.assertEqual(measured["original_proof_failure_counts"], {
                "original_non_strong_acceptance_policy_unbound": 1})
            overlap = audit_review_approval_provenance(root, [relabeled], [segment],
                lineage_manifests=[manifest, triage_tasks / "manifest.json"], routing={})
            self.assertEqual(overlap["original_proof_failure_counts"], {
                "result_attempts_mismatch": 1, "original_non_strong_acceptance_policy_unbound": 1})
            self.assertEqual(overlap["remaining_hold_reason_combinations"], {
                "original_non_strong_acceptance_policy_unbound|result_attempts_mismatch": 1})
            self.assertEqual(receipt.read_bytes(), original)
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "review_triagers": ["native-fixture"], "reviewers": ["native-strong"]}}), encoding="utf-8")
            triage_results = root / "triage-results"
            triage_results.mkdir()
            write_semantic_result_rows(triage_results / "task-0001.jsonl", [
                {"target_id": segment.id, "status": "success", "text": "OK", "issues": []}])
            import_native_wave(root, triage_tasks / "manifest.json", triage_results, 1)
            with self.assertRaisesRegex(ValueError, "APPROVAL_CONTEXT_HELD"):
                collect_native_review(root, triage_source, triage_tasks / "manifest.json", root / "triage-held",
                    tier="triage", sample_percent=0, high_risk_categories=[], target_language="en")
            self.assertEqual(receipt.read_bytes(), original)
            changed = replace(pending, previous="NOT THE REVIEWED INPUT")
            source.write_text(json.dumps({"adjacency": "bound", "segments": [asdict(changed)]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit_review_approval_provenance(root, [row], [changed], lineage_manifests=[manifest], routing={})
            self.assertEqual(receipt.read_bytes(), original)

    def test_directional_applicability_requires_sealed_scope_and_exact_current_source(self):
        self._check_directional_applicability("source_location")

    def test_directional_applicability_accepts_exact_sdk_metadata_location(self):
        self._check_directional_applicability("location")

    def _check_directional_applicability(self, locator_field):
        from dataclasses import asdict
        from hashlib import sha256
        from game_l10n.formats import read_segments, read_translation_results
        from game_l10n.models import AttemptRecord
        from game_l10n.native_pass import import_native_wave
        from game_l10n.native_review import (
            _bound_result, _issue_review_queue, _pending_segment, _review_model_call_counts,
            collect_native_review,
        )
        from tests.test_native_pass import prepare_native_tasks, review_segment, write_semantic_result_rows
        from game_l10n.control_plane import establish_control_plane_entry
        from game_l10n.held_approval import prepare_held_approval_confirmation
        from game_l10n.native_runtime import configure_native_runtime
        from tests.test_coverage import write_inventory
        import re

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            establish_control_plane_entry(root)
            configure_native_runtime(root, "codex", {"native-fixture": "fixture/reviewer"})
            config = {"routing": {"review_triagers": ["native-triager"], "reviewers": ["native-fixture"],
                                  "review_model_call_limits": {"fixture/reviewer": 2}}}
            (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            original = review_segment("synthetic", "SOURCE", "TARGET")
            original.metadata.update({
                "file": "synthetic.json", locator_field: (
                    "/text/1" if locator_field == "location" else {"file": "synthetic.json", "path": ["text", 1]}),
                "source_root_index": 0, "context": "database:name", "inventory_comparison_key": original.id,
                "storage_role": "opaque-sdk-storage-role", "display_binding_id": original.id,
                "display_scope_evidence": {
                    "kind": "positive_display_binding", "source_sha256": sha256(b"SOURCE").hexdigest(),
                    "binding_basis": "format_field", "evidence_fingerprint": stable_hash("synthetic-display-binding"),
                },
                "conditions": {"switch": 1}, "sdk_authored_fact": "must remain exact",
                "dialogue_tone_priority": True,
                "parr0t_context_fragment_id": "synthetic-fragment-reference-not-proof",
                "parr0t_focused_context": {
                    "narrative_context": {"current_scene": {"purpose": "authored synthetic scene"}},
                    "functional_context": {"summary": "authored synthetic display"},
                },
            })
            result = _bound_result(original)
            result.attempts.append(AttemptRecord(
                "review", "native-triager", "success", model="fixture/reviewer", candidate_generation=1, ordinal=1,
            ))
            pending = _pending_segment(original, result)
            _issue_review_queue(root, [pending], "escalation", "synthetic-predecessor", {})
            source = root / "review.json"
            source.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                          "segments": [asdict(pending)]}), encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, [pending], tasks, pass_kind="review", review_tier="strong",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": pending.id, "status": "success", "text": "OK", "issues": []}])
            manifest = tasks / "manifest.json"
            import_native_wave(root, manifest, results, 1)
            collect_native_review(root, source, manifest, root / "collected", tier="strong", target_language="en")
            row = read_translation_results(root / "collected/accepted.json")[0]
            receipt = _review_approval_path(root, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
            receipt_v2 = receipt.read_bytes()
            saved_result, saved_source = row.to_dict(), source.read_bytes()
            raw = replace(original, metadata={key: value for key, value in original.metadata.items() if key not in {
                CANDIDATE_METADATA_KEY, "parr0t_focused_context", "parr0t_context_fragment_id", "dialogue_tone_priority",
            }})
            inventory = root / "current.json"

            def measure(current, *, manifests=(manifest,), verify_current=True):
                write_inventory(inventory, "synthetic", [asdict(current)])
                return audit_review_approval_provenance(
                    root, [row], read_segments(inventory), lineage_manifests=manifests, routing={},
                    current_source=inventory if verify_current else None,
                )

            self.assertEqual(_review_model_call_counts(row, "fixture/reviewer", {}), (2, 2, 2))
            for schema in ("v2", "legacy"):
                with self.subTest(schema=schema):
                    receipt.write_bytes(receipt_v2 if schema == "v2" else json.dumps({
                        "schema": "parr0t.native-review-approval.v1",
                    }).encode("utf-8"))
                    immutable_receipt = receipt.read_bytes()
                    self.assertEqual(measure(raw)["counts"], {"original_review_context_proven": 1})
                    self.assertEqual(measure(raw, verify_current=False)["counts"], {"held_original_context_mismatch": 1})
                    partial = replace(raw, metadata={**raw.metadata, "parr0t_focused_context": {
                        "narrative_context": original.metadata["parr0t_focused_context"]["narrative_context"],
                    }})
                    self.assertEqual(measure(partial)["counts"], {"original_review_context_proven": 1})
                    self.assertEqual(measure(replace(raw, metadata={**raw.metadata, "dialogue_tone_priority": False}))["counts"],
                                     {"original_review_context_proven": 1})
                    mutations = {
                        "actual_focus": {"parr0t_focused_context": {"narrative_context": {
                            "current_scene": {"purpose": "different authored scene"},
                        }}},
                        "new_focus": {"parr0t_focused_context": {"knowledge_context": {"summary": "new fact"}}},
                        "unknown_focus": {"parr0t_focused_context": {"sdk_authored_focus": "unknown"}},
                        "condition": {"conditions": {"switch": 2}},
                        "physical_record": {locator_field: (
                            "/text/2" if locator_field == "location" else {"file": "synthetic.json", "path": ["text", 2]})},
                        "conflicting_locator": {("source_location" if locator_field == "location" else "location"): "/text/2"},
                        "control": {"engine_controls": ["\\C[1]"]},
                        "source_root": {"source_root_index": 1},
                        "file": {"file": "other.json"},
                        "storage": {"storage_role": "other-role"},
                        "typed_condition": {"conditions": {"switch": True}},
                        "display": {"display_binding_id": "other-record"},
                        "display_evidence": {"display_scope_evidence": {"kind": "positive_display_binding",
                                                                      "source_sha256": "unbound"}},
                        "projection": {"display_projection_of": "other-record"},
                        "unknown_authored": {"sdk_authored_fact": "changed"},
                        "untyped_workflow": {"dialogue_tone_priority": 1},
                        "replacement_fragment": {"parr0t_context_fragment_id": "copied-from-another-source"},
                    }
                    for name, changes in mutations.items():
                        with self.subTest(mutation=name):
                            current = replace(raw, metadata={**raw.metadata, **changes})
                            self.assertEqual(measure(current)["counts"], {"held_original_context_mismatch": 1})
                    for name in ("sdk_authored_fact", locator_field, "file", "storage_role"):
                        with self.subTest(missing=name):
                            current = replace(raw, metadata={key: value for key, value in raw.metadata.items() if key != name})
                            self.assertEqual(measure(current)["counts"], {"held_original_context_mismatch": 1})
                    for changes in ({"source": "CHANGED SOURCE"}, {"id": "other-record"}):
                        self.assertEqual(measure(replace(raw, **changes))["counts"], {"held_missing_or_changed_target": 1})
                    for changes in ({"previous": "different context"}, {"next": "different context"},
                                    {"scene": "different scene"}, {"speaker": "different speaker"}):
                        self.assertEqual(measure(replace(raw, **changes))["counts"], {"held_original_context_mismatch": 1})
                    # Even an exact copied focus/reference cannot substitute for
                    # the original sealed review and its exact candidate history.
                    copied = replace(raw, metadata={**raw.metadata,
                        "parr0t_focused_context": original.metadata["parr0t_focused_context"],
                        "parr0t_context_fragment_id": original.metadata["parr0t_context_fragment_id"],
                    })
                    self.assertEqual(measure(copied, manifests=())["counts"], {"held_unprovable_original_context": 1})
                    measure(raw)
                    confirmation = prepare_held_approval_confirmation(
                        root, inventory, root / "collected/accepted.json", expected_records=1, config=config,
                        target_language="en", engine_controls=re.compile(r"\\!"), glossary=[],
                        lineage_manifests=[manifest], user_requested=True,
                    )
                    self.assertEqual(confirmation["counts"], {"original_review_context_proven": 1})
                    self.assertEqual((confirmation["queued"], confirmation["inputs"]), (0, []))
                    self.assertEqual(config["routing"]["review_model_call_limits"], {"fixture/reviewer": 2})
                    self.assertEqual(receipt.read_bytes(), immutable_receipt)
                    self.assertEqual(source.read_bytes(), saved_source)
                    self.assertEqual(row.to_dict(), saved_result)
                    self.assertEqual(_review_model_call_counts(row, "fixture/reviewer", {}), (2, 2, 2))

    def test_directional_applicability_rejects_partial_or_conflicting_physical_identity(self):
        from hashlib import sha256
        from game_l10n.native_review import _current_context_applicable

        metadata = {
            "file": "synthetic.json", "location": "/text/1", "source_root_index": 0,
            "storage_role": "display_value", "display_binding_id": "synthetic",
            "display_scope_evidence": {
                "kind": "positive_display_binding", "source_sha256": sha256(b"SOURCE").hexdigest(),
            },
            "parr0t_focused_context": {"functional_context": {"summary": "reviewed display"}},
        }

        def applicable(facts, current_facts=None):
            original = Segment("synthetic", "SOURCE", metadata=facts)
            current = replace(original, metadata={key: value for key, value in
                (facts if current_facts is None else current_facts).items() if key != "parr0t_focused_context"})
            return _current_context_applicable(original, current, sealed_source_scope=True, current_source_verified=True)

        for location in ("/text/1", "js:12", "/text/1#js:12", "js:12#json:/0#json:/name"):
            with self.subTest(location=location):
                self.assertTrue(applicable({**metadata, "location": location}))
        self.assertTrue(applicable({**metadata, "source_location": {"file": "synthetic.json", "path": ["text", 1]}}))
        for name in ("file", "location", "storage_role", "display_binding_id", "display_scope_evidence"):
            with self.subTest(missing=name):
                self.assertFalse(applicable({key: value for key, value in metadata.items() if key != name}))
        invalid = (
            {"location": "synthetic"}, {"location": "SOURCE"}, {"location": ""}, {"location": "/"},
            {"location": "js:"}, {"location": "js:-1"}, {"location": 1}, {"location": {}},
            {"file": ""}, {"source_root_index": True}, {"source_root_index": -1},
            {"source_location": "/text/2"},
            {"source_location": {"file": "other.json", "path": ["text", 1]}},
            {"source_location": {"file": "synthetic.json"}},
            {"source_location": {"file": "synthetic.json", "path": []}},
            {"source_location": {"file": "synthetic.json", "path": ["text", True]}},
            {"display_scope_evidence": {"kind": "positive_display_binding", "source_sha256": "unbound"}},
        )
        for changes in invalid:
            with self.subTest(invalid=changes):
                self.assertFalse(applicable({**metadata, **changes}))
                self.assertFalse(applicable(metadata, {**metadata, **changes}))

    def test_forward_triage_acceptance_binds_original_collector_decision(self):
        from dataclasses import asdict
        from game_l10n.formats import read_translation_results
        from game_l10n.native_pass import import_native_wave
        from game_l10n.native_review import collect_native_review
        from tests.test_native_pass import prepare_native_tasks, review_segment, write_semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = review_segment("fresh", "SOURCE", "TARGET")
            source = root / "source.json"
            source.write_text(json.dumps({"adjacency": "bound", "segments": [asdict(segment)]}), encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, [segment], tasks, pass_kind="review", review_tier="triage",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "review_triagers": ["native-fixture"], "reviewers": ["native-strong"]}}), encoding="utf-8")
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": segment.id, "status": "success", "text": "OK", "issues": []}])
            import_native_wave(root, tasks / "manifest.json", results, 1)
            collect_native_review(root, source, tasks / "manifest.json", root / "accepted", tier="triage",
                                  sample_percent=0, high_risk_categories=[], target_language="en")
            row = read_translation_results(root / "accepted/accepted.json")[0]
            path = _review_approval_path(root, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
            original = path.read_bytes()
            proof = json.loads(original)
            self.assertTrue(_approved_package_row(root, row, {}))
            self.assertEqual(proof["collector_decision"]["policy"]["sample_percent"], stable_hash(0))
            self.assertEqual(proof["collector_decision"]["escalation_reasons"], [])
            with self.assertRaisesRegex(ValueError, "APPROVAL_RECEIPT_IMMUTABLE"):
                collect_native_review(root, source, tasks / "manifest.json", root / "changed-policy", tier="triage",
                                      sample_percent=0, high_risk_categories=[], target_language="en", max_length_ratio=5)
            self.assertEqual(path.read_bytes(), original)
            del proof["collector_decision"]
            proof["receipt_sha256"] = stable_hash({k: v for k, v in proof.items() if k != "receipt_sha256"})
            path.write_text(json.dumps(proof), encoding="utf-8")
            self.assertFalse(_approved_package_row(root, row, {}))
