from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dataclasses import asdict

from game_l10n.cli import (
    _completion_state_valid,
    _context_state_valid,
    _require_provider_credential,
    build_parser,
    cmd_doctor,
    cmd_init,
    cmd_policy,
    cmd_status,
    cmd_translate,
)
from game_l10n.control_plane import (
    control_plane_entry_state,
    establish_control_plane_entry,
    record_control_plane_leak,
)
from game_l10n.coverage import save_inventory_attestation
from game_l10n.data_plane_task import prepare_data_plane_task
from game_l10n.errors import ConfigurationError, ToolExecutionError
from game_l10n.privacy import PrivacyViolation
from game_l10n.providers import ProviderRegistry
from game_l10n.formats import read_segments
from game_l10n.store import stable_hash
from game_l10n.user_request import record_user_request
from game_l10n.tooling import cached_tool_state, record_verified_pack_artifact, run_cached_tool
from game_l10n.workspace import (
    initialize_workspace,
    inventory_sdk_branches,
    load_config,
    prepare_sdk_profile,
    publish_sdk_profile,
    record_sdk_activation,
    record_sdk_evaluation,
    record_sdk_selection,
    refresh_sdk_inventory,
    require_sdk_activation,
    require_sdk_selection,
    update_repository_policy,
    verify_sdk_promotion_commit,
)


def default_language_completion() -> dict:
    return {
        "enforced": True,
        "binding": {
            "source_language": "ja",
            "target_language": "ko",
            "policy_revision": 0,
            "policy_digest": stable_hash(
                {
                    "target_language": "ko",
                    "revision": 0,
                    "authorization": "default_korean",
                }
            ),
        },
        "complete": True,
        "mismatch_count": 0,
    }


def write_bound_completion(work: Path, result: Path) -> Path:
    body = result.read_bytes()
    path = work / ".game-l10n" / "completion-attestation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": "parr0t.completion-attestation.v3",
                "target_completion": True,
                "static_completion": True,
                "target_language": default_language_completion(),
                "result_artifact": {
                    "path": str(result.resolve()),
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "size": len(body),
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def write_verified_inventory(work: Path) -> tuple[Path, dict]:
    rows = [{"id": "fixture-1", "source": "SOURCE"}]
    primary = work / "inputs" / "primary.json"
    independent = work / "inputs" / "independent.json"
    for path, method in ((primary, "fixture-primary"), (independent, "fixture-independent")):
        path.write_text(
            json.dumps(
                {
                    "schema": "parr0t.source-inventory.v1",
                    "method": method,
                    "implementation_fingerprint": f"{method}-implementation",
                    "coverage": {"declared_complete": True, "exclusions": []},
                    "segments": rows,
                }
            ),
            encoding="utf-8",
        )
    return primary, save_inventory_attestation(work, primary, independent)


def activate_workspace_adapter(
    work: Path, *, reference_checkout: Path | None = None, runtime_root: Path | None = None,
) -> dict:
    for name in ("pack.py", "unpack.py"):
        path = work / "tools" / name
        path.write_text(
            "# fixture adapter implementation\n" + path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    return record_sdk_activation(
        work, reference_checkout=reference_checkout, runtime_root=runtime_root,
    )


class WorkspaceTests(unittest.TestCase):
    def test_doctor_defers_deepseek_key_until_fallback_is_executable(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {}, clear=True
        ):
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(
                work,
                sdk,
                git_choice="disabled",
                provider_preset="codex-app-deepseek",
            )
            output = StringIO()
            with redirect_stdout(output):
                exit_code = cmd_doctor(SimpleNamespace(workspace=str(work)))
            report = json.loads(output.getvalue())
            config = load_config(work)

            with self.assertRaisesRegex(
                ConfigurationError, "E_PROVIDER_CREDENTIAL_REQUIRED"
            ):
                _require_provider_credential(config, "deepseek")

        self.assertEqual(exit_code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(len(report["deferred_credentials"]), 1)
        self.assertIn("DEEPSEEK_API_KEY", report["deferred_credentials"][0])

    def test_doctor_still_requires_primary_api_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {}, clear=True
        ):
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(
                work,
                sdk,
                git_choice="disabled",
                provider_preset="openai-deepseek",
            )
            output = StringIO()
            with redirect_stdout(output):
                exit_code = cmd_doctor(SimpleNamespace(workspace=str(work)))
            report = json.loads(output.getvalue())

        self.assertEqual(exit_code, 1)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("OPENAI_API_KEY" in issue for issue in report["issues"])
        )
        self.assertTrue(
            any(
                "DEEPSEEK_API_KEY" in issue
                for issue in report["deferred_credentials"]
            )
        )

    def test_cli_defaults_to_disabled_git_and_records_explicit_language(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            args = build_parser().parse_args([
                "init-workspace", str(work), "--sdk-root", str(sdk), "--target-language", "fr",
            ])
            with redirect_stdout(StringIO()):
                cmd_init(args)
            config = load_config(work)
            self.assertEqual(config["repository"]["initial_choice"], "disabled")
            self.assertEqual(config["project"]["target_language"], "fr")
            self.assertEqual(config["providers"], [])
            self.assertEqual(config["native_workflow"]["external_provider_roles"], [])
            self.assertEqual(config["routing"]["rewriters"], ["native-sol"])
            self.assertEqual(config["routing"]["reviewers"], ["native-sol"])
            self.assertEqual(config["routing"]["translators"], ["native-luna"])
            from game_l10n.language_policy import target_language_policy
            policy = target_language_policy(work)
            self.assertEqual(policy["target_language"], "fr")
            self.assertEqual(policy["authorization"], "explicit_user_request")
            self.assertFalse((work / ".git").exists())
            self.assertNotIn("publish_approved", config["repository"])

            policy_work = root / "policy-work"
            initialize_workspace(policy_work, sdk)
            policy_args = SimpleNamespace(
                workspace=str(policy_work),
                git_choice="disabled",
                user_confirmed_git_choice=False,
                publish_approved=None,
            )
            with self.assertRaisesRegex(
                ConfigurationError, "explicit user confirmation"
            ):
                cmd_policy(policy_args)
            self.assertEqual(
                load_config(policy_work)["repository"]["initial_choice"], "disabled"
            )
            policy_args.user_confirmed_git_choice = True
            with redirect_stdout(StringIO()):
                cmd_policy(policy_args)
            self.assertEqual(
                load_config(policy_work)["repository"]["initial_choice"], "disabled"
            )

    def test_cli_requires_confirmation_before_enabling_git(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            args = SimpleNamespace(
                workspace=str(work),
                sdk_root=str(sdk),
                game_root=[],
                git_choice="enabled",
                provider_preset="codex-app-deepseek",
                target_language="ko",
                user_confirmed_git_choice=False,
            )
            with self.assertRaisesRegex(ConfigurationError, "explicit user confirmation"):
                cmd_init(args)
            self.assertFalse(work.exists())
            args.user_confirmed_git_choice = True
            with redirect_stdout(StringIO()):
                cmd_init(args)
            self.assertEqual(load_config(work)["repository"]["initial_choice"], "enabled")
            self.assertFalse((work / ".git").exists())

    def test_portable_sdk_snapshot_activates_without_git(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "portable-sdk"
            work = root / "work"
            game = root / "game"
            (sdk / "docs").mkdir(parents=True)
            (sdk / "src" / "game_l10n").mkdir(parents=True)
            game.mkdir()
            (sdk / "AGENTS.md").write_text("portable fixture\n", encoding="utf-8")
            (sdk / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
            (sdk / "docs" / "fixture-sdk.md").write_text(
                "fixture contract\n", encoding="utf-8"
            )
            adapter = sdk / "src" / "game_l10n" / "adapter.py"
            adapter.write_text("VALUE = 1\n", encoding="utf-8")

            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            initial = load_config(work)["sdk_selection"]
            self.assertEqual(initial["inventory_source"], "portable_unidentified")
            self.assertEqual(initial["candidates"], [])

            selection = refresh_sdk_inventory(
                work,
                runtime_root=sdk,
                portable_branch="sdk-fixture-1.0",
                portable_commit="a" * 40,
            )
            self.assertEqual(selection["inventory_source"], "portable_sdk_snapshot")
            self.assertEqual(selection["candidates"][0]["binding_kind"], "content")
            self.assertEqual(selection["candidates"][0]["file_count"], 4)
            record_sdk_evaluation(
                work,
                "sdk-fixture-1.0",
                "compatible",
                "public_contract_match",
                ["docs/fixture-sdk.md"],
                target_engine="fixture",
                target_version="1.0",
            )
            record_sdk_selection(
                work,
                "reuse",
                "sdk-fixture-1.0",
                target_engine="fixture",
                target_version="1.0",
            )
            activation = record_sdk_activation(work, runtime_root=sdk)
            self.assertEqual(activation["runtime"]["kind"], "content")
            self.assertEqual(activation["candidate_commit"], "a" * 40)
            self.assertEqual(require_sdk_activation(work), activation)

            adapter.write_text("VALUE = 2\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "recorded by sdk-activate"):
                require_sdk_activation(work)

    def test_git_sdk_candidate_activates_separately_and_accepts_exact_portable_archive(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            portable = root / "portable-sdk"
            work = root / "work"
            archive = root / "sdk.zip"
            sdk.mkdir()
            game = root / "game"
            game.mkdir()

            def git(*args: str) -> subprocess.CompletedProcess[str]:
                completed = subprocess.run(
                    ["git", *args], cwd=sdk, text=True, capture_output=True, shell=False
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                return completed

            git("init", "-b", "main")
            git("config", "user.name", "Fixture User")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "commit.gpgsign", "false")
            (sdk / "AGENTS.md").write_text("fixture\n", encoding="utf-8")
            (sdk / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
            (sdk / "tests").mkdir()
            (sdk / "tests" / "test_fixture.py").write_text("fixture = 1\n", encoding="utf-8")
            git("add", "AGENTS.md", "pyproject.toml", "tests/test_fixture.py")
            git("commit", "-m", "fixture main")
            git("switch", "-c", "sdk-fixture-1.0")
            (sdk / "docs").mkdir()
            (sdk / "docs" / "fixture-sdk.md").write_text(
                "fixture contract\n", encoding="utf-8"
            )
            git("add", "docs/fixture-sdk.md")
            git("commit", "-m", "fixture sdk")
            candidate_commit = git("rev-parse", "HEAD").stdout.strip()
            git("switch", "main")

            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            candidate = load_config(work)["sdk_selection"]["candidates"][0]
            self.assertEqual(candidate["commit"], candidate_commit)
            record_sdk_evaluation(
                work,
                "sdk-fixture-1.0",
                "compatible",
                "public_contract_match",
                ["docs/fixture-sdk.md"],
                target_engine="fixture",
                target_version="1.0",
            )
            record_sdk_selection(
                work,
                "reuse",
                "sdk-fixture-1.0",
                target_engine="fixture",
                target_version="1.0",
            )

            git("switch", "sdk-fixture-1.0")
            activation = record_sdk_activation(work)
            self.assertEqual(activation["runtime"]["kind"], "git")
            self.assertEqual(activation["runtime"]["path"], str(sdk.resolve()))
            self.assertEqual(require_sdk_activation(work), activation)
            with self.assertRaisesRegex(ConfigurationError, "recorded by sdk-activate"):
                require_sdk_activation(work, runtime_root=work)

            establish_control_plane_entry(work)
            with redirect_stdout(output := StringIO()):
                cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())
            self.assertEqual(status["sdk_activation"]["status"], "active")
            self.assertNotEqual(status["next_actions"], ["activate_selected_sdk_implementation"])

            (sdk / "tests" / "test_fixture.py").write_text("fixture = 2\n", encoding="utf-8")
            (sdk / "tests" / "test_untracked.py").write_text("fixture = 3\n", encoding="utf-8")
            self.assertEqual(require_sdk_activation(work), activation)
            runtime_module = sdk / "runtime.py"
            runtime_module.write_text("changed = True\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "recorded by sdk-activate"):
                require_sdk_activation(work)
            runtime_module.unlink()

            contract = sdk / "docs" / "fixture-sdk.md"
            contract.write_text("changed fixture contract\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "recorded by sdk-activate"):
                require_sdk_activation(work)
            contract.write_text("fixture contract\n", encoding="utf-8")

            git("archive", "--format=zip", f"--output={archive}", "sdk-fixture-1.0")
            with zipfile.ZipFile(archive) as source:
                source.extractall(portable)
            activation = record_sdk_activation(work, runtime_root=portable)
            self.assertEqual(activation["runtime"]["kind"], "content")
            self.assertEqual(
                activation["runtime"]["content_fingerprint"],
                candidate["content_fingerprint"],
            )
            self.assertEqual(
                require_sdk_activation(work, runtime_root=portable), activation
            )

    def test_unidentified_portable_runtime_cannot_justify_private_new(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "portable-main"
            work = root / "work"
            game = root / "game"
            (sdk / "src" / "game_l10n").mkdir(parents=True)
            game.mkdir()
            (sdk / "AGENTS.md").write_text("portable fixture\n", encoding="utf-8")
            (sdk / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
            (sdk / "src" / "game_l10n" / "workspace.py").write_text(
                "# fixture\n", encoding="utf-8"
            )
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)

            with self.assertRaisesRegex(ConfigurationError, "no SDK identity"):
                record_sdk_selection(
                    work,
                    "private-new",
                    target_engine="fixture",
                    target_version="1.0",
                )
            output = StringIO()
            with redirect_stdout(output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())

            self.assertEqual(status["next_actions"], ["register_portable_sdk_snapshot"])
            self.assertEqual(
                status["required_contracts"],
                ["docs/sdk-selection.md", "docs/sdk-branch-contract.md"],
            )

    def test_context_status_binding_supports_fast_and_legacy_states(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = Path(directory) / "context.json"
            body = b"{}\n"
            context.write_bytes(body)
            payload = {
                "status": "success",
                "source_segments_digest": "segments-v1",
                "output_sha256": hashlib.sha256(body).hexdigest(),
                "output_size": len(body),
                "execution": {
                    "status": "success",
                    "total_parts": 1,
                    "completed_parts": 1,
                    "parts": [{"status": "success"}],
                },
            }
            self.assertTrue(
                _context_state_valid(
                    payload,
                    context,
                    "segments-v1",
                    "inventory-v1",
                )
            )
            payload["source_inventory_fingerprint"] = "inventory-v1"
            self.assertTrue(
                _context_state_valid(payload, context, None, "inventory-v1")
            )
            payload["schema"] = "parr0t.context-state.unknown"
            self.assertFalse(
                _context_state_valid(payload, context, None, "inventory-v1")
            )
            self.assertFalse(
                _context_state_valid(payload, context, None, "inventory-v2")
            )
            payload["schema"] = "parr0t.context-state.v2"
            payload["source_inventory_fingerprint"] = "inventory-v1"
            payload["execution"] = {
                "status": "success",
                "total_parts": 0,
                "completed_parts": 0,
                "deterministic_segment_count": 1,
                "parts": [],
            }
            self.assertTrue(
                _context_state_valid(payload, context, None, "inventory-v1")
            )

    def test_execution_migration_preserves_selected_shards_and_removes_obsolete_quotas(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            config_path = work / "game-l10n.json"
            legacy = json.loads(config_path.read_text(encoding="utf-8"))
            execution = legacy["execution"]
            execution["native_shard_records"] = 32
            execution["native_shard_material_tokens"] = 12_000
            execution["max_semantic_model_calls_per_task"] = 1
            execution["bulk_budget_gate_records"] = 4096
            for key in (
                "native_shard_policy_version",
                "native_shard_min_records",
                "native_agent_max_depth",
                "model_controller_allowed",
                "worker_delegation_allowed",
                "max_root_model_calls_per_wave",
                "max_root_model_calls_per_turn",
                "max_root_input_tokens_per_turn",
                "max_root_progress_messages_per_wave",
                "native_review_split_max_depth",
                "per_record_semantic_call_loop_allowed",
                "detail_contract_schema",
                "free_form_execution_contract_allowed",
                "bulk_max_elapsed_minutes",
                "bulk_max_input_tokens",
                "bulk_max_provider_cost_usd",
                "bulk_provider_cost_unmetered",
                "bulk_budget_user_approved",
                "budget_exhaustion_action",
                "contract_reload_policy",
            ):
                execution.pop(key, None)
            config_path.write_text(
                json.dumps(legacy, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            upgraded = load_config(work)["execution"]

        self.assertEqual(upgraded["native_shard_records"], 32)
        self.assertEqual(upgraded["native_shard_material_tokens"], 12_000)
        self.assertFalse(upgraded["model_controller_allowed"])
        self.assertFalse(upgraded["worker_delegation_allowed"])
        self.assertFalse(upgraded["control_turn_budget_user_approved"])
        self.assertIsNone(upgraded["max_root_model_calls_per_wave"])
        self.assertIsNone(upgraded["max_root_model_calls_per_turn"])
        self.assertIsNone(upgraded["max_root_input_tokens_per_turn"])
        self.assertNotIn("max_semantic_model_calls_per_task", upgraded)
        self.assertNotIn("bulk_budget_gate_records", upgraded)

    def test_legacy_framework_turn_limits_are_not_treated_as_user_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            config_path = work / "game-l10n.json"
            legacy = json.loads(config_path.read_text(encoding="utf-8"))
            execution = legacy["execution"]
            execution.pop("control_turn_budget_policy_version", None)
            execution.pop("control_turn_budget_user_approved", None)
            execution["max_root_model_calls_per_wave"] = 12
            execution["max_root_model_calls_per_turn"] = 64
            execution["max_root_input_tokens_per_turn"] = 5_000_000
            execution["budget_exhaustion_action"] = "checkpoint_and_return_control"
            config_path.write_text(
                json.dumps(legacy, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            upgraded = load_config(work)["execution"]

        self.assertEqual(upgraded["control_turn_budget_policy_version"], 2)
        self.assertFalse(upgraded["control_turn_budget_user_approved"])
        self.assertIsNone(upgraded["max_root_model_calls_per_wave"])
        self.assertIsNone(upgraded["max_root_model_calls_per_turn"])
        self.assertIsNone(upgraded["max_root_input_tokens_per_turn"])
        self.assertEqual(
            upgraded["budget_exhaustion_action"],
            "continue_until_terminal_or_actionable_blocker",
        )

    def test_explicit_user_control_turn_budget_survives_config_loading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            execution = config["execution"]
            execution["control_turn_budget_user_approved"] = True
            execution["max_root_model_calls_per_turn"] = 20
            config_path.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            loaded = load_config(work)["execution"]

        self.assertTrue(loaded["control_turn_budget_user_approved"])
        self.assertEqual(loaded["max_root_model_calls_per_turn"], 20)
        self.assertEqual(
            loaded["budget_exhaustion_action"], "checkpoint_and_return_control"
        )

    def test_completion_state_rejects_contradictory_semantic_claims(self) -> None:
        state = {
            "source_inventory": {"fingerprint": "fixture", "static_complete": True},
            "result_alignment": {"complete": True},
            "target_scope": {"full_inventory": True},
            "semantic_review": {
                "complete": False,
                "blocking_unresolved_count": 0,
                "terminal_unresolved_count": 0,
                "failed_count": 0,
            },
            "accounting_complete": True,
            "semantic_completion": True,
            "target_completion": True,
            "static_completion": True,
            "result_artifact": {"path": "fixture", "sha256": "0" * 64, "size": 1},
            "issue_codes": [],
        }
        self.assertFalse(_completion_state_valid(state))

    def test_workspace_defaults_preserve_isolation_without_whole_job_quotas(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk)
            config = load_config(work)
            entry_state = control_plane_entry_state(work)
            control_state = json.loads(
                (work / ".game-l10n" / "control-plane-state.json").read_text(encoding="utf-8")
            )

        execution = config["execution"]
        self.assertEqual(config["repository"]["initial_choice"], "disabled")
        self.assertNotIn("publish_approved", config["repository"])
        self.assertEqual(execution["native_review_shard_records"], 256)
        self.assertEqual(execution["native_review_shard_material_tokens"], 65_536)
        self.assertEqual(execution["native_review_split_max_depth"], 11)
        for key in ("bulk_max_elapsed_minutes", "bulk_max_input_tokens", "bulk_max_provider_cost_usd"):
            self.assertIsNone(execution[key])
        self.assertEqual(execution["native_worker_history"], "none")
        self.assertFalse(execution["native_worker_reuse"])
        self.assertFalse(execution["model_controller_allowed"])
        self.assertFalse(execution["worker_delegation_allowed"])
        self.assertTrue(config["control_plane"]["metadata_only_for_all_data_plane_stages"])
        self.assertTrue(config["control_plane"]["reject_free_form_worker_returns"])
        self.assertTrue(config["control_plane"]["rotate_after_leak"])
        self.assertEqual(control_state["status"], "ready")
        self.assertEqual(entry_state["status"], "pending")
        self.assertEqual(entry_state["issue_code"], "control_plane_entry_required")
        self.assertTrue(config["coverage"]["require_independent_inventory"])
        self.assertTrue(config["coverage"]["separate_static_and_runtime_completion"])
        self.assertTrue(config["failure_queue"]["automatic_resume"])
        self.assertFalse(config["failure_queue"]["allow_incomplete_artifact"])
        self.assertFalse(config["release_checkpoint"]["required_for_distribution"])
        self.assertTrue(config["release_checkpoint"]["reuse_verified_unchanged_targets"])
        self.assertTrue(config["instance_release"]["dormant_until_user_publication_command"])
        self.assertTrue(config["instance_release"]["gate_required_before_external_publication"])
        self.assertEqual(config["runtime"]["default_policy"], "deny")
        self.assertTrue(config["runtime"]["separate_install_and_launch"])

    def test_selected_positive_worker_and_shard_settings_survive_loading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk)
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            selected = {
                "native_shard_records": 512,
                "native_shard_min_records": 128,
                "native_shard_material_tokens": 131_072,
                "native_review_shard_records": 1024,
                "native_review_shard_min_records": 128,
                "native_review_shard_material_tokens": 262_144,
                "native_review_split_max_depth": 14,
                "native_review_split_max_record_amplification": 4,
            }
            config["execution"].update(selected)
            config["routing"].update(max_workers=96, context_max_workers=80)
            config_path.write_text(json.dumps(config), encoding="utf-8")
            loaded = load_config(work)

        for key, value in selected.items():
            self.assertEqual(loaded["execution"][key], value, key)
        self.assertEqual(loaded["routing"]["max_workers"], 96)
        self.assertEqual(loaded["routing"]["context_max_workers"], 80)

    def test_omitted_context_concurrency_uses_selected_worker_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk)
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["routing"]["max_workers"] = 96
            config["routing"].pop("context_max_workers")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            routing = load_config(work)["routing"]

        self.assertEqual(routing["max_workers"], 96)
        self.assertEqual(routing["context_max_workers"], 96)

    def test_bulk_budget_dimensions_are_independently_optional(self) -> None:
        dimensions = {
            "bulk_max_elapsed_minutes": 15,
            "bulk_max_input_tokens": 100_000,
            "bulk_max_provider_cost_usd": 1.25,
        }
        for selected, limit in dimensions.items():
            with self.subTest(dimension=selected), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                sdk = root / "sdk"
                work = root / "work"
                sdk.mkdir()
                initialize_workspace(work, sdk)
                config_path = work / "game-l10n.json"
                config = json.loads(config_path.read_text(encoding="utf-8"))
                config["execution"]["bulk_budget_user_approved"] = True
                config["execution"][selected] = limit
                config_path.write_text(json.dumps(config), encoding="utf-8")
                execution = load_config(work)["execution"]

            self.assertEqual(execution[selected], limit)
            for omitted in dimensions.keys() - {selected}:
                self.assertIsNone(execution[omitted])

    def test_selected_native_topology_and_retry_limits_are_not_preset_frozen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk)
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["providers"] = [{
                "name": "chosen-fallback",
                "type": "compatible_chat",
                "model": "explicit-external-model",
                "base_url": "https://fixture.invalid",
                "api_key_env": "FIXTURE_API_KEY",
                "allowed_roles": ["translation_fallback", "judge_fallback", "selective_rewrite"],
            }]
            config["native_workflow"]["external_provider_roles"] = config["providers"][0]["allowed_roles"]
            selected = {
                "context_analyzers": ["native-selected-context"],
                "translators": ["native-selected-translation", "chosen-fallback"],
                "translator_retries": {"native-selected-translation": 7, "chosen-fallback": 1},
                "review_triagers": ["native-selected-triage"],
                "reviewers": ["native-sol", "chosen-fallback"],
                "rewriters": ["native-selected-rewrite", "chosen-fallback"],
                "review_attempt_limits": {"native-sol": 9, "chosen-fallback": 6},
                "review_max_rounds": 12,
                "defer_fallbacks_until_primary_complete": False,
            }
            config["routing"].update(selected)
            config_path.write_text(json.dumps(config), encoding="utf-8")
            loaded = load_config(work)

        self.assertEqual(loaded["providers"], config["providers"])
        for key, value in selected.items():
            self.assertEqual(loaded["routing"][key], value, key)
        self.assertEqual(loaded["execution_mode"], "codex_app_native")
        self.assertFalse(loaded["native_workflow"]["child_model_cli_allowed"])
        self.assertFalse(loaded["native_workflow"]["external_provider_primary_allowed"])

    def test_native_role_selection_does_not_require_legacy_route_aliases(self) -> None:
        from game_l10n.model_policy import apply_native_role_models

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk)
            config_path = work / "game-l10n.json"
            config = apply_native_role_models(
                json.loads(config_path.read_text(encoding="utf-8")),
                {
                    "translation": "chosen-translation-model",
                    "triage": "chosen-triage-model",
                    "strong-review": "chosen-review-model",
                    "review-fallback": "chosen-fallback-model",
                    "context": "chosen-context-model",
                    "rewrite": "chosen-rewrite-model",
                },
            )
            config["providers"] = []
            config["routing"]["translators"] = ["native-translation"]
            config["routing"]["translator_retries"] = {"native-translation": 4}
            config["routing"]["context_analyzers"] = ["native-context"]
            config_path.write_text(json.dumps(config), encoding="utf-8")
            loaded = load_config(work)

        self.assertEqual(loaded["model_policy"], config["model_policy"])
        self.assertEqual(loaded["providers"], [])
        for key in ("translators", "review_triagers", "reviewers", "rewriters", "context_analyzers"):
            self.assertEqual(loaded["routing"][key], config["routing"][key])
            self.assertNotIn("native-luna", loaded["routing"][key])
            self.assertNotIn("native-sol", loaded["routing"][key])

    def test_missing_retry_defaults_do_not_insert_unselected_routes(self) -> None:
        for preset, primary in (
            ("codex-app-deepseek", "native-luna"),
            ("openai-deepseek", "openai-luna"),
        ):
            with self.subTest(preset=preset), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                sdk = root / "sdk"
                work = root / "work"
                sdk.mkdir()
                initialize_workspace(work, sdk, provider_preset=preset)
                config_path = work / "game-l10n.json"
                config = json.loads(config_path.read_text(encoding="utf-8"))
                config["routing"]["translators"] = [primary, "deepseek"]
                config["routing"].pop("translator_retries")
                config_path.write_text(json.dumps(config), encoding="utf-8")
                loaded = load_config(work)

            self.assertEqual(loaded["routing"]["translators"], [primary, "deepseek"])

    def test_failure_continuation_migration_preserves_explicit_pause_and_output_hold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk)
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["failure_queue"] = {
                "resume_only_after_user_request": True,
                "hold_patch_when_blocking_target_fails": True,
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")
            migrated = load_config(work)["failure_queue"]
            self.assertTrue(migrated["automatic_resume"])
            self.assertFalse(migrated["allow_incomplete_artifact"])

            config["failure_queue"] = {
                "automatic_resume": False,
                "allow_incomplete_artifact": False,
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")
            self.assertEqual(load_config(work)["failure_queue"], config["failure_queue"])

    def test_codex_app_mode_lock_rejects_agent_switch_to_custom(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(
                work,
                sdk,
                git_choice="disabled",
                provider_preset="codex-app-deepseek",
            )
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["provider_preset"] = "custom"
            config["execution_mode"] = "custom_provider"
            config["provider_policy"]["selected_preset"] = "custom"
            config_path.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ConfigurationError, "E_PROVIDER_MODE_DRIFT"):
                load_config(work)

    def test_control_plane_observation_policy_rejects_transcript_access(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["control_plane"]["root_forbidden_observation_sources"].remove(
                "codex_session_log"
            )
            config_path.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ConfigurationError, "E_PROVIDER_MODE_DRIFT"):
                load_config(work)

    def test_codex_app_rejects_child_command_provider_before_registry_construction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(
                work,
                sdk,
                git_choice="disabled",
                provider_preset="codex-app-deepseek",
            )
            config = load_config(work)
            config["providers"] = [
                {
                    "name": "native-luna",
                    "type": "command",
                    "command": ["codex.exe", "exec"],
                }
            ]

            with self.assertRaisesRegex(ConfigurationError, "E_PROVIDER_MODE_DRIFT"):
                ProviderRegistry.from_config(config, work)

    def test_codex_app_direct_translate_stops_before_reading_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(
                work,
                sdk,
                git_choice="disabled",
                provider_preset="codex-app-deepseek",
            )
            args = SimpleNamespace(
                workspace=str(work),
                input="inputs/fixture.jsonl",
                context_input=None,
                context_mode=None,
                output="translations/fixture.jsonl",
                force=False,
                force_context=False,
            )
            with patch("game_l10n.cli.read_segments") as read_segments:
                with self.assertRaisesRegex(
                    ConfigurationError,
                    "E_NATIVE_WORKFLOW_REQUIRED",
                ):
                    cmd_translate(args)
                read_segments.assert_not_called()

    def test_workspace_must_be_outside_sdk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sdk = Path(directory) / "sdk"
            sdk.mkdir()
            with self.assertRaises(PrivacyViolation):
                initialize_workspace(sdk / "private-game", sdk)

    def test_tools_are_cached_and_profile_has_no_game_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled", game_roots=[root / "installed-game"])
            source = work / "game-data" / "asset.bin"
            source.write_bytes(b"private")
            output = work / "inputs" / "unpacked.bin"
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work)
            command = ["python", "tools/unpack.py", "{input}", "{output}"]
            with patch("game_l10n.tooling.subprocess.run", wraps=subprocess.run) as run:
                first = run_cached_tool(
                    stage="unpack", command=command, input_path=source, output_path=output, work_dir=work
                )
            self.assertEqual(run.call_args.args[0][0], sys.executable)
            second = run_cached_tool(
                stage="unpack", command=command, input_path=source, output_path=output, work_dir=work
            )
            output.write_bytes(b"changed")
            third = run_cached_tool(
                stage="unpack", command=command, input_path=source, output_path=output, work_dir=work
            )
            tool_state = json.loads(
                (work / ".game-l10n" / "tool-state.json").read_text(encoding="utf-8")
            )
            profile = prepare_sdk_profile(work, "fixture-engine", "1.0", user_confirmed_success=True)
            manifest = json.loads((profile / "profile.json").read_text(encoding="utf-8"))
            exported = {path.relative_to(profile).as_posix() for path in profile.rglob("*") if path.is_file()}
        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(third["status"], "completed")
        self.assertEqual(tool_state["unpack"]["command"][0], sys.executable)
        self.assertEqual(manifest["profile"], "sdk-fixture-engine-1.0")
        self.assertNotIn("next_step", manifest)
        self.assertNotIn("publish", json.dumps(manifest).lower())
        self.assertEqual(exported, {"profile.json", "tools/pack.py", "tools/unpack.py"})

    def test_tool_cache_checks_content_without_reprocessing_timestamp_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"original")
            output = work / "output.bin"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            arguments = {
                "stage": "unpack",
                "command": ["python", str(tool), "{input}", "{output}"],
                "input_path": source,
                "output_path": output,
                "work_dir": work,
            }
            with patch("game_l10n.tooling.subprocess.run", wraps=subprocess.run) as run:
                self.assertEqual(run_cached_tool(**arguments)["status"], "completed")
                stat = source.stat()
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
                self.assertEqual(cached_tool_state(work, "unpack")["status"], "valid")
                self.assertEqual(run_cached_tool(**arguments)["status"], "skipped")
                self.assertEqual(run.call_count, 1)
                stat = source.stat()
                source.write_bytes(b"modified")
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(
                    cached_tool_state(work, "unpack"),
                    {"status": "stale", "issue_code": "TOOL_INPUT_CHANGED"},
                )
                self.assertEqual(run_cached_tool(**arguments)["status"], "completed")
                self.assertEqual(run.call_count, 2)
            self.assertEqual(output.read_bytes(), b"modified")

    def test_cached_tool_state_rechecks_adapter_bytes_and_configured_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            output = work / "output.bin"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            command = ["python", str(tool), "{input}", "{output}"]
            run_cached_tool(
                stage="unpack", command=command, input_path=source, output_path=output, work_dir=work
            )
            self.assertEqual(cached_tool_state(work, "unpack", command=command)["status"], "valid")
            self.assertEqual(
                cached_tool_state(work, "unpack", command=[*command, "different-mode"]),
                {"status": "stale", "issue_code": "TOOL_COMMAND_CHANGED"},
            )
            self.assertEqual(
                cached_tool_state(work, "unpack", command=[]),
                {"status": "invalid", "issue_code": "TOOL_COMMAND_INVALID"},
            )
            tool.write_text(tool.read_text(encoding="utf-8") + "# changed implementation\n", encoding="utf-8")
            self.assertEqual(
                cached_tool_state(work, "unpack"),
                {"status": "stale", "issue_code": "TOOL_FINGERPRINT_CHANGED"},
            )

    def test_tool_recovers_malformed_stage_state_without_reusing_it(self) -> None:
        for state_body in (
            b'\xff',
            json.dumps({"schema": "parr0t.tool-state.v2", "unpack": []}).encode("utf-8"),
        ):
            with self.subTest(state_body=state_body), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                source = work / "source.bin"
                source.write_bytes(b"fixture")
                output = work / "output.bin"
                tool = work / "copy-tool.py"
                tool.write_text(
                    "import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[2])\n",
                    encoding="utf-8",
                )
                state_path = work / ".game-l10n" / "tool-state.json"
                state_path.parent.mkdir()
                state_path.write_bytes(state_body)
                result = run_cached_tool(
                    stage="unpack",
                    command=["python", str(tool), "{input}", "{output}"],
                    input_path=source,
                    output_path=output,
                    work_dir=work,
                )
                self.assertEqual(result["status"], "completed")
                self.assertEqual(cached_tool_state(work, "unpack")["status"], "valid")

    def test_failed_forced_tool_run_invalidates_previous_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            output = work / "output.bin"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import pathlib, shutil, sys\n"
                "if pathlib.Path('fail.flag').exists():\n"
                "    sys.stderr.write('PRIVATE_FAILURE_EVIDENCE')\n"
                "    raise SystemExit(7)\n"
                "shutil.copyfile(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            arguments = {
                "stage": "unpack",
                "command": ["python", str(tool), "{input}", "{output}"],
                "input_path": source,
                "output_path": output,
                "work_dir": work,
            }
            run_cached_tool(**arguments)
            (work / "fail.flag").touch()
            with self.assertRaisesRegex(ToolExecutionError, "E_TOOL_EXECUTION_FAILED"):
                run_cached_tool(**arguments, force=True)
            self.assertEqual(cached_tool_state(work, "unpack"), {"status": "missing"})
            self.assertEqual(output.read_bytes(), b"fixture")
            evidence = json.loads(
                (work / ".game-l10n" / "tool-logs" / "unpack-latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(evidence["returncode"], 7)
            self.assertEqual(evidence["stderr"], "PRIVATE_FAILURE_EVIDENCE")

    def test_tool_normalizes_relative_paths_before_execution_and_cache_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            output = work / "output.bin"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            command = ["python", str(tool), "{input}", "{output}"]
            first = run_cached_tool(
                stage="unpack",
                command=command,
                input_path=Path(os.path.relpath(source)),
                output_path=Path(os.path.relpath(output)),
                work_dir=Path(os.path.relpath(work)),
            )
            second = run_cached_tool(
                stage="unpack", command=command, input_path=source, output_path=output, work_dir=work
            )
            self.assertEqual(first["status"], "completed")
            self.assertEqual(second["status"], "skipped")
            self.assertEqual(output.read_bytes(), b"fixture")

    def test_tool_rejects_outside_output_and_hardlinked_input_without_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            source = root / "source.bin"
            source.write_bytes(b"fixture")
            alias = work / "alias.bin"
            os.link(source, alias)
            for output in (root / "outside.bin", alias):
                with self.subTest(output=output), patch("game_l10n.tooling.subprocess.run") as run:
                    with self.assertRaises(ToolExecutionError):
                        run_cached_tool(
                            stage="unpack",
                            command=["python", "unused.py", "{input}", "{output}"],
                            input_path=source,
                            output_path=output,
                            work_dir=work,
                        )
                    run.assert_not_called()
            self.assertEqual(source.read_bytes(), b"fixture")

    def test_tool_rejects_missing_input_without_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            with patch("game_l10n.tooling.subprocess.run") as run:
                with self.assertRaisesRegex(ToolExecutionError, "input does not exist"):
                    run_cached_tool(
                        stage="unpack",
                        command=["python", "unused.py", "{input}", "{output}"],
                        input_path=work / "missing.bin",
                        output_path=work / "output.bin",
                        work_dir=work,
                    )
                run.assert_not_called()

    def test_tool_hashes_artifacts_without_whole_file_reads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture" * 200_000)
            output = work / "output.bin"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            arguments = {
                "stage": "unpack",
                "command": ["python", str(tool), "{input}", "{output}"],
                "input_path": source,
                "output_path": output,
                "work_dir": work,
            }
            with patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file allocation")):
                self.assertEqual(run_cached_tool(**arguments)["status"], "completed")
                self.assertEqual(run_cached_tool(**arguments)["status"], "skipped")
                self.assertEqual(cached_tool_state(work, "unpack")["status"], "valid")

    def test_directory_cache_detects_empty_directory_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source"
            source.mkdir()
            (source / "fixture.bin").write_bytes(b"fixture")
            output = work / "output"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import shutil, sys\nshutil.copytree(sys.argv[1], sys.argv[2], dirs_exist_ok=True)\n",
                encoding="utf-8",
            )
            arguments = {
                "stage": "unpack",
                "command": ["python", str(tool), "{input}", "{output}"],
                "input_path": source,
                "output_path": output,
                "work_dir": work,
            }
            run_cached_tool(**arguments)
            (source / "empty").mkdir()
            self.assertEqual(
                cached_tool_state(work, "unpack"),
                {"status": "stale", "issue_code": "TOOL_INPUT_CHANGED"},
            )
            self.assertEqual(run_cached_tool(**arguments)["status"], "completed")
            (output / "empty").rmdir()
            self.assertEqual(
                cached_tool_state(work, "unpack"),
                {"status": "stale", "issue_code": "TOOL_OUTPUT_CHANGED"},
            )

    def test_tool_binds_path_resolved_executable_to_cache_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            output = work / "output.bin"
            tool = work / "copy-tool.py"
            tool.write_text(
                "import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            command = ["synthetic-python", str(tool), "{input}", "{output}"]
            with patch("game_l10n.tooling.shutil.which", return_value=sys.executable):
                with patch("game_l10n.tooling.subprocess.run", wraps=subprocess.run) as run:
                    run_cached_tool(
                        stage="unpack", command=command, input_path=source, output_path=output, work_dir=work
                    )
                self.assertEqual(Path(run.call_args.args[0][0]), Path(sys.executable).resolve())
                self.assertEqual(cached_tool_state(work, "unpack", command=command)["status"], "valid")
            with patch("game_l10n.tooling.shutil.which", return_value=str(work / "other-python.exe")):
                self.assertEqual(
                    cached_tool_state(work, "unpack", command=command),
                    {"status": "stale", "issue_code": "TOOL_COMMAND_CHANGED"},
                )

    def test_tool_rejects_output_alias_created_by_the_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            output = work / "output.bin"
            tool = work / "alias-tool.py"
            tool.write_text(
                "import os, sys\nos.link(sys.argv[1], sys.argv[2])\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ToolExecutionError, "separate from its read-only input"):
                run_cached_tool(
                    stage="unpack",
                    command=["python", str(tool), "{input}", "{output}"],
                    input_path=source,
                    output_path=output,
                    work_dir=work,
                )
            self.assertFalse((work / ".game-l10n" / "tool-state.json").exists())
            self.assertEqual(source.read_bytes(), b"fixture")

    def test_tool_rejects_output_containing_or_overwriting_cache_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            source = root / "source.bin"
            source.write_bytes(b"fixture")
            state_root = work / ".game-l10n"
            for output in (work, state_root, state_root / "tool-state.json", state_root / "tool-state.json.tmp"):
                with self.subTest(output=output), patch("game_l10n.tooling.subprocess.run") as run:
                    with self.assertRaisesRegex(ToolExecutionError, "cache state"):
                        run_cached_tool(
                            stage="unpack",
                            command=["python", "unused.py", "{input}", "{output}"],
                            input_path=source,
                            output_path=output,
                            work_dir=work,
                        )
                    run.assert_not_called()

    def test_tool_start_failure_preserves_private_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            with patch("game_l10n.tooling.subprocess.run", side_effect=OSError("PRIVATE_START_FAILURE")):
                with self.assertRaisesRegex(ToolExecutionError, "E_TOOL_START_FAILED") as captured:
                    run_cached_tool(
                        stage="unpack",
                        command=["python", "unused.py", "{input}", "{output}"],
                        input_path=source,
                        output_path=work / "output.bin",
                        work_dir=work,
                    )
            evidence = json.loads(
                (work / ".game-l10n" / "tool-logs" / "unpack-latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(evidence["returncode"], -1)
            self.assertEqual(evidence["stderr"], "PRIVATE_START_FAILURE")
            self.assertNotIn("PRIVATE_START_FAILURE", str(captured.exception))

    def test_sdk_inventory_accepts_independent_root_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sdk = Path(directory)

            def git(*args: str) -> str:
                result = subprocess.run(
                    ["git", *args], cwd=sdk, text=True, capture_output=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Fixture User")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "commit.gpgsign", "false")
            (sdk / "README.md").write_text("fixture\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "fixture core root")
            git("switch", "--orphan", "sdk-fixture-1.0")
            (sdk / "README.md").write_text("fixture\n", encoding="utf-8")
            (sdk / "docs").mkdir()
            (sdk / "docs" / "fixture-sdk.md").write_text(
                "fixture contract\n", encoding="utf-8"
            )
            git("add", "README.md", "docs/fixture-sdk.md")
            git("commit", "-m", "fixture SDK root")
            expected_commit = git("rev-parse", "HEAD")
            git("switch", "main")

            candidate, = inventory_sdk_branches(sdk)["candidates"]
            self.assertEqual(candidate["branch"], "sdk-fixture-1.0")
            self.assertEqual(candidate["commit"], expected_commit)
            self.assertEqual(candidate["public_contract_paths"], ["docs/fixture-sdk.md"])

    def test_sdk_selection_separates_reference_reuse_from_branch_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()

            def git(*args: str) -> None:
                completed = subprocess.run(
                    ["git", *args], cwd=sdk, text=True, capture_output=True, shell=False
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)

            git("init", "-b", "main")
            git("config", "user.name", "Fixture User")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "commit.gpgsign", "false")
            (sdk / "README.md").write_text("fixture\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "fixture main")
            git("switch", "-c", "sdk-fixture-1.0")
            (sdk / "docs").mkdir()
            (sdk / "docs" / "fixture-sdk.md").write_text("fixture contract\n", encoding="utf-8")
            git("add", "docs/fixture-sdk.md")
            git("commit", "-m", "fixture sdk")
            git("switch", "main")

            initialize_workspace(work, sdk, git_choice="disabled")
            selection = load_config(work)["sdk_selection"]
            self.assertEqual([item["branch"] for item in selection["candidates"]], ["sdk-fixture-1.0"])
            self.assertIn("docs/fixture-sdk.md", selection["candidates"][0]["public_contract_paths"])

            with self.assertRaises(Exception):
                record_sdk_selection(
                    work,
                    "private-new",
                    target_engine="fixture",
                    target_version="2.0",
                )
            with self.assertRaises(Exception):
                record_sdk_evaluation(
                    work,
                    "sdk-fixture-1.0",
                    "reference",
                    "reusable_for_new_identity",
                    target_engine="fixture",
                    target_version="2.0",
                )
            with self.assertRaises(Exception):
                record_sdk_evaluation(
                    work,
                    "sdk-fixture-1.0",
                    "partial",
                    "reusable_with_extension",
                    ["docs/fixture-sdk.md"],
                    target_engine="fixture",
                    target_version="2.0",
                )
            record_sdk_evaluation(
                work,
                "sdk-fixture-1.0",
                "reference",
                "reusable_for_new_identity",
                ["docs/fixture-sdk.md"],
                target_engine="fixture",
                target_version="2.0",
            )
            with self.assertRaises(Exception):
                record_sdk_selection(
                    work,
                    "extend",
                    "sdk-fixture-1.0",
                    target_engine="fixture",
                    target_version="2.0",
                )
            with self.assertRaises(Exception):
                record_sdk_selection(
                    work,
                    "private-new",
                    target_engine="fixture",
                    target_version="2.0",
                )
            decision = record_sdk_selection(
                work,
                "derive-new",
                "sdk-fixture-1.0",
                target_engine="fixture",
                target_version="2.0",
            )
            self.assertEqual(decision["mode"], "derive-new")
            self.assertEqual(decision["target"]["branch"], "sdk-fixture-2.0")
            self.assertEqual(require_sdk_selection(load_config(work)), decision)
            activate_workspace_adapter(work)
            derived_profile = prepare_sdk_profile(
                work, "fixture", "2.0", user_confirmed_success=True
            )
            derived_manifest = json.loads(
                (derived_profile / "profile.json").read_text(encoding="utf-8")
            )
            self.assertEqual(derived_manifest["selection_mode"], "derive-new")
            self.assertEqual(derived_manifest["reference_branch"], "sdk-fixture-1.0")

            refreshed = refresh_sdk_inventory(work)
            self.assertEqual(refreshed["status"], "pending")
            self.assertIn("sdk-fixture-1.0", refreshed["evaluations"])
            self.assertIsNone(refreshed["decision"])

            record_sdk_evaluation(
                work,
                "sdk-fixture-1.0",
                "partial",
                "reusable_with_extension",
                ["docs/fixture-sdk.md"],
                target_engine="fixture",
                target_version="1.0",
            )
            same_identity = record_sdk_selection(
                work,
                "extend",
                "sdk-fixture-1.0",
                target_engine="fixture",
                target_version="1.0",
            )
            self.assertEqual(same_identity["mode"], "extend")
            self.assertEqual(same_identity["target"]["branch"], "sdk-fixture-1.0")

    def test_new_sdk_promotion_requires_private_new_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            with self.assertRaises(Exception):
                prepare_sdk_profile(work, "fixture-engine", "1.0", user_confirmed_success=True)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work)
            with self.assertRaises(Exception):
                prepare_sdk_profile(
                    work, "fixture-engine", "2.0", user_confirmed_success=True
                )
            profile = prepare_sdk_profile(
                work, "fixture-engine", "1.0", user_confirmed_success=True
            )
            manifest = json.loads((profile / "profile.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["selection_mode"], "private-new")
            self.assertIsNone(manifest["reference_branch"])

    def test_publication_rejects_profile_with_changed_target_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            completed = subprocess.run(
                ["git", "init", "-b", "main"],
                cwd=sdk,
                text=True,
                capture_output=True,
                shell=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            initialize_workspace(work, sdk, git_choice="enabled")
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work)
            profile = prepare_sdk_profile(
                work, "fixture-engine", "1.0", user_confirmed_success=True
            )
            profile_path = profile / "profile.json"
            manifest = json.loads(profile_path.read_text(encoding="utf-8"))
            manifest["profile"] = "sdk-fixture-engine-2.0"
            profile_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            update_repository_policy(work, publish_approved=True)
            with self.assertRaises(Exception):
                publish_sdk_profile(work, sdk, profile)

    def test_sdk_promotion_commit_cannot_modify_main_owned_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            sdk.mkdir()

            def git(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["git", *args],
                    cwd=sdk,
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    shell=False,
                    check=True,
                )

            git("init", "-b", "main")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "commit.gpgsign", "false")
            (sdk / "core.txt").write_text("core\n", encoding="utf-8")
            git("add", "core.txt")
            git("commit", "-m", "Add core")
            git("switch", "-c", "sdk-fixture-1.0")
            engine_file = sdk / "profiles" / "sdk-fixture-1.0" / "tool.py"
            engine_file.parent.mkdir(parents=True)
            engine_file.write_text("# fixture\n", encoding="utf-8")
            git("add", "profiles")
            git("commit", "-m", "Add fixture SDK")

            valid = verify_sdk_promotion_commit(sdk, "sdk-fixture-1.0", "HEAD")
            self.assertEqual(valid["status"], "ready")
            self.assertEqual(valid["main_owned_paths"], [])

            (sdk / "core.txt").write_text("changed by SDK\n", encoding="utf-8")
            git("add", "core.txt")
            git("commit", "-m", "Mix core into promotion")
            with self.assertRaisesRegex(ConfigurationError, "CORE_PATH"):
                verify_sdk_promotion_commit(sdk, "sdk-fixture-1.0", "HEAD")


    def test_pack_rejects_file_not_bound_to_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            bound = work / "translations" / "bound.json"
            other = work / "translations" / "other.json"
            bound.parent.mkdir(parents=True)
            bound.write_text("{}\n", encoding="utf-8")
            other.write_text("{}\n", encoding="utf-8")
            body = bound.read_bytes()
            state_root = work / ".game-l10n"
            state_root.mkdir()
            (state_root / "completion-attestation.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.completion-attestation.v3",
                        "target_completion": True,
                        "static_completion": True,
                        "target_language": default_language_completion(),
                        "result_artifact": {
                            "path": str(bound.resolve()),
                            "sha256": hashlib.sha256(body).hexdigest(),
                            "size": len(body),
                        }
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(Exception, "not the result artifact"):
                run_cached_tool(
                    stage="pack",
                    command=["python", "tools/pack.py", "{input}", "{output}"],
                    input_path=other,
                    output_path=work / "build" / "patch.bin",
                    work_dir=work,
                )

    def test_engine_sdk_can_bind_a_verified_pack_to_completed_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            result = work / "translations" / "result.json"
            package = work / "build" / "patch.zip"
            result.parent.mkdir(parents=True)
            package.parent.mkdir(parents=True)
            result.write_text("{}\n", encoding="utf-8")
            package.write_bytes(b"verified-package")
            result_body = result.read_bytes()
            state_root = work / ".game-l10n"
            state_root.mkdir()
            (state_root / "completion-attestation.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.completion-attestation.v3",
                        "target_completion": True,
                        "static_completion": True,
                        "target_language": default_language_completion(),
                        "result_artifact": {
                            "path": str(result.resolve()),
                            "sha256": hashlib.sha256(result_body).hexdigest(),
                            "size": len(result_body),
                        },
                    }
                ),
                encoding="utf-8",
            )

            recorded = record_verified_pack_artifact(
                input_path=result,
                output_path=package,
                work_dir=work,
                verifier_fingerprint="synthetic-engine-verifier-v1",
            )
            cached = cached_tool_state(work, "pack")
            cached_without_configured_tool = cached_tool_state(work, "pack", command=[])

        self.assertEqual(recorded["status"], "verified")
        self.assertEqual(cached["status"], "valid")
        self.assertEqual(cached_without_configured_tool["status"], "valid")

    def test_verified_pack_rejects_result_aliases_and_containing_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            result = work / "result.json"
            result.write_bytes(b"{}\n")
            alias = work / "alias.json"
            os.link(result, alias)
            write_bound_completion(work, result)
            for output in (result, alias, work):
                with self.subTest(output=output), self.assertRaises(ToolExecutionError):
                    record_verified_pack_artifact(
                        input_path=result,
                        output_path=output,
                        work_dir=work,
                        verifier_fingerprint="synthetic-verifier-v1",
                    )
            self.assertFalse((work / ".game-l10n" / "tool-state.json").exists())

    def test_pack_rejects_malformed_completion_and_missing_bound_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            result = work / "result.json"
            result.write_bytes(b"{}\n")
            completion_path = write_bound_completion(work, result)
            valid_completion = completion_path.read_bytes()
            for completion_body in (b"[]", b"null", b"\xff"):
                completion_path.write_bytes(completion_body)
                with self.subTest(completion_body=completion_body), patch("game_l10n.tooling.subprocess.run") as run:
                    with self.assertRaises(ToolExecutionError):
                        run_cached_tool(
                            stage="pack",
                            command=["python", "unused.py", "{input}", "{output}"],
                            input_path=result,
                            output_path=work / "patch.bin",
                            work_dir=work,
                        )
                    run.assert_not_called()
            completion_path.write_bytes(valid_completion)
            result.unlink()
            package = work / "patch.bin"
            package.write_bytes(b"fixture")
            with self.assertRaises(ToolExecutionError):
                record_verified_pack_artifact(
                    input_path=result,
                    output_path=package,
                    work_dir=work,
                    verifier_fingerprint="synthetic-verifier-v1",
                )

    def test_pack_rejects_attestation_changes_during_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            result = work / "result.json"
            result.write_bytes(b"{}\n")
            completion_path = write_bound_completion(work, result)
            tool = work / "pack-tool.py"
            tool.write_text(
                "import pathlib, shutil, sys\n"
                "shutil.copyfile(sys.argv[1], sys.argv[2])\n"
                "pathlib.Path(sys.argv[3]).write_text('[]', encoding='utf-8')\n"
                "sys.stderr.write('PRIVATE_COMPLETION_CHANGE_EVIDENCE')\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ToolExecutionError, "attestation changed while packing"):
                run_cached_tool(
                    stage="pack",
                    command=["python", str(tool), "{input}", "{output}", str(completion_path)],
                    input_path=result,
                    output_path=work / "patch.bin",
                    work_dir=work,
                )
            self.assertFalse((work / ".game-l10n" / "tool-state.json").exists())
            evidence = json.loads(
                (work / ".game-l10n" / "tool-logs" / "pack-latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(evidence["returncode"], 0)
            self.assertEqual(evidence["stderr"], "PRIVATE_COMPLETION_CHANGE_EVIDENCE")

    def test_tool_detects_input_mutation_with_restored_timestamp_and_preserves_failure_evidence(self) -> None:
        for returncode in (0, 7):
            with self.subTest(returncode=returncode), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                source = work / "source.bin"
                source.write_bytes(b"original")
                tool = work / "mutating-tool.py"
                tool.write_text(
                    "import os, pathlib, sys\n"
                    "source = pathlib.Path(sys.argv[1])\n"
                    "stat = source.stat()\n"
                    "source.write_bytes(b'modified')\n"
                    "os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))\n"
                    "sys.stderr.write('PRIVATE_MUTATION_EVIDENCE')\n"
                    f"raise SystemExit({returncode})\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ToolExecutionError, "modified its declared read-only input") as captured:
                    run_cached_tool(
                        stage="unpack",
                        command=["python", str(tool), "{input}", "{output}"],
                        input_path=source,
                        output_path=work / "output.bin",
                        work_dir=work,
                    )
                self.assertFalse((work / ".game-l10n" / "tool-state.json").exists())
                evidence = json.loads(
                    (work / ".game-l10n" / "tool-logs" / "unpack-latest.json").read_text(encoding="utf-8")
                )
                self.assertEqual(evidence["returncode"], returncode)
                self.assertEqual(evidence["stderr"], "PRIVATE_MUTATION_EVIDENCE")
                self.assertNotIn("PRIVATE_MUTATION_EVIDENCE", str(captured.exception))

    def test_tool_failure_keeps_arbitrary_stderr_in_private_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"original")
            tool = work / "failing-tool.py"
            tool.write_text(
                "import sys\n"
                "sys.stderr.write('PRIVATE_SOURCE_VALUE')\n"
                "raise SystemExit(7)\n",
                encoding="utf-8",
            )
            with self.assertRaises(ToolExecutionError) as captured:
                run_cached_tool(
                    stage="unpack",
                    command=["python", str(tool), "{input}", "{output}"],
                    input_path=source,
                    output_path=work / "output.bin",
                    work_dir=work,
                )
            private_log = json.loads(
                (work / ".game-l10n" / "tool-logs" / "unpack-latest.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertNotIn("PRIVATE_SOURCE_VALUE", str(captured.exception))
        self.assertEqual(private_log["stderr"], "PRIVATE_SOURCE_VALUE")

    def test_tool_failure_keeps_non_utf8_output_in_private_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "source.bin"
            source.write_bytes(b"fixture")
            tool = work / "failing-tool.py"
            tool.write_text(
                "import sys\n"
                "sys.stderr.buffer.write(b'PRIVATE_FAILURE_\\xff')\n"
                "raise SystemExit(7)\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ToolExecutionError, "E_TOOL_EXECUTION_FAILED") as captured:
                run_cached_tool(
                    stage="unpack",
                    command=["python", str(tool), "{input}", "{output}"],
                    input_path=source,
                    output_path=work / "output.bin",
                    work_dir=work,
                )
            evidence = json.loads(
                (work / ".game-l10n" / "tool-logs" / "unpack-latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(evidence["stderr"], "PRIVATE_FAILURE_\ufffd")
            self.assertNotIn("PRIVATE_FAILURE_", str(captured.exception))

    def test_publish_approval_requires_initial_git_choice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            with self.assertRaises(Exception):
                update_repository_policy(work, publish_approved=True)

    def test_publication_state_exists_only_after_explicit_policy_update(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="enabled")
            self.assertNotIn("publish_approved", load_config(work)["repository"])
            update_repository_policy(work, publish_approved=True)
            self.assertTrue(load_config(work)["repository"]["publish_approved"])

    def test_ordinary_status_does_not_surface_inactive_publication_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="enabled")
            update_repository_policy(work, publish_approved=False)
            establish_control_plane_entry(work)
            output = StringIO()
            with redirect_stdout(output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())
            self.assertEqual(status["repository"], {"initial_choice": "enabled"})
            self.assertEqual(status["control_plane"]["status"], "ready")

    def test_status_returns_one_immediate_action_and_its_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game])

            first_output = StringIO()
            with redirect_stdout(first_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            first = json.loads(first_output.getvalue())

            establish_control_plane_entry(work)
            second_output = StringIO()
            with redirect_stdout(second_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            second = json.loads(second_output.getvalue())

        self.assertEqual(first["next_actions"], ["establish_text_free_control_plane"])
        self.assertEqual(first["contract_base"], str(sdk.resolve()))
        self.assertEqual(
            first["required_contracts"],
            [
                "docs/control-plane-contract.md",
                "docs/provider-protocol.md",
                "docs/execution-budget.md",
            ],
        )
        self.assertEqual(first["contract_set"]["schema"], "parr0t.contract-set.v1")
        self.assertEqual(len(first["contract_set"]["digest"]), 64)
        self.assertEqual(first["contract_set"]["control_generation"], 1)
        self.assertEqual(
            first["contract_set"]["reload_policy"],
            "digest_change_or_new_control_generation_only",
        )
        self.assertEqual(
            second["next_actions"],
            ["record_target_identity_evaluate_and_select_sdk"],
        )
        self.assertEqual(
            second["required_contracts"],
            ["docs/sdk-selection.md", "docs/sdk-branch-contract.md"],
        )
        self.assertEqual(second["data_plane_task"]["worker_role"], "source_probe")
        self.assertEqual(second["data_plane_task"]["stage"], "discovery")
        self.assertEqual(
            second["data_plane_task"]["dispatch"], "fresh_isolated_relay_only"
        )

    def test_status_requires_sdk_activation_after_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            output = StringIO()
            with redirect_stdout(output):
                exit_code = cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())

        self.assertEqual(exit_code, 0)
        self.assertEqual(status["sdk_activation"], {"status": "required"})
        self.assertEqual(
            status["next_actions"], ["activate_selected_sdk_implementation"]
        )
        self.assertEqual(
            status["required_contracts"],
            ["docs/sdk-selection.md", "docs/sdk-branch-contract.md"],
        )

    def test_preserved_request_does_not_skip_initial_inventory_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk, game, work = (root / name for name in ("sdk", "game", "work"))
            game.mkdir()
            for relative, content in {
                "pyproject.toml": "[project]\nname='synthetic-sdk'\n",
                "docs/fixture-sdk.md": "Synthetic format contract.\n",
                "src/game_l10n/__init__.py": "",
                "src/game_l10n/adapter.py": "SYNTHETIC_FORMAT = 1\n",
            }.items():
                path = sdk / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            refresh_sdk_inventory(
                work, runtime_root=sdk,
                portable_branch="sdk-fixture-1.0", portable_commit="a" * 40,
            )
            record_sdk_evaluation(
                work, "sdk-fixture-1.0", "compatible", "public_contract_match",
                ["docs/fixture-sdk.md"], target_engine="fixture", target_version="1.0",
            )
            record_sdk_selection(
                work, "reuse", "sdk-fixture-1.0",
                target_engine="fixture", target_version="1.0",
            )
            record_sdk_activation(work, runtime_root=sdk)
            request = work / "inputs/user-request.txt"
            request.write_text("Produce the requested synthetic patch.", encoding="utf-8")
            original = request.read_bytes()
            record_user_request(work, request, user_requested=True, text_free_confirmed=True)

            actions = []
            for filename in (None, "primary-inventory.json", "independent-inventory.json"):
                if filename is not None:
                    (work / "inputs" / filename).write_text("{}", encoding="utf-8")
                with redirect_stdout(output := StringIO()):
                    self.assertEqual(cmd_status(SimpleNamespace(workspace=str(work))), 0)
                actions.append(json.loads(output.getvalue())["next_actions"])

            self.assertEqual(actions, [
                ["unpack_and_extract_ordered_script"],
                ["extract_independent_source_inventory"],
                ["verify_independent_source_inventory"],
            ])
            self.assertEqual(request.read_bytes(), original)

    def test_status_holds_deficient_sdk_before_either_inventory_but_preserves_existing_pair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work)

            primary_output = StringIO()
            with redirect_stdout(primary_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            primary_status = json.loads(primary_output.getvalue())

            inputs = work / "inputs"
            (inputs / "primary-inventory.json").write_text("{}", encoding="utf-8")
            independent_output = StringIO()
            with redirect_stdout(independent_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            independent_status = json.loads(independent_output.getvalue())

            (inputs / "independent-inventory.json").write_text("{}", encoding="utf-8")
            verify_output = StringIO()
            with redirect_stdout(verify_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            verify_status = json.loads(verify_output.getvalue())

            def inventory_payload(method: str, rows: list[dict]) -> dict:
                return {
                    "schema": "parr0t.source-inventory.v1",
                    "method": method,
                    "implementation_fingerprint": f"{method}-implementation",
                    "coverage": {"declared_complete": True, "exclusions": []},
                    "segments": rows,
                }

            primary_rows = [
                {"id": "first", "source": "SOURCE_ONE"},
                {"id": "second", "source": "SOURCE_TWO"},
            ]
            (inputs / "primary-inventory.json").write_text(
                json.dumps(inventory_payload("primary", primary_rows)), encoding="utf-8"
            )
            (inputs / "independent-inventory.json").write_text(
                json.dumps(inventory_payload("independent", primary_rows[:1])),
                encoding="utf-8",
            )
            save_inventory_attestation(
                work,
                inputs / "primary-inventory.json",
                inputs / "independent-inventory.json",
            )
            gap_output = StringIO()
            with redirect_stdout(gap_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            gap_status = json.loads(gap_output.getvalue())

            independent_namespace_rows = [
                {"id": "secondary-first", "source": "SOURCE_ONE"},
                {"id": "secondary-second", "source": "SOURCE_TWO"},
            ]
            (inputs / "independent-inventory.json").write_text(
                json.dumps(
                    inventory_payload("independent", independent_namespace_rows)
                ),
                encoding="utf-8",
            )
            save_inventory_attestation(
                work,
                inputs / "primary-inventory.json",
                inputs / "independent-inventory.json",
            )
            namespace_output = StringIO()
            with redirect_stdout(namespace_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            namespace_status = json.loads(namespace_output.getvalue())

        self.assertEqual(primary_status["sdk_activation"]["status"], "active")
        self.assertEqual(primary_status["next_actions"], ["prepare_and_validate_extractors"])
        self.assertEqual(primary_status["data_plane_task"]["worker_role"], "source_probe")
        self.assertEqual(primary_status["data_plane_task"]["purpose"], "extractor_preparation")
        self.assertFalse(primary_status["extractor_preparation"]["dispatch_allowed"])
        self.assertEqual(
            primary_status["data_plane_task"]["relay_schema"],
            "parr0t.data-plane-relay.v4",
        )
        self.assertEqual(
            primary_status["data_plane_task"]["parent_response"],
            "receipt_path_only",
        )
        self.assertTrue(
            primary_status["data_plane_task"]["seal_command"].endswith(
                "--worker-ended"
            )
        )
        self.assertEqual(independent_status["next_actions"], ["prepare_and_validate_extractors"])
        self.assertEqual(independent_status["data_plane_task"]["worker_role"], "source_probe")
        self.assertEqual(independent_status["data_plane_task"]["purpose"], "extractor_preparation")
        self.assertFalse(independent_status["extractor_preparation"]["dispatch_allowed"])
        self.assertEqual(
            verify_status["next_actions"], ["verify_independent_source_inventory"]
        )
        self.assertIsNone(verify_status["data_plane_task"])
        self.assertEqual(gap_status["next_actions"], ["resolve_source_inventory_gaps"])
        self.assertEqual(
            gap_status["data_plane_task"]["worker_role"], "inventory_reconciler"
        )
        self.assertTrue(gap_status["inventory_gate"]["continuation_required"])
        self.assertFalse(gap_status["inventory_gate"]["reconciliation"]["terminal"])
        self.assertEqual(
            namespace_status["next_actions"],
            ["reconcile_inventory_identity_namespace"],
        )
        self.assertEqual(
            namespace_status["inventory_gate"]["identity_gate"]["status"],
            "namespace_mismatch",
        )

    def test_status_requires_preparation_before_retrying_a_deficient_sdk_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work, runtime_root=work / "tools")
            inputs = work / "inputs"
            (inputs / "primary-inventory.json").write_text("{}", encoding="utf-8")
            (inputs / "independent-inventory.json").write_text("{}", encoding="utf-8")
            receipt = work / ".game-l10n" / "data-plane" / "independent_inventory" / "receipt.json"
            receipt.parent.mkdir(parents=True)
            receipt.write_text(
                json.dumps(
                    {
                        "schema": "parr0t.data-plane-receipt.v1",
                        "task_id": "fixture-task",
                        "worker_role": "independent_inventory",
                        "stage": "inventory",
                        "status": "error",
                        "counts": {"total": 1, "error": 1},
                        "issue_codes": ["task_incomplete"],
                        "artifact_paths": ["inputs/independent-inventory.json"],
                        "queue_transitions": [],
                        "control_generation": 1,
                    }
                ),
                encoding="utf-8",
            )
            output = StringIO()
            with redirect_stdout(output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())

            receipt_payload = json.loads(receipt.read_text(encoding="utf-8"))
            receipt_payload["issue_codes"] = ["sdk_identity_mismatch"]
            receipt.write_text(json.dumps(receipt_payload), encoding="utf-8")
            mismatch_output = StringIO()
            with redirect_stdout(mismatch_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            mismatch_status = json.loads(mismatch_output.getvalue())

        self.assertEqual(status["next_actions"], ["prepare_and_validate_extractors"])
        self.assertEqual(status["data_plane_task"]["worker_role"], "source_probe")
        self.assertEqual(status["data_plane_task"]["purpose"], "extractor_preparation")
        self.assertFalse(status["extractor_preparation"]["dispatch_allowed"])
        self.assertEqual(
            mismatch_status["next_actions"],
            ["record_target_identity_evaluate_and_select_sdk"],
        )
        self.assertEqual(mismatch_status["data_plane_task"]["worker_role"], "source_probe")

    def test_status_exposes_a_native_context_relay_after_inventory_verification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work)
            write_verified_inventory(work)
            output = StringIO()
            with redirect_stdout(output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())
            context = work / "context" / "context-pack.json"
            context.parent.mkdir(exist_ok=True)
            context.write_text("{}", encoding="utf-8")
            import hashlib
            checkpoint = {
                "schema": "parr0t.context-state.v2", "status": "success",
                "source_inventory_fingerprint": "previous-inventory",
                "output_sha256": hashlib.sha256(context.read_bytes()).hexdigest(),
                "output_size": context.stat().st_size,
                "attestation": {"segment_count": 1},
                "execution": {"status": "success", "total_parts": 1, "completed_parts": 1,
                              "parts": [{"status": "success"}]},
            }
            state_path = work / ".game-l10n" / "context-state.json"
            state_path.write_text(json.dumps(checkpoint), encoding="utf-8")
            mismatch_output = StringIO()
            with redirect_stdout(mismatch_output):
                mismatch_code = cmd_status(SimpleNamespace(workspace=str(work)))
            mismatch = json.loads(mismatch_output.getvalue())
            self.assertEqual(mismatch_code, 0)
            self.assertEqual(mismatch["next_actions"], ["reconcile_context_inventory_scope"])
            self.assertIn("CONTEXT_INVENTORY_SCOPE_MISMATCH", mismatch["state_issue_codes"])
            self.assertFalse(mismatch["context_checkpoint"]["dispatch_allowed"])
            self.assertEqual(mismatch["context_checkpoint"]["completed_parts"], 1)
            self.assertFalse(mismatch["data_plane_task"]["dispatch_allowed"])
            self.assertTrue(mismatch["data_plane_task"]["reconciliation_required"])
            self.assertEqual(mismatch["data_plane_task"]["prepare_command"],
                             "game-l10n prepare-data-plane-task --workspace <workspace> --worker-role context_analyzer --context-reconcile-only")
            self.assertEqual(json.loads(state_path.read_bytes()), checkpoint)
            partial = {**checkpoint, "status": "user_accepted_partial",
                       "execution": {**checkpoint["execution"], "status": "user_accepted_partial", "total_parts": 2},
                       "user_context_skip": {"authority": "user_requested", "skipped_binding_ids": ["unfinished"]}}
            state_path.write_text(json.dumps(partial), encoding="utf-8")
            partial_output = StringIO()
            with redirect_stdout(partial_output):
                cmd_status(SimpleNamespace(workspace=str(work)))
            self.assertEqual(json.loads(partial_output.getvalue())["context_checkpoint"]["status"],
                             "partial_other_inventory_scope")
            for changes in (
                {"output_sha256": "stale-output"},
                {"execution": {**checkpoint["execution"], "completed_parts": 0}},
                {"schema": "parr0t.context-state.unknown"},
            ):
                with self.subTest(stale=list(changes)):
                    state_path.write_text(json.dumps({**checkpoint, **changes}), encoding="utf-8")
                    stale_output = StringIO()
                    with redirect_stdout(stale_output):
                        cmd_status(SimpleNamespace(workspace=str(work)))
                    stale = json.loads(stale_output.getvalue())
                    self.assertIsNone(stale["context_checkpoint"])
                    self.assertEqual(stale["next_actions"], ["analyze_complete_script_context"])

        self.assertEqual(
            status["next_actions"], ["analyze_complete_script_context"]
        )
        self.assertEqual(status["data_plane_task"]["worker_role"], "context_analyzer")
        self.assertEqual(status["data_plane_task"]["stage"], "context")
        self.assertEqual(
            status["data_plane_task"]["dispatch"],
            "fresh_isolated_context_wave_relay",
        )
        self.assertEqual(
            status["data_plane_task"]["parallelism"],
            "core_bound_disjoint_chunks_up_to_configured_ceiling",
        )
        self.assertEqual(
            status["data_plane_task"]["merge_policy"],
            "single_fresh_finalizer_source_order",
        )
        self.assertEqual(
            status["data_plane_task"]["execution_accounting"],
            "core_recorded_slot_and_finalizer_lifecycle",
        )
        self.assertEqual(
            status["data_plane_task"]["implicit_timeout_policy"],
            "forbidden",
        )
        self.assertFalse(status["data_plane_task"]["job_terminal"])
        self.assertEqual(
            status["data_plane_task"]["failure_action"],
            "seal_then_follow_status",
        )
        self.assertEqual(
            status["data_plane_task"]["unchanged_progress_limit_scope"],
            "native_pass_wave_only",
        )

    def test_reconciler_bound_argv_verifies_pair_without_guessing_core_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk, game, work = root / "sdk", root / "game", root / "workspace with spaces"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(work, "private-new", target_engine="fixture-engine", target_version="1.0")
            activation = activate_workspace_adapter(work)
            primary, before = write_verified_inventory(work)
            prepared = prepare_data_plane_task(
                work, work / ".game-l10n/data-plane/inventory_reconciler",
                worker_role="inventory_reconciler", config=load_config(work), sdk_activation=activation,
            )
            relay = json.loads((work / prepared["relay_path"]).read_bytes())
            task = json.loads((work / relay["task_path"]).read_bytes())
            execution = task["worker_execution"]
            paths = {"<primary-path>": str(primary), "<independent-path>": before["independent_path"]}
            argv = [paths.get(arg, arg) for arg in execution["command_argv"]["verify-inventory"]]
            result = subprocess.run(argv, cwd=work, capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            verified = json.loads(result.stdout)
            self.assertTrue(verified["static_complete"])
            self.assertEqual(verified["reconciliation"]["generation"], before["reconciliation"]["generation"] + 1)
            self.assertEqual(verified["primary_identity_binding"], before["primary_identity_binding"])

    def test_prompt_reconciler_binds_activated_runner_only_on_request(self) -> None:
        from game_l10n.native_runtime import configure_native_runtime
        from game_l10n.omp_isolation import ISOLATION_ENV

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
            os.environ.pop(ISOLATION_ENV, None)
            root = Path(directory)
            sdk, game, work = root / "sdk", root / "game", root / "work with spaces"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(work, "private-new", target_engine="fixture-engine", target_version="1.0")
            runner = work / "tools" / "reconcile_inventory_worker.py"
            runner.write_text("print('synthetic activated runner')\n", encoding="utf-8")
            activation = activate_workspace_adapter(work)
            write_verified_inventory(work)
            configure_native_runtime(work, "omp", {}, omp_isolation="prompt")
            output = work / ".game-l10n" / "data-plane" / "inventory_reconciler"
            inputs = {"worker_role": "inventory_reconciler", "config": load_config(work), "sdk_activation": activation}
            prepared = prepare_data_plane_task(work, output, **inputs, deterministic_inventory_worker=True)
            relay = json.loads((work / prepared["relay_path"]).read_bytes())
            task = json.loads((work / relay["task_path"]).read_bytes())
            command = task["worker_execution"]["deterministic_worker"]
            self.assertEqual(command["script_sha256"], hashlib.sha256(runner.read_bytes()).hexdigest())
            self.assertEqual(Path(command["argv"][3]), runner.resolve())
            with self.assertRaisesRegex(ConfigurationError, "cannot change the bound worker execution"):
                prepare_data_plane_task(work, output, **inputs)

    def test_legacy_active_control_storage_routes_to_isolated_inventory_repair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk, game, work = root / "sdk", root / "game", root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work, "private-new", target_engine="fixture-engine", target_version="1.0",
            )
            activation = activate_workspace_adapter(work)
            primary, state = write_verified_inventory(work)
            independent = Path(state["independent_path"])
            source = "SYNTHETIC_CONTROL_TOKEN"
            for path in (primary, independent):
                inventory = json.loads(path.read_text(encoding="utf-8"))
                inventory["segments"][0].update(source=source, metadata={
                    "storage_role": "lookup_key",
                    "display_projection_required": True,
                    "display_binding_id": "fixture-render",
                    "display_scope_evidence": {
                        "kind": "positive_display_binding",
                        "evidence_fingerprint": "a" * 64,
                        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                    },
                })
                inventory["coverage"]["display_scope"] = {
                    "schema": "parr0t.display-scope.v1", "raw_occurrence_count": 1,
                    "display_candidate_count": 1, "control_only_count": 0,
                    "unclassified_count": 0, "evidence_fingerprint": "b" * 64,
                }
                path.write_text(json.dumps(inventory), encoding="utf-8")
            # Simulate an older validator accepting control storage with a projection flag.
            with patch("game_l10n.coverage._validate_active_display_scope"):
                legacy = save_inventory_attestation(work, primary, independent)
            self.assertTrue(legacy["static_complete"])
            legacy.pop("display_scope_validation_version")
            state_path = work / ".game-l10n/inventory-attestation.json"
            state_path.write_text(json.dumps(legacy), encoding="utf-8")
            identity_path = work / ".game-l10n/inventory-primary-identity.json"
            preserved = {path: path.read_bytes() for path in (primary, independent, state_path, identity_path)}

            with redirect_stdout(output := StringIO()):
                self.assertEqual(cmd_status(SimpleNamespace(workspace=str(work))), 0)
            status = json.loads(output.getvalue())
            self.assertNotIn(source, output.getvalue())
            self.assertEqual(status["next_actions"], ["resolve_source_inventory_gaps"])
            self.assertEqual(status["inventory_gate"]["status"], "incomplete")
            self.assertFalse(status["inventory_gate"]["assurance_complete"])
            code = "INVENTORY_ACTIVE_CONTROL_STORAGE"
            self.assertEqual(status["inventory_gate"]["issue_codes"], [code])
            role = status["data_plane_task"]["worker_role"]
            self.assertEqual(role, "inventory_reconciler")

            config = load_config(work)
            with self.assertRaisesRegex(ConfigurationError, code):
                prepare_data_plane_task(
                    work, work / "context-task", worker_role="context_analyzer",
                    config=config, sdk_activation=activation,
                )
            prepared = prepare_data_plane_task(
                work, work / ".game-l10n" / "data-plane" / role, worker_role=role,
                config=config, sdk_activation=activation,
            )
            relay = json.loads((work / prepared["relay_path"]).read_text(encoding="utf-8"))
            task = json.loads((work / relay["task_path"]).read_text(encoding="utf-8"))
            gate = task["inventory_gate"]
            self.assertEqual(gate["issue_codes"], [code])
            self.assertEqual(gate["primary_identity_binding"], legacy["primary_identity_binding"])
            self.assertNotIn("inventory_constraint_baseline", task)
            self.assertEqual({path: path.read_bytes() for path in preserved}, preserved)

    def test_status_exit_code_matches_the_immediate_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            missing_game = root / "missing-game"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, game_roots=[missing_game])
            establish_control_plane_entry(work)

            first_output = StringIO()
            with redirect_stdout(first_output):
                first_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            first = json.loads(first_output.getvalue())

            missing_game.mkdir()
            second_output = StringIO()
            with redirect_stdout(second_output):
                second_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            second = json.loads(second_output.getvalue())

        self.assertEqual(first_exit, 1)
        self.assertEqual(first["next_actions"], ["fix_missing_game_root"])
        self.assertEqual(first["required_contracts"], [])
        self.assertEqual(second_exit, 0)
        self.assertEqual(
            second["next_actions"], ["record_target_identity_evaluate_and_select_sdk"]
        )

    def test_status_reports_only_rotation_action_after_control_plane_leak(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            record_control_plane_leak(work, "semantic_judgment_performed")
            output = StringIO()
            with redirect_stdout(output):
                exit_code = cmd_status(SimpleNamespace(workspace=str(work)))
            status = json.loads(output.getvalue())

        self.assertEqual(exit_code, 1)
        self.assertEqual(status["control_plane"]["status"], "rotation_required")
        self.assertEqual(status["next_actions"], ["stop_current_control_plane"])
        self.assertEqual(
            status["required_contracts"], ["docs/control-plane-contract.md"]
        )

    def test_status_routes_every_post_context_stage_to_local_patch_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            # This stage-routing case owns its adapter, not the shared Core checkout.
            activate_workspace_adapter(work, runtime_root=work / "tools")
            primary, inventory_state = write_verified_inventory(work)
            state_root = work / ".game-l10n"
            inventory_fingerprint = inventory_state["primary_fingerprint"]
            context_path = work / "context" / "context-pack.json"
            context_body = b"{}\n"
            context_path.write_bytes(context_body)
            source_segments_digest = stable_hash(
                [asdict(item) for item in read_segments(primary)]
            )
            (state_root / "context-state.json").write_text(
                json.dumps(
                    {
                        "status": "success",
                        "source_segments_digest": source_segments_digest,
                        "source_inventory_fingerprint": inventory_fingerprint,
                        "output_sha256": hashlib.sha256(context_body).hexdigest(),
                        "output_size": len(context_body),
                        "execution": {
                            "status": "success",
                            "total_parts": 1,
                            "completed_parts": 1,
                            "parts": [{"status": "success"}],
                        },
                    }
                ),
                encoding="utf-8",
            )

            translated = work / "translations" / "full.json"
            translated.parent.mkdir(parents=True, exist_ok=True)
            translated.write_text("{}\n", encoding="utf-8")
            translated_body = translated.read_bytes()
            result_artifact = {
                "path": str(translated.resolve()),
                "sha256": hashlib.sha256(translated_body).hexdigest(),
                "size": len(translated_body),
            }

            translation_output = StringIO()
            with patch(
                "game_l10n.cli.read_segments",
                side_effect=AssertionError("status reparsed an inventory already bound by fingerprint"),
            ):
                with redirect_stdout(translation_output):
                    translation_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            translation_status = json.loads(translation_output.getvalue())

            (state_root / "completion-attestation.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.completion-attestation.v3",
                        "source_inventory": {
                            "fingerprint": inventory_fingerprint,
                            "status": "static_verified",
                            "static_complete": True,
                        },
                        "result_alignment": {"complete": True},
                        "target_scope": {"full_inventory": True},
                        "semantic_review": {
                            "complete": False,
                            "blocking_unresolved_count": 0,
                            "terminal_unresolved_count": 0,
                            "failed_count": 1,
                        },
                        "target_language": default_language_completion(),
                        "accounting_complete": False,
                        "semantic_completion": False,
                        "target_completion": False,
                        "static_completion": False,
                        "result_artifact": result_artifact,
                        "issue_codes": ["SEMANTIC_REVIEW_INCOMPLETE"],
                    }
                ),
                encoding="utf-8",
            )
            gap_output = StringIO()
            with redirect_stdout(gap_output):
                gap_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            gap_status = json.loads(gap_output.getvalue())

            (state_root / "completion-attestation.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.completion-attestation.v3",
                        "source_inventory": {
                            "fingerprint": inventory_fingerprint,
                            "status": "static_verified",
                            "static_complete": True,
                        },
                        "result_alignment": {"complete": True},
                        "target_scope": {"full_inventory": True},
                        "semantic_review": {
                            "complete": True,
                            "blocking_unresolved_count": 0,
                            "terminal_unresolved_count": 0,
                            "failed_count": 0,
                        },
                        "target_language": default_language_completion(),
                        "accounting_complete": True,
                        "semantic_completion": True,
                        "target_completion": True,
                        "static_completion": True,
                        "result_artifact": result_artifact,
                        "issue_codes": [],
                    }
                ),
                encoding="utf-8",
            )
            pack_output = StringIO()
            with redirect_stdout(pack_output):
                pack_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            pack_status = json.loads(pack_output.getvalue())

            patch_path = work / "build" / "patch.json"
            run_cached_tool(
                stage="pack",
                command=["python", "tools/pack.py", "{input}", "{output}"],
                input_path=translated,
                output_path=patch_path,
                work_dir=work,
            )
            ready_output = StringIO()
            with redirect_stdout(ready_output):
                ready_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            ready_status = json.loads(ready_output.getvalue())

            config_path = work / "game-l10n.json"
            original_config = json.loads(config_path.read_text(encoding="utf-8"))
            modified_config = json.loads(config_path.read_text(encoding="utf-8"))
            modified_config["tools"]["pack"].append("different-mode")
            config_path.write_text(json.dumps(modified_config), encoding="utf-8")
            changed_command_output = StringIO()
            with redirect_stdout(changed_command_output):
                changed_command_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            changed_command_status = json.loads(changed_command_output.getvalue())
            config_path.write_text(json.dumps(original_config), encoding="utf-8")

            patch_path.write_text("changed\n", encoding="utf-8")
            changed_output = StringIO()
            with redirect_stdout(changed_output):
                changed_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            changed_status = json.loads(changed_output.getvalue())

        self.assertEqual(translation_exit, 0)
        self.assertEqual(
            translation_status["next_actions"],
            ["run_primary_translation_review_pipeline"],
        )
        self.assertIn("docs/review-pipeline.md", translation_status["required_contracts"])
        self.assertEqual(gap_exit, 0)
        self.assertEqual(gap_status["next_actions"], ["resolve_translation_review_gaps"])
        self.assertEqual(pack_exit, 0)
        self.assertEqual(
            pack_status["next_actions"], ["validate_and_pack_recoverable_patch"]
        )
        self.assertEqual(ready_exit, 0)
        self.assertEqual(ready_status["next_actions"], ["local_patch_ready"])
        self.assertEqual(ready_status["local_artifact"]["status"], "valid")
        self.assertEqual(
            ready_status["local_artifact"]["artifact_path"], str(patch_path.resolve())
        )
        self.assertEqual(changed_command_exit, 0)
        self.assertEqual(
            changed_command_status["next_actions"], ["validate_and_pack_recoverable_patch"]
        )
        self.assertEqual(changed_command_status["state_issue_codes"], ["TOOL_COMMAND_CHANGED"])
        self.assertEqual(changed_exit, 0)
        self.assertEqual(
            changed_status["next_actions"], ["validate_and_pack_recoverable_patch"]
        )
        self.assertEqual(changed_status["state_issue_codes"], ["TOOL_OUTPUT_CHANGED"])

    def test_status_routes_invalid_and_stale_metadata_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            game = root / "game"
            work = root / "work"
            sdk.mkdir()
            game.mkdir()
            initialize_workspace(work, sdk, game_roots=[game], git_choice="disabled")
            establish_control_plane_entry(work)
            record_sdk_selection(
                work,
                "private-new",
                target_engine="fixture-engine",
                target_version="1.0",
            )
            activate_workspace_adapter(work, runtime_root=work / "tools")
            write_verified_inventory(work)
            state_root = work / ".game-l10n"
            inventory_path = state_root / "inventory-attestation.json"
            inventory_path.write_text("{", encoding="utf-8")

            invalid_output = StringIO()
            with redirect_stdout(invalid_output):
                invalid_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            invalid_status = json.loads(invalid_output.getvalue())

            write_verified_inventory(work)
            (state_root / "failure-queue.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.failure-queue.v2",
                        "inventory_fingerprint": "old-inventory",
                        "pending_count": 1,
                        "entries": [],
                    }
                ),
                encoding="utf-8",
            )
            stale_output = StringIO()
            with redirect_stdout(stale_output):
                stale_exit = cmd_status(SimpleNamespace(workspace=str(work)))
            stale_status = json.loads(stale_output.getvalue())

        self.assertEqual(invalid_exit, 1)
        self.assertEqual(invalid_status["next_actions"], ["repair_invalid_workspace_state"])
        self.assertEqual(
            invalid_status["state_issue_codes"], ["INVENTORY_ATTESTATION_UNREADABLE"]
        )
        self.assertEqual(stale_exit, 1)
        self.assertEqual(
            stale_status["next_actions"], ["reconcile_stale_failure_queue"]
        )
        self.assertEqual(stale_status["state_issue_codes"], ["FAILURE_QUEUE_STALE"])


class SemanticResultFixtureTests(unittest.TestCase):
    def test_unbound_fixture_demands_route_and_exact_model(self) -> None:
        from tests import semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.jsonl"
            rows = [{"target_id": "a", "status": "success", "text": "T"}]
            with self.assertRaisesRegex(ValueError, "explicit route"):
                semantic_result_rows(result, rows)
            with self.assertRaisesRegex(ValueError, "exact model"):
                semantic_result_rows(result, rows, route="native-selected")
            bound = semantic_result_rows(
                result, rows, route="native-selected", model="selected-exact-model"
            )

        self.assertNotIn("provider", rows[0])
        self.assertEqual(bound[0]["provider"], "native-selected")
        self.assertEqual(bound[0]["content_provenance"]["model"], "selected-exact-model")
        self.assertEqual(bound[0]["content_provenance"]["route"], "native-selected")

    def test_runtime_binding_supplies_only_its_actual_exact_model(self) -> None:
        from game_l10n.native_runtime import configure_native_runtime
        from tests import semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configure_native_runtime(root, "codex", {"native-selected": "selected-exact-model"})
            rows = [{
                "target_id": "a", "status": "success", "text": "T",
                "provider": "native-selected",
            }]
            bound = semantic_result_rows(root / "results" / "result.jsonl", rows)
            with self.assertRaisesRegex(ValueError, "exact model"):
                semantic_result_rows(
                    root / "results" / "result.jsonl",
                    [{**rows[0], "provider": "native-sol"}],
                )

        self.assertEqual(bound[0]["content_provenance"]["model"], "selected-exact-model")

    def test_configured_provider_supplies_model_not_provider_alias(self) -> None:
        from tests import semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, provider_preset="openai-deepseek")
            config_path = work / "game-l10n.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            next(
                provider for provider in config["providers"] if provider["name"] == "deepseek"
            )["model"] = "selected-provider-model"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            rows = [{
                "target_id": "a", "status": "success", "text": "T", "provider": "deepseek",
            }]
            bound = semantic_result_rows(work / "results" / "result.jsonl", rows)

        self.assertEqual(bound[0]["content_provenance"]["model"], "selected-provider-model")
        self.assertEqual(bound[0]["content_provenance"]["route"], "deepseek")

    def test_manifest_binding_is_used_without_repairing_wrong_result_provider(self) -> None:
        from game_l10n.models import Segment
        from game_l10n.native_pass import prepare_native_tasks
        from tests import semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            prepare_native_tasks(
                root, source, [Segment("a", "S")], root / "tasks",
                route_binding={
                    "provider": "native-selected", "model": "selected-exact-model", "attempt": 1,
                },
            )
            rows = [{
                "target_id": "a", "status": "success", "text": "T",
                "provider": "native-wrong-provider",
            }]
            bound = semantic_result_rows(root / "results" / "task-0001.jsonl", rows)

        self.assertEqual(bound[0]["provider"], "native-wrong-provider")
        self.assertEqual(bound[0]["content_provenance"]["route"], "native-selected")
        self.assertEqual(bound[0]["content_provenance"]["model"], "selected-exact-model")

    def test_control_errors_do_not_receive_fabricated_semantic_provenance(self) -> None:
        from tests import semantic_result_rows

        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.jsonl"
            rows = [{
                "target_id": "a", "status": "error", "text": "", "provider": "native-control",
            }]
            bound = semantic_result_rows(result, rows)
        self.assertEqual(bound, rows)
        self.assertNotIn("content_provenance", bound[0])


if __name__ == "__main__":
    unittest.main()
