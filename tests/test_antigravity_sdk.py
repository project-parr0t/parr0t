from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from game_l10n.antigravity_sdk import (
    ACTIVITY_LOG_RELATIVE,
    DASHBOARD_STATE_RELATIVE,
    DEFAULT_HTML_RELATIVE,
    DEFAULT_MD_RELATIVE,
    UNIQUE_SUMMARY_SCHEMA,
    _DashboardDataServer,
    build_dashboard_snapshot,
    compute_inventory_unique_summary,
    load_cached_unique_summary,
    record_activity_event,
    render_progress_dashboard,
)
from game_l10n.cli import _public_inventory_gate, main as cli_main
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.errors import ConfigurationError
from game_l10n.neon_host import issue_neon_framework_approval
from game_l10n.workspace import initialize_workspace


class AntigravitySdkTests(unittest.TestCase):
    def _make_workspace(self, root: Path) -> Path:
        work = root / "ws"
        sdk = root / "sdk"
        sdk.mkdir(parents=True, exist_ok=True)
        initialize_workspace(work, sdk, git_choice="disabled")
        establish_control_plane_entry(work)
        config = json.loads((work / "game-l10n.json").read_text(encoding="utf-8"))
        (work / "game-root").mkdir(exist_ok=True)
        config["game_roots"] = [str(work / "game-root")]
        config["sdk_selection"] = {"status": "selected", "mode": "reuse", "branch": "sdk-synthetic"}
        (work / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
        return work

    def _write_inventory(self, work: Path, primary_fp: str = "fp-1") -> None:
        segments = [
            {"id": "seg-1", "source": "SYNTH_HELLO_ALPHA", "metadata": {}},
            {"id": "seg-2", "source": "SYNTH_HELLO_ALPHA", "metadata": {}},
            {"id": "seg-3", "source": "SYNTH_WORLD_BETA", "metadata": {}},
            {"id": "seg-4", "source": "SYNTH_RETIRED_ONLY", "metadata": {}},
        ]
        inv_path = work / "inputs" / "primary-inventory.json"
        inv_path.parent.mkdir(parents=True, exist_ok=True)
        inv_path.write_text(
            json.dumps(
                {
                    "coverage": {
                        "display_scope": {
                            "raw_occurrence_count": 10,
                            "display_candidate_count": 3,
                            "control_only_count": 6,
                            "unclassified_count": 1,
                        },
                        "scope_correction": {
                            "records": [{"canonical_id": "seg-4", "classification": "proven_non_display"}]
                        },
                    },
                    "segments": segments,
                }
            ),
            encoding="utf-8",
        )
        att_path = work / ".game-l10n" / "inventory-attestation.json"
        att_path.write_text(
            json.dumps(
                {
                    "schema": "parr0t.inventory-attestation.v1",
                    "status": "static_verified",
                    "static_complete": True,
                    "primary_path": str(inv_path),
                    "primary_fingerprint": primary_fp,
                    "agreed_target_count": 3,
                    "scope_correction": {"retired_count": 1},
                    "extraction_summary": {
                        "primary": {"pending_display_reason_counts": {"dynamic-display-expression": 1}}
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_unique_summary_computes_cached_counts_and_invalidates_on_fp_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")

            self.assertIsNone(load_cached_unique_summary(work, {"primary_fingerprint": "fp-1"}))

            approved = work / "approved.json"
            approved.write_text(json.dumps([{"id": "seg-1"}, {"id": "seg-4"}]), encoding="utf-8")

            summary = compute_inventory_unique_summary(work, approved_binding=approved)
            self.assertIsNotNone(summary)
            assert summary is not None
            self.assertEqual(summary["schema"], UNIQUE_SUMMARY_SCHEMA)
            self.assertEqual(summary["active_occurrences"], 3)
            self.assertEqual(summary["unique_source_strings"], 2)
            self.assertEqual(summary["retired_occurrences"], 1)
            self.assertEqual(summary["approved_occurrences_in_active"], 1)
            self.assertEqual(summary["approved_unique_source_strings"], 1)
            self.assertEqual(summary["covered_occurrences_by_source_hash"], 2)

            cache_text = (work / ".game-l10n/native/unique-inventory-summary.json").read_text(encoding="utf-8")
            self.assertNotIn("SYNTH_HELLO_ALPHA", cache_text)
            self.assertNotIn("SYNTH_WORLD_BETA", cache_text)
            self.assertNotIn(hashlib.sha256(b"SYNTH_HELLO_ALPHA").hexdigest(), cache_text)

            hit = load_cached_unique_summary(work, {"primary_fingerprint": "fp-1"})
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit["unique_source_strings"], 2)

            self.assertIsNone(load_cached_unique_summary(work, {"primary_fingerprint": "fp-2"}))

    def test_record_activity_event_rejects_prose_paths_and_bad_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            ev = record_activity_event(
                work, stage="context_analyzer", event="chunk_sealed", status="ok", counts={"completed": 5}
            )
            self.assertEqual(ev["stage"], "context_analyzer")

            with self.assertRaises(ConfigurationError):
                record_activity_event(work, stage="bad stage!", event="ok", status="info")
            with self.assertRaises(ConfigurationError):
                record_activity_event(work, stage="core", event="path/with/slash", status="info")
            with self.assertRaises(ConfigurationError):
                record_activity_event(work, stage="core", event="\uac00\ub098", status="info")
            with self.assertRaises(ConfigurationError):
                record_activity_event(work, stage="core", event="ev", counts={"bad": -1})
            with self.assertRaises(ConfigurationError):
                record_activity_event(work, stage="core", event="ev", counts={"bad": True})  # type: ignore[dict-item]

    def test_render_dashboard_and_cli_show_parenthetical_unique_counts_text_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            approved = work / "approved.json"
            approved.write_text(json.dumps([{"id": "seg-1"}]), encoding="utf-8")

            html_out = work / "dash.html"
            md_out = work / "dash.md"
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(
                    [
                        "render-progress-dashboard",
                        "--workspace",
                        str(work),
                        "--html-out",
                        str(html_out),
                        "--md-out",
                        str(md_out),
                        "--refresh-unique-cache",
                        "--approved-binding",
                        str(approved),
                        "--log-stage",
                        "sdk_test",
                        "--log-event",
                        "dashboard_rendered",
                        "--log-status",
                        "ok",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["schema"], "parr0t.antigravity-dashboard.v1")

            html_text = html_out.read_text(encoding="utf-8")
            md_text = md_out.read_text(encoding="utf-8")
            label = "\uace0\uc720"
            self.assertIn("https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js", html_text)
            self.assertIn("bg-transparent", html_text)
            self.assertIn("var(--card)", html_text)
            self.assertIn("var(--foreground)", html_text)
            self.assertIn('data-tab="overview"', html_text)
            self.assertIn('data-tab="details"', html_text)
            self.assertIn('data-tab="logs"', html_text)
            self.assertIn('id="jump-logs"', html_text)
            self.assertIn(f"3 ({label} 2)", html_text)
            self.assertIn(f"2 / 3 ({label} 1 / 2)", html_text)
            self.assertIn(f"3 ({label} 2)", md_text)
            self.assertIn(f"2 / 3 ({label} 1 / 2)", md_text)
            self.assertIn("dashboard_rendered", html_text)
            self.assertIn("dashboard_rendered", md_text)
            for secret in ("SYNTH_HELLO_ALPHA", "SYNTH_WORLD_BETA", "SYNTH_RETIRED_ONLY", "seg-1", "seg-2"):
                self.assertNotIn(secret, html_text)
                self.assertNotIn(secret, md_text)

    def test_status_attaches_unique_summary_only_on_cache_hit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            config = json.loads((work / "game-l10n.json").read_text(encoding="utf-8"))
            config["coverage"] = {"require_independent_inventory": False}
            (work / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            inv_att = json.loads((work / ".game-l10n/inventory-attestation.json").read_text(encoding="utf-8"))
            issue_neon_framework_approval(work, "localization", session_id="neon-test-sess")
            with patch("sys.stdout", io.StringIO()):
                cli_main(["framework-mode", "--workspace", str(work), "--mode", "localization", "--user-requested", "--neon-root-session", "neon-test-sess"])

            def run_status() -> dict:
                out = io.StringIO()
                with (
                    patch("sys.stdout", out),
                    patch(
                        "game_l10n.cli.require_sdk_activation",
                        return_value={"mode": "reuse", "target": {"engine": "synthetic", "version": "1.0"}, "runtime": {"kind": "local"}},
                    ),
                    patch("game_l10n.cli.require_inventory_attestation", return_value=inv_att),
                ):
                    rc = cli_main(["status", "--workspace", str(work)])
                self.assertEqual(rc, 0)
                return json.loads(out.getvalue())

            miss_status = run_status()
            self.assertNotIn("unique_summary", miss_status["inventory_gate"])

            render_progress_dashboard(work, refresh_unique=True)
            hit_status = run_status()
            self.assertEqual(hit_status["inventory_gate"]["unique_summary"]["unique_source_strings"], 2)

            (work / ".game-l10n/native/unique-inventory-summary.json").unlink()
            miss_again = run_status()
            self.assertNotIn("unique_summary", miss_again["inventory_gate"])

    def test_live_context_relay_supersedes_stale_receipt_in_snapshot_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            ctx_dir = work / ".game-l10n" / "data-plane" / "context_analyzer"
            ctx_dir.mkdir(parents=True, exist_ok=True)
            (ctx_dir / "receipt.json").write_text(
                json.dumps(
                    {
                        "task_id": "stale-task-6",
                        "status": "error",
                        "counts": {"total": 100, "success": 10, "error": 1, "pending": 89},
                        "issue_codes": ["timeout"],
                    }
                ),
                encoding="utf-8",
            )
            (ctx_dir / "relay.json").write_text(
                json.dumps({"task_id": "live-task-7", "attempt": 7}),
                encoding="utf-8",
            )

            live_status = {
                "claims": {"committed": 42, "claimed": 4, "failed": 2, "unclaimed": 52, "invalid": 0},
                "slots_with_valid_claims": 4,
                "issue_codes": {"fallback_required": 2},
            }
            with patch("game_l10n.data_plane_task._context_claim_status", return_value=live_status):
                snap = build_dashboard_snapshot(work)
                self.assertTrue(snap["context_analyzer"].get("live"))
                self.assertEqual(snap["context_analyzer"]["counts"]["success"], 42)
                self.assertEqual(snap["context_analyzer"]["counts"]["total"], 100)
                self.assertEqual(snap["context_analyzer"]["counts"]["claimed"], 4)
                self.assertEqual(snap["context_analyzer"]["counts"]["unclaimed"], 52)
                self.assertEqual(snap["context_analyzer"]["counts"]["error"], 2)

                html_out = work / "live.html"
                md_out = work / "live.md"
                rendered = render_progress_dashboard(work, html_out=html_out, md_out=md_out)
                self.assertTrue(rendered["snapshot"]["context_analyzer"].get("live"))

            html_text = html_out.read_text(encoding="utf-8")
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("42 / 100", html_text)
            self.assertIn("\uc2e4\ud589 \uc911", html_text)
            self.assertIn("42 / 100", md_text)
            self.assertIn("live slots: `4`", md_text)
            for secret in ("SYNTH_HELLO_ALPHA", "SYNTH_WORLD_BETA", "SYNTH_RETIRED_ONLY"):
                self.assertNotIn(secret, html_text)
                self.assertNotIn(secret, md_text)

    def test_watch_progress_dashboard_cli_updates_state_and_log_without_rewriting_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            ctx_dir = work / ".game-l10n" / "data-plane" / "context_analyzer"
            ctx_dir.mkdir(parents=True, exist_ok=True)
            (ctx_dir / "relay.json").write_text(
                json.dumps({"task_id": "live-task-7", "attempt": 7}),
                encoding="utf-8",
            )
            live_status = {
                "claims": {"committed": 15, "claimed": 2, "failed": 1, "unclaimed": 82, "invalid": 0},
                "slots_with_valid_claims": 2,
                "issue_codes": {"fallback_required": 1},
            }

            state_out = work / "ext" / "dashboard_state.json"
            log_out = work / "ext" / "activity.jsonl"
            buf = io.StringIO()
            with (
                patch("sys.stdout", buf),
                patch("game_l10n.data_plane_task._context_claim_status", return_value=live_status),
            ):
                rc = cli_main(
                    [
                        "watch-progress-dashboard",
                        "--workspace",
                        str(work),
                        "--state-out",
                        str(state_out),
                        "--log-out",
                        str(log_out),
                        "--interval-seconds",
                        "0",
                        "--resume-refresh-seconds",
                        "60",
                        "--max-ticks",
                        "2",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["schema"], "parr0t.antigravity-dashboard-watch.v1")
            self.assertEqual(payload["ticks"], 2)
            self.assertTrue(state_out.is_file())
            self.assertTrue(log_out.is_file())
            self.assertTrue((work / DASHBOARD_STATE_RELATIVE).is_file())
            self.assertFalse((work / DEFAULT_HTML_RELATIVE).exists())
            self.assertFalse((work / DEFAULT_MD_RELATIVE).exists())

            state_payload = json.loads(state_out.read_text(encoding="utf-8"))
            self.assertEqual(state_payload["context_analyzer"]["counts"]["success"], 15)

            log_lines = [
                json.loads(line)
                for line in log_out.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            ctx_events = [row for row in log_lines if row.get("stage") == "context_analyzer"]
            self.assertEqual(len(ctx_events), 1)
            self.assertEqual(ctx_events[0]["event"], "attempt_7_live_progress")
            self.assertEqual(ctx_events[0]["counts"]["committed"], 15)

    def test_dashboard_data_server_serves_state_and_logs_and_enforces_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.json"
            log_path = root / "activity.jsonl"
            state_path.write_text(
                json.dumps({"schema": "parr0t.antigravity-dashboard.v1", "ok": True}),
                encoding="utf-8",
            )
            log_path.write_text(
                json.dumps({"schema": "parr0t.antigravity-activity-event.v1", "stage": "core", "event": "tick", "status": "info"}) + "\n",
                encoding="utf-8",
            )
            server = _DashboardDataServer(state_path, log_path, "secret-token-123")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state?token=secret-token-123") as resp:
                    self.assertEqual(resp.status, 200)
                    state_body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(state_body["ok"])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/logs?token=secret-token-123") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("parr0t.antigravity-activity-event.v1", resp.read().decode("utf-8"))
                with self.assertRaises(urllib.error.HTTPError) as exc_ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state?token=wrong")
                self.assertEqual(exc_ctx.exception.code, 401)
                with self.assertRaises(urllib.error.HTTPError) as missing_ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/logs")
                self.assertEqual(missing_ctx.exception.code, 401)
            finally:
                server.shutdown()
                server.server_close()

    def test_render_progress_dashboard_static_shell_embeds_config_and_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            html_out = work / "shell.html"
            md_out = work / "shell.md"
            state_out = work / "scratch" / "dashboard_state.json"
            log_out = work / "scratch" / "activity.jsonl"
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(
                    [
                        "render-progress-dashboard",
                        "--workspace",
                        str(work),
                        "--html-out",
                        str(html_out),
                        "--md-out",
                        str(md_out),
                        "--state-out",
                        str(state_out),
                        "--log-out",
                        str(log_out),
                        "--state-url",
                        "./scratch/dashboard_state.json",
                        "--log-url",
                        "./scratch/activity.jsonl",
                        "--api-url",
                        "http://127.0.0.1:12345/api/state?token=abc",
                        "--api-logs-url",
                        "http://127.0.0.1:12345/api/logs?token=abc",
                        "--poll-ms",
                        "15000",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["state_path"], str(state_out.resolve()))
            self.assertEqual(payload["log_path"], str(log_out.resolve()))
            html_text = html_out.read_text(encoding="utf-8")
            self.assertIn('id="initial-snapshot"', html_text)
            self.assertIn('id="dash-config"', html_text)
            self.assertIn("parseActivityJsonl", html_text)
            self.assertIn("pollOnce", html_text)
            self.assertIn("./scratch/dashboard_state.json", html_text)
            self.assertIn("./scratch/activity.jsonl", html_text)
            self.assertIn("http://127.0.0.1:12345/api/state?token=abc", html_text)
            self.assertIn("http://127.0.0.1:12345/api/logs?token=abc", html_text)
            self.assertIn("LIVE", html_text)

    def test_active_workers_neon_registry_surfaces_ids_and_caps_text_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            native_dir = work / ".game-l10n" / "native"
            hosts_dir = native_dir / "hosts"
            hosts_dir.mkdir(parents=True, exist_ok=True)
            (native_dir / "runtime.json").write_text(
                json.dumps({"host": "neon", "transport": "native-host-api", "models": {"native-luna": "opencodex/gpt-6-luna:high"}}),
                encoding="utf-8",
            )
            (hosts_dir / "neon.json").write_text(
                json.dumps({"host": "neon", "max_workers": 25}),
                encoding="utf-8",
            )
            (native_dir / "neon-active-workers.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.neon-active-workers.v1",
                        "pid": os.getpid(),
                        "host_max_workers": 25,
                        "workers": [
                            {
                                "worker_id": "neon-ctx-alpha001",
                                "task_key": "worker-1",
                                "slot": 1,
                                "role": "context_analyzer",
                                "model": "opencodex/gpt-6-luna:high",
                                "status": "running",
                                "completed_units": 12,
                                "failed_units": 1,
                            },
                            {
                                "worker_id": "neon-ctx-beta0002",
                                "task_key": "worker-2",
                                "slot": 2,
                                "role": "context_analyzer",
                                "model": "opencodex/gpt-6-luna:high",
                                "status": "running",
                                "completed_units": 9,
                                "failed_units": 0,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            snap = build_dashboard_snapshot(work)
            aw = snap["active_workers"]
            self.assertEqual(aw["source"], "neon_registry")
            self.assertEqual(aw["count"], 2)
            self.assertEqual(aw["host_max_workers"], 25)
            self.assertEqual([w["worker_id"] for w in aw["workers"]], ["neon-ctx-alpha001", "neon-ctx-beta0002"])

            html_out = work / "workers.html"
            md_out = work / "workers.md"
            render_progress_dashboard(work, html_out=html_out, md_out=md_out)
            html_text = html_out.read_text(encoding="utf-8")
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("neon-ctx-alpha001", html_text)
            self.assertIn("neon-ctx-beta0002", html_text)
            self.assertIn('id="active-workers-grid"', html_text)
            self.assertIn("neon-ctx-alpha001", md_text)
            self.assertIn("**Running**: `2`", md_text)

    def test_active_workers_live_claims_fallback_without_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            ctx_dir = work / ".game-l10n" / "data-plane" / "context_analyzer"
            ctx_dir.mkdir(parents=True, exist_ok=True)
            task_id = "abcdef1234567890"
            (ctx_dir / "relay.json").write_text(
                json.dumps({
                    "task_id": task_id,
                    "attempt": 7,
                    "max_workers": 6,
                    "launch_contract": {"model": "opencodex/gpt-6-luna:high"},
                }),
                encoding="utf-8",
            )
            claim_root = work / ".game-l10n" / "context-progress" / "claims" / task_id
            for name, doc in (
                ("chunk-a", {"slot": 1, "status": "claimed", "rows": [{"source": "SECRET_TEXT_SHOULD_NEVER_APPEAR"}]}),
                ("chunk-b", {"slot": 3, "status": "claimed", "rows": [{"source": "SECRET_TEXT_2"}]}),
                ("chunk-c", {"slot": 1, "status": "committed", "rows": [{"source": "SECRET_TEXT_3"}]}),
                ("chunk-d", {"slot": 3, "status": "failed"}),
            ):
                p = claim_root / name / "claim.json"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(doc), encoding="utf-8")

            live_status = {
                "claims": {"committed": 1, "claimed": 2, "failed": 1, "unclaimed": 0, "invalid": 0},
                "slots_with_valid_claims": 2,
                "issue_codes": {"fallback_required": 1},
            }
            with patch("game_l10n.data_plane_task._context_claim_status", return_value=live_status):
                snap = build_dashboard_snapshot(work)
            aw = snap["active_workers"]
            self.assertEqual(aw["source"], "live_claims")
            self.assertEqual(aw["count"], 2)
            self.assertEqual(aw["configured_max_workers"], 6)
            self.assertEqual([w["worker_id"] for w in aw["workers"]], ["neon-ctx-slot-1-abcdef12", "neon-ctx-slot-3-abcdef12"])
            self.assertEqual(aw["workers"][0]["completed_units"], 1)
            self.assertEqual(aw["workers"][1]["failed_units"], 1)
            dumped = json.dumps(aw)
            self.assertNotIn("SECRET_TEXT", dumped)

    def test_dashboard_panel_renders_local_time_and_scrollable_worker_grid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = self._make_workspace(Path(tmp))
            self._write_inventory(work, primary_fp="fp-1")
            record_activity_event(work, stage="core", event="local_time_check", status="info", counts={"ok": 1})
            html_out = work / "local.html"
            md_out = work / "local.md"
            render_progress_dashboard(work, html_out=html_out, md_out=md_out)
            html_text = html_out.read_text(encoding="utf-8")
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("formatLocalTime", html_text)
            self.assertRegex(html_text, r'id="dash-updated-ts"[^>]*>\d{2}:\d{2}:\d{2}</span>')
            self.assertNotIn(" UTC</span>", html_text)
            self.assertIn('id="active-workers-grid"', html_text)
            self.assertIn("overflow-y-auto", html_text)
            self.assertIn("Updated (Local)", md_text)
            self.assertIn("| Time (Local) |", md_text)
            self.assertNotIn("Updated (UTC)", md_text)
            self.assertNotIn("| Time (UTC) |", md_text)

    def test_user_model_limits_external_store_and_dashboard_panel_api(self) -> None:
        from game_l10n import user_model_limits
        from game_l10n.native_host import NEON_OPENCODEX_PROTOCOL, configure_native_host
        from game_l10n.native_runtime import configure_native_runtime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = self._make_workspace(root)
            self._write_inventory(work, primary_fp="fp-1")
            controls_dir = root / "user-controls-ext"
            configure_native_host(
                work, "neon-dyn", "http://127.0.0.1:10100/v1", protocol=NEON_OPENCODEX_PROTOCOL, max_workers=10
            )
            configure_native_runtime(
                work,
                "neon-dyn",
                {
                    "native-luna": "opencodex/gpt-6-luna:high",
                    "native-strong-review": "opencodex/gpt-6.1-sol:high",
                    "native-translation-fallback": "antigravity/neon-subagent",
                },
                transport="native-host-api",
            )
            with patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls_dir):
                limit_file = user_model_limits.user_model_limits_path(work)
                self.assertFalse(limit_file.resolve().is_relative_to(work.resolve()))

                with self.assertRaises(ValueError):
                    user_model_limits.save_user_model_limits(
                        work, {"opencodex/unknown": 5}, allowed_models={"opencodex/gpt-6-luna:high"}
                    )
                with self.assertRaises(ValueError):
                    user_model_limits.save_user_model_limits(
                        work, {"opencodex/gpt-6-luna:high": 999}, allowed_models={"opencodex/gpt-6-luna:high"}
                    )

                state_path = root / "state.json"
                log_path = work / ACTIVITY_LOG_RELATIVE
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text("", encoding="utf-8")
                refreshed = {"count": 0}

                def _on_refresh() -> None:
                    refreshed["count"] += 1

                server = _DashboardDataServer(
                    state_path, log_path, "tok-user-1", work_dir=work, on_limits_updated=_on_refresh
                )
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    port = server.server_address[1]
                    limits_url = f"http://127.0.0.1:{port}/api/model-limits?token=tok-user-1"

                    # POST without required user-control header & nonce must fail 403.
                    req_bad = urllib.request.Request(
                        limits_url,
                        data=json.dumps({"model": "opencodex/gpt-6-luna:high", "max_workers": 42}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                        urllib.request.urlopen(req_bad)
                    self.assertEqual(ctx_403.exception.code, 403)

                    with urllib.request.urlopen(limits_url) as resp:
                        self.assertEqual(resp.status, 200)
                        get_doc = json.loads(resp.read().decode("utf-8"))
                    nonce = get_doc["nonce"]
                    self.assertTrue(nonce)

                    req_ok = urllib.request.Request(
                        limits_url,
                        data=json.dumps({"model": "opencodex/gpt-6-luna:high", "max_workers": 77}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-Parr0t-User-Control": "dashboard-panel",
                            "X-Parr0t-Nonce": nonce,
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok) as resp:
                        self.assertEqual(resp.status, 200)
                        post_doc = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(post_doc["saved"]["limits"]["opencodex/gpt-6-luna:high"], 77)
                    self.assertEqual(refreshed["count"], 1)

                    # Replaying a consumed single-use nonce must fail 403.
                    with self.assertRaises(urllib.error.HTTPError) as ctx_replay:
                        urllib.request.urlopen(req_ok)
                    self.assertEqual(ctx_replay.exception.code, 403)

                    # Reject unbound models with 400.
                    req_unbound = urllib.request.Request(
                        limits_url,
                        data=json.dumps({"model": "opencodex/unbound-model:high", "max_workers": 10}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-Parr0t-User-Control": "dashboard-panel",
                            "X-Parr0t-Nonce": post_doc["nonce"],
                        },
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                        urllib.request.urlopen(req_unbound)
                    self.assertEqual(ctx_400.exception.code, 400)

                    html_out = work / "limits.html"
                    md_out = work / "limits.md"
                    render_progress_dashboard(
                        work, html_out=html_out, md_out=md_out, api_limits_url=limits_url
                    )
                    html_text = html_out.read_text(encoding="utf-8")
                    self.assertIn('id="model-limits-panel"', html_text)
                    self.assertIn("opencodex/gpt-6-luna:high", html_text)
                    self.assertIn("opencodex/gpt-6.1-sol:high", html_text)
                    self.assertIn("apiLimitsUrl", html_text)
                    self.assertIn("77", md_out.read_text(encoding="utf-8"))
                finally:
                    server.shutdown()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
