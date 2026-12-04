from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from game_l10n.models import Segment
from game_l10n.errors import ConfigurationError
from game_l10n.mz_reviewed_package_audit import (
    _COLUMNS, _GROUPS, _INCLUDED, _dialogue_reuse_counts,
    _residual_operands, _residual_seed_rows, account_file,
)


class MzReviewedPackageAuditTests(unittest.TestCase):
    def test_reuse_count_requires_same_event_and_exact_speaker_and_context(self):
        def row(event, location, speaker="Guide", previous="Ready?"):
            target = f"root:0/data/CommonEvents.json#/{event}/list/{location}/parameters/0"
            return Segment(target, "Go.", speaker=speaker, previous=previous, metadata={
                "context": "event:401", "display_binding_id": target, "location": location,
                "display_scope_evidence": {"kind": "positive_display_binding",
                                           "binding_basis": "format_field", "evidence_fingerprint": target},
                "parr0t_context_fragment_id": "fragment",
                "parr0t_focused_context": {"narrative_context": {
                    "current_scene": {"purpose": "departure"}, "current_dialogue_context": {"tone": "firm"},
                }},
            })

        rows = [row(1, 1), row(1, 2), row(2, 1), row(1, 3, "Guard"),
                row(1, 4, previous="Halt!"), row(1, 5, "")]
        counts = _dialogue_reuse_counts(rows, {r.id: sha256(r.source.encode()).hexdigest() for r in rows})
        self.assertEqual(counts, {"qualified_positions": 6, "positions_with_reuse_evidence": 5,
                                  "distinct_context_groups": 4, "additional_exact_context_matches": 1})

    def test_dialogue_delta_excludes_comment_orphan_and_control_only_lines(self):
        def command(code, args):
            return {"code": code, "indent": 0, "parameters": args}

        original = [None, {"list": [
            command(401, ["Orphan"]), command(108, ["Comment"]), command(101, ["", 0, 0, 0, "Actor"]),
            command(401, ["Included"]), command(401, ["Missing"]), command(401, [r"\!"]),
            command(102, [["Choice"], 0]), command(402, [0, "Branch label"]),
        ]}]
        patched = deepcopy(original)
        shipped = {}
        for row, operand, target in [(0, 0, "orphan changed"), (1, 0, "comment changed"),
                                     (3, 0, "included changed"), (7, 1, "label changed")]:
            old = original[1]["list"][row]["parameters"][operand]
            shipped[f"/1/list/{row}/parameters/{operand}"] = {"target": target, "source_sha256": sha256(old.encode()).hexdigest()}
            patched[1]["list"][row]["parameters"][operand] = target
        groups = {key: dict.fromkeys(_COLUMNS, 0) for key in _GROUPS}
        included = dict.fromkeys(_INCLUDED, 0)
        changed = dict.fromkeys(_INCLUDED, 0)
        distinct = {"original": set(), "unchanged": set()}
        missing = {}
        account_file("CommonEvents.json", original, patched, shipped, re.compile(r"\\!"),
                     groups, included, changed, distinct, missing=missing)
        self.assertEqual(groups["dialogue"], {"original": 2, "reviewed_changed": 1, "unchanged": 1, "other_change": 0})
        self.assertEqual(groups["nonlexical_dialogue"]["unchanged"], 1)
        self.assertEqual(groups["choices"]["unchanged"], 1)
        self.assertEqual(distinct["unchanged"], {"Missing"})
        self.assertEqual(missing, {"/1/list/4/parameters/0": sha256(b"Missing").hexdigest()})
        self.assertEqual((changed["stock_display"], changed["stock_orphan_continuation"],
                          changed["stock_control_operand"]), (1, 1, 2))
        self.assertEqual(included["payload_mismatch"], 0)

    def test_residual_cohort_binds_choices_and_mixed_display_to_original(self):
        def command(code, *args):
            return {"code": code, "indent": 0, "parameters": list(args)}

        original = [None, {"list": [
            # Synthetic Japanese tokens exercise script-sensitive residual selection.
            command(401, "\u306f\u305a\u308c"), command(101), command(401, "\u3055\u3088\u3046\u306a\u3089"),
            command(401, "\u307e\u305f\u306d"), command(102, ["\u306f\u3044"]),
            command(402, 0, "\u306f\u3044"), command(108, "\u30e1\u30e2"),
        ]}]
        patched = deepcopy(original)
        patched[1]["list"][2]["parameters"][0] = "\uc798 \uac00\u3001\u3055\u3088\u3046\u306a\u3089"
        patched[1]["list"][3]["parameters"][0] = "\ub610 \ubcf4\uc790"
        digest = lambda s: sha256(s.encode()).hexdigest()
        record = {"source_sha256": digest("\u3055\u3088\u3046\u306a\u3089"), "target": "\uc798 \uac00\u3001\u3055\u3088\u3046\u306a\u3089"}
        choices = re.compile(r"\\!")
        with self.assertRaises(ConfigurationError):
            list(_residual_operands("CommonEvents.json", original, patched, {}, choices))
        shipped = {"/1/list/2/parameters/0": record}
        self.assertEqual(list(_residual_operands("CommonEvents.json", original, patched, shipped, choices)), [
            ("/1/list/2/parameters/0", digest("\u3055\u3088\u3046\u306a\u3089"), digest("\uc798 \uac00\u3001\u3055\u3088\u3046\u306a\u3089")),
            ("/1/list/4/parameters/0/0", digest("\u306f\u3044"), digest("\u306f\u3044")),
        ])

    def test_residual_seed_selection_does_not_retranslate_success_or_overwrite_a_mixed_target(self):
        digest = lambda s: sha256(s.encode()).hexdigest()
        # Synthetic Japanese and mixed-script tokens share exact digest bindings.
        pending, reused, mixed_source = map(digest, ("\u306f\u3044", "\u3044\u3044\u3048", "\u307e\u305f\u306d"))
        ledger = {"targets": {"a": pending, "b": pending, "c": reused, "d": mixed_source},
                  "surface_groups": {pending: ["a", "b"], reused: ["c"], digest("\ub610\u3001\u307e\u305f\u306d"): ["d"]}}
        rows = [Segment(key, text, metadata={"parr0t_context_fragment_id": "bound"})
                for key, text in (("a", "\u306f\u3044"), ("b", "\u306f\u3044"), ("c", "\u3044\u3044\u3048"), ("d", "\u307e\u305f\u306d"))]
        seeds, reuse_count = _residual_seed_rows(ledger, [rows], {"c": "\u3044\u3044\u3048"})
        self.assertEqual([row.id for row in seeds], ["a"])
        self.assertEqual(reuse_count, 1)


