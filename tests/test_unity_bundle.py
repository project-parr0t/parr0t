from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

import game_l10n.unity.bundle as unity_bundle
from game_l10n.unity.bundle import build_patch_bundle, verify_patch_bundle


class UnityBundleTests(unittest.TestCase):
    def _write_spec(self, root: Path, files: list[dict[str, str]]) -> Path:
        spec = root / "fixture-spec.json"
        spec.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "package": {"id": "fixture.localization", "version": "1.0.0"},
                    "install": {"root": "Mods", "directory": "FixtureLocalization"},
                    "files": files,
                }
            ),
            encoding="utf-8",
        )
        return spec

    def test_builds_deterministic_verified_sidecar_archive(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "build").mkdir()
            (root / "build" / "Fixture.Mod.dll").write_bytes(b"fixture-assembly")
            (root / "build" / "fixture-runtime.json").write_text("{}\n", encoding="utf-8")
            spec = self._write_spec(
                root,
                [
                    {"source": "build/Fixture.Mod.dll", "destination": "Fixture.Mod.dll", "role": "entry_assembly"},
                    {"source": "build/fixture-runtime.json", "destination": "fixture-runtime.json", "role": "localization_payload"},
                ],
            )
            first = root / "first.zip"
            second = root / "second.zip"
            first_result = build_patch_bundle(spec, root, first)
            second_result = build_patch_bundle(spec, root, second)
            verified = verify_patch_bundle(first, Path(first_result["manifest"]))
            first_bytes = first.read_bytes()
            second_bytes = second.read_bytes()
            with zipfile.ZipFile(first) as archive:
                names = archive.namelist()

        self.assertEqual(first_bytes, second_bytes)
        self.assertEqual(verified["files"], 2)
        self.assertEqual(
            names,
            [
                "Mods/FixtureLocalization/Fixture.Mod.dll",
                "Mods/FixtureLocalization/fixture-runtime.json",
            ],
        )

    def test_rejects_player_runtime_assembly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Fixture.Mod.dll").write_bytes(b"fixture")
            (root / "Assembly-CSharp.dll").write_bytes(b"fixture-runtime")
            spec = self._write_spec(
                root,
                [
                    {"source": "Fixture.Mod.dll", "destination": "Fixture.Mod.dll", "role": "entry_assembly"},
                    {"source": "Assembly-CSharp.dll", "destination": "Assembly-CSharp.dll", "role": "dependency"},
                ],
            )
            with self.assertRaises(ValueError):
                build_patch_bundle(spec, root, root / "fixture.zip")

    def test_rejects_spoofed_zip_header_without_unbounded_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_path = root / "spoofed.zip"
            member_name = "Mods/FixtureLocalization/Fixture.Mod.dll"
            payload = b"".join(
                hashlib.sha256(f"chunk-{i}".encode("ascii")).digest() for i in range(512)
            )
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(member_name, payload)
            manifest_path = root / "spoofed.zip.manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "package": {"id": "fixture.localization", "version": "1.0.0"},
                        "archive": archive_path.name,
                        "archive_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
                        "files": [
                            {
                                "path": member_name,
                                "role": "entry_assembly",
                                "bytes": 64,
                                "sha256": hashlib.sha256(payload[:64]).hexdigest(),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            read_sizes: list[int] = []
            original_open = zipfile.ZipFile.open
            original_infolist = zipfile.ZipFile.infolist

            class RecordingReader:
                def __init__(self, inner):
                    self._inner = inner

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *args):
                    return self._inner.__exit__(*args)

                def read(self, size=-1):
                    read_sizes.append(size)
                    return self._inner.read(size)

            def spoofed_infolist(zf):
                members = original_infolist(zf)
                for member in members:
                    member.file_size = 100
                    member.CRC = zlib.crc32(payload[:100])
                return members

            def wrapped_open(zf, name, mode="r", pwd=None, *, force_zip64=False):
                return RecordingReader(original_open(zf, name, mode=mode, pwd=pwd, force_zip64=force_zip64))

            with patch.object(unity_bundle, "MAX_UNCOMPRESSED_BYTES", 128), patch.object(
                zipfile.ZipFile, "infolist", spoofed_infolist
            ), patch.object(zipfile.ZipFile, "open", wrapped_open):
                with self.assertRaisesRegex(ValueError, "digest mismatch|size limit"):
                    verify_patch_bundle(archive_path, manifest_path)

            self.assertEqual(read_sizes, [65])

    def test_rejects_output_that_would_overwrite_a_staged_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "fixture.zip"
            output.write_bytes(b"fixture-assembly")
            spec = self._write_spec(
                root,
                [
                    {"source": "fixture.zip", "destination": "Fixture.Mod.dll", "role": "entry_assembly"},
                ],
            )
            with self.assertRaises(ValueError):
                build_patch_bundle(spec, root, output)

    def test_rejects_drive_relative_archive_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Fixture.Mod.dll").write_bytes(b"fixture")
            spec = root / "fixture-spec.json"
            spec.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "package": {"id": "fixture.localization", "version": "1.0.0"},
                        "install": {"root": "C:Fixture", "directory": "FixtureLocalization"},
                        "files": [
                            {"source": "Fixture.Mod.dll", "destination": "Fixture.Mod.dll", "role": "entry_assembly"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                build_patch_bundle(spec, root, root / "fixture.zip")

    def test_rejects_spoofed_zip_header_without_unbounded_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_path = root / "spoofed.zip"
            member_name = "Mods/FixtureLocalization/Fixture.Mod.dll"
            payload = b"".join(
                hashlib.sha256(f"chunk-{i}".encode("ascii")).digest() for i in range(512)
            )
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(member_name, payload)
            manifest_path = root / "spoofed.zip.manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "package": {"id": "fixture.localization", "version": "1.0.0"},
                        "archive": archive_path.name,
                        "archive_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
                        "files": [
                            {
                                "path": member_name,
                                "role": "entry_assembly",
                                "bytes": 64,
                                "sha256": hashlib.sha256(payload[:64]).hexdigest(),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            read_sizes: list[int] = []
            original_open = zipfile.ZipFile.open
            original_infolist = zipfile.ZipFile.infolist

            class RecordingReader:
                def __init__(self, inner):
                    self._inner = inner

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *args):
                    return self._inner.__exit__(*args)

                def read(self, size=-1):
                    read_sizes.append(size)
                    return self._inner.read(size)

            def spoofed_infolist(zf):
                members = original_infolist(zf)
                for member in members:
                    member.file_size = 100
                    member.CRC = zlib.crc32(payload[:100])
                return members

            def wrapped_open(zf, name, mode="r", pwd=None, *, force_zip64=False):
                return RecordingReader(original_open(zf, name, mode=mode, pwd=pwd, force_zip64=force_zip64))

            with patch.object(unity_bundle, "MAX_UNCOMPRESSED_BYTES", 128), patch.object(
                zipfile.ZipFile, "infolist", spoofed_infolist
            ), patch.object(zipfile.ZipFile, "open", wrapped_open):
                with self.assertRaisesRegex(ValueError, "digest mismatch|size limit"):
                    verify_patch_bundle(archive_path, manifest_path)

            self.assertEqual(read_sizes, [65])


if __name__ == "__main__":
    unittest.main()
