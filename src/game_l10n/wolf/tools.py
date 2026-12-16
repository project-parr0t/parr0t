from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Sequence

from ..errors import ToolExecutionError
from ..privacy import is_within


def _decode_process_bytes(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def run_checked(command: Sequence[str | Path], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    argv = [str(part) for part in command]
    if not argv:
        raise ValueError("command must not be empty")
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            text=False,
            capture_output=True,
            shell=False,
            check=False,
        )
    except OSError as exc:
        raise ToolExecutionError(f"Could not start tool: {exc}") from exc
    stdout = _decode_process_bytes(completed.stdout)
    stderr = _decode_process_bytes(completed.stderr)
    result = subprocess.CompletedProcess(argv, completed.returncode, stdout, stderr)
    if result.returncode != 0:
        message = (result.stderr or result.stdout)[-4000:]
        raise ToolExecutionError(f"Tool exited {result.returncode}: {message}")
    return result


def decompile_runtime_scripts(
    wolfdawn_command: Sequence[str | Path],
    data_root: Path,
    output_root: Path,
) -> dict[str, Path]:
    """Decompile CommonEvent.dat and every map into WScript for deterministic audits."""
    output_root.mkdir(parents=True, exist_ok=True)
    scripts: dict[str, Path] = {}
    common_source = data_root / "BasicData" / "CommonEvent.dat"
    if not common_source.is_file():
        raise FileNotFoundError(f"Missing WOLF common event data: {common_source}")
    common_output = output_root / "CommonEvent.dat.wscript"
    run_checked([*wolfdawn_command, "decompile", common_source, "-o", common_output])
    scripts["CommonEvent.dat"] = common_output
    map_root = data_root / "MapData"
    if not map_root.is_dir():
        raise FileNotFoundError(f"Missing WOLF map data directory: {map_root}")
    for source in sorted(map_root.glob("*.mps")):
        output = output_root / f"{source.name}.wscript"
        run_checked([*wolfdawn_command, "decompile", source, "-o", output])
        scripts[source.name] = output
    return scripts


def _safe_archive_component(name: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or ":" in name
        or Path(name).name != name
    ):
        raise ValueError(f"Unsafe WOLF archive name: {name!r}")
    return name


def pack_pro_archives(
    packer_command: Sequence[str | Path],
    built_data_root: Path,
    key_archive: Path,
    output_dir: Path,
    *,
    archive_names: Iterable[str] = ("BasicData", "MapData", "Text_Script"),
) -> list[Path]:
    """Pack all WOLF Pro replacement archives with the same Game.wolf-derived scheme.

    The external packer contract is ``pack <directory> <output.wolf> <Game.wolf>``.
    No packer binary or game-derived key is distributed with this SDK.
    """
    if not key_archive.is_file():
        raise FileNotFoundError(f"Missing WOLF Pro key archive: {key_archive}")
    built_root = built_data_root.resolve()
    out_root = output_dir.resolve()
    names = tuple(_safe_archive_component(name) for name in archive_names)
    if not names:
        raise ValueError("archive_names must not be empty")
    source_dirs: dict[str, Path] = {}
    for name in names:
        source_dir = (built_root / name).resolve()
        if not is_within(source_dir, built_root) or not source_dir.is_dir():
            raise FileNotFoundError(f"Missing build directory: {built_data_root / name}")
        source_dirs[name] = source_dir
    out_root.mkdir(parents=True, exist_ok=True)
    staged_archives: list[tuple[Path, Path]] = []
    with tempfile.TemporaryDirectory(prefix="game-l10n-wolf-pack-") as temporary:
        stage = Path(temporary)
        for name in names:
            archive = stage / f"{name}.wolf"
            run_checked([*packer_command, "pack", source_dirs[name], archive, key_archive])
            if not archive.is_file() or archive.stat().st_size == 0:
                raise ToolExecutionError(f"Packer did not create a non-empty archive: {archive.name}")
            destination = (out_root / archive.name).resolve()
            if not is_within(destination, out_root):
                raise ValueError(f"Unsafe archive destination: {destination}")
            staged_archives.append((archive, destination))
        results: list[Path] = []
        for archive, destination in staged_archives:
            temp_dest = out_root / f".{destination.name}.tmp"
            shutil.copy2(archive, temp_dest)
            temp_dest.replace(destination)
            results.append(destination)
    return results
