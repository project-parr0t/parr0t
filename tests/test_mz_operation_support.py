import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from game_l10n import data_plane_task
from game_l10n.data_plane_task import prepare_data_plane_task, seal_data_plane_task
from game_l10n.errors import ConfigurationError
from game_l10n.image_localization import record_image_localization_policy
from game_l10n.mz_cli import _rpg_maker_mz_media_seeds
from game_l10n.mz_event_audit import compare_catalog_to_physical_operands
from tests import test_data_plane_assets as asset_fixture
from tests import test_inventory_scope as scope_fixture


class MzOperationSupportTests(unittest.TestCase):
    def _fixture(self, root):
        return asset_fixture.DataPlaneAssetTests._fixture(self, root)

    def test_rpg_maker_mz_media_seeds_follow_the_sealed_candidate_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, _, config = self._fixture(Path(directory).resolve())
            record_image_localization_policy(work, requested=True, user_requested=True)
            base = game / "nested" / "Game"
            decoy = game / "Unbound"
            for root in (base, decoy):
                for relative in ("data/System.json", "js/rmmz_core.js", "js/plugins.js"):
                    path = root / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("{}", encoding="utf-8")
            asset = base / "img" / "system" / "Window.png"
            asset.parent.mkdir(parents=True)
            asset.write_bytes(b"synthetic")
            activation = {"status": "active", "target": {"engine": "rpg-maker-mz", "version": "1.8.0"}}
            role = "image_ui_inventory"
            prepared = prepare_data_plane_task(
                work, data_plane_task.data_plane_receipt_path(work, role).parent,
                worker_role=role, config=config, sdk_activation=activation,
            )
            relay = work / prepared["relay_path"]
            with self.assertRaisesRegex(ConfigurationError, "SEED_CANDIDATES_REQUIRED"):
                _rpg_maker_mz_media_seeds(work, relay, activation)
            task = json.loads(relay.with_name("task.json").read_bytes())
            (work / task["output_envelope"]).write_text(json.dumps({
                "schema": "parr0t.control-envelope.v2", "worker_role": role,
                "stage": "image_inventory", "status": "partial", "target_ids": [],
                "counts": {"total": 1, "success": 0, "pending": 1}, "issue_codes": ["image_scope_unexamined"],
                "artifact_paths": [task["output_artifact"]], "queue_transitions": [], "route_evidence_path": "",
            }), encoding="utf-8")
            self.assertEqual(seal_data_plane_task(work, relay, worker_ended=True)["status"], "partial")
            self.assertEqual(
                {path.relative_to(base).as_posix() for path in
                 _rpg_maker_mz_media_seeds(work, relay, activation)},
                {"data/System.json", "js/rmmz_core.js", "js/plugins.js"},
            )

    def test_windows_mz_fallback_edits_only_the_bound_registry_value(self) -> None:
        from game_l10n.windows_mz_font_overlay import _merge_verified_font_overlay, _overlay_system

        source = b'\xef\xbb\xbf{\r\n "label":"untouched", "advanced":{"fontSize":26, "fallbackFonts": "sans-serif"}\r\n}'
        consumer = '''
Game_System.prototype.mainFontFace = function() {
    return "rmmz-mainfont, " + $dataSystem.advanced.fallbackFonts;
};
Game_System.prototype.numberFontFace = function() {
    return "rmmz-numberfont, " + this.mainFontFace();
};
'''
        overlay, _, before, after = _overlay_system(source, consumer)
        self.assertEqual(before, "sans-serif")
        self.assertEqual(after, '"Malgun Gothic", sans-serif')
        self.assertEqual(overlay, source.replace(b'"sans-serif"', b'"\\"Malgun Gothic\\", sans-serif"'))
        self.assertEqual(_overlay_system(overlay, consumer)[0], overlay)
        with self.assertRaisesRegex(ValueError, "E_MZ_FONT_CONSUMER_UNVERIFIED"):
            _overlay_system(source, consumer.replace("this.mainFontFace()", "'sans-serif'"))
        # Synthetic Hangul translation exercises UTF-8 merging, not game content.
        translated = source.replace(b'untouched', '\ubc88\uc5ed'.encode('utf-8'))
        patched = _merge_verified_font_overlay(source, translated, overlay, before=before, after=after)
        self.assertEqual(patched, overlay.replace(b'untouched', '\ubc88\uc5ed'.encode('utf-8')))
        with self.assertRaisesRegex(ValueError, "E_MZ_FONT_PACK_BINDING_MISMATCH"):
            _merge_verified_font_overlay(source, overlay, overlay, before=before, after=after)
        with self.assertRaisesRegex(ValueError, "E_MZ_FONT_PACK_BINDING_MISMATCH"):
            _merge_verified_font_overlay(source, translated, patched, before=before, after=after)

    @unittest.skipUnless(os.name == "nt", "Windows typography fixture")
    def test_synthetic_mz_layout_detects_oversized_literal_but_defers_dynamic_rendering(self):
        from game_l10n.models import TranslationResult
        from game_l10n.windows_mz_font_overlay import _synthetic_layout

        # Synthetic Hangul fixtures retain glyph widths and dynamic line breaks.
        records = [TranslationResult("short", "OK", "\ud655\uc778"),
                   TranslationResult("long", "Menu", "\ud55c\uad6d\uc5b4" * 30),
                   TranslationResult("dynamic", "Value %1", "\uac12 %1\n\ud655\uc778")]
        self.assertEqual(_synthetic_layout(records, {"fontSize": 26, "uiAreaWidth": 240}), {
            "font_px": 26, "ui_canvas_px": 240, "total_records": 3,
            "measured_records": 2, "dynamic_records": 1,
            "overflow_at_canvas_width": 1, "changed_line_break_counts": 1,
        })

    def test_audit_reads_retired_rows_without_changing_canonical_history(self):
        fixture = scope_fixture.InventoryScopeCorrectionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture._correct()
        audit = compare_catalog_to_physical_operands(fixture.root.resolve(), [None], [
            {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in (fixture.primary_path, fixture.independent_path)
        ])
        self.assertEqual((audit["primary"]["rows"], audit["primary"]["retired_rows"]), (2, 1))

    def test_audit_distinguishes_a_separate_positive_display_projection(self):
        fixture = scope_fixture.InventoryScopeCorrectionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        record = fixture.correction["records"][0]
        record["classification"] = "control_storage_with_projection"
        record["projection_ids"] = ["render-label"]
        for payload in (fixture.primary, fixture.independent):
            for row in payload["segments"]:
                if row["metadata"]["inventory_comparison_key"] == "label":
                    row["metadata"]["display_projection_of"] = "control"
        fixture._correct()
        audit = compare_catalog_to_physical_operands(fixture.root.resolve(), [None], [
            {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in (fixture.primary_path, fixture.independent_path)
        ])
        for role in ("primary", "independent"):
            self.assertEqual(audit[role]["active_storage_projection_rows"], 1)
            self.assertEqual(audit[role]["active_projection_with_non_display_peer"], 0)

    def test_rpg_maker_mz_media_seeds_bind_objects_and_configured_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, _, config = self._fixture(Path(directory).resolve())
            record_image_localization_policy(work, requested=True, user_requested=True)
            base = game / "Game"
            (base / "data").mkdir(parents=True)
            (base / "js").mkdir(parents=True)
            (base / "fonts").mkdir(parents=True)
            (base / "img" / "system").mkdir(parents=True)
            (base / "data" / "System.json").write_text(
                json.dumps({
                    "advanced": {
                        "mainFontFilename": "main.woff",
                        "numberFontFilename": "number.woff",
                    }
                }),
                encoding="utf-8",
            )
            (base / "js" / "rmmz_core.js").write_text(
                "Utils.RPGMAKER_NAME = 'MZ';\nUtils.RPGMAKER_VERSION = '1.8.0';\n",
                encoding="utf-8",
            )
            (base / "js" / "rmmz_objects.js").write_text("// objects", encoding="utf-8")
            (base / "fonts" / "gamefont.css").write_text(
                "@font-face { src: url('main.woff'); }\n"
                "@font-face { src: url('./synthetic-extra.ttf?v=1'); }\n"
                "@font-face { src: url('../synthetic-outside.ttf'); }\n",
                encoding="utf-8",
            )
            for font_name in ("main.woff", "number.woff", "synthetic-extra.ttf"):
                (base / "fonts" / font_name).write_bytes(b"font")
            (base / "img" / "system" / "Window.png").write_bytes(b"synthetic")

            activation = {"status": "active", "target": {"engine": "rpg-maker-mz", "version": "1.8.0"}}
            role = "image_ui_inventory"
            prepared = prepare_data_plane_task(
                work, data_plane_task.data_plane_receipt_path(work, role).parent,
                worker_role=role, config=config, sdk_activation=activation,
            )
            relay = work / prepared["relay_path"]
            task = json.loads(relay.with_name("task.json").read_bytes())
            (work / task["output_envelope"]).write_text(json.dumps({
                "schema": "parr0t.control-envelope.v2", "worker_role": role,
                "stage": "image_inventory", "status": "partial", "target_ids": [],
                "counts": {"total": 1, "success": 0, "pending": 1}, "issue_codes": ["image_scope_unexamined"],
                "artifact_paths": [task["output_artifact"]], "queue_transitions": [], "route_evidence_path": "",
            }), encoding="utf-8")
            self.assertEqual(seal_data_plane_task(work, relay, worker_ended=True)["status"], "partial")

            seeds = _rpg_maker_mz_media_seeds(work, relay, activation)
            rel_seeds = [path.relative_to(base).as_posix() for path in seeds]
            self.assertEqual(len(rel_seeds), len(set(rel_seeds)))
            self.assertEqual(
                set(rel_seeds),
                {
                    "data/System.json",
                    "js/rmmz_core.js",
                    "js/rmmz_objects.js",
                    "fonts/gamefont.css",
                    "fonts/main.woff",
                    "fonts/number.woff",
                    "fonts/synthetic-extra.ttf",
                },
            )

            # Incompatible major/minor version in rmmz_core.js must be rejected.
            (base / "js" / "rmmz_core.js").write_text(
                "Utils.RPGMAKER_NAME = 'MZ';\nUtils.RPGMAKER_VERSION = '1.7.0';\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigurationError, "E_ENGINE_MEDIA_SEED_ROOT_UNRESOLVED"):
                _rpg_maker_mz_media_seeds(work, relay, activation)
