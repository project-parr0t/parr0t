from __future__ import annotations

import re
import struct
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


UNITY_VERSION_RE = re.compile(rb"20\d{2}\.\d+\.\d+[abfp]\d+")
IL2CPP_METADATA_MAGIC = 0xFAB11BAF


@dataclass(slots=True, frozen=True)
class UnityInstallation:
    game_root: Path
    data_root: Path
    managed_root: Path
    metadata_path: Path | None
    metadata_version: int | None
    unity_version: str
    backend: str
    capabilities: dict[str, bool]
    loader_roots: tuple[str, ...]

    @property
    def unity_series(self) -> str:
        match = re.match(r"^(\d{4}\.\d+)", self.unity_version)
        return match.group(1) if match else "unknown"

    @property
    def supports_managed_mod_build(self) -> bool:
        return (
            self.backend == "mono"
            and self.unity_series == "2021.3"
            and self.capabilities.get("assembly_csharp", False)
            and self.capabilities.get("unity_core", False)
        )

    @property
    def supports_il2cpp_interop(self) -> bool:
        return (
            self.backend == "il2cpp"
            and self.unity_series == "2021.3"
            and self.metadata_version is not None
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["game_root"] = str(self.game_root)
        payload["data_root"] = str(self.data_root)
        payload["managed_root"] = str(self.managed_root)
        payload["metadata_path"] = str(self.metadata_path) if self.metadata_path else None
        payload["unity_series"] = self.unity_series
        payload["supports_managed_mod_build"] = self.supports_managed_mod_build
        payload["supports_il2cpp_interop"] = self.supports_il2cpp_interop
        return payload


def read_il2cpp_metadata_version(metadata_path: Path) -> int:
    with metadata_path.open("rb") as handle:
        header = handle.read(8)
    if len(header) != 8:
        raise ValueError("IL2CPP metadata header is truncated")
    magic, version = struct.unpack("<II", header)
    if magic != IL2CPP_METADATA_MAGIC:
        raise ValueError("IL2CPP metadata header has an invalid magic value")
    if version <= 0:
        raise ValueError("IL2CPP metadata header has an invalid version")
    return version


def _read_c_string(buffer: bytes, offset: int, max_length: int = 64) -> bytes | None:
    if offset < 0 or offset >= len(buffer):
        return None
    end = buffer.find(b"\x00", offset, min(len(buffer), offset + max_length))
    if end < 0:
        return None
    return buffer[offset:end]


def _read_header_unity_version(candidate: Path) -> str | None:
    with candidate.open("rb") as handle:
        header = handle.read(512)
    sig = _read_c_string(header, 0, 32)
    if sig in {b"UnityFS", b"UnityWeb", b"UnityRaw"}:
        pos = len(sig) + 1 + 4
        player = _read_c_string(header, pos, 64)
        if player is not None:
            engine = _read_c_string(header, pos + len(player) + 1, 64)
            if engine is not None and UNITY_VERSION_RE.fullmatch(engine):
                return engine.decode("ascii")
    if len(header) >= 20:
        _, _, version, _ = struct.unpack_from(">IIII", header, 0)
        if 9 <= version <= 100:
            offset = 48 if version >= 22 else 20
            raw_version = _read_c_string(header, offset, 64)
            if raw_version is not None and UNITY_VERSION_RE.fullmatch(raw_version):
                return raw_version.decode("ascii")
    return None


def _read_unity_version(data_root: Path) -> str:
    candidates = [
        data_root / "globalgamemanagers",
        data_root / "data.unity3d",
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        version = _read_header_unity_version(candidate)
        if version is not None:
            return version
    for candidate in candidates:
        if not candidate.is_file():
            continue
        with candidate.open("rb") as handle:
            sample = handle.read(8 * 1024 * 1024)
        match = UNITY_VERSION_RE.search(sample)
        if match:
            return match.group(0).decode("ascii")
    return "unknown"


def _find_data_root(game_root: Path) -> Path:
    candidates = sorted(
        path
        for path in game_root.iterdir()
        if path.is_dir() and path.name.casefold().endswith("_data")
    )
    if not candidates:
        data_dir = game_root / "Data"
        if data_dir.is_dir() and any(
            (data_dir / marker).exists()
            for marker in ("Managed", "il2cpp_data", "globalgamemanagers", "data.unity3d")
        ):
            return data_dir
        raise FileNotFoundError("No Unity *_Data directory was found")
    if len(candidates) == 1:
        return candidates[0]

    executable_stems = {
        path.stem.casefold()
        for path in game_root.iterdir()
        if path.is_file()
        and (
            path.suffix.casefold() in {".exe", ".x86_64", ".x86", ".bin"}
            or (not path.suffix and path.name != "UnityPlayer")
        )
    }
    matched = [path for path in candidates if path.name[:-5].casefold() in executable_stems]
    if len(matched) == 1:
        return matched[0]
    raise ValueError("Multiple Unity data directories were found; use a root containing one player build")


def discover_unity_installation(game_root: Path) -> UnityInstallation:
    game_root = game_root.resolve()
    if not game_root.is_dir():
        raise FileNotFoundError(game_root)
    data_root = _find_data_root(game_root)
    managed_root = data_root / "Managed"
    il2cpp_natives = (
        game_root / "GameAssembly.dll",
        game_root / "GameAssembly.so",
        game_root / "libil2cpp.so",
        game_root / "GameAssembly.dylib",
        data_root / "Native" / "libil2cpp.so",
    )
    metadata_candidates = (
        data_root / "il2cpp_data" / "Metadata" / "global-metadata.dat",
        data_root / "Managed" / "Metadata" / "global-metadata.dat",
        game_root / "Data" / "Managed" / "Metadata" / "global-metadata.dat",
    )
    metadata_path = next((path for path in metadata_candidates if path.is_file()), None)
    metadata_version = read_il2cpp_metadata_version(metadata_path) if metadata_path is not None else None
    il2cpp = any(path.is_file() for path in il2cpp_natives) and (
        (data_root / "il2cpp_data").is_dir() or metadata_path is not None
    )
    harmony_dirs = (
        (game_root / "BepInEx" / "core", game_root / "MelonLoader", game_root / "MelonLoader" / "net6")
        if il2cpp
        else (
            managed_root,
            game_root / "BepInEx" / "core",
            game_root / "MelonLoader",
            game_root / "MelonLoader" / "net6",
        )
    )
    has_harmony = any(
        (loader_dir / name).is_file()
        for loader_dir in harmony_dirs
        for name in ("0Harmony.dll", "HarmonyX.dll")
    )
    if il2cpp:
        capabilities = {
            "assembly_csharp": False,
            "unity_core": False,
            "unity_localization": False,
            "textmeshpro": False,
            "addressables": False,
            "harmony": has_harmony,
            "il2cpp_metadata": metadata_version is not None,
        }
    else:
        capabilities = {
            "assembly_csharp": (managed_root / "Assembly-CSharp.dll").is_file(),
            "unity_core": (managed_root / "UnityEngine.CoreModule.dll").is_file(),
            "unity_localization": (managed_root / "Unity.Localization.dll").is_file(),
            "textmeshpro": (managed_root / "Unity.TextMeshPro.dll").is_file(),
            "addressables": (managed_root / "Unity.Addressables.dll").is_file(),
            "harmony": has_harmony,
            "il2cpp_metadata": False,
        }
    loader_candidates: tuple[tuple[str, Path | None], ...] = (
        ("MelonLoader/Mods", game_root / "Mods" if (game_root / "MelonLoader").is_dir() else None),
        ("Mods", game_root / "Mods"),
        ("BepInEx/plugins", game_root / "BepInEx" / "plugins"),
    )
    seen_loader_paths: set[Path] = set()
    deduped_loaders: list[str] = []
    for label, path in loader_candidates:
        if path is not None and path.is_dir():
            resolved = path.resolve()
            if resolved not in seen_loader_paths:
                seen_loader_paths.add(resolved)
                deduped_loaders.append(label)
    loader_roots = tuple(deduped_loaders)
    return UnityInstallation(
        game_root=game_root,
        data_root=data_root,
        managed_root=managed_root,
        metadata_path=metadata_path,
        metadata_version=metadata_version,
        unity_version=_read_unity_version(data_root),
        backend="il2cpp" if il2cpp else "mono",
        capabilities=capabilities,
        loader_roots=loader_roots,
    )
