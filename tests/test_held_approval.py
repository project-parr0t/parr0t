from dataclasses import asdict, replace
import json
from pathlib import Path
import re
import tempfile
import unittest

from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.formats import read_segments, read_translation_results, write_results
from game_l10n.held_approval import prepare_held_approval_confirmation
from game_l10n.models import AttemptRecord, Segment, TranslationResult
from game_l10n.native_review import (
    CANDIDATE_METADATA_KEY, _HELD_APPROVAL_CONFIRMATION, _approval_context,
    _bound_result, _issue_review_queue, _pending_segment, _review_approval_path,
    _review_approval_state, audit_review_approval_provenance, collect_native_review,
    collect_native_rewrite, measure_delivery_candidate_coverage,
)
from game_l10n.native_pass import import_native_wave, native_control_step
from game_l10n.native_runtime import configure_native_runtime
from game_l10n.store import stable_hash
from tests.test_native_pass import prepare_native_tasks, review_segment, write_semantic_result_rows


class HeldApprovalTests(unittest.TestCase):
    def fixture(self, root, *, calls=1, cap=3):
        establish_control_plane_entry(root)
        model, route = "fixture/reviewer", "native-fixture"
        configure_native_runtime(root, "codex", {route: model})
        config = {"routing": {"review_triagers": ["native-triager"], "reviewers": [route],
                             "review_attempt_limits": {route: cap}, "review_model_call_limits": {model: cap}}}
        (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
        segment = Segment("synthetic", "Original synthetic source", previous="Original neighbor")
        row = TranslationResult(segment.id, segment.source, "Synthetic candidate", "reviewed", translator="fixture-author",
            candidate_generation=4, candidate_digest=stable_hash("Synthetic candidate"), acceptance_authority="reviewer",
            attempts=[AttemptRecord("review-triage", route, "approved", model=model, ordinal=calls, candidate_generation=4)],
            metadata={"content_provenance_lineage": [{"model": "fixture/author"}]})
        accepted, source = root / "batches/legacy/accepted.json", root / "source.json"
        write_results(accepted, [row])
        source.write_text(json.dumps({"schema": "parr0t.context-qualified-workset.v1", "adjacency": "bound",
                                      "segments": [asdict(segment)]}), encoding="utf-8")
        receipt = _review_approval_path(root, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")
        return config, segment, row, accepted, source, receipt

    def prepare(self, root, config, source, accepted, **kwargs):
        return prepare_held_approval_confirmation(root, source, accepted, expected_records=1, config=config,
            target_language="en", engine_controls=re.compile(r"\\!"), glossary=[], **kwargs)

    def test_fresh_confirmation_preserves_history_and_does_not_upgrade_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config, segment, row, accepted, source, receipt = self.fixture(root)
            frozen = {path: path.read_bytes() for path in (accepted, source, receipt)}
            with self.assertRaisesRegex(ValueError, "REQUIRES_USER_REQUEST"):
                self.prepare(root, config, source, accepted)
            result = self.prepare(root, config, source, accepted, user_requested=True)
            self.assertEqual(result["queued"], 1)
            queue = root / result["inputs"][0]
            pending = read_segments(queue)
            snapshot = _bound_result(pending[0])
            self.assertEqual((snapshot.source, snapshot.text, snapshot.translator, snapshot.candidate_digest),
                             (row.source, row.text, row.translator, row.candidate_digest))
            self.assertEqual(snapshot.candidate_generation, 5)
            self.assertEqual(snapshot.attempts, row.attempts)
            self.assertEqual(snapshot.metadata["content_provenance_lineage"], row.metadata["content_provenance_lineage"])
            self.assertEqual(snapshot.metadata[_HELD_APPROVAL_CONFIRMATION]["original_result_sha256"], stable_hash(row.to_dict()))
            self.assertEqual(_approval_context(pending[0]), _approval_context(segment))
            repeated = self.prepare(root, config, source, accepted, user_requested=True)
            self.assertEqual((repeated["queued"], repeated["previously_prepared"], repeated["inputs"]), (0, 1, result["inputs"]))
            # A renamed output cannot turn the same initial confirmation into another attempt.
            with self.assertRaisesRegex(ValueError, "CONFIRMATION_ALREADY_BOUND"):
                prepare_native_tasks(root, queue, pending, root / "renamed", pass_kind="review", review_tier="strong",
                    route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            operation = result["operations"][0]
            tasks, results = root / operation["output"], root / "results"
            prepare_native_tasks(root, queue, pending, tasks, pass_kind="review", review_tier="strong",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": segment.id, "status": "success", "text": "OK", "issues": []}],
                manifest=json.loads((tasks / "manifest.json").read_bytes()))
            import_native_wave(root, tasks / "manifest.json", results, 1)
            collect_native_review(root, queue, tasks / "manifest.json", root / "collected", tier="strong", target_language="en")
            confirmed = read_translation_results(root / "collected/accepted.json")[0]
            self.assertEqual(confirmed.attempts[:-1], row.attempts)
            self.assertEqual(confirmed.attempts[-1].model, "fixture/reviewer")
            self.assertEqual(confirmed.candidate_generation, 5)
            self.assertEqual(_review_approval_state(root, confirmed, segment=segment)[0], "valid")
            self.assertEqual(_review_approval_state(root, row, segment=segment)[0], "legacy_context_held")
            self.assertEqual({path: path.read_bytes() for path in frozen}, frozen)

    def test_same_model_role_review_reconstructs_without_inventing_advisory_policy(self):
        from game_l10n.held_approval import audit_preserved_held_alternatives

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config, segment, original, accepted, source, receipt = self.fixture(root)
            original.metadata["content_provenance_lineage"] = [{"model": "fixture/reviewer"}]
            write_results(accepted, [original])
            frozen = {path: path.read_bytes() for path in (accepted, source, receipt)}
            prepared = self.prepare(root, config, source, accepted, user_requested=True)
            self.assertEqual(prepared["queued"], 1)
            queue = root / prepared["inputs"][0]
            pending = read_segments(queue)
            tasks, results = root / prepared["operations"][0]["output"], root / "results"
            prepare_native_tasks(root, queue, pending, tasks, pass_kind="review", review_tier="strong",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            manifest = tasks / "manifest.json"
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": segment.id, "status": "success", "text": "OK", "issues": []}],
                manifest=json.loads(manifest.read_bytes()))
            import_native_wave(root, manifest, results, 1)
            collect_native_review(root, queue, manifest, root / "collected", tier="strong", target_language="en")
            confirmed = read_translation_results(root / "collected/accepted.json")[0]
            new_receipt = _review_approval_path(root, confirmed.segment_id, confirmed.source,
                                               confirmed.candidate_generation, confirmed.candidate_digest)
            new_receipt.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")
            measured = audit_review_approval_provenance(root, [confirmed], [segment],
                lineage_manifests=[manifest], routing=config["routing"])
            self.assertEqual(measured["counts"], {"original_review_context_proven": 1})
            self.assertEqual(measured["original_proof_failure_counts"], {})
            alternatives = audit_preserved_held_alternatives(root, [original], [confirmed], [segment],
                lineage_manifests=[manifest], routing=config["routing"], target_language="en",
                engine_controls=re.compile(r"\\!"), glossary=[])
            self.assertEqual(alternatives["independently_validated_different_candidate_alternative_targets"], 1)
            self.assertFalse(alternatives["original_held_authority_changed"])
            self.assertEqual({path: path.read_bytes() for path in frozen}, frozen)

    def test_exact_aggregate_ceiling_and_distinct_packaged_scope_stay_held(self):
        for case in ("ceiling", "packaged", "same-model"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                config, _, row, accepted, source, receipt = self.fixture(root)
                if case == "ceiling":
                    row.attempts.extend([
                        AttemptRecord("review-rewrite", "native-fixture", "success", model="fixture/reviewer", candidate_generation=2),
                        AttemptRecord("review", "native-fixture", "approved", model="fixture/reviewer", candidate_generation=4),
                    ])
                elif case == "packaged":
                    row.metadata["packaged_draft_review"] = {"model": "fixture/reviewer", "provider": "native-fixture", "max_calls": 3}
                elif case == "same-model":
                    row.metadata["content_provenance_lineage"] = [{"model": "fixture/reviewer"}]
                    config["routing"]["review_candidate_model_routes"] = {"fixture/reviewer": "native-fixture"}
                write_results(accepted, [row])
                result = self.prepare(root, config, source, accepted, user_requested=True)
                reason = {"ceiling": "held_configured_calls_exhausted", "packaged": "held_distinct_review_scope",
                          "same-model": "held_configured_route_advisory"}[case]
                self.assertEqual(result["counts"], {reason: 1})
                self.assertEqual(result["inputs"], [])
                self.assertEqual(config["routing"]["review_model_call_limits"], {"fixture/reviewer": 3})

    def test_held_candidate_is_evidence_not_untranslated_absence(self):
        from game_l10n.coverage import save_inventory_attestation
        from tests.test_coverage import write_inventory

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            _, segment, _, _, _, receipt = self.fixture(root)
            primary, independent = root / "primary.json", root / "independent.json"
            for path, method in ((primary, "primary"), (independent, "independent")):
                write_inventory(path, method, [asdict(segment)], declared_complete=True)
            save_inventory_attestation(root, primary, independent)
            original = receipt.read_bytes()
            measured = measure_delivery_candidate_coverage(root, primary, target_language="en", glossary=[], engine_controls=re.compile(r"\\!"))
            self.assertEqual(measured["held_review_approval_positions"], 1)
            self.assertEqual(measured["positions_without_bound_evidence"], 0)
            self.assertEqual(measured["immutable_review_approval_positions"], 0)
            self.assertFalse(measured["semantic_workset_authorized"])
            self.assertEqual(receipt.read_bytes(), original)

    def test_sealed_split_alternatives_recover_exact_results_not_mismatches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segments = [_pending_segment(item, _bound_result(item)) for item in
                        [review_segment(f"synthetic-{i}", "Synthetic source", "Synthetic candidate") for i in range(3)]]
            _issue_review_queue(root, segments, "escalation", "synthetic", {})
            source = root / "source.json"
            source.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                          "segments": [asdict(item) for item in segments]}), encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, segments, tasks, pass_kind="review", review_tier="strong", max_records=3, max_workers=1)
            native_control_step(root, tasks / "manifest.json", results)
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": item.id, "status": "success" if i == 0 else "refused", "text": "OK" if i == 0 else ""}
                for i, item in enumerate(segments)])
            split = native_control_step(root, tasks / "manifest.json", results)
            while split["action"] == "dispatch_isolated_wave_relay":
                relay = json.loads((root / split["relay"]["dispatch"]).read_bytes())
                for binding in relay["task_bindings"]:
                    records = [json.loads(line) for line in (root / binding["task"]).read_text().splitlines()]
                    write_semantic_result_rows(root / binding["result"], [
                        {"target_id": item["target_id"], "status": "success", "text": "OK"} for item in records])
                split = native_control_step(root, tasks / "manifest.json", results)
            collect_native_review(root, source, tasks / "manifest.json", root / "collected", tier="strong", target_language="en")
            rows = read_translation_results(root / "collected/accepted.json")
            originals = {}
            for row in rows:
                path = _review_approval_path(root, row.segment_id, row.source, row.candidate_generation, row.candidate_digest)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")
                originals[path] = path.read_bytes()
            measured = audit_review_approval_provenance(root, rows, segments, lineage_manifests=[tasks / "manifest.json"], routing={})
            self.assertEqual(measured["counts"], {"original_review_context_proven": 3})
            self.assertGreater(measured["original_manifests_validated"], 1)
            mismatched = replace(rows[-1], attempts=[replace(rows[-1].attempts[-1], model="fixture/never-called")])
            measured = audit_review_approval_provenance(root, [mismatched], segments, lineage_manifests=[tasks / "manifest.json"], routing={})
            self.assertEqual(measured["counts"], {"held_unprovable_original_context": 1})
            from game_l10n.held_approval import audit_preserved_held_alternatives
            alternatives = audit_preserved_held_alternatives(
                root, [mismatched], [rows[-1]], segments, lineage_manifests=[tasks / "manifest.json"], routing={},
                target_language="en", engine_controls=re.compile(r"\\!"), glossary=[])
            self.assertEqual(alternatives["independently_validated_exact_candidate_alternative_targets"], 1)
            self.assertFalse(alternatives["original_held_authority_changed"])
            rejected = audit_preserved_held_alternatives(
                root, [mismatched], [mismatched], segments, lineage_manifests=[tasks / "manifest.json"], routing={},
                target_language="en", engine_controls=re.compile(r"\\!"), glossary=[])
            self.assertEqual(rejected["targets_without_validated_alternative"], 1)
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_cli_accepts_attested_context_workset_subset_and_rejects_mismatched_source(self):
        import argparse
        import contextlib
        import io
        from unittest.mock import patch
        from game_l10n.cli import cmd_prepare_held_approval_confirmation
        from game_l10n.coverage import save_inventory_attestation
        from game_l10n.errors import ConfigurationError
        from tests.test_coverage import write_inventory

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config, segment, row, accepted, source, _ = self.fixture(root)
            config["coverage"] = {"require_independent_inventory": True}
            (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            (root / "context").mkdir(parents=True, exist_ok=True)
            (root / "context/glossary.json").write_text("[]", encoding="utf-8")
            extra = Segment("synthetic-extra", "Other inventory entry")
            primary, independent = root / "primary.json", root / "independent.json"
            for path, method in ((primary, "primary"), (independent, "independent")):
                write_inventory(path, method, [asdict(segment), asdict(extra)], declared_complete=True)
            save_inventory_attestation(root, primary, independent)

            args = argparse.Namespace(
                workspace=str(root),
                input="source.json",
                accepted="batches/legacy/accepted.json",
                records=1,
                lineage_manifest=[],
                user_requested=True,
            )
            with patch("game_l10n.cli.load_config", return_value=config), \
                    patch("game_l10n.cli.require_sdk_activation", return_value={"status": "selected"}), \
                    patch("game_l10n.cli.language_binding", return_value={"target_language": "en"}), \
                    patch("game_l10n.cli._reviewed_text_engine_controls", return_value=re.compile(r"\\!")):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code = cmd_prepare_held_approval_confirmation(args)
                self.assertEqual(code, 0)
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["queued"], 1)

                bad_source = root / "bad-source.json"
                bad_seg = replace(segment, source="Tampered source text")
                bad_source.write_text(json.dumps({
                    "schema": "parr0t.context-qualified-workset.v1",
                    "adjacency": "bound",
                    "segments": [asdict(bad_seg)],
                }), encoding="utf-8")
                bad_args = argparse.Namespace(**{**vars(args), "input": "bad-source.json"})
                with self.assertRaisesRegex(ConfigurationError, "E_HELD_APPROVAL_CONFIRMATION_SCOPE"):
                    cmd_prepare_held_approval_confirmation(bad_args)

                unknown_source = root / "unknown-source.json"
                unknown_seg = Segment("not-in-primary", segment.source)
                unknown_source.write_text(json.dumps({
                    "schema": "parr0t.context-qualified-workset.v1",
                    "adjacency": "bound",
                    "segments": [asdict(unknown_seg)],
                }), encoding="utf-8")
                unknown_args = argparse.Namespace(**{**vars(args), "input": "unknown-source.json"})
                with self.assertRaisesRegex(ConfigurationError, "E_HELD_APPROVAL_CONFIRMATION_SCOPE"):
                    cmd_prepare_held_approval_confirmation(unknown_args)

    def test_bumps_past_existing_v1_receipts_and_supersedes_colliding_enrollment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config, segment, row, accepted, source, _ = self.fixture(root)
            gen5_receipt = _review_approval_path(root, row.segment_id, row.source, 5, row.candidate_digest)
            gen5_receipt.parent.mkdir(parents=True, exist_ok=True)
            gen5_receipt.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")

            # Seed an undispatchable pre-fix gen=5 enrollment in enrollments.json without manifest.json.
            old_row = replace(row, candidate_generation=5)
            old_cand = {"text": row.text, "generation": 5, "digest": row.candidate_digest, "provider": row.translator,
                        "content_provenance_lineage": row.metadata["content_provenance_lineage"]}
            old_seg = _pending_segment(replace(segment, metadata={**segment.metadata, CANDIDATE_METADATA_KEY: old_cand}), old_row)
            old_input = root / ".game-l10n/native/held-approval-confirmations/pre-fix/input.json"
            old_input.parent.mkdir(parents=True, exist_ok=True)
            old_input.write_text(json.dumps({"schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                                             "segments": [asdict(old_seg)]}), encoding="utf-8")
            ledger_path = root / ".game-l10n/native/held-approval-confirmations/enrollments.json"
            original_receipt = _review_approval_path(root, row.segment_id, row.source, 4, row.candidate_digest)
            ledger_path.write_text(json.dumps({
                original_receipt.stem: {
                    "binding": "stale-colliding-binding",
                    "input": old_input.relative_to(root).as_posix(),
                    "operation": {"input": old_input.relative_to(root).as_posix(),
                                  "output": ".game-l10n/native/held-approval-confirmations/pre-fix/pass",
                                  "native_provider": "native-fixture", "model": "fixture/reviewer",
                                  "pass_kind": "review", "review_tier": "strong"},
                }
            }), encoding="utf-8")

            result = self.prepare(root, config, source, accepted, user_requested=True)
            self.assertEqual(result["queued"], 1)
            queue = root / result["inputs"][0]
            pending = read_segments(queue)
            snapshot = _bound_result(pending[0])
            self.assertEqual(snapshot.candidate_generation, 6)

            tasks, results = root / result["operations"][0]["output"], root / "results"
            prepare_native_tasks(root, queue, pending, tasks, pass_kind="review", review_tier="strong",
                route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": segment.id, "status": "success", "text": "OK", "issues": []}],
                manifest=json.loads((tasks / "manifest.json").read_bytes()))
            import_native_wave(root, tasks / "manifest.json", results, 1)
            collect_native_review(root, queue, tasks / "manifest.json", root / "collected", tier="strong", target_language="en")
            confirmed = read_translation_results(root / "collected/accepted.json")[0]
            self.assertEqual(confirmed.candidate_generation, 6)
            self.assertEqual(_review_approval_state(root, confirmed, segment=segment)[0], "valid")

            # Changing binding on a valid, non-colliding gen=6 enrollment must still raise.
            configure_native_runtime(root, "codex", {"native-fixture": "fixture/reviewer", "native-other": "fixture/other-reviewer"})
            config["routing"]["reviewers"] = ["native-other"]
            with self.assertRaisesRegex(ValueError, "CONFIRMATION_ALREADY_BOUND"):
                self.prepare(root, config, source, accepted, user_requested=True)

    def test_re_enrolls_non_colliding_siblings_out_of_poisoned_mixed_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config, seg1, row1, _, _, receipt1 = self.fixture(root)
            seg2 = Segment("synthetic-2", "Second synthetic source", previous="Original neighbor")
            row2 = TranslationResult(
                seg2.id, seg2.source, "Second synthetic candidate", "reviewed", translator="fixture-author",
                candidate_generation=4, candidate_digest=stable_hash("Second synthetic candidate"), acceptance_authority="reviewer",
                attempts=[AttemptRecord("review-triage", "native-fixture", "approved", model="fixture/reviewer", ordinal=1, candidate_generation=4)],
                metadata={"content_provenance_lineage": [{"model": "fixture/author"}]},
            )
            receipt2 = _review_approval_path(root, row2.segment_id, row2.source, 4, row2.candidate_digest)
            receipt2.parent.mkdir(parents=True, exist_ok=True)
            receipt2.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")

            accepted = root / "batches/legacy/accepted.json"
            source = root / "source.json"
            write_results(accepted, [row1, row2])
            source.write_text(json.dumps({"schema": "parr0t.context-qualified-workset.v1", "adjacency": "bound",
                                          "segments": [asdict(seg1), asdict(seg2)]}), encoding="utf-8")

            # Seed an unstarted mixed cohort at gen=5 where seg1 subsequently collides with a gen=5 v1 receipt.
            first = prepare_held_approval_confirmation(
                root, source, accepted, expected_records=2, config=config,
                target_language="en", engine_controls=re.compile(r"\\!"), glossary=[], user_requested=True,
            )
            mixed_input_rel = first["inputs"][0]
            gen5_receipt = _review_approval_path(root, row1.segment_id, row1.source, 5, row1.candidate_digest)
            gen5_receipt.parent.mkdir(parents=True, exist_ok=True)
            gen5_receipt.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")

            result = prepare_held_approval_confirmation(
                root, source, accepted, expected_records=2, config=config,
                target_language="en", engine_controls=re.compile(r"\\!"), glossary=[], user_requested=True,
            )
            self.assertEqual(len(result["operations"]), 1)
            self.assertNotEqual(result["inputs"][0], mixed_input_rel)
            queue = root / result["inputs"][0]
            pending = read_segments(queue)
            self.assertEqual([_bound_result(s).candidate_generation for s in pending], [6, 5])
            tasks = root / result["operations"][0]["output"]
            prepare_native_tasks(root, queue, pending, tasks, pass_kind="review", review_tier="strong",
                                 route_binding={"provider": "native-fixture", "model": "fixture/reviewer", "attempt": 1})

    def test_collect_native_rewrite_skips_colliding_v1_receipts_only(self):
        from game_l10n.native_review import _lock_review_approvals, _review_queue_parents

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            establish_control_plane_entry(root)
            model, route, rewrite_route = "fixture/reviewer", "native-fixture", "native-rewrite"
            configure_native_runtime(root, "codex", {
                route: model,
                rewrite_route: model,
                "native-triager": "fixture/triager",
            })
            routing = {
                "translators": [rewrite_route],
                "review_triagers": ["native-triager"],
                "reviewers": [route],
                "rewriters": [rewrite_route],
                "review_attempt_limits": {route: 3},
                "review_model_call_limits": {model: 3},
            }
            (root / "game-l10n.json").write_text(json.dumps({"routing": routing}), encoding="utf-8")

            def make_flagged(seg_id, source_text, initial_text):
                base = review_segment(seg_id)
                base = replace(
                    base,
                    source=source_text,
                    metadata={
                        **base.metadata,
                        CANDIDATE_METADATA_KEY: {
                            **base.metadata[CANDIDATE_METADATA_KEY],
                            "text": initial_text,
                            "generation": 1,
                            "digest": stable_hash(initial_text),
                        },
                    },
                )
                res = _bound_result(base)
                res.attempts = [AttemptRecord("review", route, "rewrite", model=model, ordinal=1, candidate_generation=1)]
                res.metadata["rewrite_issues"] = ["meaning"]
                return _pending_segment(base, res), res

            seg_v1, res_v1 = make_flagged("collide-v1", "Source v1", "Initial v1")
            seg_v2, res_v2 = make_flagged("keep-v2", "Source v2", "Initial v2")
            seg_v1 = replace(seg_v1, next=seg_v2.source)
            seg_v2 = replace(seg_v2, previous=seg_v1.source)
            flagged = [seg_v1, seg_v2]
            _issue_review_queue(root, flagged, "escalation", "fixture-triage", {})
            parents = _review_queue_parents(flagged)
            flagged = [_pending_segment(seg_v1, res_v1), _pending_segment(seg_v2, res_v2)]
            _issue_review_queue(root, flagged, "rewrite", "fixture-review", parents)

            source, tasks, results = root / "source.jsonl", root / "tasks", root / "results"
            source.write_text("".join(json.dumps(asdict(s)) + "\n" for s in flagged), encoding="utf-8")
            prepare_native_tasks(
                root,
                source,
                flagged,
                tasks,
                pass_kind="rewrite",
                route_binding={"provider": rewrite_route, "model": model, "attempt": 1},
            )
            results.mkdir()
            write_semantic_result_rows(
                results / "task-0001.jsonl",
                [
                    {"target_id": seg_v1.id, "status": "success", "text": "Rewritten v1", "issues": []},
                    {"target_id": seg_v2.id, "status": "success", "text": "Rewritten v2", "issues": []},
                ],
                manifest=json.loads((tasks / "manifest.json").read_bytes()),
            )
            import_native_wave(root, tasks / "manifest.json", results, 1)

            v1_receipt = _review_approval_path(root, seg_v1.id, seg_v1.source, 2, stable_hash("Rewritten v1"))
            v1_receipt.parent.mkdir(parents=True, exist_ok=True)
            v1_receipt.write_text('{"schema":"parr0t.native-review-approval.v1"}', encoding="utf-8")
            v1_bytes = v1_receipt.read_bytes()

            v2_result = TranslationResult(
                seg_v2.id,
                seg_v2.source,
                "Rewritten v2",
                "reviewed",
                translator="fixture-author",
                candidate_generation=2,
                candidate_digest=stable_hash("Rewritten v2"),
                acceptance_authority="reviewer",
            )
            _lock_review_approvals(
                root,
                [v2_result],
                contexts=[seg_v2],
                provenance={"kind": "native_strong_review", "review_tier": "strong"},
            )

            collected = root / "collected"
            summary = collect_native_rewrite(root, source, tasks / "manifest.json", collected)
            self.assertEqual(summary["confirmation_pending"], 2)
            self.assertEqual(v1_receipt.read_bytes(), v1_bytes)

            queued = {s.id: s for s in read_segments(collected / "confirmation-input.jsonl")}
            self.assertEqual(_bound_result(queued[seg_v1.id]).candidate_generation, 3)
            self.assertEqual(_bound_result(queued[seg_v2.id]).candidate_generation, 2)

            confirm_tasks = root / "confirm-tasks"
            prepare_native_tasks(
                root,
                collected / "confirmation-input.jsonl",
                [queued[seg_v1.id]],
                confirm_tasks,
                pass_kind="review",
                review_tier="strong",
                route_binding={"provider": route, "model": model, "attempt": 1},
            )



