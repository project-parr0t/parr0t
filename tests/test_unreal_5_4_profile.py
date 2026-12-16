from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from game_l10n.coverage import (  # noqa: E402
    _inventory_document,
    completion_attestation,
    save_inventory_attestation,
    validate_inventory_display_scope,
)
from game_l10n.failure_queue import update_failure_queue  # noqa: E402
from game_l10n.formats import read_segments, write_results  # noqa: E402
from game_l10n.language_policy import language_binding  # noqa: E402
from game_l10n.models import Segment, TranslationResult  # noqa: E402
from game_l10n.provider_policy import CONTROL_OBSERVATION_POLICY  # noqa: E402
from game_l10n.workspace import record_sdk_activation  # noqa: E402

PROFILE_ROOT = REPO_ROOT / "profiles" / "sdk-unreal-5.4"
TOOLS_ROOT = PROFILE_ROOT / "tools"
SPEC = importlib.util.spec_from_file_location(
    "fixture_unreal_5_4_profile", TOOLS_ROOT / "unreal_profile.py"
)
assert SPEC and SPEC.loader
PROFILE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = PROFILE
SPEC.loader.exec_module(PROFILE)


def _write_fake_tools(bin_dir: Path) -> tuple[Path, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    retoc = bin_dir / "fake_retoc.py"
    retoc.write_text(
        "import sys\nprint('retoc-ok', sys.argv[1:])\n",
        encoding="utf-8",
    )
    repak = bin_dir / "fake_repak.py"
    repak.write_text(
        """import json, shutil, sys
from pathlib import Path

cmd = sys.argv[1]
if cmd == "unpack":
    pak = Path(sys.argv[2])
    out = Path(sys.argv[sys.argv.index("--output") + 1])
    data = json.loads(pak.read_text(encoding="utf-8"))
    for rel, hex_bytes in data.items():
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(bytes.fromhex(hex_bytes))
elif cmd == "pack":
    staging = Path(sys.argv[2])
    pak = Path(sys.argv[3])
    payload = {
        path.relative_to(staging).as_posix(): path.read_bytes().hex()
        for path in sorted(staging.rglob("*"))
        if path.is_file()
    }
    pak.parent.mkdir(parents=True, exist_ok=True)
    pak.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
else:
    raise SystemExit(2)
""",
        encoding="utf-8",
    )
    retoc_bat = bin_dir / ("fake_retoc.cmd" if os.name == "nt" else "fake_retoc.sh")
    repak_bat = bin_dir / ("fake_repak.cmd" if os.name == "nt" else "fake_repak.sh")
    if os.name == "nt":
        retoc_bat.write_text(f'@echo off\n"{sys.executable}" "{retoc}" %*\n', encoding="utf-8")
        repak_bat.write_text(f'@echo off\n"{sys.executable}" "{repak}" %*\n', encoding="utf-8")
    else:
        retoc_bat.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{retoc}" "$@"\n', encoding="utf-8")
        repak_bat.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{repak}" "$@"\n', encoding="utf-8")
        retoc_bat.chmod(0o755)
        repak_bat.chmod(0o755)
    return retoc_bat, repak_bat


def _head_commit() -> str:
    return subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        text=True,
    ).strip()


class Unreal54ProfileTests(unittest.TestCase):
    def test_synthetic_locres_extract_and_apply(self) -> None:
        PROFILE.add_vendor_path()
        from pylocres import Entry, LocresFile, Namespace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture.locres"
            segments = root / "segments.jsonl"
            reviewed = root / "reviewed.jsonl"

            locres = LocresFile()
            namespace = Namespace("FIXTURE_NAMESPACE")
            namespace.add(Entry("FIXTURE_KEY", "SOURCE_FIXTURE", 1))
            locres.add(namespace)
            locres.write(source)

            count, metadata = PROFILE.extract_segments(source, segments)
            self.assertEqual(count, 1)
            self.assertEqual(metadata["namespace_count"], 1)
            target_id = PROFILE.stable_id("FIXTURE_NAMESPACE", "FIXTURE_KEY")
            reviewed.write_text(
                json.dumps(
                    {
                        "id": target_id,
                        "source": "SOURCE_FIXTURE",
                        "status": "reviewed",
                        "text": "TARGET_FIXTURE",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            loaded = PROFILE.load_locres(source)
            self.assertEqual(PROFILE.apply_reviewed_results(loaded, reviewed), (1, 0))
            self.assertEqual(list(list(loaded)[0])[0].translation, "TARGET_FIXTURE")

            # Source mismatch and source_preserved mismatch must fail.
            bad_source = root / "bad_source.jsonl"
            bad_source.write_text(
                json.dumps(
                    {
                        "id": target_id,
                        "source": "WRONG",
                        "status": "reviewed",
                        "text": "TARGET",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "reviewed_source_mismatch"):
                PROFILE.apply_reviewed_results(PROFILE.load_locres(source), bad_source)

            bad_preserved = root / "bad_preserved.jsonl"
            bad_preserved.write_text(
                json.dumps(
                    {
                        "id": target_id,
                        "source": "SOURCE_FIXTURE",
                        "status": "source_preserved",
                        "text": "CHANGED",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "source_preserved_text_mismatch"):
                PROFILE.apply_reviewed_results(PROFILE.load_locres(source), bad_preserved)

    def test_locmeta_versions_and_ansichar_locres_and_duplicates(self) -> None:
        PROFILE.add_vendor_path()
        from pylocres import Entry, LocmetaFile, LocmetaVersion, LocresFile, LocresVersion, Namespace
        from pylocres.file_io import Reader, Writer

        first = LocmetaFile()
        second = LocmetaFile()
        first.compiled_cultures.append("ko")
        self.assertEqual(second.compiled_cultures, ["en"])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for version, cultures, ugc in (
                (LocmetaVersion.V0, None, False),
                (LocmetaVersion.V1, ["en", "ko"], False),
                (LocmetaVersion.V2, ["en", "ko", "ja"], True),
            ):
                path = root / f"meta_{int(version)}.locmeta"
                meta = LocmetaFile(
                    version=version,
                    native_culture="en",
                    native_locres="en/Game.locres",
                    compiled_cultures=cultures or [],
                    is_ugc=ugc,
                )
                meta.write(str(path))
                loaded = PROFILE.load_locmeta(path)
                self.assertEqual(loaded.version, version)
                self.assertEqual(loaded.compiled_cultures, cultures)
                self.assertEqual(loaded.bIsUGC, ugc)

            # Positive-length ANSICHAR bytes >= 0x80 decode losslessly without U+FFFD.
            writer = Writer()
            writer.int32(5)
            writer.write(b"\xa9\xe9\x99!\x00")
            raw = writer.getvalue()
            writer.close()
            reader = Reader(raw)
            decoded = reader.string()
            reader.close()
            self.assertEqual(decoded, "\xa9\xe9\x99!")
            self.assertNotIn("\ufffd", decoded)

            # Truncated string raises EOFError.
            eof_reader = Reader(b"\x08\x00\x00\x00abc")
            with self.assertRaises(EOFError):
                eof_reader.string()
            eof_reader.close()

            # Duplicate namespace / key rejection.
            ns = Namespace("NS")
            ns.add(Entry("K1", "S1", 1))
            with self.assertRaises(ValueError):
                ns.add(Entry("K1", "S2", 2))
            locres = LocresFile()
            locres.add(ns)
            with self.assertRaises(ValueError):
                locres.add(Namespace("NS"))

            # UTF-16LE round-trip across versions.
            ns.add(Entry("K2", "\uac00\ub098\ub2e4", 2))
            utf16_path = root / "utf16.locres"
            locres.version = LocresVersion.CityHash
            locres.write(utf16_path)
            reloaded = PROFILE.load_locres(utf16_path)
            self.assertEqual(reloaded["NS"]["K2"].translation, "\uac00\ub098\ub2e4")

    def test_engine_line_layout_and_workspace_guards(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exe_ascii = root / "Ascii-Win64-Shipping.exe"
            exe_ascii.write_bytes(b"SYNTHETIC++UE5+Release-5.4SYNTHETIC")
            self.assertEqual(PROFILE.detect_engine_version(exe_ascii), "5.4")

            exe_utf16 = root / "Utf16-Win64-Shipping.exe"
            exe_utf16.write_bytes(
                (b"\x00" * (1024 * 1024 - 14)) + "++UE5+Release-5.4".encode("utf-16le") + b"\x00\x00"
            )
            self.assertEqual(PROFILE.detect_engine_version(exe_utf16), "5.4")

            # Exclude Engine/Content/Localization paths.
            self.assertEqual(
                PROFILE.localization_paths(
                    [
                        "Engine/Content/Localization/Engine/ko/Engine.locres",
                        "Fixture/Engine/Content/Localization/Editor/ko/Editor.locres",
                        "Fixture/Content/Localization/Game/en/Game.locres",
                    ]
                ),
                ["Fixture/Content/Localization/Game/en/Game.locres"],
            )

            # Exclude CrashReportClient-Win64-Shipping.exe and support multi-manifest.
            game_root = root / "GameRoot"
            (game_root / "Engine" / "Binaries" / "Win64").mkdir(parents=True)
            (game_root / "Engine" / "Binaries" / "Win64" / "CrashReportClient-Win64-Shipping.exe").write_bytes(b"")
            (game_root / "Fixture" / "Binaries" / "Win64").mkdir(parents=True)
            (game_root / "Fixture" / "Binaries" / "Win64" / "Fixture-Win64-Shipping.exe").write_bytes(b"")
            (game_root / "Fixture" / "Content" / "Paks").mkdir(parents=True)
            (game_root / "Fixture" / "Content" / "Paks" / "Fixture-Windows.utoc").write_bytes(b"")
            (game_root / "Fixture" / "Content" / "Paks" / "Fixture-Windows.pak").write_bytes(b"")
            (game_root / "Manifest_UFSFiles_Win64.txt").write_text(
                "Fixture/Content/Localization/Game/en/Game.locres\n", encoding="utf-8"
            )
            (game_root / "Manifest_UFSFiles_Win64_DLC.txt").write_text(
                "Fixture/Content/Localization/Game/Game.locmeta\n", encoding="utf-8"
            )
            layout = PROFILE.find_game_layout(game_root)
            self.assertEqual(layout["project_name"], "Fixture")
            self.assertEqual(len(layout["manifests"]), 2)
            self.assertEqual(
                PROFILE.parse_manifests(layout["manifests"]),
                [
                    "Fixture/Content/Localization/Game/en/Game.locres",
                    "Fixture/Content/Localization/Game/Game.locmeta",
                ],
            )

        self.assertEqual(
            PROFILE.require_safe_relative("Fixture/Content/File.uasset", "fixture"),
            "Fixture/Content/File.uasset",
        )
        with self.assertRaisesRegex(RuntimeError, "fixture_invalid"):
            PROFILE.require_safe_relative("../escape", "fixture")

        with patch.dict(os.environ, {"GAME_L10N_WORKDIR": ""}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "workspace_not_configured"):
                PROFILE.get_workspace()
        with patch.dict(os.environ, {"GAME_L10N_WORKDIR": str(PROFILE_ROOT)}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "workspace_inside_sdk_profile"):
                PROFILE.get_workspace()

    def test_unpack_and_pack_roundtrip_and_parr0t_gates(self) -> None:
        PROFILE.add_vendor_path()
        from pylocres import Entry, LocmetaFile, LocmetaVersion, LocresFile, Namespace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            retoc_cmd, repak_cmd = _write_fake_tools(root / "bin")

            # Prepare source .locres and V0 .locmeta inside a fake pak.
            src_assets = root / "src_assets"
            loc_dir = src_assets / "Fixture" / "Content" / "Localization" / "Game"
            (loc_dir / "en").mkdir(parents=True)
            locres = LocresFile()
            ns = Namespace("MENU")
            ns.add(Entry("PLAY", "Play", 11))
            ns.add(Entry("QUIT", "Quit", 22))
            locres.add(ns)
            locres.write(loc_dir / "en" / "Game.locres")
            meta_v0 = LocmetaFile(
                version=LocmetaVersion.V0,
                native_culture="en",
                native_locres="en/Game.locres",
            )
            meta_v0.write(str(loc_dir / "Game.locmeta"))

            game_root = root / "GameRoot"
            (game_root / "Fixture" / "Binaries" / "Win64").mkdir(parents=True)
            (game_root / "Fixture" / "Binaries" / "Win64" / "Fixture-Win64-Shipping.exe").write_bytes(
                b"BIN++UE5+Release-5.4BIN"
            )
            (game_root / "Fixture" / "Content" / "Paks").mkdir(parents=True)
            (game_root / "Fixture" / "Content" / "Paks" / "Fixture-Windows.utoc").write_bytes(b"utoc")
            pak_payload = {
                path.relative_to(src_assets).as_posix(): path.read_bytes().hex()
                for path in sorted(src_assets.rglob("*"))
                if path.is_file()
            }
            (game_root / "Fixture" / "Content" / "Paks" / "Fixture-Windows.pak").write_text(
                json.dumps(pak_payload), encoding="utf-8"
            )
            # Only Engine ko localization exists in manifest; must NOT trigger exit 3.
            (game_root / "Manifest_UFSFiles_Win64.txt").write_text(
                "Engine/Content/Localization/Engine/ko/Engine.locres\n"
                "Fixture/Content/Localization/Game/en/Game.locres\n"
                "Fixture/Content/Localization/Game/Game.locmeta\n",
                encoding="utf-8",
            )

            env = {
                **os.environ,
                "GAME_L10N_WORKDIR": str(workspace),
                "GAME_L10N_RETOC": str(retoc_cmd),
                "GAME_L10N_REPAK": str(repak_cmd),
                "GAME_L10N_TARGET_LOCALE": "ko",
            }
            # Output outside workspace must fail.
            outside = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "unpack.py"), str(game_root), str(root / "outside")],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(outside.returncode, 0)
            self.assertIn("output_outside_workspace", outside.stderr)

            unpack_out = workspace / "extracted"
            unpacked = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "unpack.py"), str(game_root), str(unpack_out)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(unpacked.returncode, 0, unpacked.stderr)
            inv_path = unpack_out / "source-inventory.json"
            self.assertTrue(inv_path.is_file())
            inv_payload = json.loads(inv_path.read_text(encoding="utf-8"))
            validate_inventory_display_scope(inv_payload, required=True, required_text_source=True)
            _inventory_document(inv_path, required_display_scope=True)
            self.assertEqual(len(read_segments(inv_path)), 2)

            # Test pack.py with relative paths in request.json and V0->V1 locmeta upgrade.
            req_dir = workspace / "requests"
            req_dir.mkdir()
            overlay_file = req_dir / "font.bin"
            overlay_file.write_bytes(b"FONT")
            play_id = PROFILE.stable_id("MENU", "PLAY")
            quit_id = PROFILE.stable_id("MENU", "QUIT")
            reviewed_file = req_dir / "reviewed.json"
            reviewed_file.write_text(
                json.dumps(
                    {
                        "results": [
                            {
                                "id": play_id,
                                "source": "Play",
                                "status": "reviewed",
                                "text": "\uc2dc\uc791",
                            },
                            {
                                "id": quit_id,
                                "source": "Quit",
                                "status": "source_preserved",
                                "text": "Quit",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            request_file = req_dir / "pack-request.json"
            request_file.write_text(
                json.dumps(
                    {
                        "schema": "parr0t.unreal-5.4.pack/v1",
                        "extraction_root": "../extracted",
                        "reviewed_path": "reviewed.json",
                        "project_name": "Fixture",
                        "localization_target": "Game",
                        "target_locale": "ko",
                        "pak_name": "Fixture_ko_P.pak",
                        "path_hash_seed": "0",
                        "compression": "None",
                        "overlays": [
                            {
                                "source": "font.bin",
                                "destination": "Fixture/Content/Fonts/font.bin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # Run from a different cwd to confirm relative paths resolve against request_dir/workspace.
            pack_out = workspace / "packed_standalone"
            packed = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "pack.py"), str(request_file), str(pack_out)],
                cwd=str(root),
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(packed.returncode, 0, packed.stderr)
            report = json.loads((pack_out / "pack-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["translated"], 1)
            self.assertEqual(report["source_preserved"], 1)
            packed_meta = PROFILE.load_locmeta(
                pack_out / "staging" / "Fixture" / "Content" / "Localization" / "Game" / "Game.locmeta"
            )
            self.assertEqual(packed_meta.version, LocmetaVersion.V1)
            self.assertEqual(packed_meta.compiled_cultures, ["en", "ko"])

            # Overlay overwriting .locres must be rejected.
            bad_req = req_dir / "bad-overlay.json"
            bad_overlay_data = json.loads(request_file.read_text(encoding="utf-8"))
            bad_overlay_data["overlays"] = [
                {
                    "source": "font.bin",
                    "destination": "Fixture/Content/Localization/Game/ko/Game.locres",
                }
            ]
            bad_req.write_text(json.dumps(bad_overlay_data), encoding="utf-8")
            bad_pack = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "pack.py"), str(bad_req), str(workspace / "bad_out")],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(bad_pack.returncode, 0)
            self.assertIn("overlay_destination_duplicate", bad_pack.stderr)

            # accepted_unreviewed without Parr0t authorization must be rejected.
            unauth_reviewed = req_dir / "unauth.json"
            unauth_reviewed.write_text(
                json.dumps(
                    {
                        "results": [
                            {"id": play_id, "source": "Play", "status": "accepted_unreviewed", "text": "\uc2dc\uc791"},
                            {"id": quit_id, "source": "Quit", "status": "reviewed", "text": "\uc885\ub8cc"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            unauth_req = req_dir / "unauth-req.json"
            unauth_data = json.loads(request_file.read_text(encoding="utf-8"))
            unauth_data["reviewed_path"] = "unauth.json"
            unauth_req.write_text(json.dumps(unauth_data), encoding="utf-8")
            unauth_res = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "pack.py"), str(unauth_req), str(workspace / "unauth_out")],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(unauth_res.returncode, 0)

            # Now test full Parr0t workspace gates + accepted_unreviewed + {input}/{output} mode.
            parr0t_ws = root / "parr0t_ws"
            parr0t_ws.mkdir()
            (parr0t_ws / "extracted").mkdir()
            for item in (unpack_out / "source-localization").iterdir():
                dest = parr0t_ws / "extracted" / "source-localization" / item.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(item.read_bytes())

            head = _head_commit()
            target_identity = {"engine": "unreal", "version": "5.4", "branch": "sdk-unreal-5.4"}
            config = {
                "sdk_root": str(REPO_ROOT),
                "provider_preset": "custom",
                "control_plane": CONTROL_OBSERVATION_POLICY,
                "project": {"source_language": "en", "target_language": "ko"},
                "failure_queue": {"allow_incomplete_artifact": True},
                "sdk_selection": {
                    "schema": "parr0t.sdk-selection.v1",
                    "status": "selected",
                    "inventory_fingerprint": "inv-fp",
                    "decision": {
                        "mode": "extend",
                        "branch": "sdk-unreal-5.4",
                        "target": target_identity,
                        "inventory_fingerprint": "inv-fp",
                    },
                    "candidates": [
                        {
                            "branch": "sdk-unreal-5.4",
                            "commit": head,
                            "content_fingerprint": "synthetic",
                        }
                    ],
                    "evaluations": {"sdk-unreal-5.4": {"result": "usable"}},
                },
            }
            (parr0t_ws / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            record_sdk_activation(parr0t_ws, runtime_root=REPO_ROOT)

            primary_inv = parr0t_ws / "inputs" / "primary.json"
            independent_inv = parr0t_ws / "inputs" / "independent.json"
            primary_inv.parent.mkdir(parents=True)
            reconciled_inv = {
                **inv_payload,
                "coverage": {
                    **inv_payload["coverage"],
                    "declared_complete": True,
                    "exclusions": [],
                },
            }
            primary_inv.write_text(json.dumps(reconciled_inv), encoding="utf-8")
            ind_payload = {
                **reconciled_inv,
                "method": "unreal-independent-audit",
                "implementation_fingerprint": "v1",
            }
            independent_inv.write_text(json.dumps(ind_payload), encoding="utf-8")
            inv_state = save_inventory_attestation(parr0t_ws, primary_inv, independent_inv)

            segs = [
                Segment(row["id"], row["source"])
                for row in inv_payload["segments"]
            ]
            trows = [
                TranslationResult(segment_id=play_id, source="Play", text="\uc2dc\uc791", status="accepted_unreviewed"),
                TranslationResult(segment_id=quit_id, source="Quit", text="\uc885\ub8cc", status="reviewed"),
            ]
            bound_reviewed = parr0t_ws / "results.json"
            write_results(bound_reviewed, trows)
            update_failure_queue(
                parr0t_ws, segs, trows, inventory_fingerprint=inv_state["primary_fingerprint"]
            )
            completion = completion_attestation(
                segs,
                trows,
                inventory_segments=segs,
                inventory=inv_state,
                runtime={},
                review_required=True,
                target_language="ko",
                language_binding=language_binding(parr0t_ws, config),
                allow_incomplete_artifact=True,
            )
            completion["result_artifact"] = {
                "path": str(bound_reviewed.resolve()),
                "size": bound_reviewed.stat().st_size,
                "sha256": hashlib.sha256(bound_reviewed.read_bytes()).hexdigest(),
            }
            (parr0t_ws / ".game-l10n" / "completion-attestation.json").write_text(
                json.dumps(completion), encoding="utf-8"
            )
            (parr0t_ws / "pack-request.json").write_text(
                json.dumps(
                    {
                        "schema": "parr0t.unreal-5.4.pack/v1",
                        "extraction_root": "extracted",
                        "reviewed_path": "results.json",
                        "project_name": "Fixture",
                        "localization_target": "Game",
                        "target_locale": "ko",
                        "pak_name": "Fixture_ko_P.pak",
                        "path_hash_seed": "0",
                        "compression": "None",
                    }
                ),
                encoding="utf-8",
            )

            # Note: extractor_preparation is required because mode=="extend"; verify it blocks when missing!
            parr0t_env = {**env, "GAME_L10N_WORKDIR": str(parr0t_ws)}
            blocked_prep = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "pack.py"), str(bound_reviewed), str(parr0t_ws / "out_blocked")],
                env=parr0t_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(blocked_prep.returncode, 0)

            # Switch mode to "reuse" (where preparation is not required) and verify full {input} {output} succeeds
            # and records tool-state.json!
            config["sdk_selection"]["decision"]["mode"] = "reuse"
            runtime_binding = json.loads(
                (parr0t_ws / ".game-l10n" / "sdk-activation.json").read_text(encoding="utf-8")
            )["runtime"]
            # Use portable non-git runtime or extend with extractor_preparation? Wait: reuse requires clean git;
            # let's test reuse on a non-git copy or test with preparation_required=False via config override?
            # Actually let's just test that mode=="extend" with valid extractor preparation or clean portable sdk works!
            portable_sdk = root / "portable_sdk"
            (portable_sdk / "src").mkdir(parents=True)
            for item in (SRC_ROOT / "game_l10n").rglob("*.py"):
                dest = portable_sdk / "src" / "game_l10n" / item.relative_to(SRC_ROOT / "game_l10n")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(item.read_bytes())
            # Copy profiles/sdk-unreal-5.4 into portable_sdk too so TOOLS_ROOT works!
            portable_tools = portable_sdk / "profiles" / "sdk-unreal-5.4" / "tools"
            for item in TOOLS_ROOT.rglob("*"):
                if item.is_file():
                    dest = portable_tools / item.relative_to(TOOLS_ROOT)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(item.read_bytes())
            from game_l10n.workspace import _sdk_runtime_binding

            binding = _sdk_runtime_binding(portable_sdk)
            config["sdk_root"] = str(portable_sdk)
            config["sdk_selection"]["candidates"] = [
                {"branch": "sdk-unreal-5.4", "commit": "0" * 40, "content_fingerprint": binding["content_fingerprint"]}
            ]
            (parr0t_ws / "game-l10n.json").write_text(json.dumps(config), encoding="utf-8")
            record_sdk_activation(parr0t_ws, runtime_root=portable_sdk)

            parr0t_out = parr0t_ws / "out_verified"
            parr0t_res = subprocess.run(
                [sys.executable, str(portable_tools / "pack.py"), str(bound_reviewed), str(parr0t_out)],
                env={**parr0t_env, "PYTHONPATH": str(portable_sdk / "src")},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(parr0t_res.returncode, 0, parr0t_res.stderr)
            tool_state = json.loads((parr0t_ws / ".game-l10n" / "tool-state.json").read_text(encoding="utf-8"))
            self.assertEqual(tool_state["pack"]["input_path"], str(bound_reviewed.resolve()))
            self.assertEqual(tool_state["pack"]["output_path"], str(parr0t_out.resolve()))

    def test_profile_selftest_and_manifest_hashes_and_lf_endings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run(
                [sys.executable, str(TOOLS_ROOT / "selftest.py")],
                cwd=directory,
                env={**os.environ, "GAME_L10N_WORKDIR": directory},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
        manifest = json.loads((PROFILE_ROOT / "profile.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["profile"], "sdk-unreal-5.4")
        self.assertFalse(manifest["contains_game_data"])
        for entry in manifest["files"]:
            path = TOOLS_ROOT / entry["path"]
            data = path.read_bytes()
            self.assertNotIn(b"\r\n", data, f"CRLF found in {entry['path']}")
            self.assertEqual(len(data), entry["bytes"], f"byte count mismatch for {entry['path']}")
            self.assertEqual(
                hashlib.sha256(data).hexdigest(),
                entry["sha256"],
                f"sha256 mismatch for {entry['path']}",
            )
        joined = json.dumps(manifest).casefold()
        for forbidden in ("game title", "steamapps", "workspace", "dialogue"):
            self.assertNotIn(forbidden, joined)


if __name__ == "__main__":
    unittest.main()
