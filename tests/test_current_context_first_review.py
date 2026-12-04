from __future__ import annotations

import argparse
import io
import hashlib
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch
from zipfile import BadZipFile, ZipFile

from game_l10n.context_analysis import build_context_preflight, context_contract_fingerprints, merge_context_parts
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.coverage import save_inventory_attestation
from game_l10n.data_plane_task import (
    _check_reviewed_text_archive,
    CONTEXT_FRAGMENT_SCHEMA, _context_localization, _validate_context_fragment, _write_context_manifest,
)
from game_l10n.errors import ConfigurationError
from game_l10n.filesystem_package import build_filesystem_package
from game_l10n.formats import read_segments, read_translation_results, write_results
from game_l10n.models import AttemptRecord, Segment, TranslationResult
from game_l10n.native_pass import import_native_wave, prepare_native_tasks
from game_l10n.native_approval_collection import _validate_current_context_approval_collections
from game_l10n.native_review import (
    _bound_result, _current_context_first_review_task_output, _lock_review_approvals,
    _prepare_packaged_draft_review, _review_admission, _review_approval_path, _review_approval_state,
    collect_native_review, collect_native_rewrite,
)
from game_l10n.native_runtime import RUNTIME_PATH, RUNTIME_SCHEMA
from game_l10n.prompts import _shared_context
from game_l10n.release_checkpoint import CHECKPOINT_NAME, LOCAL_INTEGRITY_SCHEMA
from game_l10n.store import stable_hash
from tests import write_semantic_result_rows
from game_l10n.steam import SteamPackageError
from tests.test_coverage import write_inventory


class CurrentContextFirstReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = root = Path(temporary.name).resolve()
        establish_control_plane_entry(root)
        self.model, self.provider = "synthetic/reviewer", "native-review-fallback"
        self.config = {"project": {"context_mode": "functional", "target_language": "ko"},
                       "routing": {"review_triagers": ["native-triage"],
                                   "reviewers": ["native-strong", self.provider],
                                   "rewriters": [self.provider],
                                   "review_model_call_limits": {self.model: 4}},
                       "model_policy": {"source": "user_prompt", "native_roles": {"review-fallback": self.model}}}
        (root / "game-l10n.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.primary, independent = root / "primary.json", root / "independent.json"
        segments = [Segment(f"synthetic-{i}", f"Synthetic label {i}", previous="Current neighboring label", next="",
                            metadata={"file": "synthetic.json", "location": f"/labels/{i}",
                                      "source_location": {"file": "synthetic.json", "path": ["labels", i]},
                                      "storage_role": "display_value", "display_binding_id": f"synthetic-{i}",
                                      "display_scope_evidence": {"kind": "positive_display_binding",
                                          "source_sha256": hashlib.sha256(f"Synthetic label {i}".encode()).hexdigest()}})
                    for i in range(2)]
        for path, method in ((self.primary, "primary"), (independent, "independent")):
            write_inventory(path, method, [asdict(row) for row in segments])
        state = save_inventory_attestation(root, self.primary, independent)
        self.segments = read_segments(self.primary)
        runtime = {"schema": RUNTIME_SCHEMA, "host": "codex", "control_generation": 1,
                   "models": {self.provider: self.model}}
        path = root / RUNTIME_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**runtime, "fingerprint": stable_hash(runtime)}), encoding="utf-8")
        localization = _context_localization(root, self.config)
        _, manifest = _write_context_manifest(root, segments=self.segments,
            preflight=build_context_preflight(self.segments), source_inventory_fingerprint=state["primary_fingerprint"],
            context_mode="functional", chunk_chars=30000, contract_fingerprints=context_contract_fingerprints(),
            localization=localization)
        self.assertEqual(len(manifest["chunks"]), 1)
        chunk = manifest["chunks"][0]
        part = {"status": "success", "reason": "", "global_style_rules": ["Keep synthetic labels concise."],
                "terminology_rules": [], "reference_cues": [], "functional_summary": "Synthetic screen.",
                "screens": [{"screen": "synthetic", "purpose": "Synthetic labels", "actions": [],
                             "states": [], "constraints": [], "evidence_line_ids": [s.id for s in self.segments]}],
                "features": []}
        unsigned = {"binding": chunk["binding"], "provider": "synthetic-context", "context_part": part}
        fragment = {"schema": CONTEXT_FRAGMENT_SCHEMA, "binding_id": chunk["binding_id"],
                    "result_id": stable_hash(unsigned), **unsigned}
        _validate_context_fragment(fragment, binding=chunk["binding"], rows=chunk["rows"])
        fragment_path = root / ".game-l10n/context-progress/fragments" / chunk["binding_id"] / "synthetic.json"
        fragment_path.parent.mkdir(parents=True)
        fragment_path.write_text(json.dumps(fragment), encoding="utf-8")
        pack = merge_context_parts([part], "functional")
        self.qualified = []
        for row in self.segments:
            focus = _shared_context(localization["project"], row, localization["glossary"], None, pack, focused=True)
            evidence = {k: focus[k] for k in ("localization_context", "narrative_context", "functional_context",
                                            "knowledge_context", "relevant_reference_cues", "character", "glossary")
                        if focus[k]}
            self.qualified.append(replace(row, metadata={**row.metadata, "parr0t_focused_context": evidence,
                                                         "parr0t_context_fragment_id": fragment["result_id"]}))
        self.workset = root / "qualified.json"
        self.workset_payload = {"schema": "parr0t.context-qualified-workset.v1", "adjacency": "bound",
                                "context_manifest_id": manifest["manifest_id"],
                                "segments": [asdict(row) for row in self.qualified]}
        self.workset.write_text(json.dumps(self.workset_payload), encoding="utf-8")
        self.originals = [TranslationResult(row.id, row.source, "\ubc88\uc5ed", translator="synthetic-author",
            status="accepted_unreviewed", candidate_generation=7, candidate_digest=stable_hash("\ubc88\uc5ed"),
            acceptance_authority="user_policy", metadata={"delivery_inclusion_authority": "user",
                "content_provenance": {"model": "synthetic/author"}}, attempts=[
                    AttemptRecord("translation", "synthetic-author", "success", model="synthetic/author"),
                    AttemptRecord("review", self.provider, "error", model=self.model, candidate_generation=7)])
                          for row in self.segments]
        self.archive = root / "synthetic.zip"
        self.write_package()

    def write_package(self, *, checkpoint_id=None):
        root = self.root
        write_results(root / "drafts.json", self.originals)
        write_inventory(root / "original-source-only.json", "primary", [asdict(row) for row in self.segments])
        result_digest = hashlib.sha256((root / "drafts.json").read_bytes()).hexdigest()
        targets = {row.segment_id: stable_hash(row.to_dict()) for row in self.originals
                   if row.status == "accepted_unreviewed"}
        proof = {"schema": "parr0t.integrity-snapshot-user-acceptance.v1",
                 "inventory_fingerprint": stable_hash("historical"),
                 "result_sha256": result_digest, "targets": targets}
        acceptance = root / "acceptance.json"
        acceptance.write_text(json.dumps(proof), encoding="utf-8")
        self.binding = {"schema": "parr0t.reviewed-text-package-input.v1", "inventory": "original-source-only.json",
                        "inventory_fingerprint": proof["inventory_fingerprint"],
                        "inventory_sha256": hashlib.sha256((root / "original-source-only.json").read_bytes()).hexdigest(),
                        "result": "drafts.json", "result_sha256": result_digest,
                        "reviewed": len(self.originals) - len(targets), "user_accepted": len(targets),
                        "current_snapshot": True, "require_selected_files": True,
                        "acceptance_receipt": {"path": "acceptance.json",
                            "sha256": hashlib.sha256(acceptance.read_bytes()).hexdigest()}}
        entries = [{"id": row.segment_id, "status": row.status, "target": row.text,
                    "source_sha256": hashlib.sha256(row.source.encode()).hexdigest(),
                    "target_sha256": hashlib.sha256(row.text.encode()).hexdigest(),
                    "integrity_evidence_sha256": stable_hash(row.to_dict())} for row in self.originals]
        if checkpoint_id is not None:
            entries[0]["id"] = checkpoint_id
        checkpoint = root / "checkpoint.json"
        checkpoint.write_text(json.dumps({"schema": LOCAL_INTEGRITY_SCHEMA,
            "patch_id": "synthetic", "release_id": "partial-synthetic",
            "ownership": {"owner": "Synthetic fixture", "license": "MIT"},
            "source_inventory": {"method": "synthetic", "fingerprint": proof["inventory_fingerprint"],
                                 "target_count": len(entries)},
            "language": {"source": "en", "target": "ko"}, "entries": entries}), encoding="utf-8")
        payload = root / "payload"
        payload.mkdir(exist_ok=True)
        (payload / "synthetic.json").write_text(json.dumps({"labels": [row.text for row in self.originals]}),
                                               encoding="utf-8")
        spec = root / "spec.json"
        spec.write_text(json.dumps({"patch_id": "synthetic", "release_id": "partial-synthetic",
            "display_name": "Synthetic fixture", "checkpoint_file": checkpoint.name,
            "target": {"required_files": ["synthetic-game.exe"]}}), encoding="utf-8")
        build_filesystem_package(payload, spec, self.archive, required_for_distribution=False)
        self.archive_digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def mixed_package(self):
        self.originals[1] = replace(self.originals[1], status="reviewed", acceptance_authority="reviewer",
            review_outcome="approved", attempts=[*self.originals[1].attempts,
                AttemptRecord("review", self.provider, "approved", model=self.model, candidate_generation=7)])
        self.write_package()
        legacy = self.originals[1]
        receipt = _review_approval_path(self.root, legacy.segment_id, legacy.source,
                                       legacy.candidate_generation, legacy.candidate_digest)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps({"schema": "parr0t.native-review-approval.v1"}), encoding="utf-8")
        self.workset.write_text(json.dumps({**self.workset_payload, "segments": [asdict(self.qualified[0])]}),
                                encoding="utf-8")

    def prepare(self, name="output", paths=None, max_calls=4, selection_mode="strict"):
        return _prepare_packaged_draft_review(self.root, self.archive, self.binding, self.root / name,
            archive_sha256=self.archive_digest,
            expected_records=sum(row.status == "accepted_unreviewed" for row in self.originals),
            max_calls=max_calls, config=self.config,
            target_language="ko", engine_controls=re.compile(r"\\!"), glossary=[],
            worksets=paths if paths is not None else [self.workset], current_context_selection=selection_mode)

    def test_new_review_preserves_candidate_calls_and_collects_current_context_approval(self):
        originals = {name: (self.root / name).read_bytes() for name in
                     ("drafts.json", "acceptance.json", "original-source-only.json", "synthetic.zip")}
        prepared = self.prepare()
        source = self.root / prepared["input"]
        rows = read_segments(source)
        for row, original, qualified in zip(rows, self.originals, self.qualified, strict=True):
            recovered = _bound_result(row)
            self.assertEqual((recovered.source, recovered.text, recovered.translator,
                              recovered.candidate_generation, recovered.candidate_digest),
                             (original.source, original.text, original.translator,
                              original.candidate_generation, original.candidate_digest))
            self.assertEqual([asdict(a) for a in recovered.attempts], [asdict(a) for a in original.attempts])
            self.assertEqual(recovered.metadata["content_provenance"], original.metadata["content_provenance"])
            self.assertEqual(row.previous, qualified.previous)
            self.assertEqual(row.metadata["parr0t_focused_context"], qualified.metadata["parr0t_focused_context"])
        _review_admission(self.root, rows, self.config["routing"], stage="review")
        tasks = _current_context_first_review_task_output(self.root, source, rows)
        prepared_tasks = prepare_native_tasks(self.root, source, rows, tasks, pass_kind="review", review_tier="strong",
            route_binding={"provider": self.provider, "model": self.model, "attempt": 1})
        manifest_path = Path(prepared_tasks["manifest"])
        repeated_tasks = prepare_native_tasks(self.root, source, rows, tasks, pass_kind="review", review_tier="strong",
            route_binding={"provider": self.provider, "model": self.model, "attempt": 1})
        self.assertTrue(repeated_tasks["cached"])
        manifest = json.loads(manifest_path.read_bytes())
        results = self.root / "results"
        results.mkdir()
        for task in manifest["tasks"]:
            payloads = [json.loads(line) for line in (tasks / task["file"]).read_text(encoding="utf-8").splitlines()]
            write_semantic_result_rows(results / task["file"], [{"target_id": row["target_id"], "status": "success",
                "text": '{"verdict":"ok","issues":[]}', "issues": []} for row in payloads], manifest=manifest)
        for wave in sorted({task["wave"] for task in manifest["tasks"]}):
            import_native_wave(self.root, manifest_path, results, wave)
        collected = self.root / "collected"
        result = collect_native_review(self.root, source, manifest_path, collected, tier="strong", target_language="ko",
                                       packaged_engine_controls=lambda: re.compile(r"\\!"))
        self.assertEqual(result["accepted"], 2)
        accepted = read_translation_results(collected / "accepted.json")
        self.assertTrue(all(row.acceptance_authority == "reviewer" for row in accepted))
        self.assertTrue(all(len(row.attempts) == 3 for row in accepted))
        again = self.prepare("different-output")
        self.assertEqual(again["queued"], 0)
        self.assertEqual(again["already_reviewed_or_held"], 2)
        for name, body in originals.items():
            self.assertEqual((self.root / name).read_bytes(), body)
        report = self.validate_collections(collected / "accepted.json")
        self.assertEqual(report["approved_target_ids"], sorted(row.segment_id for row in accepted))
        self.assertEqual(report["unique_approval_receipts"], 2)
        self.assertEqual(report["legacy_approvals_promoted"], 0)
        self.assertEqual(_review_approval_state(self.root, accepted[0], segment=self.segments[0])[0],
                         "context_mismatch_held")
        self.assertIn(self.workset.name, report["files"])

    def validate_collections(self, *collections):
        return _validate_current_context_approval_collections(self.root, collections,
            current_source=self.primary, qualified_worksets=[self.workset], config=self.config)

    def collect_fresh_wave(self, source, name, text, *, rewrite=False):
        segments = read_segments(source)
        tasks = (_current_context_first_review_task_output(self.root, source, segments)
                 if not rewrite else None) or self.root / name / "tasks"
        prepared = prepare_native_tasks(self.root, source, segments, tasks,
            pass_kind="rewrite" if rewrite else "review",
            **({} if rewrite else {"review_tier": "strong"}),
            route_binding={"provider": self.provider, "model": self.model, "attempt": 1})
        manifest_path = Path(prepared["manifest"])
        manifest = json.loads(manifest_path.read_bytes())
        results = self.root / name / "results"
        results.mkdir(parents=True)
        for task in manifest["tasks"]:
            payloads = [json.loads(line) for line in (tasks / task["file"]).read_text(encoding="utf-8").splitlines()]
            write_semantic_result_rows(results / task["file"], [{"target_id": row["target_id"], "status": "success",
                "text": text[row["target_id"]] if isinstance(text, dict) else text, "issues": []}
                for row in payloads], manifest=manifest)
        for wave in sorted({task["wave"] for task in manifest["tasks"]}):
            import_native_wave(self.root, manifest_path, results, wave)
        collected = self.root / name / "collected"
        if rewrite:
            collect_native_rewrite(self.root, source, manifest_path, collected, target_language="ko")
        else:
            collect_native_review(self.root, source, manifest_path, collected, tier="strong", target_language="ko",
                packaged_engine_controls=lambda: re.compile(r"\\!"))
        return collected

    def test_fresh_collections_union_nested_rewrite_confirmation_and_overlap(self):
        prepared = self.prepare()
        source = self.root / prepared["input"]
        first = self.collect_fresh_wave(source, "first", {
            self.qualified[0].id: '{"verdict":"ok","issues":[]}',
            self.qualified[1].id: '{"verdict":"rewrite","issues":["fluency"]}'})
        rewritten = self.collect_fresh_wave(first / "rewrite-input.jsonl", "rewrite", "\uc218\uc815 \ubc88\uc5ed", rewrite=True)
        confirmation = self.collect_fresh_wave(rewritten / "confirmation-input.jsonl",
            "rewrite/nested/confirmation", '{"verdict":"ok","issues":[]}')
        corrected = read_translation_results(confirmation / "accepted.json")[0]
        self.assertEqual(corrected.candidate_generation, self.originals[1].candidate_generation + 1)
        # Different collection locators can repeat the very same receipt. The
        # union remains occurrence-based, not record-count arithmetic.
        overlap = self.root / "overlap.json"
        write_results(overlap, read_translation_results(first / "accepted.json"))
        report = self.validate_collections(first / "accepted.json", confirmation / "accepted.json", overlap)
        self.assertEqual((report["validated_records"], report["approved_targets"],
                          report["unique_approval_receipts"], report["overlapping_records"]), (3, 2, 2, 1))
        self.assertEqual(report["approved_target_ids"], sorted(row.id for row in self.qualified))
        self.assertEqual(report["receipts_rewritten"], 0)
        self.assertIn(confirmation.relative_to(self.root).as_posix() + "/accepted.json", report["files"])

    def test_fresh_collection_reproduces_intersection_and_rejects_tampering(self):
        self.originals = self.originals[:1]
        self.write_package()
        prepared = self.prepare(selection_mode="intersect-package")
        first = self.collect_fresh_wave(self.root / prepared["input"], "first", '{"verdict":"ok","issues":[]}')
        collection = first / "accepted.json"
        report = self.validate_collections(collection, collection)
        self.assertEqual((report["approved_targets"], report["collections"]), (1, 1))
        row = read_translation_results(collection)[0]
        receipt_path = _review_approval_path(self.root, row.segment_id, row.source,
            row.candidate_generation, row.candidate_digest)
        authority = self.root / row.metadata["packaged_draft_review"]["current_context_first_review"]["authority"]
        for path in (self.workset, authority, receipt_path):
            before = path.read_bytes()
            with self.subTest(path=path.name):
                payload = json.loads(before)
                payload["tampered"] = True
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises((ValueError, ConfigurationError)):
                    self.validate_collections(collection)
                path.write_bytes(before)
        before = collection.read_bytes()
        write_results(collection, [replace(row, candidate_generation=row.candidate_generation + 1)])
        with self.assertRaises((ValueError, ConfigurationError)):
            self.validate_collections(collection)
        collection.write_bytes(before)

    def test_fresh_collection_never_promotes_legacy_approvals(self):
        self.mixed_package()
        prepared = self.prepare()
        first = self.collect_fresh_wave(self.root / prepared["input"], "first", '{"verdict":"ok","issues":[]}')
        legacy_collection = self.root / "legacy.json"
        write_results(legacy_collection, [self.originals[1]])
        with self.assertRaisesRegex(ValueError, "APPROVAL_COLLECTION_INVALID"):
            self.validate_collections(first / "accepted.json", legacy_collection)

    def test_fresh_collection_rejects_copied_initial_source_even_with_rehashed_receipt(self):
        prepared = self.prepare()
        source = self.root / prepared["input"]
        first = self.collect_fresh_wave(source, "first", '{"verdict":"ok","issues":[]}')
        row = read_translation_results(first / "accepted.json")[0]
        approval_path = _review_approval_path(self.root, row.segment_id, row.source,
            row.candidate_generation, row.candidate_digest)
        approval = json.loads(approval_path.read_bytes())
        manifest_path = self.root / approval["provenance"]["manifest"]
        manifest = json.loads(manifest_path.read_bytes())
        copied = self.root / "copied-initial-source.json"
        copied.write_bytes(source.read_bytes())
        manifest["source_artifact"] = copied.relative_to(self.root).as_posix()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        approval["provenance"]["manifest_fingerprint"] = stable_hash(manifest)
        approval["receipt_sha256"] = stable_hash({key: value for key, value in approval.items()
                                                 if key != "receipt_sha256"})
        approval_path.write_text(json.dumps(approval), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.validate_collections(first / "accepted.json")

    def test_output_rename_and_workset_repartition_do_not_reset_queue_or_call_scope(self):
        first = self.prepare()
        original_queue = (self.root / first["input"]).read_bytes()
        part = self.root / "subset.json"
        part.write_text(json.dumps({**self.workset_payload, "segments": self.workset_payload["segments"][:1]}),
                        encoding="utf-8")
        repeated = self.prepare("renamed-output", [part])
        self.assertEqual(repeated["queued"], 0)
        self.assertEqual(repeated["already_queued"], 1)
        self.assertEqual(repeated["existing_review_inputs"], [first["input"]])
        self.assertEqual((self.root / first["input"]).read_bytes(), original_queue)
        source = self.root / first["input"]
        rows = read_segments(source)
        copied = self.root / "copied-input.json"
        copied.write_bytes(source.read_bytes())
        with self.assertRaisesRegex(ValueError, "FIRST_REVIEW_BINDING_CHANGED"):
            _current_context_first_review_task_output(self.root, copied, rows)
        self.config["routing"]["review_model_call_limits"][self.model] = 5
        (self.root / "game-l10n.json").write_text(json.dumps(self.config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "FIRST_REVIEW_ALREADY_BOUND"):
            self.prepare("extra-output", max_calls=5)

    def test_changed_identity_source_or_qualification_never_issues_queue(self):
        original = self.workset.read_bytes()
        for change in ("id", "source", "focus", "manifest"):
            with self.subTest(change=change):
                payload = json.loads(original)
                row = payload["segments"][0]
                if change in {"id", "source"}:
                    row[change] += " changed"
                elif change == "focus":
                    row["metadata"]["parr0t_focused_context"] = {"functional_context": {"summary": "Unbound"}}
                else:
                    payload.pop("context_manifest_id")
                self.workset.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_INVALID"):
                    self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_invalid_user_acceptance_is_not_normalized(self):
        self.binding.pop("current_snapshot")
        with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_INPUT"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_existing_approved_and_held_legacy_review_are_not_replayed(self):
        for index, qualified in enumerate(self.qualified):
            approved = replace(self.originals[index], status="reviewed", acceptance_authority="reviewer")
            if index == 0:
                _lock_review_approvals(self.root, [approved], contexts=[qualified],
                                       provenance={"kind": "synthetic_fixture"})
            write_results(self.root / f"batches/prior-{index}/accepted.json", [approved])
        prepared = self.prepare()
        self.assertEqual(prepared["queued"], 0)
        self.assertEqual(prepared["already_reviewed_or_held"], 2)
        self.assertIsNone(prepared["input"])

    def test_real_mixed_package_queues_only_accepted_draft_without_granting_legacy_delivery(self):
        self.mixed_package()
        files = [self.archive, self.root / "drafts.json", self.root / "acceptance.json", self.workset]
        before = {path: path.read_bytes() for path in files}
        with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_BINDING"):
            _check_reviewed_text_archive(self.root, self.archive, self.binding)
        result = self.prepare()
        self.assertEqual(result["queued"], 1)
        pending = read_segments(self.root / result["input"])
        self.assertEqual([row.id for row in pending], [self.originals[0].segment_id])
        self.assertEqual(_bound_result(pending[0]).attempts, self.originals[0].attempts)
        self.assertEqual(read_translation_results((self.root / result["input"]).parent / "accepted.json"), [])
        with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_BINDING"):
            _check_reviewed_text_archive(self.root, self.archive, self.binding)
        for path, body in before.items():
            self.assertEqual(path.read_bytes(), body)
        self.assertEqual(_review_approval_state(self.root, self.originals[1])[0], "legacy_context_held")

    def test_mixed_package_legacy_reviewer_cannot_be_selected(self):
        self.mixed_package()
        self.workset.write_text(json.dumps(self.workset_payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_INVALID"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_explicit_intersection_validates_broad_workset_and_preserves_originals(self):
        self.originals = self.originals[:1]
        self.write_package()
        before = {path: path.read_bytes() for path in
                  (self.workset, self.archive, self.root / "drafts.json", self.root / "acceptance.json")}
        with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_INVALID"):
            self.prepare()
        result = self.prepare(selection_mode="intersect-package")
        self.assertEqual((result["records"], result["total_qualified"], result["selected"],
                          result["nonpackage_pending"], result["queued"]), (1, 2, 1, 1, 1))
        self.assertEqual(result["selection_mode"], "intersect-package")
        self.assertEqual(result["status"], "review_queued")
        pending = read_segments(self.root / result["input"])
        self.assertEqual([row.id for row in pending], [self.originals[0].segment_id])
        self.assertEqual(_bound_result(pending[0]).attempts, self.originals[0].attempts)
        state = pending[0].metadata["_parr0t_review_state"]["metadata"]["packaged_draft_review"]
        authority = json.loads((self.root / state["current_context_first_review"]["authority"]).read_bytes())
        self.assertEqual(authority["selection_mode"], "intersect-package")
        self.assertEqual(authority["current_context"]["nonpackage_pending"], 1)
        again = self.prepare("renamed-output", selection_mode="intersect-package")
        self.assertEqual((again["queued"], again["already_queued"]), (0, 1))
        self.assertEqual(again["existing_review_inputs"], [result["input"]])
        queue = self.root / result["input"]
        self.assertEqual(_current_context_first_review_task_output(self.root, queue, pending), queue.parent / "tasks")
        for path, body in before.items():
            self.assertEqual(path.read_bytes(), body)

    def test_intersection_rejects_corrupt_nonpackage_rows_before_queue(self):
        self.originals = self.originals[:1]
        self.write_package()
        original = self.workset.read_bytes()
        for change in ("id", "source", "focus", "fragment", "display", "duplicate"):
            with self.subTest(change=change):
                payload = json.loads(original)
                row = payload["segments"][1]
                if change in {"id", "source"}:
                    row[change] += " changed"
                elif change == "focus":
                    row["metadata"]["parr0t_focused_context"] = {"functional_context": {"summary": "Unbound"}}
                elif change == "fragment":
                    row["metadata"]["parr0t_context_fragment_id"] = "0" * 64
                elif change == "display":
                    row["metadata"]["storage_role"] = "control_key"
                else:
                    payload["segments"].append(row)
                self.workset.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.prepare(selection_mode="intersect-package")
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_intersection_rejects_duplicate_nonpackage_target_across_worksets(self):
        self.originals = self.originals[:1]
        self.write_package()
        duplicate = self.root / "duplicate.json"
        duplicate.write_text(json.dumps({**self.workset_payload,
            "segments": self.workset_payload["segments"][1:]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_INVALID"):
            self.prepare(paths=[self.workset, duplicate], selection_mode="intersect-package")
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_intersection_empty_overlap_is_pending_not_completed_or_queued(self):
        self.originals = self.originals[:1]
        self.write_package()
        self.workset.write_text(json.dumps({**self.workset_payload,
            "segments": self.workset_payload["segments"][1:]}), encoding="utf-8")
        with patch("game_l10n.native_review._bound_delivery_snapshots", side_effect=AssertionError("unneeded scan")):
            result = self.prepare(selection_mode="intersect-package")
        self.assertEqual((result["records"], result["total_qualified"], result["selected"],
                          result["nonpackage_pending"], result["queued"]), (1, 1, 0, 1, 0))
        self.assertEqual(result["status"], "no_package_overlap")
        self.assertIsNone(result["input"])
        self.assertEqual(result["existing_review_inputs"], [])
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/queues").exists())

    def test_intersection_never_reopens_legacy_approved_rows(self):
        self.mixed_package()
        self.workset.write_text(json.dumps(self.workset_payload), encoding="utf-8")
        legacy = self.originals[1]
        receipt = _review_approval_path(self.root, legacy.segment_id, legacy.source,
                                       legacy.candidate_generation, legacy.candidate_digest)
        before = receipt.read_bytes(), (self.root / "drafts.json").read_bytes()
        result = self.prepare(selection_mode="intersect-package")
        self.assertEqual((result["records"], result["total_qualified"], result["selected"],
                          result["nonpackage_pending"], result["queued"]), (1, 2, 1, 1, 1))
        self.assertEqual([row.id for row in read_segments(self.root / result["input"])],
                         [self.originals[0].segment_id])
        self.assertEqual((receipt.read_bytes(), (self.root / "drafts.json").read_bytes()), before)
        self.assertEqual(_review_approval_state(self.root, legacy)[0], "legacy_context_held")

    def test_selection_mode_is_bound_without_reopening_the_same_candidate(self):
        first = self.prepare()
        with self.assertRaisesRegex(ValueError, "FIRST_REVIEW_ALREADY_BOUND"):
            self.prepare("renamed-output", selection_mode="intersect-package")
        self.assertTrue((self.root / first["input"]).is_file())

    def test_intersection_preserves_exact_model_aggregate_cap_across_generations(self):
        self.config["routing"]["review_model_call_limits"][self.model] = 40
        (self.root / "game-l10n.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.originals = self.originals[:1]
        self.originals[0].attempts.extend(AttemptRecord("review", "other-route", "error", model=self.model,
            candidate_generation=generation) for generation in range(39))
        self.write_package()
        result = self.prepare(max_calls=40, selection_mode="intersect-package")
        self.assertEqual((result["selected"], result["model_limit"], result["queued"]), (1, 1, 0))
        self.assertIsNone(result["input"])

    def test_intersection_validates_bound_proof_without_loading_unrelated_chunk_payloads(self):
        manifest_id = self.workset_payload["context_manifest_id"]
        manifest_root = self.root / ".game-l10n/context-progress/manifests"
        manifest = json.loads((manifest_root / (manifest_id + ".json")).read_bytes())
        manifest.pop("manifest_id")
        manifest["chunks"].append({"binding_id": "unrelated-binding", "initial_status": "pending",
                                   "payload_sha256": "0" * 64})
        manifest["manifest_id"] = stable_hash(manifest)
        (manifest_root / (manifest["manifest_id"] + ".json")).write_text(json.dumps(manifest), encoding="utf-8")
        self.workset.write_text(json.dumps({**self.workset_payload,
            "context_manifest_id": manifest["manifest_id"]}), encoding="utf-8")
        self.originals = self.originals[:1]
        self.write_package()
        result = self.prepare(selection_mode="intersect-package")
        self.assertEqual((result["selected"], result["nonpackage_pending"], result["queued"]), (1, 1, 1))

    def test_mixed_package_corrupt_archive_rejects_before_queue(self):
        self.mixed_package()
        self.archive.write_bytes(b"not a ZIP archive")
        self.archive_digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        with self.assertRaises(BadZipFile):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_mixed_package_payload_digest_corruption_rejects_before_queue(self):
        self.mixed_package()
        with ZipFile(self.archive) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        entries["payload/synthetic.json"] = b"corrupted payload"
        with ZipFile(self.archive, "w") as archive:
            for name, body in entries.items():
                archive.writestr(name, body)
        self.archive_digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        with self.assertRaisesRegex(SteamPackageError, "Payload digest mismatch"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_mixed_package_result_id_mismatch_rejects_before_queue(self):
        self.mixed_package()
        self.write_package(checkpoint_id="different-result-id")
        with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_BINDING"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_mixed_package_exact_selected_acceptance_is_required(self):
        self.mixed_package()
        acceptance = self.root / "acceptance.json"
        proof = json.loads(acceptance.read_bytes())
        proof["targets"][self.originals[0].segment_id] = "0" * 64
        acceptance.write_text(json.dumps(proof), encoding="utf-8")
        self.binding["acceptance_receipt"]["sha256"] = hashlib.sha256(acceptance.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, "E_PACKAGED_DRAFT_REVIEW_SCOPE"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_mixed_package_changed_current_context_rejects_before_queue(self):
        self.mixed_package()
        payload = json.loads(self.workset.read_bytes())
        payload["segments"][0]["metadata"]["parr0t_context_fragment_id"] = "0" * 64
        self.workset.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_INVALID"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_mixed_package_bad_signature_remains_invalid_not_reapproved(self):
        self.mixed_package()
        legacy = self.originals[1]
        receipt = _review_approval_path(self.root, legacy.segment_id, legacy.source,
                                       legacy.candidate_generation, legacy.candidate_digest)
        receipt.write_text(json.dumps({"schema": "parr0t.native-review-approval.v2",
                                       "receipt_sha256": "0" * 64}), encoding="utf-8")
        before = receipt.read_bytes()
        self.assertEqual(_review_approval_state(self.root, legacy)[0], "invalid_receipt")
        result = self.prepare()
        self.assertEqual([row.id for row in read_segments(self.root / result["input"])],
                         [self.originals[0].segment_id])
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(_review_approval_state(self.root, legacy)[0], "invalid_receipt")
        with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_BINDING"):
            _check_reviewed_text_archive(self.root, self.archive, self.binding)

    def test_mixed_package_bound_inventory_and_result_bytes_are_required(self):
        self.mixed_package()
        for name in ("original-source-only.json", "drafts.json"):
            path = self.root / name
            before = path.read_bytes()
            with self.subTest(name=name):
                path.write_bytes(before + b"\n")
                with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_INPUT"):
                    self.prepare()
                self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())
                path.write_bytes(before)

    def test_mixed_package_checkpoint_byteproof_is_required(self):
        self.mixed_package()
        with ZipFile(self.archive) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        entries[CHECKPOINT_NAME] += b"\n"
        with ZipFile(self.archive, "w") as archive:
            for name, body in entries.items():
                archive.writestr(name, body)
        self.archive_digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        with self.assertRaisesRegex(SteamPackageError, "checkpoint binding is invalid"):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_sdk_command_limits_mixed_archive_admission_to_qualified_first_review(self):
        from game_l10n.cli import cmd_prepare_packaged_draft_review
        from game_l10n.data_plane_task import VERIFIED_PARTIAL_PACKAGE_PURPOSE

        self.mixed_package()
        stage = self.root / ".game-l10n/data-plane/synthetic"
        stage.mkdir(parents=True)
        task = {"task_id": "synthetic", "purpose": VERIFIED_PARTIAL_PACKAGE_PURPOSE,
                "verified_partial_package": self.binding, "output_artifact": "synthetic.zip"}
        relay_path = stage / "relay.json"
        relay_path.write_text("{}", encoding="utf-8")
        relay = {"task_path": ".game-l10n/data-plane/synthetic/task.json"}
        (stage / "receipt.json").write_text(json.dumps({"task_id": task["task_id"], "status": "success",
            "execution": {"complete": True}, "artifact_paths": ["synthetic.zip"]}), encoding="utf-8")
        args = argparse.Namespace(workspace=str(self.root), user_requested=True, base_relay=str(relay_path),
            base_sha256=self.archive_digest, output="output", records=1, max_calls=4, qualified_workset=[],
            current_context_selection="strict",
            dialogue_tone=False, tone_cohort=None, accepted=[], lineage_manifest=[])
        # Only SDK/control-plane boundaries are supplied; archive, acceptance, context,
        # candidate selection and queue issuance use the production implementation.
        with patch("game_l10n.cli.load_config", return_value=self.config), \
                patch("game_l10n.cli.require_sdk_activation", return_value={}), \
                patch("game_l10n.cli._load_bound_data_plane_relay", return_value=(relay, task)), \
                patch("game_l10n.cli.language_binding", return_value={"target_language": "ko"}), \
                patch("game_l10n.cli._reviewed_text_engine_controls", return_value=re.compile(r"\\!")), \
                patch("game_l10n.cli._native_review_integrity_options", return_value={"glossary": []}):
            with self.assertRaisesRegex(ConfigurationError, "E_REVIEWED_TEXT_PACKAGE_BINDING"):
                cmd_prepare_packaged_draft_review(args)
            args.qualified_workset = [str(self.workset)]
            output = io.StringIO()
            self.workset.write_text(json.dumps(self.workset_payload), encoding="utf-8")
            args.current_context_selection = "intersect-package"
            with redirect_stdout(output):
                self.assertEqual(cmd_prepare_packaged_draft_review(args), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["queued"], 1)
        self.assertEqual((result["total_qualified"], result["selected"], result["nonpackage_pending"]), (2, 1, 1))
        self.assertEqual([row.id for row in read_segments(self.root / result["input"])],
                         [self.originals[0].segment_id])
        self.assertEqual(_review_approval_state(self.root, self.originals[1])[0], "legacy_context_held")

    def test_mixed_package_error_envelope_recovery_remains_first_review_only(self):
        from game_l10n.cli import _reviewed_text_artifact_path

        self.mixed_package()
        task = {"output_artifact": "synthetic.zip", "verified_partial_package": self.binding}
        receipt = {"status": "error", "issue_codes": ["malformed_response"], "artifact_paths": []}
        before = json.dumps(receipt, sort_keys=True), self.archive.read_bytes()
        with patch("game_l10n.native_runtime.require_native_workers_ended"):
            self.assertIsNone(_reviewed_text_artifact_path(self.root, self.root / "relay.json", task, receipt))
            self.assertEqual(_reviewed_text_artifact_path(
                self.root, self.root / "relay.json", task, receipt, first_review=True), self.archive)
        self.assertEqual((json.dumps(receipt, sort_keys=True), self.archive.read_bytes()), before)
        with patch("game_l10n.native_runtime.require_native_workers_ended", side_effect=ValueError("worker active")):
            self.assertIsNone(_reviewed_text_artifact_path(
                self.root, self.root / "relay.json", task, receipt, first_review=True))

    def test_current_source_attestation_change_is_not_a_new_qualification(self):
        payload = json.loads(self.primary.read_bytes())
        payload["segments"][0]["source"] += " changed"
        self.primary.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(ConfigurationError):
            self.prepare()
        self.assertFalse((self.root / ".game-l10n/native/current-context-first-review/bindings.json").exists())

    def test_bound_context_change_before_task_preparation_is_rejected(self):
        prepared = self.prepare()
        source = self.root / prepared["input"]
        rows = read_segments(source)
        self.workset.write_bytes(self.workset.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "CURRENT_CONTEXT_CHANGED"):
            _current_context_first_review_task_output(self.root, source, rows)

    def test_existing_model_calls_enforce_the_selected_total(self):
        prepared = self.prepare(max_calls=1)
        self.assertEqual(prepared["queued"], 0)
        self.assertEqual(prepared["model_limit"], 2)
        self.assertIsNone(prepared["input"])
