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

    def test_compact_task_payload_strips_binary_meta_and_stale_review_findings(self) -> None:
        from game_l10n.neon_host import _compact_task_payload

        row = {
            "target_id": "syn-rev-1",
            "segment": {
                "id": "syn-rev-1",
                "source": "SYNTHETIC_SOURCE",
                "metadata": {
                    "file": "resources.assets",
                    "order": 7,
                    "location": {"object_id": 999, "field_path": ["m_text"]},
                    "unity_kind": "serialized_string",
                    "display_scope_evidence": {"kind": "positive"},
                    "_parr0t_candidate": {"text": "SYNTHETIC_KO"},
                    "_parr0t_review_state": {
                        "metadata": {
                            "rewrite_issues": ["meaning"],
                            "rewrite_findings": {"items": [{"issue": "meaning", "candidate_span": "OLD"}]},
                            "target_language_risk": ["target_script_absent"],
                        },
                        "attempts": [{"stage": "review-rewrite", "status": "error", "issues": ["formatting"]}],
                    },
                },
            },
        }
        review_obj = json.loads(_compact_task_payload([row], "review"))
        rev_item = review_obj["items"][0]
        self.assertEqual(rev_item["metadata"], {"unity_kind": "serialized_string"})
        self.assertEqual(rev_item["review_feedback"], {"target_language_risk": ["target_script_absent"]})

        rewrite_obj = json.loads(_compact_task_payload([row], "rewrite"))
        rw_fb = rewrite_obj["items"][0]["review_feedback"]
        self.assertEqual(rw_fb["rewrite_issues"], ["meaning"])
        self.assertIn("rewrite_findings", rw_fb)
        self.assertEqual(rw_fb["last_rewrite_issues"], ["formatting"])

    def test_render_native_task_view_and_validate_native_task_result(self) -> None:
        from game_l10n.content_source_policy import direct_model_provenance
        from game_l10n.errors import ConfigurationError
        from game_l10n.native_runtime import configure_native_runtime
        from game_l10n.neon_host import _hoist_shared_guidance, render_native_task_view, validate_native_task_result

        cfg_path = self.workspace / "game-l10n.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["routing"]["review_triagers"] = []
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        configure_native_host(
            self.workspace, "neon", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2
        )
        configure_native_runtime(
            self.workspace,
            "neon",
            {"native-review-fallback": "antigravity/neon-subagent"},
        )
        shared_fc = {
            "functional_context": {
                "summary": "SYNTHETIC_SUMMARY",
                "relevant_screens": [{"screen": "MENU", "evidence_line_ids": ["ev-1", "ev-2"]}],
            },
            "localization_context": {"terminology_rules": ["MENU -> SYNTHETIC_MENU"]},
        }
        segments = [
            Segment(
                "syn-fb-1",
                "SYNTHETIC_SRC_1",
                metadata={
                    "file": "a.assets",
                    "order": 0,
                    "location": {"object_id": 1},
                    "parr0t_focused_context": shared_fc,
                    "_parr0t_candidate": {"text": "SYNTHETIC_CAND_1", "generation": 1, "digest": stable_hash("SYNTHETIC_CAND_1"), "provider": "native-luna"},
                    "_parr0t_review_state": {
                        "candidate_digest": stable_hash("SYNTHETIC_CAND_1"),
                        "candidate_generation": 1,
                        "metadata": {
                            "rewrite_issues": ["stale_issue"],
                            "rewrite_findings": {"items": [{"issue": "meaning"}]},
                        },
                    },
                },
            ),
            Segment(
                "syn-fb-2",
                "SYNTHETIC_SRC_2",
                metadata={
                    "file": "b.assets",
                    "order": 1,
                    "location": {"object_id": 2},
                    "parr0t_focused_context": shared_fc,
                    "_parr0t_candidate": {"text": "SYNTHETIC_BAD_EXPR_2", "generation": 1, "digest": stable_hash("SYNTHETIC_BAD_EXPR_2"), "provider": "native-luna"},
                },
            ),
        ]
        source = self.workspace / "fb-source.jsonl"
        source.write_text("".join(json.dumps(asdict(s)) + "\n" for s in segments), encoding="utf-8")
        tasks_dir = self.workspace / ".game-l10n/native-passes/fb-test/tasks"
        manifest_info = prepare_native_tasks(
            self.workspace,
            source,
            segments,
            tasks_dir,
            pass_kind="review",
            review_tier="strong",
            content_source_task_kind="strong_review",
            route_binding={"provider": "native-review-fallback", "model": "antigravity/neon-subagent", "attempt": 1},
        )
        manifest_path = Path(manifest_info["manifest"])
        task_path = Path(manifest_info["artifacts"][0])

        # Hoist shared guidance (>=2 items) into top-level tables while leaving unique entries inline
        synthetic_items = [
            {
                "target_id": "a",
                "matched_global_guidance": {
                    "matched_terminology_rules": ["RULE_SHARED", "RULE_UNIQUE_1"],
                    "active_conflict_warnings": [{"source": "MENU", "choices": ["SYNTHETIC_OPT_A", "SYNTHETIC_OPT_B"]}],
                },
            },
            {
                "target_id": "b",
                "matched_global_guidance": {
                    "matched_terminology_rules": ["RULE_SHARED", "RULE_UNIQUE_2"],
                    "active_conflict_warnings": [{"source": "MENU", "choices": ["SYNTHETIC_OPT_A", "SYNTHETIC_OPT_B"]}],
                },
            },
        ]
        shared_terms, shared_conflicts = _hoist_shared_guidance(synthetic_items)
        self.assertEqual(shared_terms, {"tr_1": "RULE_SHARED"})
        self.assertEqual(shared_conflicts, {"cw_1": {"source": "MENU", "choices": ["SYNTHETIC_OPT_A", "SYNTHETIC_OPT_B"]}})
        self.assertEqual(synthetic_items[0]["matched_global_guidance"]["matched_terminology_rules"], ["tr_1", "RULE_UNIQUE_1"])
        self.assertEqual(synthetic_items[1]["matched_global_guidance"]["matched_terminology_rules"], ["tr_1", "RULE_UNIQUE_2"])
        self.assertEqual(synthetic_items[0]["matched_global_guidance"]["active_conflict_warnings"], ["cw_1"])

        with (
            patch("game_l10n.terminology_guidance.load_compiled_guidance", return_value={"indexed": True}),
            patch(
                "game_l10n.terminology_guidance.match_guidance_for_segment",
                return_value={
                    "matched_terminology_rules": ["GLOBAL_SHARED"],
                    "active_conflict_warnings": [{"source": "HUD", "choices": ["HUD", "SYNTHETIC_HUD_ALT"]}],
                },
            ),
        ):
            hoisted_view = render_native_task_view(self.workspace, manifest_path, task_path)
        self.assertEqual(hoisted_view.get("shared_terminology_rules"), {"tr_1": "GLOBAL_SHARED"})
        self.assertEqual(
            hoisted_view.get("shared_conflict_warnings"),
            {"cw_1": {"source": "HUD", "choices": ["HUD", "SYNTHETIC_HUD_ALT"]}},
        )
        for item in hoisted_view["items"]:
            self.assertEqual(item["matched_global_guidance"]["matched_terminology_rules"], ["tr_1"])
            self.assertEqual(item["matched_global_guidance"]["active_conflict_warnings"], ["cw_1"])

        # CLI stdout compact view
        code, out, err = self._cli(
            "render-native-task-view",
            "--workspace", str(self.workspace),
            "--manifest", str(manifest_path),
            "--task", str(task_path),
        )
        self.assertEqual((code, err), (0, ""))
        view = json.loads(out)
        self.assertEqual(view["schema"], "parr0t.native-task-view.v1")
        self.assertEqual(view["record_count"], 2)
        self.assertIn("shared_focused_contexts", view)
        self.assertTrue(view["policy_digest"])
        for item in view["items"]:
            self.assertNotIn("location", item.get("metadata", {}))
            self.assertNotIn("file", item.get("metadata", {}))
            self.assertNotIn("review_feedback", item)

        # --output returns text-free receipt only
        receipt_out = tasks_dir.parent / "rendered-view.json"
        receipt = render_native_task_view(self.workspace, manifest_path, task_path, output_path=receipt_out)
        self.assertEqual(receipt["schema"], "parr0t.native-task-view-receipt.v1")
        self.assertNotIn("SYNTHETIC_SRC_1", json.dumps(receipt))
        self.assertTrue(receipt_out.is_file())

        # Out-of-workspace rejection
        with self.assertRaises(ConfigurationError):
            render_native_task_view(self.workspace, manifest_path, self.root / "outside.jsonl")

        # Validate valid result via CLI (exit 0, strictly text-free)
        task_rows = [json.loads(l) for l in task_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        prov1 = direct_model_provenance(
            policy=task_rows[0]["content_source_policy"],
            model="antigravity/neon-subagent",
            route="native-review-fallback",
        )
        prov2 = direct_model_provenance(
            policy=task_rows[1]["content_source_policy"],
            model="antigravity/neon-subagent",
            route="native-review-fallback",
        )
        valid_rows = [
            {
                "target_id": "syn-fb-1",
                "status": "success",
                "text": json.dumps({"verdict": "ok", "issues": [], "findings": []}, ensure_ascii=False),
                "provider": "native-review-fallback",
                "issues": [],
                "content_provenance": prov1,
            },
            {
                "target_id": "syn-fb-2",
                "status": "success",
                "text": json.dumps({
                    "verdict": "rewrite",
                    "issues": ["meaning"],
                    "findings": [{
                        "issue": "meaning",
                        "candidate_span": "SYNTHETIC_BAD_EXPR",
                        "instruction": "SYNTHETIC_FIX_INSTRUCTION",
                    }],
                }, ensure_ascii=False),
                "provider": "native-review-fallback",
                "issues": ["meaning"],
                "content_provenance": prov2,
            },
        ]
        result_path = tasks_dir.parent / "results/task-0001.jsonl"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in valid_rows), encoding="utf-8")
        code, out, err = self._cli(
            "validate-native-task-result",
            "--workspace", str(self.workspace),
            "--manifest", str(manifest_path),
            "--task", str(task_path),
            "--result", str(result_path),
        )
        self.assertEqual((code, err), (0, ""))
        vreport = json.loads(out)
        self.assertTrue(vreport["valid"])
        self.assertEqual(vreport["verdicts"], {"ok": 1, "rewrite": 1})
        self.assertEqual(vreport["error_count"], 0)
        self.assertNotIn("syn-fb-1", out)
        self.assertNotIn("SYNTHETIC_SRC", out)
        self.assertNotIn("SYNTHETIC_BAD_EXPR", out)

        # Invalid result (span missing in candidate + wrong provider + bad target_id) -> exit 1, still text-free
        bad_rows = [
            {**valid_rows[0], "target_id": "wrong-id", "provider": "wrong-provider"},
            {
                **valid_rows[1],
                "text": json.dumps({
                    "verdict": "rewrite",
                    "issues": ["meaning"],
                    "findings": [{
                        "issue": "meaning",
                        "candidate_span": "SYNTHETIC_MISSING_SPAN",
                        "instruction": "SYNTHETIC_FIX_INSTRUCTION",
                    }],
                }, ensure_ascii=False),
                "content_provenance": {**prov2, "policy_digest": "0" * 64},
            },
        ]
        bad_path = tasks_dir.parent / "results/task-bad.jsonl"
        bad_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in bad_rows), encoding="utf-8")
        code, out, err = self._cli(
            "validate-native-task-result",
            "--workspace", str(self.workspace),
            "--manifest", str(manifest_path),
            "--task", str(task_path),
            "--result", str(bad_path),
        )
        self.assertEqual((code, err), (1, ""))
        breport = json.loads(out)
        self.assertFalse(breport["valid"])
        error_codes = {e["code"] for e in breport["errors"]}
        self.assertTrue({"target_id_mismatch", "provider_mismatch", "finding_span_not_in_candidate", "content_provenance_mismatch"} <= error_codes)
        self.assertNotIn("wrong-id", out)
        self.assertNotIn("SYNTHETIC_MISSING_SPAN", out)

    def test_wave_dispatch_includes_low_turn_contract_only_for_antigravity_models(self) -> None:
        from game_l10n.native_pass import _write_wave_relay_dispatch
        from game_l10n.native_runtime import configure_native_runtime

        cfg_path = self.workspace / "game-l10n.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["routing"]["review_triagers"] = []
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        configure_native_host(
            self.workspace, "neon", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2
        )
        configure_native_runtime(
            self.workspace,
            "neon",
            {
                "native-review-fallback": "antigravity/neon-subagent",
                "native-luna": "opencodex/gpt-6-luna:high",
            },
        )
        segments = [Segment("seg-1", "SYNTHETIC_ONE")]
        src = self.workspace / "dispatch-src.jsonl"
        src.write_text(json.dumps(asdict(segments[0])) + "\n", encoding="utf-8")

        cand_seg = Segment(
            "seg-1",
            "SYNTHETIC_ONE",
            metadata={"_parr0t_candidate": {"text": "SYNTHETIC_CAND_ONE", "generation": 1, "digest": stable_hash("SYNTHETIC_CAND_ONE"), "provider": "native-luna"}},
        )
        review_src = self.workspace / "dispatch-review-src.jsonl"
        review_src.write_text(json.dumps(asdict(cand_seg)) + "\n", encoding="utf-8")

        ag_dir = self.workspace / ".game-l10n/native-passes/ag-dispatch/tasks"
        ag_info = prepare_native_tasks(
            self.workspace,
            review_src,
            [cand_seg],
            ag_dir,
            pass_kind="review",
            review_tier="strong",
            route_binding={"provider": "native-review-fallback", "model": "antigravity/neon-subagent", "attempt": 1},
        )
        ag_step = native_control_step(
            self.workspace,
            Path(ag_info["manifest"]),
            self.workspace / ".game-l10n/native-passes/ag-dispatch/results",
            require_relay_receipt=True,
            require_runtime=True,
        )
        ag_dispatch_rel = ag_step["relay"]["dispatch"]
        ag_tpl = json.loads((self.workspace / ag_dispatch_rel).read_text(encoding="utf-8"))["relay_contract"]["worker_message_template"]
        self.assertIn("render-native-task-view", ag_tpl)
        self.assertIn("validate-native-task-result", ag_tpl)

        probe_native_host(self.workspace, "native-luna", live=True, poll_seconds=0)
        oc_dir = self.workspace / ".game-l10n/native-passes/oc-dispatch/tasks"
        oc_info = prepare_native_tasks(
            self.workspace,
            src,
            segments,
            oc_dir,
            route_binding={"provider": "native-luna", "model": "opencodex/gpt-6-luna:high", "attempt": 1},
        )
        oc_step = native_control_step(
            self.workspace,
            Path(oc_info["manifest"]),
            self.workspace / ".game-l10n/native-passes/oc-dispatch/results",
            require_relay_receipt=True,
            require_runtime=True,
        )
        oc_dispatch_rel = oc_step["relay"]["dispatch"]
        oc_tpl = json.loads((self.workspace / oc_dispatch_rel).read_text(encoding="utf-8"))["relay_contract"]["worker_message_template"]
        self.assertNotIn("render-native-task-view", oc_tpl)
        self.assertNotIn("validate-native-task-result", oc_tpl)

    def test_compact_task_payload_hoists_all_shared_guidance_and_concise_findings(self) -> None:
        from game_l10n.neon_host import _compact_task_payload, _system_instructions

        rows = [
            {"target_id": "t-1", "segment": {"id": "t-1", "source": "HERO_ONE"}},
            {"target_id": "t-2", "segment": {"id": "t-2", "source": "HERO_TWO"}},
        ]
        guidance_items = [
            {
                "matched_terminology_rules": ["SHARED_RULE", "UNIQ_RULE_1"],
                "active_conflict_warnings": [{"source": "HUD", "variants": ["A", "B"]}],
                "matched_slot_definitions": [{"slot": "{PLAYER}", "note": "player name"}],
                "matched_glossary": [{"source": "HERO", "target": "TARGET_HERO"}],
            },
            {
                "matched_terminology_rules": ["SHARED_RULE", "UNIQ_RULE_2"],
                "active_conflict_warnings": [{"source": "HUD", "variants": ["A", "B"]}],
                "matched_slot_definitions": [{"slot": "{PLAYER}", "note": "player name"}],
                "matched_glossary": [{"source": "HERO", "target": "TARGET_HERO"}],
            },
        ]
        with patch("game_l10n.terminology_guidance.match_guidance_for_segment", side_effect=guidance_items):
            payload = json.loads(
                _compact_task_payload(rows, "review", compiled_guidance={"indexed": True}, glossary=[])
            )
        self.assertEqual(payload["shared_terminology_rules"], {"tr_1": "SHARED_RULE"})
        self.assertEqual(payload["shared_conflict_warnings"], {"cw_1": {"source": "HUD", "variants": ["A", "B"]}})
        self.assertEqual(payload["shared_slot_definitions"], {"sd_1": {"slot": "{PLAYER}", "note": "player name"}})
        self.assertEqual(payload["shared_glossary"], {"gl_1": {"source": "HERO", "target": "TARGET_HERO"}})
        self.assertEqual(payload["items"][0]["matched_global_guidance"]["matched_terminology_rules"], ["tr_1", "UNIQ_RULE_1"])
        self.assertEqual(payload["items"][1]["matched_global_guidance"]["matched_glossary"], ["gl_1"])

        instructions = _system_instructions("review", {"language_binding": {"source_language": "ja", "target_language": "ko"}}, findings_required=True)
        self.assertIn("shared_terminology_rules", instructions)
        self.assertIn("shared_slot_definitions", instructions)
        self.assertIn("<= 160 chars", instructions)

    def test_strong_review_chunks_large_tasks_into_disjoint_subbatches(self) -> None:
        from game_l10n.native_pass import prepare_native_tasks
        from game_l10n.neon_host import OpenCodexNativeHost, _STRONG_REVIEW_MAX_BATCH_ROWS
        from game_l10n.native_host import configure_native_host, NEON_OPENCODEX_PROTOCOL

        cfg_path = self.workspace / "game-l10n.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["routing"]["review_triagers"] = []
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        configure_native_host(self.workspace, "neon", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2)
        total = _STRONG_REVIEW_MAX_BATCH_ROWS + 6
        segments = [
            Segment(
                f"seg-{i}",
                f"SYNTHETIC_SRC_{i}",
                metadata={"_parr0t_candidate": {"text": f"SYNTHETIC_TGT_{i}", "generation": 1, "digest": stable_hash(f"SYNTHETIC_TGT_{i}"), "provider": "native-luna"}},
            )
            for i in range(total)
        ]
        src = self.workspace / "strong-chunk-src.jsonl"
        src.write_text("".join(json.dumps(asdict(s)) + "\n" for s in segments), encoding="utf-8")
        tasks_dir = self.workspace / ".game-l10n/native-passes/strong-chunk/tasks"
        manifest_info = prepare_native_tasks(
            self.workspace,
            src,
            segments,
            tasks_dir,
            pass_kind="review",
            review_tier="strong",
            content_source_task_kind="strong_review",
            route_binding={"provider": "native-strong-review", "model": "opencodex/gpt-6.2-sol:high", "attempt": 1},
        )
        host = OpenCodexNativeHost(self.workspace, {"host": "neon", "endpoint": self.endpoint, "max_workers": 2})
        batch_sizes: list[int] = []
        seen_ids: list[str] = []

        def fake_process(batch_rows, **kwargs):
            self.assertFalse(kwargs.get("allow_split"))
            batch_sizes.append(len(batch_rows))
            out = {}
            for row in batch_rows:
                tid = row["target_id"]
                seen_ids.append(tid)
                out[tid] = {
                    "target_id": tid,
                    "status": "success" if len(batch_sizes) == 2 else "error",
                    "text": json.dumps({"verdict": "ok", "issues": [], "findings": []}) if len(batch_sizes) == 2 else "",
                    "provider": "native-strong-review",
                    "issues": [],
                }
            return out, 10, 5.0

        task_item = {
            "task_key": "chunk-0001",
            "manifest": str(Path(manifest_info["manifest"]).relative_to(self.workspace).as_posix()),
            "task": str(Path(manifest_info["artifacts"][0]).relative_to(self.workspace).as_posix()),
            "result": ".game-l10n/native-passes/strong-chunk/results/task-0001.jsonl",
        }
        with patch.object(host, "_process_semantic_batch", side_effect=fake_process):
            row, tokens, _ = host._run_wave_task(task_item, "opencodex/gpt-6.2-sol:high", "gpt-6.2-sol", "high", "responses")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(batch_sizes, [_STRONG_REVIEW_MAX_BATCH_ROWS, 6])
        self.assertEqual(tokens, 20)
        self.assertEqual(len(seen_ids), total)
        self.assertEqual(len(set(seen_ids)), total)
        result_lines = [
            json.loads(line)
            for line in (self.workspace / task_item["result"]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(result_lines), total)
        self.assertEqual(sum(1 for r in result_lines if r["status"] == "error"), _STRONG_REVIEW_MAX_BATCH_ROWS)
        self.assertEqual(sum(1 for r in result_lines if r["status"] == "success"), 6)

    def test_context_slot_requires_verbatim_keys_and_distinguishes_coverage_gate_error(self) -> None:
        from game_l10n.coverage import save_inventory_attestation
        from game_l10n.data_plane_task import prepare_data_plane_task
        from game_l10n.neon_host import OpenCodexNativeHost

        inputs = self.workspace / "inputs"
        inputs.mkdir(exist_ok=True)
        primary, independent = inputs / "primary.json", inputs / "independent.json"
        inventory = {
            "schema": "parr0t.source-inventory.v1",
            "method": "synthetic-primary",
            "implementation_fingerprint": "synthetic-primary-v1",
            "coverage": {"declared_complete": True, "exclusions": []},
            "segments": [
                {
                    "id": "synthetic-num-1",
                    "source": "SYNTHETIC LINE",
                    "speaker": "1",
                    "scene": "Scene1",
                    "metadata": {"text_type": "dialogue"},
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
            self.workspace, "neon", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=1
        )
        configure_native_runtime(self.workspace, "neon", {"native-luna": "opencodex/gpt-6-luna:high"})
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
        task_item = {"task_key": "worker-1", "task": ".game-l10n/data-plane/context_analyzer/task.json", "slot": 1, "finalizer": False}
        host = OpenCodexNativeHost(self.workspace, host_profile)
        captured_systems: list[str] = []

        def fake_call_model_json(self_host, *, system, **kwargs):
            captured_systems.append(system)
            return (
                {
                    "status": "success",
                    "reason": "",
                    "global_style_rules": ["SYNTHETIC RULE"],
                    "terminology_rules": [],
                    "reference_cues": [],
                    "story_summary": "SYNTHETIC STORY",
                    "scenes": [{"scene": "Scene1", "summary": "S", "tone": "T", "relationship_state": "R"}],
                    "characters": [],
                    "relationship_timeline": [],
                    "dialogue_contexts": [],
                },
                False,
                15,
                2.0,
            )

        with patch.object(OpenCodexNativeHost, "_call_model_json", new=fake_call_model_json):
            row, _, _ = host._run_context_slot(task_item, "opencodex/gpt-6-luna:high", "gpt-6-luna", "high", "responses")

        self.assertEqual(row["status"], "failed")
        self.assertEqual(len(captured_systems), 1)
        self.assertIn('scenes[*].scene must include verbatim: ["Scene1"]', captured_systems[0])
        self.assertIn('characters[*].name must include verbatim (even if numeric/symbolic): ["1"]', captured_systems[0])
        result_files = list((self.workspace / ".game-l10n/context-progress/claims").glob("*/*/neon-slot-*.result.json"))
        self.assertEqual(len(result_files), 1)
        result_doc = json.loads(result_files[0].read_text(encoding="utf-8"))
        self.assertEqual(result_doc["status"], "error")
        self.assertEqual(result_doc["issue_code"], "worker_error")

    def test_compact_task_payload_drops_non_semantic_metadata_and_empty_protected_tokens(self) -> None:
        from game_l10n.neon_host import _compact_task_payload

        rows = [
            {
                "target_id": "syn-compact-1",
                "segment": {
                    "id": "syn-compact-1",
                    "source": "SYNTHETIC HELLO",
                    "metadata": {
                        "display_scope": "statically_reachable",
                        "storage_role": "display_value",
                        "json_pointer": "/0/list/0/parameters/0",
                        "protected_tokens": [],
                        "kind": "dialogue",
                        "context": "SYNTHETIC_CTX",
                    },
                },
            },
            {
                "target_id": "syn-compact-2",
                "segment": {
                    "id": "syn-compact-2",
                    "source": "SYNTHETIC {slot}",
                    "metadata": {
                        "display_scope": "conservative_retained",
                        "storage_role": "display_value",
                        "json_pointer": "/0/list/1/parameters/0",
                        "protected_tokens": ["{slot}"],
                        "kind": "ui_label",
                    },
                },
            },
        ]
        compacted = json.loads(_compact_task_payload(rows, "translation"))
        meta_1 = compacted["items"][0]["metadata"]
        for stripped in ("display_scope", "storage_role", "json_pointer", "protected_tokens"):
            self.assertNotIn(stripped, meta_1)
        self.assertEqual(meta_1["kind"], "dialogue")
        self.assertEqual(meta_1["context"], "SYNTHETIC_CTX")

        meta_2 = compacted["items"][1]["metadata"]
        for stripped in ("display_scope", "storage_role", "json_pointer"):
            self.assertNotIn(stripped, meta_2)
        self.assertEqual(meta_2["protected_tokens"], ["{slot}"])

    def test_confirmation_batch_detection_and_instructions(self) -> None:
        from game_l10n.neon_host import _is_confirmation_batch, _system_instructions

        triage_rows = [
            {
                "target_id": "syn-rev-1",
                "segment": {
                    "id": "syn-rev-1",
                    "source": "SYNTHETIC SRC",
                    "metadata": {
                        "_parr0t_candidate": {"text": "SYNTHETIC KO", "generation": 1},
                        "_parr0t_review_state": {"metadata": {}},
                    },
                },
            }
        ]
        confirm_flag_rows = [
            {
                "target_id": "syn-rev-2",
                "segment": {
                    "id": "syn-rev-2",
                    "source": "SYNTHETIC SRC",
                    "metadata": {
                        "_parr0t_candidate": {"text": "SYNTHETIC KO", "generation": 1},
                        "_parr0t_review_state": {"metadata": {"native_confirmation_pending": True}},
                    },
                },
            }
        ]
        confirm_gen_rows = [
            {
                "target_id": "syn-rev-3",
                "segment": {
                    "id": "syn-rev-3",
                    "source": "SYNTHETIC SRC",
                    "metadata": {"_parr0t_candidate": {"text": "SYNTHETIC KO V2", "generation": 2}},
                },
            }
        ]

        self.assertFalse(_is_confirmation_batch("translation", confirm_gen_rows))
        self.assertFalse(_is_confirmation_batch("review", triage_rows))
        self.assertTrue(_is_confirmation_batch("review", confirm_flag_rows))
        self.assertTrue(_is_confirmation_batch("review", confirm_gen_rows))

        manifest = {"language_binding": {"source_language": "ja", "target_language": "ko"}}
        base_review = _system_instructions("review", manifest, findings_required=True)
        confirm_review = _system_instructions(
            "review", manifest, findings_required=True, confirmation_pass=True
        )
        self.assertNotIn("Confirmation pass discipline:", base_review)
        self.assertIn("Confirmation pass discipline:", confirm_review)
        self.assertIn("adjacent_prev=true", base_review)

    def test_compact_task_payload_collapses_contiguous_adjacent_prev_only_when_symmetric(self) -> None:
        from game_l10n.neon_host import _compact_task_payload

        line_a = "SYNTHETIC FIRST LONG ENOUGH LINE A"
        line_b = "SYNTHETIC SECOND LONG ENOUGH LINE B"
        line_c = "SYNTHETIC THIRD LONG ENOUGH LINE C"
        line_gap = "SYNTHETIC NON ADJACENT GAP"
        rows = [
            {
                "target_id": "syn-adj-1",
                "segment": {"id": "syn-adj-1", "source": line_a, "previous": None, "next": line_b, "metadata": {}},
            },
            {
                "target_id": "syn-adj-2",
                "segment": {"id": "syn-adj-2", "source": line_b, "previous": line_a, "next": line_c, "metadata": {}},
            },
            {
                "target_id": "syn-adj-3",
                "segment": {"id": "syn-adj-3", "source": line_c, "previous": line_b, "next": line_gap, "metadata": {}},
            },
            {
                "target_id": "syn-adj-4",
                "segment": {"id": "syn-adj-4", "source": line_gap, "previous": "DIFFERENT PREV", "next": None, "metadata": {}},
            },
        ]
        compacted = json.loads(_compact_task_payload(rows, "translation"))["items"]
        self.assertNotIn("next", compacted[0])
        self.assertNotIn("adjacent_prev", compacted[0])

        self.assertTrue(compacted[1]["adjacent_prev"])
        self.assertNotIn("previous", compacted[1])
        self.assertNotIn("next", compacted[1])

        self.assertTrue(compacted[2]["adjacent_prev"])
        self.assertNotIn("previous", compacted[2])
        self.assertEqual(compacted[2]["next"], line_gap)

        self.assertNotIn("adjacent_prev", compacted[3])
        self.assertEqual(compacted[3]["previous"], "DIFFERENT PREV")

    def test_dynamic_manifest_wave_does_not_repeat_worker_scaled_when_limit_unchanged(self) -> None:
        from game_l10n import user_model_limits
        from game_l10n.neon_host import OpenCodexNativeHost

        with tempfile.TemporaryDirectory() as tmp:
            controls_dir = Path(tmp) / "controls"
            work = self.workspace
            profile = configure_native_host(
                work, "neon-scale-manifest", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=6
            )
            host_profile = json.loads((work / profile["profile"]).read_text(encoding="utf-8"))
            host = OpenCodexNativeHost(work, host_profile)

            def slow_wave_task(self_host, item, model, wire_model, effort, api_kind):
                import time

                time.sleep(1.2)
                return (
                    {
                        "task_key": item["task_key"],
                        "worker_id": f"w-{item['task_key']}",
                        "model": model,
                        "observed_model": model,
                        "status": "completed",
                    },
                    5,
                    5.0,
                )

            tasks = [
                {"task_key": f"task-{i}", "task": f"task-{i}.jsonl", "slot": i}
                for i in range(1, 5)
            ]
            with (
                patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls_dir),
                patch.object(OpenCodexNativeHost, "_effective_model_limit", return_value=2),
                patch.object(OpenCodexNativeHost, "_run_wave_task", new=slow_wave_task),
            ):
                workers_by_key, _, _ = host._run_dynamic_manifest_wave(
                    tasks, "opencodex/gpt-6-luna:high", "gpt-6-luna", "high", "responses"
                )
            self.assertEqual(len(workers_by_key), 4)
            events_path = host._activity.log_path
            events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            scaled = [e for e in events if e.get("stage") == "native_manifest" and e.get("event") == "worker_scaled"]
            self.assertEqual(len(scaled), 1)
            self.assertEqual(scaled[0]["counts"]["target_workers"], 2)

    def test_structural_equiv_cache_dedups_choices_and_clones_but_isolates_refusals(self) -> None:
        from game_l10n.neon_host import OpenCodexNativeHost, _structural_equiv_key

        policy: dict = {}
        # Different speaker/neighbor dialogues must keep distinct keys; speakerless choices share a key.
        dlg_1 = {
            "target_id": "d1",
            "segment": {"id": "d1", "source": "SYNTHETIC SAME", "speaker": "", "previous": "PREV A", "next": "NEXT A", "metadata": {"kind": "dialogue", "order": 1, "json_pointer": "/a", "context": {"command_index": 1, "flow_position": 1, "trigger": 0}}},
        }
        dlg_2 = {
            "target_id": "d2",
            "segment": {"id": "d2", "source": "SYNTHETIC SAME", "speaker": "", "previous": "PREV B", "next": "NEXT B", "metadata": {"kind": "dialogue", "order": 2, "json_pointer": "/b", "context": {"command_index": 9, "flow_position": 9, "trigger": 0}}},
        }
        ch_1 = {
            "target_id": "c1",
            "content_source_policy": policy,
            "segment": {"id": "c1", "source": "SYNTHETIC CHOICE", "speaker": "", "previous": "P1", "next": "N1", "metadata": {"kind": "choice", "order": 3, "json_pointer": "/c1", "context": {"command_index": 2, "map_display_name": "Map1"}}},
        }
        ch_2 = {
            "target_id": "c2",
            "content_source_policy": policy,
            "segment": {"id": "c2", "source": "SYNTHETIC CHOICE", "speaker": "", "previous": "P2", "next": "N2", "metadata": {"kind": "choice", "order": 4, "json_pointer": "/c2", "context": {"command_index": 8, "map_display_name": "Map2"}}},
        }
        ch_3 = {
            "target_id": "c3",
            "content_source_policy": policy,
            "segment": {"id": "c3", "source": "SYNTHETIC CHOICE", "speaker": "", "previous": "P3", "next": "N3", "metadata": {"kind": "choice", "order": 5, "json_pointer": "/c3", "context": {"command_index": 12, "map_display_name": "Map3"}}},
        }
        self.assertNotEqual(_structural_equiv_key(dlg_1, "translation"), _structural_equiv_key(dlg_2, "translation"))
        self.assertEqual(_structural_equiv_key(ch_1, "translation"), _structural_equiv_key(ch_2, "translation"))

        # Test within-batch dedup + cross-task cache hit + refusal isolation (no refusal fan-out).
        host = OpenCodexNativeHost(self.workspace, {"host": "neon", "endpoint": self.endpoint, "max_workers": 2})
        calls: list[list[str]] = []

        def fake_call_model_json(*, wire_model, effort, api_kind, system, user, schema, schema_name, stream_meta=None):
            payload = json.loads(user)
            ids = [item["target_id"] for item in payload["items"]]
            calls.append(ids)
            rows = []
            for item in payload["items"]:
                if item["source"] == "SYNTHETIC REFUSE":
                    rows.append({"target_id": item["target_id"], "status": "refused", "text": ""})
                else:
                    rows.append({"target_id": item["target_id"], "status": "success", "text": f"KO:{item['source']}"})
            return {"rows": rows}, False, 10, 1.0

        ref_1 = {
            "target_id": "r1",
            "content_source_policy": policy,
            "segment": {"id": "r1", "source": "SYNTHETIC REFUSE", "speaker": "", "previous": "", "next": "", "metadata": {"kind": "choice"}},
        }
        ref_2 = {
            "target_id": "r2",
            "content_source_policy": policy,
            "segment": {"id": "r2", "source": "SYNTHETIC REFUSE", "speaker": "", "previous": "", "next": "", "metadata": {"kind": "choice"}},
        }
        manifest = {"language_binding": {"source_language": "ja", "target_language": "ko"}, "route_binding": {"provider": "native-luna"}}
        with patch.object(host, "_call_model_json", side_effect=fake_call_model_json):
            res1, tok1, _ = host._process_semantic_batch(
                [ch_1, ch_2, ref_1, ref_2],
                manifest=manifest,
                pass_kind="translation",
                findings_required=False,
                provider="native-luna",
                exact_model="synthetic/m",
                wire_model="synthetic/m",
                effort=None,
                api_kind="responses",
                allow_split=True,
                pass_cache_scope="manifest-a",
            )
            # Batch 1 sends c1 + r1; r1 refuses -> r2 is tried independently (NOT auto-refused); c2 reuses c1.
            self.assertEqual(calls, [["c1", "r1"], ["r2"]])
            self.assertEqual(res1["c1"]["text"], "KO:SYNTHETIC CHOICE")
            self.assertEqual(res1["c2"]["text"], "KO:SYNTHETIC CHOICE")
            self.assertEqual(res1["r1"]["status"], "refused")
            self.assertEqual(res1["r2"]["status"], "refused")

            # Batch 2 under same pass_cache_scope hits cache for c3 -> 0 model calls!
            calls.clear()
            res2, tok2, _ = host._process_semantic_batch(
                [ch_3],
                manifest=manifest,
                pass_kind="translation",
                findings_required=False,
                provider="native-luna",
                exact_model="synthetic/m",
                wire_model="synthetic/m",
                effort=None,
                api_kind="responses",
                allow_split=True,
                pass_cache_scope="manifest-a",
            )
            self.assertEqual(calls, [])
            self.assertEqual(tok2, 0)
            self.assertEqual(res2["c3"]["text"], "KO:SYNTHETIC CHOICE")

    def test_structural_equiv_ignores_plumbing_and_flat_table_neighbors_but_keeps_face_index(self) -> None:
        from game_l10n.neon_host import _structural_equiv_key

        def row(tid: str, src: str, *, prev: str = "", nxt: str = "", ctx: dict | None = None, kind: str = "dialogue") -> dict:
            return {
                "target_id": tid,
                "segment": {
                    "id": tid,
                    "source": src,
                    "speaker": "",
                    "previous": prev,
                    "next": nxt,
                    "metadata": {"kind": kind, "context": ctx or {}},
                },
            }

        # Same source/prev/next/face_index & branch values, differing only in plumbing & indent key
        d1 = row("d1", "SYNTHETIC LINE", prev="P", nxt="N", ctx={"conditions": {"s": 1}, "indent": 0, "trigger": 0, "switch_id": 2, "message": {"face_index": 3}, "branches": {"0": "OPT"}})
        d2 = row("d2", "SYNTHETIC LINE", prev="P", nxt="N", ctx={"conditions": {"s": 9}, "indent": 2, "trigger": 1, "switch_id": 8, "message": {"face_index": 3}, "branches": {"2": "OPT"}})
        d_face = row("d3", "SYNTHETIC LINE", prev="P", nxt="N", ctx={"message": {"face_index": 6}, "branches": {"0": "OPT"}})
        d_prev = row("d4", "SYNTHETIC LINE", prev="OTHER_P", nxt="N", ctx={"message": {"face_index": 3}, "branches": {"0": "OPT"}})

        self.assertEqual(_structural_equiv_key(d1, "translation"), _structural_equiv_key(d2, "translation"))
        self.assertNotEqual(_structural_equiv_key(d1, "translation"), _structural_equiv_key(d_face, "translation"))
        self.assertNotEqual(_structural_equiv_key(d1, "translation"), _structural_equiv_key(d_prev, "translation"))

        # Flat database / system_ui tables ignore artificial sibling prev/next and record_id, preserve field
        db1 = row("db1", "SYNTHETIC ITEM", prev="SIB_1", nxt="SIB_2", kind="database", ctx={"record_id": 1, "field": "name"})
        db2 = row("db2", "SYNTHETIC ITEM", prev="SIB_9", nxt="SIB_10", kind="database", ctx={"record_id": 22, "field": "name"})
        db_desc = row("db3", "SYNTHETIC ITEM", prev="SIB_9", nxt="SIB_10", kind="database", ctx={"record_id": 22, "field": "description"})
        self.assertEqual(_structural_equiv_key(db1, "translation"), _structural_equiv_key(db2, "translation"))
        self.assertNotEqual(_structural_equiv_key(db1, "translation"), _structural_equiv_key(db_desc, "translation"))

    def test_confirmation_isolation_span_validation_and_failed_context_slot_exit(self) -> None:
        from game_l10n.native_host import NEON_OPENCODEX_PROTOCOL, configure_native_host
        from game_l10n.neon_host import (
            OpenCodexNativeHost,
            _is_confirmation_batch,
            _structural_equiv_key,
        )

        r_gen1 = {
            "target_id": "t1",
            "segment": {"id": "t1", "source": "SYNTHETIC", "scene": "SceneA", "metadata": {"_parr0t_candidate": {"text": "CAND", "generation": 1}}},
        }
        r_gen2 = {
            "target_id": "t2",
            "segment": {"id": "t2", "source": "SYNTHETIC", "scene": "SceneA", "metadata": {"_parr0t_candidate": {"text": "CAND", "generation": 2}}},
        }
        r_scene_b = {
            "target_id": "t3",
            "segment": {"id": "t3", "source": "SYNTHETIC", "scene": "SceneB", "metadata": {"_parr0t_candidate": {"text": "CAND", "generation": 1}}},
        }
        self.assertFalse(_is_confirmation_batch("review", [r_gen1, r_gen2]))
        self.assertTrue(_is_confirmation_batch("review", [r_gen2]))
        self.assertNotEqual(_structural_equiv_key(r_gen1, "review"), _structural_equiv_key(r_gen2, "review"))
        self.assertNotEqual(_structural_equiv_key(r_gen1, "translation"), _structural_equiv_key(r_scene_b, "translation"))

        profile = configure_native_host(self.workspace, "neon-fix", self.endpoint, protocol=NEON_OPENCODEX_PROTOCOL, max_workers=2)
        host = OpenCodexNativeHost(self.workspace, json.loads((self.workspace / profile["profile"]).read_text(encoding="utf-8")))
        converted = host._convert_batch_rows(
            [r_gen1],
            {
                "rows": [
                    {
                        "target_id": "t1",
                        "verdict": "rewrite",
                        "issues": ["fluency"],
                        "findings": [{"issue": "fluency", "candidate_span": "ABSENT_SPAN", "instruction": "Fix wording."}],
                    }
                ]
            },
            pass_kind="review",
            findings_required=True,
            provider="native-strong-review",
            exact_model="synthetic/m",
        )
        self.assertEqual(converted, {})

        task_path = self.workspace / ".game-l10n" / "data-plane" / "context_analyzer" / "task.json"
        task_path.parent.mkdir(parents=True, exist_ok=True)
        task_path.write_text(json.dumps({"worker_role": "context_analyzer", "task_id": "t-fail"}), encoding="utf-8")

        def fail_slot(self_host, task_item, *args, **kwargs):
            return (
                {
                    "task_key": task_item["task_key"],
                    "worker_id": "neon-ctx-fail",
                    "model": "opencodex/gpt-6-luna:high",
                    "observed_model": "opencodex/gpt-6-luna:high",
                    "status": "failed",
                },
                0,
                0.0,
            )

        with patch.object(OpenCodexNativeHost, "_run_context_slot", new=fail_slot):
            reply = host.wave(
                "req-fail-ctx-1",
                {
                    "model": "opencodex/gpt-6-luna:high",
                    "tasks": [
                        {"task_key": "worker-1", "task": ".game-l10n/data-plane/context_analyzer/task.json", "slot": 1, "finalizer": False},
                    ],
                },
                reconcile=False,
            )
        self.assertEqual(reply["status"], "completed")
        self.assertEqual(reply["workers"][0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
