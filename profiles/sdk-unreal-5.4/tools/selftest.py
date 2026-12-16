from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from unreal_profile import (
    add_vendor_path,
    apply_reviewed_results,
    build_source_inventory,
    detect_engine_version,
    extract_segments,
    find_game_layout,
    get_workspace,
    load_locmeta,
    load_locres,
    localization_paths,
    require_safe_relative,
    stable_id,
)


def main() -> int:
    add_vendor_path()
    from pylocres import Entry, LocmetaFile, LocmetaVersion, LocresFile, Namespace
    from pylocres.file_io import Reader, Writer

    # 1. Locmeta V0/V1/V2 and non-mutable defaults
    first_meta = LocmetaFile()
    second_meta = LocmetaFile()
    first_meta.compiled_cultures.append("ko")
    assert second_meta.compiled_cultures == ["en"]

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)

        for ver, cultures, ugc in (
            (LocmetaVersion.V0, None, False),
            (LocmetaVersion.V1, ["en", "ko"], False),
            (LocmetaVersion.V2, ["en", "ko"], True),
        ):
            meta_path = root / f"test_v{int(ver)}.locmeta"
            meta = LocmetaFile(
                version=ver,
                native_culture="en",
                native_locres="en/Game.locres",
                compiled_cultures=cultures or [],
                is_ugc=ugc,
            )
            meta.write(str(meta_path))
            reloaded = load_locmeta(meta_path)
            assert reloaded.version == ver
            assert reloaded.native_culture == "en"
            assert reloaded.native_locres == "en/Game.locres"
            if ver == LocmetaVersion.V0:
                assert reloaded.compiled_cultures is None
            else:
                assert reloaded.compiled_cultures == cultures
            assert reloaded.bIsUGC is ugc

        # 2. ANSICHAR lossless decode and Reader EOFError bounds checks
        w = Writer()
        w.int32(4)
        w.write(b"a\xe9b\x00")
        ansi_bytes = w.getvalue()
        w.close()
        r = Reader(ansi_bytes)
        assert r.string() == "a\xe9b"
        r.close()

        r_eof = Reader(b"\x10\x00\x00\x00abc")
        try:
            r_eof.string()
        except EOFError:
            pass
        else:
            raise AssertionError("truncated string did not raise EOFError")
        finally:
            r_eof.close()

        # 3. Locres UTF-16LE, duplicate key/namespace rejection, and extract/apply
        source = root / "fixture.locres"
        segments = root / "segments.jsonl"
        reviewed = root / "reviewed.jsonl"

        locres = LocresFile()
        namespace = Namespace("FIXTURE_NAMESPACE")
        namespace.add(Entry("FIXTURE_KEY", "SOURCE_\uac00_FIXTURE", 1))
        try:
            namespace.add(Entry("FIXTURE_KEY", "DUP", 2))
        except ValueError:
            pass
        else:
            raise AssertionError("duplicate key was silently overwritten")
        locres.add(namespace)
        try:
            locres.add(Namespace("FIXTURE_NAMESPACE"))
        except ValueError:
            pass
        else:
            raise AssertionError("duplicate namespace was silently overwritten")
        locres.write(source)

        count, metadata = extract_segments(source, segments)
        assert count == 1
        assert metadata["namespace_count"] == 1
        inv = build_source_inventory(source)
        assert inv["schema"] == "parr0t.source-inventory.v1"
        assert inv["coverage"]["display_scope"]["display_candidate_count"] == 1
        target_id = stable_id("FIXTURE_NAMESPACE", "FIXTURE_KEY")
        reviewed.write_text(
            json.dumps(
                {
                    "id": target_id,
                    "source": "SOURCE_\uac00_FIXTURE",
                    "status": "reviewed",
                    "text": "TARGET_\ub098_FIXTURE",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        loaded = load_locres(source)
        assert apply_reviewed_results(loaded, reviewed, require_source=True) == (1, 0)
        assert list(list(loaded)[0])[0].translation == "TARGET_\ub098_FIXTURE"

        # 4. Engine localization exclusion & layout/engine detection
        assert localization_paths(
            [
                "Engine/Content/Localization/Engine/ko/Engine.locres",
                "Fixture/Content/Localization/Game/en/Game.locres",
            ]
        ) == ["Fixture/Content/Localization/Game/en/Game.locres"]

        exe_utf16 = root / "Fixture-Win64-Shipping.exe"
        exe_utf16.write_bytes(
            (b"\x00" * (1024 * 1024 - 12)) + "++UE5+Release-5.4".encode("utf-16le")
        )
        assert detect_engine_version(exe_utf16) == "5.4"

        game_root = root / "GameRoot"
        (game_root / "Engine" / "Binaries" / "Win64").mkdir(parents=True)
        (game_root / "Engine" / "Binaries" / "Win64" / "CrashReportClient-Win64-Shipping.exe").write_bytes(b"")
        (game_root / "Fixture" / "Binaries" / "Win64").mkdir(parents=True)
        (game_root / "Fixture" / "Binaries" / "Win64" / "Fixture-Win64-Shipping.exe").write_bytes(b"")
        (game_root / "Fixture" / "Content" / "Paks").mkdir(parents=True)
        (game_root / "Fixture" / "Content" / "Paks" / "Fixture-Windows.utoc").write_bytes(b"")
        (game_root / "Fixture" / "Content" / "Paks" / "Fixture-Windows.pak").write_bytes(b"")
        layout = find_game_layout(game_root)
        assert layout["project_name"] == "Fixture"
        assert layout["manifests"] == []

        # 5. Path safety & workspace guard
        assert (
            require_safe_relative("Fixture/Content/File.uasset", "fixture")
            == "Fixture/Content/File.uasset"
        )
        try:
            require_safe_relative("../escape", "fixture")
        except RuntimeError:
            pass
        else:
            raise AssertionError("path traversal was accepted")

        saved_workdir = os.environ.pop("GAME_L10N_WORKDIR", None)
        try:
            try:
                get_workspace()
            except RuntimeError:
                pass
            else:
                raise AssertionError("unset GAME_L10N_WORKDIR fell back to repo path")
        finally:
            if saved_workdir is not None:
                os.environ["GAME_L10N_WORKDIR"] = saved_workdir

    print("unreal-5.4 profile self-test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
