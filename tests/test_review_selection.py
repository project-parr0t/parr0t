from __future__ import annotations

import unittest

from game_l10n.models import Segment, ValidationIssue
from game_l10n.review_selection import (
    dialogue_review_reasons,
    review_category,
    rewrite_issue_codes,
    strong_review_selection_reasons,
    target_language_review_reasons,
)


class ReviewSelectionTests(unittest.TestCase):
    def test_rewrite_keeps_every_hard_gate_before_bounded_judge_findings(self) -> None:
        integrity = [
            ValidationIssue("glossary-missing", "fixture"),
            ValidationIssue("markup-malformed", "fixture"),
            ValidationIssue("script-intrusion", "fixture"),
            ValidationIssue("ui-composition-duplication", "fixture"),
            ValidationIssue("ui-length-limit", "fixture"),
        ]

        codes = rewrite_issue_codes(
            ["meaning", "voice", "register", "literalism", "reference_loss"],
            integrity,
            language_risk=True,
        )

        self.assertEqual(
            codes,
            [
                "terminology",
                "formatting",
                "addition",
                "slot_composition",
                "length_risk",
                "fluency",
                "meaning",
                "voice",
                "register",
                "literalism",
            ],
        )

    def test_selection_is_text_independent_for_same_id_and_metadata(self) -> None:
        first = Segment("fixture", "SOURCE_A", metadata={"text_type": "ordinary"})
        second = Segment("fixture", "SOURCE_B", metadata={"text_type": "ordinary"})

        self.assertEqual(
            strong_review_selection_reasons(first, sample_percent=17),
            strong_review_selection_reasons(second, sample_percent=17),
        )

    def test_evidence_flag_and_category_select_strong_review(self) -> None:
        segment = Segment(
            "fixture",
            "SOURCE",
            metadata={"review_category": "parody", "reference_cue": True},
        )

        reasons = strong_review_selection_reasons(segment, sample_percent=0)

        self.assertEqual(review_category(segment), "parody")
        self.assertIn("high_risk_category", reasons)
        self.assertIn("explicit_high_risk_flag", reasons)

    def test_invalid_sample_rate_is_rejected(self) -> None:
        for value in (-0.1, 100.1):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "between 0 and 100"):
                    strong_review_selection_reasons(
                        Segment("fixture", "SOURCE"), sample_percent=value
                    )

    def test_missing_target_script_routes_long_candidate_to_strong_review(self) -> None:
        self.assertEqual(
            target_language_review_reasons("This is still English", "ko"),
            ["target_script_absent"],
        )
        self.assertEqual(
            target_language_review_reasons("\ud55c\uae00 \ubb38\uc7a5", "ko"), []
        )
        self.assertEqual(target_language_review_reasons("HP", "ko"), [])
        for token in ("Ｇ", "ＨＰ", "１２", "Ａ－１"):
            with self.subTest(token=token):
                self.assertEqual(target_language_review_reasons(token, "ko"), [])
        for wording in ("Ｓａｖｅ", "Ｇ stage", "\u30ac", "Ｇ\u3092\u9078\u629e"):
            with self.subTest(wording=wording):
                self.assertEqual(target_language_review_reasons(wording, "ko"), ["target_script_absent"])
        self.assertEqual(
            target_language_review_reasons(
                "Darwin",
                "ko",
                {
                    "target_language_exception": "proper_name",
                    "target_language_exception_evidence_sha256": "a" * 64,
                },
            ),
            [],
        )
        self.assertEqual(
            target_language_review_reasons(
                "Darwin", "ko", {"target_language_exception": "proper_name"}
            ),
            ["target_script_absent"],
        )

    def test_small_target_script_fragment_cannot_mask_english_prose(self) -> None:
        self.assertEqual(
            target_language_review_reasons(
                "This entire sentence is still written in English \uc785\ub2c8\ub2e4", "ko"
            ),
            ["target_script_contamination"],
        )
        tokens = '<font="Author Font Medium">{PLAYER_VISIBLE_LABEL}</font>'
        self.assertEqual(target_language_review_reasons(f"{tokens} \uc800\uc7a5", "ko"), [])
        self.assertEqual(target_language_review_reasons(f"{tokens} Save game", "ko"),
                         ["target_script_absent"])

    def test_korean_candidate_with_mixed_kanji_flags_japanese_mixed(self) -> None:
        self.assertEqual(
            target_language_review_reasons("\ud55c\uae00 \u82b3\u4e43", "ko"),
            ["target_script_japanese_mixed"],
        )
        self.assertEqual(
            target_language_review_reasons("\ud55c\uae00 \u3005", "ko"),
            ["target_script_japanese_mixed"],
        )
        self.assertEqual(
            target_language_review_reasons("\ud55c\uae00 \u3400\uf900", "ko"),
            ["target_script_japanese_mixed"],
        )


    def test_dialogue_risk_and_uncertainty_route_strong_review(self) -> None:
        contexts = {
            "fixture": {
                "register_shift": "supported",
                "consistency_status": "risk",
                "confidence": "uncertain",
                "uncertainties": ["addressee"],
            }
        }

        self.assertEqual(
            dialogue_review_reasons("fixture", contexts),
            [
                "dialogue_register_shift",
                "dialogue_consistency_risk",
                "dialogue_context_uncertain",
            ],
        )
        self.assertEqual(dialogue_review_reasons("other", contexts), [])

    def test_minor_uncertainties_on_confident_baseline_dialogue_do_not_escalate(self) -> None:
        contexts = {
            "confident_high": {
                "register_shift": "baseline",
                "consistency_status": "stable",
                "confidence": "high",
                "uncertainties": ["minor_addressee_nuance"],
            },
            "confident_medium": {
                "register_shift": "baseline",
                "consistency_status": "stable",
                "confidence": "medium",
                "uncertainties": ["minor_tone_note"],
            },
            "low_conf": {
                "register_shift": "baseline",
                "consistency_status": "stable",
                "confidence": "low",
                "uncertainties": ["missing_speaker"],
            },
            "uncertain_reg": {
                "register_shift": "uncertain",
                "consistency_status": "stable",
                "confidence": "high",
                "uncertainties": [],
            },
            "uncertain_cons": {
                "register_shift": "baseline",
                "consistency_status": "uncertain",
                "confidence": "medium",
                "uncertainties": [],
            },
        }
        self.assertEqual(dialogue_review_reasons("confident_high", contexts), [])
        self.assertEqual(dialogue_review_reasons("confident_medium", contexts), [])
        self.assertEqual(dialogue_review_reasons("low_conf", contexts), ["dialogue_context_uncertain"])
        self.assertEqual(dialogue_review_reasons("uncertain_reg", contexts), ["dialogue_context_uncertain"])
        self.assertEqual(dialogue_review_reasons("uncertain_cons", contexts), ["dialogue_context_uncertain"])

    def test_provenance_reasons_need_exact_cue_ids_or_fallback_origin(self) -> None:
        from game_l10n.review_selection import provenance_review_reasons

        cues = ({"evidence_line_ids": ["fixture-1"], "scene": "fixture-scene"},)
        self.assertEqual(provenance_review_reasons("fixture-1", cues), ["context_reference_cue"])
        self.assertEqual(provenance_review_reasons("fixture-2", cues), [])
        self.assertEqual(
            provenance_review_reasons("fixture-2", cues, non_primary_translation=True),
            ["fallback_translation"],
        )

if __name__ == "__main__":
    unittest.main()
