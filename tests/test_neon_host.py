"""Synthetic tests for Neon root lifecycle and localhost OpenCodex proxy routing."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from game_l10n.cli import main
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.framework_session import framework_session_state
from game_l10n.models import Segment
from game_l10n.native_broker import probe_native_host, run_native_broker
from game_l10n.native_host import NEON_OPENCODEX_PROTOCOL, configure_native_host
from game_l10n.native_pass import native_control_step, prepare_native_tasks
from game_l10n.native_runtime import configure_native_runtime, native_runtime
from game_l10n.store import stable_hash
from game_l10n.workspace import initialize_workspace


class NeonHostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.sdk = self.root / "sdk"
        self.sdk.mkdir()
        initialize_workspace(self.workspace, self.sdk, git_choice="disabled")
        establish_control_plane_entry(self.workspace)

        self.requests: list[tuple[str, str, dict | None]] = []
        fixture = self

        class MockOpenCodexHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fixture.requests.append(("GET", self.path, None))
                if self.path == "/v1/models":
                    self.send_json(200, {
                        "object": "list",
                        "data": [
                            {"id": "gpt-6-luna"},
                            {"id": "gpt-6.1-sol"},
                            {"id": "vllm/fixture/Model-V1"},
                        ],
                    })
                    return
                self.send_json(404, {"error": "not_found"})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8")
                body = json.loads(raw)
                fixture.requests.append(("POST", self.path, body))
                if self.path == "/v1/responses":
                    assert isinstance(body["input"], list) and body["input"], "responses input must be message list"
                    user_payload = json.loads(body["input"][-1]["content"])
                    schema_name = body["text"]["format"]["name"]
                    if schema_name == "parr0t_canary_probe":
                        reply = {"canary": user_payload["canary"]}
                    elif schema_name == "parr0t_native_translation_batch":
                        reply = {
                            "rows": [
                                {"target_id": item["target_id"], "status": "success", "text": "TRANSLATED " + item["source"]}
                                for item in user_payload["items"]
                            ]
                        }
                    elif schema_name == "parr0t_native_review_batch":
                        has_findings = "findings" in body["text"]["format"]["schema"]["properties"]["rows"]["items"]["properties"]
                        rows = []
                        for item in user_payload["items"]:
                            if has_findings:
                                rows.append({
                                    "target_id": item["target_id"],
                                    "verdict": "rewrite",
                                    "issues": ["fluency"],
                                    "findings": [{
                                        "issue": "fluency",
                                        "candidate_span": item["candidate_translation"],
                                        "instruction": "Use natural synthetic phrasing.",
                                    }],
                                })
                            else:
                                rows.append({
                                    "target_id": item["target_id"],
                                    "verdict": "ok",
                                    "issues": [],
                                })
                        reply = {"rows": rows}
                    else:
                        reply = {"rows": []}
                    self.send_json(200, {
                        "status": "completed",
                        "output": [{
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps(reply)}],
                        }],
                        "usage": {"input_tokens": 42},
                    })
                    return

                if self.path == "/v1/chat/completions":
                    user_payload = json.loads(body["messages"][-1]["content"])
                    if "canary" in user_payload:
                        reply = {"canary": user_payload["canary"]}
                    else:
                        reply = {
                            "rows": [
                                {"target_id": item["target_id"], "verdict": "ok", "issues": []}
                                for item in user_payload["items"]
                            ]
                        }
                    self.send_json(200, {
                        "choices": [{
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": json.dumps(reply)},
                        }],
                        "usage": {"prompt_tokens": 17},
                    })
                    return
                self.send_json(404, {"error": "not_found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenCodexHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self._close_server)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/v1"

    def _close_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def _cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_neon_root_lifecycle_requires_user_request_and_blocks_omp_env(self) -> None:
        code, _, err = self._cli(
            "framework-mode", "--workspace", str(self.workspace),
            "--mode", "pause", "--neon-root-session", "session-1",
        )
        self.assertEqual(code, 2)
        self.assertIn("E_FRAMEWORK_USER_REQUEST_REQUIRED", err)

        with patch.dict(os.environ, {"PARR0T_OMP_PROMPT_SESSION": "omp-session"}):
            code, _, err = self._cli(
                "framework-mode", "--workspace", str(self.workspace),
                "--mode", "pause", "--user-requested", "--neon-root-session", "session-1",
            )
            self.assertEqual(code, 2)
            self.assertIn("E_FRAMEWORK_APPROVAL_INVALID", err)

        code, out, err = self._cli(
            "framework-mode", "--workspace", str(self.workspace),
            "--mode", "pause", "--user-requested", "--neon-root-session", "session-1",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["framework_session"]["mode"], "pause")
        self.assertEqual(framework_session_state(self.workspace)["mode"], "pause")

        code, out, err = self._cli(
            "framework-mode", "--workspace", str(self.workspace),
            "--mode", "localization", "--user-requested", "--neon-root-session", "session-2",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["framework_session"]["mode"], "localization")
        consumed = list((self.workspace / ".game-l10n/framework-approvals").glob("*.consumed.json"))
        self.assertEqual(len(consumed), 2)

    def test_neon_opencodex_proxy_probe_and_multiwave_pass(self) -> None:
        configure_native_host(
            self.workspace, "neon", self.endpoint,
            protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2,
        )
        configure_native_runtime(
            self.workspace, "neon",
            {
                "native-luna": "opencodex/gpt-6-luna:high",
                "native-strong-review": "opencodex/gpt-6.1-sol:high",
                "native-review-fallback": "opencodex/vllm/fixture-Model-V1",
            },
        )
        rt = native_runtime(self.workspace, required=True)
        self.assertEqual(rt["host"], "neon")
        self.assertEqual(rt["transport"], "native-host-api")

        # Live canary probes for both Responses (:high) and vLLM Chat Completions (hyphen->slash).
        luna_probe = probe_native_host(self.workspace, "native-luna", live=True, poll_seconds=0)
        self.assertTrue(luna_probe["execution_verified"])
        fallback_probe = probe_native_host(self.workspace, "native-review-fallback", live=True, poll_seconds=0)
        self.assertTrue(fallback_probe["execution_verified"])
        responses_posts = [body for method, path, body in self.requests if method == "POST" and path == "/v1/responses"]
        self.assertEqual(responses_posts[-1]["model"], "gpt-6-luna")
        self.assertEqual(responses_posts[-1]["reasoning"], {"effort": "high"})
        chat_posts = [body for method, path, body in self.requests if method == "POST" and path == "/v1/chat/completions"]
        self.assertEqual(chat_posts[-1]["model"], "vllm/fixture/Model-V1")

        # Execute a 2-wave translation pass via broker.
        segments = [
            Segment("seg-1", "SYNTHETIC_ONE"),
            Segment("seg-2", "SYNTHETIC_TWO"),
            Segment("seg-3", "SYNTHETIC_THREE"),
        ]
        source = self.workspace / "source.jsonl"
        source.write_text("".join(json.dumps(asdict(item)) + "\n" for item in segments), encoding="utf-8")
        tasks_dir = self.workspace / "tasks"
        results_dir = self.workspace / "results"
        prepare_native_tasks(
            self.workspace, source, segments, tasks_dir,
            max_records=1, min_records=1, max_workers=2,
            route_binding={"provider": "native-luna", "model": "opencodex/gpt-6-luna:high", "attempt": 1},
        )
        while True:
            step = native_control_step(
                self.workspace, tasks_dir / "manifest.json", results_dir,
                require_relay_receipt=True, require_runtime=True,
            )
            if step["action"] == "aggregate_completed_pass":
                break
            self.assertEqual(step["action"], "dispatch_isolated_wave_relay")
            self.assertEqual(step["relay"]["executor"], "native-host-api")
            sealed = run_native_broker(self.workspace, self.workspace / step["relay"]["dispatch"], poll_seconds=0)
            self.assertFalse(sealed["issue_codes"])
            self.assertNotIn("SYNTHETIC_ONE", json.dumps(sealed))
        self.assertEqual(step["counts"]["imported_waves"], 2)
        self.assertEqual(step["counts"]["imported_tasks"], 3)
        first_result = json.loads((results_dir / "task-0001.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(first_result["status"], "success")
        self.assertEqual(first_result["text"], "TRANSLATED SYNTHETIC_ONE")
        self.assertEqual(first_result["content_provenance"]["model"], "opencodex/gpt-6-luna:high")

        # Triage review followed by strong review with candidate-bound-v1 findings.
        config_path = self.workspace / "game-l10n.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg["routing"]["review_triagers"] = ["native-luna"]
        cfg["routing"]["reviewers"] = ["native-strong-review", "native-review-fallback"]
        config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        from game_l10n.native_review import collect_native_review

        cand = "TRANSLATED SYNTHETIC_ONE"
        triage_segments = [
            Segment(
                "seg-1", "SYNTHETIC_ONE",
                metadata={
                    "high_risk": True,
                    "_parr0t_candidate": {"text": cand, "generation": 1, "digest": stable_hash(cand), "provider": "native-luna"},
                },
            )
        ]
        triage_source = self.workspace / "triage-source.jsonl"
        triage_source.write_text(json.dumps(asdict(triage_segments[0])) + "\n", encoding="utf-8")
        triage_tasks = self.workspace / "triage-tasks"
        triage_results = self.workspace / "triage-results"
        prepare_native_tasks(
            self.workspace, triage_source, triage_segments, triage_tasks,
            pass_kind="review", review_tier="triage",
            max_records=1, min_records=1, max_workers=1,
            route_binding={"provider": "native-luna", "model": "opencodex/gpt-6-luna:high", "attempt": 1},
        )
        triage_step = native_control_step(
            self.workspace, triage_tasks / "manifest.json", triage_results,
            require_relay_receipt=True, require_runtime=True,
        )
        triage_sealed = run_native_broker(self.workspace, self.workspace / triage_step["relay"]["dispatch"], poll_seconds=0)
        self.assertFalse(triage_sealed["issue_codes"])
        triage_done = native_control_step(
            self.workspace, triage_tasks / "manifest.json", triage_results,
            require_relay_receipt=True, require_runtime=True,
        )
        self.assertEqual(triage_done["action"], "aggregate_completed_pass")
        triage_out = self.workspace / "triage-collected"
        collected = collect_native_review(
            self.workspace, triage_source, triage_tasks / "manifest.json", triage_out,
            tier="triage", target_language="ko",
        )
        self.assertEqual(collected["strong_pending"], 1)

        strong_probe = probe_native_host(self.workspace, "native-strong-review", live=True, poll_seconds=0)
        self.assertTrue(strong_probe["execution_verified"])
        rev_source = triage_out / "strong-input.jsonl"
        rev_segments = [Segment(**json.loads(line)) for line in rev_source.read_text(encoding="utf-8").splitlines() if line.strip()]
        rev_tasks = self.workspace / "rev-tasks"
        rev_results = self.workspace / "rev-results"
        prepare_native_tasks(
            self.workspace, rev_source, rev_segments, rev_tasks,
            pass_kind="review", review_tier="strong",
            content_source_task_kind="strong_review",
            max_records=1, min_records=1, max_workers=1,
            route_binding={"provider": "native-strong-review", "model": "opencodex/gpt-6.1-sol:high", "attempt": 1},
        )
        rev_step = native_control_step(
            self.workspace, rev_tasks / "manifest.json", rev_results,
            require_relay_receipt=True, require_runtime=True,
        )
        rev_sealed = run_native_broker(self.workspace, self.workspace / rev_step["relay"]["dispatch"], poll_seconds=0)
        self.assertFalse(rev_sealed["issue_codes"])
        rev_row = json.loads((rev_results / "task-0001.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(rev_row["status"], "success")
        parsed_verdict = json.loads(rev_row["text"])
        self.assertEqual(parsed_verdict["verdict"], "rewrite")
        self.assertEqual(parsed_verdict["issues"], ["fluency"])
        self.assertEqual(len(parsed_verdict["findings"]), 1)

    def test_dynamic_context_wave_scales_beyond_initial_slots_and_releases_downward(self) -> None:
        from game_l10n import user_model_limits
        from game_l10n.neon_host import OpenCodexNativeHost

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            controls_dir = root / "controls"
            work = self.workspace
            profile = configure_native_host(
                work, "neon-scale", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2
            )
            host_profile = json.loads((work / profile["profile"]).read_text(encoding="utf-8"))
            task_path = work / ".game-l10n" / "data-plane" / "context_analyzer" / "task.json"
            task_path.parent.mkdir(parents=True, exist_ok=True)
            task_path.write_text(
                json.dumps({"worker_role": "context_analyzer", "task_id": "t-dyn-1"}), encoding="utf-8"
            )

            seen_slots: set[int] = set()
            seen_lock = threading.Lock()
            scaled_down = threading.Event()
            host = OpenCodexNativeHost(work, host_profile)

            def fake_context_slot(
                self_host,
                task_item,
                model,
                wire_model,
                effort,
                api_kind,
                *,
                should_stop=None,
                on_exhausted=None,
            ):
                slot_num = int(task_item["slot"])
                with seen_lock:
                    seen_slots.add(slot_num)
                    if len(seen_slots) >= 4:
                        # Simulate user raising from 2 -> 4, then dropping to 1 cleanly.
                        user_model_limits.save_user_model_limits(work, {model: 1})
                        scaled_down.set()
                deadline = threading.Event()
                if slot_num <= 2:
                    scaled_down.wait(timeout=3.0)
                if should_stop is not None and slot_num > 1:
                    deadline.wait(timeout=0.05)
                if on_exhausted is not None and scaled_down.is_set():
                    on_exhausted()
                return (
                    {
                        "task_key": task_item["task_key"],
                        "worker_id": f"neon-ctx-dyn-{slot_num}",
                        "model": model,
                        "observed_model": model,
                        "status": "completed",
                    },
                    10,
                    5.0,
                )

            with (
                patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls_dir),
                patch.object(OpenCodexNativeHost, "_run_context_slot", new=fake_context_slot),
            ):
                user_model_limits.save_user_model_limits(work, {"opencodex/gpt-6-luna:high": 4})
                reply = host.wave(
                    "req-dyn-ctx-1",
                    {
                        "model": "opencodex/gpt-6-luna:high",
                        "tasks": [
                            {"task_key": "worker-1", "task": ".game-l10n/data-plane/context_analyzer/task.json", "slot": 1, "finalizer": False},
                            {"task_key": "worker-2", "task": ".game-l10n/data-plane/context_analyzer/task.json", "slot": 2, "finalizer": False},
                        ],
                    },
                    reconcile=False,
                )
            self.assertEqual(reply["status"], "completed")
            self.assertEqual([w["task_key"] for w in reply["workers"]], ["worker-1", "worker-2"])
            self.assertTrue({1, 2, 3, 4}.issubset(seen_slots))

    def test_context_slot_strips_internal_metadata_and_does_not_mask_claim_ownership_errors(self) -> None:
        from game_l10n.coverage import save_inventory_attestation
        from game_l10n.data_plane_task import prepare_data_plane_task
        from game_l10n.neon_host import OpenCodexNativeHost

        inputs = self.workspace / "inputs"
        inputs.mkdir(exist_ok=True)
        primary, independent = inputs / "primary.json", inputs / "independent.json"
        seg_meta = {
            "file": "scenes/day1.txt",
            "ui_slot_role": "label",
            "display_scope_evidence": {"kind": "positive_display_binding", "blob": "X" * 5000},
            "display_binding_id": "d" * 64,
            "inventory_comparison_key": "k" * 64,
            "source_root_index": 0,
        }
        inventory = {
            "schema": "parr0t.source-inventory.v1",
            "method": "synthetic-primary",
            "implementation_fingerprint": "synthetic-primary-v1",
            "coverage": {"declared_complete": True, "exclusions": []},
            "segments": [
                {
                    "id": "synthetic-ctx-1",
                    "source": "SYNTHETIC CONTEXT LINE",
                    "speaker": "SpeakerA",
                    "scene": "Scene1",
                    "metadata": seg_meta,
                }
            ],
        }
        primary.write_text(json.dumps(inventory), encoding="utf-8")
        independent.write_text(
            json.dumps({**inventory, "method": "synthetic-independent", "implementation_fingerprint": "syn-ind-v1"}),
            encoding="utf-8",
        )
        save_inventory_attestation(self.workspace, primary, independent)
        game_dir = self.root / "game"
        game_dir.mkdir(exist_ok=True)
        cfg = json.loads((self.workspace / "game-l10n.json").read_text(encoding="utf-8"))
        cfg["game_roots"] = [str(game_dir)]
        cfg["sdk_selection"] = {"inventory_fingerprint": "synthetic-sdk"}
        cfg["routing"]["context_analyzers"] = ["native-luna"]
        (self.workspace / "game-l10n.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        profile = configure_native_host(
            self.workspace, "neon", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2
        )
        configure_native_runtime(
            self.workspace,
            "neon",
            {"native-luna": "opencodex/gpt-6-luna:high"},
        )
        probe_native_host(self.workspace, "native-luna", live=True, poll_seconds=0)
        host_profile = json.loads((self.workspace / profile["profile"]).read_text(encoding="utf-8"))
        out_dir = self.workspace / ".game-l10n" / "data-plane" / "context_analyzer"
        prepare_data_plane_task(
            self.workspace,
            out_dir,
            worker_role="context_analyzer",
            config=cfg,
            sdk_activation={"status": "active"},
        )
        task_rel = ".game-l10n/data-plane/context_analyzer/task.json"
        task_item = {"task_key": "worker-1", "task": task_rel, "slot": 1, "finalizer": False}
        host = OpenCodexNativeHost(self.workspace, host_profile)

        captured_users: list[dict] = []

        def fake_call_model_json(self_host, *, user, **kwargs):
            captured_users.append(json.loads(user))
            return (
                {
                    "status": "success",
                    "reason": "",
                    "global_style_rules": [],
                    "terminology_rules": [],
                    "reference_cues": [],
                    "story_summary": "SYNTHETIC STORY",
                    "scenes": [],
                    "characters": [],
                    "relationship_timeline": [],
                    "dialogue_contexts": [],
                },
                False,
                42,
                5.0,
            )

        with (
            patch.object(OpenCodexNativeHost, "_call_model_json", new=fake_call_model_json),
            patch(
                "game_l10n.data_plane_task.commit_context_fragment",
                side_effect=ValueError("E_CONTEXT_FRAGMENT_INVALID: claim ownership is invalid"),
            ),
        ):
            row, tokens, _ = host._run_context_slot(
                task_item,
                "opencodex/gpt-6-luna:high",
                "gpt-6-luna",
                "high",
                "responses",
            )

        self.assertEqual(tokens, 42)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(len(captured_users), 1)
        sent_meta = captured_users[0]["lines"][0]["metadata"]
        self.assertEqual(sent_meta, {"file": "scenes/day1.txt", "ui_slot_role": "label"})
        # Verify the result file still holds the model's success result and was NOT overwritten with malformed_response.
        result_files = list((self.workspace / ".game-l10n/context-progress/claims").glob("*/*/neon-slot-*.result.json"))
        self.assertEqual(len(result_files), 1)
        result_doc = json.loads(result_files[0].read_text(encoding="utf-8"))
        self.assertEqual(result_doc["status"], "success")
        self.assertEqual(result_doc["issue_code"], "")

    def test_convert_batch_rows_enforces_whitespace_and_empty_target_integrity(self) -> None:
        from game_l10n.neon_host import OpenCodexNativeHost

        profile = configure_native_host(
            self.workspace, "neon", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=1
        )
        host_profile = json.loads((self.workspace / profile["profile"]).read_text(encoding="utf-8"))
        host = OpenCodexNativeHost(self.workspace, host_profile)

        batch_rows = [
            {"target_id": "syn-ws-keep", "segment": {"id": "syn-ws-keep", "source": " ", "metadata": {}}},
            {"target_id": "syn-ws-drop", "segment": {"id": "syn-ws-drop", "source": " ", "metadata": {}}},
            {"target_id": "syn-text-ws", "segment": {"id": "syn-text-ws", "source": "SYNTHETIC", "metadata": {}}},
        ]
        response_obj = {
            "rows": [
                {"target_id": "syn-ws-keep", "status": "success", "text": " "},
                {"target_id": "syn-ws-drop", "status": "success", "text": ""},
                {"target_id": "syn-text-ws", "status": "success", "text": "   "},
            ]
        }
        converted = host._convert_batch_rows(
            batch_rows,
            response_obj,
            pass_kind="translation",
            findings_required=False,
            provider="native-translation",
            exact_model="opencodex/gpt-6-luna:high",
        )
        self.assertIn("syn-ws-keep", converted)
        self.assertEqual(converted["syn-ws-keep"]["text"], " ")
        self.assertNotIn("syn-ws-drop", converted)
        self.assertNotIn("syn-text-ws", converted)


if __name__ == "__main__":
    unittest.main()
