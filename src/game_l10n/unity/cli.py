from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ..extractor_preparation import require_extractor_preparation
from ..privacy import is_within, require_external_workdir
from ..tooling import _require_pack_input_binding, record_verified_pack_artifact
from ..workspace import load_config, require_sdk_activation
from .build import DEFAULT_REFERENCES, build_managed_mod
from .bundle import build_patch_bundle, verify_patch_bundle
from .discovery import discover_unity_installation
from .il2cpp import (
    DEFAULT_BRIDGE_REFERENCES,
    DEFAULT_FRAMEWORK_REFERENCES,
    build_il2cpp_bridge,
    generate_il2cpp_interop,
)
from .payload import compile_runtime_payload


def _sdk_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _workspace(args: argparse.Namespace) -> tuple[Path, dict[str, Any]]:
    work_dir = Path(args.workspace).resolve()
    config = load_config(work_dir)
    sdk_root = Path(config.get("sdk_root") or _sdk_root()).resolve()
    require_external_workdir(work_dir, sdk_root)
    return work_dir, config


def _require_workspace_context(
    args: argparse.Namespace, *, require_preparation: bool = True,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    work_dir, config = _workspace(args)
    activation = require_sdk_activation(work_dir, config)
    if require_preparation:
        require_extractor_preparation(work_dir, config, activation)
    return work_dir, config, activation


def _resolve_pack_input(work_dir: Path, reviewed: str | None, fallback: Path) -> Path:
    if reviewed:
        return _work_path(work_dir, reviewed, must_exist=True)
    completion_path = work_dir / ".game-l10n" / "completion-attestation.json"
    try:
        completion = json.loads(completion_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback
    artifact = completion.get("result_artifact") if isinstance(completion, dict) else None
    path_value = artifact.get("path") if isinstance(artifact, dict) else None
    if not isinstance(path_value, str) or not path_value:
        return fallback
    return Path(path_value)


def _find_il2cpp_game_assembly(game_root: Path, data_root: Path) -> Path:
    candidates = (
        game_root / "GameAssembly.dll",
        game_root / "GameAssembly.so",
        game_root / "libil2cpp.so",
        game_root / "GameAssembly.dylib",
        data_root / "Native" / "libil2cpp.so",
    )
    return next((path for path in candidates if path.is_file()), game_root / "GameAssembly.dll")


def _work_path(work_dir: Path, value: str, *, must_exist: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = work_dir / path
    path = path.resolve()
    if not is_within(path, work_dir):
        raise ValueError(f"Unity work path must stay inside the agent workspace: {path}")
    if must_exist and not path.exists():
        raise FileNotFoundError(path)
    return path


def _source_root(work_dir: Path, config: dict[str, Any], value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = work_dir / path
    path = path.resolve()
    roots = [Path(item).resolve() for item in config.get("game_roots", [])]
    if not any(path == root for root in roots):
        raise ValueError("Unity game root must exactly match a configured read-only game root")
    if not path.is_dir():
        raise FileNotFoundError(path)
    return path


def _managed_root(work_dir: Path, config: dict[str, Any], value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = work_dir / path
    path = path.resolve()
    roots = [Path(item).resolve() for item in config.get("game_roots", [])]
    if not any(is_within(path, root) for root in roots):
        raise ValueError("Managed references must come from a configured read-only game root")
    if not path.is_dir():
        raise FileNotFoundError(path)
    return path


def cmd_discover(args: argparse.Namespace) -> int:
    work_dir, config, _ = _require_workspace_context(args, require_preparation=False)
    installation = discover_unity_installation(_source_root(work_dir, config, args.game_root))
    output = _work_path(work_dir, args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(installation.to_dict(), indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "engine": "unity",
                "series": installation.unity_series,
                "backend": installation.backend,
                "managed_mod_build": installation.supports_managed_mod_build,
                "il2cpp_interop": installation.supports_il2cpp_interop,
                "metadata_version": installation.metadata_version,
                "capabilities": installation.capabilities,
                "loader_roots": len(installation.loader_roots),
                "output": str(output),
            }
        )
    )
    return 0 if (installation.supports_managed_mod_build or installation.supports_il2cpp_interop) else 1


def cmd_compile_payload(args: argparse.Namespace) -> int:
    work_dir, _, _ = _require_workspace_context(args)
    result = compile_runtime_payload(
        _work_path(work_dir, args.segments, must_exist=True),
        _work_path(work_dir, args.reviewed, must_exist=True),
        _work_path(work_dir, args.output),
        work_dir=work_dir,
        locale=args.locale,
        allow_unreviewed=args.allow_unreviewed,
    )
    print(json.dumps(result))
    return 0


def cmd_build_managed(args: argparse.Namespace) -> int:
    work_dir, config, _ = _require_workspace_context(args)
    sources = [_work_path(work_dir, value, must_exist=True) for value in args.source]
    references = list(dict.fromkeys([*DEFAULT_REFERENCES, *args.reference]))
    result = build_managed_mod(
        sources,
        _managed_root(work_dir, config, args.managed_root),
        _work_path(work_dir, args.output),
        reference_names=references,
        defines=args.define,
        dotnet=args.dotnet,
    )
    print(json.dumps(result))
    return 0


def cmd_build_il2cpp(args: argparse.Namespace) -> int:
    work_dir, _, _ = _require_workspace_context(args)
    sources = [_work_path(work_dir, value, must_exist=True) for value in args.source]
    references = list(dict.fromkeys([*DEFAULT_BRIDGE_REFERENCES, *args.reference]))
    framework_references = list(
        dict.fromkeys([*DEFAULT_FRAMEWORK_REFERENCES, *args.framework_reference])
    )
    result = build_il2cpp_bridge(
        sources,
        _work_path(work_dir, args.loader_root, must_exist=True),
        _work_path(work_dir, args.output),
        loader_reference_names=references,
        framework_reference_names=framework_references,
        defines=args.define,
        reference_pack=_work_path(work_dir, args.reference_pack, must_exist=True)
        if args.reference_pack
        else None,
        dotnet=args.dotnet,
    )
    print(json.dumps(result))
    return 0


def cmd_generate_interop(args: argparse.Namespace) -> int:
    work_dir, config, _ = _require_workspace_context(args)
    installation = discover_unity_installation(_source_root(work_dir, config, args.game_root))
    if not installation.supports_il2cpp_interop:
        raise ValueError("The configured player is not a supported Unity 2021.3 IL2CPP layout")
    if installation.metadata_path is None or installation.metadata_version is None:
        raise ValueError("The configured player has no readable IL2CPP metadata header")
    result = generate_il2cpp_interop(
        loader_root=_work_path(work_dir, args.loader_root, must_exist=True),
        game_assembly=_find_il2cpp_game_assembly(installation.game_root, installation.data_root),
        metadata=installation.metadata_path,
        unity_base_libs=_work_path(work_dir, args.unity_base_libs, must_exist=True),
        unity_version=installation.unity_version,
        metadata_version=installation.metadata_version,
        output=_work_path(work_dir, args.output),
        reference_pack=_work_path(work_dir, args.reference_pack, must_exist=True)
        if args.reference_pack
        else None,
        dotnet=args.dotnet,
        timeout_seconds=args.timeout,
    )
    print(json.dumps(result))
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    work_dir, _, _ = _require_workspace_context(args)
    spec_path = _work_path(work_dir, args.spec, must_exist=True)
    output_path = _work_path(work_dir, args.output)
    input_path = _resolve_pack_input(work_dir, getattr(args, "reviewed", None), spec_path)
    _require_pack_input_binding(work_dir, input_path)
    result = build_patch_bundle(
        spec_path,
        work_dir,
        output_path,
    )
    verified = verify_patch_bundle(output_path, Path(result["manifest"]))
    pack_state = record_verified_pack_artifact(
        input_path=input_path,
        output_path=output_path,
        work_dir=work_dir,
        verifier_fingerprint=f"unity-2021.3-bundle:{verified['sha256']}",
    )
    print(json.dumps({**result, "verified": verified, "pack_state": pack_state}))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    work_dir, _, _ = _require_workspace_context(args)
    archive = _work_path(work_dir, args.archive, must_exist=True)
    manifest_value = args.manifest or (str(archive.relative_to(work_dir)) + ".manifest.json")
    result = verify_patch_bundle(
        archive,
        _work_path(work_dir, manifest_value, must_exist=True),
    )
    print(json.dumps(result))
    return 0


def register_unity_parser(subparsers: argparse._SubParsersAction) -> None:
    unity = subparsers.add_parser(
        "unity",
        help="Unity 2021.3 Mono and IL2CPP patch workflow",
    )
    commands = unity.add_subparsers(dest="unity_command", required=True)

    discover = commands.add_parser("discover", help="Inspect a configured Unity player without modifying it")
    discover.add_argument("--workspace", required=True)
    discover.add_argument("--game-root", required=True)
    discover.add_argument("--output", default="reports/unity-discovery.json")
    discover.set_defaults(func=cmd_discover)

    payload = commands.add_parser(
        "compile-payload",
        help="Compile reviewed targets and Unity location metadata into a runtime payload",
    )
    payload.add_argument("--workspace", required=True)
    payload.add_argument("--segments", required=True)
    payload.add_argument("--reviewed", required=True)
    payload.add_argument("--output", required=True)
    payload.add_argument("--locale", required=True)
    payload.add_argument("--allow-unreviewed", action="store_true")
    payload.set_defaults(func=cmd_compile_payload)

    build = commands.add_parser(
        "build-managed",
        help="Build a workspace-only game-loader bridge against read-only Mono references",
    )
    build.add_argument("--workspace", required=True)
    build.add_argument("--managed-root", required=True)
    build.add_argument("--source", action="append", required=True)
    build.add_argument("--reference", action="append", default=[])
    build.add_argument("--define", action="append", default=[])
    build.add_argument("--output", required=True)
    build.add_argument("--dotnet", default="dotnet")
    build.set_defaults(func=cmd_build_managed)

    interop = commands.add_parser(
        "generate-interop",
        help="Generate IL2CPP interop assemblies offline from read-only player inputs",
    )
    interop.add_argument("--workspace", required=True)
    interop.add_argument("--game-root", required=True)
    interop.add_argument("--loader-root", required=True)
    interop.add_argument("--unity-base-libs", required=True)
    interop.add_argument("--output", required=True)
    interop.add_argument("--reference-pack")
    interop.add_argument("--dotnet", default="dotnet")
    interop.add_argument("--timeout", type=int, default=900)
    interop.set_defaults(func=cmd_generate_interop)

    il2cpp_build = commands.add_parser(
        "build-il2cpp",
        help="Build a workspace-only bridge against BepInEx IL2CPP references",
    )
    il2cpp_build.add_argument("--workspace", required=True)
    il2cpp_build.add_argument("--loader-root", required=True)
    il2cpp_build.add_argument("--source", action="append", required=True)
    il2cpp_build.add_argument("--reference", action="append", default=[])
    il2cpp_build.add_argument("--framework-reference", action="append", default=[])
    il2cpp_build.add_argument("--define", action="append", default=[])
    il2cpp_build.add_argument("--reference-pack")
    il2cpp_build.add_argument("--output", required=True)
    il2cpp_build.add_argument("--dotnet", default="dotnet")
    il2cpp_build.set_defaults(func=cmd_build_il2cpp)

    pack = commands.add_parser("pack", help="Create a deterministic sidecar patch ZIP in the workspace")
    pack.add_argument("--workspace", required=True)
    pack.add_argument("--spec", required=True)
    pack.add_argument("--output", required=True)
    pack.add_argument("--reviewed")
    pack.set_defaults(func=cmd_pack)

    verify = commands.add_parser("verify", help="Verify patch contents and digests without installing it")
    verify.add_argument("--workspace", required=True)
    verify.add_argument("--archive", required=True)
    verify.add_argument("--manifest")
    verify.set_defaults(func=cmd_verify)
