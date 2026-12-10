from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dataclasses import replace
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO

from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.content_source_policy import content_source_policy
from game_l10n.coverage import save_inventory_attestation
from game_l10n.data_plane_task import (
    _context_binding,
    _context_localization,
    _context_progress,
    _context_reconciliation_report,
    _load_context_manifest,
    _require_context_claim_binding,
    _write_context_manifest,
    finalize_context_fragments,
    _context_claim_status,
    claim_context_chunk,
    commit_context_fragment,
    export_context_workset,
    prepare_data_plane_task,
    record_data_plane_relay_event,
)
from game_l10n.errors import ConfigurationError
from game_l10n.formats import read_segments
from game_l10n.context_analysis import build_context_preflight
from game_l10n.store import stable_hash
from tests import context_result_provenance


class ContextClaimBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name).resolve()
        self.work, sdk, game = (root / name for name in ("work", "sdk", "game"))
        for path in (self.work, sdk, game):
            path.mkdir()
        establish_control_plane_entry(self.work)
        inputs = self.work / "inputs"
        inputs.mkdir()
        primary, independent = inputs / "primary.json", inputs / "independent.json"
        inventory = {
            "schema": "parr0t.source-inventory.v1",
            "method": "synthetic-primary",
            "implementation_fingerprint": "synthetic-primary-v1",
            "coverage": {"declared_complete": True, "exclusions": []},
            "segments": [
                {"id": f"synthetic-{index}", "source": f"SYNTHETIC LABEL {index} " + "." * 2200}
                for index in range(2)
            ],
        }
        primary.write_text(json.dumps(inventory), encoding="utf-8")
        independent.write_text(json.dumps({
            **inventory, "method": "synthetic-independent",
            "implementation_fingerprint": "synthetic-independent-v1",
        }), encoding="utf-8")
        save_inventory_attestation(self.work, primary, independent)
        self.config = {
            "game_roots": [str(game)], "sdk_root": str(sdk),
            "sdk_selection": {"inventory_fingerprint": "synthetic-sdk"},
            "files": {"context_pack": "context/context-pack.json"},
            "project": {"context_mode": "functional"},
            "routing": {"context_analyzers": ["native-sol"], "max_workers": 2,
                        "context_chunk_chars": 2048},
        }
        self.output = self.work / ".game-l10n/data-plane/context_analyzer"
        prepare_data_plane_task(
            self.work, self.output, worker_role="context_analyzer",
            config=self.config, sdk_activation={"status": "active"},
        )
        self.task_path = self.output / "task.json"

    def claim(self, slot: int = 1) -> tuple[Path, dict]:
        result = claim_context_chunk(self.work, self.task_path, slot=slot)
        path = self.work / result["claim_path"]
        return path, json.loads(path.read_text(encoding="utf-8"))

    def rewrite_claim(self, path: Path, claim: dict) -> None:
        unsigned = {key: claim[key] for key in (
            "schema", "task_id", "manifest_id", "binding_id", "binding",
            "source_index", "slot", "provider", "rows",
        )}
        if "localization_inputs" in claim:
            unsigned["localization_inputs"] = claim["localization_inputs"]
        claim["claim_id"] = stable_hash(unsigned)
        path.write_text(json.dumps(claim), encoding="utf-8")

    def result(self, claim: dict, *, success: bool = True) -> Path:
        path = self.output / f"result-{claim['slot']}.json"
        part = {
            "status": "success", "reason": "",
            "global_style_rules": ["Keep synthetic labels consistent."],
            "terminology_rules": [], "reference_cues": [],
            "functional_summary": "Synthetic fixture screen.",
            "screens": [{"screen": "synthetic", "purpose": "Synthetic fixture.",
                         "actions": [], "states": [], "constraints": [],
                         "evidence_line_ids": [row["id"] for row in claim["rows"]]}],
            "features": [],
        }
        path.write_text(json.dumps({
            "schema": "parr0t.context-chunk-result.v1", "claim_id": claim["claim_id"],
            "status": "success" if success else "error",
            "context_part": part if success else {},
            "issue_code": "" if success else "worker_error",
            "content_provenance": context_result_provenance(claim),
        }), encoding="utf-8")
        return path

    def test_self_hashed_task_route_change_is_rejected(self) -> None:
        task = json.loads(self.task_path.read_text(encoding="utf-8"))
        task["context_route"] = "native-unbound-synthetic"
        task.pop("task_id")
        task["task_id"] = stable_hash(task)
        self.task_path.write_text(json.dumps(task), encoding="utf-8")
        with self.assertRaisesRegex(ConfigurationError, "E_DATA_PLANE_RELAY_INVALID"):
            claim_context_chunk(self.work, self.task_path, slot=1)

    def test_unbound_task_copy_cannot_claim_work(self) -> None:
        copied = self.output / "unbound-task.json"
        copied.write_bytes(self.task_path.read_bytes())
        with self.assertRaisesRegex(ConfigurationError, "E_CONTEXT_TASK_INVALID"):
            claim_context_chunk(self.work, copied, slot=1)

    def test_forged_provider_cannot_poison_fragment_provenance(self) -> None:
        path, claim = self.claim()
        claim["provider"] = "native-unbound-synthetic"
        self.rewrite_claim(path, claim)
        with self.assertRaisesRegex(ConfigurationError, "E_CONTEXT_FRAGMENT_INVALID"):
            commit_context_fragment(self.work, self.task_path, path, self.result(claim))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "claimed")
        self.assertFalse((self.work / ".game-l10n/context-progress/fragments").exists())

    def test_forged_failure_cannot_consume_different_manifest_rows(self) -> None:
        path, original = self.claim()
        for field in ("manifest_id", "source_index", "rows"):
            with self.subTest(field=field):
                claim = json.loads(json.dumps(original))
                if field == "manifest_id":
                    claim[field] = "0" * 64
                elif field == "source_index":
                    claim[field] += 1
                else:
                    claim[field][0]["source"] = "SYNTHETIC UNBOUND SOURCE"
                self.rewrite_claim(path, claim)
                with self.assertRaisesRegex(ConfigurationError, "E_CONTEXT_FRAGMENT_INVALID"):
                    commit_context_fragment(
                        self.work, self.task_path, path, self.result(claim, success=False)
                    )
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "claimed")

    def test_unbound_claim_copy_is_not_rewritten_as_failed(self) -> None:
        path, claim = self.claim()
        copied = self.work / "unbound-claim.json"
        copied.write_bytes(path.read_bytes())
        with self.assertRaisesRegex(ConfigurationError, "E_CONTEXT_FRAGMENT_INVALID"):
            commit_context_fragment(
                self.work, self.task_path, copied, self.result(claim, success=False)
            )
        self.assertEqual(json.loads(copied.read_text(encoding="utf-8"))["status"], "claimed")

    def test_stale_active_pointer_never_returns_unbound_claim(self) -> None:
        path, claim = self.claim()
        copied = self.work / "unbound-active-claim.json"
        copied.write_bytes(path.read_bytes())
        state = path.parent.parent / "slots/slot-1.json"
        owner = json.loads(state.read_text(encoding="utf-8"))
        owner["active_claim_path"] = copied.relative_to(self.work).as_posix()
        state.write_text(json.dumps(owner), encoding="utf-8")
        with self.assertRaisesRegex(ConfigurationError, "E_CONTEXT_FRAGMENT_INVALID"):
            claim_context_chunk(self.work, self.task_path, slot=claim["slot"])

    def test_claim_validates_only_its_selected_payload_and_rejects_changed_next_payload(self) -> None:
        task = json.loads(self.task_path.read_bytes())
        entries = json.loads((self.work / task["input_context_manifest"]).read_bytes())["chunks"]
        next_chunk = self.work / ".game-l10n/context-progress/chunks" / (entries[1]["payload_sha256"] + ".json")
        next_chunk.write_bytes(b"{}")
        first_path, first = self.claim(slot=1)
        self.assertEqual(first["rows"][0]["id"], "synthetic-0")
        commit_context_fragment(self.work, self.task_path, first_path, self.result(first))
        with self.assertRaisesRegex(ConfigurationError, "E_CONTEXT_MANIFEST_INVALID"):
            self.claim(slot=1)

    def test_valid_claims_remain_exclusive_and_preserve_committed_progress(self) -> None:
        first_path, first = self.claim(slot=1)
        second_path, second = self.claim(slot=2)
        self.assertNotEqual(first["binding_id"], second["binding_id"])
        commit_context_fragment(self.work, self.task_path, first_path, self.result(first))
        status = _context_claim_status(self.work, self.output / "relay.json")
        self.assertEqual(status["claims"], dict(unclaimed=0, claimed=1, committed=1, failed=0, invalid=0))
        self.assertEqual(status["slots_with_valid_claims"], 2)
        pending = claim_context_chunk(self.work, self.task_path, slot=1)
        self.assertEqual(pending["status"], "exhausted")
        self.assertEqual((pending["success"], pending["pending"]), (1, 1))
        commit_context_fragment(self.work, self.task_path, second_path, self.result(second))
        completed = claim_context_chunk(self.work, self.task_path, slot=2)
        self.assertEqual((completed["success"], completed["pending"]), (2, 0))

    def test_workset_exports_historical_commits_from_one_ended_slot(self) -> None:
        relay = self.output / "relay.json"
        for slot in (1, 2):
            record_data_plane_relay_event(self.work, relay, event="worker-started", slot=slot)
        for _ in range(2):
            claim_path, claim = self.claim(slot=1)
            commit_context_fragment(self.work, self.task_path, claim_path, self.result(claim))
        record_data_plane_relay_event(self.work, relay, event="worker-ended", slot=1)
        workset = self.work / "ready.json"
        export_context_workset(self.work, workset, retained={}, previous=[], config=self.config)
        self.assertEqual([segment.id for segment in read_segments(workset)], ["synthetic-0", "synthetic-1"])

    def test_inventory_growth_reuses_exact_fragments_without_certifying_missing_coverage(self) -> None:
        path, claim = self.claim()
        commit_context_fragment(self.work, self.task_path, path, self.result(claim))
        original_task = json.loads(self.task_path.read_bytes())
        fragment_path = next((self.work / ".game-l10n/context-progress/fragments").glob("*/*.json"))
        original_fragment = fragment_path.read_bytes()
        primary = self.work / "inputs/primary.json"
        independent = self.work / "inputs/independent.json"
        for inventory_path in (primary, independent):
            inventory = json.loads(inventory_path.read_bytes())
            inventory["segments"].append({"id": "synthetic-2", "source": "SYNTHETIC NEW LABEL " + "." * 2200})
            inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
        save_inventory_attestation(self.work, primary, independent)
        output = self.work / ".game-l10n/data-plane/expanded-context"
        prepare_data_plane_task(self.work, output, worker_role="context_analyzer",
                                config=self.config, sdk_activation={"status": "active"})
        task_path = output / "task.json"
        task = json.loads(task_path.read_bytes())
        _, manifest = _load_context_manifest(self.work, task)
        complete, pending = _context_progress(self.work, manifest)
        self.assertEqual([row[0]["binding"]["ordered_evidence_ids"] for row in complete], [["synthetic-0"]])
        self.assertEqual({target for chunk in pending for target in chunk["binding"]["ordered_evidence_ids"]},
                         {"synthetic-1", "synthetic-2"})
        self.assertEqual(complete[0][0]["binding"]["source_inventory_fingerprint"],
                         original_task["source_inventory_fingerprint"])
        self.assertNotEqual(task["source_inventory_fingerprint"], original_task["source_inventory_fingerprint"])
        claimed = claim_context_chunk(self.work, task_path, slot=1)
        new_claim = json.loads((self.work / claimed["claim_path"]).read_bytes())
        self.assertEqual([row["id"] for row in new_claim["rows"]], ["synthetic-1"])
        final = finalize_context_fragments(self.work, task_path)
        self.assertEqual((final["status"], final["success"], final["pending"]), ("partial", 1, 2))
        self.assertFalse((self.work / task["output_artifact"]).exists())
        self.assertEqual(fragment_path.read_bytes(), original_fragment)

    def test_reconciliation_reports_exact_coverage_without_preparing_or_running_work(self) -> None:
        from game_l10n.cli import main
        self.config["provider_preset"] = "custom"
        self.config["project"]["target_language"] = "ko"
        self.output = self.work / ".game-l10n/data-plane/report-fixture"
        prepare_data_plane_task(self.work, self.output, worker_role="context_analyzer",
                                config=self.config, sdk_activation={"status": "active"})
        self.task_path = self.output / "task.json"

        path, claim = self.claim()
        commit_context_fragment(self.work, self.task_path, path, self.result(claim))
        (self.work / "game-l10n.json").write_text(json.dumps(self.config), encoding="utf-8")
        before = {path.relative_to(self.work): path.read_bytes() for path in self.work.rglob("*") if path.is_file()}
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = main(["prepare-data-plane-task", "--workspace", str(self.work),
                         "--worker-role", "context_analyzer", "--output", str(self.output), "--context-reconcile-only"])
        self.assertEqual(code, 0)
        report = json.loads(stdout.getvalue())
        self.assertFalse(report["dispatch_allowed"])
        self.assertFalse(report["task_prepared"])
        self.assertFalse(report["coverage_complete"])
        self.assertEqual({key: report["counts"][key] for key in (
            "semantic_records", "validated_reusable_records", "validated_reusable_chunks", "pending_records", "pending_chunks")},
            {"semantic_records": 2, "validated_reusable_records": 1, "validated_reusable_chunks": 1,
             "pending_records": 1, "pending_chunks": 1})
        self.assertNotIn("relay_path", report)
        self.assertNotIn("synthetic-0", stdout.getvalue())
        self.assertNotIn(claim["rows"][0]["source"], stdout.getvalue())
        after = {path.relative_to(self.work): path.read_bytes() for path in self.work.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        record_data_plane_relay_event(self.work, self.output / "relay.json", event="worker-started", slot=1)
        changed_config = {**self.config, "project": {**self.config["project"], "style_guide": "SYNTHETIC CHANGED STYLE"}}
        changed = _context_reconciliation_report(self.work, changed_config, self.output)
        self.assertEqual(changed["counts"]["validated_reusable_records"], 0)
        self.assertEqual(changed["counts"]["pending_records"], 2)
        self.assertEqual(changed["counts"]["invalidation_reasons"], {"locked_localization_changed": 1})
        self.assertEqual(changed["current_task_execution"]["termination_state"], "not_terminal")

    def test_inventory_scope_reuse_rejects_changed_analysis_inputs(self) -> None:
        path, claim = self.claim()
        commit_context_fragment(self.work, self.task_path, path, self.result(claim))
        task = json.loads(self.task_path.read_bytes())
        segments = read_segments(self.work / "inputs/primary.json")
        options = {
            "segments": segments, "source_inventory_fingerprint": "expanded-inventory",
            "context_mode": "functional", "chunk_chars": 2048,
            "contract_fingerprints": task["context_contract_fingerprints"],
            "localization": _context_localization(self.work, self.config),
            "content_source_policy": task["content_source_policy"],
            "semantic_route": claim["binding"]["semantic_route"],
            "runtime_model": claim["binding"]["runtime_model"],
        }
        def manifest(**changes):
            values = {**options, **changes}
            _, result = _write_context_manifest(self.work, preflight=build_context_preflight(values["segments"]),
                                                **values)
            return _context_progress(self.work, result)

        self.assertEqual(len(manifest()[0]), 1)
        for field in ("source", "previous", "next", "speaker", "scene", "metadata"):
            value = {"changed": True} if field == "metadata" else "SYNTHETIC CHANGED INPUT"
            with self.subTest(field=field):
                changed = [replace(segments[0], **{field: value}), segments[1]]
                self.assertEqual(manifest(segments=changed)[0], [])
        for changes in (
            {"context_mode": "hybrid"},
            {"contract_fingerprints": {"context": "changed-contract"}},
            {"localization": {**options["localization"], "project": replace(
                options["localization"]["project"], style_guide="SYNTHETIC CHANGED STYLE")}},
            {"content_source_policy": content_source_policy(
                self.work, task_kind="localization_context", route="data-plane:other-scope")},
            {"runtime_model": "fixture/incompatible-selection"},
            {"semantic_route": "native-different-selection"},
        ):
            with self.subTest(changes=list(changes)):
                self.assertEqual(manifest(**changes)[0], [])
        with patch("game_l10n.data_plane_task.CONTEXT_PREFLIGHT_POLICY_VERSION", "changed-policy"):
            self.assertEqual(manifest()[0], [])

    def test_scope_reuse_rejects_wrong_or_missing_model_provenance(self) -> None:
        path, claim = self.claim()
        commit_context_fragment(self.work, self.task_path, path, self.result(claim))
        fragment_path = next((self.work / ".game-l10n/context-progress/fragments").glob("*/*.json"))
        original = fragment_path.read_bytes()
        original_task = json.loads(self.task_path.read_bytes())
        for failure in ("model", "provider", "legacy"):
            with self.subTest(failure=failure):
                fragment = json.loads(original)
                if failure == "model":
                    fragment["content_provenance"]["model"] = "fixture/not-the-selected-model"
                elif failure == "provider":
                    fragment["provider"] = "native-not-the-selected-route"
                else:
                    fragment.pop("content_provenance")
                    fragment["binding"] = _context_binding(
                        read_segments(self.work / "inputs/primary.json")[:1],
                        source_inventory_fingerprint=original_task["source_inventory_fingerprint"],
                        resolved_context_mode="functional",
                        contract_fingerprints=original_task["context_contract_fingerprints"],
                        localization=_context_localization(self.work, self.config),
                    )
                    fragment["binding_id"] = fragment["binding"]["binding_id"]
                fragment["result_id"] = stable_hash({key: fragment[key] for key in (
                    "binding", "provider", "context_part", "content_provenance") if key in fragment})
                fragment_path.write_text(json.dumps(fragment), encoding="utf-8")
                output = self.work / f".game-l10n/data-plane/rejected-provenance-{failure}"
                prepare_data_plane_task(self.work, output, worker_role="context_analyzer",
                                        config=self.config, sdk_activation={"status": "active"})
                task_path = output / "task.json"
                task = json.loads(task_path.read_bytes())
                self.assertEqual(task["context_parallelism"]["completed_chunks"], 0)
                claimed = claim_context_chunk(self.work, task_path, slot=1)
                new_claim = json.loads((self.work / claimed["claim_path"]).read_bytes())
                self.assertEqual([row["id"] for row in new_claim["rows"]], ["synthetic-0"])

    def test_dynamic_user_model_limit_permits_elevated_context_claim_slots(self) -> None:
        from game_l10n import user_model_limits

        with tempfile.TemporaryDirectory() as tmp:
            controls_dir = Path(tmp) / "controls"
            with patch.object(user_model_limits, "_USER_CONTROLS_ROOT", controls_dir):
                with self.assertRaises(ConfigurationError):
                    claim_context_chunk(self.work, self.task_path, slot=3)

                user_model_limits.save_user_model_limits(self.work, {"native-sol": 4})
                claimed = claim_context_chunk(self.work, self.task_path, slot=3)
                self.assertEqual(claimed["status"], "claimed")
                self.assertEqual(claimed["slot"], 3)
                status = _context_claim_status(self.work, self.output / "relay.json")
                self.assertEqual(status["claims"]["claimed"], 1)
                self.assertEqual(status["claims"]["invalid"], 0)

                # Lowering user_model_limits mid-wave blocks *new* high slots,
                # while still allowing already-admitted slot=3 to commit cleanly.
                user_model_limits.save_user_model_limits(self.work, {"native-sol": 1})
                with self.assertRaises(ConfigurationError):
                    claim_context_chunk(self.work, self.task_path, slot=4)

                claim_path = self.work / claimed["claim_path"]
                claim_doc = json.loads(claim_path.read_text(encoding="utf-8"))
                committed = commit_context_fragment(
                    self.work, self.task_path, claim_path, self.result(claim_doc)
                )
                self.assertEqual(committed["status"], "committed")
                status_after = _context_claim_status(self.work, self.output / "relay.json")
                self.assertEqual(status_after["claims"]["committed"], 1)
                self.assertEqual(status_after["claims"]["invalid"], 0)

                # Forged or never-admitted high slot claims remain rejected.
                forged = {**claim_doc, "slot": 5}
                with self.assertRaises(ConfigurationError):
                    _require_context_claim_binding(
                        self.work,
                        json.loads(self.task_path.read_text(encoding="utf-8")),
                        _load_context_manifest(self.work, json.loads(self.task_path.read_text(encoding="utf-8")))[1],
                        claim_path,
                        forged,
                        require_active_owner=False,
                    )


if __name__ == "__main__":
    unittest.main()
