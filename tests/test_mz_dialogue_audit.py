import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from game_l10n.mz_event_audit import compare_catalog_to_physical_operands, count_common_event_dialogue, trace_numeric_callers


class MzDialogueAuditTests(unittest.TestCase):
    def test_only_nonempty_continuations_with_the_correct_owner_are_counted(self):
        def command(code, indent=0, text=None):
            return {"code": code, "indent": indent, "parameters": [] if text is None else [text]}

        counts = count_common_event_dialogue([None, {"id": 1, "trigger": 0, "list": [
            command(401, text="orphan"), command(101), command(401, text="same"),
            command(401, text="same"), command(401, text="  "),
            command(401, indent=1, text="wrong owner"), command(401, text="also orphan"),
            command(105, indent=1), command(405, indent=1, text="scroll"),
            command(108, text="editor comment"), command(0),
        ]}])
        self.assertEqual(counts["message_headers"], 1)
        self.assertEqual(counts["raw_message_lines"], 6)
        self.assertEqual(counts["bound_nonempty_message_lines"], 2)
        self.assertEqual(counts["bound_nonempty_scroll_lines"], 1)
        self.assertEqual(counts["largest_event_by_bound_lines"], 3)

    def test_fixed_routes_and_registered_roots_do_not_suppress_unbound_events(self):
        def event(identifier, rows=()):
            return {"id": identifier, "trigger": 0, "list": [
                {"code": code, "parameters": args} for code, args in rows
            ]}

        assets = {
            "MapInfos.json": [None, {"id": 1}, {"id": 2}],
            "Map001.json": {"encounterList": [{"troopId": 1}], "events": [
                None, {"pages": [{"list": event(1, [(117, [1])])["list"]}]},
            ]},
            "Map002.json": {"encounterList": [], "events": []},
            "Troops.json": [None, {"id": 1, "pages": [{"list": event(1, [(117, [2])])["list"]}]}],
            "Items.json": [None, {"effects": [{"code": 44, "dataId": 3}]}],
            "Skills.json": [None],
        }
        counts = trace_numeric_callers(
            {"startMapId": 1}, [None, event(1, [(355, ["opaque"])]), event(2), event(3), event(4)],
            {1: 3, 2: 5, 3: 7, 4: 11}, assets.__getitem__,
        )
        self.assertEqual(counts["fixed_entry_common_lines"], 8)
        self.assertEqual(counts["registered_caller_common_lines"], 15)
        self.assertEqual(counts["lines_without_numeric_caller_path"], 11)
        self.assertEqual(counts["opaque_command_rows"], 1)

    def test_catalog_audit_separates_displayed_choice_from_branch_label(self):
        document = [None, {"list": [
            {"code": 102, "parameters": [["left", "right"]]},
            {"code": 402, "parameters": [0, "left"]},
        ]}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindings = []
            for method in ("primary", "independent"):
                path = root / f"{method}.json"
                body = json.dumps({"segments": [
                    {"id": "CommonEvents.json/1/list/0/parameters/0/0", "source": "left"},
                    {"id": "CommonEvents.json/1/list/1/parameters/1", "source": "left"},
                    {"id": "CommonEvents.json/1/list/0/parameters/0/1", "source": "left"},
                ], "coverage": {"pending_display_dependencies": [
                    {"reason": "plugin-display-review", "site": {"path": "data/Map001.json#/list/3", "code": 357}},
                    {"reason": "plugin-display-review", "site": {"path": "js/plugins/Test.js"}},
                ]}}).encode()
                path.write_bytes(body)
                bindings.append({"path": str(path), "sha256": hashlib.sha256(body).hexdigest()})
            counts = compare_catalog_to_physical_operands(root, document, bindings)
        self.assertEqual(counts["physical_choice_labels"], 2)
        self.assertEqual((counts["primary"]["rows"], counts["primary"]["retired_rows"]), (3, 0))
        self.assertEqual(counts["primary"]["matched_visible_choices"], 1)
        self.assertEqual(counts["primary"]["matched_choice_branch_labels"], 1)
        self.assertEqual(counts["primary"]["common_event_operand_mismatches"], 1)
        self.assertEqual(counts["primary"]["operand_slots"]["102:0"], {
            "occurrences": 1, "distinct_nonempty": 1,
        })
        self.assertEqual(counts["primary"]["residual_witnesses"]["plugin-display-review"], {
            "records": 2, "map_event": 1, "script_asset": 1, "command_locator": 1,
            "common_event": 0, "troop_event": 0, "numeric_opcode": 1, "no_known_locator": 0,
        })

    def test_comment_consumer_profile_ignores_disabled_scripts_and_rejects_path_escape(self):
        from game_l10n.mz_event_audit import _profile_comment_consumers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "active.js").write_text("const active = this._comments; this.drawText(active);")
            (root / "disabled.js").write_text("this.drawText(this._comments); eval('example');")
            entries = [
                {"name": "active", "status": True},
                {"name": "disabled", "status": False},
                {"name": "../outside", "status": True},
            ]
            registry = f"// GENERATED\nvar $plugins =\n{json.dumps(entries)};\n".encode()
            counts, digest = _profile_comment_consumers(registry, root)
        self.assertEqual(counts["registered_enabled"], 2)
        self.assertEqual(counts["unavailable_enabled_scripts"], 1)
        self.assertEqual(counts["opaque_loader_scripts"], 0)
        self.assertEqual(counts["direct_marker_and_sink_scripts"], 1)
        self.assertRegex(digest, r"^[a-f0-9]{64}$")
