from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from game_l10n.context_analysis import (
    CONTEXT_DEDUP_WINDOW_DEFAULT,
    ContextAnalyzer,
    build_context_dedup_plan,
    build_context_preflight,
    context_attestation_for_mode,
    project_context_pack_duplicates,
    require_complete_context,
)
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.coverage import save_inventory_attestation
from game_l10n.data_plane_task import (
    _atomic_bytes,
    _context_claim_status,
    _load_context_manifest,
    claim_context_chunk,
    commit_context_fragment,
    finalize_context_fragments,
    prepare_data_plane_task,
)
from game_l10n.models import ContextPack, GlossaryEntry, ProjectContext, Segment
from game_l10n.prompts import _shared_context
from game_l10n.providers import ProviderRegistry, ScriptedProvider
from tests import context_result_provenance


class ContextDedupTests(unittest.TestCase):
    def test_dedup_window_clips_boundaries_and_preserves_deterministic_neighbors(self) -> None:
        # Interleaved A/B/A file runs and identical lines across separate files.
        segments = [
            Segment("d1", "Confirm", speaker="", scene="S", metadata={"file": "Map01.json", "storage_role": "display_only", "text_type": "button", "ui_slot_role": "standalone"}),
            Segment("n1", "Hello there.", speaker="Villager", scene="S", metadata={"file": "Map01.json", "location": "evt-1"}),
            Segment("n2", "Need a potion?", speaker="Clerk", scene="S", metadata={"file": "Map01.json", "location": "evt-2"}),
            # Different middle stream B breaks adjacency so A/B/A does not bridge neighbors
            Segment("b1", "Different file", speaker="Guard", scene="S", metadata={"file": "Map02.json", "location": "evt-9"}),
            # Repeat of Map01 contiguous block at Map03: d1's duplicate is d2 (if eligible), n1's duplicate is n3 (clipped before b1!)
            Segment("n3", "Hello there.", speaker="Villager", scene="S", metadata={"file": "Map03.json", "location": "evt-50"}),
            Segment("n4", "Need a potion?", speaker="Clerk", scene="S", metadata={"file": "Map03.json", "location": "evt-51"}),
        ]
        # n1 has left=[<BND>,<BND>] if d1 were filtered out; with full-list neighbors n1 has left=[<BND>, d1]!
        # n3 in Map03 starts at file start so its left=[<BND>, <BND>] != [<BND>, d1] -> stays canonical!
        plan = build_context_dedup_plan(segments, eligible_ids={"n1", "n2", "n3", "n4"}, window=2)
        self.assertEqual([s.id for s in plan["canonical_segments"]], ["n1", "n2", "n3", "n4"])

        # Now add an exact identical block [d1_b, n1_b, n2_b] in Map04: should dedup n1_b->n1 and n2_b->n2 even when d1_b differs in location!
        extended = [
            *segments,
            Segment("d2", "Confirm", speaker="", scene="S", metadata={"file": "Map04.json", "location": "evt-99", "storage_role": "display_only", "text_type": "button", "ui_slot_role": "standalone"}),
            Segment("n5", "Hello there.", speaker="Villager", scene="S", metadata={"file": "Map04.json", "location": "evt-100"}),
            Segment("n6", "Need a potion?", speaker="Clerk", scene="S", metadata={"file": "Map04.json", "location": "evt-101"}),
        ]
        plan2 = build_context_dedup_plan(extended, eligible_ids={"n1", "n2", "n3", "n4", "n5", "n6"}, window=2)
        self.assertEqual(plan2["canonical_to_duplicates"], {"n1": ["n5"], "n2": ["n6"]})
        self.assertEqual(plan2["deduplicated_records"], 2)

        # Changing semantic metadata (storage_role) prevents dedup.
        changed_meta = [
            *segments,
            Segment("d3", "Confirm", speaker="", scene="S", metadata={"file": "Map05.json", "storage_role": "display_only", "text_type": "button", "ui_slot_role": "standalone"}),
            Segment("n7", "Hello there.", speaker="Villager", scene="S", metadata={"file": "Map05.json", "storage_role": "logic_bearing"}),
            Segment("n8", "Need a potion?", speaker="Clerk", scene="S", metadata={"file": "Map05.json"}),
        ]
        plan3 = build_context_dedup_plan(changed_meta, eligible_ids={"n1", "n2", "n3", "n4", "n7", "n8"}, window=2)
        self.assertEqual(plan3["canonical_to_duplicates"], {})

        # window=0 disables dedup cleanly.
        plan_zero = build_context_dedup_plan(extended, eligible_ids={"n1", "n2", "n3", "n4", "n5", "n6"}, window=0)
        self.assertEqual(plan_zero["deduplicated_records"], 0)
        self.assertEqual(len(plan_zero["canonical_segments"]), 6)

    def test_projection_expands_dialogue_guides_and_attestation_and_prompts(self) -> None:
        pack = ContextPack(
            context_mode="hybrid",
            story_summary="Story",
            functional_summary="Func",
            knowledge_summary="Know",
            global_style_rules=("Style",),
            terminology_rules=("Term",),
            scene_summaries={"S": {"scene": "S", "summary": "Scene", "tone": "warm", "relationship_state": "ally"}},
            character_guides={
                "Hero": {"name": "Hero", "personality": "brave", "voice": "direct", "formality": "plain", "address_rules": "name", "speech_rules": ["short"], "relationships": "friend", "evidence_line_ids": ["c1"]},
            },
            dialogue_contexts={
                "c1": {
                    "target_id": "c1",
                    "speaker": "Hero",
                    "addressee_ids": ["Partner"],
                    "relationship_state": "ally",
                    "scene_phase": "open",
                    "speech_act": "greeting",
                    "delivery": "calm",
                    "emotion": "neutral",
                    "situational_register": "casual",
                    "address_form": "name",
                    "register_shift": "baseline",
                    "register_shift_reason": "",
                    "consistency_group_id": "Hero:casual",
                    "consistency_status": "stable",
                    "uncertainties": [],
                    "evidence_line_ids": ["c1", "c0"],
                    "confidence": "high",
                }
            },
            relationship_timeline=("Met in S",),
            screen_flows={"Menu": {"screen": "Menu", "purpose": "Nav", "actions": ["Open"], "states": [], "constraints": [], "evidence_line_ids": ["f1"]}},
            feature_guides={},
            knowledge_nodes={"Lore": {"node": "Lore", "kind": "guide", "summary": "Tip", "prerequisites": [], "terminology": [], "constraints": [], "evidence_line_ids": ["k1"]}},
            reference_cues=({"kind": "idiom", "scene": "S", "evidence_line_ids": ["c1"], "recognition_cue": "cue", "translation_goal": "goal", "confidence": "high"},),
        )
        projected = project_context_pack_duplicates(
            pack, {"c1": ["d1", "d2"], "f1": ["f2"], "k1": ["k2"]}
        )
        self.assertEqual(projected.dialogue_contexts["d1"]["target_id"], "d1")
        self.assertEqual(projected.dialogue_contexts["d1"]["evidence_line_ids"], ["d1", "c0"])
        self.assertEqual(projected.dialogue_contexts["d2"]["evidence_line_ids"], ["d2", "c0"])
        self.assertEqual(projected.character_guides["Hero"]["evidence_line_ids"], ["c1", "d1", "d2"])
        self.assertEqual(projected.screen_flows["Menu"]["evidence_line_ids"], ["f1", "f2"])
        self.assertEqual(projected.knowledge_nodes["Lore"]["evidence_line_ids"], ["k1", "k2"])
        self.assertEqual(projected.reference_cues[0]["evidence_line_ids"], ["c1", "d1", "d2"])

        segs = [
            Segment("c1", "Go!", speaker="Hero", scene="S"),
            Segment("d1", "Go!", speaker="Hero", scene="S"),
            Segment("d2", "Go!", speaker="Hero", scene="S"),
            Segment("f1", "Save", metadata={"text_type": "button"}),
            Segment("f2", "Save", metadata={"text_type": "button"}),
            Segment("k1", "Tip", metadata={"text_type": "tutorial_step"}),
            Segment("k2", "Tip", metadata={"text_type": "tutorial_step"}),
        ]
        att = context_attestation_for_mode(segs, projected, context_mode="hybrid")
        require_complete_context(att)
        shared = _shared_context(
            ProjectContext("T", "ja", "ko"),
            segs[1],
            [],
            None,
            projected,
            focused=True,
        )
        self.assertEqual(shared["narrative_context"]["current_dialogue_context"]["target_id"], "d1")
        self.assertEqual(len(shared["relevant_reference_cues"]), 1)

    def test_data_plane_dedup_roundtrip_and_claim_status_counts_reused_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work, sdk, game = (root / name for name in ("work", "sdk", "game"))
            for p in (work, sdk, game):
                p.mkdir()
            establish_control_plane_entry(work)
            inputs = work / "inputs"
            inputs.mkdir()
            primary, independent = inputs / "primary.json", inputs / "independent.json"
            # 12 identical repeated functional lines -> window=2 keeps positions 0,1 (left BND), 2 (interior canonical), 10,11 (right BND) = 5 canonical + 7 deduped!
            segs = [
                {
                    "id": f"item-{i}",
                    "source": "SYNTHETIC MENU BUTTON",
                    "metadata": {"file": "Sys.json", "location": f"row-{i}", "text_type": "button"},
                }
                for i in range(12)
            ]
            inv = {
                "schema": "parr0t.source-inventory.v1",
                "method": "synthetic-primary",
                "implementation_fingerprint": "synthetic-primary-v1",
                "coverage": {"declared_complete": True, "exclusions": []},
                "segments": segs,
            }
            primary.write_text(json.dumps(inv), encoding="utf-8")
            independent.write_text(json.dumps({**inv, "method": "synthetic-independent", "implementation_fingerprint": "synthetic-independent-v1"}), encoding="utf-8")
            save_inventory_attestation(work, primary, independent)
            config = {
                "game_roots": [str(game)],
                "sdk_root": str(sdk),
                "sdk_selection": {"inventory_fingerprint": "synthetic-sdk"},
                "files": {"context_pack": "context/context-pack.json"},
                "project": {"context_mode": "functional"},
                "routing": {"context_analyzers": ["native-sol"], "max_workers": 2, "context_chunk_chars": 4000, "context_dedup_window": CONTEXT_DEDUP_WINDOW_DEFAULT},
            }
            out1 = work / ".game-l10n/data-plane/ctx-1"
            prep1 = prepare_data_plane_task(work, out1, worker_role="context_analyzer", config=config, sdk_activation={"status": "active"})
            self.assertEqual(prep1["status"], "ready")
            t1_path = out1 / "task.json"
            t1 = json.loads(t1_path.read_text(encoding="utf-8"))
            _, mf1 = _load_context_manifest(work, t1)
            self.assertEqual(mf1["context_dedup"]["canonical_records"], 5)
            self.assertEqual(mf1["context_dedup"]["deduplicated_records"], 7)

            # Complete all canonical chunks in ctx-1
            while True:
                claimed = claim_context_chunk(work, t1_path, slot=1)
                if claimed["status"] == "exhausted":
                    break
                c_path = work / claimed["claim_path"]
                claim = json.loads(c_path.read_text(encoding="utf-8"))
                res_path = out1 / f"res-{claim['claim_id'][:8]}.json"
                part = {
                    "status": "success",
                    "reason": "",
                    "global_style_rules": ["Keep consistent."],
                    "terminology_rules": [],
                    "reference_cues": [],
                    "functional_summary": "Menu flow.",
                    "screens": [{"screen": "Menu", "purpose": "Nav", "actions": ["Press"], "states": [], "constraints": [], "evidence_line_ids": [r["id"] for r in claim["rows"]]}],
                    "features": [],
                }
                res_path.write_text(json.dumps({
                    "schema": "parr0t.context-chunk-result.v1",
                    "claim_id": claim["claim_id"],
                    "status": "success",
                    "context_part": part,
                    "issue_code": "",
                    "content_provenance": context_result_provenance(claim),
                }), encoding="utf-8")
                commit_context_fragment(work, t1_path, c_path, res_path)

            fin = finalize_context_fragments(work, t1_path)
            self.assertEqual(fin["status"], "success")
            pack_doc = json.loads((work / t1["output_artifact"]).read_text(encoding="utf-8"))
            self.assertEqual(len(pack_doc["screen_flows"]["Menu"]["evidence_line_ids"]), 12)

            # Prepare ctx-2 reusing completed fragments -> _context_claim_status must count reused initial_status=="complete" as committed!
            out2 = work / ".game-l10n/data-plane/ctx-2"
            prepare_data_plane_task(work, out2, worker_role="context_analyzer", config=config, sdk_activation={"status": "active"})
            st2 = _context_claim_status(work, out2 / "relay.json")
            self.assertEqual(st2["claims"]["committed"], len(mf1["chunks"]))
            self.assertEqual(st2["claims"]["unclaimed"], 0)

            # Deleting one cached fragment file must make _context_claim_status treat it as unclaimed
            frag_files = list((work / ".game-l10n/context-progress/fragments" / mf1["chunks"][0]["binding_id"]).glob("*.json"))
            self.assertEqual(len(frag_files), len(mf1["chunks"]))
            frag_files[0].unlink()
            st2_after = _context_claim_status(work, out2 / "relay.json")
            self.assertEqual(st2_after["claims"]["committed"], len(mf1["chunks"]) - 1)
            self.assertEqual(st2_after["claims"]["unclaimed"], 1)

    def test_id_order_preserves_interleaved_sequence(self) -> None:
        pack = ContextPack(
            context_mode="narrative",
            story_summary="S",
            functional_summary="",
            knowledge_summary="",
            global_style_rules=("Style",),
            terminology_rules=(),
            scene_summaries={},
            character_guides={
                "Hero": {"name": "Hero", "personality": "p", "voice": "v", "formality": "f", "address_rules": "a", "speech_rules": ["r"], "relationships": "rel", "evidence_line_ids": ["a1", "b1"]},
            },
            dialogue_contexts={
                "a1": {
                    "target_id": "a1",
                    "speaker": "Hero",
                    "addressee_ids": [],
                    "relationship_state": "ally",
                    "scene_phase": "open",
                    "speech_act": "say",
                    "delivery": "calm",
                    "emotion": "neutral",
                    "situational_register": "casual",
                    "address_form": "name",
                    "register_shift": "baseline",
                    "register_shift_reason": "",
                    "consistency_group_id": "Hero:casual",
                    "consistency_status": "stable",
                    "uncertainties": [],
                    "evidence_line_ids": ["a1", "b1"],
                    "confidence": "high",
                }
            },
            relationship_timeline=(),
            screen_flows={},
            feature_guides={},
            knowledge_nodes={},
            reference_cues=(),
        )
        projected = project_context_pack_duplicates(
            pack,
            {"a1": ["a2"]},
            id_order={"a1": 0, "b1": 1, "a2": 2},
        )
        self.assertEqual(projected.character_guides["Hero"]["evidence_line_ids"], ["a1", "b1", "a2"])
        self.assertEqual(projected.dialogue_contexts["a1"]["evidence_line_ids"], ["a1", "b1"])
        self.assertEqual(projected.dialogue_contexts["a2"]["evidence_line_ids"], ["a2", "b1"])

    def test_atomic_bytes_retries_transient_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "relay-lifecycle.json"
            orig_replace = Path.replace
            attempts = {"n": 0}

            def flaky_replace(self_path: Path, dst: Path) -> Path:
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise PermissionError(5, "Access is denied")
                return orig_replace(self_path, dst)

            with patch.object(Path, "replace", flaky_replace):
                _atomic_bytes(target, b'{"ok":true}\n')

            self.assertEqual(attempts["n"], 3)
            self.assertEqual(target.read_bytes(), b'{"ok":true}\n')
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_cloned_scenes_ignore_positional_context_and_project_scene_summaries(self) -> None:
        def clone_block(prefix: str, scene_id: str, map_file: str, base_order: int, cmd_offset: int) -> list[Segment]:
            return [
                Segment(
                    f"{prefix}-1",
                    "SYNTHETIC CLONED LINE A",
                    speaker="SYN_HERO",
                    scene=scene_id,
                    metadata={
                        "file": map_file,
                        "order": base_order,
                        "json_pointer": f"/events/1/pages/0/list/{cmd_offset}/parameters/0",
                        "display_scope": {"schema": "parr0t.static-scope.v1", "node": scene_id, "status": "conservative_retained"},
                        "display_scope_evidence": {"kind": "positive_display_binding", "evidence_fingerprint": prefix},
                        "protected_tokens": [],
                        "context": {"trigger": 0, "command_index": cmd_offset, "flow_position": cmd_offset},
                    },
                ),
                Segment(
                    f"{prefix}-2",
                    "SYNTHETIC CLONED LINE B",
                    speaker="SYN_ALLY",
                    scene=scene_id,
                    metadata={
                        "file": map_file,
                        "order": base_order + 1,
                        "json_pointer": f"/events/1/pages/0/list/{cmd_offset + 2}/parameters/0",
                        "display_scope": {"schema": "parr0t.static-scope.v1", "node": scene_id, "status": "statically_reachable"},
                        "display_scope_evidence": {"kind": "positive_display_binding", "evidence_fingerprint": prefix + "2"},
                        "protected_tokens": [],
                        "context": {"trigger": 0, "command_index": cmd_offset + 2, "flow_position": cmd_offset + 2},
                    },
                ),
            ]

        segs = clone_block("c1", "scene:10:event:1:page:0", "Map010.json", 0, 5) + clone_block(
            "d1", "scene:99:event:4:page:0", "Map099.json", 500, 12
        )
        plan = build_context_dedup_plan(segs, window=2)
        self.assertEqual([s.id for s in plan["canonical_segments"]], ["c1-1", "c1-2"])
        self.assertEqual(plan["canonical_to_duplicates"], {"c1-1": ["d1-1"], "c1-2": ["d1-2"]})

        pack = ContextPack(
            context_mode="narrative",
            story_summary="Story",
            functional_summary="",
            knowledge_summary="",
            global_style_rules=("Style",),
            terminology_rules=(),
            scene_summaries={
                "scene:10:event:1:page:0": {
                    "scene": "scene:10:event:1:page:0",
                    "summary": "Cloned scene summary",
                    "tone": "calm",
                    "relationship_state": "ally",
                }
            },
            character_guides={
                "SYN_HERO": {"name": "SYN_HERO", "personality": "p", "voice": "v", "formality": "f", "address_rules": "a", "speech_rules": ["r"], "relationships": "rel", "evidence_line_ids": ["c1-1"]},
                "SYN_ALLY": {"name": "SYN_ALLY", "personality": "p", "voice": "v", "formality": "f", "address_rules": "a", "speech_rules": ["r"], "relationships": "rel", "evidence_line_ids": ["c1-2"]},
            },
            dialogue_contexts={
                cid: {
                    "target_id": cid,
                    "speaker": spk,
                    "addressee_ids": [],
                    "relationship_state": "ally",
                    "scene_phase": "open",
                    "speech_act": "say",
                    "delivery": "calm",
                    "emotion": "neutral",
                    "situational_register": "casual",
                    "address_form": "name",
                    "register_shift": "baseline",
                    "register_shift_reason": "",
                    "consistency_group_id": f"{spk}:casual",
                    "consistency_status": "stable",
                    "uncertainties": [],
                    "evidence_line_ids": [cid],
                    "confidence": "high",
                }
                for cid, spk in (("c1-1", "SYN_HERO"), ("c1-2", "SYN_ALLY"))
            },
            relationship_timeline=(),
            screen_flows={},
            feature_guides={},
            knowledge_nodes={},
            reference_cues=(),
        )
        scene_by_id = {s.id: s.scene for s in segs}
        id_order = {s.id: idx for idx, s in enumerate(segs)}
        projected = project_context_pack_duplicates(
            pack, plan["canonical_to_duplicates"], id_order=id_order, scene_by_id=scene_by_id
        )
        self.assertIn("scene:99:event:4:page:0", projected.scene_summaries)
        self.assertEqual(
            projected.scene_summaries["scene:99:event:4:page:0"]["scene"],
            "scene:99:event:4:page:0",
        )
        att = context_attestation_for_mode(segs, projected, context_mode="narrative")
        require_complete_context(att)

    def test_plumbing_context_and_standalone_kinds_dedup_while_preserving_face_index(self) -> None:
        d1 = Segment(
            "d1",
            "SYNTHETIC DLG",
            speaker="",
            scene="s:1",
            metadata={
                "kind": "dialogue",
                "file": "M1.json",
                "context": {
                    "conditions": {"switch1Id": 10},
                    "indent": 0,
                    "trigger": 0,
                    "switch_id": 1,
                    "message": {"face_index": 2},
                    "branches": {"0": "OPT_A"},
                },
            },
        )
        d2 = Segment(
            "d2",
            "SYNTHETIC DLG",
            speaker="",
            scene="s:2",
            metadata={
                "kind": "dialogue",
                "file": "M2.json",
                "context": {
                    "conditions": {"switch1Id": 99},
                    "indent": 2,
                    "trigger": 1,
                    "switch_id": 88,
                    "message": {"face_index": 2},
                    "branches": {"2": "OPT_A"},
                },
            },
        )
        d_diff_face = Segment(
            "d3",
            "SYNTHETIC DLG",
            speaker="",
            scene="s:3",
            metadata={
                "kind": "dialogue",
                "file": "M3.json",
                "context": {"message": {"face_index": 5}, "branches": {"0": "OPT_A"}},
            },
        )
        # Standalone speakerless choice & database items dedup even with different adjacent neighbors
        n1 = Segment("n1", "SYNTHETIC NEIGHBOR 1", speaker="A", scene="s:1", metadata={"kind": "dialogue", "file": "M1.json"})
        c1 = Segment("c1", "SYNTHETIC MENU", speaker="", scene="s:1", metadata={"kind": "choice", "file": "M1.json", "context": {"conditions": {"switch1Id": 1}, "branches": {"0": "X"}}})
        n2 = Segment("n2", "SYNTHETIC NEIGHBOR 2", speaker="B", scene="s:4", metadata={"kind": "dialogue", "file": "M4.json"})
        c2 = Segment("c2", "SYNTHETIC MENU", speaker="", scene="s:4", metadata={"kind": "choice", "file": "M4.json", "context": {"conditions": {"switch1Id": 77}, "branches": {"3": "Y"}}})
        db1 = Segment("db1", "SYNTHETIC POTION", speaker="", scene="Items.json", metadata={"kind": "database", "file": "Items.json", "context": {"record_id": 1, "field": "name"}})
        db2 = Segment("db2", "SYNTHETIC POTION", speaker="", scene="Items.json", metadata={"kind": "database", "file": "Items.json", "context": {"record_id": 9, "field": "name"}})
        db_desc = Segment("db3", "SYNTHETIC POTION", speaker="", scene="Items.json", metadata={"kind": "database", "file": "Items.json", "context": {"record_id": 10, "field": "description"}})

        plan = build_context_dedup_plan([d1, d2, d_diff_face, n1, c1, n2, c2, db1, db2, db_desc], window=2)
        self.assertEqual(plan["canonical_to_duplicates"], {"d1": ["d2"], "c1": ["c2"], "db1": ["db2"]})
        self.assertEqual([s.id for s in plan["canonical_segments"]], ["d1", "d3", "n1", "c1", "n2", "db1", "db3"])

        plan_zero = build_context_dedup_plan([c1, c2, db1, db2], window=0)
        self.assertEqual(plan_zero["deduplicated_records"], 0)

        no_scene = Segment("ns1", "SYNTHETIC CHOICE", speaker="", scene="", metadata={"kind": "choice", "file": "M1.json"})
        has_scene = Segment("hs1", "SYNTHETIC CHOICE", speaker="", scene="Map099", metadata={"kind": "choice", "file": "M2.json"})
        scene_plan = build_context_dedup_plan([no_scene, has_scene], window=2)
        self.assertEqual(scene_plan["deduplicated_records"], 0)


if __name__ == "__main__":
    unittest.main()
