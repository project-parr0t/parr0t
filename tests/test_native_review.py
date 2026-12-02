from __future__ import annotations

import json
import tempfile
import unittest
import time
from types import SimpleNamespace
from unittest.mock import patch
from dataclasses import asdict
from pathlib import Path

from game_l10n.formats import read_segments, read_translation_results
from game_l10n.native_pass import import_native_wave
from game_l10n.native_review import collect_native_review
from tests.test_native_pass import review_segment, prepare_native_tasks, write_semantic_result_rows
from game_l10n.orchestrator import OrchestratorConfig


class NativeReviewTests(unittest.TestCase):
    def test_additional_fallback_is_one_call_and_only_for_the_bound_candidate(self):
        from dataclasses import replace
        from game_l10n.models import AttemptRecord
        from game_l10n.native_pass import _load_task_manifest, _native_review_call_budget
        from game_l10n.native_review import _bound_result, _pending_segment
        from game_l10n.review_policy import _record_additional_fallback_review

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            provider, model = "native-review-fallback", "fixture/exact"
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "reviewers": ["native-sol", provider], "review_attempt_limits": {provider: 2},
            }}), encoding="utf-8")
            segment = review_segment("held")
            result = _bound_result(segment)
            result.attempts = [AttemptRecord("review", provider, "rewrite", ordinal=ordinal, model=model)
                               for ordinal in (1, 2)]
            source = root / "held.jsonl"
            source.write_text(json.dumps(asdict(_pending_segment(segment, result))) + "\n", encoding="utf-8")
            segments = read_segments(source)
            output = _record_additional_fallback_review(root, segments, provider, model)
            ordinary = root / "ordinary"
            for dest in (output, ordinary):
                prepare_native_tasks(root, source, segments, dest, pass_kind="review", review_tier="strong",
                                     route_binding={"provider": provider, "model": model, "attempt": 1})
            scoped_path, ordinary_path = output / "manifest.json", ordinary / "manifest.json"
            scoped = _load_task_manifest(root, scoped_path)
            self.assertEqual(_native_review_call_budget(root, scoped_path, scoped), 1)
            self.assertEqual(_native_review_call_budget(root, ordinary_path, _load_task_manifest(root, ordinary_path)), 0)
            with self.assertRaisesRegex(ValueError, "APPROVAL_INVALID"):
                _native_review_call_budget(root, ordinary_path, scoped)
            with self.assertRaisesRegex(ValueError, "SCOPE_IMMUTABLE"):
                _record_additional_fallback_review(root, [replace(segments[0], source="different")], provider, model)

    def test_additional_rewrite_cannot_be_reissued_for_a_changed_candidate(self):
        from dataclasses import replace
        from game_l10n.native_pass import _load_task_manifest
        from game_l10n.review_policy import _additional_fallback_review_budget, _record_additional_fallback_review

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            provider, model = "native-rewrite", "fixture/exact"
            source = root / "held.jsonl"
            source.write_text(json.dumps(asdict(review_segment("held"))) + "\n", encoding="utf-8")
            segments = read_segments(source)
            out = _record_additional_fallback_review(root, segments, provider, model, pass_kind="rewrite")
            prepare_native_tasks(root, source, segments, out, pass_kind="rewrite",
                                 route_binding={"provider": provider, "model": model, "attempt": 1})
            manifest_path = out / "manifest.json"
            manifest = _load_task_manifest(root, manifest_path)
            self.assertEqual(_additional_fallback_review_budget(root, manifest_path, manifest), 1)
            with self.assertRaisesRegex(ValueError, "SCOPE_IMMUTABLE"):
                _record_additional_fallback_review(
                    root, [replace(segments[0], source="changed")], provider, model, pass_kind="rewrite",
                )

    def test_explicit_review_budget_does_not_reset_when_candidate_generation_advances(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes
        segment = review_segment("same-task-new-candidate")
        result = _bound_result(segment)
        result.attempts = [
            AttemptRecord("review", "configured", "rewrite", ordinal=3,
                          model="fixture/exact", candidate_generation=0, operational=False),
        ]
        groups = partition_native_review_routes(
            [_pending_segment(segment, result)], ["configured"], stage="review",
            route_models={"configured": "fixture/exact"}, attempt_limits={"configured": 3},
        )
        self.assertEqual(list(groups), [""])

    def test_authorized_alternate_judge_only_reviews_that_models_translations(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes
        fallback, alternate = "native-fallback", "native-alternate"
        author, judge = "fixture/author", "fixture/judge"
        direct = review_segment("ordinary")
        routed = review_segment("requires-independent-judge")
        routed.metadata["_parr0t_candidate"]["content_provenance_lineage"] = [
            {"model": judge}, {"model": author},
        ]
        policy = {"route_models": {fallback: author, alternate: judge},
                  "candidate_model_routes": {author: alternate}, "attempt_limits": {alternate: 2}}
        groups = partition_native_review_routes([direct, routed], [fallback], stage="review", **policy)
        self.assertEqual(groups, {fallback: [direct], alternate: [routed]})
        self.assertEqual(partition_native_review_routes([routed], [alternate], stage="review-triage", **policy),
                         {alternate: [routed]})
        result = _bound_result(routed)
        result.attempts = [
            AttemptRecord("review", alternate, "rewrite", model=judge, ordinal=i,
                          candidate_generation=result.candidate_generation)
            for i in (1, 2)
        ]
        self.assertEqual(list(partition_native_review_routes(
            [_pending_segment(routed, result)], [fallback], stage="review", **policy)), [""])

    def test_new_exact_model_under_same_role_is_not_suppressed_by_old_failure_or_rewrite(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes
        segment = review_segment("changed-model")
        result = _bound_result(segment)
        result.attempts = [
            AttemptRecord("review", "configured-role", "error", ordinal=ordinal,
                          model="fixture/old", candidate_generation=1)
            for ordinal in (1, 2)
        ]
        groups = partition_native_review_routes(
            [_pending_segment(segment, result)], ["configured-role"], stage="review",
            route_models={"configured-role": "fixture/new"},
            attempt_limits={"configured-role": 2},
        )
        self.assertEqual(list(groups), ["configured-role"])
        result.attempts = [AttemptRecord(
            "review-rewrite", "configured-role", "success", model="fixture/old", candidate_generation=1,
        )]
        groups = partition_native_review_routes(
            [_pending_segment(segment, result)], ["configured-role"], stage="review-rewrite",
            route_models={"configured-role": "fixture/new"},
        )
        self.assertEqual(list(groups), ["configured-role"])

    def test_language_noop_allows_one_repair_without_reopening_other_rewrites(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes

        segments = []
        for key in ("language-noop", "ordinary-noop", "repair-already-attempted"):
            segment = review_segment(key, candidate="visible untranslated words")
            result = _bound_result(segment)
            result.attempts = [
                AttemptRecord("review-rewrite", "native-rewrite", "success", candidate_generation=1),
                AttemptRecord("review", "native-fallback", "approved", candidate_generation=1),
            ]
            if key != "ordinary-noop":
                result.metadata["target_language_risk"] = ["target_script_absent"]
            if key == "repair-already-attempted":
                result.attempts.append(AttemptRecord("review-rewrite", "native-rewrite", "error",
                                                     candidate_generation=1))
            segments.append(_pending_segment(segment, result))
        groups = partition_native_review_routes(segments, ["native-rewrite"], stage="review-rewrite")
        self.assertEqual({k: [s.id for s in v] for k, v in groups.items()},
                         {"native-rewrite": ["language-noop"],
                          "": ["ordinary-noop", "repair-already-attempted"]})

    def test_mixed_pending_routes_partition_by_configured_policy_not_model_name(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes
        routes = ["native-sol", "native-configured", "external-configured"]
        segments = []
        for name, attempts in (("primary", []), ("secondary", [("native-sol", "error")]),
                               ("external", [("native-sol", "error"), ("native-configured", "error")]),
                               ("exhausted", [(route, "error") for route in routes])):
            segment = review_segment(name)
            result = _bound_result(segment)
            result.attempts = [AttemptRecord("review", route, status, candidate_generation=1)
                               for route, status in attempts]
            segments.append(_pending_segment(segment, result))
        groups = partition_native_review_routes(segments, routes, stage="review")
        self.assertEqual(list(groups), [*routes, ""])
        self.assertEqual([[s.id for s in group] for group in groups.values()],
                         [["primary"], ["secondary"], ["external"], ["exhausted"]])
        segment = review_segment("configured-four-calls")
        result = _bound_result(segment)
        result.attempts = [AttemptRecord("review", "native-sol", "rewrite", ordinal=3,
                                        candidate_generation=1)]
        groups = partition_native_review_routes(
            [_pending_segment(segment, result)], routes, stage="review",
            attempt_limits={"native-sol": 4},
        )
        self.assertEqual(list(groups), ["native-sol"])

    def test_completed_review_cohort_progresses_while_sibling_wave_is_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            segments = [review_segment("ready"), review_segment("pending")]
            source.write_text("".join(json.dumps(asdict(s)) + "\n" for s in segments))
            segments = read_segments(source)
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(
                root, source, segments, tasks, pass_kind="review",
                max_records=1, max_workers=1,
                route_binding={"provider": "native-configured", "model": "exact-model", "attempt": 1},
            )
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [{
                "target_id": "ready", "status": "success", "text": "OK",
                "provider": "native-configured",
            }])
            import_native_wave(root, tasks / "manifest.json", results, 1)
            summary = collect_native_review(
                root, source, tasks / "manifest.json", root / "collected", tier="strong"
            )
            self.assertEqual(summary["accepted"], 1)
            self.assertEqual(summary["awaiting"], 1)
            self.assertFalse(summary["complete"])
            self.assertEqual([s.id for s in read_segments(root / "collected/awaiting-input.jsonl")],
                             ["pending"])
            approved = read_translation_results(root / "collected/accepted.json")[0]
            self.assertEqual(approved.reviewer, "native-configured")
            self.assertEqual(approved.attempts[0].model, "exact-model")
            accepted_bytes = (root / "collected/accepted.json").read_bytes()
            self.assertEqual(collect_native_review(
                root, source, tasks / "manifest.json", root / "collected", tier="strong"
            ), summary)
            self.assertEqual((root / "collected/accepted.json").read_bytes(), accepted_bytes)
            self.assertEqual(len(approved.attempts), 1)

    def test_delivery_preserves_failures_and_only_includes_pending_when_authorized(self):
        from game_l10n.models import AttemptRecord, TranslationResult
        from game_l10n.formats import write_results
        from game_l10n.native_review import (_bound_result, _pending_segment,
                                             materialize_delivery_candidates)
        from game_l10n.store import stable_hash
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = [review_segment(k) for k in ["approved", "pending", "missing"]]
            source = root / "source.jsonl"
            source.write_text("\n".join(json.dumps(asdict(s)) for s in segments)+"\n")
            approved = TranslationResult("approved", "S", "T", "reviewed",
                attempts=[AttemptRecord("review", "native-sol", "approved", candidate_generation=1)],
                candidate_generation=1, candidate_digest=stable_hash("T"), acceptance_authority="reviewer")
            write_results(root / "approved.json", [approved])
            pending = _bound_result(segments[1])
            pending.attempts = [AttemptRecord("review", "native-sol", "rewrite", candidate_generation=1)]
            (root / "pending.jsonl").write_text(json.dumps(asdict(_pending_segment(segments[1], pending)))+"\n")
            (root / "failures.jsonl").write_text(json.dumps(asdict(segments[2]))+"\n")
            default_args = (
                root, source, root / "approved.json", [root / "pending.jsonl"],
                root / "failures.jsonl", root / "delivery-default.json",
            )
            authorized_args = (
                root, source, root / "approved.json", [root / "pending.jsonl"],
                root / "failures.jsonl", root / "delivery-authorized.json",
            )
            with patch("game_l10n.native_review.require_inventory_attestation"):
                default_summary = materialize_delivery_candidates(*default_args)
                summary = materialize_delivery_candidates(
                    *authorized_args, include_unreviewed=True
                )
                cached = materialize_delivery_candidates(
                    *authorized_args, include_unreviewed=True
                )
            self.assertEqual(
                (
                    default_summary["included"],
                    default_summary["reviewed"],
                    default_summary["included_unreviewed"],
                    default_summary["translation_failed"],
                    default_summary["source_preserved_total"],
                ),
                (2, 1, 0, 1, 1),
            )
            default_rows = read_translation_results(root / "delivery-default.json")
            self.assertEqual(
                [row.status for row in default_rows],
                ["reviewed", "source_preserved"],
            )
            self.assertEqual(default_rows[1].text, default_rows[1].source)
            self.assertEqual(default_rows[1].acceptance_authority, "route_exhaustion")
            self.assertEqual(
                (
                    summary["reviewed"],
                    summary["included_unreviewed"],
                    summary["translation_failed"],
                    summary["integrity_rejected"],
                ),
                (1, 1, 1, 0),
            )
            self.assertFalse(summary["cached"])
            self.assertTrue(cached["cached"])
            rows = read_translation_results(root / "delivery-authorized.json")
            self.assertEqual(
                [row.status for row in rows],
                ["reviewed", "accepted_unreviewed", "source_preserved"],
            )
            self.assertEqual(rows[1].attempts[-1].status, "rewrite")
            self.assertEqual(rows[1].acceptance_authority, "user_policy")
            self.assertEqual(rows[1].candidate_generation, 1)
            self.assertEqual(rows[1].metadata["delivery_review_status"], "not_approved")
            self.assertEqual(rows[2].text, rows[2].source)
            self.assertEqual(rows[2].resolution_code, "source_preserved")
            (root / "wrong.jsonl").write_text("")
            with patch("game_l10n.native_review.require_inventory_attestation"):
                with self.assertRaisesRegex(ValueError, "QUEUE_MISMATCH"):
                    materialize_delivery_candidates(root, source, root / "approved.json",
                        [root / "pending.jsonl"], root / "wrong.jsonl", root / "invalid.json",
                        include_unreviewed=True)
            self.assertFalse((root / "invalid.json").exists())

    def test_delivery_source_preserves_generic_integrity_rejections(self):
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord, FailureCode
        from game_l10n.native_review import (
            _bound_result,
            _pending_segment,
            materialize_delivery_candidates,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segment = review_segment(
                "unsafe",
                source="SOURCE_VALUE {name}",
                candidate="TARGET_WITHOUT_PLACEHOLDER",
            )
            source = root / "source.jsonl"
            source.write_text(json.dumps(asdict(segment)) + "\n", encoding="utf-8")
            write_results(root / "approved.json", [])
            pending = _bound_result(segment)
            pending.attempts = [
                AttemptRecord(
                    "review", "native-sol", "rewrite", candidate_generation=1
                )
            ]
            (root / "pending.jsonl").write_text(
                json.dumps(asdict(_pending_segment(segment, pending))) + "\n",
                encoding="utf-8",
            )
            (root / "failures.jsonl").write_text("", encoding="utf-8")

            with patch("game_l10n.native_review.require_inventory_attestation"):
                summary = materialize_delivery_candidates(
                    root,
                    source,
                    root / "approved.json",
                    [root / "pending.jsonl"],
                    root / "failures.jsonl",
                    root / "delivery.json",
                    include_unreviewed=True,
                    report=root / "delivery-report.json",
                    recovery_dir=root / "recover",
                )

            self.assertEqual(summary["included"], 1)
            self.assertEqual(summary["integrity_rejected"], 1)
            self.assertEqual(summary["source_preserved_total"], 1)
            preserved = read_translation_results(root / "delivery.json")
            recovery = read_segments(root / summary["recovery_input"])
            self.assertEqual([(row.id, row.source) for row in recovery], [(segment.id, segment.source)])
            self.assertEqual(read_segments(root / summary["carried_candidates"]), [])
            self.assertEqual([row.status for row in preserved], ["source_preserved"])
            self.assertEqual(preserved[0].text, preserved[0].source)
            self.assertEqual(preserved[0].acceptance_authority, "integrity_gate")
            self.assertEqual(
                preserved[0].resolution_code, FailureCode.INTEGRITY_INVALID.value
            )
            self.assertEqual(preserved[0].attempts[0].stage, "review")
            self.assertEqual(
                preserved[0].attempts[-1].issue_code,
                FailureCode.INTEGRITY_INVALID.value,
            )
            report = json.loads((root / "delivery-report.json").read_text())
            self.assertEqual(report["integrity_rejections"][0]["target_id"], "unsafe")
            self.assertTrue(report["integrity_rejections"][0]["issue_codes"])

    def test_unchanged_packaged_rewrite_preserves_candidate_for_a_fresh_judge(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import (_bound_result, _pending_segment, collect_native_rewrite,
                                             _issue_review_queue, _review_admission, _review_queue_parents)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            base = review_segment("packaged")
            result = _bound_result(base)
            result.attempts = [AttemptRecord("review", "native-sol", "rewrite", candidate_generation=1)]
            result.metadata.update(rewrite_issues=["voice"], packaged_draft_review={
                "provider": "native-sol", "model": "fixture/sol", "max_calls": 40,
            })
            segment = _pending_segment(base, result)
            _issue_review_queue(root, [segment], "escalation", "fixture-triage", {})
            parents = _review_queue_parents([segment])
            segment = _pending_segment(segment, result)
            _issue_review_queue(root, [segment], "rewrite", "fixture-review", parents)
            source, tasks, results = root / "source.jsonl", root / "tasks", root / "results"
            source.write_text(json.dumps(asdict(segment)) + "\n", encoding="utf-8")
            prepare_native_tasks(root, source, [segment], tasks, pass_kind="rewrite")
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [{
                "target_id": segment.id, "status": "success", "text": result.text, "issues": [],
            }])
            import_native_wave(root, tasks / "manifest.json", results, 1)
            routing = {"review_triagers": ["native-fixture"]}
            (root / "game-l10n.json").write_text(json.dumps({"routing": routing}), encoding="utf-8")
            output = root / "collected"
            summary = collect_native_rewrite(root, source, tasks / "manifest.json", output)
            self.assertEqual((summary["accepted"], summary["confirmation_pending"],
                              summary["unresolved"]), (0, 1, 0))
            queued = read_segments(output / "confirmation-input.jsonl")
            self.assertEqual(_review_admission(root, queued, routing, stage="review")["routes"],
                             {"confirmation": 1})
            pending = _bound_result(queued[0])
            self.assertEqual((pending.text, pending.candidate_generation, pending.candidate_digest),
                             (result.text, result.candidate_generation, result.candidate_digest))
            self.assertEqual(pending.attempts[:-1], result.attempts)
            self.assertEqual(pending.attempts[-1].issues, ["rewrite_unchanged"])
            self.assertEqual(pending.metadata["rewrite_issues"], ["voice"])

    def test_native_rewrite_preserves_history_and_requires_current_confirmation(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import (_bound_result, _pending_segment,
                                             collect_native_rewrite)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = []
            for key in ["changed", "unchanged", "failed", "untranslated"]:
                base = review_segment(key)
                result = _bound_result(base)
                result.attempts = [
                    AttemptRecord("review-triage", "native-luna", "rewrite", candidate_generation=1),
                    AttemptRecord("review", "native-sol", "rewrite", candidate_generation=1),
                ]
                result.metadata["rewrite_issues"] = ["voice"]
                if key in {"changed", "untranslated"}:
                    result.metadata["target_language_risk"] = ["target_script_absent"]
                segments.append(_pending_segment(base, result))
            source = root / "source.jsonl"
            source.write_text("\n".join(json.dumps(asdict(s)) for s in segments) + "\n")
            segments = read_segments(source)
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, segments, tasks, pass_kind="rewrite",
                                 min_records=1, max_records=2, max_workers=1)
            results.mkdir()
            rows = [{"target_id": s.id, "status": "success" if i != 2 else "error",
                     "text": ["\ubc88\uc5ed", "T", "", "untranslated text"][i], "issues": []}
                    for i, s in enumerate(segments)]
            write_semantic_result_rows(results / "task-0001.jsonl", rows[:2])
            import_native_wave(root, tasks / "manifest.json", results, 1)
            args = (root, source, tasks / "manifest.json", root / "collected")
            prefix_output = root / "prefix"
            prefix = collect_native_rewrite(root, source, tasks / "manifest.json", prefix_output,
                                            target_language="ko")
            self.assertEqual((prefix["confirmation_pending"], prefix["awaiting"]), (2, 2))
            write_semantic_result_rows(results / "task-0002.jsonl", rows[2:])
            import_native_wave(root, tasks / "manifest.json", results, 2)
            tail = root / "tail"
            pending = prefix_output / "awaiting-input.jsonl"
            collect_native_rewrite(root, source, tasks / "manifest.json", tail,
                                   awaiting_input=pending, target_language="ko")
            tail_rows = read_translation_results(tail / "results.json")
            self.assertEqual([r.segment_id for r in tail_rows], ["failed", "untranslated"])
            self.assertEqual(tail_rows[1].attempts[-1].issues, ["target_script_absent"])
            self.assertEqual(tail_rows[1].metadata["rewrite_issues"], ["fluency", "voice"])
            self.assertEqual(read_segments(tail / "confirmation-input.jsonl"), [])
            invalid = root / "reordered.jsonl"
            invalid.write_text("\n".join(json.dumps(asdict(s)) for s in reversed(segments)) + "\n")
            with self.assertRaisesRegex(ValueError, "E_NATIVE_REWRITE_AWAITING_INPUT_INVALID"):
                collect_native_rewrite(root, source, tasks / "manifest.json", root / "invalid",
                                       awaiting_input=invalid)
            summary = collect_native_rewrite(*args, target_language="ko")
            self.assertEqual(summary["accepted"], 0)
            self.assertEqual(summary["confirmation_pending"], 2)
            self.assertEqual(summary["unresolved"], 2)
            self.assertEqual(summary["rejection_counts"], {
                "fallback_required": 1, "integrity_validation_failed": 1,
            })
            self.assertEqual(summary["integrity_issue_counts"], {"target_script_absent": 1})
            confirmation = read_segments(root / "collected/confirmation-input.jsonl")
            self.assertEqual([_bound_result(s).candidate_generation for s in confirmation], [2, 1])
            self.assertTrue(all(len(_bound_result(s).attempts) == 3 for s in confirmation))
            pending = _bound_result(read_segments(root / "collected/unresolved-input.jsonl")[0])
            self.assertEqual(pending.text, "T")
            self.assertEqual(pending.candidate_generation, 1)
            self.assertEqual(pending.attempts[-1].status, "error")
            self.assertEqual(collect_native_rewrite(*args, target_language="ko"), summary)
            self.assertTrue(all(r.status != "reviewed" and not r.acceptance_authority
                for r in read_translation_results(root / "collected/results.json")))
            # A rewriter's output cannot be accepted without a fresh judge.
            from game_l10n.native_review import collect_reviewed_candidates
            with patch("game_l10n.native_review.require_inventory_attestation"):
                with self.assertRaisesRegex(ValueError, "ACCEPTED_RESULT_INVALID"):
                    collect_reviewed_candidates(root, source,
                        [root / "collected/results.json"], root / "invalid.json")

    def test_scoped_language_repair_preserves_reviewer_history_and_model_ceiling(self):
        from dataclasses import replace
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import (
            _bound_result, _issue_review_queue, _pending_segment, _resume_review_queues, _review_queue_parents,
            collect_native_rewrite,
        )
        from game_l10n.native_runtime import configure_native_runtime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            provider, model = "native-sol", "fixture/repair"
            reviewer, original_model = "native-review-fallback", "fixture/judge"
            bases = [replace(review_segment(key), previous="previous", next="next")
                     for key in ("repair", "capped")]
            parents = {}
            for index, route in enumerate(("escalation", "rewrite", "rewrite_retry")):
                pending = []
                for base in bases:
                    state = _bound_result(base)
                    state.metadata.update({
                        "packaged_draft_review": {"provider": reviewer, "model": original_model, "max_calls": 40},
                        "rewrite_issues": ["fluency"], "target_language_risk": ["target_script_absent"],
                    })
                    state.attempts = [
                        AttemptRecord("review", reviewer, "rewrite", model=original_model, candidate_generation=1),
                        AttemptRecord("review-rewrite", "native-rewrite", "error", model=original_model,
                                      candidate_generation=1, issues=["target_script_absent"]),
                    ]
                    if base.id == "capped":
                        state.attempts.insert(0, AttemptRecord("review", provider, "error", model=model,
                                                             candidate_generation=0))
                    pending.append(_pending_segment(base, state))
                _issue_review_queue(root, pending, route, str(index), parents)
                parents = _review_queue_parents(pending)
            inventory, approved, queue = root / "inventory.jsonl", root / "approved.json", root / "unresolved-input.jsonl"
            inventory.write_text("".join(json.dumps(asdict(row)) + "\n" for row in bases), encoding="utf-8")
            write_results(approved, [])
            queue.write_text("".join(json.dumps(asdict(row)) + "\n" for row in pending), encoding="utf-8")
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "review_triagers": ["native-luna"], "reviewers": [reviewer], "rewriters": ["native-rewrite"],
                "review_model_call_limits": {model: 1, original_model: 40},
            }}), encoding="utf-8")
            configure_native_runtime(root, "codex", {
                provider: model, reviewer: original_model, "native-rewrite": original_model,
            })
            with patch("game_l10n.native_review.require_inventory_attestation"):
                selected = _resume_review_queues(root, inventory, approved, [queue], root / "resume",
                                                repair_provider=provider)
            ready = next(row for row in selected["queues"].values() if row.get("provider") == provider)
            self.assertEqual(ready["count"], 1)
            held = selected["queues"]["routes_exhausted:rewrite_retry"]
            self.assertEqual([row.id for row in read_segments(root / held["input"])], ["capped"])
            source, tasks, results = root / ready["input"], root / "tasks", root / "results"
            segments = read_segments(source)
            before = _bound_result(segments[0])
            prepare_native_tasks(root, source, segments, tasks, pass_kind="rewrite",
                                 route_binding={"provider": provider, "model": model, "attempt": 1})
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": "repair", "status": "success", "text": "\uac00\ub098", "issues": []},
            ])
            import_native_wave(root, tasks / "manifest.json", results, 1)
            collected = collect_native_rewrite(root, source, tasks / "manifest.json", root / "collected",
                                               target_language="Korean")
            self.assertEqual(collected["confirmation_pending"], 1)
            self.assertEqual(collected["accepted"], 0)
            after = _bound_result(read_segments(root / "collected/confirmation-input.jsonl")[0])
            self.assertEqual(after.attempts[:-1], before.attempts)
            self.assertEqual((after.attempts[-1].provider, after.attempts[-1].model), (provider, model))
            with patch("game_l10n.native_review.require_inventory_attestation"):
                confirmation = _resume_review_queues(root, inventory, approved,
                    [root / "collected/confirmation-input.jsonl"], root / "confirmation", repair_provider=provider)
            selected_judge = next(iter(confirmation["queues"].values()))
            self.assertEqual((selected_judge["operation"], selected_judge["provider"], selected_judge["model"]),
                             ("judge", reviewer, original_model))

    def test_retranslation_keeps_sealed_review_history_and_requires_confirmation(self):
        from dataclasses import replace
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import (
            _bound_result, _issue_review_queue, _pending_segment, _resume_review_queues, _review_queue_parents,
            collect_native_rewrite,
        )
        from game_l10n.native_runtime import configure_native_runtime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            provider, model = "native-sol", "fixture/sol"
            bases = [replace(review_segment(key), previous="previous", next="next")
                     for key in ("repaired", "unsafe", "not-language", "capped")]
            parents = {}
            for index, route in enumerate(("escalation", "rewrite", "rewrite_retry")):
                pending = []
                for base in bases:
                    state = _bound_result(base)
                    state.attempts = [
                        AttemptRecord("review", "native-luna", "rewrite", candidate_generation=1),
                        AttemptRecord("review-rewrite", "native-rewrite", "error", candidate_generation=1,
                                      issues=["target_script_absent"]),
                    ]
                    state.metadata["rewrite_issues"] = ["meaning"]
                    if base.id != "not-language":
                        state.metadata["target_language_risk"] = ["target_script_absent"]
                    if base.id == "capped":
                        state.attempts.insert(0, AttemptRecord(
                            "review", provider, "rewrite", candidate_generation=1, model=model,
                        ))
                    pending.append(_pending_segment(base, state))
                _issue_review_queue(root, pending, route, str(index), parents)
                parents = _review_queue_parents(pending)
            inventory, approved, queue = root / "inventory.jsonl", root / "approved.json", root / "unresolved-input.jsonl"
            inventory.write_text("".join(json.dumps(asdict(row)) + "\n" for row in bases), encoding="utf-8")
            write_results(approved, [])
            queue.write_text("".join(json.dumps(asdict(row)) + "\n" for row in pending), encoding="utf-8")
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "review_triagers": ["native-luna"], "translators": [provider], "rewriters": ["native-rewrite"],
                "review_model_call_limits": {model: 1},
            }}), encoding="utf-8")
            configure_native_runtime(root, "codex", {provider: model, "native-rewrite": "fixture/rewriter"})
            with patch("game_l10n.native_review.require_inventory_attestation"):
                selected = _resume_review_queues(
                    root, inventory, approved, [queue], root / "resume", language_retranslation=(provider, model),
                )
            ready = selected["queues"]["language_integrity_retranslation"]
            held = selected["queues"]["routes_exhausted:rewrite_retry"]
            self.assertEqual((ready["provider"], ready["model"]), (provider, model))
            self.assertEqual([row.id for row in read_segments(root / held["input"])], ["not-language", "capped"])
            source, tasks, results = root / ready["input"], root / "tasks", root / "results"
            self.assertEqual([row.id for row in read_segments(source)], ["repaired", "unsafe"])
            prepare_native_tasks(root, source, read_segments(source), tasks, pass_kind="translation",
                                 route_binding={"provider": provider, "model": model, "attempt": 1})
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": "repaired", "status": "success", "text": "\ubc88\uc5ed", "issues": []},
                {"target_id": "unsafe", "status": "success", "text": "untranslated", "issues": []},
            ])
            manifest = tasks / "manifest.json"
            import_native_wave(root, manifest, results, 1)
            destination = root / "collected"
            with self.assertRaisesRegex(ValueError, "REWRITE_PASS_REQUIRED"):
                collect_native_rewrite(root, source, manifest, destination, target_language="ko")
            summary = collect_native_rewrite(root, source, manifest, destination, target_language="ko",
                                             language_integrity_recovery=True)
            self.assertEqual((summary["accepted"], summary["confirmation_pending"], summary["unresolved"]), (0, 1, 1))
            recovered = _bound_result(read_segments(destination / "confirmation-input.jsonl")[0])
            self.assertEqual((recovered.segment_id, recovered.text, recovered.candidate_generation), ("repaired", "\ubc88\uc5ed", 2))
            self.assertEqual([(a.provider, a.status) for a in recovered.attempts],
                             [("native-luna", "rewrite"), ("native-rewrite", "error"), (provider, "success")])
            self.assertEqual(_bound_result(read_segments(destination / "unresolved-input.jsonl")[0]).attempts[-1].issues,
                             ["target_script_absent"])

    def test_native_rewrite_rejects_unflagged_inputs(self):
        from game_l10n.native_review import collect_native_rewrite
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segment = review_segment("fixture")
            source = root / "source.jsonl"
            source.write_text(json.dumps(asdict(segment)) + "\n")
            tasks = root / "tasks"
            prepare_native_tasks(root, source, [segment], tasks, pass_kind="rewrite")
            with self.assertRaisesRegex(ValueError, "REWRITE_NOT_FLAGGED"):
                collect_native_rewrite(root, source, tasks / "manifest.json", root / "out")
            self.assertFalse((root / "out").exists())

    def test_collect_approved_disjoint_results_never_fills_missing_approvals(self):
        from game_l10n.models import AttemptRecord, TranslationResult
        from game_l10n.native_review import collect_reviewed_candidates
        from game_l10n.formats import write_results
        from game_l10n.store import stable_hash
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("\n".join(json.dumps(asdict(review_segment(k))) for k in ["a", "b"]) + "\n")
            segments = read_segments(source)
            prepare_native_tasks(root, source, segments, root / "tasks")
            result = TranslationResult("a", "S", "T", "reviewed", reviewer="native-sol",
                attempts=[AttemptRecord("review", "native-sol", "approved", candidate_generation=1)],
                metadata={"review_tier": "strong"}, candidate_generation=1,
                candidate_digest=stable_hash("T"), acceptance_authority="reviewer")
            write_results(root / "accepted.json", [result])
            args = (root, source, [root / "accepted.json"], root / "joined.json")
            with patch("game_l10n.native_review.require_inventory_attestation"):
                summary = collect_reviewed_candidates(*args)
            self.assertEqual(summary["reviewed"], 1)
            self.assertEqual(summary["unresolved"], 1)
            with patch("game_l10n.native_review.require_inventory_attestation"):
                self.assertEqual(collect_reviewed_candidates(*args), summary)
            result.text = "English prose remains here"
            result.candidate_digest = stable_hash(result.text)
            write_results(root / "wrong-language.json", [result])
            with patch("game_l10n.native_review.require_inventory_attestation"):
                with self.assertRaisesRegex(ValueError, "ACCEPTED_RESULT_INVALID"):
                    collect_reviewed_candidates(
                        root,
                        source,
                        [root / "wrong-language.json"],
                        root / "wrong-language-output.json",
                        target_language="ko",
                    )
            result.candidate_generation = 2
            write_results(root / "stale.json", [result])
            with patch("game_l10n.native_review.require_inventory_attestation"):
                with self.assertRaisesRegex(ValueError, "ACCEPTED_RESULT_INVALID"):
                    collect_reviewed_candidates(root, source,
                                                [root / "stale.json"], root / "invalid.json")
            self.assertFalse((root / "invalid.json").exists())

    def test_reviewed_text_materializes_only_current_locked_unambiguous_rows(self):
        import re

        from game_l10n.coverage import record_inventory_display_skip, save_inventory_attestation
        from game_l10n.formats import write_results
        from game_l10n.models import TranslationResult
        from game_l10n.native_review import _lock_review_approvals, collect_locked_reviewed_text
        from game_l10n.store import stable_hash
        from tests.test_coverage import write_inventory

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / ".game-l10n").mkdir()
            inventory = root / "primary.json"
            other = root / "independent.json"
            for path, method in ((inventory, "primary"), (other, "independent")):
                write_inventory(path, method, [{"id": key, "source": "Menu"} for key in "abcd"]
                                + [{"id": "e", "source": r"Message\!"}],
                                declared_complete=False)
                payload = json.loads(path.read_bytes())
                payload["coverage"]["pending_display_dependencies"] = [{"reason": "dynamic-display-expression"}]
                path.write_text(json.dumps(payload), "utf-8")
            record_inventory_display_skip(root, save_inventory_attestation(root, inventory, other))

            def result(key, text, source="Menu"):
                return TranslationResult(key, source, text, "reviewed", candidate_digest=stable_hash(text),
                                         candidate_generation=1, acceptance_authority="reviewer")

            a, b, c, d = (result("a", "\uac00\ub098"), result("b", "\ub098\ub2e4"), result("c", "\ub2e4\ub77c"),
                          result("d", "\ub77c\ub9c8", "Stale"))
            other_c = result("c", "\ub9c8\ubc14")
            invalid_e = result("e", "\ubc14\uc0ac", r"Message\!")
            write_results(root / "batches/first/accepted.json", [d, c, b, a, invalid_e])
            write_results(root / "batches/second/accepted.json", [a, other_c])
            _lock_review_approvals(root, [a, c, d, other_c, invalid_e])
            output = root / "deliver/approved.json"
            with patch("game_l10n.native_review.require_control_plane_ready"):
                summary = collect_locked_reviewed_text(root, inventory, output, target_language="ko", glossary=[],
                                                       engine_controls=re.compile(r"\\!"))
            self.assertEqual([(row.segment_id, row.text) for row in read_translation_results(output)],
                             [("a", "\uac00\ub098")])
            self.assertEqual((summary["reviewed"], summary["omitted_active"], summary["conflicts"],
                              summary["engine_control_rejections"]), (1, 4, 1, 1))
            safe_output = root / "deliver/with-drafts.json"
            with patch("game_l10n.native_review.require_control_plane_ready"):
                collect_locked_reviewed_text(root, inventory, safe_output, target_language="ko", glossary=[],
                                             include_current_safe_drafts=True, engine_controls=re.compile(r"\\!"))
            self.assertEqual([row.to_dict() for row in read_translation_results(safe_output)],
                             [row.to_dict() for row in read_translation_results(output)])

    def test_dialogue_tone_replan_expands_only_receipt_bound_original_groups(self):
        self._exercise_dialogue_tone_replan(legacy=False)

    def test_historical_dialogue_tone_replan_reconstructs_exact_sealed_lineage(self):
        self._exercise_dialogue_tone_replan(legacy=True)

    def _exercise_dialogue_tone_replan(self, *, legacy):
        import copy
        import re
        from hashlib import sha256
        from zipfile import ZipFile

        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord, Segment, TranslationResult
        from game_l10n.native_review import (
            REVIEW_STATE_KEY, _bound_result, _expand_dialogue_tone_approvals, _issue_review_queue,
            _lock_review_approvals, _prepare_dialogue_tone_review, _replan_dialogue_tone_pending,
            _review_queue_parents, _review_receipt_path, _queue_transition_path, _review_approval_path,
        )
        from game_l10n.release_checkpoint import CHECKPOINT_NAME
        from game_l10n.store import stable_hash
        from game_l10n.native_followup import _atomic_json

        def issue_queue(work_dir, pending, route, predecessor, parents, **locators):
            if not legacy:
                return _issue_review_queue(work_dir, pending, route, predecessor, parents, **locators)
            receipt = {"schema": "parr0t.native-review-queue.v1", "route": route, "predecessor": predecessor,
                       "entries": {s.id: {"binding": stable_hash(asdict(s)), "parent": parents.get(s.id)}
                                   for s in pending}}
            key = stable_hash(receipt)
            _atomic_json(_review_receipt_path(work_dir, key), receipt)
            for segment in pending:
                segment.metadata[REVIEW_STATE_KEY]["queue_receipt"] = key
                if segment.id in parents:
                    _atomic_json(_queue_transition_path(work_dir, segment.id, parents[segment.id]),
                                 {"first_successor": key})

        def lock_approvals(work_dir, accepted):
            if not legacy:
                return _lock_review_approvals(work_dir, accepted)
            for row in accepted:
                _atomic_json(_review_approval_path(work_dir, row.segment_id, row.source,
                                                  row.candidate_generation, row.candidate_digest),
                             {"schema": "parr0t.native-review-approval.v1"})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            primary, fallback = "native-dialogue-sol", "native-review-fallback"
            old_models = {primary: "fixture/old", fallback: "fixture/fallback"}
            models = {**old_models, primary: "fixture/new"}
            config = {"routing": {"review_triagers": ["native-triager"],
                                   "reviewers": [primary, fallback], "review_max_rounds": 2},
                      "providers": [{"name": route, "model": model} for route, model in models.items()]}
            (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            segments, rows = [], []
            history = [AttemptRecord("review", "fixture-prior", "approved", model="fixture/prior",
                                     candidate_generation=2)]
            provenance = {"mode": "direct_model", "model": "fixture/author"}
            for name in ("first", "duplicate"):
                target = f"synthetic:{name}"
                segments.append(Segment(target, "Hello", speaker="speaker", previous="Before", next="After",
                                        metadata={"source_location": {"file": "dialogue.synthetic", "path": [name]},
                                                  "storage_role": "display_value",
                                                  "display_binding_id": target, "dialogue_review": True,
                                                  "display_scope_evidence": {
                                                      "kind": "positive_display_binding",
                                                      "source_sha256": sha256(b"Hello").hexdigest(),
                                                  }}))
                rows.append(TranslationResult(target, "Hello", "\uac00\ub098", "reviewed", translator="fixture",
                                              attempts=copy.deepcopy(history), candidate_generation=2,
                                              candidate_digest=stable_hash("\uac00\ub098"),
                                              acceptance_authority="reviewer",
                                              metadata={"content_provenance": provenance,
                                                        "content_provenance_lineage": [provenance]}))
            inventory = root / "inventory.json"
            inventory.write_text(json.dumps({"adjacency": "bound", "segments": [asdict(s) for s in segments]}),
                                 encoding="utf-8")
            write_results(root / "packaged.json", rows)
            _lock_review_approvals(root, rows)
            binding = {"inventory": "inventory.json", "result": "packaged.json", "result_sha256": "fixture-result"}
            archive = root / "package.zip"
            with ZipFile(archive, "w") as package:
                package.writestr(CHECKPOINT_NAME, json.dumps({"entries": [
                    {"id": s.id, "status": "reviewed"} for s in segments
                ]}))
            source = root / "tone"
            with patch("game_l10n.native_runtime.native_runtime", return_value={"models": old_models}), patch(
                "game_l10n.native_review._issue_review_queue", new=issue_queue,
            ):
                prepared = _prepare_dialogue_tone_review(
                    root, archive, binding, source, archive_sha256="fixture-archive", worksets=[], config=config,
                )
            self.assertEqual((prepared["positions"], prepared["records"], prepared["duplicates"]), (2, 1, 1))
            original_bytes = (source / "strong-input.json").read_bytes()
            original = read_segments(source / "strong-input.json")
            prior_tasks = root / "prior-tasks"
            with patch("game_l10n.native_pass.native_runtime", return_value={"models": old_models}):
                prepare_native_tasks(root, source / "strong-input.json", original, prior_tasks,
                                     pass_kind="review", review_tier="strong",
                                     route_binding={"provider": primary, "model": old_models[primary], "attempt": 1})
            predecessor = stable_hash(json.loads((prior_tasks / "manifest.json").read_bytes()))
            successor = _replan_dialogue_tone_pending(original, models, predecessor)
            self.assertEqual(_bound_result(successor[0]).attempts, history)
            self.assertEqual(_bound_result(successor[0]).candidate_generation, 3)
            self.assertEqual(successor[0].metadata["_parr0t_candidate"]["content_provenance_lineage"], [provenance])
            issue_queue(root, successor, "judge_fallback", predecessor, _review_queue_parents(original),
                        predecessor_manifest="prior-tasks/manifest.json")
            queue = root / "successor.json"
            queue.write_text(json.dumps({"adjacency": "bound", "segments": [asdict(s) for s in successor]}),
                             encoding="utf-8")
            tasks, result_dir = root / "tasks", root / "results"
            prepare_native_tasks(root, queue, successor, tasks, pass_kind="review", review_tier="strong",
                                 route_binding={"provider": primary, "model": models[primary], "attempt": 1})
            result_dir.mkdir()
            write_semantic_result_rows(result_dir / "task-0001.jsonl", [
                {"target_id": successor[0].id, "status": "success", "text": "OK", "issues": []},
            ])
            import_native_wave(root, tasks / "manifest.json", result_dir, 1)
            with patch("game_l10n.native_runtime.native_runtime", return_value={"models": models}), patch(
                "game_l10n.native_review._lock_review_approvals", new=lock_approvals,
            ):
                collected = collect_native_review(
                    root, queue, tasks / "manifest.json", root / "collected", tier="strong",
                    target_language="ko", glossary=[], packaged_engine_controls=lambda: re.compile(r"\\!"),
                )
            self.assertEqual(collected["accepted"], 1)
            accepted_path = root / "collected/accepted.json"
            approved = read_translation_results(accepted_path)[0]
            if legacy:
                del approved.metadata["dialogue_tone_queue_receipt"]
                del approved.metadata["dialogue_tone_manifest"]
                write_results(accepted_path, [approved])
            self.assertEqual(approved.attempts[:-1], history)
            self.assertEqual(approved.attempts[-1].model, models[primary])
            self.assertEqual(approved.candidate_generation, 3)

            def expand(paths, destination, *, lineage=None):
                return _expand_dialogue_tone_approvals(
                    root, binding, "fixture-archive", source, paths, destination, config=config,
                    target_language="ko", engine_controls=re.compile(r"\\!"), glossary=[],
                    lineage_manifests=([prior_tasks / "manifest.json", tasks / "manifest.json"]
                                       if legacy and lineage is None else lineage or ()),
                )

            if legacy:
                with self.assertRaisesRegex(ValueError, "E_DIALOGUE_TONE_CHECKPOINT_EVIDENCE_REQUIRED"):
                    expand([accepted_path], root / "missing-history", lineage=[])
            evidence_paths = [source / "strong-input.json", queue, prior_tasks / "manifest.json",
                              tasks / "manifest.json", _review_approval_path(
                                  root, approved.segment_id, approved.source,
                                  approved.candidate_generation, approved.candidate_digest)]
            evidence_before = [path.read_bytes() for path in evidence_paths]
            expanded = expand([accepted_path], root / "expanded")
            self.assertEqual(expanded, {"approved_groups": 1, "added_positions": 1, "awaiting_groups": 0})
            duplicate = read_translation_results(root / "expanded/accepted.json")[0]
            self.assertEqual((duplicate.segment_id, duplicate.text, duplicate.candidate_generation),
                             (segments[1].id, approved.text, 3))
            self.assertEqual(duplicate.attempts, history)
            self.assertEqual(duplicate.metadata["content_provenance_lineage"], [provenance])
            self.assertEqual((source / "strong-input.json").read_bytes(), original_bytes)
            self.assertEqual([path.read_bytes() for path in evidence_paths], evidence_before)
            if not legacy:
                located = copy.deepcopy(approved)
                del located.metadata["dialogue_tone_queue_receipt"]
                located_path = root / "located-history.json"
                write_results(located_path, [located])
                self.assertEqual(expand([located_path], root / "located-expanded", lineage=()), expanded)

            unrelated = _replan_dialogue_tone_pending(original, models, "unrelated-manifest")
            issue_queue(root, unrelated, "escalation", "unrelated-proof", {})
            for index, mutation in enumerate(("archive", "generation", "kind", "fabricated", "unbound", "unrelated"), 4):
                with self.subTest(mutation=mutation):
                    invalid = copy.deepcopy(approved)
                    invalid.candidate_generation = index
                    scope = invalid.metadata["packaged_draft_review"]
                    if mutation == "archive":
                        scope["archive_sha256"] = "other-archive"
                    elif mutation == "generation":
                        scope["generation"] += 1
                    elif mutation == "kind":
                        scope["kind"] = "unrelated"
                    elif mutation == "fabricated":
                        scope["model_replans"][-1]["predecessor"] = "fabricated"
                    elif mutation == "unbound":
                        invalid.metadata["dialogue_tone_queue_receipt"] = original[0].metadata[REVIEW_STATE_KEY]["queue_receipt"]
                    else:
                        invalid.metadata["dialogue_tone_queue_receipt"] = unrelated[0].metadata[REVIEW_STATE_KEY]["queue_receipt"]
                    _lock_review_approvals(root, [invalid])
                    path = root / f"invalid-{mutation}.json"
                    write_results(path, [invalid])
                    with self.assertRaisesRegex(ValueError, "E_DIALOGUE_TONE_(REVIEW_SCOPE|CHECKPOINT_EVIDENCE_REQUIRED)"):
                        expand([path], root / f"rejected-{mutation}")
            proof_path = source / "tone-groups.json"
            proof = json.loads(proof_path.read_bytes())
            proof["groups"][segments[0].id] = [segments[0].id]
            proof_path.write_text(json.dumps(proof), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "E_DIALOGUE_TONE_REVIEW_SCOPE"):
                expand([accepted_path], root / "changed-group")
            legacy = json.loads(inventory.read_bytes())
            for value in legacy["segments"]:
                del value["metadata"]["dialogue_review"]
            inventory.write_text(json.dumps(legacy), encoding="utf-8")
            with patch("game_l10n.native_runtime.native_runtime", return_value={"models": models}):
                with self.assertRaisesRegex(ValueError, "E_DIALOGUE_TONE_SDK_APPLICABILITY_REQUIRED"):
                    _prepare_dialogue_tone_review(root, archive, binding, root / "legacy-tone",
                                                  archive_sha256="fixture-archive", worksets=[], config=config)

    def test_delivery_context_reuse_requires_bound_sdk_context_policy(self):
        import copy
        import re
        from hashlib import sha256

        from game_l10n.models import Segment, TranslationResult
        from game_l10n.native_review import _reuse_exact_delivery_context
        from game_l10n.store import stable_hash

        segments = {}
        for name in ("seed", "matching", "bare", "different-scene", "unbound", "projection", "control"):
            target = f"synthetic:{name}"
            metadata = {"source_location": {"file": "catalog.synthetic", "path": [name]},
                        "storage_role": "display_value", "display_binding_id": target,
                        "display_scope_evidence": {"kind": "positive_display_binding",
                                                   "source_sha256": sha256(b"Hello").hexdigest()},
                        "delivery_context": {"role": "synthetic-dialogue", "mode": "adjacent"}}
            if name == "bare":
                del metadata["delivery_context"]
            elif name == "unbound":
                metadata["display_scope_evidence"]["source_sha256"] = "not-bound"
            elif name == "projection":
                metadata["display_projection_of"] = "control-storage"
            elif name == "control":
                metadata["storage_role"] = "control_key"
            segments[target] = Segment(target, "Hello", speaker="speaker", previous="Before", next="After",
                                       scene="other" if name == "different-scene" else "scene", metadata=metadata)
        seed = next(iter(segments))
        row = TranslationResult(seed, "Hello", "\uac00\ub098", "reviewed", candidate_digest=stable_hash("\uac00\ub098"),
                                metadata={"content_provenance": {"model": "fixture/author"}})
        before = copy.deepcopy(row.to_dict())
        reused = _reuse_exact_delivery_context(segments, {seed: row}, set(), engine_controls=re.compile(r"\\!"),
                                              target_language="ko", integrity={"glossary": []})
        self.assertEqual(list(reused), ["synthetic:matching"])
        self.assertEqual(next(iter(reused.values())).status, "accepted_unreviewed")
        self.assertEqual(next(iter(reused.values())).metadata["content_provenance"], row.metadata["content_provenance"])
        self.assertEqual(row.to_dict(), before)

    def test_current_delivery_snapshot_accepts_only_safe_signed_drafts(self):
        import re
        from hashlib import sha256

        from game_l10n.coverage import record_inventory_display_skip, save_inventory_attestation
        from game_l10n.data_plane_task import _package_user_approval_rows, _reviewed_package_binding
        from game_l10n.formats import read_translation_results, write_results
        from game_l10n.models import Segment, TranslationResult
        from game_l10n.native_review import (
            _approved_package_row, _bound_result, _issue_review_queue, _lock_review_approvals,
            _pending_segment, collect_locked_reviewed_text,
        )
        from game_l10n.native_followup import CANDIDATE_METADATA_KEY
        from game_l10n.store import stable_hash
        from tests.test_coverage import write_inventory

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / ".game-l10n").mkdir()
            (root / "game-l10n.json").write_text('{"routing":{"review_triagers":["native-luna"]}}', encoding="utf-8")
            primary, independent = root / "primary.json", root / "independent.json"
            segments = []
            for name, source in (("reviewed", "Menu"), ("draft", r"Message\!"), ("unsafe", r"Notice\!")):
                target = f"synthetic:{name}"
                segments.append(Segment(target, source, metadata={
                    "source_location": {"file": "catalog.synthetic", "path": [name]},
                    "storage_role": "display_value", "display_binding_id": target,
                    "display_scope_evidence": {"kind": "positive_display_binding",
                                               "source_sha256": sha256(source.encode()).hexdigest()},
                }))
            for path, method in ((primary, "primary"), (independent, "independent")):
                write_inventory(path, method, [asdict(s) for s in segments], declared_complete=False)
                value = json.loads(path.read_bytes())
                value["coverage"]["pending_display_dependencies"] = [{"reason": "dynamic-display-expression"}]
                path.write_text(json.dumps(value), encoding="utf-8")
            record_inventory_display_skip(root, save_inventory_attestation(root, primary, independent))
            row = TranslationResult(segments[0].id, "Menu", "\uac00\ub098", "reviewed",
                                    candidate_digest=stable_hash("\uac00\ub098"), candidate_generation=1,
                                    acceptance_authority="reviewer")
            _lock_review_approvals(root, [row])
            output_dir = root / "batches" / "fixture"
            write_results(output_dir / "accepted.json", [row])
            pending = []
            for segment, text in zip(segments[1:], ["\ub098\ub2e4\\!", "\ub2e4\ub77c"], strict=True):
                segment.metadata[CANDIDATE_METADATA_KEY] = {
                    "text": text, "provider": "fixture", "generation": 1, "digest": stable_hash(text),
                }
                pending.append(_pending_segment(segment, _bound_result(segment)))
            _issue_review_queue(root, pending, "escalation", "fixture", {})
            queue = output_dir / "strong-input.jsonl"
            queue.write_text("".join(json.dumps(asdict(s)) + "\n" for s in pending), encoding="utf-8")
            snapshot = root / "snapshot.json"
            locked_snapshot = root / "locked-only.json"
            with patch("game_l10n.native_review.require_control_plane_ready"):
                collect_locked_reviewed_text(root, primary, locked_snapshot, target_language="ko",
                                             glossary=[], engine_controls=re.compile(r"\\!"))
            with patch("game_l10n.native_review.require_control_plane_ready"):
                summary = collect_locked_reviewed_text(root, primary, snapshot, target_language="ko",
                                                       include_current_safe_drafts=True, glossary=[],
                                                       reuse_exact_context=True, engine_controls=re.compile(r"\\!"))
            binding = _reviewed_package_binding(root, root / summary["binding"])
            self.assertIs(binding["current_snapshot"], True)
            user_rows = _package_user_approval_rows(root, binding)
            results = read_translation_results(snapshot)
            self.assertEqual([(r.segment_id, r.status) for r in results],
                             [(segments[0].id, "reviewed"), (segments[1].id, "accepted_unreviewed")], summary)
            self.assertEqual([r.to_dict() for r in results if r.status == "reviewed"],
                             [r.to_dict() for r in read_translation_results(locked_snapshot)])
            self.assertEqual((summary["reviewed"], summary["accepted_unreviewed"], summary["omitted_active"]), (1, 1, 1))
            self.assertEqual(summary["draft_issue_counts"]["sdk_context_policy_required"], 3)
            self.assertTrue(all(_approved_package_row(root, r, user_rows) for r in results))
            self.assertEqual(len(read_translation_results(output_dir / "accepted.json")), 1)

    def test_reopen_mixed_approval_preserves_lock_and_attempt_history(self):
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord, TranslationResult
        from game_l10n.native_review import (
            _bound_result, _lock_review_approvals, _review_admission, _review_approval_path,
            _review_candidate_locked, collect_locked_reviewed_text,
        )
        from game_l10n.store import stable_hash

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "inventory.jsonl"
            source.write_text('{"id":"mixed","source":"Open the menu"}\n{"id":"clean","source":"Other entry"}\n',
                              encoding="utf-8")
            rows = [TranslationResult(target, original, value, "reviewed", translator="fixture",
                                      candidate_generation=1, candidate_digest=stable_hash(value),
                                      acceptance_authority="reviewer",
                                      attempts=[AttemptRecord("review", "native-luna", "approved",
                                                              candidate_generation=1)])
                    for target, original, value in (
                        ("mixed", "Open the menu", "\uac00\ub098\u3042\u3044"),
                        ("clean", "Other entry", "\ub098\ub2e4"),
                    )]
            write_results(root / "batches/fixture/accepted.json", rows)
            _lock_review_approvals(root, rows)
            output = root / "locked.json"
            with patch("game_l10n.native_review.require_control_plane_ready"), patch(
                "game_l10n.native_review.require_inventory_attestation",
                return_value={"primary_fingerprint": "fixture", "user_display_skip": {"pending": 1}},
            ):
                summary = collect_locked_reviewed_text(root, source, output, target_language="ko",
                                                       reopen_japanese_mixed=True, glossary=[])
            self.assertEqual([r.segment_id for r in read_translation_results(output)], ["clean"])
            reopened = read_segments(root / summary["review_queue"])
            self.assertEqual([s.id for s in reopened], ["mixed"])
            self.assertEqual(_bound_result(reopened[0]).attempts, rows[0].attempts)
            self.assertEqual(_review_admission(root, reopened, {"review_triagers": ["native-luna"]},
                                               stage="review")["routes"], {"escalation": 1})
            self.assertFalse(_review_candidate_locked(root, reopened[0]))
            self.assertTrue(_review_approval_path(root, "mixed", rows[0].source, 1,
                                                  rows[0].candidate_digest).is_file())

    def test_exact_native_model_cap_counts_judges_and_rewrites_together(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes

        provider, fallback, model = "native-rewrite", "native-other", "host/exact"
        segment = review_segment("target")
        result = _bound_result(segment)
        result.attempts = [
            AttemptRecord("review-triage", "native-review", "approved", model=model, ordinal=1),
            AttemptRecord("review", "native-review", "rewrite", model=model, ordinal=1),
            AttemptRecord("review-rewrite", provider, "success", model=model, candidate_generation=0),
            AttemptRecord("review", "native-review", "error", model=model, ordinal=2, operational=True),
        ]
        kwargs = {"stage": "review-rewrite", "route_models": {provider: model, fallback: "host/other"}}
        bound = [_pending_segment(segment, result)]
        self.assertEqual(list(partition_native_review_routes(bound, [provider, fallback],
                                                             model_limits={model: 3}, **kwargs)), [fallback])
        self.assertEqual(list(partition_native_review_routes(bound, [provider, fallback],
                                                             model_limits={model: 4}, **kwargs)), [provider])

    def test_resume_review_queues_uses_only_latest_unapproved_evidence(self):
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, _resume_review_queues

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            items = {key: review_segment(key) for key in ("approved", "later", "conflict", "missing")}

            def save(name, rows):
                path = root / name
                path.write_text("".join(json.dumps(asdict(row)) + "\n" for row in rows), encoding="utf-8")
                return path

            original = save("inventory.jsonl", items.values())
            result = _bound_result(items["approved"])
            result.status = "reviewed"
            result.acceptance_authority = "reviewer"
            write_results(root / "approved.json", [result])

            def pending(key, *attempts):
                item = items[key]
                state = _bound_result(item)
                state.attempts = list(attempts)
                return _pending_segment(item, state)

            triage = AttemptRecord("review-triage", "native-luna", "rewrite")
            strong = AttemptRecord("review", "native-sol", "error")
            prior = save("strong-input.jsonl", [
                pending("approved", triage), pending("later", triage), pending("conflict", triage)
            ])
            later = save("fallback-input.jsonl", [
                pending("later", triage, strong), pending("conflict", strong)
            ])
            output = root / "continuation"
            with patch("game_l10n.native_review.require_inventory_attestation"):
                summary = _resume_review_queues(
                    root, original, root / "approved.json", [later, prior], output,
                )
            self.assertEqual((summary["unreviewed"], summary["missing"], summary["conflicting"]), (3, 1, 1))
            self.assertEqual(set(summary["queues"]), {"fallback"})
            self.assertEqual(read_segments(output / "fallback.jsonl"), read_segments(later)[:1])

    def test_resume_review_queues_coalesces_only_exact_ready_routes(self):
        from dataclasses import replace
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, _resume_review_queues
        from game_l10n.native_runtime import RUNTIME_PATH, RUNTIME_SCHEMA
        from game_l10n.store import stable_hash

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            primary, shared, alternate, unbound = (
                "native-primary", "native-shared", "native-alternate", "native-unbound",
            )
            allowed, denied = "external-allowed", "external-denied"
            judges = [primary, shared, alternate, unbound, allowed, denied]
            models = {primary: "fixture/primary", shared: "fixture/exact", alternate: "fixture/exact"}
            (root / "game-l10n.json").write_text(json.dumps({
                "routing": {"reviewers": judges, "rewriters": [shared], "strong_max_calls": 2,
                            "review_attempt_limits": {primary: 1}},
                "native_workflow": {"external_provider_roles": ["judge_fallback"]},
                "providers": [
                    {"name": allowed, "model": "fixture/api", "allowed_roles": ["judge_fallback"]},
                    {"name": denied, "model": "fixture/api", "allowed_roles": []},
                ],
            }), encoding="utf-8")
            runtime = {"schema": RUNTIME_SCHEMA, "host": "codex", "control_generation": 1, "models": models}
            runtime_path = root / RUNTIME_PATH
            runtime_path.parent.mkdir(parents=True)
            runtime_path.write_text(json.dumps({**runtime, "fingerprint": stable_hash(runtime)}), encoding="utf-8")

            ids = ("fallback", "waiting", "confirmation", "alternate", "rewrite", "denied", "unbound",
                   "exhausted", "approved", "context-edge", "conflict", "missing", "api", "unstarted",
                   "rewrite-retry")
            items = {key: replace(review_segment(key), previous="P", next="N") for key in ids}

            def save(name, rows):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("".join(json.dumps(asdict(row)) + "\n" for row in rows), encoding="utf-8")
                return path

            def pending(item, *attempts, rewrite=False):
                result = _bound_result(item)
                result.attempts.extend(attempts)
                if rewrite:
                    result.metadata["rewrite_issues"] = ["voice"]
                return _pending_segment(item, result)

            def fail(provider, status="error"):
                return AttemptRecord("review", provider, status, candidate_generation=1,
                                     model=models.get(provider, "" if provider == unbound else "fixture/api"))

            fallback = pending(items["fallback"], fail(primary))
            waiting = pending(items["waiting"])
            prior = pending(items["confirmation"], fail(primary, "rewrite"), rewrite=True)
            rewritten = replace(items["confirmation"], metadata={
                "_parr0t_candidate": {"text": "R", "generation": 2, "digest": stable_hash("R"),
                                       "provider": shared},
            })
            confirmation = pending(rewritten, fail(primary, "rewrite"), AttemptRecord(
                "review-rewrite", shared, "success", candidate_generation=1, model=models[shared],
            ))
            edge = pending(replace(items["context-edge"], previous=""), fail(primary))
            other_route = pending(items["alternate"], *map(fail, judges[:2]))
            rewrite = pending(items["rewrite"], fail(primary, "rewrite"), rewrite=True)
            retry = pending(items["rewrite-retry"], fail(primary, "rewrite"), AttemptRecord(
                "review-rewrite", shared, "error", candidate_generation=1,
                model=models[shared], operational=True,
            ), rewrite=True)
            api = pending(items["api"], *map(fail, judges[:4]))
            forbidden = pending(items["denied"], *map(fail, judges[:5]))
            missing_binding = pending(items["unbound"], *map(fail, judges[:3]))
            exhausted = pending(items["exhausted"], *map(fail, judges))
            approved = _bound_result(items["approved"])
            approved.status, approved.acceptance_authority = "reviewed", "reviewer"
            approved_path = root / "approved.json"
            write_results(approved_path, [approved])
            inventory = save("inventory.jsonl", items.values())
            queues = [
                save("confirmation-input.jsonl", [confirmation]),
                save("fallback-input.jsonl", [other_route, forbidden, missing_binding, exhausted,
                                             fallback, api, pending(items["conflict"], fail(primary))]),
                save("other/fallback-input.jsonl", [edge, pending(items["conflict"], fail(primary, "refused"))]),
                save("rewrite-input.jsonl", [prior, rewrite]),
                save("unresolved-input.jsonl", [retry]),
                save("strong-input.jsonl", [waiting, pending(items["approved"])]),
                save("awaiting-input.jsonl", [waiting, items["unstarted"]]),
            ]
            evidence = {path: path.read_bytes() for path in [inventory, approved_path, *queues]}
            with patch("game_l10n.native_review.require_inventory_attestation"):
                summary = _resume_review_queues(root, inventory, approved_path, queues, root / "resume")
            self.assertEqual((summary["unreviewed"], summary["missing"], summary["conflicting"]), (14, 1, 1))
            actual = [
                (entry["status"], entry.get("operation"), entry.get("provider"), entry.get("model"),
                 entry["count"], read_segments(root / entry["input"]))
                for entry in summary["queues"].values()
            ]
            self.assertEqual(actual, [
                ("native_route_pending", "judge", shared, models[shared], 3, [fallback, confirmation, edge]),
                ("awaiting", None, None, None, 2, [waiting, items["unstarted"]]),
                ("native_route_pending", "judge", alternate, models[alternate], 1, [other_route]),
                ("native_route_pending", "rewrite", shared, models[shared], 2, [rewrite, retry]),
                ("repair_required", "judge", None, None, 2, [forbidden, missing_binding]),
                ("routes_exhausted", "judge", None, None, 1, [exhausted]),
                ("external_route_required", "judge", allowed, "fixture/api", 1, [api]),
            ])
            resumed_paths = [root / entry["input"] for entry in summary["queues"].values()]
            with patch("game_l10n.native_review.require_inventory_attestation"):
                resumed = _resume_review_queues(
                    root, inventory, approved_path, [*resumed_paths, *reversed(queues)], root / "resume-again",
                )
            self.assertEqual((resumed["missing"], resumed["conflicting"]), (1, 1))
            self.assertEqual([read_segments(root / entry["input"]) for entry in resumed["queues"].values()],
                             [entry[-1] for entry in actual])
            self.assertEqual({path: path.read_bytes() for path in evidence}, evidence)

    def test_resume_review_queues_coalesces_only_compatible_native_judgments(self):
        from dataclasses import replace
        from game_l10n.formats import write_results
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import (
            _bound_result, _issue_review_queue, _lock_review_approvals, _pending_segment,
            _resume_review_queues, _review_queue_parents,
        )
        from game_l10n.native_runtime import RUNTIME_PATH, RUNTIME_SCHEMA
        from game_l10n.store import stable_hash

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            primary, shared, alternate = "native-primary", "native-shared", "native-alternate"
            denied, model = "external-denied", "fixture/exact"
            routing = {
                "review_triagers": ["native-triage"], "reviewers": [primary, shared, denied],
                "rewriters": [shared], "review_candidate_model_routes": {
                    "fixture/author": shared, "fixture/other": alternate, "fixture/unbound": "native-missing",
                },
            }
            (root / "game-l10n.json").write_text(json.dumps({
                "routing": routing, "providers": [{"name": denied, "model": "fixture/api", "allowed_roles": []}],
            }), encoding="utf-8")
            runtime_path = root / RUNTIME_PATH
            runtime_path.parent.mkdir(parents=True, exist_ok=True)
            runtime = {"schema": RUNTIME_SCHEMA, "host": "codex", "control_generation": 1,
                       "models": {primary: "fixture/primary", shared: model, alternate: model}}
            runtime_path.write_text(json.dumps({**runtime, "fingerprint": stable_hash(runtime)}), encoding="utf-8")
            authors = {"confirmation": "fixture/author", "alternate": "fixture/other", "unbound": "fixture/unbound"}
            ids = ("fallback", "waiting", "confirmation", "alternate", "rewrite", "denied", "unbound",
                   "exhausted", "approved", "locked", "stale", "conflict", "missing")
            items = {key: replace(review_segment(key), previous="P", next="N") for key in ids}
            for key, author in authors.items():
                items[key].metadata["_parr0t_candidate"]["content_provenance_lineage"] = [{"model": author}]

            def save(name, rows):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("".join(json.dumps(asdict(row)) + "\n" for row in rows), encoding="utf-8")
                return path

            def pending(item, *attempts, rewrite=False):
                result = _bound_result(item)
                result.attempts.extend(attempts)
                if rewrite:
                    result.metadata["rewrite_issues"] = ["voice"]
                return _pending_segment(item, result)

            def attempt(provider, status="error", stage="review"):
                return AttemptRecord(stage, provider, status, candidate_generation=1,
                                     model=runtime["models"].get(provider, "fixture/api"))

            def issue(route, rows, parents=()):
                _issue_review_queue(root, rows, route, stable_hash(route), _review_queue_parents(list(parents)))
                return rows

            inventory = save("inventory.jsonl", items.values())
            initial = {s.id: s for s in issue("escalation", [pending(s) for s in items.values()])}
            confirmation_parent = issue("rewrite", [
                pending(initial["confirmation"], attempt(primary, "rewrite"), rewrite=True),
            ], [initial["confirmation"]])
            confirmation = issue("confirmation", [
                pending(confirmation_parent[0], attempt(shared, "success", "review-rewrite")),
            ], confirmation_parent)[0]
            fallback_items = {
                "fallback": [attempt(primary)],
                "denied": [attempt(primary), attempt(shared)],
                "exhausted": [attempt(primary), attempt(shared), attempt(denied)],
                "conflict": [attempt(primary)],
            }
            fallback = issue("judge_fallback", [
                pending(initial[key], *attempts) for key, attempts in fallback_items.items()
            ], [initial[key] for key in fallback_items])
            conflicting = issue("judge_fallback", [pending(initial["conflict"], attempt(primary, "refused"))],
                                [initial["conflict"]])
            rewrite = issue("rewrite", [pending(initial["rewrite"], attempt(primary, "rewrite"), rewrite=True)],
                            [initial["rewrite"]])
            issue("judge_fallback", [pending(initial["stale"], attempt(primary))], [initial["stale"]])

            approved, locked = (_bound_result(items[key]) for key in ("approved", "locked"))
            for result in (approved, locked):
                result.status = "reviewed"
                result.acceptance_authority = "reviewer"
            approved_path = root / "approved.json"
            write_results(approved_path, [approved])
            _lock_review_approvals(root, [locked])
            queues = [
                save("confirmation-input.jsonl", [confirmation]), save("fallback-input.jsonl", fallback),
                save("other/fallback-input.jsonl", conflicting), save("rewrite-input.jsonl", rewrite),
                save("awaiting-input.jsonl", [initial["waiting"]]),
                save("strong-input.jsonl", [initial[key] for key in
                     ("waiting", "alternate", "unbound", "approved", "locked", "stale")]),
            ]
            with patch("game_l10n.native_review.require_inventory_attestation"):
                summary = _resume_review_queues(root, inventory, approved_path, queues, root / "resume")
            self.assertEqual((summary["unreviewed"], summary["missing"], summary["conflicting"]), (12, 3, 1))
            rows_by_route = {
                (entry["status"], entry.get("operation"), entry.get("provider")):
                    [s.id for s in read_segments(root / entry["input"])]
                for entry in summary["queues"].values() if entry["status"] != "repair_required"
            }
            self.assertEqual(rows_by_route, {
                ("native_route_pending", "judge", shared): ["fallback", "confirmation"],
                ("native_route_pending", "judge", alternate): ["alternate"],
                ("native_route_pending", "rewrite", shared): ["rewrite"],
                ("awaiting", None, None): ["waiting"],
                ("routes_exhausted", "judge", None): ["exhausted"],
            })
            repairs = [s.id for entry in summary["queues"].values() if entry["status"] == "repair_required"
                       for s in read_segments(root / entry["input"])]
            self.assertEqual(repairs, ["denied", "unbound"])
            action = next(entry for entry in summary["queues"].values()
                          if entry.get("operation") == "judge" and entry.get("provider") == shared)
            self.assertEqual(action["model"], model)
            combined_path = root / action["input"]
            combined = read_segments(combined_path)
            self.assertEqual(combined, [fallback[0], confirmation])
            prepared = prepare_native_tasks(
                root, combined_path, combined, root / "tasks", pass_kind="review", review_tier="strong",
                route_binding={"provider": shared, "model": model, "attempt": 1},
            )
            self.assertEqual(prepared["records"], 2)
            self.assertEqual(prepared["review_selection"]["routes"], {"confirmation": 1, "judge_fallback": 1})
            with patch("game_l10n.native_review.require_inventory_attestation"):
                resumed = _resume_review_queues(root, inventory, approved_path, [combined_path, *reversed(queues)],
                                                root / "resume-again")
                self.assertEqual(resumed["conflicting"], 1)
                self.assertEqual(read_segments(root / resumed["queues"][combined_path.parent.name]["input"]), combined)
                tampered = save("tampered/judge.jsonl", [replace(combined[0], speaker="changed"), combined[1]])
                with self.assertRaisesRegex(ValueError, "E_NATIVE_REVIEW_EVIDENCE_INVALID"):
                    _resume_review_queues(root, inventory, approved_path, [tampered], root / "rejected")

            # Separate source inputs can have real blank context at the seam.
            # Combining those rows would have the ordinary reader change a seal.
            isolated = [review_segment(key) for key in ("first-source", "second-source")]
            isolated_source = save("isolated-inventory.jsonl", isolated)
            isolated_parents = issue("escalation", [pending(s) for s in isolated])
            isolated_fallbacks = issue("judge_fallback", [
                pending(s, attempt(primary)) for s in isolated_parents
            ], isolated_parents)
            isolated_queues = [save(f"{s.id}/fallback-input.jsonl", [s]) for s in isolated_fallbacks]
            empty_approved = root / "empty-approved.json"
            write_results(empty_approved, [])
            with patch("game_l10n.native_review.require_inventory_attestation"):
                isolated_summary = _resume_review_queues(
                    root, isolated_source, empty_approved, isolated_queues, root / "resume-isolated",
                )
            [action] = isolated_summary["queues"].values()
            combined_path = root / action["input"]
            self.assertEqual(read_segments(combined_path), isolated_fallbacks)
            with patch("game_l10n.native_review.require_inventory_attestation"):
                recovered = _resume_review_queues(
                    root, isolated_source, empty_approved, [combined_path], root / "resume-isolated-again",
                )
            [action] = recovered["queues"].values()
            self.assertEqual(read_segments(root / action["input"]), isolated_fallbacks)

    def test_same_model_fallback_ok_is_not_an_independent_approval(self):
        from game_l10n.native_pass import _load_task_manifest
        from game_l10n.native_review import _bound_result, _issue_review_queue, _pending_segment, _review_candidate_locked
        from game_l10n.native_runtime import RUNTIME_PATH, RUNTIME_SCHEMA
        from game_l10n.store import stable_hash

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            provider, model = "native-review-fallback", "fixture/author"
            config = {"routing": {"review_triagers": ["native-triage"], "reviewers": ["native-sol", provider],
                                  "review_attempt_limits": {provider: 3},
                                  "review_candidate_model_routes": {model: "native-sol"}}}
            (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            runtime = {"schema": RUNTIME_SCHEMA, "host": "codex", "control_generation": 1,
                       "models": {provider: model, "native-sol": "fixture/independent"}}
            runtime_path = root / RUNTIME_PATH
            runtime_path.parent.mkdir(parents=True)
            runtime_path.write_text(json.dumps({**runtime, "fingerprint": stable_hash(runtime)}), encoding="utf-8")
            candidate = review_segment("failed-triage")
            candidate.metadata["_parr0t_candidate"]["content_provenance"] = {"model": model}
            pending = _bound_result(candidate)
            pending.metadata["same_model_fallback"] = {"provider": provider, "model": model, "host_denial": stable_hash("denial")}
            rows = [_pending_segment(candidate, pending)]
            _issue_review_queue(root, rows, "escalation", stable_hash("failed wave"), {})
            source = root / "source.jsonl"
            source.write_text(json.dumps(asdict(rows[0])) + "\n", encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepared = prepare_native_tasks(
                root, source, rows, tasks, pass_kind="review", review_tier="strong",
                route_binding={"provider": provider, "model": model, "attempt": 1}, review_split_max_depth=0,
            )
            manifest_path = Path(prepared["manifest"])
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [{
                "target_id": candidate.id, "status": "success", "text": '{"verdict":"ok","issues":[]}', "issues": [],
            }], manifest=_load_task_manifest(root, manifest_path))
            import_native_wave(root, manifest_path, results, 1)
            collected = root / "collected"
            result = collect_native_review(root, source, manifest_path, collected, tier="strong")
            self.assertEqual(result["same_model_verdicts"], {"no_issue_found": 1})
            self.assertEqual(read_translation_results(collected / "accepted.json"), [])
            self.assertFalse(_review_candidate_locked(root, candidate))
            from game_l10n.native_review import _approved_package_row

            [advice] = read_translation_results(collected / "same-model-review.json")
            self.assertEqual(advice.attempts[-1].status, "advisory_ok")
            self.assertEqual(advice.review_outcome, "fallback_advisory_review")
            self.assertEqual([attempt.model for attempt in advice.attempts], [model])
            advice.status = "accepted_unreviewed"
            advice.acceptance_authority = "user_policy"
            advice.metadata["delivery_inclusion_authority"] = "user"
            self.assertFalse(_approved_package_row(root, advice, {}))
            approved = {advice.segment_id: stable_hash(advice.to_dict())}
            self.assertTrue(_approved_package_row(root, advice, approved))
            advice.candidate_generation += 1
            self.assertFalse(_approved_package_row(root, advice, approved))

    def test_same_model_confirmation_counts_prior_judgment_and_rewrite(self):
        from game_l10n.models import AttemptRecord, TranslationResult
        from game_l10n.native_review import _next_native_review_route

        model, provider = "fixture/author", "native-review-fallback"
        candidate = TranslationResult("corrected", "S", "T", candidate_generation=2,
            metadata={"same_model_fallback": {"provider": provider, "model": model, "prior_calls": 2}},
            attempts=[AttemptRecord("review", provider, "rewrite", model=model, candidate_generation=1),
                      AttemptRecord("review-rewrite", "native-rewrite", "success", model=model, candidate_generation=1)])
        routes = ["native-sol", provider]
        def pick(limit):
            return _next_native_review_route(candidate, routes, stage="review",
                                             route_models={provider: model, "native-sol": "fixture/independent"},
                                             attempt_limits={provider: limit}, tier_limit=None,
                                             candidate_model_routes={model: "native-sol"})
        self.assertEqual(pick(2), "")
        self.assertEqual(pick(3), provider)
        candidate.attempts.append(AttemptRecord("review", provider, "advisory_ok", model=model, candidate_generation=2))
        self.assertEqual(pick(3), "")
        candidate.metadata = {"content_provenance": {"model": model}}
        candidate.attempts.pop()
        self.assertEqual(pick(3), "native-sol")
        self.assertEqual(
            _next_native_review_route(candidate, routes, stage="review", route_models={provider: model},
                                      attempt_limits={provider: 3}, tier_limit=None,
                                      candidate_model_routes={model: provider}), provider,
        )

    def test_packaged_review_retries_the_bound_judge_until_the_combined_cap(self):
        from game_l10n.models import AttemptRecord, TranslationResult
        from game_l10n.native_review import _next_native_review_route

        model, provider = "fixture/qwen", "native-review-fallback"
        candidate = TranslationResult("draft", "S", "T", candidate_generation=1,
            metadata={"packaged_draft_review": {"provider": provider, "model": model, "max_calls": 40}},
            attempts=[AttemptRecord("review", provider, "error", model=model, ordinal=38, candidate_generation=1),
                      AttemptRecord("review-rewrite", "native-rewrite", "error", model=model, candidate_generation=1)])
        def pick():
            return _next_native_review_route(
                candidate, ["native-primary", provider], stage="review", route_models={provider: model},
                attempt_limits={provider: 40}, tier_limit=None, candidate_model_routes=None,
                model_limits={model: 40},
            )

        self.assertEqual(pick(), provider)
        candidate.attempts.append(AttemptRecord("review", provider, "refused", model=model, ordinal=39,
                                               candidate_generation=1))
        self.assertEqual(pick(), "")

    def test_packaged_review_rewrites_after_a_new_finding_without_replaying_it(self):
        from game_l10n.models import AttemptRecord, TranslationResult
        from game_l10n.native_review import _native_rewrite_round_limit_reached, _next_native_review_route

        model, reviewer, rewriter = "fixture/qwen", "native-review-fallback", "native-rewrite"
        candidate = TranslationResult("draft", "S", "T", candidate_generation=1,
            metadata={"packaged_draft_review": {"provider": reviewer, "model": model, "max_calls": 40}},
            attempts=[AttemptRecord("review-rewrite", rewriter, "success", model=model, candidate_generation=1)])
        def pick():
            return _next_native_review_route(
                candidate, ["native-other-rewrite", rewriter], stage="review-rewrite",
                route_models={reviewer: model, rewriter: model, "native-other-rewrite": "fixture/other"},
                attempt_limits={}, tier_limit=None, candidate_model_routes=None, model_limits={model: 40},
            )

        self.assertEqual(pick(), "")
        candidate.attempts.append(AttemptRecord("review", reviewer, "rewrite", model=model, ordinal=38,
                                               candidate_generation=1))
        self.assertFalse(_native_rewrite_round_limit_reached(candidate, 1))
        self.assertEqual(pick(), rewriter)
        candidate.attempts.append(AttemptRecord("review-rewrite", rewriter, "error", model=model,
                                               candidate_generation=1))
        self.assertEqual(pick(), "")

    def test_only_current_ok_is_accepted_and_other_targets_are_routed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            segments = [review_segment(f"fixture-{i}") for i in range(4)]
            source.write_text("\n".join(json.dumps(asdict(s)) for s in segments) + "\n")
            segments = read_segments(source)
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, segments, tasks, pass_kind="review")
            results.mkdir()
            texts = ['{"verdict":"ok","issues":[]}',
                     '{"verdict":"rewrite","issues":["voice"]}',
                     'this is not a judge verdict', '']
            rows = [{"target_id": s.id, "status": "success" if i < 3 else "error",
                     "text": texts[i], "issues": [] if i < 3 else ["worker_ended_without_result"]}
                    for i, s in enumerate(segments)]
            write_semantic_result_rows(results / "task-0001.jsonl", rows)
            import_native_wave(root, tasks / "manifest.json", results, 1)
            summary = collect_native_review(root, source, tasks / "manifest.json",
                                            root / "collected", tier="triage", sample_percent=0)
            self.assertEqual(summary["accepted"], 1)
            self.assertEqual(summary["strong_pending"], 3)
            self.assertEqual(summary["invalid_verdicts"], 1)
            metrics = json.loads((root / "collected/review-metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(metrics["verdicts"], {"approved": 1, "error": 2, "rewrite": 1})
            self.assertEqual(metrics["issue_code_counts"], {"voice": 1})
            accepted = read_translation_results(root / "collected/accepted.json")
            self.assertEqual(accepted[0].text, "T")
            self.assertEqual(accepted[0].candidate_digest, segments[0].metadata["_parr0t_candidate"]["digest"])
            pending = read_segments(root / "collected/strong-input.jsonl")
            self.assertEqual([s.id for s in pending], [s.id for s in segments[1:]])
            # Re-collection creates neither semantic calls nor duplicate attempts.
            again = collect_native_review(root, source, tasks / "manifest.json",
                                          root / "collected", tier="triage", sample_percent=0)
            self.assertEqual(summary, again)
            self.assertEqual(len(read_translation_results(root / "collected/accepted.json")[0].attempts), 1)

    def test_plain_verdict_grammar_preserves_rewrites_and_rejects_malformed_results(self):
        from game_l10n.native_review import _bound_result
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            texts = ["ok", "rewrite VOICE,voice", "REWRITE voice,", "REWRITE ,voice",
                     "REWRITE\nvoice", "OK\n", "REWRITE grammar"]
            segments = [review_segment(f"fixture-{i}") for i in range(len(texts))]
            source = root / "source.jsonl"
            source.write_text("\n".join(json.dumps(asdict(s)) for s in segments) + "\n")
            segments = read_segments(source)
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, segments, tasks, pass_kind="review")
            results.mkdir()
            write_semantic_result_rows(
                results / "task-0001.jsonl",
                [
                    {"target_id": s.id, "status": "success", "text": text}
                    for s, text in zip(segments, texts, strict=True)
                ],
            )
            import_native_wave(root, tasks / "manifest.json", results, 1)
            summary = collect_native_review(root, source, tasks / "manifest.json",
                                            root / "collected", tier="strong")
            accepted = read_translation_results(root / "collected/accepted.json")
            self.assertEqual([item.segment_id for item in accepted], [segments[0].id])
            rewrite = read_segments(root / "collected/rewrite-input.jsonl")
            self.assertEqual([item.id for item in rewrite], [segments[1].id])
            self.assertEqual(_bound_result(rewrite[0]).metadata["rewrite_issues"], ["voice"])
            fallback = read_segments(root / "collected/fallback-input.jsonl")
            self.assertEqual([item.id for item in fallback], [s.id for s in segments[2:]])
            self.assertEqual(summary["invalid_verdicts"], 5)

    def test_sample_and_high_risk_are_not_exempted_by_ok(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segment = review_segment("fixture-1")
            source = root / "source.jsonl"
            source.write_text(json.dumps(asdict(segment)) + "\n")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, [segment], tasks, pass_kind="review")
            results.mkdir()
            write_semantic_result_rows(
                results / "task-0001.jsonl",
                [{"target_id": segment.id, "status": "success", "text": "OK"}],
            )
            import_native_wave(root, tasks / "manifest.json", results, 1)
            triage = collect_native_review(root, source, tasks / "manifest.json",
                                           root / "triage", tier="triage", sample_percent=100)
            self.assertEqual(triage["accepted"], 0)
            self.assertEqual(triage["strong_pending"], 1)
            strong_source = root / "triage/strong-input.jsonl"
            strong_segments = read_segments(strong_source)
            strong_tasks = root / "strong-tasks"
            prepare_native_tasks(root, strong_source, strong_segments, strong_tasks, pass_kind="review")
            import_native_wave(root, strong_tasks / "manifest.json", results, 1)
            strong = collect_native_review(root, strong_source, strong_tasks / "manifest.json",
                                           root / "strong", tier="strong")
            self.assertEqual(strong["accepted"], 1)
            accepted = read_translation_results(root / "strong/accepted.json")[0]
            self.assertEqual([a.stage for a in accepted.attempts], ["review-triage", "review"])
            from game_l10n.models import GlossaryEntry
            checked = collect_native_review(root, strong_source, strong_tasks / "manifest.json",
                root / "glossary-check", tier="strong", glossary=[GlossaryEntry("S", "REQUIRED")])
            self.assertEqual(checked["accepted"], 0)
            self.assertEqual(checked["rewrite_pending"], 1)

    def test_arbitrary_success_text_never_approves(self):
        from game_l10n.native_review import _compact_verdict
        for text in ('{"decision":"approved"}', '{"verdict":"ok","issues":["voice"]}',
                     '{"verdict":"rewrite","issues":[]}', 'translated text'):
            with self.assertRaises(Exception):
                _compact_verdict(text)

    def test_fallback_locks_results_and_rewrite_requires_fresh_confirmation(self):
        from game_l10n.models import (AgentEnvelope, AgentStatus, AttemptRecord,
                                      ContextPack, ReviewVerdictEnvelope, ReviewVerdict)
        from game_l10n.native_review import (_bound_result, _pending_segment,
                                            process_native_review_followup)
        from game_l10n.orchestrator import LocalizationOrchestrator
        from game_l10n.store import stable_hash
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = review_segment("fixture-1")
            result = _bound_result(base)
            result.attempts.append(AttemptRecord("review", "native-sol", "error", candidate_generation=1))
            segment = _pending_segment(base, result)
            source = root / "fallback.jsonl"
            source.write_text(json.dumps(asdict(segment)) + "\n")
            calls = []
            def judge(result, *args):
                calls.append("judge")
                result.attempts.append(AttemptRecord("review", "native-looking-adapter", "approved", candidate_generation=1))
                return ReviewVerdictEnvelope(ReviewVerdict.OK)
            fake = SimpleNamespace(
                registry=SimpleNamespace(get=lambda name: SimpleNamespace(name=name, fingerprint=lambda: {"name": name})),
                context_pack=ContextPack(), glossary=[], project=SimpleNamespace(target_language=""),
                config=OrchestratorConfig(["native-looking-adapter"], ["native-looking-adapter"], require_review=False,
                                          review_attempt_limits={"native-looking-adapter": 1},
                                          rewriter_chain=["native-looking-adapter"]),
                _judge_with_refusal_retry=judge,
            )
            first = process_native_review_followup(root, source, root / "out", fake,
                                                   operation="judge", deadline_epoch=time.time()+60,
                                                   primary_review_provider="native-sol")
            second = process_native_review_followup(root, source, root / "out", fake,
                                                    operation="judge", primary_review_provider="native-sol")
            self.assertEqual(first["accepted"], 1)
            self.assertEqual(second["executed"], 0)
            self.assertEqual(second["deadline_pending"], 0)
            self.assertEqual(calls, ["judge"])
            result.attempts[-1].status = "rewrite"
            result.metadata["rewrite_issues"] = ["voice"]
            source = root / "rewrite.jsonl"
            source.write_text(json.dumps(asdict(_pending_segment(base, result))) + "\n")
            def rewrite(result, *args):
                result.attempts.append(AttemptRecord("review-rewrite", "native-looking-adapter", "success", candidate_generation=1))
                return AgentEnvelope(AgentStatus.SUCCESS, "REVISED")
            fake._rewrite_with_refusal_retry = rewrite
            fake._set_candidate = LocalizationOrchestrator._set_candidate
            summary = process_native_review_followup(root, source, root / "rewrite-out", fake,
                                                     operation="rewrite", deadline_epoch=time.time()+60,
                                                     primary_review_provider="native-sol")
            self.assertEqual(summary["accepted"], 0)
            self.assertEqual(summary["confirmation_pending"], 1)
            confirmation = read_segments(root / "rewrite-out/confirmation-input.jsonl")[0]
            binding = confirmation.metadata["_parr0t_candidate"]
            self.assertEqual(binding["generation"], 2)
            self.assertEqual(binding["digest"], stable_hash("REVISED"))

    @staticmethod
    def _followup_fixture(root, *, operation, attempts, routes, response):
        from game_l10n.models import AttemptRecord, ContextPack
        from game_l10n.native_review import _bound_result, _pending_segment
        from game_l10n.orchestrator import LocalizationOrchestrator
        base = review_segment("fixture")
        result = _bound_result(base)
        result.attempts = [
            AttemptRecord("review", "configured-primary",
                          "error" if operation == "judge" else "rewrite", candidate_generation=1),
            *attempts,
        ]
        if operation == "rewrite":
            result.metadata["rewrite_issues"] = ["voice"]
        source = root / "input.jsonl"
        source.write_text(json.dumps(asdict(_pending_segment(base, result))) + "\n", encoding="utf-8")
        (root / "game-l10n.json").write_text(json.dumps({
            "routing": {"reviewers": ["configured-primary", *routes]},
        }), encoding="utf-8")
        fake = SimpleNamespace(
            registry=SimpleNamespace(get=lambda name: SimpleNamespace(
                name=name, fingerprint=lambda: {"name": name})),
            context_pack=ContextPack(), glossary=[], project=SimpleNamespace(target_language=""),
            config=OrchestratorConfig(
                routes, routes, require_review=False,
                review_attempt_limits={route: 1 for route in routes}, rewriter_chain=routes,
            ),
            _judge_with_refusal_retry=response, _rewrite_with_refusal_retry=response,
            _set_candidate=LocalizationOrchestrator._set_candidate,
        )
        return source, fake

    def test_failed_rewrite_advances_to_next_route_and_locks_confirmation_cache(self):
        from game_l10n.models import AgentEnvelope, AgentStatus, AttemptRecord
        from game_l10n.native_review import _bound_result, process_native_review_followup
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []
            def rewrite(result, provider, *args):
                calls.append(provider.name)
                result.attempts.append(AttemptRecord(
                    "review-rewrite", provider.name, "success", candidate_generation=1))
                return AgentEnvelope(AgentStatus.SUCCESS, "REVISED")
            source, fake = self._followup_fixture(root, operation="rewrite", attempts=[
                AttemptRecord("review-rewrite", "external-a", "error", candidate_generation=1),
                AttemptRecord("review-rewrite", "external-b", "error", candidate_generation=0),
            ], routes=["external-a", "external-b"], response=rewrite)
            original = source.read_bytes()
            first = process_native_review_followup(root, source, root / "out", fake, operation="rewrite")
            self.assertEqual((first["executed"], first["accepted"], first["confirmation_pending"]), (1, 0, 1))
            confirmation = read_segments(root / "out/confirmation-input.jsonl")[0]
            candidate = _bound_result(confirmation)
            self.assertEqual((candidate.text, candidate.candidate_generation), ("REVISED", 2))
            self.assertEqual(confirmation.metadata["_parr0t_candidate"]["provider"], "external-b")
            snapshots = {name: (root / "out" / name).read_bytes() for name in
                         ("results.json", "accepted.json", "confirmation-input.jsonl")}
            second = process_native_review_followup(root, source, root / "out", fake, operation="rewrite")
            self.assertEqual((second["executed"], second["confirmation_pending"]), (0, 1))
            self.assertEqual(calls, ["external-b"])
            self.assertEqual(source.read_bytes(), original)
            for name, content in snapshots.items():
                self.assertEqual((root / "out" / name).read_bytes(), content)

    def test_failed_followup_cache_advances_then_exhausts_without_replay(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, process_native_review_followup
        for operation in ("judge", "rewrite"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                calls = []
                def fail(result, provider, *args):
                    calls.append(provider.name)
                    result.attempts.append(AttemptRecord(
                        "review" if operation == "judge" else "review-rewrite",
                        provider.name, "error", candidate_generation=result.candidate_generation))
                    return None
                source, fake = self._followup_fixture(root, operation=operation, attempts=[],
                    routes=["external-a", "external-b"], response=fail)
                for expected in (1, 1, 0, 0):
                    summary = process_native_review_followup(
                        root, source, root / "out", fake, operation=operation)
                    self.assertEqual((summary["executed"], summary["unresolved"], summary["accepted"]),
                                     (expected, 1, 0))
                self.assertEqual(calls, ["external-a", "external-b"])
                pending = _bound_result(read_segments(root / "out/unresolved-input.jsonl")[0])
                self.assertEqual(pending.text, "T")
                self.assertEqual(pending.candidate_generation, 1)
                self.assertFalse(pending.acceptance_authority)
                self.assertEqual([a.provider for a in pending.attempts[-2:]], calls)

    def test_unstarted_authentication_block_does_not_write_review_checkpoint(self):
        from game_l10n.models import (
            AgentEnvelope, AgentStatus, AttemptRecord, ReviewVerdict, ReviewVerdictEnvelope,
        )
        from game_l10n.native_review import _bound_result, process_native_review_followup

        for operation in ("judge", "rewrite"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                blocked = {"external-a", "external-b"}
                stage = "review" if operation == "judge" else "review-rewrite"

                def respond(result, provider, *args):
                    if provider.name in blocked:
                        result.metadata["provider_authentication_blocked"] = True
                        result.errors.append("fixture unstarted")
                        return None
                    if provider.name == "external-a":
                        # An actual attempted failure is still recorded, even with the marker.
                        result.metadata["provider_authentication_blocked"] = True
                        result.attempts.append(AttemptRecord(stage, provider.name, "error", candidate_generation=1))
                        return None
                    status = "approved" if operation == "judge" else "success"
                    result.attempts.append(AttemptRecord(stage, provider.name, status, candidate_generation=1))
                    return (ReviewVerdictEnvelope(ReviewVerdict.OK) if operation == "judge"
                            else AgentEnvelope(AgentStatus.SUCCESS, "REVISED"))

                source, fake = self._followup_fixture(root, operation=operation, attempts=[],
                    routes=["external-a", "external-b"], response=respond)
                output = root / "out"

                def followup():
                    return process_native_review_followup(root, source, output, fake, operation=operation)

                def counts(summary):
                    return (summary["executed"], summary["authentication_pending"], summary["deadline_pending"])

                self.assertEqual(counts(followup()), (0, 1, 0))
                self.assertFalse((output / "results.json").exists())
                self.assertEqual(read_segments(output / "unresolved-input.jsonl"), read_segments(source))
                blocked.remove("external-a")
                self.assertEqual(counts(followup()), (1, 0, 0))
                checkpoint = (output / "results.json").read_bytes()
                self.assertEqual(counts(followup()), (0, 1, 0))
                self.assertEqual((output / "results.json").read_bytes(), checkpoint)
                pending = _bound_result(read_segments(output / "unresolved-input.jsonl")[0])
                self.assertEqual([a.provider for a in pending.attempts], ["configured-primary", "external-a"])
                self.assertEqual(pending.errors, [])
                blocked.remove("external-b")
                recovered = followup()
                self.assertEqual(counts(recovered), (1, 0, 0))
                self.assertEqual(recovered["accepted" if operation == "judge" else "confirmation_pending"], 1)

    def test_exhausted_rewrite_history_stays_pending_without_provider_lookup(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import process_native_review_followup
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, fake = self._followup_fixture(root, operation="rewrite", attempts=[
                AttemptRecord("review-rewrite", route, "error", candidate_generation=1)
                for route in ("external-a", "external-b")
            ], routes=["external-a", "external-b"], response=None)
            def unexpected(route):
                self.fail("exhausted rewrite must not resolve another provider")
            fake.registry.get = unexpected
            summary = process_native_review_followup(root, source, root / "out", fake, operation="rewrite")
            self.assertEqual((summary["executed"], summary["unresolved"], summary["accepted"]), (0, 1, 0))
            self.assertEqual(read_translation_results(root / "out/accepted.json"), [])

    def test_judge_preserves_external_then_native_route_order(self):
        from game_l10n.errors import ConfigurationError
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import process_native_review_followup
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []
            def fail(result, provider, *args):
                calls.append(provider.name)
                result.attempts.append(AttemptRecord(
                    "review", provider.name, "error", candidate_generation=1))
                return None
            source, fake = self._followup_fixture(root, operation="judge", attempts=[],
                routes=["external-a", "native-second", "external-b"], response=fail)
            get = fake.registry.get
            def provider(route):
                if route == "native-second":
                    raise ConfigurationError("native route")
                return get(route)
            fake.registry.get = provider
            first = process_native_review_followup(root, source, root / "out", fake, operation="judge")
            self.assertEqual(first["executed"], 1)
            saved = (root / "out/results.json").read_bytes()
            with self.assertRaisesRegex(ValueError, "NATIVE_FALLBACK_REQUIRED"):
                process_native_review_followup(root, source, root / "out", fake, operation="judge")
            self.assertEqual(calls, ["external-a"])
            self.assertEqual((root / "out/results.json").read_bytes(), saved)

    def test_default_primary_uses_configured_role_and_current_generation_only(self):
        from game_l10n.models import AttemptRecord
        from game_l10n.native_review import _bound_result, _pending_segment, process_native_review_followup
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, fake = self._followup_fixture(root, operation="judge", attempts=[],
                routes=["external-a"], response=None)
            base = read_segments(source)[0]
            result = _bound_result(base)
            for provider, generation in (("foreign-primary", 1), ("configured-primary", 0)):
                result.attempts = [AttemptRecord("review", provider, "error", candidate_generation=generation)]
                source.write_text(json.dumps(asdict(_pending_segment(base, result))) + "\n", encoding="utf-8")
                with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, "PRIMARY_BARRIER_REQUIRED"):
                    process_native_review_followup(root, source, root / "wrong", fake,
                        operation="judge", deadline_epoch=0)
                if generation == 1:
                    explicit = process_native_review_followup(root, source, root / "explicit", fake,
                        operation="judge", deadline_epoch=0, primary_review_provider=provider)
                    self.assertEqual((explicit["executed"], explicit["unresolved"]), (0, 1))
            result.attempts = [
                AttemptRecord("review", "configured-primary", "rewrite", ordinal=4, candidate_generation=0),
                AttemptRecord("review", "configured-primary", "rewrite", candidate_generation=1),
            ]
            source.write_text(json.dumps(asdict(_pending_segment(base, result))) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "FALLBACK_NOT_FAILED"):
                process_native_review_followup(root, source, root / "limit", fake,
                    operation="judge", deadline_epoch=0, primary_review_limit=2)
            result.attempts[-1].ordinal = 2
            source.write_text(json.dumps(asdict(_pending_segment(base, result))) + "\n", encoding="utf-8")
            summary = process_native_review_followup(root, source, root / "limit", fake,
                operation="judge", deadline_epoch=0, primary_review_limit=2)
            self.assertEqual((summary["executed"], summary["unresolved"]), (0, 1))
            (root / "game-l10n.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "PRIMARY_BARRIER_REQUIRED"):
                process_native_review_followup(root, source, root / "unbound", fake,
                    operation="judge", deadline_epoch=0, primary_review_limit=2)
            explicit = process_native_review_followup(root, source, root / "bound", fake,
                operation="judge", deadline_epoch=0, primary_review_limit=2,
                primary_review_provider="configured-primary")
            self.assertEqual((explicit["executed"], explicit["unresolved"]), (0, 1))

    def test_independent_accepted_followup_stays_immutable_while_sibling_advances(self):
        from dataclasses import replace
        from game_l10n.models import AttemptRecord, ReviewVerdict, ReviewVerdictEnvelope
        from game_l10n.native_review import process_native_review_followup
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []
            def judge(result, provider, *args):
                calls.append((result.segment_id, provider.name))
                approved = result.segment_id == "ready" or provider.name == "external-b"
                result.attempts.append(AttemptRecord(
                    "review", provider.name, "approved" if approved else "error",
                    candidate_generation=result.candidate_generation))
                return ReviewVerdictEnvelope(ReviewVerdict.OK) if approved else None
            source, fake = self._followup_fixture(root, operation="judge", attempts=[],
                routes=["external-a", "external-b"], response=judge)
            segment = read_segments(source)[0]
            source.write_text("".join(
                json.dumps(asdict(replace(segment, id=target))) + "\n"
                for target in ("ready", "pending")
            ), encoding="utf-8")
            original = source.read_bytes()
            first = process_native_review_followup(root, source, root / "out", fake, operation="judge")
            self.assertEqual((first["executed"], first["accepted"], first["unresolved"]), (2, 1, 1))
            ready = read_translation_results(root / "out/results.json")[0].to_dict()
            second = process_native_review_followup(root, source, root / "out", fake, operation="judge")
            self.assertEqual((second["executed"], second["accepted"], second["unresolved"]), (1, 2, 0))
            self.assertEqual(read_translation_results(root / "out/results.json")[0].to_dict(), ready)
            self.assertEqual(calls.count(("ready", "external-a")), 1)
            self.assertEqual([provider for target, provider in calls if target == "pending"],
                             ["external-a", "external-b"])
            cache = (root / "out/results.json").read_bytes()
            third = process_native_review_followup(root, source, root / "out", fake, operation="judge")
            self.assertEqual((third["executed"], third["accepted"]), (0, 2))
            self.assertEqual((root / "out/results.json").read_bytes(), cache)
            self.assertEqual(source.read_bytes(), original)

    def test_review_followup_cli_does_not_require_a_time_ceiling(self) -> None:
        from game_l10n.cli import build_parser, cmd_process_native_review_followup
        from game_l10n.errors import ConfigurationError

        args = build_parser().parse_args([
            "process-native-review-followup", "--workspace", "w", "--input", "i",
            "--output", "o", "--operation", "judge",
        ])
        self.assertIsNone(args.max_elapsed_minutes)
        args.max_elapsed_minutes = 5.0
        with self.assertRaisesRegex(ConfigurationError, "E_REVIEW_FALLBACK_BUDGET_INVALID"):
            cmd_process_native_review_followup(args)

    def test_fallback_judge_approval_cannot_waive_target_language(self) -> None:
        from game_l10n.models import AttemptRecord, ContextPack, ReviewVerdictEnvelope, ReviewVerdict
        from game_l10n.native_review import _bound_result, _pending_segment, process_native_review_followup
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = review_segment("fixture-1", candidate="untranslated latin sentence")
            result = _bound_result(base)
            result.attempts.append(AttemptRecord("review", "native-sol", "error", candidate_generation=1))
            source = root / "fallback.jsonl"
            source.write_text(json.dumps(asdict(_pending_segment(base, result))) + "\n")
            def judge(result, *args):
                result.attempts.append(AttemptRecord("review", "deepseek", "approved", candidate_generation=result.candidate_generation))
                return ReviewVerdictEnvelope(ReviewVerdict.OK)
            fake = SimpleNamespace(
                registry=SimpleNamespace(get=lambda name: SimpleNamespace(name=name, fingerprint=lambda: {"name": name})),
                context_pack=ContextPack(), glossary=[], project=SimpleNamespace(target_language="ko"),
                config=OrchestratorConfig(["deepseek"], ["deepseek"], require_review=False,
                                          review_attempt_limits={"deepseek": 1}),
                _judge_with_refusal_retry=judge,
            )
            summary = process_native_review_followup(root, source, root / "out", fake,
                operation="judge", primary_review_provider="native-sol")
            # A cache written before the gate existed: the same row stored as approved.
            cache = root / "out" / "results.json"
            rows = json.loads(cache.read_text(encoding="utf-8"))
            rows["results"][0]["status"] = "reviewed"
            cache.write_text(json.dumps(rows), encoding="utf-8")
            resumed = process_native_review_followup(root, source, root / "out", fake,
                operation="judge", primary_review_provider="native-sol")
        self.assertEqual(summary["accepted"], 0)
        self.assertEqual(summary["rewrite_pending"], 1)
        self.assertEqual((resumed["executed"], resumed["accepted"], resumed["rewrite_pending"]), (0, 0, 1))

    def test_rewrite_issue_codes_keep_judge_and_validator_findings(self) -> None:
        from game_l10n.models import ValidationIssue
        from game_l10n.review_selection import rewrite_issue_codes

        integrity = [ValidationIssue("glossary-missing", "x"), ValidationIssue("ui-length-limit", "y")]
        self.assertEqual(
            rewrite_issue_codes(["meaning", "omission"], integrity, language_risk=True),
            ["terminology", "length_risk", "fluency", "meaning", "omission"],
        )
        # The cap applies to judge codes alone, never to hard-gate findings.
        self.assertEqual(
            rewrite_issue_codes(
                ["meaning", "voice", "register", "literalism"],
                [ValidationIssue("glossary-missing", "x")], language_risk=True,
            ),
            [
                "terminology",
                "fluency",
                "meaning",
                "voice",
                "register",
                "literalism",
            ],
        )
        self.assertEqual(rewrite_issue_codes(["voice"], language_risk=True), ["fluency", "voice"])
        self.assertEqual(rewrite_issue_codes(), ["formatting"])

    def test_native_triage_ok_escalates_cue_and_fallback_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            segments = [review_segment(f"fixture-{i}") for i in range(3)]
            segments[2].metadata["_parr0t_candidate"]["provider"] = "fixture-fallback"
            source.write_text("\n".join(json.dumps(asdict(s)) for s in segments) + "\n")
            segments = read_segments(source)
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, segments, tasks, pass_kind="review")
            results.mkdir()
            write_semantic_result_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": s.id,
                        "status": "success",
                        "text": '{"verdict":"ok","issues":[]}',
                    }
                    for s in segments
                ],
            )
            import_native_wave(root, tasks / "manifest.json", results, 1)
            summary = collect_native_review(
                root, source, tasks / "manifest.json", root / "collected", tier="triage",
                sample_percent=0, reference_cues=({"evidence_line_ids": ["fixture-1"]},),
                primary_translator="fixture",
            )
            pending = {s.id: s for s in read_segments(root / "collected/strong-input.jsonl")}
        self.assertEqual(summary["accepted"], 1)
        self.assertEqual(sorted(pending), ["fixture-1", "fixture-2"])
