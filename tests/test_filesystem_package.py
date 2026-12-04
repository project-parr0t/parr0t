from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from game_l10n.filesystem_package import SCHEMA, build_filesystem_package, validate_filesystem_package
from game_l10n.release_checkpoint import CHECKPOINT_NAME, CHECKPOINT_SCHEMA
from game_l10n.steam import (
    INSTALLER_BAT,
    INSTALLER_PS1,
    MANIFEST_NAME,
    README_NAME,
    STATUS_FILE_NAME,
    SteamPackageError,
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _checkpoint(root: Path) -> Path:
    target = "SYNTHETIC_TARGET_TEXT"
    path = root / "checkpoint.json"
    path.write_text(
        json.dumps(
            {
                "schema": CHECKPOINT_SCHEMA,
                "patch_id": "fixture-localization",
                "release_id": "r1",
                "sdk": {
                    "branch": "sdk-fixture-1.0",
                    "commit": "a" * 40,
                    "adapter_fingerprint": _digest("adapter"),
                },
                "game_builds": [{"id": "fixture-build", "binding_fingerprint": _digest("binding")}],
                "source_inventory": {
                    "method": "fixture",
                    "fingerprint": _digest("inventory"),
                    "target_count": 1,
                },
                "context": {
                    "fingerprint": _digest("context"),
                    "review_policy_fingerprint": _digest("review"),
                },
                "entries": [
                    {
                        "id": "target-1",
                        "source_sha256": _digest("source"),
                        "target": target,
                        "target_sha256": _digest(target),
                        "location_fingerprint": _digest("location"),
                        "dependency_fingerprint": _digest("dependency"),
                        "review_fingerprint": _digest("review-entry"),
                        "status": "reviewed",
                        "dependencies": [],
                    }
                ],
                "locale_fallback": {
                    "status": "unsupported",
                    "mode": "none",
                    "fallback_locale": "",
                    "placeholder": "",
                    "verified": False,
                    "reason_code": "FIXTURE_NO_RUNTIME_FALLBACK",
                },
            }
        ),
        encoding="utf-8",
    )
    return path


class FilesystemPackageTests(unittest.TestCase):
    def test_launcher_neutral_package_uses_explicit_game_root_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = root / "payload"
            payload.mkdir()
            (payload / "localization.dat").write_bytes(b"fixture")
            checkpoint = _checkpoint(root)
            spec = root / "spec.json"
            spec.write_text(
                json.dumps(
                    {
                        "patch_id": "fixture-localization",
                        "release_id": "r1",
                        "display_name": "Fixture patch",
                        "checkpoint_file": checkpoint.name,
                        "target": {"required_files": ["fixture-game.exe"]},
                    }
                ),
                encoding="utf-8",
            )
            first = root / "first.zip"
            second = root / "second.zip"
            result = build_filesystem_package(payload, spec, first)
            build_filesystem_package(payload, spec, second)

            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(result["schema"], SCHEMA)
            self.assertEqual(validate_filesystem_package(first)["status"], "valid")
            with zipfile.ZipFile(first) as archive:
                manifest = json.loads(archive.read(MANIFEST_NAME))
            self.assertNotIn("steam", manifest)
            self.assertEqual(manifest["target"]["selection"], "explicit_game_root")
            self.assertEqual(manifest["installer"]["status_file"], STATUS_FILE_NAME)

            powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
            if powershell:
                extracted = root / "extracted"
                game = root / "game folder"
                game.mkdir()
                (game / "fixture-game.exe").write_bytes(b"fixture")
                with zipfile.ZipFile(first) as archive:
                    archive.extractall(extracted)
                script = extracted / "Install-Translation-Patch.ps1"
                runner = game / "installer-cwd"
                runner.mkdir()

                def run_menu(
                    answers: str,
                    *,
                    game_root: str | None,
                    cwd: Path,
                    diagnostic: bool = False,
                ) -> subprocess.CompletedProcess[str]:
                    def quote(value: str) -> str:
                        return "'" + value.replace("'", "''") + "'"

                    invocation = (
                        f"Set-Location -LiteralPath {quote(str(cwd))}; "
                        f"& {quote(str(script))}"
                    )
                    if game_root is not None:
                        invocation += f" -GameRoot {quote(game_root)}"
                    if diagnostic:
                        invocation += " -Diagnostic"
                    invocation += "; exit $LASTEXITCODE"
                    command = [
                            powershell,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-Command",
                            invocation,
                        ]
                    return subprocess.run(
                        command,
                        input=answers,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        capture_output=True,
                        check=False,
                    )

                for supplied_root, cwd in (
                    ("./", game),
                    ("../", runner),
                    ('"../"', runner),
                    ("'../'", runner),
                    (f'"{game}"', runner),
                ):
                    unresolved = run_menu("3\n", game_root=supplied_root, cwd=cwd)
                    self.assertEqual(unresolved.returncode, 1)
                    self.assertIn("PARR0T-E008", unresolved.stdout + unresolved.stderr)

                dragged = run_menu('3\n"../"\n', game_root=None, cwd=runner)
                self.assertEqual(dragged.returncode, 1)
                self.assertIn("PARR0T-E008", dragged.stdout + dragged.stderr)

                missing = run_menu(
                    "3\n", game_root="../missing", cwd=runner, diagnostic=True
                )
                self.assertEqual(missing.returncode, 1)
                self.assertIn("E_GAME_ROOT_NOT_FOUND", missing.stdout + missing.stderr)

                wrong_root = run_menu("3\n", game_root="./", cwd=runner, diagnostic=True)
                self.assertEqual(wrong_root.returncode, 1)
                self.assertIn("E_GAME_ROOT_MARKERS_MISSING", wrong_root.stdout + wrong_root.stderr)

                installed = run_menu("1\ny\n", game_root=None, cwd=game)
                self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
                self.assertTrue((game / "localization.dat").is_file())
                verified = run_menu("3\n", game_root="game folder", cwd=root)
                self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
                restored = run_menu("2\ny\n", game_root=None, cwd=game)
                self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
                self.assertFalse((game / "localization.dat").exists())


    def test_missing_fixed_contract_error_lists_every_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "incomplete.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("payload/localization.dat", b"fixture")

            required = sorted(
                {
                    INSTALLER_BAT,
                    INSTALLER_PS1,
                    MANIFEST_NAME,
                    CHECKPOINT_NAME,
                    README_NAME,
                }
            )
            with self.assertRaises(SteamPackageError) as raised:
                validate_filesystem_package(package)

        self.assertEqual(
            str(raised.exception),
            "Package is missing fixed installer contract files: "
            + ", ".join(required),
        )

    def test_runtime_approval_binds_filesystem_package_fingerprint(self) -> None:
        from game_l10n.runtime_approval import create_runtime_approval
        from game_l10n.workspace import initialize_workspace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sdk").mkdir()
            game = root / "fixture-game"
            game.mkdir()
            work = root / "work"
            initialize_workspace(work, root / "sdk", git_choice="disabled", game_roots=[game])
            payload = root / "payload"
            payload.mkdir()
            (payload / "localization.dat").write_bytes(b"fixture")
            checkpoint = _checkpoint(root)
            spec = root / "spec.json"
            spec.write_text(json.dumps({
                "patch_id": "fixture-localization", "release_id": "r1",
                "display_name": "Fixture patch", "checkpoint_file": checkpoint.name,
                "target": {"required_files": ["fixture-game.exe"]},
            }), encoding="utf-8")
            package = work / "build" / "fixture.zip"
            package.parent.mkdir()
            build_filesystem_package(payload, spec, package)
            _, approval = create_runtime_approval(
                work, action="install", artifact_path=package, target_path=game,
                user_confirmed=True,
            )
            expected = validate_filesystem_package(package)

        self.assertEqual(approval["artifact"]["fingerprint"], expected["artifact_fingerprint"])
        self.assertEqual(approval["artifact"]["installer_sha256"], expected["installer_sha256"])

    def test_minimal_local_package_preserves_integrity_without_update_checkpoint(self) -> None:
        from game_l10n.release_checkpoint import LOCAL_INTEGRITY_SCHEMA

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = root / "payload"
            payload.mkdir()
            (payload / "localized.dat").write_bytes(b"synthetic")
            checkpoint = _checkpoint(root)
            full = json.loads(checkpoint.read_text(encoding="utf-8"))
            entry = full["entries"][0]
            local = {
                "schema": LOCAL_INTEGRITY_SCHEMA,
                "patch_id": full["patch_id"], "release_id": "partial-" + full["release_id"],
                "ownership": {"owner": "Fixture owner", "license": "MIT"},
                "source_inventory": full["source_inventory"],
                "language": {"source": "en", "target": "ko"},
                "entries": [{
                    key: entry[key] for key in ("id", "source_sha256", "target", "target_sha256", "status")
                } | {"integrity_evidence_sha256": _digest("integrity")}],
            }
            checkpoint.write_text(json.dumps(local), encoding="utf-8")
            spec = root / "spec.json"
            spec.write_text(json.dumps({
                "patch_id": full["patch_id"], "release_id": local["release_id"],
                "display_name": "Fixture", "checkpoint_file": checkpoint.name,
                "target": {"required_files": ["fixture-game.exe"]},
            }), encoding="utf-8")
            package = root / "local.zip"
            with self.assertRaisesRegex(SteamPackageError, "full future-update"):
                build_filesystem_package(payload, spec, package)
            result = build_filesystem_package(
                payload, spec, package, required_for_distribution=False,
            )
            self.assertEqual(result["checkpoint_schema"], LOCAL_INTEGRITY_SCHEMA)
            self.assertEqual(validate_filesystem_package(package)["status"], "valid")
            with zipfile.ZipFile(package) as archive:
                self.assertEqual(json.loads(archive.read(CHECKPOINT_NAME)), local)
            from unittest.mock import patch
            from game_l10n.cli import _reviewed_text_artifact_path
            from game_l10n.formats import write_results
            from game_l10n.models import Segment, TranslationResult
            from game_l10n.native_review import _lock_review_approvals
            from game_l10n.store import stable_hash

            root = root.resolve()
            package = root / "local.zip"
            inventory = root / "inventory.json"
            inventory.write_text("{}", encoding="utf-8")
            row = TranslationResult("target-1", "source", entry["target"], "reviewed",
                candidate_generation=1, candidate_digest=stable_hash(entry["target"]), acceptance_authority="reviewer")
            results = root / "approved.json"
            write_results(results, [row])
            _lock_review_approvals(root, [row], contexts=[Segment(row.segment_id, row.source)], provenance={"kind": "synthetic_fixture"})
            digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
            binding = {"inventory": inventory.name, "inventory_sha256": digest(inventory),
                       "result": results.name, "result_sha256": digest(results), "reviewed": 1,
                       "inventory_fingerprint": local["source_inventory"]["fingerprint"]}
            task = {"output_artifact": package.name, "verified_partial_package": binding}
            receipt = {"status": "error", "issue_codes": ["malformed_response"], "artifact_paths": []}
            before = package.read_bytes(), json.dumps(receipt, sort_keys=True)
            with patch("game_l10n.native_runtime.require_native_workers_ended") as ended:
                self.assertEqual(_reviewed_text_artifact_path(root, root / "relay.json", task, receipt), package)
                ended.assert_called_once_with(root, root / "relay.json", require_terminal_evidence=True)
            self.assertEqual((package.read_bytes(), json.dumps(receipt, sort_keys=True)), before)
            with patch("game_l10n.native_runtime.require_native_workers_ended", side_effect=ValueError("E_NATIVE_WORKER_ACTIVE")):
                self.assertIsNone(_reviewed_text_artifact_path(root, root / "relay.json", task, receipt))
            row.text = "SYNTHETIC_DIFFERENT_TARGET"
            row.candidate_digest = stable_hash(row.text)
            write_results(results, [row])
            _lock_review_approvals(root, [row], contexts=[Segment(row.segment_id, row.source)], provenance={"kind": "synthetic_fixture"})
            binding["result_sha256"] = digest(results)
            with patch("game_l10n.native_runtime.require_native_workers_ended"):
                self.assertIsNone(_reviewed_text_artifact_path(root, root / "relay.json", task, receipt))
            self.assertEqual(package.read_bytes(), before[0])

if __name__ == "__main__":
    unittest.main()
