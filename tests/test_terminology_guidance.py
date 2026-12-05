"""Synthetic tests for compiled terminology guidance, slot safety, and Neon/sol contract parity."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from game_l10n.context_analysis import infer_context_mode, infer_segment_domains
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.models import GlossaryEntry, Segment
from game_l10n.native_broker import run_native_broker
from game_l10n.native_host import configure_native_host
from game_l10n.native_pass import native_control_step, prepare_native_tasks
from game_l10n.native_runtime import configure_native_runtime
from game_l10n.neon_host import _compact_task_payload, _system_instructions
from game_l10n.store import stable_hash
from game_l10n.terminology_guidance import (
    COMPILED_GUIDANCE_RELATIVE,
    SUBAGENT_WORKER_CONTRACT_SCHEMA,
    audit_review_context_readiness,
    compile_terminology_guidance,
    extract_slot_patterns,
    match_guidance_for_segment,
    normalize_context_pack_terminology_rules,
)
from game_l10n.workspace import initialize_workspace


class TerminologyGuidanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.sdk = self.root / "sdk"
        self.sdk.mkdir()
        initialize_workspace(self.workspace, self.sdk, git_choice="disabled")
        establish_control_plane_entry(self.workspace)

    def test_normalize_rules_deduplicates_and_isolates_conflicts(self) -> None:
        rules = [
            "アリス -> 앨리스",
            "アリス ->   앨리스  ",
            "ボブ -> 밥",
            "ボブ = 로버트",
            "Keep exclamation marks concise across short UI prompts.",
            "Keep exclamation marks concise across short UI prompts.",
        ]
        norm = normalize_context_pack_terminology_rules(rules)
        self.assertEqual(norm["input_rule_count"], 6)
        self.assertEqual(norm["dedup_rule_count"], 4)
        self.assertEqual(len(norm["canonical_rules"]), 1)
        self.assertEqual(norm["canonical_rules"][0]["lhs"], "アリス")
        self.assertEqual(len(norm["unresolved_conflicts"]), 1)
        self.assertEqual(norm["unresolved_conflicts"][0]["lhs"], "ボブ")
        self.assertEqual(norm["unresolved_conflicts"][0]["variants"], ["밥", "로버트"])
        self.assertEqual(len(norm["freeform_rules"]), 1)

    def test_extract_slots_and_match_guidance_excludes_local_duplicates(self) -> None:
        segs = [
            Segment(
                id="seg-1",
                source="「\\N[1]、アリスとボブを呼んで」",
                previous="「……」",
                next="「了解」",
                metadata={
                    "parr0t_focused_context": {
                        "localization_context": {"terminology_rules": ["アリサ -> 알리사"]}
                    }
                },
            )
        ]
        slots = extract_slot_patterns(segs)
        self.assertIn("\\N[1]", slots)
        self.assertTrue(slots["\\N[1]"]["do_not_assume_character_name_or_possessive"])

        compiled = {
            "schema": "parr0t.compiled-terminology-guidance.v1",
            "canonical_rules": [
                {"lhs": "アリス", "rhs": "앨리스", "rule": "アリス -> 앨리스", "tokens": ["アリス"]},
                {"lhs": "アリサ", "rhs": "알리사", "rule": "アリサ -> 알리사", "tokens": ["アリサ"]},
            ],
            "conflicts": [
                {
                    "lhs": "ボブ",
                    "status": "unresolved_conflict",
                    "variants": ["밥", "로버트"],
                    "rules": ["ボブ -> 밥", "ボブ = 로버트"],
                    "tokens": ["ボブ"],
                }
            ],
            "freeform_rules": [],
            "slot_definitions": slots,
        }
        matched = match_guidance_for_segment(
            Segment(
                id="seg-2",
                source="\\N[1]とアリスとアリサとボブ",
                metadata={
                    "parr0t_focused_context": {
                        "localization_context": {"terminology_rules": ["アリサ -> 알리사"]}
                    }
                },
            ),
            compiled_guidance=compiled,
            glossary=[GlossaryEntry(source="アリス", target="앨리스", authority="project_glossary")],
        )
        self.assertEqual(len(matched["matched_glossary"]), 1)
        self.assertEqual(matched["matched_terminology_rules"], ["アリス -> 앨리스"])
        self.assertEqual(matched["matched_slot_definitions"][0]["slot"], "\\N[1]")
        self.assertEqual(matched["active_conflict_warnings"][0]["lhs"], "ボブ")

    def test_infer_segment_domains_detects_unattributed_rpg_dialogue_but_keeps_ui_functional(self) -> None:
        ui_segs = [
            Segment("ui-1", "Apply", metadata={"text_type": "button"}),
            Segment("ui-2", "Cancel", metadata={"text_type": "status_label"}),
        ]
        self.assertEqual(infer_context_mode(ui_segs), "functional")

        rpg_dialogue = Segment(
            id="map-1",
            source="「どうしたの？」",
            previous="「ねえ」",
            next="「いや、何でもない」",
            metadata={"file": "Map001.json", "context": "Dialogue line"},
        )
        self.assertIn("narrative", infer_segment_domains(rpg_dialogue))
        self.assertEqual(infer_context_mode([rpg_dialogue]), "narrative")

    def test_compact_task_payload_injects_guidance_without_mutating_focused_context(self) -> None:
        original_fc = {"localization_context": {"terminology_rules": ["既定 -> 기존"]}}
        row = {
            "target_id": "t1",
            "segment": {
                "id": "t1",
                "source": "\\N[1]とアリス",
                "speaker": "",
                "scene": "",
                "previous": "",
                "next": "",
                "metadata": {
                    "parr0t_focused_context": original_fc,
                    "_parr0t_candidate": {"text": "\\N[1]과 앨리스", "generation": 1},
                },
            },
        }
        compiled = {
            "schema": "parr0t.compiled-terminology-guidance.v1",
            "canonical_rules": [
                {"lhs": "アリス", "rhs": "앨리스", "rule": "アリス -> 앨리스", "tokens": ["アリス"]},
            ],
            "conflicts": [],
            "freeform_rules": [],
            "slot_definitions": {},
        }
        encoded = _compact_task_payload([row], "review", compiled_guidance=compiled, glossary=[])
        parsed = json.loads(encoded)
        item = parsed["items"][0]
        self.assertIn("matched_global_guidance", item)
        self.assertEqual(item["matched_global_guidance"]["matched_terminology_rules"], ["アリス -> 앨리스"])
        self.assertEqual(row["segment"]["metadata"]["parr0t_focused_context"], original_fc)

        instr = _system_instructions("review", {"pass_kind": "review", "language_binding": {"source_language": "ja", "target_language": "ko"}}, findings_required=True)
        self.assertIn("matched_global_guidance", instr)
        self.assertIn("substitution slot", instr)
        self.assertIn("legacy files", instr)

    def test_subagent_broker_emits_unified_worker_contract_sidecar(self) -> None:
        cfg_path = self.workspace / "game-l10n.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["routing"]["review_triagers"] = ["native-review-fallback"]
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        configure_native_host(self.workspace, "fixture-host", "http://127.0.0.1:10100")
        configure_native_runtime(
            self.workspace,
            "fixture-host",
            {"native-review-fallback": "antigravity/neon-subagent"},
            transport="native-host-api",
        )
        (self.workspace / COMPILED_GUIDANCE_RELATIVE).write_text(
            json.dumps(
                {
                    "schema": "parr0t.compiled-terminology-guidance.v1",
                    "canonical_rules": [{"lhs": "アリス", "rhs": "앨리스", "rule": "アリス -> 앨리스", "tokens": ["アリス"]}],
                    "conflicts": [],
                    "freeform_rules": [],
                    "slot_definitions": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        seg = Segment(
            id="t1",
            source="アリスです",
            metadata={
                "_parr0t_candidate": {
                    "text": "앨리스입니다",
                    "generation": 1,
                    "digest": stable_hash("앨리스입니다"),
                    "provider": "native-luna",
                }
            },
        )
        src_file = self.workspace / "src.jsonl"
        src_file.write_text(json.dumps(asdict(seg), ensure_ascii=False) + "\n", encoding="utf-8")
        out_dir = self.workspace / "batches/subagent-review"
        prepare_native_tasks(
            self.workspace,
            src_file,
            [seg],
            out_dir,
            pass_kind="review",
            review_tier="triage",
            route_binding={"provider": "native-review-fallback", "model": "antigravity/neon-subagent", "attempt": 1},
        )
        step = native_control_step(
            self.workspace,
            out_dir / "manifest.json",
            self.workspace / "batches/subagent-review-results",
            require_relay_receipt=True,
            require_runtime=True,
        )
        with patch("game_l10n.neon_host.OpenCodexNativeHost.wave", side_effect=AssertionError("must not call OpenCodex")):
            broker_res = run_native_broker(self.workspace, self.workspace / step["relay"]["dispatch"], poll_seconds=0)
        self.assertEqual(broker_res["status"], "subagent_dispatch_required")
        self.assertIn("worker_contract_path", broker_res)
        sidecar = json.loads((self.workspace / broker_res["worker_contract_path"]).read_text(encoding="utf-8"))
        self.assertEqual(sidecar["schema"], SUBAGENT_WORKER_CONTRACT_SCHEMA)
        self.assertIn("**/accepted-legacy.json", sidecar["forbidden_workspace_reads"])
        self.assertIn("substitution slot", sidecar["system_instructions"])
        self.assertIn("task-0001.jsonl", sidecar["per_task_guidance"])

    def test_compile_promote_safe_glossary_rejects_v2_regressions(self) -> None:
        (self.workspace / "context").mkdir(parents=True, exist_ok=True)
        (self.workspace / "context/context-pack.json").write_text(
            json.dumps(
                {
                    "context_mode": "functional",
                    "terminology_rules": [
                        "アリス -> 앨리스",
                        "ボブ -> 로버트",
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (self.workspace / "translations").mkdir(parents=True, exist_ok=True)
        # Approved v2 uses "앨리스" for アリス (safe) and "밥" for ボブ (so promoting ボブ->로버트 would regress!)
        (self.workspace / "translations/sample-v2-approvals.json").write_text(
            json.dumps(
                {
                    "results": [
                        {"segment_id": "s1", "source": "アリスとボブ", "text": "앨리스와 밥", "acceptance_authority": "reviewer"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = compile_terminology_guidance(self.workspace, resolve_conflicts_via_sol=False, promote_safe_glossary=True)
        self.assertEqual(res["glossary_promoted"], 1)
        self.assertEqual(res["glossary_rejected_for_v2_compat"], 1)
        self.assertEqual(res["v2_integrity_regressions"], 0)
        glossary_data = json.loads((self.workspace / "context/glossary.json").read_text(encoding="utf-8"))
        self.assertEqual([row["source"] for row in glossary_data], ["アリス"])
        readiness = audit_review_context_readiness(self.workspace, [Segment("s1", "アリスとボブ")])
        self.assertTrue(readiness["compiled_guidance_present"])
        self.assertEqual(readiness["segments_missing_global_rules_after_compiled_guidance"], 0)

    def test_proper_noun_dictionary_merge_and_promote_with_allowed_variants(self) -> None:
        (self.workspace / "context").mkdir(parents=True, exist_ok=True)
        (self.workspace / "context/context-pack.json").write_text(
            json.dumps(
                {
                    "context_mode": "functional",
                    "terminology_rules": [
                        "「アリスさん」 -> 앨리스 씨",
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (self.workspace / "translations").mkdir(parents=True, exist_ok=True)
        (self.workspace / "translations/sample-v2-approvals.json").write_text(
            json.dumps(
                {
                    "results": [
                        {"segment_id": "s1", "source": "ミコトと走る", "text": "미코토와 달린다", "acceptance_authority": "reviewer"},
                        {"segment_id": "s2", "source": "ミコトさんだ", "text": "미코토 님이다", "acceptance_authority": "reviewer"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        extracted_fixture = [
            {
                "term": "ミコト",
                "category": "character_name",
                "canonical_target": "미코토",
                "allowed_variants": ["미코토 님"],
                "note": "Protagonist name",
                "v2_frequency": 2,
                "tokens": ["ミコト"],
            }
        ]
        with patch("game_l10n.terminology_guidance._extract_proper_nouns_with_sol", return_value=extracted_fixture):
            res = compile_terminology_guidance(
                self.workspace,
                resolve_conflicts_via_sol=False,
                extract_proper_nouns_via_sol=True,
                promote_safe_glossary=True,
            )
        self.assertEqual(res["proper_nouns_extracted"], 1)
        self.assertEqual(res["glossary_promoted"], 1)
        self.assertEqual(res["v2_integrity_regressions"], 0)
        glossary_data = json.loads((self.workspace / "context/glossary.json").read_text(encoding="utf-8"))
        self.assertEqual(glossary_data[0]["source"], "ミコト")
        self.assertEqual(glossary_data[0]["targets"], ["미코토 님"])
        readiness = audit_review_context_readiness(
            self.workspace,
            [Segment("s3", "アリスと話そう"), Segment("s4", "ミコトはどこ？")],
        )
        self.assertEqual(readiness["segments_missing_global_rules_after_compiled_guidance"], 0)

    def test_rewrite_guidance_filter_injection_and_instructions(self) -> None:
        original_fc = {"localization_context": {"terminology_rules": ["既定 -> 기존"]}}
        rows = [
            {
                "target_id": "t1",
                "segment": {
                    "id": "t1",
                    "source": "アリスだ",
                    "speaker": "",
                    "scene": "",
                    "previous": "",
                    "next": "",
                    "metadata": {
                        "parr0t_focused_context": original_fc,
                        "_parr0t_candidate": {"text": "앨리스야", "generation": 1},
                    },
                },
            },
            {
                "target_id": "t2",
                "segment": {
                    "id": "t2",
                    "source": "ボブだ",
                    "speaker": "",
                    "scene": "",
                    "previous": "",
                    "next": "",
                    "metadata": {
                        "parr0t_focused_context": original_fc,
                        "_parr0t_candidate": {"text": "밥이야", "generation": 1},
                    },
                },
            },
        ]
        filters = {
            "t1": {
                "filter_verdict": "false_rewrite_keep_candidate",
                "keep_valid_findings": [],
                "drop_ungrounded_findings": [{"issue": "terminology", "candidate_span": "앨리스", "instruction": "Rename"}],
                "drop_reasons": ["ungrounded_proper_noun_rename"],
                "guidance_note_ko": "기존 표기 유지",
            },
            "t2": {
                "filter_verdict": "keep_all",
                "keep_valid_findings": [{"issue": "meaning"}],
                "drop_ungrounded_findings": [],
                "drop_reasons": [],
                "guidance_note_ko": "유효 지적",
            },
        }
        encoded = _compact_task_payload(rows, "rewrite", rewrite_filters=filters)
        parsed = json.loads(encoded)
        self.assertEqual(parsed["items"][0]["rewrite_guidance_filter"]["filter_verdict"], "false_rewrite_keep_candidate")
        self.assertNotIn("rewrite_guidance_filter", parsed["items"][1])
        self.assertEqual(rows[0]["segment"]["metadata"]["parr0t_focused_context"], original_fc)

        rw_instr = _system_instructions("rewrite", {"pass_kind": "rewrite", "language_binding": {"source_language": "ja", "target_language": "ko"}}, findings_required=False)
        self.assertIn("false_rewrite_keep_candidate", rw_instr)
        self.assertIn("keep_valid_findings", rw_instr)

    def test_filter_rewrite_queues_extracts_dict_items_list(self) -> None:
        from game_l10n.native_host import configure_native_host
        from game_l10n.terminology_guidance import filter_rewrite_queues, load_rewrite_finding_filters

        configure_native_host(self.workspace, "fixture-host", "http://127.0.0.1:10100")
        configure_native_runtime(
            self.workspace,
            "fixture-host",
            {"native-review-fallback": "antigravity/neon-subagent"},
            transport="native-host-api",
        )
        qpath = self.workspace / "rewrite-input.jsonl"
        seg = Segment(
            id="seg-rw-1",
            source="アリスだ",
            metadata={
                "_parr0t_candidate": {"text": "아리스다", "generation": 1},
                "_parr0t_review_state": {
                    "metadata": {
                        "rewrite_issues": ["terminology"],
                        "rewrite_findings": {
                            "candidate_digest": "abc",
                            "candidate_generation": 1,
                            "items": [
                                {"issue": "terminology", "candidate_span": "아리스", "instruction": "Use 앨리스"}
                            ],
                        },
                    }
                },
            },
        )
        qpath.write_text(json.dumps(asdict(seg), ensure_ascii=False) + "\n", encoding="utf-8")

        captured = {}

        def fake_call_sol(endpoint, headers, *, instructions, user_payload, schema_name, schema, retries=3, reasoning_effort="high"):
            captured["payload"] = user_payload
            captured["reasoning_effort"] = reasoning_effort
            return {
                "decisions": [
                    {
                        "idx": 0,
                        "filter_verdict": "keep_all",
                        "keep_finding_indices": [0],
                        "drop_finding_indices": [],
                        "drop_reasons": [],
                        "guidance_note_ko": "정확한 용어 지적",
                    }
                ]
            }

        with patch("game_l10n.terminology_guidance._call_sol_json", side_effect=fake_call_sol):
            res = filter_rewrite_queues(self.workspace, [qpath])
        self.assertEqual(res["total_screened"], 1)
        self.assertEqual(captured["reasoning_effort"], "low")
        self.assertEqual(res["verdict_counts"]["keep_all"], 1)
        sent_findings = captured["payload"]["items"][0]["rewrite_findings"]
        self.assertEqual(len(sent_findings), 1)
        self.assertEqual(sent_findings[0]["issue"], "terminology")
        loaded = load_rewrite_finding_filters(self.workspace)
        self.assertEqual(loaded["seg-rw-1"]["keep_valid_findings"][0]["candidate_span"], "아리스")

    def test_compact_task_payload_strips_evidence_line_ids_and_deduplicates_shared_contexts(self) -> None:
        shared_fc = {
            "functional_context": {
                "summary": "Menu actions",
                "relevant_screens": [{"screen": "Save", "evidence_line_ids": ["line-1", "line-2"] * 50}],
                "relevant_features": [{"feature": "Slot", "evidence_line_ids": ["line-3", "line-4"] * 50}],
            },
            "localization_context": {"mode": "functional", "terminology_rules": ["Save -> 저장"]},
        }
        rows = []
        for idx in range(2):
            rows.append({
                "target_id": f"t-{idx}",
                "segment": {
                    "id": f"t-{idx}",
                    "source": f"セーブ{idx}",
                    "speaker": "",
                    "scene": "",
                    "previous": "",
                    "next": "",
                    "metadata": {
                        "parr0t_focused_context": shared_fc,
                        "_parr0t_candidate": {"text": f"저장 {idx}", "generation": 1},
                    },
                },
            })
        encoded = _compact_task_payload(rows, "review")
        parsed = json.loads(encoded)
        self.assertIn("shared_focused_contexts", parsed)
        self.assertEqual(len(parsed["shared_focused_contexts"]), 1)
        ref_key = next(iter(parsed["shared_focused_contexts"]))
        shared_entry = parsed["shared_focused_contexts"][ref_key]
        self.assertNotIn("evidence_line_ids", json.dumps(shared_entry))
        for item in parsed["items"]:
            self.assertEqual(item["focused_context_ref"], ref_key)
            self.assertNotIn("parr0t_focused_context", item.get("metadata") or {})
        self.assertIn("evidence_line_ids", shared_fc["functional_context"]["relevant_screens"][0])

    def test_filter_rewrite_queues_skips_cached_superseded_and_pre_refused(self) -> None:
        from game_l10n.native_host import configure_native_host
        from game_l10n.terminology_guidance import (
            REWRITE_FILTERS_RELATIVE,
            REWRITE_FILTERS_SCHEMA,
            filter_rewrite_queues,
            load_rewrite_finding_filters,
        )

        configure_native_host(self.workspace, "fixture-host", "http://127.0.0.1:10100")
        configure_native_runtime(
            self.workspace,
            "fixture-host",
            {"native-review-fallback": "antigravity/neon-subagent"},
            transport="native-host-api",
        )
        filters_path = self.workspace / REWRITE_FILTERS_RELATIVE
        filters_path.parent.mkdir(parents=True, exist_ok=True)
        filters_path.write_text(
            json.dumps({
                "schema": REWRITE_FILTERS_SCHEMA,
                "filters_by_target_id": {
                    "seg-cached": {
                        "filter_verdict": "false_rewrite_keep_candidate",
                        "candidate_generation": 2,
                        "candidate_digest": "dig-2",
                        "keep_valid_findings": [],
                        "drop_ungrounded_findings": [],
                    }
                },
            }),
            encoding="utf-8",
        )
        seg_cached = Segment(
            id="seg-cached",
            source="テスト",
            metadata={"_parr0t_candidate": {"text": "테스트", "generation": 2, "digest": "dig-2"}},
        )
        seg_prerefused = Segment(
            id="seg-preref",
            source="テスト2",
            metadata={
                "_parr0t_candidate": {"text": "테스트2", "generation": 2, "digest": "dig-ref"},
                "_parr0t_review_state": {
                    "attempts": [{
                        "stage": "review-rewrite",
                        "provider": "native-rewrite",
                        "model": "opencodex/gpt-6.1-sol:high",
                        "status": "error",
                        "operational": None,
                        "issues": [],
                    }],
                    "metadata": {"rewrite_issues": ["meaning"], "rewrite_findings": []},
                },
            },
        )
        qpath = self.workspace / "rewrite-input.jsonl"
        qpath.write_text(
            json.dumps(asdict(seg_cached), ensure_ascii=False)
            + "\n"
            + json.dumps(asdict(seg_prerefused), ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

        with patch("game_l10n.terminology_guidance._call_sol_json", side_effect=AssertionError("should not call API")):
            res = filter_rewrite_queues(self.workspace, [qpath])
        self.assertEqual(res["total_screened"], 0)
        self.assertEqual(res["skipped_cached"], 1)
        self.assertEqual(res["skipped_pre_refused"], 1)
        loaded = load_rewrite_finding_filters(self.workspace)
        self.assertEqual(loaded["seg-preref"]["filter_verdict"], "refused")
        self.assertEqual(loaded["seg-preref"]["candidate_generation"], 2)


if __name__ == "__main__":
    unittest.main()
