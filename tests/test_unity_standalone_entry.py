import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from game_l10n.errors import ConfigurationError, ToolExecutionError
from game_l10n.language_policy import target_language_policy, language_policy_digest
from game_l10n.tooling import cached_tool_state
from game_l10n.unity.cli import cmd_discover, cmd_pack, cmd_verify
from game_l10n.workspace import CONFIG_TEMPLATE


class StandaloneEntryTests(unittest.TestCase):
    def test_help_works_without_modifying_core_cli(self):
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + environment.get("PYTHONPATH", "")
        result = subprocess.run([sys.executable, "-m", "game_l10n.unity", "--help"], env=environment, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout)

    def _init_minimal_workspace(self, root: Path, *, with_sdk_root: bool = False) -> Path:
        game_root = root.parent / (root.name + "-game")
        data_root = game_root / "FixturePlayer_Data"
        (data_root / "Managed").mkdir(parents=True)
        (data_root / "globalgamemanagers").write_bytes(b"2021.3.45f2")
        config = copy.deepcopy(CONFIG_TEMPLATE)
        config["project"]["source_language"] = "en"
        config["project"]["target_language"] = "ko"
        config["game_roots"] = [str(game_root)]
        if with_sdk_root:
            config["sdk_root"] = str(Path(__file__).resolve().parents[1])
        (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
        return game_root

    def _write_bound_completion(self, work: Path, result_path: Path) -> None:
        policy = target_language_policy(work)
        body = result_path.read_bytes()
        state_dir = work / ".game-l10n"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "completion-attestation.json").write_text(
            json.dumps(
                {
                    "schema": "parr0t.completion-attestation.v3",
                    "target_completion": True,
                    "static_completion": True,
                    "target_language": {
                        "enforced": True,
                        "binding": {
                            "target_language": policy["target_language"],
                            "policy_revision": policy["revision"],
                            "policy_digest": language_policy_digest(policy),
                        },
                        "complete": True,
                        "mismatch_count": 0,
                    },
                    "result_artifact": {
                        "path": str(result_path.resolve()),
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "size": len(body),
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_workspace_cli_enforces_activation_preparation_and_sdk_root_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ws"
            root.mkdir()
            game_root = self._init_minimal_workspace(root, with_sdk_root=False)
            args = argparse.Namespace(
                workspace=str(root),
                game_root=str(game_root),
                output="reports/discovery.json",
            )
            with self.assertRaisesRegex(ConfigurationError, "SDK selection|not active"):
                cmd_discover(args)

            with patch("game_l10n.unity.cli.require_sdk_activation", return_value={"status": "active"}):
                rc = cmd_discover(args)
            self.assertEqual(rc, 1)
            self.assertTrue((root / "reports" / "discovery.json").is_file())

            # Extraction/build/pack/verify commands enforce extractor preparation when required.
            config = json.loads((root / "game-l10n.json").read_text(encoding="utf-8"))
            config["sdk_selection"] = {"decision": {"mode": "extend", "branch": "sdk-unity-2021.3"}}
            (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            verify_args = argparse.Namespace(workspace=str(root), archive="missing.zip", manifest=None)
            with patch("game_l10n.unity.cli.require_sdk_activation", return_value={"status": "active"}):
                with self.assertRaisesRegex(ConfigurationError, "E_EXTRACTOR_PREPARATION_PENDING"):
                    cmd_verify(verify_args)

    def test_pack_cli_requires_input_binding_and_records_verified_pack_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ws"
            root.mkdir()
            self._init_minimal_workspace(root, with_sdk_root=False)
            (root / "build").mkdir()
            (root / "build" / "Fixture.Mod.dll").write_bytes(b"fixture-assembly")
            (root / "build" / "fixture-runtime.json").write_text("{}\n", encoding="utf-8")
            reviewed = root / "translations" / "reviewed.json"
            reviewed.parent.mkdir()
            reviewed.write_text('{"results": []}\n', encoding="utf-8")
            spec = root / "patch-spec.json"
            spec.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "package": {"id": "fixture.localization", "version": "1.0.0"},
                        "install": {"root": "Mods", "directory": "FixtureLocalization"},
                        "files": [
                            {"source": "build/Fixture.Mod.dll", "destination": "Fixture.Mod.dll", "role": "entry_assembly"},
                            {"source": "build/fixture-runtime.json", "destination": "fixture-runtime.json", "role": "localization_payload"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            pack_args = argparse.Namespace(
                workspace=str(root),
                spec=str(spec),
                output="output/fixture-patch.zip",
                reviewed=None,
            )
            with patch("game_l10n.unity.cli.require_sdk_activation", return_value={"status": "active"}):
                with self.assertRaisesRegex(ToolExecutionError, "completion attestation"):
                    cmd_pack(pack_args)

            self._write_bound_completion(root, reviewed)
            with patch("game_l10n.unity.cli.require_sdk_activation", return_value={"status": "active"}):
                rc = cmd_pack(pack_args)
            self.assertEqual(rc, 0)
            cached = cached_tool_state(root, "pack")
            self.assertEqual(cached["status"], "valid")
            self.assertEqual(cached["artifact_path"], str((root / "output" / "fixture-patch.zip").resolve()))
