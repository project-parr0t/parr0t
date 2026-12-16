"""Tests for SDK-level user-locked role policy and antigravity subagent enforcement."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.errors import ConfigurationError
from game_l10n.models import Segment
from game_l10n.native_broker import probe_native_host, run_native_broker
from game_l10n.native_host import NEON_OPENCODEX_PROTOCOL, configure_native_host, verified_host_probe
from game_l10n.native_pass import native_control_step, prepare_native_tasks
from game_l10n.native_runtime import RUNTIME_PATH, configure_native_runtime, launch_contract, native_runtime
from game_l10n.store import stable_hash
from game_l10n import user_role_policy
from game_l10n.user_role_policy import read_user_role_policy, save_user_role_policy, user_role_policy_path
from game_l10n.workspace import initialize_workspace


class UserRolePolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.controls = self.root / "user-controls"
        patcher = patch.object(user_role_policy, "_USER_CONTROLS_ROOT", self.controls)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.workspace = self.root / "workspace"
        self.sdk = self.root / "sdk"
        self.sdk.mkdir()
        with patch("game_l10n.workspace.inventory_sdk_branches", return_value={
            "source": "fixture", "fingerprint": "fixture", "candidates": [],
        }):
            initialize_workspace(self.workspace, self.sdk, git_choice="disabled")
        establish_control_plane_entry(self.workspace)
        configure_native_host(
            self.workspace,
            "neon",
            "http://127.0.0.1:10100/v1",
            protocol=NEON_OPENCODEX_PROTOCOL,
            max_workers=10,
        )

    def test_policy_persists_outside_workspace_and_blocks_locked_and_denied_models(self) -> None:
        saved = save_user_role_policy(
            self.workspace,
            locked_roles={
                "translation-fallback": "antigravity/neon-subagent",
                "review-fallback": "antigravity/neon-subagent",
            },
            denied_model_prefixes=["vllm/", "opencodex/vllm/"],
        )
        policy_file = user_role_policy_path(self.workspace)
        self.assertTrue(policy_file.is_file())
        self.assertFalse(policy_file.is_relative_to(self.workspace))
        self.assertEqual(saved, read_user_role_policy(self.workspace))

        configure_native_runtime(
            self.workspace,
            "neon",
            {},
            role_models={
                "translation-fallback": "antigravity/neon-subagent",
                "review-fallback": "antigravity/neon-subagent",
            },
            user_requested_models=True,
        )

        with self.assertRaisesRegex(ConfigurationError, "E_USER_ROLE_POLICY_MODEL_DENIED"):
            configure_native_runtime(
                self.workspace,
                "neon",
                {},
                role_models={"translation-fallback": "opencodex/vllm/fixture-model"},
                user_requested_models=True,
            )

        with self.assertRaisesRegex(ConfigurationError, "E_USER_ROLE_POLICY_LOCKED"):
            configure_native_runtime(
                self.workspace,
                "neon",
                {},
                role_models={"translation-fallback": "opencodex/gpt-6.1-sol:high"},
                user_requested_models=True,
            )

        with self.assertRaisesRegex(ConfigurationError, "E_USER_ROLE_POLICY_MODEL_DENIED"):
            configure_native_runtime(
                self.workspace,
                "neon",
                {},
                role_models={"translation": "vllm/fixture-other"},
                user_requested_models=True,
            )

    def test_runtime_enforcement_blocks_tampered_runtime_json(self) -> None:
        configure_native_runtime(
            self.workspace,
            "neon",
            {},
            role_models={"translation-fallback": "opencodex/gpt-6-luna:high"},
            user_requested_models=True,
        )
        save_user_role_policy(
            self.workspace,
            locked_roles={"translation-fallback": "antigravity/neon-subagent"},
            denied_model_prefixes=["vllm/", "opencodex/vllm/"],
        )
        rt = native_runtime(self.workspace, required=True)
        with self.assertRaisesRegex(ConfigurationError, "E_USER_ROLE_POLICY_LOCKED"):
            launch_contract(self.workspace, "native-translation-fallback", ["t1"])
        with self.assertRaisesRegex(ConfigurationError, "E_USER_ROLE_POLICY_LOCKED"):
            verified_host_probe(self.workspace, rt, "native-translation-fallback")
        with self.assertRaisesRegex(ValueError, "E_USER_ROLE_POLICY_LOCKED"):
            probe_native_host(self.workspace, "native-translation-fallback", live=True)

        # Also reject denied model if runtime was bound to vllm before locking
        save_user_role_policy(
            self.workspace,
            locked_roles={},
            denied_model_prefixes=["vllm/", "opencodex/vllm/"],
            replace=True,
        )
        rt["models"]["native-context-fallback"] = "opencodex/vllm/fixture"
        unsigned = {k: v for k, v in rt.items() if k != "fingerprint"}
        (self.workspace / RUNTIME_PATH).write_text(
            json.dumps({**unsigned, "fingerprint": stable_hash(unsigned)}), encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "E_USER_ROLE_POLICY_MODEL_DENIED"):
            probe_native_host(self.workspace, "native-context-fallback", live=True)

    def test_antigravity_subagent_probe_and_broker_handoff_without_opencodex(self) -> None:
        save_user_role_policy(
            self.workspace,
            locked_roles={"translation": "antigravity/neon-subagent"},
            denied_model_prefixes=["vllm/", "opencodex/vllm/"],
        )
        configure_native_runtime(
            self.workspace,
            "neon",
            {},
            role_models={"translation": "antigravity/neon-subagent"},
            user_requested_models=True,
        )
        rt = native_runtime(self.workspace, required=True)
        probe = verified_host_probe(self.workspace, rt, "native-translation")
        self.assertTrue(probe["ready"])
        self.assertEqual(probe["execution_mode"], "antigravity_subagent")

        live = probe_native_host(self.workspace, "native-translation", live=True)
        self.assertTrue(live["ready"])
        self.assertTrue(live["execution_verified"])
        self.assertEqual(live["execution_mode"], "antigravity_subagent")

        contract = launch_contract(self.workspace, "native-translation", ["task-1"])
        self.assertEqual(contract["model"], "antigravity/neon-subagent")

        source = self.workspace / "input.json"
        source.write_text(
            json.dumps([asdict(Segment(id="seg-1", source="Fixture source line"))], ensure_ascii=False),
            encoding="utf-8",
        )
        out_dir = self.workspace / "batches/subagent-pass"
        results_dir = self.workspace / "batches/subagent-results"
        prepare_native_tasks(
            self.workspace,
            source,
            [Segment(id="seg-1", source="Fixture source line")],
            out_dir,
            pass_kind="translation",
            route_binding={"provider": "native-translation", "model": "antigravity/neon-subagent", "attempt": 1},
        )
        step = native_control_step(
            self.workspace,
            out_dir / "manifest.json",
            results_dir,
            require_relay_receipt=True,
            require_runtime=True,
        )
        self.assertEqual(step["action"], "dispatch_isolated_wave_relay")
        with patch("game_l10n.neon_host.OpenCodexNativeHost.wave", side_effect=AssertionError("must not call OpenCodex")):
            broker_res = run_native_broker(
                self.workspace,
                self.workspace / step["relay"]["dispatch"],
                poll_seconds=0,
            )
        self.assertEqual(broker_res["status"], "subagent_dispatch_required")
        self.assertEqual(broker_res["execution_mode"], "antigravity_subagent")
        self.assertEqual(broker_res["model"], "antigravity/neon-subagent")

    def test_case_insensitive_prefix_denial_shared_preset_lock_and_route_retire(self) -> None:
        from game_l10n.user_role_policy import is_model_denied

        self.assertTrue(is_model_denied("OpenCodex/gpt-6-luna:high", ["gpt-6-luna"]))
        self.assertTrue(is_model_denied("vllm/local-model", ["opencodex/vllm/"]))

        save_user_role_policy(
            self.workspace,
            locked_roles={"translation": "antigravity/neon-subagent"},
            denied_model_prefixes=["opencodex/vllm/"],
        )
        cfg = json.loads((self.workspace / "game-l10n.json").read_text(encoding="utf-8"))
        cfg.setdefault("routing", {})["translators"] = ["native-luna"]
        (self.workspace / "game-l10n.json").write_text(json.dumps(cfg), encoding="utf-8")
        with self.assertRaisesRegex(ConfigurationError, "E_USER_ROLE_POLICY_LOCKED"):
            configure_native_runtime(
                self.workspace,
                "neon",
                {"native-luna": "opencodex/gpt-6-luna:high"},
            )

        # Retiring an obsolete denied route succeeds cleanly
        save_user_role_policy(self.workspace, locked_roles={}, denied_model_prefixes=[], replace=True)
        configure_native_runtime(
            self.workspace,
            "neon",
            {},
            role_models={"translation": "opencodex/gpt-6-luna:high", "translation-fallback": "opencodex/vllm/old"},
            user_requested_models=True,
        )
        cfg2 = json.loads((self.workspace / "game-l10n.json").read_text(encoding="utf-8"))
        cfg2["routing"]["translators"] = ["native-translation"]
        cfg2.get("model_policy", {}).get("native_roles", {}).pop("translation-fallback", None)
        (self.workspace / "game-l10n.json").write_text(json.dumps(cfg2), encoding="utf-8")
        save_user_role_policy(self.workspace, locked_roles={}, denied_model_prefixes=["vllm/"], replace=True)
        retired = configure_native_runtime(
            self.workspace,
            "neon",
            {},
            role_models={"translation": "opencodex/gpt-6-luna:high"},
            retired_routes=["native-translation-fallback"],
            user_requested_models=True,
        )
        self.assertNotIn("native-translation-fallback", retired["models"])
