from __future__ import annotations

import hashlib
import json
import re
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from game_l10n.errors import ConfigurationError
from game_l10n.formats import read_segments, write_results
from game_l10n.models import Segment, TranslationResult
from game_l10n.native_followup import CANDIDATE_METADATA_KEY, run_bound_history_candidates
from game_l10n.native_review import (
    _bound_result, _issue_review_queue, _lock_review_approvals, _pending_segment,
    _review_approval_path, prepare_delivery_candidate_catalog, run_delivery_candidate_catalog,
)
from game_l10n.store import stable_hash


class DeliveryCandidateCatalogTests(unittest.TestCase):
    def source(self, root, segments):
        path = root / "qualified.json"
        path.write_text(json.dumps({"schema": "parr0t.context-qualified-workset.v1", "adjacency": "bound",
                                    "segments": [asdict(row) for row in segments]}), encoding="utf-8")
        return path

    def queue(self, root, segment, name, generation=1, text="\ubc88\uc5ed", predecessor=None):
        candidate = replace(segment, metadata={**segment.metadata, CANDIDATE_METADATA_KEY: {
            "text": text, "provider": "fixture", "generation": generation, "digest": stable_hash(text)}})
        candidate = _pending_segment(candidate, _bound_result(candidate))
        _issue_review_queue(root, [candidate], "escalation", predecessor or name, {})
        path = root / "batches" / name / "strong-input.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                    "segments": [asdict(candidate)]}), encoding="utf-8")
        return path, candidate

    def prepare(self, root, source, label="binding"):
        path = root / (label + ".json")
        return path, prepare_delivery_candidate_catalog(root, source, path)

    def run_catalog(self, root, path, prepared, label="private"):
        return run_delivery_candidate_catalog(root, path, binding_sha256=prepared["binding_sha256"],
                                              private_output=root / (label + ".json"))

    def states(self, result):
        return {row["identity_sha256"]: row for row in result["identities"]}

    def test_identity_frontiers_hold_and_private_authored_context_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segments = [Segment(name, "PRIVATE_SOURCE_VALUE", previous="PRIVATE_PREVIOUS_VALUE",
                                next="PRIVATE_NEXT_VALUE", metadata={"private": {"nested": [1, 2]}})
                        for name in ("first", "second", "absent", "held")]
            source = self.source(root, segments)
            self.queue(root, segments[0], "first-root", 1, "\uccab \ud6c4\ubcf4")
            self.queue(root, segments[0], "unrelated-root", 999, "\ub2e4\ub978 \ud6c4\ubcf4")
            _, pending = self.queue(root, segments[1], "second-root")
            held = TranslationResult("held", segments[3].source, "\ubcf4\ub958", "reviewed",
                                     candidate_generation=1, candidate_digest=stable_hash("\ubcf4\ub958"),
                                     acceptance_authority="reviewer")
            write_results(root / "batches/held/accepted.json", [held])
            binding, prepared = self.prepare(root, source)
            result = self.run_catalog(root, binding, prepared)
            states = self.states(result)
            self.assertEqual({key: states[stable_hash(key)]["state"] for key in ("first", "second", "absent", "held")},
                             {"first": "incomparable_candidates", "second": "existing_candidate",
                              "absent": "absent", "held": "held_review_approval"})
            self.assertFalse(states[stable_hash("first")]["frontier_comparable"])
            self.assertEqual(states[stable_hash("first")]["frontier_count"], 2)
            self.assertEqual(states[stable_hash("second")]["authored_context_state"], "matching")
            self.assertTrue(result["bound_evidence_scan_complete"])
            self.assertNotIn("PRIVATE_", json.dumps(result))
            self.assertNotIn("PRIVATE_", binding.read_text(encoding="utf-8"))
            private = json.loads((root / result["private_artifact"]).read_bytes())
            self.assertEqual(private["segments"], [asdict(row) for row in segments])
            second = next(row for row in private["candidates"] if row["identity_sha256"] == stable_hash("second"))
            self.assertEqual(second["authored_segment"], asdict(pending))
            self.assertEqual(second["artifact"]["kind"], "review_queue")
            self.assertFalse(result["acceptance_or_approval_created"])
            self.assertFalse(_review_approval_path(root, "held", held.source, 1, held.candidate_digest).exists())

    def test_changed_added_removed_inputs_are_rejected_before_candidate_read(self):
        for change in ("source", "queue", "added", "removed", "routing"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                segment = Segment("unit", "Original")
                source = self.source(root, [segment])
                queue, _ = self.queue(root, segment, "queue")
                binding, prepared = self.prepare(root, source)
                if change == "source":
                    source.write_text("not a source document", encoding="utf-8")
                elif change == "queue":
                    queue.write_text("not a queue document", encoding="utf-8")
                elif change == "added":
                    (queue.parent / "accepted.json").write_text("[]", encoding="utf-8")
                elif change == "removed":
                    queue.unlink()
                else:
                    (root / "game-l10n.json").write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ConfigurationError, "E_DELIVERY_CATALOG_CHANGED"):
                    self.run_catalog(root, binding, prepared)
                self.assertFalse((root / "private.json").exists())

    def test_external_digest_cannot_be_replaced_by_binding_self_declaration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = self.source(root, [Segment("unit", "Original")])
            binding, prepared = self.prepare(root, source)
            value = json.loads(binding.read_bytes())
            value["catalog"]["artifacts"].clear()
            value["catalog_sha256"] = stable_hash(value["catalog"])
            binding.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_DELIVERY_CATALOG_BINDING_CHANGED"):
                self.run_catalog(root, binding, prepared)
            self.assertFalse((root / "private.json").exists())

    def test_invalid_artifact_unknown_absence_does_not_block_valid_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            current = [Segment("valid", "Private source", previous="Private before", next="Private after"),
                       Segment("missing", "New source")]
            source = self.source(root, current)
            queue, original = self.queue(root, current[0], "valid")
            (queue.parent / "fallback-input.json").write_text("{}", encoding="utf-8")
            binding, prepared = self.prepare(root, source)
            result = self.run_catalog(root, binding, prepared)
            self.assertFalse(result["bound_evidence_scan_complete"])
            self.assertEqual(self.states(result)[stable_hash("missing")]["state"], "unknown")
            self.assertEqual(self.states(result)[stable_hash("valid")]["state"], "existing_candidate")
            with patch("game_l10n.control_plane.require_control_plane_ready"):
                continued = run_bound_history_candidates(
                    root, binding, root / "review.json", root / "pending.json",
                    binding_sha256=prepared["binding_sha256"],
                    integrity={"target_language": "ko", "engine_controls": re.compile(r"\\!"), "glossary": []})
            self.assertEqual([asdict(row) for row in read_segments(
                root / continued["existing_review_queues"]["judge"]["input"])], [asdict(original)])
            self.assertEqual(read_segments(root / "pending.json"), [])
            self.assertEqual(continued["unproven_absence_targets"], 1)

    def test_invalid_approval_receipt_is_held_and_prevents_absence_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = Segment("held", "Original")
            source = self.source(root, [segment, Segment("missing", "Another")])
            row = TranslationResult("held", "Original", "\ubc88\uc5ed", "reviewed", candidate_generation=1,
                                    candidate_digest=stable_hash("\ubc88\uc5ed"), acceptance_authority="reviewer")
            write_results(root / "batches/held/accepted.json", [row])
            receipt = _review_approval_path(root, row.segment_id, row.source, 1, row.candidate_digest)
            receipt.parent.mkdir(parents=True)
            receipt.write_text("{}", encoding="utf-8")
            binding, prepared = self.prepare(root, source)
            result = self.run_catalog(root, binding, prepared)
            states = self.states(result)
            self.assertEqual(states[stable_hash("held")]["state"], "held_review_approval")
            self.assertEqual(states[stable_hash("missing")]["state"], "unknown")
            self.assertFalse(result["bound_evidence_scan_complete"])

    def test_context_changed_candidate_is_not_silently_rebound(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            original = Segment("unit", "Original", previous="Current neighbor", metadata={"nested": [1]})
            source = self.source(root, [original])
            self.queue(root, replace(original, previous="Authored neighbor"), "history")
            binding, prepared = self.prepare(root, source)
            result = self.run_catalog(root, binding, prepared)
            self.assertEqual(self.states(result)[stable_hash("unit")]["authored_context_state"], "changed")
            with patch("game_l10n.control_plane.require_control_plane_ready"):
                continued = run_bound_history_candidates(
                    root, binding, root / "review.json", root / "pending.json",
                    binding_sha256=prepared["binding_sha256"],
                    integrity={"target_language": "ko", "engine_controls": re.compile(r"\\!"), "glossary": []})
            self.assertEqual(continued["held_existing_targets"], 1)
            self.assertEqual(continued["pending_targets"], 0)
            self.assertEqual(continued["new_candidates"], 0)
            self.assertEqual(continued["existing_review_queues"], {})

    def test_external_package_dependency_is_pinned_and_valid_approvals_survive_invalid_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = Segment("approved", "Original", previous="Before", next="After")
            source = self.source(root, [segment, Segment("missing", "Another")])
            row = TranslationResult("approved", "Original", "\ubc88\uc5ed", "reviewed", candidate_generation=1,
                                    candidate_digest=stable_hash("\ubc88\uc5ed"), acceptance_authority="reviewer")
            _lock_review_approvals(root, [row], contexts=[segment], provenance={"kind": "synthetic_fixture"})
            result_path = root / "export/package.json"
            write_results(result_path, [row])
            package = {"schema": "parr0t.reviewed-text-package-input.v1", "result": "export/package.json",
                       "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(), "reviewed": 1}
            task = {"schema": "parr0t.data-plane-task.v1", "verified_partial_package": package}
            task["task_id"] = stable_hash(task)
            task_path = root / ".game-l10n/data-plane/package/task.json"
            task_path.parent.mkdir(parents=True)
            task_path.write_text(json.dumps(task), encoding="utf-8")
            relay = root / ".game-l10n/native/relay/broken-wave-1.json"
            relay.parent.mkdir(parents=True)
            relay.write_text("{}", encoding="utf-8")
            binding, prepared = self.prepare(root, source)
            result = self.run_catalog(root, binding, prepared)
            self.assertEqual(self.states(result)[stable_hash("approved")]["state"], "review_approved")
            self.assertEqual(self.states(result)[stable_hash("missing")]["state"], "unknown")
            result_path.write_text("invalid changed package", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_DELIVERY_CATALOG_CHANGED"):
                self.run_catalog(root, binding, prepared, "second-private")

    def test_external_native_manifest_tasks_source_and_imported_shards_are_catalog_bound(self):
        from game_l10n.native_pass import (
            native_control_step, prepare_native_tasks, seal_native_wave_relay,
        )
        from tests import write_semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segment = Segment("native", "Original", previous="Before", next="After")
            source = self.source(root, [segment])
            tasks, results = root / "controller/tasks", root / "controller/results"
            prepare_native_tasks(root, source, [segment], tasks, min_records=1, max_records=1, max_workers=1,
                                 route_binding={"provider": "native-luna", "model": "fixture/translation", "attempt": 1})
            manifest_path = tasks / "manifest.json"
            manifest = json.loads(manifest_path.read_bytes())
            step = native_control_step(root, manifest_path, results)
            results.mkdir(parents=True, exist_ok=True)
            write_semantic_result_rows(results / "task-0001.jsonl", [{
                "target_id": segment.id, "status": "success", "text": "\ubc88\uc5ed", "issues": []}], manifest=manifest)
            seal_native_wave_relay(root, root / step["relay"]["dispatch"], relay_ended=True)
            native_control_step(root, manifest_path, results)
            binding, prepared = self.prepare(root, source)
            result = self.run_catalog(root, binding, prepared)
            self.assertEqual(self.states(result)[stable_hash("native")]["state"], "existing_candidate")
            self.assertTrue(result["bound_evidence_scan_complete"])
            self.assertEqual(self.states(result)[stable_hash("native")]["authored_context_state"], "matching")
            private = json.loads((root / result["private_artifact"]).read_bytes())
            authored = private["candidates"][0]["authored_segment"]
            self.assertEqual({key: value for key, value in authored.items() if key != "metadata"},
                             {key: value for key, value in asdict(segment).items() if key != "metadata"})
            broken = root / ".game-l10n/native/relay/unrelated-wave-1.json"
            broken.write_text("{}", encoding="utf-8")
            binding, prepared = self.prepare(root, source, "incomplete-binding")
            incomplete = self.run_catalog(root, binding, prepared, "incomplete-private")
            self.assertEqual(self.states(incomplete)[stable_hash("native")]["state"], "existing_candidate")
            self.assertFalse(incomplete["bound_evidence_scan_complete"])
            task = tasks / manifest["tasks"][0]["file"]
            task.write_text("changed task", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_DELIVERY_CATALOG_CHANGED"):
                self.run_catalog(root, binding, prepared, "second-private")

    def test_direct_native_import_recovers_exact_authored_context_without_a_relay(self):
        from game_l10n.native_pass import import_native_wave, prepare_native_tasks
        from tests import write_semantic_result_rows

        for source_state in ("unchanged", "changed", "unreadable", "invalid_controller"):
            with self.subTest(source_state=source_state), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                original = [Segment("first", "Original", previous="", next="", metadata={"scope": "authored"}),
                            Segment("second", "Another", previous="", next="After", metadata={"scope": "authored"})]
                source = self.source(root, original)
                original_source = root / "original.json"
                original_source.write_bytes(source.read_bytes())
                tasks, results = root / "batches/native/tasks", root / "results"
                prepare_native_tasks(root, original_source, original, tasks, min_records=1, max_records=1,
                                     max_workers=1, route_binding={"provider": "native-luna",
                                     "model": "fixture/translation", "attempt": 1})
                manifest_path = tasks / "manifest.json"
                manifest = json.loads(manifest_path.read_bytes())
                results.mkdir()
                for task in manifest["tasks"]:
                    rows = [json.loads(line) for line in (tasks / task["file"]).read_text(encoding="utf-8").splitlines()]
                    write_semantic_result_rows(results / task["file"], [
                        {"target_id": row["target_id"], "status": "success", "text": "\ubc88\uc5ed", "issues": []}
                        for row in rows], manifest=manifest)
                for wave in sorted({task["wave"] for task in manifest["tasks"]}):
                    import_native_wave(root, manifest_path, results, wave)
                if source_state == "invalid_controller":
                    relay = root / ".game-l10n/native/relay/broken-wave-1.json"
                    relay.parent.mkdir(parents=True, exist_ok=True)
                    relay.write_text(json.dumps({"manifest": manifest_path.relative_to(root).as_posix()}), encoding="utf-8")
                    binding, prepared = self.prepare(root, source)
                    invalid = self.run_catalog(root, binding, prepared)
                    self.assertFalse(invalid["bound_evidence_scan_complete"])
                    self.assertEqual(invalid["state_counts"], {"unknown": 2})
                    continue
                if source_state != "unchanged":
                    original_source.write_text("{}" if source_state == "changed" else "not json", encoding="utf-8")
                # Current context is deliberately not the author scope.
                current = [original[0], replace(original[1], previous="Current neighbor",
                                               metadata={"scope": "current"})]
                self.source(root, current)
                binding, prepared = self.prepare(root, source)
                result = self.run_catalog(root, binding, prepared)
                states = self.states(result)
                self.assertEqual(result["state_counts"], {"existing_candidate": 2})
                self.assertEqual(states[stable_hash("first")]["authored_context_state"], "matching")
                self.assertEqual(states[stable_hash("second")]["authored_context_state"], "changed")
                private = json.loads((root / result["private_artifact"]).read_bytes())
                for candidate in private["candidates"]:
                    authored = candidate["authored_segment"]
                    expected = next(row for row in original if row.id == authored["id"])
                    self.assertEqual({**authored, "metadata": {
                        key: value for key, value in authored["metadata"].items() if key != CANDIDATE_METADATA_KEY}},
                        asdict(expected))
                pinned = json.loads(binding.read_bytes())["catalog"]["artifacts"]
                self.assertIn("original.json", pinned)
                self.assertTrue(result["bound_evidence_scan_complete"])
                continued = run_bound_history_candidates(root, binding, root / "review.json", root / "pending.json",
                    binding_sha256=prepared["binding_sha256"],
                    integrity={"target_language": "ko", "engine_controls": re.compile(r"\\[n]"), "glossary": []})
                self.assertEqual([row.id for row in read_segments(root / continued["review_input"])], ["first"])
                self.assertEqual(continued["pending_targets"], 0)
                self.assertEqual(continued["evidence_diagnostics"]["authored_context"]["reason_counts"],
                                 {"authored_context_changed": 1})
                # The original source link, not only the current inventory, is pinned.
                original_source.write_text("changed after binding", encoding="utf-8")
                with self.assertRaisesRegex(ConfigurationError, "E_DELIVERY_CATALOG_CHANGED"):
                    self.run_catalog(root, binding, prepared, "changed-private")
                # A new binding must not turn corrupted serialized tasks into author evidence.
                task_path = tasks / manifest["tasks"][0]["file"]
                task_path.write_text("tampered task", encoding="utf-8")
                binding, prepared = self.prepare(root, source, "tampered-binding")
                tampered = self.run_catalog(root, binding, prepared, "tampered-private")
                self.assertFalse(tampered["bound_evidence_scan_complete"])
                self.assertEqual(tampered["state_counts"], {"unknown": 2})

    def test_native_recovery_reports_invalid_original_queue_route_without_waiving_ancestry(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.model_policy import NATIVE_ROLE_ROUTES
        from game_l10n.native_pass import import_native_wave, prepare_native_tasks
        from game_l10n.native_review import REVIEW_STATE_KEY, _review_receipt_path
        from tests import write_semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            original = Segment("native", "Original", previous="Before", next="After")
            current = self.source(root, [original])
            candidate = replace(original, metadata={CANDIDATE_METADATA_KEY: {
                "text": "draft", "provider": "fixture", "generation": 1, "digest": stable_hash("draft")}})
            state = _bound_result(candidate)
            state.attempts = [AttemptRecord("review-rewrite", "native-rewrite", "error", candidate_generation=1)]
            state.metadata["target_language_risk"] = ["target_script_absent"]
            candidate = _pending_segment(candidate, state)
            _issue_review_queue(root, [candidate], "escalation", "original", {})
            parent = candidate.metadata[REVIEW_STATE_KEY]["queue_receipt"]
            candidate = _pending_segment(candidate, _bound_result(candidate))
            _issue_review_queue(root, [candidate], "rewrite", "recovery", {candidate.id: parent})
            receipt = json.loads(_review_receipt_path(root, candidate.metadata[REVIEW_STATE_KEY]["queue_receipt"]).read_bytes())
            receipt["route"] = "rewrite_retry"
            key = stable_hash(receipt)
            _review_receipt_path(root, key).write_text(json.dumps(receipt), encoding="utf-8")
            candidate.metadata[REVIEW_STATE_KEY]["queue_receipt"] = key
            source = root / "recovery.json"
            source.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                          "segments": [asdict(candidate)]}), encoding="utf-8")
            tasks, results = root / "batches/recovery/tasks", root / "results"
            prepare_native_tasks(root, source, [candidate], tasks, min_records=1, max_records=1, max_workers=1,
                                 route_binding={"provider": NATIVE_ROLE_ROUTES["translation-fallback"],
                                                "model": "fixture/translation", "attempt": 1})
            manifest = json.loads((tasks / "manifest.json").read_bytes())
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": original.id, "status": "success", "text": "\ubc88\uc5ed", "issues": []}], manifest=manifest)
            import_native_wave(root, tasks / "manifest.json", results, 1)
            binding, prepared = self.prepare(root, current)
            result = self.run_catalog(root, binding, prepared)
            self.assertFalse(result["bound_evidence_scan_complete"])
            self.assertEqual(result["state_counts"], {"unknown": 1})
            diagnostics = result["evidence_diagnostics"]["review_queue"]
            self.assertEqual(diagnostics[0]["checkpoint_route"], "translation_recovery")
            self.assertEqual(diagnostics[0]["queue_route"], "rewrite_retry")
            self.assertEqual(diagnostics[0]["ancestry_parent_route"], "escalation")
            counters = result["evidence_diagnostics"]["review_queue_counts"]
            self.assertEqual(counters["gates"], {"queue.ancestry.route": 1})
            self.assertEqual(counters["ancestry_edges"], {"rewrite_retry<-escalation": 1})
            self.assertEqual(counters["checkpoint_routes"], {"translation_recovery": 1})

    def test_native_recovery_exports_admitted_confirmation_with_preserved_history(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.model_policy import NATIVE_ROLE_ROUTES
        from game_l10n.native_pass import import_native_wave, prepare_native_tasks
        from game_l10n.native_review import REVIEW_STATE_KEY, _review_admission, _review_receipt_path
        from tests import write_semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            original = Segment("native", "Original", previous="Before", next="After")
            current = self.source(root, [original])
            candidate = replace(original, metadata={CANDIDATE_METADATA_KEY: {
                "text": "draft", "provider": "fixture", "generation": 1, "digest": stable_hash("draft")}})
            state = _bound_result(candidate)
            state.attempts = [AttemptRecord("review-rewrite", "native-rewrite", "error", candidate_generation=1)]
            state.metadata["target_language_risk"] = ["target_script_absent"]
            candidate = _pending_segment(candidate, state)
            _issue_review_queue(root, [candidate], "escalation", "original", {})
            parent = candidate.metadata[REVIEW_STATE_KEY]["queue_receipt"]
            candidate = _pending_segment(candidate, _bound_result(candidate))
            _issue_review_queue(root, [candidate], "rewrite", "recovery", {candidate.id: parent})
            parent = candidate.metadata[REVIEW_STATE_KEY]["queue_receipt"]
            parent_path = _review_receipt_path(root, parent)
            parent_bytes = parent_path.read_bytes()
            source = root / "recovery.json"
            source.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                          "segments": [asdict(candidate)]}), encoding="utf-8")
            tasks, results = root / "batches/recovery/tasks", root / "results"
            prepare_native_tasks(root, source, [candidate], tasks, min_records=1, max_records=1, max_workers=1,
                                 route_binding={"provider": NATIVE_ROLE_ROUTES["translation-fallback"],
                                                "model": "fixture/translation", "attempt": 1})
            manifest_path = tasks / "manifest.json"
            manifest = json.loads(manifest_path.read_bytes())
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": original.id, "status": "success", "text": "\ubc88\uc5ed", "issues": []}], manifest=manifest)
            import_native_wave(root, manifest_path, results, 1)
            receipts = set(parent_path.parent.glob("*.json"))
            binding, prepared = self.prepare(root, current)
            catalog = self.run_catalog(root, binding, prepared)
            self.assertEqual(catalog["state_counts"], {"existing_candidate": 1})
            self.assertEqual(set(parent_path.parent.glob("*.json")), receipts)
            continued = run_bound_history_candidates(root, binding, root / "review.json", root / "pending.json",
                binding_sha256=prepared["binding_sha256"],
                integrity={"target_language": "ko", "engine_controls": re.compile(r"\\[n]"), "glossary": []})
            queue = continued["existing_review_queues"]["judge"]
            recovered = read_segments(root / queue["input"])
            self.assertEqual(_review_admission(root, recovered, {}, stage="review", require_receipts=True)["routes"],
                             {"confirmation": 1})
            result = _bound_result(recovered[0])
            self.assertEqual((result.text, result.candidate_generation), ("\ubc88\uc5ed", 2))
            self.assertEqual(result.attempts, state.attempts)
            receipt = json.loads(_review_receipt_path(root, recovered[0].metadata[REVIEW_STATE_KEY]["queue_receipt"]).read_bytes())
            self.assertEqual(receipt["predecessor"], stable_hash(manifest))
            self.assertEqual(receipt["entries"][original.id]["parent"], parent)
            self.assertEqual(parent_path.read_bytes(), parent_bytes)
            self.assertEqual(continued["pending_targets"], 0)

    def test_queue_diagnostics_distinguish_signature_receipt_hash_and_ancestry(self):
        from game_l10n.native_review import REVIEW_STATE_KEY, _review_receipt_path

        cases = (
            ("signature", "queue.signature", "queue_signature"),
            ("hash", "queue.receipt.sha256", "receipt_hash"),
            ("ancestry", "queue.ancestry.route", "ancestry"),
            ("historical_fallback", "queue.ancestry.route", "ancestry"),
            ("ancestor_hash", "queue.ancestry.receipt.sha256", "receipt_hash"),
            ("unsafe_receipt", "queue.receipt.path", "receipt_path"),
        )
        for failure, gate, category in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                segment = Segment("PRIVATE_TARGET", "PRIVATE_SOURCE", previous="PRIVATE_CONTEXT")
                source = self.source(root, [segment, Segment("absent", "PRIVATE_ABSENT")])
                queue, row = self.queue(root, segment, "blocked", text="PRIVATE_CANDIDATE")
                key = row.metadata[REVIEW_STATE_KEY]["queue_receipt"]
                receipt_path = _review_receipt_path(root, key)
                expected_receipt = receipt_path.relative_to(root).as_posix()
                if failure == "signature":
                    row = replace(row, previous="PRIVATE_CHANGED_CONTEXT")
                elif failure == "hash":
                    receipt = json.loads(receipt_path.read_bytes())
                    receipt["predecessor"] = "PRIVATE_CHANGED_PREDECESSOR"
                    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                elif failure in {"ancestry", "ancestor_hash", "historical_fallback"}:
                    # A hash-valid child can still have an invalid ancestry edge.
                    row = replace(row, metadata={**row.metadata, REVIEW_STATE_KEY: {
                        name: value for name, value in row.metadata[REVIEW_STATE_KEY].items()
                        if name != "queue_receipt"}})
                    _issue_review_queue(root, [row], "judge_fallback", "fixture", {row.id: key})
                    child_key = row.metadata[REVIEW_STATE_KEY]["queue_receipt"]
                    child_path = _review_receipt_path(root, child_key)
                    if failure == "ancestry":
                        child = json.loads(child_path.read_bytes())
                        child["route"] = "confirmation"
                        child_key = stable_hash(child)
                        _review_receipt_path(root, child_key).write_text(json.dumps(child), encoding="utf-8")
                        row.metadata[REVIEW_STATE_KEY]["queue_receipt"] = child_key
                    elif failure == "historical_fallback":
                        ancestor_row, parent_key = row, key
                        for route in ("rewrite", "rewrite_retry"):
                            ancestor_row = _pending_segment(ancestor_row, _bound_result(ancestor_row))
                            _issue_review_queue(root, [ancestor_row], route, "fixture", {row.id: parent_key})
                            parent_key = ancestor_row.metadata[REVIEW_STATE_KEY]["queue_receipt"]
                        child = json.loads(child_path.read_bytes())
                        child["entries"][row.id]["parent"] = parent_key
                        child_key = stable_hash(child)
                        _review_receipt_path(root, child_key).write_text(json.dumps(child), encoding="utf-8")
                        row.metadata[REVIEW_STATE_KEY]["queue_receipt"] = child_key
                        expected_receipt = _review_receipt_path(root, parent_key).relative_to(root).as_posix()
                    else:
                        ancestor = json.loads(receipt_path.read_bytes())
                        ancestor["predecessor"] = "PRIVATE_CHANGED_PREDECESSOR"
                        receipt_path.write_text(json.dumps(ancestor), encoding="utf-8")
                else:
                    row.metadata[REVIEW_STATE_KEY]["queue_receipt"] = "../PRIVATE_UNSAFE_PATH"
                    expected_receipt = None
                queue.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                             "segments": [asdict(row)]}), encoding="utf-8")
                binding, prepared = self.prepare(root, source)
                details = ({"queue_route": "confirmation", "ancestry_child_route": "confirmation",
                            "ancestry_parent_route": "escalation", "allowed_parent_routes": ["rewrite", "rewrite_retry"]}
                           if failure == "ancestry" else
                           {"queue_route": "judge_fallback", "ancestry_child_route": "judge_fallback"}
                           if failure == "ancestor_hash" else
                           {"queue_route": "judge_fallback", "ancestry_child_route": "judge_fallback",
                            "ancestry_parent_route": "rewrite_retry", "allowed_parent_routes": [
                                "advisory_confirmation", "confirmation", "escalation", "judge_fallback"]}
                           if failure == "historical_fallback" else {})
                result = self.run_catalog(root, binding, prepared)
                self.assertEqual(result["issue_counts"]["unverified_review_queue"], 1)
                self.assertEqual(result["evidence_diagnostics"]["review_queue"], [{
                    "issue": "unverified_review_queue", "kind": "review_queue",
                    "path": queue.relative_to(root).as_posix(), "gate": gate, "category": category,
                    "receipt": expected_receipt, "row_index": 0, **details,
                }])
                counters = result["evidence_diagnostics"]["review_queue_counts"]
                self.assertEqual(counters["gates"], {gate: 1})
                self.assertEqual(counters["categories"], {category: 1})
                if failure == "ancestry":
                    self.assertEqual(counters["queue_routes"], {"confirmation": 1})
                    self.assertEqual(counters["ancestry_edges"], {"confirmation<-escalation": 1})
                elif failure == "historical_fallback":
                    self.assertEqual(counters["queue_routes"], {"judge_fallback": 1})
                    self.assertEqual(counters["ancestry_edges"], {"judge_fallback<-rewrite_retry": 1})
                self.assertFalse(result["bound_evidence_scan_complete"])
                self.assertEqual(self.states(result)[stable_hash("absent")]["state"], "unknown")
                self.assertNotIn("PRIVATE_", json.dumps(result["evidence_diagnostics"]))
                self.assertFalse(result["acceptance_or_approval_created"])

    def test_partial_invalid_queue_rows_keep_valid_candidates_and_unknown_absence(self):
        for suffix in (".json", ".jsonl"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                current = [Segment(name, "PRIVATE_SOURCE") for name in ("valid", "invalid", "absent")]
                source = self.source(root, current)
                queue, valid = self.queue(root, current[0], "mixed")
                _, invalid = self.queue(root, current[1], "other")
                (root / "batches/other/strong-input.json").unlink()
                invalid = replace(invalid, previous="PRIVATE_TAMPERED_CONTEXT")
                rows = [asdict(valid), {"PRIVATE_INVALID_FIELD": "PRIVATE_INVALID_VALUE"}, asdict(invalid)]
                if suffix == ".jsonl":
                    queue.unlink()
                    queue = queue.with_suffix(suffix)
                    queue.write_text("\n".join(json.dumps(row) for row in rows) + "\nPRIVATE_BAD_JSON\n",
                                     encoding="utf-8")
                else:
                    queue.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                                 "segments": rows}), encoding="utf-8")
                binding, prepared = self.prepare(root, source)
                result = self.run_catalog(root, binding, prepared)
                diagnostics = result["evidence_diagnostics"]["review_queue"]
                expected = {1: "queue.row", 2: "queue.signature"}
                if suffix == ".jsonl":
                    expected[3] = "queue.row"
                self.assertEqual({row["row_index"]: row["gate"] for row in diagnostics}, expected)
                self.assertTrue(all(row["path"] == queue.relative_to(root).as_posix() for row in diagnostics))
                self.assertEqual(result["issue_counts"]["unverified_review_queue"], 1)
                self.assertEqual(self.states(result)[stable_hash("valid")]["state"], "existing_candidate")
                self.assertEqual(self.states(result)[stable_hash("absent")]["state"], "unknown")
                self.assertFalse(result["bound_evidence_scan_complete"])
                self.assertNotIn("PRIVATE_", json.dumps(diagnostics))
                with patch("game_l10n.control_plane.require_control_plane_ready"):
                    continued = run_bound_history_candidates(
                        root, binding, root / "review.json", root / "pending.json",
                        binding_sha256=prepared["binding_sha256"],
                        integrity={"target_language": "ko", "engine_controls": re.compile(r"\\!"), "glossary": []})
                self.assertEqual(continued["evidence_diagnostics"]["review_queue"], diagnostics)
                self.assertEqual([row.id for row in read_segments(
                    root / continued["existing_review_queues"]["judge"]["input"])], ["valid"])
                self.assertEqual(read_segments(root / "pending.json"), [])
                self.assertEqual(continued["unproven_absence_targets"], 2)

    def test_acceptance_diagnostics_report_actual_gates_without_waiving_evidence(self):
        cases = (
            ("snapshot", ["binding.current_snapshot"]),
            ("hash", ["acceptance_receipt.sha256"]),
            ("content", ["acceptance_receipt.content"]),
            ("unsafe_path", ["acceptance_receipt.path"]),
        )
        for failure, gates in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                approved = Segment("approved", "PRIVATE_APPROVED_SOURCE")
                draft = Segment("draft", "PRIVATE_DRAFT_SOURCE")
                source = self.source(root, [approved, draft, Segment("absent", "PRIVATE_ABSENT")])
                reviewed = TranslationResult("approved", approved.source, "\ubc88\uc5ed", "reviewed",
                    candidate_generation=1, candidate_digest=stable_hash("\ubc88\uc5ed"), acceptance_authority="reviewer")
                accepted = TranslationResult("draft", draft.source, "\ud6c4\ubcf4", "accepted_unreviewed",
                    candidate_generation=1, candidate_digest=stable_hash("\ud6c4\ubcf4"), acceptance_authority="user_policy")
                _lock_review_approvals(root, [reviewed], contexts=[approved], provenance={"kind": "synthetic_fixture"})
                result_path = root / "export/package.json"
                write_results(result_path, [reviewed, accepted])
                receipt_path = root / "export/acceptance.json"
                receipt = {"schema": "parr0t.integrity-snapshot-user-acceptance.v1",
                           "inventory_fingerprint": "fixture", "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
                           "targets": {"draft": stable_hash(accepted.to_dict())}}
                receipt_path.write_text(json.dumps(receipt) if failure != "content" else '["PRIVATE_CONTENT"]',
                                        encoding="utf-8")
                package = {"schema": "parr0t.reviewed-text-package-input.v1", "result": "export/package.json",
                           "result_sha256": receipt["result_sha256"], "inventory_fingerprint": "fixture",
                           "reviewed": 1, "user_accepted": 1, "acceptance_receipt": {
                               "path": "export/acceptance.json", "sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest()}}
                if failure != "snapshot":
                    package["current_snapshot"] = True
                if failure == "hash":
                    package["acceptance_receipt"]["sha256"] = "0" * 64
                if failure == "unsafe_path":
                    package["acceptance_receipt"]["path"] = "../PRIVATE_OUTSIDE/acceptance.json"
                task = {"schema": "parr0t.data-plane-task.v1", "verified_partial_package": package}
                task["task_id"] = stable_hash(task)
                task_path = root / ".game-l10n/data-plane/fixture/task.json"
                task_path.parent.mkdir(parents=True)
                task_path.write_text(json.dumps(task), encoding="utf-8")
                # Both blockers must be independently actionable in the same report.
                queue = root / "batches/invalid/strong-input.json"
                queue.parent.mkdir(parents=True)
                queue.write_text("{}", encoding="utf-8")
                binding, prepared = self.prepare(root, source)
                result = self.run_catalog(root, binding, prepared)
                diagnostics = result["evidence_diagnostics"]["package_user_acceptance"]
                self.assertEqual(diagnostics, [{
                    "kind": "package_input", "path": task_path.relative_to(root).as_posix(),
                    "binding_field": "verified_partial_package", "result": "export/package.json",
                    "issue": "unverified_package_user_acceptance", "category": "package_user_acceptance",
                    "receipt": None if failure == "unsafe_path" else "export/acceptance.json",
                    "base_package": None, "mismatch_keys": gates,
                }])
                self.assertEqual(result["issue_counts"]["unverified_package_user_acceptance"], 1)
                self.assertEqual(result["issue_counts"]["unverified_review_queue"], 1)
                self.assertEqual(result["evidence_diagnostics"]["review_queue"][0]["gate"], "queue.schema")
                self.assertEqual(self.states(result)[stable_hash("approved")]["state"], "review_approved")
                self.assertEqual(self.states(result)[stable_hash("draft")]["state"], "unknown")
                self.assertEqual(self.states(result)[stable_hash("absent")]["state"], "unknown")
                self.assertFalse(result["bound_evidence_scan_complete"])
                self.assertFalse(result["acceptance_or_approval_created"])
                self.assertNotIn("PRIVATE_", json.dumps(result["evidence_diagnostics"]))


if __name__ == "__main__":
    unittest.main()
