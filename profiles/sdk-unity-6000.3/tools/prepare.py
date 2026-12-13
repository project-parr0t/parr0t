"""Stage synthetic extractor proofs; Core owns executing/admitting their results."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

FORMATS = {
    "managed-cli": ["managed-literals"],
    "dotnet-resources": ["managed-resources"],
    "unity-serialized-v22": ["serialized-fields", "textasset-tables", "tmp-dynamic-fallback"],
    "unityfs": ["serialized-fields", "textasset-tables", "tmp-dynamic-fallback"],
    "addressables-catalog-bin": ["addressables-catalog-rehash"],
    "windows-pe-resources": ["native-resources"],
    "windows-pe-display-calls": ["native-display-dependencies"],
    "unity-app-info": ["app-info"],
}
COMMON = ["independent-physical-bindings", "safe-roundtrip"]
_SYNTHETIC_MANAGED_TYPES = {
    "Assembly-CSharp::Synthetic.SyntheticScript": {
        "base": {"kind": "named", "assembly": "UnityEngine.CoreModule", "name": "UnityEngine.MonoBehaviour"},
        "fields": [],
    }
}


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n"


def _expected_tmp_dynamic():
    return {
        "dynamic_fallback_mode": 1,
        "fallback_appended": True,
        "new_objects_count": 4,
        "roundtrip": True,
        "unrelated_preserved": True,
    }


def _fixtures():
    from unity_addressables import build_synthetic_catalog_bin
    from unity_managed_fixture import build_fixture, build_native_fixture
    from unity_native_fixture import SOURCE_RESOURCE, build_resource_fixture
    from unity_objects_fixture import (
        EXPECTED_STRINGS,
        build_bundle_fixture,
        build_fixture as objects,
        build_tmp_dynamic_fixture,
    )
    bundle_raw = build_bundle_fixture()
    catalog_raw = build_synthetic_catalog_bin([
        ("synthetic/main", "Assets/Synthetic/bundle.bundle", bundle_raw),
    ])
    return {
        "managed-cli": [(
            "managed-cli",
            "synthetic.bin",
            build_fixture(),
            {"sources": ["SYNTHETIC SOURCE", "SYNTHETIC SOURCE", "SYNTHETIC SOURCE", "SYNTHETIC OTHER"],
             "independent": True, "roundtrip": True, "unique_bindings": True},
        )],
        "dotnet-resources": [(
            "dotnet-resources",
            "synthetic.bin",
            build_fixture(),
            {"sources": ["SYNTHETIC RESOURCE", "SYNTHETIC RESOURCE OTHER"],
             "independent": True, "roundtrip": True, "unique_bindings": True},
        )],
        "unity-serialized-v22": [
            (
                "unity-serialized-v22",
                "synthetic.bin",
                objects(),
                {"sources": EXPECTED_STRINGS, "independent": True, "roundtrip": True, "unique_bindings": True},
            ),
            (
                "tmp-dynamic-fallback-v22",
                "tmp-dynamic.bin",
                build_tmp_dynamic_fixture(bundle=False),
                _expected_tmp_dynamic(),
            ),
        ],
        "unityfs": [
            (
                "unityfs",
                "synthetic.bin",
                bundle_raw,
                {"sources": EXPECTED_STRINGS, "independent": True, "roundtrip": True, "unique_bindings": True},
            ),
            (
                "tmp-dynamic-fallback-unityfs",
                "tmp-dynamic.bin",
                build_tmp_dynamic_fixture(bundle=True),
                _expected_tmp_dynamic(),
            ),
        ],
        "addressables-catalog-bin": [(
            "addressables-catalog-bin",
            "synthetic.bin",
            catalog_raw,
            {"bundles": ["Assets/Synthetic/bundle.bundle"],
             "independent": True, "rehash_verified": True, "roundtrip": True, "unique_bindings": True},
        )],
        "windows-pe-resources": [(
            "windows-pe-resources",
            "synthetic.bin",
            build_resource_fixture(),
            {"sources": [SOURCE_RESOURCE, SOURCE_RESOURCE] + [""] * 14,
             "independent": True, "roundtrip": True, "unique_bindings": True},
        )],
        "windows-pe-display-calls": [(
            "windows-pe-display-calls",
            "synthetic.bin",
            build_native_fixture(),
            {"sources": ["SYNTHETIC NATIVE SOURCE", "SYNTHETIC CAPTION"],
             "independent": True, "roundtrip": True, "unique_bindings": True},
        )],
        "unity-app-info": [(
            "unity-app-info",
            "app.info",
            b"SYNTHETIC COMPANY\r\nSYNTHETIC PRODUCT\r\nUNOWNED\r\n",
            {"sources": ["SYNTHETIC PRODUCT"],
             "independent": True, "roundtrip": True, "unique_bindings": True},
        )],
    }


def stage(work: Path, dependency_paths: list[str]):
    from game_l10n.workspace import load_config, require_sdk_activation
    config = load_config(work)
    require_sdk_activation(work, config)
    defaults = {
        "required_formats": list(FORMATS),
        "required_capabilities": sorted({item for values in FORMATS.values() for item in values} | set(COMMON)),
        "source_metadata": {"engine": "unity", "version_series": "6000.3", "backend": "mono", "format_requirements": "source-probe-or-public-sdk-contract"},
    }
    requirements = config.get("extractor_requirements") or defaults
    for format_name in requirements["required_formats"]:
        if format_name not in FORMATS:
            raise ValueError("SDK_PREPARATION_FORMAT_UNSUPPORTED")
    available = {item for values in FORMATS.values() for item in values} | set(COMMON)
    if not set(requirements["required_capabilities"]) <= available:
        raise ValueError("SDK_PREPARATION_CAPABILITY_UNSUPPORTED")
    dependencies = [str(Path(path).resolve()) for path in dependency_paths]
    if any(not Path(path).is_dir() for path in dependencies):
        raise ValueError("SDK_DEPENDENCY_PATH_INVALID")
    tools = work / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parent
    for path in source.glob("*.py"):
        target = tools / path.name
        if target.resolve() != path.resolve():
            shutil.copyfile(path, target)
    arguments = [item for path in dependencies for item in ["--dependency-path", path]]
    checks = []
    fixtures = _fixtures()
    for format_name in requirements["required_formats"]:
        directory = work / "fixtures" / "sdk-extractor" / format_name
        directory.mkdir(parents=True, exist_ok=True)
        cases = []
        for case_id, filename, raw, expected_payload in fixtures[format_name]:
            input_path = directory / filename
            expected_name = "expected.json" if len(fixtures[format_name]) == 1 else f"{case_id}.expected.json"
            expected_path = directory / expected_name
            input_path.write_bytes(raw)
            expected_path.write_text(_json(expected_payload), encoding="utf-8")
            cases.append({
                "id": case_id,
                "input_path": input_path.relative_to(work).as_posix(),
                "expected_path": expected_path.relative_to(work).as_posix(),
                "actual_path": ".game-l10n/preparation-output/" + case_id + ".json",
            })
        checks.append({
            "id": format_name,
            "format": format_name,
            "capabilities": sorted(set(FORMATS[format_name] + COMMON) & set(requirements["required_capabilities"])),
            "runner": "tools/prepare.py",
            "arguments": arguments,
            "cases": cases,
        })
    profile = {
        "schema": "parr0t.extractor-preparation-profile.v1",
        **requirements,
        "extractor_paths": [path.relative_to(work).as_posix() for path in sorted(tools.glob("*.py"))],
        "checks": checks,
    }
    (tools / "extractor-preparation.json").write_text(_json(profile), encoding="utf-8")
    if not config.get("extractor_requirements"):
        config["extractor_requirements"] = requirements
        (work / "game-l10n.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "staged_requires_reactivation_and_core_check", "checks": len(checks), "profile": "tools/extractor-preparation.json"}


def _scan(format_name, path, method):
    if format_name in {"managed-cli", "dotnet-resources"}:
        from unity_managed import scan_assembly
        result = scan_assembly(path, "synthetic.bin", method=method)
        kind = "managed_literal" if format_name == "managed-cli" else "managed_resource"
        return [row for row in result["occurrences"] if row["kind"] == kind]
    if format_name in {"unity-serialized-v22", "unityfs"}:
        from unity_objects import scan_serialized
        result = scan_serialized(path, "synthetic.bin", method=method, managed_types=_SYNTHETIC_MANAGED_TYPES)
    elif format_name == "addressables-catalog-bin":
        from unity_addressables import scan_catalog_bin
        result = scan_catalog_bin(path, "synthetic.bin", method=method)
    elif format_name == "windows-pe-display-calls":
        from unity_native_calls import scan_native_dependencies
        result = scan_native_dependencies(path.read_bytes(), "synthetic.bin", method=method)
    else:
        from unity_native import scan_native
        result = scan_native(path, "app.info" if format_name == "unity-app-info" else "synthetic.bin", method=method)
    return result["occurrences"]


def _project(rows):
    from unity_inventory_cache import occurrence_id, source_order
    rows = sorted(rows, key=source_order)
    return [(occurrence_id(row), row["source"]) for row in rows], rows


def _check_tmp_dynamic_case(format_name: str, path: Path) -> dict:
    from unity_objects_fixture import CONTAINER_ENTRY, build_synthetic_sfnt
    from unity_tmp import _font, apply_dynamic_tmp_fallback
    from unity_tmp_wire import Container

    raw = path.read_bytes()
    entry = CONTAINER_ENTRY if format_name == "unityfs" else None
    before = Container(raw, None)
    before_objs = set(before.entries[entry][2])
    before_raw = {oid: before.entries[entry][0][o["offset"]:o["offset"] + o["size"]]
                  for oid, o in before.entries[entry][2].items() if oid != 6}
    sfnt = build_synthetic_sfnt()
    rebuilt = apply_dynamic_tmp_fallback(
        raw,
        (entry, 6),
        ((entry, 1), (entry, 6), (entry, 3), (entry, 2)),
        sfnt,
        ("SyntheticFallback", "Regular"),
        "SYNTHETIC_FALLBACK",
    )
    after = Container(rebuilt, None)
    after_objs = after.entries[entry][2]
    new_ids = sorted(set(after_objs) - before_objs)
    created = _font(after, (entry, new_ids[-1]))
    target = _font(after, (entry, 6))
    unrelated_ok = all(
        after.entries[entry][0][after_objs[oid]["offset"]:after_objs[oid]["offset"] + after_objs[oid]["size"]] == raw_bytes
        for oid, raw_bytes in before_raw.items()
    )
    return {
        "dynamic_fallback_mode": created.mode,
        "fallback_appended": (entry, new_ids[-1]) in target.children,
        "new_objects_count": len(new_ids),
        "roundtrip": (
            created.value["m_FaceInfo"]["m_FamilyName"] == "SyntheticFallback"
            and created.value["m_FaceInfo"]["m_UnitsPerEM"] == 1000
            and len(created.atlases) == 1
        ),
        "unrelated_preserved": unrelated_ok,
    }


def _check_catalog_case(path: Path) -> dict:
    import hashlib
    import zlib
    import unity_raw as raw_reader
    from unity_addressables import parse_catalog_bin, rehash_catalog_bin
    from unity_objects import patch_serialized
    from unity_objects_fixture import CONTAINER_ENTRY, build_bundle_fixture

    original_raw = path.read_bytes()
    primary_proj, rows = _project(_scan("addressables-catalog-bin", path, "primary"))
    indep_proj, _ = _project(_scan("addressables-catalog-bin", path, "independent"))
    parsed = parse_catalog_bin(original_raw, method="primary")
    bundle_orig = build_bundle_fixture()
    iid = parsed["bundles"][0]["internal_id"]
    patched_bundle = patch_serialized(
        bundle_orig,
        [{"file": "synthetic.bin",
          "location": {"container_entry": CONTAINER_ENTRY, "object_id": 1, "field_path": ["m_Text"]},
          "source": "SOURCE_TEXT",
          "target": "SYNTHETIC TARGET"}],
        managed_types=_SYNTHETIC_MANAGED_TYPES,
    )
    rehashed, updated = rehash_catalog_bin(original_raw, {iid: patched_bundle})
    rehashed_parsed = parse_catalog_bin(rehashed, method="independent")
    expected_crc = zlib.crc32(raw_reader.bundle(patched_bundle)["payload"]) & 0xFFFFFFFF
    expected_hash = hashlib.md5(patched_bundle).hexdigest()
    rehash_ok = (
        len(updated) == 1
        and rehashed != original_raw
        and rehashed_parsed["bundles"][0]["crc"] == expected_crc
        and rehashed_parsed["bundles"][0]["bundle_size"] == len(patched_bundle)
        and rehashed_parsed["bundles"][0]["hash128"] == expected_hash
    )
    restored, _ = rehash_catalog_bin(rehashed, {iid: bundle_orig})
    return {
        "bundles": [row["source"] for row in rows],
        "independent": primary_proj == indep_proj,
        "rehash_verified": rehash_ok,
        "roundtrip": restored == original_raw,
        "unique_bindings": len({key for key, _ in primary_proj}) == len(primary_proj),
    }


def check_case(format_name, path, *, case_id=None):
    from unity_inventory_cache import occurrence_id
    from unity_managed import patch_assembly
    from unity_native import patch_native
    from unity_native_calls import patch_native_literals
    from unity_objects import patch_serialized

    if case_id and case_id.startswith("tmp-dynamic-fallback"):
        return _check_tmp_dynamic_case(format_name, path)
    if format_name == "addressables-catalog-bin":
        return _check_catalog_case(path)

    original, rows = _project(_scan(format_name, path, "primary"))
    independent, _ = _project(_scan(format_name, path, "independent"))
    if not rows:
        raise ValueError("SDK_SYNTHETIC_EXPECTED_TARGET_MISSING")

    if format_name in {"unity-serialized-v22", "unityfs"}:
        # Select one native field, one JSON table cell, one ManagedText cell, and one SerializeReference string.
        selected_rows = []
        for matcher in (
            lambda r: r["location"].get("field_path") == ["m_Text"],
            lambda r: r["location"].get("parser") == "json" and r["source"] == "TABLE_TEXT",
            lambda r: r["location"].get("parser") == "managed_text" and r["source"] == "MANAGED_TEXT_SOURCE",
            lambda r: r["location"].get("field_path") == ["references", "RefIds", 0, "data", "text"],
        ):
            selected_rows.append(next(r for r in rows if matcher(r)))
        patch = lambda raw, reps: patch_serialized(raw, reps, managed_types=_SYNTHETIC_MANAGED_TYPES)
    else:
        selected_rows = [next(row for row in rows if row["source"])]
        if format_name in {"managed-cli", "dotnet-resources"}:
            patch = patch_assembly
        elif format_name == "windows-pe-display-calls":
            patch = patch_native_literals
        else:
            patch = lambda raw, replacements: patch_native(raw, replacements, app_info=format_name == "unity-app-info")

    replacements = [
        {"file": row["file"], "location": row["location"], "source": row["source"], "target": f"SYNTHETIC TARGET {idx}"}
        if len(selected_rows) > 1
        else {"file": row["file"], "location": row["location"], "source": row["source"], "target": "SYNTHETIC TARGET"}
        for idx, row in enumerate(selected_rows)
    ]
    selected_targets = {occurrence_id(row): rep["target"] for row, rep in zip(selected_rows, replacements)}
    original_sources = {occurrence_id(row): row["source"] for row in selected_rows}

    from unity_objects import _replace_tables
    parent_table_reps = {}
    for row, rep in zip(selected_rows, replacements):
        if "parser_path" in row["location"]:
            pkey = (row["location"].get("container_entry"), row["location"]["object_id"], tuple(row["location"]["field_path"]))
            parent_table_reps.setdefault(pkey, []).append(rep)
    parent_expected = {}
    if parent_table_reps:
        for row in rows:
            if "parser_path" not in row["location"] and "object_id" in row["location"]:
                pkey = (row["location"].get("container_entry"), row["location"]["object_id"], tuple(row["location"]["field_path"]))
                if pkey in parent_table_reps:
                    parent_expected[occurrence_id(row)] = _replace_tables(row["source"], parent_table_reps[pkey])

    raw = path.read_bytes()
    rebuilt = patch(raw, replacements)
    with tempfile.TemporaryDirectory(prefix="sdk-preparation-roundtrip-") as directory:
        target = Path(directory) / path.name
        target.write_bytes(rebuilt)
        actual, changed_rows = _project(_scan(format_name, target, "primary"))
        expected_changed = [(key, selected_targets.get(key, parent_expected.get(key, text))) for key, text in original]
        restore_reps = [
            {"file": row["file"], "location": row["location"], "source": row["source"], "target": original_sources[occurrence_id(row)]}
            for row in changed_rows if occurrence_id(row) in selected_targets
        ]
        restored = patch(rebuilt, restore_reps)
        target.write_bytes(restored)
        restored_rows, _ = _project(_scan(format_name, target, "independent"))
    return {
        "sources": [text for _, text in original],
        "independent": original == independent,
        "roundtrip": actual == expected_changed and restored_rows == original,
        "unique_bindings": len({key for key, _ in original}) == len(original),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--dependency-path", action="append", default=[])
    parser.add_argument("--preparation-request", type=Path)
    parser.add_argument("--preparation-result", type=Path)
    args = parser.parse_args()
    if args.preparation_request:
        # Isolated check mode: only explicitly selected dependency roots and the
        # standard library participate, never ambient site-packages.
        sys.path[:] = [str(Path(__file__).resolve().parent)] + [str(Path(path).resolve()) for path in args.dependency_path] + [path for path in sys.path if "site-packages" not in path.lower() and "dist-packages" not in path.lower()]
        request = json.loads(args.preparation_request.read_text(encoding="utf-8"))
        if request.get("schema") != "parr0t.extractor-preparation-request.v1" or not args.preparation_result:
            raise ValueError("SDK_PREPARATION_REQUEST_INVALID")
        work = args.preparation_request.resolve()
        while work.parent != work and not (work / "game-l10n.json").is_file():
            work = work.parent
        if not (work / "game-l10n.json").is_file():
            raise ValueError("SDK_PREPARATION_WORKSPACE_MISSING")
        check = request["check"]
        for case in check["cases"]:
            output = (work / case["actual_path"]).resolve()
            if not output.is_relative_to(work):
                raise ValueError("SDK_PREPARATION_OUTPUT_OUTSIDE_WORKSPACE")
            actual = check_case(check["format"], work / case["input_path"], case_id=case["id"])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(_json(actual), encoding="utf-8")
        args.preparation_result.write_text(_json({"schema": "parr0t.extractor-preparation-check.v1", "request_id": request["request_id"], "cases": check["cases"]}), encoding="utf-8")
    else:
        if not args.workspace:
            parser.error("--workspace is required when staging")
        print(_json(stage(args.workspace.resolve(), args.dependency_path)), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
