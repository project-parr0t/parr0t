from __future__ import annotations

import unittest

from unity_textasset import _select_source_locale, _token_mismatch, parse_ini, rewrite_ini
from unity_serialized import pack_string, string_at
from unity_layout import FontMetrics, Rect, TextLayout, resolve_rect_size, screen_text


class UnityTextAssetPrototypeTests(unittest.TestCase):
    def test_standalone_string_interface(self) -> None:
        payload = pack_string("SOURCE_{0}")
        self.assertEqual(string_at(payload, 0), ("SOURCE_{0}", len(payload)))

    def test_pure_layout_interface(self) -> None:
        size = resolve_rect_size({"canvas": Rect(), "label": Rect("canvas")},
                                 "label", (100, 100))
        metrics = FontMetrics(1000, 1200, {ord(ch): 500 for ch in "SOURCE"}, 1000)
        result = screen_text("SOURCE", size, metrics, TextLayout(10))
        self.assertFalse(result["conservative_overflow"])
        self.assertEqual(result["missing_codepoints"], [])
        self.assertFalse(result["runtime_verified"])

    def test_parse_and_rewrite_preserve_order_and_line_endings(self) -> None:
        source = "[Fixture]\r\nFirst=SOURCE_ONE\r\nSecond=SOURCE_TWO\r\n"
        entries = parse_ini(source)
        rebuilt, replaced = rewrite_ini(
            source,
            {("Fixture", "First"): "TARGET_ONE", ("Fixture", "Second"): "TARGET_TWO"},
        )
        self.assertEqual([entry.pair for entry in entries], [("Fixture", "First"), ("Fixture", "Second")])
        self.assertEqual(replaced, [("Fixture", "First"), ("Fixture", "Second")])
        self.assertEqual(rebuilt, "[Fixture]\r\nFirst=TARGET_ONE\r\nSecond=TARGET_TWO\r\n")

    def test_duplicate_keys_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "INI_DUPLICATE_KEY"):
            parse_ini("[Fixture]\nKey=A\nKey=B\n")

    def test_source_locale_uses_neutral_reference_overlap(self) -> None:
        tables = {
            "reference-table": parse_ini("[Reference]\n1=SOURCE_ONE\n2=SOURCE_TWO\n"),
            "en": parse_ini("[Fixture]\nOne=SOURCE_ONE\nTwo=SOURCE_TWO\n"),
            "ko": parse_ini("[Fixture]\nOne=TARGET_ONE\nTwo=TARGET_TWO\n"),
        }
        self.assertEqual(_select_source_locale(tables, "ko"), "en")

    def test_placeholder_mismatch_is_rejected(self) -> None:
        self.assertFalse(_token_mismatch("SOURCE {0} <b>%s</b>", "TARGET {0} <b>%s</b>"))
        self.assertTrue(_token_mismatch("SOURCE {0}", "TARGET"))

    def test_variable_sfnt_font_is_rejected(self) -> None:
        import struct
        from unity_tmp import sfnt_metrics
        header = struct.pack(">IHHHH", 0x00010000, 1, 16, 0, 0)
        fvar_rec = struct.pack(">4sIII", b"fvar", 0, 28, 4)
        synthetic_vf = header + fvar_rec + b"\x00\x01\x00\x00"
        with self.assertRaisesRegex(ValueError, "TMP_VARIABLE_FONT_UNSUPPORTED"):
            sfnt_metrics(synthetic_vf)

    def test_generic_managed_fields_and_key_field_exclusions(self) -> None:
        from unity_raw import managed_fields
        from unity_objects import _contains_cjk, _is_serialized_key_field

        types = {
            "Asm::Meta": {
                "name": "Meta", "assembly": "Asm", "base": None, "enum": False,
                "fields": [{"name": "DisplayName", "type": {"kind": "string"}, "serialized": True, "static": False}],
            },
            "Asm::BaseMap`1": {
                "name": "BaseMap`1", "assembly": "Asm", "base": None, "enum": False,
                "fields": [
                    {"name": "ids", "type": {"kind": "array", "element": {"kind": "string"}}, "serialized": True, "static": False},
                    {"name": "metas", "type": {"kind": "array", "element": {"kind": "generic_parameter", "index": 0}}, "serialized": True, "static": False},
                ],
            },
            "Asm::MetaMap": {
                "name": "MetaMap", "assembly": "Asm", "enum": False, "fields": [],
                "base": {
                    "kind": "generic",
                    "generic": {"kind": "named", "name": "BaseMap`1", "assembly": "Asm"},
                    "arguments": [{"kind": "named", "name": "Meta", "assembly": "Asm"}],
                },
            },
        }
        resolved = managed_fields(types, {"kind": "named", "name": "MetaMap", "assembly": "Asm"})
        self.assertEqual([f["name"] for f in resolved], ["ids", "metas"])
        self.assertEqual(resolved[1]["type"], {"kind": "array", "element": {"kind": "named", "name": "Meta", "assembly": "Asm"}})

        for key_name in ("targetVariable", "variableKey", "document", "locationId", "categoryId", "displayNameManagedTextKey", "statusParamKey", "normalVariableKeys", "fieldId"):
            self.assertTrue(_is_serialized_key_field(["groups", 0, key_name]))
        for disp_name in ("DisplayName", "displayLabel", "description", "m_Text"):
            self.assertFalse(_is_serialized_key_field(["items", 0, disp_name]))

        self.assertFalse(_contains_cjk("NpcActorId"))
        self.assertFalse(_contains_cjk("???"))
        self.assertTrue(_contains_cjk("\u6f22\u5b57"))
        self.assertTrue(_contains_cjk("\ud55c\uae00"))

    def test_managed_non_flow_calls_and_serialized_rule_precedence(self) -> None:
        import unity_managed
        from unity_objects import _classify_serialized_string, _display_field_reason

        self.assertIn(("System.String", "IsNullOrWhiteSpace"), unity_managed._NON_FLOW_CALLS)
        self.assertIn(("System.String", "IsNullOrEmpty"), unity_managed._NON_FLOW_CALLS)
        self.assertTrue(unity_managed._NON_FLOW_CALLS.isdisjoint(unity_managed._IDENTIFIER_LOOKUP_CALLS))

        flow_binding = {"display_consumers": [{"sink": {"member": "set_text"}}]}
        self.assertEqual(
            _display_field_reason(114, ["levels", 0, "displayLabel"], flow_binding, False),
            "MANAGED_FIELD_DISPLAY_FLOW",
        )
        self.assertEqual(
            _display_field_reason(114, ["levels", 0, "displayLabel"], None, False),
            "SERIALIZED_DISPLAY_LABEL",
        )
        self.assertIsNone(_display_field_reason(114, ["levels", 0, "description"], None, False))
        self.assertEqual(
            _display_field_reason(114, ["levels", 0, "description"], flow_binding, False),
            "MANAGED_FIELD_DISPLAY_FLOW",
        )

        script_desc = {"assembly": "Elringus.Naninovel.Runtime", "name": "Naninovel.Script"}
        author_path = ["references", "RefIds", 0, "data", "AuthorId", "value"]
        self.assertEqual(
            _classify_serialized_string(114, author_path, "\u6f22\u5b57", None, False, script_desc),
            ("display", "NANINOVEL_SCRIPT_INLINE_AUTHOR_NAME"),
        )
        self.assertEqual(
            _classify_serialized_string(114, author_path, "HeroId", None, False, script_desc),
            ("non_display", "NANINOVEL_SCRIPT_ACTOR_ID"),
        )


if __name__ == "__main__":
    unittest.main()
