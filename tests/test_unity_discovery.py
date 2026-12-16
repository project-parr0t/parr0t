from __future__ import annotations

import tempfile
import struct
import unittest
from pathlib import Path

from game_l10n.unity.discovery import discover_unity_installation, read_il2cpp_metadata_version


class UnityDiscoveryTests(unittest.TestCase):
    def test_discovers_supported_2021_3_mono_layout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "SyntheticPlayer_Data"
            managed = data / "Managed"
            managed.mkdir(parents=True)
            (root / "SyntheticPlayer.exe").write_bytes(b"fixture")
            (data / "globalgamemanagers").write_bytes(b"fixture\x002021.3.45f2\x00")
            for name in (
                "Assembly-CSharp.dll",
                "UnityEngine.CoreModule.dll",
                "Unity.Localization.dll",
                "Unity.TextMeshPro.dll",
                "Unity.Addressables.dll",
                "0Harmony.dll",
            ):
                (managed / name).write_bytes(b"fixture")
            (root / "BepInEx" / "plugins").mkdir(parents=True)

            result = discover_unity_installation(root)

        self.assertEqual(result.unity_version, "2021.3.45f2")
        self.assertEqual(result.unity_series, "2021.3")
        self.assertEqual(result.backend, "mono")
        self.assertTrue(result.supports_managed_mod_build)
        self.assertTrue(result.capabilities["unity_localization"])
        self.assertEqual(result.loader_roots, ("BepInEx/plugins",))

    def test_discovers_supported_2021_3_il2cpp_layout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "FixturePlayer_Data"
            (data / "il2cpp_data").mkdir(parents=True)
            metadata = data / "il2cpp_data" / "Metadata" / "global-metadata.dat"
            metadata.parent.mkdir()
            metadata.write_bytes(struct.pack("<II", 0xFAB11BAF, 31) + b"fixture")
            (root / "GameAssembly.dll").write_bytes(b"fixture")
            (data / "globalgamemanagers").write_bytes(b"2021.3.1f1")

            result = discover_unity_installation(root)

        self.assertEqual(result.backend, "il2cpp")
        self.assertFalse(result.supports_managed_mod_build)
        self.assertTrue(result.supports_il2cpp_interop)
        self.assertEqual(result.metadata_version, 31)

    def test_rejects_invalid_il2cpp_metadata_header(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / "global-metadata.dat"
            metadata.write_bytes(struct.pack("<II", 0xDEADBEEF, 31))
            with self.assertRaises(ValueError):
                read_il2cpp_metadata_version(metadata)

    def test_rejects_truncated_il2cpp_metadata_header(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / "global-metadata.dat"
            metadata.write_bytes(b"fixture")
            with self.assertRaises(ValueError):
                read_il2cpp_metadata_version(metadata)

    def test_discovers_non_windows_il2cpp_layouts_and_isolates_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "FixturePlayer_Data"
            managed = data / "Managed"
            managed.mkdir(parents=True)
            (managed / "Assembly-CSharp.dll").write_bytes(b"stale-mono")
            metadata = data / "il2cpp_data" / "Metadata" / "global-metadata.dat"
            metadata.parent.mkdir(parents=True)
            metadata.write_bytes(struct.pack("<II", 0xFAB11BAF, 31) + b"fixture")
            (root / "libil2cpp.so").write_bytes(b"fixture")
            (root / "FixturePlayer.x86_64").write_bytes(b"fixture")
            (data / "globalgamemanagers").write_bytes(b"2021.3.45f2")

            result = discover_unity_installation(root)

        self.assertEqual(result.backend, "il2cpp")
        self.assertTrue(result.supports_il2cpp_interop)
        self.assertFalse(result.supports_managed_mod_build)
        self.assertTrue(result.capabilities["il2cpp_metadata"])
        self.assertFalse(result.capabilities["assembly_csharp"])
        self.assertFalse(result.capabilities["unity_core"])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = root / "Data" / "Managed" / "Metadata" / "global-metadata.dat"
            metadata.parent.mkdir(parents=True)
            metadata.write_bytes(struct.pack("<II", 0xFAB11BAF, 31) + b"fixture")
            (root / "GameAssembly.dylib").write_bytes(b"fixture")
            (root / "Data" / "globalgamemanagers").write_bytes(b"2021.3.12f1")

            mac_result = discover_unity_installation(root)

        self.assertEqual(mac_result.backend, "il2cpp")
        self.assertEqual(mac_result.metadata_path, metadata.resolve())
        self.assertTrue(mac_result.supports_il2cpp_interop)
        self.assertTrue(mac_result.capabilities["il2cpp_metadata"])
        self.assertFalse(mac_result.capabilities["assembly_csharp"])

    def test_deduplicates_melonloader_and_mods_loader_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "FixturePlayer_Data"
            (data / "Managed").mkdir(parents=True)
            (data / "globalgamemanagers").write_bytes(b"2021.3.45f2")
            (root / "MelonLoader").mkdir()
            (root / "Mods").mkdir()
            (root / "BepInEx" / "plugins").mkdir(parents=True)

            result = discover_unity_installation(root)

        self.assertEqual(result.loader_roots, ("MelonLoader/Mods", "BepInEx/plugins"))

    def test_reads_unity_version_from_serialized_and_container_headers_first(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "FixturePlayer_Data"
            (data / "Managed").mkdir(parents=True)
            serialized_header = (
                struct.pack(">IIII", 100, 0, 22, 128)
                + bytes([0, 0, 0, 0])
                + struct.pack(">Iqqq", 100, 200, 128, 0)
                + b"2021.3.45f2\x00"
                + b"2019.4.1f1\x00"
            )
            (data / "globalgamemanagers").write_bytes(serialized_header)
            result = discover_unity_installation(root)
            self.assertEqual(result.unity_version, "2021.3.45f2")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "FixturePlayer_Data"
            (data / "Managed").mkdir(parents=True)
            container_header = (
                b"UnityFS\x00"
                + struct.pack(">I", 7)
                + b"2019.4.0f1\x00"
                + b"2021.3.33f1\x00"
            )
            (data / "data.unity3d").write_bytes(container_header)
            result = discover_unity_installation(root)
            self.assertEqual(result.unity_version, "2021.3.33f1")


if __name__ == "__main__":
    unittest.main()
