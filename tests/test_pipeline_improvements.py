"""Regression tests for Core pipeline improvements (routing, broker, resume, policy, packaging)."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from game_l10n.antigravity_sdk import load_cached_unique_summary
from game_l10n.cli import main as cli_main
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.coverage import save_inventory_attestation
from game_l10n.data_plane_task import (
    DEFAULT_CONTEXT_CHUNK_CHARS,
    NEON_OPENCODEX_DEFAULT_CONTEXT_CHUNK_CHARS,
    _default_context_chunk_chars,
    prepare_data_plane_task,
)
from game_l10n.errors import ConfigurationError
from game_l10n.model_policy import NATIVE_ROLE_ROUTES, apply_native_role_models
from game_l10n.models import AttemptRecord, TranslationResult
from game_l10n.native_broker import run_native_broker
from game_l10n.native_host import NEON_OPENCODEX_PROTOCOL, configure_native_host
from game_l10n.native_resume import native_resume_status
from game_l10n.native_review import _bound_result, _pending_segment, partition_native_review_routes
from game_l10n.native_runtime import configure_native_runtime
from game_l10n.runtime_approval import create_runtime_approval
from game_l10n.formats import write_results
from game_l10n.store import stable_hash
from game_l10n.workspace import (
    initialize_workspace,
    load_config,
    record_sdk_activation,
    record_sdk_selection,
    refresh_sdk_inventory,
    update_failure_queue_policy,
)
from tests.test_native_pass import review_segment


def _run_cli(*argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with patch("sys.stdout", buf):
        code = cli_main(list(argv))
    return code, buf.getvalue()


class PipelineImprovementsTests(unittest.TestCase):
    def test_rewrite_fallback_role_policy_binds_rewriters_slot_1(self) -> None:
        self.assertEqual(NATIVE_ROLE_ROUTES["rewrite-fallback"], "native-rewrite-fallback")
        config = {
            "provider_preset": "codex-app-native",
            "routing": {"rewriters": ["native-rewrite"]},
        }
        updated = apply_native_role_models(
            config,
            {"rewrite": "gpt-6.2-sol:high", "rewrite-fallback": "antigravity/neon-subagent"},
        )
        self.assertEqual(
            updated["routing"]["rewriters"],
            ["native-rewrite", "native-rewrite-fallback"],
        )
        self.assertEqual(
            updated["model_policy"]["native_roles"]["rewrite-fallback"],
            "antigravity/neon-subagent",
        )

    def test_refusal_and_language_failure_sticky_routing_on_review_and_rewrite(self) -> None:
        primary_rev, fallback_rev = "native-strong-review", "native-review-fallback"
        primary_rw, fallback_rw = "native-rewrite", "native-rewrite-fallback"
        models = {
            primary_rev: "gpt-6.2-sol:high",
            fallback_rev: "antigravity/neon-subagent",
            primary_rw: "gpt-6.2-sol:high",
            fallback_rw: "antigravity/neon-subagent",
        }

        lang_fail = review_segment("lang-fail")
        r_lang = _bound_result(lang_fail)
        r_lang.attempts = [
            AttemptRecord(
                "review-rewrite",
                primary_rw,
                "error",
                model="gpt-6.2-sol:high",
                candidate_generation=1,
                issues=["target_script_absent"],
            ),
        ]

        refused_judge = review_segment("refused-judge")
        r_ref_judge = _bound_result(refused_judge)
        r_ref_judge.attempts = [
            AttemptRecord(
                "review",
                primary_rev,
                "refused",
                model="gpt-6.2-sol:high",
                candidate_generation=1,
            ),
        ]

        normal_flagged = review_segment("normal-flagged")
        r_norm = _bound_result(normal_flagged)
        r_norm.attempts = [
            AttemptRecord(
                "review",
                primary_rev,
                "rewrite",
                model="gpt-6.2-sol:high",
                candidate_generation=1,
            ),
        ]

        glossary_err = review_segment("glossary-err")
        r_gloss = _bound_result(glossary_err)
        r_gloss.attempts = [
            AttemptRecord(
                "review-rewrite",
                primary_rw,
                "error",
                model="gpt-6.2-sol:high",
                candidate_generation=1,
                issues=["glossary-missing"],
            ),
        ]

        rev_groups = partition_native_review_routes(
            [_pending_segment(lang_fail, r_lang), _pending_segment(glossary_err, r_gloss)],
            [primary_rev, fallback_rev],
            stage="review",
            route_models=models,
        )
        self.assertEqual([s.id for s in rev_groups.get(fallback_rev, [])], ["lang-fail"])
        self.assertEqual([s.id for s in rev_groups.get(primary_rev, [])], ["glossary-err"])

        rw_groups = partition_native_review_routes(
            [
                _pending_segment(lang_fail, r_lang),
                _pending_segment(refused_judge, r_ref_judge),
                _pending_segment(normal_flagged, r_norm),
            ],
            [primary_rw, fallback_rw],
            stage="review-rewrite",
            route_models=models,
        )
        self.assertEqual(
            sorted(s.id for s in rw_groups.get(fallback_rw, [])),
            ["lang-fail", "refused-judge"],
        )
        self.assertEqual([s.id for s in rw_groups.get(primary_rw, [])], ["normal-flagged"])

    def test_neon_broker_returns_explicit_subagent_dispatch_for_tool_bearing_data_plane(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk_root=sdk, game_roots=[game], target_language="ko")
            establish_control_plane_entry(work)
            configure_native_host(
                work,
                host="neon",
                endpoint="http://127.0.0.1:10100/v1",
                protocol=NEON_OPENCODEX_PROTOCOL,
            )
            configure_native_runtime(
                work,
                "neon",
                {
                    "native-logic": "gpt-6.3-astra:high",
                    "native-sol": "gpt-6.2-sol:high",
                    "native-luna": "gpt-6-luna:high",
                },
                transport="native-host-api",
            )
            config = load_config(work)
            prepared = prepare_data_plane_task(
                work,
                work / ".game-l10n" / "data-plane" / "source_probe",
                worker_role="source_probe",
                config=config,
                sdk_activation={"status": "pending"},
            )
            reply = run_native_broker(work, work / prepared["relay_path"])
            self.assertEqual(reply["status"], "subagent_dispatch_required")
            self.assertEqual(reply["action"], "dispatch_isolated_data_plane_subagent")
            self.assertEqual(reply["execution_mode"], "antigravity_subagent")
            self.assertEqual(reply["worker_role"], "source_probe")
            self.assertEqual(reply["issue_codes"], [])

    def test_native_resume_multiple_all_complete_returns_complete(self) -> None:
        from tests.test_native_resume import NativeResumeTests

        helper = NativeResumeTests()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, first_results = helper._prepare(root, "first", records=2)
            second, second_results = helper._prepare(root, "second", records=2)
            helper._finish_wave(root, first, first_results)
            helper._finish_wave(root, second, second_results)
            summary = native_resume_status(root)
            self.assertEqual(summary["status"], "complete")
            self.assertIsNone(summary["selected"])
            self.assertEqual(summary["issue_codes"], [])
            self.assertEqual(len(summary["candidates"]), 2)
            explicit = native_resume_status(root, manifest_path=first)
            self.assertEqual(explicit["status"], "ready")
            self.assertEqual(explicit["selected"]["state"], "complete")

    def test_policy_allow_incomplete_artifact_and_neon_default_chunk_chars(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk_root=sdk, game_roots=[game], target_language="ko")
            self.assertEqual(_default_context_chunk_chars(work, load_config(work)), DEFAULT_CONTEXT_CHUNK_CHARS)

            with self.assertRaises(ConfigurationError):
                update_failure_queue_policy(work, allow_incomplete_artifact=True, user_requested=False)

            code, out = _run_cli(
                "policy",
                "--workspace",
                str(work),
                "--allow-incomplete-artifact",
                "yes",
                "--user-requested",
            )
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["allow_incomplete_artifact"])
            self.assertTrue(load_config(work)["failure_queue"]["allow_incomplete_artifact"])

            establish_control_plane_entry(work)
            configure_native_host(
                work,
                host="neon",
                endpoint="http://127.0.0.1:10100/v1",
                protocol=NEON_OPENCODEX_PROTOCOL,
            )
            configure_native_runtime(
                work,
                "neon",
                {"native-sol": "gpt-6.2-sol:high"},
                transport="native-host-api",
            )
            self.assertEqual(
                _default_context_chunk_chars(work, load_config(work)),
                NEON_OPENCODEX_DEFAULT_CONTEXT_CHUNK_CHARS,
            )
            explicit_cfg = load_config(work)
            explicit_cfg["routing"]["context_chunk_chars"] = 22000
            self.assertEqual(_default_context_chunk_chars(work, explicit_cfg), 22000)

    def test_scan_accepted_batches_unique_summary_and_verified_fs_package_restore_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            (game / "content").mkdir(parents=True)
            (game / "scripts" / "mod").mkdir(parents=True)
            (game / "fixture-app.exe").write_bytes(b"FAKE-EXE")
            orig_part = b'{"label":"SYNTHETIC_ONE"}\n'
            orig_script = b'var x = "SYNTHETIC_TWO";\n'
            (game / "content" / "part-a.json").write_bytes(orig_part)
            (game / "scripts" / "mod" / "demo.js").write_bytes(orig_script)

            initialize_workspace(work, sdk_root=sdk, game_roots=[game], target_language="ko")
            establish_control_plane_entry(work)

            # Replace default pass-through stubs so private-new SDK activation succeeds on both LF (Linux) and CRLF (Windows)
            (work / "tools" / "unpack.py").write_text("# synthetic fixture unpack adapter\n", encoding="utf-8")
            (work / "tools" / "pack.py").write_text("# synthetic fixture pack adapter\n", encoding="utf-8")

            # Activate workspace SDK cleanly via official inventory/selection/activation flow
            refresh_sdk_inventory(work, refresh_remote=False)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture",
                target_version="1.0",
            )
            cfg = load_config(work)
            cfg["release_checkpoint"]["required_for_distribution"] = False
            (work / "game-l10n.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            record_sdk_activation(work)

            # Write primary & independent inventories
            primary = work / "inputs" / "primary-inventory.json"
            independent = work / "inputs" / "independent-inventory.json"
            primary.parent.mkdir(parents=True, exist_ok=True)
            segs = [
                {"id": "s1", "source": "SYNTHETIC_ONE", "metadata": {"text_type": "label", "blocking_on_failure": True}},
                {"id": "s2", "source": "SYNTHETIC_TWO", "metadata": {"text_type": "label", "blocking_on_failure": True}},
            ]
            base_inv = {
                "schema": "parr0t.source-inventory.v1",
                "coverage": {"declared_complete": True, "exclusions": []},
                "segments": segs,
            }
            primary.write_text(
                json.dumps({**base_inv, "method": "m1", "implementation_fingerprint": "fp1"}),
                encoding="utf-8",
            )
            independent.write_text(
                json.dumps({**base_inv, "method": "m2", "implementation_fingerprint": "fp2"}),
                encoding="utf-8",
            )
            inv_state = save_inventory_attestation(work, primary, independent)

            # Record disabled image policy and minimal valid context-state so status reaches pack check
            _run_cli("image-localization-policy", "--workspace", str(work), "--mode", "disabled", "--user-requested")
            ctx_pack = work / "context" / "context-pack.json"
            ctx_pack.parent.mkdir(parents=True, exist_ok=True)
            ctx_body = json.dumps({"schema": "parr0t.context-pack.v1", "global_style_rules": ["natural"]}).encode("utf-8")
            ctx_pack.write_bytes(ctx_body)
            (work / ".game-l10n" / "context-state.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.context-state.v2",
                        "status": "success",
                        "source_inventory_fingerprint": inv_state["primary_fingerprint"],
                        "output_sha256": hashlib.sha256(ctx_body).hexdigest(),
                        "output_size": len(ctx_body),
                        "execution": {"status": "success", "total_parts": 1, "completed_parts": 1, "parts": [{"status": "success"}]},
                    }
                ),
                encoding="utf-8",
            )

            # Create two disjoint batches/**/accepted.json files
            ko_one = "\ud14c\uc2a4\ud2b81"
            ko_two = "\ud14c\uc2a4\ud2b82"
            for bname, sid, src, txt in (
                ("b1", "s1", "SYNTHETIC_ONE", ko_one),
                ("b2", "s2", "SYNTHETIC_TWO", ko_two),
            ):
                bdir = work / "batches" / bname
                bdir.mkdir(parents=True, exist_ok=True)
                write_results(
                    bdir / "accepted.json",
                    [
                        TranslationResult(
                            segment_id=sid,
                            source=src,
                            text=txt,
                            status="reviewed",
                            candidate_generation=1,
                            candidate_digest=stable_hash(txt),
                            review_outcome="approved",
                            acceptance_authority="reviewer",
                            attempts=[
                                AttemptRecord("review-triage", "native-triage", "approved", candidate_generation=1)
                            ],
                        )
                    ],
                )

            approved_out = work / "translations" / "approved-joined.json"
            code, out = _run_cli(
                "collect-reviewed-candidates",
                "--workspace",
                str(work),
                "--input",
                str(primary),
                "--scan-accepted-batches",
                "--output",
                str(approved_out),
            )
            self.assertEqual(code, 0)
            joined = json.loads(out)
            self.assertEqual(joined["reviewed"], 2)
            self.assertEqual(joined["unresolved"], 0)

            uniq = load_cached_unique_summary(work, inv_state)
            self.assertIsNotNone(uniq)
            self.assertEqual(uniq["approved_occurrences_in_active"], 2)
            self.assertEqual(uniq["approved_unique_source_strings"], 2)

            # Finalize for pack
            empty_failures = work / "batches" / "empty-failures.jsonl"
            empty_failures.write_text("", encoding="utf-8")
            final_out = work / "translations" / "final-ko.json"
            code, _ = _run_cli(
                "materialize-delivery-candidates",
                "--workspace",
                str(work),
                "--input",
                str(primary),
                "--approved",
                str(approved_out),
                "--pending",
                str(empty_failures),
                "--translation-failures",
                str(empty_failures),
                "--output",
                str(final_out),
                "--finalize-for-pack",
            )
            self.assertEqual(code, 0)

            # Build & verify filesystem package
            payload = work / "dist" / "payload"
            (payload / "content").mkdir(parents=True)
            (payload / "scripts" / "mod").mkdir(parents=True)
            (payload / "content" / "part-a.json").write_bytes(
                json.dumps({"label": ko_one}, ensure_ascii=False).encode("utf-8") + b"\n"
            )
            (payload / "scripts" / "mod" / "demo.js").write_bytes(
                f'var x = "{ko_two}";\n'.encode("utf-8")
            )
            spec = work / "dist" / "spec.json"
            spec.write_text(
                json.dumps(
                    {
                        "patch_id": "synth-cleanup-test",
                        "release_id": "r1",
                        "display_name": "Synthetic Cleanup Test",
                        "local_checkpoint": {
                            "inventory": "inputs/primary-inventory.json",
                            "results": "translations/final-ko.json",
                            "ownership": {"owner": "Owner", "license": "Local"},
                        },
                        "target": {"required_files": ["fixture-app.exe"], "source_bindings": []},
                        "replace_files": [
                            {"path": "content/part-a.json"},
                            {"path": "scripts/mod/demo.js"},
                        ],
                        "custom_errors": [],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            pkg_zip = work / "dist" / "patch.zip"
            code, _ = _run_cli(
                "filesystem-package",
                "--workspace",
                str(work),
                "--payload",
                str(payload),
                "--spec",
                str(spec),
                "--output",
                str(pkg_zip),
            )
            self.assertEqual(code, 0)
            code, _ = _run_cli(
                "verify-filesystem-package",
                "--workspace",
                str(work),
                "--package",
                str(pkg_zip),
            )
            self.assertEqual(code, 0)

            # Verify status transitions to local_patch_ready
            code, status_raw = _run_cli("status", "--workspace", str(work))
            self.assertEqual(code, 0)
            status_json = json.loads(status_raw)
            self.assertEqual(status_json["next_actions"], ["local_patch_ready"])
            self.assertEqual(status_json["local_artifact"]["status"], "valid")
            self.assertEqual(status_json["local_artifact"]["kind"], "filesystem_package")

            # Synthetic PowerShell Install -> Verify -> Restore & empty backup dir cleanup
            powershell = shutil.which("powershell.exe") or shutil.which("powershell")
            if powershell:
                extract_dir = work / "dist" / "extracted"
                with zipfile.ZipFile(pkg_zip) as archive:
                    archive.extractall(extract_dir)
                installer = extract_dir / "Install-Translation-Patch.ps1"
                install_approval, _ = create_runtime_approval(
                    work,
                    action="install",
                    artifact_path=pkg_zip,
                    target_path=game,
                    user_confirmed=True,
                )
                r1 = subprocess.run(
                    [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer),
                     "-Mode", "Install", "-GameRoot", str(game), "-ApprovalFile", str(install_approval)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
                self.assertIn("PARR0T-S001", r1.stdout)

                r2 = subprocess.run(
                    [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer),
                     "-Mode", "Verify", "-GameRoot", str(game)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
                self.assertIn("PARR0T-S004", r2.stdout)

                remove_approval, _ = create_runtime_approval(
                    work,
                    action="remove",
                    artifact_path=pkg_zip,
                    target_path=game,
                    user_confirmed=True,
                )
                r3 = subprocess.run(
                    [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer),
                     "-Mode", "Restore", "-GameRoot", str(game), "-ApprovalFile", str(remove_approval)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
                self.assertIn("PARR0T-S003", r3.stdout)
                self.assertEqual((game / "content" / "part-a.json").read_bytes(), orig_part)
                self.assertEqual((game / "scripts" / "mod" / "demo.js").read_bytes(), orig_script)
                self.assertFalse((game / "parr0t-patch-status.txt").exists())
                self.assertFalse((game / ".parr0t").exists(), "Restore must remove empty .parr0t backup directories")


if __name__ == "__main__":
    unittest.main()
