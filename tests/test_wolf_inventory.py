from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.coverage import (
    completion_attestation,
    save_inventory_attestation,
    validate_inventory_display_scope,
    verify_inventory_pair,
)
from game_l10n.data_plane_task import prepare_data_plane_task
from game_l10n.errors import ConfigurationError, ToolExecutionError
from game_l10n.extractor_preparation import PURPOSE, check_extractor_preparation
from game_l10n.formats import write_results
from game_l10n.language_policy import language_binding
from game_l10n.models import Segment, TranslationResult
from game_l10n.provider_policy import CONTROL_OBSERVATION_POLICY
from game_l10n.wolf import cli
from game_l10n.wolf.batches import import_reviewed_results, prepare_batches
from game_l10n.wolf.inventory import require_wolf_patch_gate, write_inventory_pair
from game_l10n.workspace import record_sdk_activation

REPO_ROOT = Path(__file__).resolve().parents[1]


def _head_commit() -> str:
    return subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        text=True,
    ).strip()


def _install_ready_extractor_preparation(root: Path, config: dict, activation: dict) -> None:
    requirements = {
        "required_capabilities": ["ordered-strings", "unicode"],
        "required_formats": ["wolf-json-v1"],
        "source_metadata": {"engine": "wolf", "version": "pro", "format_signatures": ["wolf-json"]},
    }
    config["extractor_requirements"] = requirements
    (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")

    runner = root / "tools" / "prep_check.py"
    runner.parent.mkdir(parents=True, exist_ok=True)
    runner.write_text(
        "import argparse, json\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--preparation-request', required=True)\n"
        "p.add_argument('--preparation-result', required=True)\n"
        "a = p.parse_args()\n"
        "r = json.loads(Path(a.preparation_request).read_text(encoding='utf-8'))\n"
        "c = r['check']['cases'][0]\n"
        "Path(c['actual_path']).parent.mkdir(parents=True, exist_ok=True)\n"
        "Path(c['actual_path']).write_text(Path(c['expected_path']).read_text(encoding='utf-8'), encoding='utf-8')\n"
        "Path(a.preparation_result).write_text(json.dumps({'schema': 'parr0t.extractor-preparation-check.v1', 'request_id': r['request_id'], 'cases': r['check']['cases']}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    fixture_dir = root / "fixtures"
    fixture_dir.mkdir(exist_ok=True)
    (fixture_dir / "in.json").write_text('{"text":"ok"}', encoding="utf-8")
    (fixture_dir / "expected.json").write_text('["ok"]', encoding="utf-8")
    profile = {
        "schema": "parr0t.extractor-preparation-profile.v1",
        **requirements,
        "extractor_paths": ["tools/prep_check.py"],
        "checks": [
            {
                "id": "wolf-unicode",
                "format": "wolf-json-v1",
                "capabilities": ["ordered-strings", "unicode"],
                "runner": "tools/prep_check.py",
                "arguments": [],
                "cases": [
                    {
                        "id": "case-1",
                        "input_path": "fixtures/in.json",
                        "expected_path": "fixtures/expected.json",
                        "actual_path": ".game-l10n/preparation-output/actual.json",
                    }
                ],
            }
        ],
    }
    (root / "tools" / "extractor-preparation.json").write_text(json.dumps(profile), encoding="utf-8")
    establish_control_plane_entry(root)
    relay = prepare_data_plane_task(
        root,
        root / ".game-l10n" / "data-plane" / "extractor_preparation",
        worker_role="source_probe",
        purpose=PURPOSE,
        config=config,
        sdk_activation=activation,
    )
    check_extractor_preparation(root, root / relay["relay_path"])


class WolfInventoryTests(unittest.TestCase):
    def _source_tree(self, root: Path) -> Path:
        source = root / "extracted-fixture"
        text = source / "text" / "synthetic-fixture"
        text.mkdir(parents=True)
        (source / "names.json").write_text(
            json.dumps(
                {
                    "names": [
                        {"source": "\u3042", "text": "\u3042", "safety": "safe"}
                    ]
                }
            ),
            encoding="utf-8",
        )
        (source / "fixture-structured.json").write_text(
            json.dumps(
                {
                    "scenes": [
                        {
                            "lines": [
                                {
                                    "source": "\u3044",
                                    "text": "\u3044",
                                    "speaker": "fixture-speaker",
                                }
                            ]
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        (text / "__strings.json").write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": "fixture-script.txt",
                            "lines": [
                                {
                                    "source": "@mes fixture-speaker",
                                    "text": "@mes fixture-speaker",
                                },
                                {"source": "\u3046", "text": "\u3046"},
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return source

    def _incomplete_workspace(self, root: Path) -> tuple[Path, dict]:
        source = self._source_tree(root)
        batches = root / "batches"
        prepare_batches(source, batches, translated_copy=root / "translated-json")
        primary = root / "inputs" / "wolf-primary.json"
        independent = root / "inputs" / "wolf-independent.json"
        write_inventory_pair(source, batches, primary, independent)
        inventory = save_inventory_attestation(root, primary, independent)
        head = _head_commit()
        target_identity = {"engine": "wolf-rpg", "version": "pro", "branch": "sdk-wolf-rpg-pro"}
        config = {
            "sdk_root": str(REPO_ROOT),
            "game_roots": [str(source)],
            "provider_preset": "custom",
            "control_plane": CONTROL_OBSERVATION_POLICY,
            "project": {"source_language": "ja", "target_language": "ko"},
            "failure_queue": {"allow_incomplete_artifact": True},
            "sdk_selection": {
                "schema": "parr0t.sdk-selection.v1",
                "status": "selected",
                "inventory_fingerprint": "inv-fp",
                "decision": {
                    "mode": "extend",
                    "branch": "sdk-wolf-rpg-pro",
                    "target": target_identity,
                    "inventory_fingerprint": "inv-fp",
                },
                "candidates": [
                    {
                        "branch": "sdk-wolf-rpg-pro",
                        "commit": head,
                        "content_fingerprint": "synthetic",
                    }
                ],
                "evaluations": {"sdk-wolf-rpg-pro": {"result": "usable"}},
            },
        }
        (root / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
        activation = record_sdk_activation(root, runtime_root=REPO_ROOT)
        _install_ready_extractor_preparation(root, config, activation)

        segments = [
            Segment(row["id"], row["source"], metadata={"blocking_on_failure": True})
            for row in json.loads(primary.read_text(encoding="utf-8"))["segments"]
        ]
        rows = [
            TranslationResult(
                segment_id=segment.id, source=segment.source,
                text=segment.source, status="source_preserved",
            )
            for segment in segments
        ]
        reviewed = root / "reviewed.json"
        write_results(reviewed, rows)
        completion = completion_attestation(
            segments, rows, inventory_segments=segments, inventory=inventory,
            runtime={}, review_required=True, target_language="ko",
            language_binding=language_binding(root, config), allow_incomplete_artifact=True,
        )
        completion["result_artifact"] = {
            "path": str(reviewed.resolve()),
            "size": reviewed.stat().st_size,
            "sha256": hashlib.sha256(reviewed.read_bytes()).hexdigest(),
        }
        (root / ".game-l10n" / "completion-attestation.json").write_text(
            json.dumps(completion), encoding="utf-8"
        )
        (root / ".game-l10n" / "failure-queue.json").write_text(
            json.dumps({
                "schema": "parr0t.failure-queue.v2",
                "inventory_fingerprint": inventory["primary_fingerprint"],
                "blocking_count": len(segments),
                "pending_count": 0,
                "entries": [],
                "terminal_entries": [
                    {"target_id": segment.id, "blocking": True, "resolution": "source_preserved"}
                    for segment in segments
                ],
            }),
            encoding="utf-8",
        )
        (root / "built-data").mkdir()
        (root / "Game.wolf").write_bytes(b"synthetic-key-fixture")
        return reviewed, completion

    def _consume(self, root: Path, step: str, *, reviewed: str = "reviewed.json") -> dict:
        args = argparse.Namespace(
            workspace=str(root), segments="inputs/wolf-primary.json", reviewed=reviewed,
            batches="batches", translated_json="translated-json", allow_incomplete=False,
            packer="synthetic-packer", built_data="built-data", game_archive="Game.wolf",
            output="replacement-archives",
        )
        config = json.loads((root / "game-l10n.json").read_text(encoding="utf-8"))
        output = io.StringIO()
        # Provider configuration is unrelated to these engine consumer checks.
        with patch.object(cli, "load_config", return_value=config), redirect_stdout(output):
            status = getattr(cli, f"cmd_{step}")(args)
        self.assertEqual(status, 0)
        return json.loads(output.getvalue())

    def test_independent_inventory_matches_batches_and_imports_reviewed_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._source_tree(root)
            batches = root / "batches"
            prepare_batches(source, batches)
            primary = root / "inputs" / "wolf-primary.json"
            independent = root / "inputs" / "wolf-independent.json"
            write_inventory_pair(source, batches, primary, independent)

            state = verify_inventory_pair(primary, independent)
            self.assertTrue(state["static_complete"])
            self.assertEqual(state["primary_segments"], 3)
            save_inventory_attestation(root, primary, independent)

            inventory = json.loads(primary.read_text(encoding="utf-8"))
            validate_inventory_display_scope(inventory, required=True, required_text_source=True)
            self.assertEqual(inventory["coverage"]["text_source"]["route"], "display_extraction")
            reviewed = root / "reviewed.json"
            reviewed.write_text(
                json.dumps(
                    {
                        "results": [
                            {
                                "segment_id": row["id"],
                                "source": row["source"],
                                "text": f"TARGET_{index}",
                                "status": "reviewed" if index == 1 else "accepted_unreviewed",
                            }
                            for index, row in enumerate(inventory["segments"][:2], 1)
                        ]
                    }
                ),
                encoding="utf-8",
            )

            summary = import_reviewed_results(reviewed, batches)
            imported_targets = [
                item["target"]
                for path in sorted(batches.glob("batch_*.json"))
                for item in json.loads(path.read_text(encoding="utf-8"))["items"]
            ]

        self.assertEqual(summary["imported"], 3)
        self.assertEqual(summary["accepted_unreviewed"], 1)
        self.assertEqual(summary["source_preserved_missing"], 1)
        self.assertEqual(
            imported_targets,
            ["TARGET_1", "TARGET_2", inventory["segments"][2]["source"]],
        )

    def test_import_source_preserves_structurally_invalid_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batches = root / "batches"
            batches.mkdir()
            (batches / "batch_0001.json").write_text(
                json.dumps(
                    {
                        "format": "wolf-rpg-agent-batch-v2",
                        "items": [
                            {
                                "id": "fixture-control",
                                "source": "SOURCE\\c[1]",
                                "target": "",
                                "refs": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            results = root / "delivery.json"
            results.write_text(
                json.dumps(
                    {
                        "results": [
                            {
                                "segment_id": "fixture-control",
                                "source": "SOURCE\\c[1]",
                                "text": "TARGET",
                                "status": "accepted_unreviewed",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            summary = import_reviewed_results(results, batches)
            item = json.loads((batches / "batch_0001.json").read_text())["items"][0]

            self.assertEqual(item["target"], "SOURCE\\c[1]")
            self.assertEqual(summary["source_preserved_invalid"], 1)

    def test_blocking_failure_queue_holds_wolf_patch_steps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._source_tree(root)
            batches = root / "batches"
            prepare_batches(source, batches)
            primary = root / "inputs" / "wolf-primary.json"
            independent = root / "inputs" / "wolf-independent.json"
            write_inventory_pair(source, batches, primary, independent)
            state = save_inventory_attestation(root, primary, independent)
            queue = root / ".game-l10n" / "failure-queue.json"
            queue.write_text(
                json.dumps(
                    {
                        "schema": "parr0t.failure-queue.v1",
                        "inventory_fingerprint": state["primary_fingerprint"],
                        "blocking_count": 1,
                        "entries": [
                            {"target_id": "synthetic-blocking", "blocking": True}
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ToolExecutionError, "incomplete artifact authorization"):
                require_wolf_patch_gate(root, primary)

    def test_authorized_incomplete_artifact_traverses_import_apply_and_pack_checks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, completion = self._incomplete_workspace(root)
            queue_path = root / ".game-l10n" / "failure-queue.json"
            completion_path = root / ".game-l10n" / "completion-attestation.json"
            queue_before = queue_path.read_bytes()
            completion_before = completion_path.read_bytes()
            source_before = {
                path.relative_to(root / "extracted-fixture"): path.read_bytes()
                for path in (root / "extracted-fixture").rglob("*.json")
            }

            imported = self._consume(root, "import_reviewed")
            self.assertEqual(imported["source_preserved"], 3)
            self.assertEqual(imported["source_preserved_invalid"], 0)
            applied = self._consume(root, "apply_batches")
            self.assertEqual(applied["applied_occurrences"], 3)
            self.assertEqual(applied["errors"], [])

            def fake_pack(cmd, built, archive, out_dir):
                out_dir.mkdir(parents=True, exist_ok=True)
                dest = out_dir / "BasicData.wolf"
                dest.write_bytes(b"packed")
                return [dest]

            # Only the external-tool boundary is replaced; no packer executes.
            with (
                patch.object(cli, "_tool_command", return_value=["synthetic-packer"]),
                patch.object(cli, "pack_pro_archives", side_effect=fake_pack) as packer,
            ):
                self._consume(root, "pack_pro")
                packer.assert_called_once_with(
                    ["synthetic-packer"], root / "built-data", root / "Game.wolf",
                    root / "replacement-archives",
                )
            tool_state = json.loads((root / ".game-l10n" / "tool-state.json").read_text(encoding="utf-8"))
            self.assertEqual(tool_state["pack"]["output_path"], str((root / "replacement-archives").resolve()))

            self.assertFalse(completion["target_completion"])
            self.assertFalse(completion["static_completion"])
            self.assertEqual(completion["semantic_review"]["blocking_unresolved_count"], 3)
            self.assertEqual(queue_path.read_bytes(), queue_before)
            self.assertEqual(completion_path.read_bytes(), completion_before)
            for relative, content in source_before.items():
                self.assertEqual((root / "extracted-fixture" / relative).read_bytes(), content)

    def test_consumers_deny_unapproved_stale_or_misaligned_incomplete_artifacts(self) -> None:
        mutations = (
            "consent", "authorization", "artifact", "inventory", "alignment",
            "integrity", "language",
        )
        for step in ("import_reviewed", "apply_batches", "pack_pro"):
            for mutation in mutations:
                with self.subTest(step=step, mutation=mutation), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    reviewed, completion = self._incomplete_workspace(root)
                    if mutation == "consent":
                        config_path = root / "game-l10n.json"
                        config = json.loads(config_path.read_text(encoding="utf-8"))
                        config["failure_queue"]["allow_incomplete_artifact"] = False
                        config_path.write_text(json.dumps(config), encoding="utf-8")
                    elif mutation == "authorization":
                        completion["incomplete_artifact_authorized"] = False
                    elif mutation == "artifact":
                        reviewed.write_bytes(reviewed.read_bytes() + b" ")
                    elif mutation == "inventory":
                        completion["source_inventory"]["fingerprint"] = "stale-inventory"
                    elif mutation == "alignment":
                        completion["result_alignment"]["source_mismatch_count"] = 1
                    elif mutation == "integrity":
                        completion["issue_codes"].append("SOURCE_PRESERVED_AFTER_INTEGRITY_REJECTION")
                    else:
                        completion["target_language"]["binding"]["source_language"] = "en"
                    (root / ".game-l10n" / "completion-attestation.json").write_text(
                        json.dumps(completion), encoding="utf-8"
                    )
                    batch_before = {
                        path: path.read_bytes() for path in (root / "batches").glob("batch_*.json")
                    }
                    with (
                        patch.object(cli, "pack_pro_archives") as packer,
                        patch.object(cli, "_tool_command") as tool_command,
                        self.assertRaises(ToolExecutionError),
                    ):
                        self._consume(root, step)
                    packer.assert_not_called()
                    tool_command.assert_not_called()
                    self.assertFalse((root / "batches" / "apply_report.json").exists())
                    for path, content in batch_before.items():
                        self.assertEqual(path.read_bytes(), content)

    def test_import_binds_actual_reviewed_path_even_when_alternate_has_identical_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reviewed, _ = self._incomplete_workspace(root)
            alternate = root / "alternate.json"
            alternate.write_bytes(reviewed.read_bytes())
            with self.assertRaisesRegex(ToolExecutionError, "not the result artifact bound"):
                self._consume(root, "import_reviewed", reviewed=alternate.name)
            for path in (root / "batches").glob("batch_*.json"):
                self.assertTrue(all(
                    not item["target"]
                    for item in json.loads(path.read_text(encoding="utf-8"))["items"]
                ))

    def test_queue_schema_and_inventory_still_gate_authorized_incomplete_artifact(self) -> None:
        for mutation in ("schema", "inventory_fingerprint"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                reviewed, _ = self._incomplete_workspace(root)
                queue_path = root / ".game-l10n" / "failure-queue.json"
                queue = json.loads(queue_path.read_text(encoding="utf-8"))
                queue[mutation] = "stale-or-unsupported"
                queue_path.write_text(json.dumps(queue), encoding="utf-8")
                with self.assertRaises(ValueError):
                    require_wolf_patch_gate(
                        root, root / "inputs" / "wolf-primary.json", result_path=reviewed
                    )

    def test_queue_zero_and_missing_queue_still_enforce_completion_and_language_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._incomplete_workspace(root)
            config = json.loads((root / "game-l10n.json").read_text(encoding="utf-8"))
            primary = root / "inputs" / "wolf-primary.json"
            inv = json.loads(primary.read_text(encoding="utf-8"))
            inv_state = json.loads((root / ".game-l10n" / "inventory-attestation.json").read_text(encoding="utf-8"))
            segments = [Segment(row["id"], row["source"]) for row in inv["segments"]]
            complete_rows = [
                TranslationResult(
                    segment_id=s.id,
                    source=s.source,
                    text="\ud55c\uad6d\uc5b4",
                    status="reviewed",
                )
                for s in segments
            ]
            reviewed = root / "reviewed.json"
            write_results(reviewed, complete_rows)
            completion = completion_attestation(
                segments, complete_rows, inventory_segments=segments, inventory=inv_state,
                runtime={}, review_required=False, target_language="ko",
                language_binding=language_binding(root, config),
            )
            completion["result_artifact"] = {
                "path": str(reviewed.resolve()),
                "size": reviewed.stat().st_size,
                "sha256": hashlib.sha256(reviewed.read_bytes()).hexdigest(),
            }
            comp_path = root / ".game-l10n" / "completion-attestation.json"
            comp_path.write_text(json.dumps(completion), encoding="utf-8")

            queue_path = root / ".game-l10n" / "failure-queue.json"
            queue = json.loads(queue_path.read_text(encoding="utf-8"))
            queue["blocking_count"] = 0
            queue["entries"] = []
            queue["terminal_entries"] = []
            queue_path.write_text(json.dumps(queue), encoding="utf-8")
            self.assertTrue(require_wolf_patch_gate(root, primary)["static_complete"])
            queue_path.unlink()
            self.assertTrue(require_wolf_patch_gate(root, primary)["static_complete"])

            # Removing completion-attestation.json must NOT bypass checks when queue is absent.
            comp_path.unlink()
            with self.assertRaises(ToolExecutionError):
                require_wolf_patch_gate(root, primary)

    def test_workspace_enforces_sdk_activation_and_extractor_preparation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._incomplete_workspace(root)
            (root / ".game-l10n" / "sdk-activation.json").unlink()
            with self.assertRaises(ConfigurationError):
                self._consume(root, "import_reviewed")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._incomplete_workspace(root)
            (root / ".game-l10n" / "extractor-preparation.json").unlink()
            with self.assertRaises(ConfigurationError):
                self._consume(root, "import_reviewed")

    def test_legacy_v1_batch_without_display_scope_evidence_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self._source_tree(root)
            batches = root / "batches"
            prepare_batches(source, batches)
            batch_path = batches / "batch_0001.json"
            data = json.loads(batch_path.read_text(encoding="utf-8"))
            data["format"] = "wolf-rpg-agent-batch-v1"
            for item in data["items"]:
                item.pop("metadata", None)
            batch_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "lacks display_scope_evidence"):
                write_inventory_pair(
                    source, batches, root / "primary.json", root / "independent.json"
                )


if __name__ == "__main__":
    unittest.main()
