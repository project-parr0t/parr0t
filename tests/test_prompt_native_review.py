from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from game_l10n.cli import build_parser
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.errors import ConfigurationError
from game_l10n.formats import read_segments, read_translation_results
from game_l10n.models import AttemptRecord, ContextPack
from game_l10n.native_pass import native_control_step, seal_native_wave_relay
from game_l10n.native_review import _bound_result, _pending_segment, process_native_review_followup
from game_l10n.native_runtime import record_native_launch
from game_l10n.orchestrator import OrchestratorConfig
from game_l10n.review_policy import judge_calls
from game_l10n.workspace import initialize_workspace, load_config
from tests.omp_isolation_fixture import bind_omp_isolation
from tests.test_native_pass import review_segment
from tests import write_semantic_result_rows


class PromptNativeReviewTests(unittest.TestCase):
    fallback_model = "fixture/exact-native-judge:high"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        sdk = root / "sdk"
        sdk.mkdir()
        self.root = root / "workspace"
        with patch("game_l10n.workspace.inventory_sdk_branches", return_value={
            "source": "fixture", "fingerprint": "fixture", "candidates": [],
        }):
            initialize_workspace(self.root, sdk, provider_preset="codex-app-deepseek",
                                 git_choice="disabled")
        bind_omp_isolation(self, self.root)
        establish_control_plane_entry(self.root)
        self.before = load_config(self.root)

    def cli(self, command, *arguments, expected_exit=0):
        args = build_parser().parse_args([command, "--workspace", str(self.root), *arguments])
        output = io.StringIO()
        with patch("game_l10n.cli.require_sdk_activation"), redirect_stdout(output):
            self.assertEqual(args.func(args), expected_exit)
        return json.loads(output.getvalue())

    def bind(self):
        self.cli("native-runtime", "--host", "omp",
                 "--model", "native-luna=fixture/exact-triager",
                 "--model", "native-sol=fixture/exact-primary-judge")

    def request_fallback(self):
        return self.cli("review-policy", "--fallback-model", self.fallback_model,
                        "--max-calls", "4", "--user-requested")

    def source(self, name, segments):
        path = self.root / name
        path.write_text("".join(json.dumps(asdict(segment)) + "\n" for segment in segments),
                        encoding="utf-8")
        return name

    def run_review(self, source, directory, tier, response, *, extra_rewrite=False, extra_review=False):
        output = (["--user-requested-additional-fallback-rewrite"] if extra_rewrite
                  else ["--user-requested-additional-fallback-review"] if extra_review
                  else ["--output", directory])
        kind = ["--pass-kind", "rewrite"] if tier == "rewrite" else ["--pass-kind", "review", "--review-tier", tier]
        prepared = self.cli("prepare-native-pass", "--input", source, *output, *kind,
                            "--max-records", "16", "--min-records", "1", "--max-workers", "1")
        manifest_path = Path(prepared["manifest"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        provider = manifest["route_binding"]["provider"]
        calls = Counter()
        launches = []
        for _ in range(8):
            step = native_control_step(self.root, manifest_path, self.root / (directory + "-results"),
                                       require_runtime=True, require_relay_receipt=True)
            if step["action"] == "aggregate_completed_pass":
                return manifest, calls, launches, step, prepared
            self.assertEqual(step["action"], "dispatch_isolated_wave_relay")
            relay_path = self.root / step["relay"]["dispatch"]
            relay = json.loads(relay_path.read_text(encoding="utf-8"))
            contract = relay["launch_contract"]
            self.assertEqual(contract["route"], provider)
            self.assertEqual(contract["spawn_model_parameter"], "tasks[].model")
            record_native_launch(self.root, relay_path, event="capability-available")
            for binding in relay["task_bindings"]:
                task = self.root / binding["task"]
                ids = [json.loads(line)["target_id"] for line in task.read_text(encoding="utf-8").splitlines()]
                record_native_launch(self.root, relay_path, event="worker-started", task=binding["task"],
                                     worker_id="fixture-worker", model=contract["model"],
                                     observed_model=contract["model"])
                rows = []
                for target in ids:
                    calls[target] += 1
                    status, text = response(target, calls[target])
                    rows.append({"target_id": target, "status": status, "text": text,
                                 "provider": provider, "issues": []})
                destination = self.root / binding["result"]
                write_semantic_result_rows(
                    destination, rows, manifest=manifest
                )
                launches.append((contract["route"], contract["model"], ids))
            seal_native_wave_relay(self.root, relay_path, relay_ended=True)
        self.fail("native review did not reach its existing bounded aggregation barrier")

    def collect(self, source, directory, output, tier):
        return self.cli("collect-native-review", "--input", source,
                        "--manifest", directory + "/manifest.json", "--output", output, "--tier", tier)

    def test_initial_exact_fallback_uses_native_manifest_and_locks_successes(self):
        self.request_fallback()
        self.bind()
        policy = self.cli("review-policy")
        self.assertEqual(policy["status"], "configured")
        rounds = self.cli("review-policy", "--review-max-rounds", "5", "--user-requested")
        self.assertEqual(rounds["review_max_rounds"], 5)
        self.assertEqual(rounds["review_limits"], policy["review_limits"])
        self.assertEqual(rounds["review_attempt_limits"], policy["review_attempt_limits"])
        self.assertEqual(rounds["requested_native_models"], policy["requested_native_models"])
        config = load_config(self.root)
        self.assertEqual(config["provider_preset"], "codex-app-deepseek")
        self.assertEqual(config["execution_mode"], self.before["execution_mode"])
        self.assertEqual(config["providers"], self.before["providers"])
        self.assertEqual(config["native_workflow"], self.before["native_workflow"])
        self.assertEqual(config["routing"]["reviewers"], ["native-sol", "native-review-fallback"])
        self.assertEqual(config["routing"]["review_attempt_limits"]["native-review-fallback"], 4)
        self.assertEqual(config["model_policy"]["native_roles"]["review-fallback"], self.fallback_model)
        for role in ("translators", "context_analyzers", "review_triagers", "rewriters"):
            self.assertEqual(config["routing"][role], self.before["routing"][role])

        ids = ["accepted"] + [f"pending-{index}" for index in range(8)]
        source = self.source("candidates.jsonl", [
            review_segment(target, candidate="\ub300\uc0c1") for target in ids
        ])
        triage, calls, _, _, _ = self.run_review(
            source, "triage", "triage", lambda *_: ("success", "REWRITE fixture"))
        self.assertEqual(triage["route_binding"]["provider"], "native-luna")
        self.assertEqual(calls, Counter({target: 1 for target in ids}))
        summary = self.collect(source, "triage", "triage-joined", "triage")
        self.assertEqual((summary["accepted"], summary["strong_pending"]), (0, 9))
        strong_input = "triage-joined/strong-input.jsonl"
        with self.assertRaises(ConfigurationError):
            self.cli("prepare-native-pass", "--input", strong_input, "--output", "skip-primary",
                     "--pass-kind", "review", "--review-tier", "strong",
                     "--native-provider", "native-review-fallback")
        self.assertFalse((self.root / "skip-primary").exists())

        primary, calls, _, done, _ = self.run_review(
            strong_input, "primary", "strong",
            lambda target, _: ("success", "OK") if target == "accepted" else ("refused", ""))
        self.assertEqual(primary["route_binding"]["provider"], "native-sol")
        self.assertEqual(calls["accepted"], 1)
        self.assertEqual([calls[target] for target in ids[1:]], [2] * 8)
        self.assertEqual(done["review_split"]["terminal_reason"], "review_call_limit")
        summary = self.collect(strong_input, "primary", "primary-joined", "strong")
        self.assertEqual((summary["accepted"], summary["fallback_pending"]), (1, 8))
        accepted_path = self.root / "primary-joined/accepted.json"
        primary_accepted = accepted_path.read_bytes()
        fallback_input = "primary-joined/fallback-input.jsonl"
        pending = read_segments(self.root / fallback_input)
        self.assertEqual([segment.id for segment in pending], ids[1:])
        self.assertEqual([judge_calls(_bound_result(segment).attempts, "native-sol")
                          for segment in pending], [2] * 8)

        with patch("game_l10n.cli._require_provider_credential", side_effect=AssertionError("credential requested")), \
             patch("game_l10n.cli._configured_fallback_orchestrator", side_effect=AssertionError("external factory constructed")):
            redirect = self.cli("process-native-review-followup", "--operation", "judge",
                                "--input", fallback_input, "--output", "fallback", expected_exit=1)
        self.assertEqual(redirect["action"], "prepare_native_pass")
        self.assertEqual(redirect["routes"], [{"provider": "native-review-fallback", "count": 8}])
        self.assertEqual(redirect["review_selection"]["routes"], {"judge_fallback": 8})

        def fallback_response(target, count):
            index = int(target.rsplit("-", 1)[1])
            required = 1 if index < 4 else 2 if index < 6 else 4
            return ("success", "OK") if count >= required else ("refused", "")

        fallback, calls, launches, _, _ = self.run_review(
            fallback_input, "fallback", "strong", fallback_response)
        self.assertEqual(fallback["route_binding"]["provider"], "native-review-fallback")
        self.assertTrue(launches)
        self.assertTrue(all(route == "native-review-fallback" and model == self.fallback_model
                            for route, model, _ in launches))
        self.assertNotIn("accepted", calls)
        self.assertEqual([calls[target] for target in ids[1:]], [1, 1, 1, 1, 2, 2, 4, 4])
        summary = self.collect(fallback_input, "fallback", "fallback-joined", "strong")
        self.assertEqual((summary["accepted"], summary["fallback_pending"]), (8, 0))
        self.assertEqual(accepted_path.read_bytes(), primary_accepted)
        fallback_accepted = read_translation_results(self.root / "fallback-joined/accepted.json")
        self.assertEqual([row.segment_id for row in fallback_accepted], ids[1:])
        for result in fallback_accepted:
            self.assertEqual(result.reviewer, "native-review-fallback")
            self.assertEqual(judge_calls(result.attempts, "native-sol"), 2)
            self.assertEqual(judge_calls(result.attempts, "native-review-fallback"), calls[result.segment_id])
            self.assertEqual(result.attempts[-1].model, self.fallback_model)
            self.assertNotIn("deepseek", [attempt.provider for attempt in result.attempts])
        self.assertEqual(read_segments(self.root / "fallback-joined/fallback-input.jsonl"), [])

    def test_runtime_role_arguments_require_host_and_preserve_other_slots(self):
        for arguments in (("--role-model", "strong-review=fixture/exact-strong"),
                          ("--user-requested-models",)):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, "require --host"):
                self.cli("native-runtime", *arguments)
        self.cli("native-runtime", "--host", "omp", "--role-model", "strong-review=fixture/exact-strong",
                 "--user-requested-models")
        config = load_config(self.root)
        self.assertEqual(config["routing"]["reviewers"], ["native-strong-review", "deepseek"])
        for role in ("translators", "context_analyzers", "review_triagers", "rewriters"):
            self.assertEqual(config["routing"][role], self.before["routing"][role])
        self.assertEqual(config["providers"], self.before["providers"])
        self.assertEqual(config["model_policy"]["native_roles"]["strong-review"], "fixture/exact-strong")
        source = self.source("overridden.jsonl", [review_segment("fixture", candidate="\ub300\uc0c1")])
        self.run_review(source, "triage", "triage", lambda *_: ("success", "REWRITE voice"))
        self.collect(source, "triage", "triage-joined", "triage")
        source = "triage-joined/strong-input.jsonl"
        manifest, calls, launches, _, _ = self.run_review(
            source, "overridden", "strong", lambda *_: ("success", "OK"))
        self.assertEqual(manifest["route_binding"]["provider"], "native-strong-review")
        self.assertEqual(calls, Counter({"fixture": 1}))
        self.assertEqual(launches[0][:2], ("native-strong-review", "fixture/exact-strong"))
        self.collect(source, "overridden", "overridden-joined", "strong")
        accepted = read_translation_results(self.root / "overridden-joined/accepted.json")
        self.assertEqual(accepted[0].reviewer, "native-strong-review")

    def test_external_followup_requires_collected_overridden_primary_failure(self):
        base = review_segment("fixture", candidate="\ub300\uc0c1")
        result = _bound_result(base)
        result.attempts.append(AttemptRecord("review", "native-strong-review", "error",
                                             candidate_generation=1))
        source = self.source("primary-failed.jsonl", [_pending_segment(base, result)])
        orchestrator = SimpleNamespace(
            registry=SimpleNamespace(get=lambda name: SimpleNamespace(
                name=name, fingerprint=lambda: {"name": name})),
            context_pack=ContextPack(),
            config=OrchestratorConfig(["deepseek"], ["deepseek"], require_review=False,
                                      review_attempt_limits={"deepseek": 1}),
        )
        with self.assertRaisesRegex(ValueError, "E_NATIVE_REVIEW_EVIDENCE_REQUIRED"):
            process_native_review_followup(
                self.root, self.root / source, self.root / "hand-labelled", orchestrator,
                operation="judge", deadline_epoch=0,
            )

        self.cli("native-runtime", "--host", "omp", "--role-model",
                 "strong-review=fixture/exact-strong", "--user-requested-models")
        source = self.source("candidates.jsonl", [base])
        self.run_review(source, "triage", "triage", lambda *_: ("success", "REWRITE voice"))
        self.collect(source, "triage", "triage-joined", "triage")
        strong = "triage-joined/strong-input.jsonl"
        self.run_review(strong, "primary", "strong", lambda *_: ("refused", ""))
        self.collect(strong, "primary", "primary-joined", "strong")
        failed = self.root / "primary-joined/fallback-input.jsonl"
        summary = process_native_review_followup(
            self.root, failed, self.root / "followup", orchestrator, operation="judge", deadline_epoch=0,
        )
        self.assertEqual((summary["executed"], summary["unresolved"]), (0, 1))
        self.assertEqual(summary["review_selection"]["routes"], {"judge_fallback": 1})

    def test_authorized_additional_fallback_preserves_audited_exhaustion(self):
        from game_l10n.native_pass import _native_review_call_budget

        self.cli("review-policy", "--fallback-model", self.fallback_model,
                 "--max-calls", "1", "--user-requested")
        self.bind()
        source = self.source("candidates.jsonl", [review_segment("fixture")])
        self.run_review(source, "triage", "triage", lambda *_: ("success", "REWRITE voice"))
        self.collect(source, "triage", "triage-joined", "triage")
        strong = "triage-joined/strong-input.jsonl"
        self.run_review(strong, "primary", "strong", lambda *_: ("refused", ""))
        self.collect(strong, "primary", "primary-joined", "strong")
        fallback = "primary-joined/fallback-input.jsonl"
        self.run_review(fallback, "fallback", "strong", lambda *_: ("refused", ""))
        self.collect(fallback, "fallback", "fallback-joined", "strong")
        exhausted = "fallback-joined/fallback-input.jsonl"
        prepared = self.cli("prepare-native-pass", "--input", exhausted,
                            "--pass-kind", "strong_review", "--user-requested-additional-fallback-review")
        self.assertEqual(prepared["additional_calls_per_target"], 1)
        self.assertEqual(prepared["review_selection"]["routes"], {"judge_fallback": 1})
        path = Path(prepared["manifest"])
        self.assertEqual(_native_review_call_budget(self.root, path, json.loads(path.read_text())), 1)

    def test_one_shot_rewrite_after_successful_round_requires_exact_capacity_and_confirmation(self):
        self.cli("review-policy", "--fallback-model", self.fallback_model,
                 "--max-calls", "2", "--user-requested")
        self.bind()
        self.cli("native-runtime", "--host", "omp", "--role-model",
                 "rewrite=" + self.fallback_model, "--user-requested-models")
        source = self.source("rewrite-candidates.jsonl", [review_segment("fixture", candidate="\uac00\ub098")])
        self.run_review(source, "rw-triage", "triage", lambda *_: ("success", "REWRITE voice"))
        self.collect(source, "rw-triage", "rw-triage-joined", "triage")
        strong = "rw-triage-joined/strong-input.jsonl"
        self.run_review(
            strong,
            "rw-strong",
            "strong",
            lambda *_: (
                "success",
                json.dumps({
                    "verdict": "rewrite",
                    "issues": ["voice"],
                    "findings": [{"issue": "voice", "candidate_span": "\uac00\ub098", "instruction": "adjust voice"}],
                }),
            ),
        )
        self.collect(strong, "rw-strong", "rw-strong-joined", "strong")
        first = "rw-strong-joined/rewrite-input.jsonl"
        self.run_review(first, "rw-first", "rewrite", lambda *_: ("success", "\ub098\ub2e4"))
        self.cli("collect-native-rewrite", "--input", first, "--manifest", "rw-first/manifest.json",
                 "--output", "rw-first-joined")
        confirm = "rw-first-joined/confirmation-input.jsonl"
        self.run_review(
            confirm,
            "rw-confirm",
            "strong",
            lambda *_: (
                "success",
                json.dumps({
                    "verdict": "rewrite",
                    "issues": ["voice"],
                    "findings": [{"issue": "voice", "candidate_span": "\ub098\ub2e4", "instruction": "adjust voice"}],
                }),
            ),
        )
        self.collect(confirm, "rw-confirm", "rw-confirm-joined", "strong")
        fallback = "rw-confirm-joined/fallback-input.jsonl"
        self.run_review(
            fallback,
            "rw-fallback",
            "strong",
            lambda *_: (
                "success",
                json.dumps({
                    "verdict": "rewrite",
                    "issues": ["voice"],
                    "findings": [{"issue": "voice", "candidate_span": "\ub098\ub2e4", "instruction": "adjust voice"}],
                }),
            ),
        )
        self.collect(fallback, "rw-fallback", "rw-fallback-joined", "strong")
        pending = "rw-fallback-joined/rewrite-input.jsonl"
        with self.assertRaisesRegex(ValueError, "E_NATIVE_REWRITE_LIMIT_REACHED"):
            self.cli("prepare-native-pass", "--input", pending, "--pass-kind", "rewrite", "--output", "rw-denied")
        with self.assertRaisesRegex(ConfigurationError, "E_ADDITIONAL_FALLBACK_SCOPE_INVALID"):
            self.cli("prepare-native-pass", "--input", pending, "--pass-kind", "rewrite",
                     "--user-requested-additional-fallback-rewrite")

        self.cli("review-policy", "--fallback-model", self.fallback_model,
                 "--max-calls", "3", "--user-requested")
        _, calls, launches, _, allowed = self.run_review(
            pending, "rw-extra", "rewrite", lambda *_: ("success", "\ub2e4\ub77c"), extra_rewrite=True,
        )
        self.assertEqual(calls, {"fixture": 1})
        self.assertEqual(launches, [("native-rewrite", self.fallback_model, ["fixture"])])
        result = self.cli("collect-native-rewrite", "--input", pending, "--manifest", allowed["manifest"],
                          "--output", "rw-extra-joined")
        self.assertEqual((result["confirmation_pending"], result["accepted"]), (1, 0))
        self.assertEqual(self.cli("review-policy")["review_max_rounds"], 2)

        final = "rw-extra-joined/confirmation-input.jsonl"
        with self.assertRaisesRegex(ConfigurationError, "E_NATIVE_CONFIRMATION_MODEL_LIMIT_REACHED"):
            self.cli("prepare-native-pass", "--input", final, "--pass-kind", "strong_review", "--output", "final-denied")
        _, final_calls, final_launches, _, final_pass = self.run_review(
            final, "final-review", "strong", lambda *_: ("success", "OK"), extra_review=True,
        )
        self.assertEqual(final_calls, {"fixture": 1})
        self.assertEqual(final_launches, [("native-review-fallback", self.fallback_model, ["fixture"])])
        collected = self.cli("collect-native-review", "--input", final, "--manifest", final_pass["manifest"],
                             "--output", "final-joined", "--tier", "strong")
        self.assertEqual(collected["accepted"], 1)
        self.assertEqual(self.cli("review-policy")["review_attempt_limits"]["native-review-fallback"], 3)


    def test_runtime_rejects_duplicate_or_malformed_role_arguments(self):
        for arguments in (("--role-model", "strong-review"),
                          ("--role-model", "strong-review=fixture/one", "--role-model", "strong-review=fixture/two")):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, "once per role"):
                self.cli("native-runtime", "--host", "omp", *arguments, "--user-requested-models")

    def test_additional_fallback_rewrite_honors_explicit_fallback_provider(self):
        self.cli("review-policy", "--fallback-model", self.fallback_model,
                 "--max-calls", "5", "--user-requested")
        self.bind()
        self.cli("native-runtime", "--host", "omp",
                 "--role-model", "rewrite=fixture/exact-primary-rewriter",
                 "--user-requested-models")
        cfg_path = self.root / "game-l10n.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["routing"]["rewriters"] = ["native-rewrite", "native-review-fallback"]
        cfg["routing"]["review_max_rounds"] = 5
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        source = self.source("rw-explicit-fallback.jsonl", [review_segment("fixture", candidate="\uac00\ub098")])
        self.run_review(source, "fb-triage", "triage", lambda *_: ("success", "REWRITE voice"))
        self.collect(source, "fb-triage", "fb-triage-joined", "triage")
        strong = "fb-triage-joined/strong-input.jsonl"
        self.run_review(
            strong, "fb-strong", "strong",
            lambda *_: ("success", json.dumps({
                "verdict": "rewrite",
                "issues": ["voice"],
                "findings": [{"issue": "voice", "candidate_span": "\uac00\ub098", "instruction": "adjust voice"}],
            })),
        )
        self.collect(strong, "fb-strong", "fb-strong-joined", "strong")
        primary_rw = "fb-strong-joined/rewrite-input.jsonl"
        self.run_review(primary_rw, "fb-primary-rw", "rewrite", lambda *_: ("refused", ""))
        self.cli("collect-native-rewrite", "--input", primary_rw,
                 "--manifest", "fb-primary-rw/manifest.json", "--output", "fb-primary-rw-joined")
        fallback_rw = "fb-primary-rw-joined/unresolved-input.jsonl"
        self.run_review(fallback_rw, "fb-fallback-rw", "rewrite", lambda *_: ("success", "\ub098\ub2e4"))
        self.cli("collect-native-rewrite", "--input", fallback_rw,
                 "--manifest", "fb-fallback-rw/manifest.json", "--output", "fb-fallback-rw-joined")
        confirm = "fb-fallback-rw-joined/confirmation-input.jsonl"
        self.run_review(
            confirm, "fb-confirm", "strong",
            lambda *_: ("success", json.dumps({
                "verdict": "rewrite",
                "issues": ["voice"],
                "findings": [{"issue": "voice", "candidate_span": "\ub098\ub2e4", "instruction": "adjust voice"}],
            })),
        )
        self.collect(confirm, "fb-confirm", "fb-confirm-joined", "strong")
        fb_confirm = "fb-confirm-joined/fallback-input.jsonl"
        self.run_review(
            fb_confirm, "fb-confirm-fb", "strong",
            lambda *_: ("success", json.dumps({
                "verdict": "rewrite",
                "issues": ["voice"],
                "findings": [{"issue": "voice", "candidate_span": "\ub098\ub2e4", "instruction": "adjust voice"}],
            })),
        )
        self.collect(fb_confirm, "fb-confirm-fb", "fb-confirm-fb-joined", "strong")
        fb_rw2 = "fb-confirm-fb-joined/rewrite-input.jsonl"
        self.run_review(fb_rw2, "fb-fallback-rw2", "rewrite", lambda *_: ("refused", ""))
        self.cli("collect-native-rewrite", "--input", fb_rw2,
                 "--manifest", "fb-fallback-rw2/manifest.json", "--output", "fb-fallback-rw2-joined")
        exhausted = "fb-fallback-rw2-joined/unresolved-input.jsonl"
        prepared = self.cli(
            "prepare-native-pass", "--input", exhausted, "--pass-kind", "rewrite",
            "--native-provider", "native-review-fallback",
            "--user-requested-additional-fallback-rewrite",
        )
        manifest = json.loads(Path(prepared["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["route_binding"]["provider"], "native-review-fallback")
        self.assertEqual(manifest["route_binding"]["model"], self.fallback_model)
        with self.assertRaisesRegex(ConfigurationError, "E_ADDITIONAL_FALLBACK_SCOPE_INVALID"):
            self.cli("prepare-native-pass", "--input", exhausted, "--pass-kind", "rewrite",
                     "--user-requested-additional-fallback-rewrite")


if __name__ == "__main__":
    unittest.main()
