from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from game_l10n import antigravity_sdk, panel_stream, user_model_limits
from game_l10n.antigravity_sdk import (
    ACTIVITY_LOG_RELATIVE,
    _DashboardDataServer,
    build_dashboard_snapshot,
    render_progress_dashboard,
)
from game_l10n.coverage import save_inventory_attestation
from game_l10n.native_host import NEON_OPENCODEX_PROTOCOL, configure_native_host, native_host_profile
from game_l10n.neon_host import OpenCodexNativeHost


class PanelStreamIsolationAndSseTests(unittest.TestCase):
    def _make_workspace(self, root: Path) -> Path:
        work = root / "work"
        (work / "inputs").mkdir(parents=True, exist_ok=True)
        (work / "game-l10n.json").write_text(
            json.dumps({"project": {"source_language": "ja", "target_language": "ko"}}),
            encoding="utf-8",
        )
        inv = {
            "schema": "parr0t.source-inventory.v1",
            "method": "synthetic",
            "implementation_fingerprint": "synthetic-v1",
            "coverage": {"declared_complete": True, "exclusions": []},
            "segments": [{"id": "s1", "source": "SYNTHETIC_SECRET_SOURCE_TEXT"}],
        }
        p = work / "inputs/primary.json"
        i = work / "inputs/independent.json"
        p.write_text(json.dumps(inv), encoding="utf-8")
        i.write_text(
            json.dumps({**inv, "method": "synthetic-independent", "implementation_fingerprint": "synthetic-independent-v1"}),
            encoding="utf-8",
        )
        save_inventory_attestation(work, p, i)
        return work

    def test_stream_endpoints_reject_scripts_ingest_tokens_and_keep_disk_ram_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = self._make_workspace(root)
            controls = root / "ext-controls"
            state_path = root / "dash_state.json"
            log_path = root / "dash_log.jsonl"
            state_path.write_text("{}", encoding="utf-8")
            log_path.write_text("", encoding="utf-8")

            with patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls), patch.object(
                panel_stream, "_USER_CONTROLS_ROOT", controls
            ):
                srv = _DashboardDataServer(state_path, log_path, "tok-panel-1", work_dir=work)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    port = srv.server_address[1]
                    sink = panel_stream.read_panel_stream_sink(work)
                    self.assertIsNotNone(sink)
                    ingest_url, ingest_token = sink  # type: ignore[misc]
                    self.assertFalse(panel_stream.panel_stream_sink_path(work).is_relative_to(work))

                    # 1. Ingest a secret live prompt/stream chunk from a worker
                    ev = {
                        "kind": "stream_start",
                        "worker_id": "neon-ctx-001",
                        "slot": 1,
                        "role": "context_analyzer",
                        "model": "opencodex/gpt-6-luna:high",
                        "prompt_system": "SECRET_SYSTEM_PROMPT",
                        "prompt_user": "SECRET_USER_PROMPT",
                    }
                    req = urllib.request.Request(
                        ingest_url,
                        data=json.dumps(ev).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Parr0t-Stream-Ingest": ingest_token},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

                    srv.stream_store.ingest({
                        "kind": "stream_delta",
                        "worker_id": "neon-ctx-001",
                        "output": "SECRET_STREAMED_TOKEN_DELTA",
                    })

                    # 2. Verify ingest_token or script UA or missing Origin CANNOT read /api/worker-streams or /session (403)
                    base_url = f"http://127.0.0.1:{port}"
                    for method, path, extra_hdrs in (
                        ("POST", "/api/worker-streams/session?token=tok-panel-1", {}),
                        ("POST", "/api/worker-streams/session?token=tok-panel-1", {"X-Parr0t-User-Control": "dashboard-panel", "Sec-Fetch-Mode": "cors", "Origin": "null", "User-Agent": "Python-urllib/3.12"}),
                        ("POST", "/api/worker-streams/session?token=tok-panel-1", {"X-Parr0t-User-Control": "dashboard-panel", "Origin": "null", "User-Agent": "Mozilla/5.0"}),
                        ("POST", "/api/worker-streams/session?token=tok-panel-1", {"X-Parr0t-User-Control": "dashboard-panel", "Sec-Fetch-Mode": "cors", "User-Agent": "Mozilla/5.0"}),
                        ("POST", "/api/worker-streams/session?token=tok-panel-1", {"X-Parr0t-User-Control": "dashboard-panel", "Sec-Fetch-Mode": "cors", "Origin": "null", "X-Parr0t-Stream-Ingest": ingest_token, "User-Agent": "Mozilla/5.0"}),
                        ("GET", "/api/worker-streams?token=tok-panel-1", {"X-Parr0t-Stream-Ingest": ingest_token, "Origin": "null", "User-Agent": "Mozilla/5.0"}),
                    ):
                        r = urllib.request.Request(base_url + path, data=(b"{}" if method == "POST" else None), headers=extra_hdrs, method=method)
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(r, timeout=5)
                        self.assertEqual(ctx.exception.code, 403)

                    # 2b. Malformed ingest event returns 400 and oversized Content-Length returns 413
                    bad_req = urllib.request.Request(
                        ingest_url,
                        data=json.dumps({"kind": "stream_end", "worker_id": "neon-ctx-001", "elapsed_ms": -5}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Parr0t-Stream-Ingest": ingest_token},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as bad_ctx:
                        urllib.request.urlopen(bad_req, timeout=5)
                    self.assertEqual(bad_ctx.exception.code, 400)

                    huge_req = urllib.request.Request(
                        ingest_url,
                        data=b"x" * 270000,
                        headers={"Content-Type": "application/json", "X-Parr0t-Stream-Ingest": ingest_token},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as huge_ctx:
                        urllib.request.urlopen(huge_req, timeout=5)
                    self.assertEqual(huge_ctx.exception.code, 413)

                    # 3. Valid browser-panel CORS headers + rolling nonce succeeds
                    browser_hdrs = {
                        "X-Parr0t-User-Control": "dashboard-panel",
                        "Sec-Fetch-Mode": "cors",
                        "Origin": "null",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    }
                    hs_req = urllib.request.Request(
                        base_url + "/api/worker-streams/session?token=tok-panel-1",
                        data=b"{}",
                        headers={**browser_hdrs, "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(hs_req, timeout=5) as resp:
                        nonce1 = json.loads(resp.read().decode("utf-8"))["nonce"]

                    get_req = urllib.request.Request(
                        base_url + "/api/worker-streams?token=tok-panel-1",
                        headers={**browser_hdrs, "X-Parr0t-Stream-Nonce": nonce1},
                        method="GET",
                    )
                    with urllib.request.urlopen(get_req, timeout=5) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(payload["selected"]["prompt_user"], "SECRET_USER_PROMPT")
                    self.assertIn("SECRET_STREAMED_TOKEN_DELTA", payload["selected"]["output_stream"])

                    # Replay of nonce1 is rejected (403)
                    with self.assertRaises(urllib.error.HTTPError) as replay_ctx:
                        urllib.request.urlopen(get_req, timeout=5)
                    self.assertEqual(replay_ctx.exception.code, 403)

                    # 4. Zero prompt/stream leakage to workspace files, dashboard state, or rendered HTML
                    html_file = root / "dash.html"
                    render_progress_dashboard(work, html_out=html_file, state_out=state_path, log_out=log_path)
                    rendered = html_file.read_text(encoding="utf-8")
                    self.assertIn('id="panel-streams"', rendered)
                    self.assertIn('data-tab="streams"', rendered)
                    self.assertNotIn("SECRET_SYSTEM_PROMPT", rendered)
                    self.assertNotIn("SECRET_USER_PROMPT", rendered)
                    self.assertNotIn("SECRET_STREAMED_TOKEN_DELTA", rendered)
                    self.assertNotIn("SECRET_USER_PROMPT", state_path.read_text(encoding="utf-8"))

                    # 5. Stale instance_id removal cannot delete another instance's sink descriptor
                    panel_stream.remove_panel_stream_sink(work, instance_id="wrong-instance")
                    self.assertTrue(panel_stream.panel_stream_sink_path(work).exists())
                    self.assertIsNone(srv.stream_store.snapshot("unknown-worker")["selected"])
                finally:
                    srv.shutdown()
                    srv.server_close()
                # Sink file must be removed when server closes
                self.assertFalse(panel_stream.panel_stream_sink_path(work).exists())

    def test_truncated_sse_without_terminal_event_raises_and_store_enforces_call_id_and_dto_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = self._make_workspace(root)
            controls = root / "ext-controls"

            # Allowlist check for active-workers + timestamp check for panel-activity
            panel_stream.write_active_workers_snapshot(
                work,
                workers=[
                    {
                        "worker_id": "w1",
                        "task_key": "t1",
                        "role": "context_analyzer",
                        "model": "m",
                        "status": "running",
                        "completed_units": 1,
                        "failed_units": 0,
                        "prompt_user": "MUST_BE_STRIPPED",
                    }
                ],
                host_max_workers=2,
                host_id="neon",
            )
            aw_text = (work / panel_stream.ACTIVE_WORKERS_RELATIVE).read_text(encoding="utf-8")
            self.assertNotIn("MUST_BE_STRIPPED", aw_text)

            # call_id mismatch must drop stale delta, and NaN elapsed_ms must fail validation
            store = panel_stream.PanelStreamStore()
            self.assertTrue(
                store.ingest({"kind": "stream_start", "worker_id": "w1", "call_id": "call-2", "prompt_user": "hi"})
            )
            self.assertTrue(
                store.ingest({"kind": "stream_delta", "worker_id": "w1", "call_id": "call-1", "output": "STALE"})
            )
            self.assertEqual(store.snapshot("w1")["selected"]["output_stream"], "")
            self.assertFalse(
                store.ingest({"kind": "stream_end", "worker_id": "w1", "elapsed_ms": float("nan")})
            )

            # Truncated SSE stream closing without response.completed must raise E_NATIVE_HOST_TRANSPORT_ERROR
            class _TruncatedUpstream(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    self.rfile.read(length)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b'data: {"type":"response.output_text.delta","delta":"{\\"status\\":\\"success\\""}\n\n')
                    self.wfile.flush()

            upstream = ThreadingHTTPServer(("127.0.0.1", 0), _TruncatedUpstream)
            ut = threading.Thread(target=upstream.serve_forever, daemon=True)
            ut.start()
            with patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls), patch.object(
                panel_stream, "_USER_CONTROLS_ROOT", controls
            ):
                state_path = root / "st2.json"
                log_path = root / "lg2.jsonl"
                state_path.write_text("{}", encoding="utf-8")
                log_path.write_text("", encoding="utf-8")
                dash_srv = _DashboardDataServer(state_path, log_path, "tok-trunc", work_dir=work)
                dt = threading.Thread(target=dash_srv.serve_forever, daemon=True)
                dt.start()
                try:
                    configure_native_host(
                        work,
                        "neon-trunc",
                        f"http://127.0.0.1:{upstream.server_address[1]}",
                        protocol=NEON_OPENCODEX_PROTOCOL,
                        max_workers=1,
                    )
                    host = OpenCodexNativeHost(work, native_host_profile(work, "neon-trunc"))
                    with self.assertRaises(ValueError) as exc_ctx:
                        host._call_model_json(
                            wire_model="gpt-6-luna",
                            effort="high",
                            api_kind="responses",
                            system="S",
                            user="U",
                            schema={"type": "object"},
                            schema_name="test",
                            stream_meta={"worker_id": "neon-trunc-w1", "slot": 1, "role": "context_analyzer", "model": "opencodex/gpt-6-luna:high"},
                        )
                    self.assertEqual(str(exc_ctx.exception), "E_NATIVE_HOST_TRANSPORT_ERROR")
                    host.close()
                finally:
                    dash_srv.shutdown()
                    dash_srv.server_close()
                    upstream.shutdown()
                    upstream.server_close()

    def test_auto_activity_recorder_merges_and_neon_host_parses_sse_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = self._make_workspace(root)
            controls = root / "ext-controls"
            sse_chunks = [
                'data: {"type":"response.reasoning_summary_text.delta","delta":"thinking... "}\n\n',
                'data: {"type":"response.output_text.delta","delta":"{\\"ok\\": "}\n\n',
                'data: {"type":"response.output_text.delta","delta":"true}"}\n\n',
                'data: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":42},"output":[{"type":"message","content":[{"type":"output_text","text":"{\\"ok\\": true}"}]}]}}\n\n',
                "data: [DONE]\n\n",
            ]

            class _FakeUpstream(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    self.rfile.read(length)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.end_headers()
                    for chunk in sse_chunks:
                        self.wfile.write(chunk.encode("utf-8"))
                        self.wfile.flush()

            upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeUpstream)
            ut = threading.Thread(target=upstream.serve_forever, daemon=True)
            ut.start()
            with patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls), patch.object(
                panel_stream, "_USER_CONTROLS_ROOT", controls
            ):
                state_path = root / "st.json"
                log_path = root / "lg.jsonl"
                state_path.write_text("{}", encoding="utf-8")
                log_path.write_text("", encoding="utf-8")
                dash_srv = _DashboardDataServer(state_path, log_path, "tok-s", work_dir=work)
                dt = threading.Thread(target=dash_srv.serve_forever, daemon=True)
                dt.start()
                try:
                    configure_native_host(
                        work,
                        "neon-sse",
                        f"http://127.0.0.1:{upstream.server_address[1]}",
                        protocol=NEON_OPENCODEX_PROTOCOL,
                        max_workers=2,
                    )
                    profile = native_host_profile(work, "neon-sse")
                    host = OpenCodexNativeHost(work, profile)
                    host._activity.record(stage="native_host", event="auto_event_check", status="ok", counts={"items": 3})
                    obj, refused, tokens, _ = host._call_model_json(
                        wire_model="gpt-6-luna",
                        effort="high",
                        api_kind="responses",
                        system="SYS_ONLY",
                        user="USR_ONLY",
                        schema={"type": "object"},
                        schema_name="test",
                        stream_meta={"worker_id": "neon-sse-w1", "slot": 1, "role": "context_analyzer", "model": "opencodex/gpt-6-luna:high"},
                    )
                    host._stream_emitter.close(timeout=2.0)
                    self.assertFalse(refused)
                    self.assertEqual(obj, {"ok": True})
                    self.assertEqual(tokens, 42)
                    snap = dash_srv.stream_store.snapshot("neon-sse-w1")
                    self.assertIsNotNone(snap["selected"])
                    self.assertEqual(snap["selected"]["prompt_system"], "SYS_ONLY")
                    self.assertEqual(snap["selected"]["reasoning_stream"], "thinking... ")
                    self.assertEqual(snap["selected"]["output_stream"], '{"ok": true}')

                    dash_snap = build_dashboard_snapshot(work)
                    self.assertTrue(
                        any(ev["event"] == "auto_event_check" for ev in dash_snap["activity_log"])
                    )
                finally:
                    dash_srv.shutdown()
                    dash_srv.server_close()
                    upstream.shutdown()
                    upstream.server_close()

    def test_active_worker_sanitization_and_tail_append_small_limit(self) -> None:
        from game_l10n.panel_stream import _sanitize_active_worker, _tail_append, write_active_workers_snapshot

        sanitized = _sanitize_active_worker({
            "worker_id": "w-1",
            "task_key": "raw prose should be dropped!",
            "role": "BAD ROLE!",
            "model": "bad model whitespace",
            "status": "INVALID STATUS",
        })
        self.assertIsNotNone(sanitized)
        self.assertEqual((sanitized["task_key"], sanitized["role"], sanitized["model"], sanitized["status"]), ("", "worker", "", "running"))
        self.assertEqual(_tail_append("abcde" * 3, "fghij" * 3, 12), "")

        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            write_active_workers_snapshot(work, workers=[sanitized], host_max_workers=2, host_id="secret path")
            saved = json.loads((work / ".game-l10n/native/active-workers.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["host"], "unknown")


if __name__ == "__main__":
    unittest.main()
