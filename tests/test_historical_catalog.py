from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from game_l10n.errors import ConfigurationError
from game_l10n.formats import write_results
from game_l10n.historical_catalog import (
    ROOT, execute_historical_catalog_reconciliation, prepare_historical_catalog_reconciliation,
    run_historical_catalog_reconciliation,
    _derive,
)
from game_l10n.models import AttemptRecord, Segment, TranslationResult
from game_l10n.native_followup import CANDIDATE_METADATA_KEY
from game_l10n.native_review import (
    REVIEW_STATE_KEY, _bound_result, _issue_review_queue, _pending_segment, _review_admission,
    _review_receipt_path, prepare_delivery_candidate_catalog, run_delivery_candidate_catalog,
)
from game_l10n.store import stable_hash


class HistoricalCatalogTests(unittest.TestCase):
    def write(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def source(self, root, rows):
        return self.write(root / "current.json", {"schema": "parr0t.context-qualified-workset.v1",
            "adjacency": "bound", "segments": [asdict(row) for row in rows]})

    def package(self, root):
        from game_l10n.coverage import inventory_fingerprint
        segment = Segment("draft", "PRIVATE_SOURCE")
        source = self.source(root, [segment, Segment("same-source-other-id", segment.source)])
        inventory = {"schema": "parr0t.source-inventory.v1", "method": "synthetic",
            "implementation_fingerprint": "synthetic", "coverage": {"declared_complete": True},
            "segments": [asdict(segment)]}
        self.write(root / "inventory.json", inventory)
        accepted = TranslationResult(segment.id, segment.source, "\ubc88\uc5ed", "accepted_unreviewed",
            candidate_generation=1, candidate_digest=stable_hash("\ubc88\uc5ed"), acceptance_authority="user_policy",
            metadata={"delivery_inclusion_authority": "user"})
        write_results(root / "export/results.json", [accepted])
        result_hash = hashlib.sha256((root / "export/results.json").read_bytes()).hexdigest()
        receipt = self.write(root / "export/receipt.json", {
            "schema": "parr0t.integrity-snapshot-user-acceptance.v1",
            "inventory_fingerprint": inventory_fingerprint(inventory), "result_sha256": result_hash,
            "targets": {segment.id: stable_hash(accepted.to_dict())}})
        binding = {"schema": "parr0t.reviewed-text-package-input.v1", "inventory": "inventory.json",
            "inventory_fingerprint": inventory_fingerprint(inventory), "result": "export/results.json",
            "result_sha256": result_hash, "reviewed": 0, "user_accepted": 1,
            "acceptance_receipt": {"path": "export/receipt.json",
                                   "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}}
        task = {"schema": "parr0t.data-plane-task.v1", "verified_partial_package": binding}
        task["task_id"] = stable_hash(task)
        path = self.write(root / ".game-l10n/data-plane/fixture/task.json", task)
        return source, path, receipt

    def bind(self, root, source, label="original"):
        path = root / (label + ".json")
        bound = prepare_delivery_candidate_catalog(root, source, path)
        report = run_delivery_candidate_catalog(root, path, binding_sha256=bound["binding_sha256"],
                                                private_output=root / (label + ".private.json"))
        return path, bound, report

    def prepare(self, root, source):
        path, bound, report = self.bind(root, source)
        operation = prepare_historical_catalog_reconciliation(root, path,
            binding_sha256=bound["binding_sha256"], diagnostics=report["evidence_diagnostics"],
            destination=root / "operation.json")
        return operation, report

    def execute(self, root, operation):
        return execute_historical_catalog_reconciliation(root, root / operation["request"],
                                                          operation["request_sha256"])

    def catalog_after(self, root, result):
        binding = result["catalog"]
        return run_delivery_candidate_catalog(root, root / binding["binding"],
            binding_sha256=binding["binding_sha256"], private_output=root / "after.private.json")

    def test_isolated_operation_recognizes_only_exact_original_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, task, receipt = self.package(root)
            originals = {p: p.read_bytes() for p in (task, receipt, root / "export/results.json")}
            operation, before = self.prepare(root, source)
            self.assertFalse(before["bound_evidence_scan_complete"])
            self.assertFalse(operation["private_scan_performed"])
            result = run_historical_catalog_reconciliation(root, root / operation["request"],
                                                           request_sha256=operation["request_sha256"])
            after = self.catalog_after(root, result)
            self.assertEqual(result["reconciled_records"], 1)
            self.assertEqual(result["held_reason_counts"], {})
            self.assertEqual(after["state_counts"], {"existing_candidate": 1, "absent": 1})
            self.assertTrue(after["bound_evidence_scan_complete"])
            self.assertEqual({p: p.read_bytes() for p in originals}, originals)
            self.assertFalse(result["acceptance_or_approval_created"])
            self.assertFalse(result["source_only_reuse_performed"])
            self.assertNotIn("PRIVATE_", json.dumps(result))
            catalog = json.loads((root / result["catalog"]["binding"]).read_bytes())["catalog"]
            self.assertIn(result["reconciliation"], catalog["artifacts"])
            self.assertIn("original.json", catalog["artifacts"])

    def test_missing_flag_is_not_a_waiver_for_wrong_receipt_inventory_count_or_base(self):
        for change in ("count", "base", "inventory", "result", "explicit_false", "receipt"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source, task_path, receipt = self.package(root)
                task = json.loads(task_path.read_bytes())
                binding = task["verified_partial_package"]
                if change == "count":
                    binding["user_accepted"] = 2
                elif change == "base":
                    binding["base_package"] = {"path": "nonexistent.zip", "sha256": "0" * 64}
                elif change == "inventory":
                    binding["inventory_fingerprint"] = "0" * 64
                elif change == "result":
                    binding["result_sha256"] = "0" * 64
                elif change == "explicit_false":
                    binding["current_snapshot"] = False
                else:
                    receipt.write_text("{}", encoding="utf-8")
                task["task_id"] = stable_hash({k: v for k, v in task.items() if k != "task_id"})
                self.write(task_path, task)
                operation, _ = self.prepare(root, source)
                result = self.execute(root, operation)
                after = self.catalog_after(root, result)
                self.assertEqual(result["reconciled_records"], 0)
                self.assertEqual(sum(result["held_reason_counts"].values()), result["held_records"])
                self.assertFalse(after["bound_evidence_scan_complete"])
                self.assertFalse((root / ROOT).exists())

    def test_changed_receipt_catalog_and_new_approval_reject_before_writes(self):
        for change in ("receipt", "catalog", "approval", "diagnostic"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source, _, receipt = self.package(root)
                operation, _ = self.prepare(root, source)
                if change == "receipt":
                    receipt.write_text("{}", encoding="utf-8")
                elif change == "catalog":
                    value = json.loads((root / "original.json").read_bytes())
                    value["catalog"]["artifacts"].clear()
                    value["catalog_sha256"] = stable_hash(value["catalog"])
                    self.write(root / "original.json", value)
                elif change == "approval":
                    self.write(root / "batches/new/accepted.json", {"results": []})
                else:
                    value = json.loads((root / operation["request"]).read_bytes())
                    value["diagnostics"]["package_user_acceptance"] = []
                    self.write(root / operation["request"], value)
                    operation["request_sha256"] = hashlib.sha256((root / operation["request"]).read_bytes()).hexdigest()
                with self.assertRaises(ConfigurationError):
                    self.execute(root, operation)
                self.assertFalse((root / ROOT).exists())

    def test_rehashed_sidecar_cannot_create_approval_or_change_interpretation(self):
        for change in ("record", "receipt", "extra_approval"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source, _, receipt = self.package(root)
                operation, _ = self.prepare(root, source)
                result = self.execute(root, operation)
                path = root / result["reconciliation"]
                proof = json.loads(path.read_bytes())
                if change == "record":
                    proof["records"][0]["normalized_interpretation"]["reviewed"] = 1
                elif change == "receipt":
                    receipt.write_text("{}", encoding="utf-8")
                else:
                    proof["approval"] = True
                proof["reconciliation_sha256"] = stable_hash({k: v for k, v in proof.items()
                                                              if k != "reconciliation_sha256"})
                self.write(path, proof)
                renamed = path.with_name(proof["reconciliation_sha256"] + ".json")
                if renamed != path:
                    path.rename(renamed)
                _, _, after = self.bind(root, source, "tampered")
                self.assertFalse(after["bound_evidence_scan_complete"])
                self.assertEqual(after["issue_counts"]["unverified_historical_reconciliation"], 1)

    def test_live_package_gates_report_only_fixed_reasons(self):
        cases = {
            "task_schema": "package.schema_unsupported",
            "binding_schema": "package.schema_unsupported",
            "task_hash": "package.task_hash_mismatch",
            "current_snapshot": "package.current_snapshot_already_explicit",
            "base_package": "package.base_package_unsupported",
            "acceptance_schema": "package.acceptance_schema_unsupported",
            "result_hash": "package.result_hash_mismatch",
            "inventory_fingerprint": "package.inventory_fingerprint_mismatch",
            "receipt_hash": "package.acceptance_hash_mismatch",
            "acceptance_identity": "package.acceptance_result_hash_mismatch",
            "acceptance_rows": "package.acceptance_rows_invalid",
            "artifact_hash": "artifact.expected_hash_mismatch",
        }
        for change, reason in cases.items():
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                _, task_path, receipt_path = self.package(root)
                task = json.loads(task_path.read_bytes())
                binding = task["verified_partial_package"]
                proof = json.loads(receipt_path.read_bytes())
                if change == "task_schema":
                    task["schema"] = "PRIVATE_UNSUPPORTED_SCHEMA"
                elif change == "binding_schema":
                    binding["schema"] = "PRIVATE_UNSUPPORTED_SCHEMA"
                elif change == "current_snapshot":
                    binding["current_snapshot"] = False
                elif change == "base_package":
                    binding["base_package"] = {"path": "PRIVATE_PATH"}
                elif change == "acceptance_schema":
                    proof["schema"] = "PRIVATE_UNSUPPORTED_SCHEMA"
                elif change == "result_hash":
                    binding["result_sha256"] = "0" * 64
                elif change == "inventory_fingerprint":
                    binding["inventory_fingerprint"] = "0" * 64
                elif change == "acceptance_identity":
                    proof["result_sha256"] = "0" * 64
                elif change == "acceptance_rows":
                    proof["targets"]["draft"] = "0" * 64
                self.write(receipt_path, proof)
                binding["acceptance_receipt"]["sha256"] = (
                    "0" * 64 if change == "receipt_hash" else hashlib.sha256(receipt_path.read_bytes()).hexdigest())
                task["task_id"] = ("0" * 64 if change == "task_hash" else
                    stable_hash({k: v for k, v in task.items() if k != "task_id"}))
                self.write(task_path, task)
                catalog = {"artifacts": {p.relative_to(root).as_posix(): {
                    "state": "file", "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                    for p in root.rglob("*") if p.is_file()}}
                if change == "artifact_hash":
                    catalog["artifacts"][task_path.relative_to(root).as_posix()]["sha256"] = "0" * 64
                diagnostics = {"package_user_acceptance": [{"path": task_path.relative_to(root).as_posix(),
                    "mismatch_keys": ["binding.current_snapshot"]}], "review_queue": [], "review_queue_counts": {}}
                records, held, reasons = _derive(root, diagnostics, catalog)
                self.assertEqual((records, held, reasons), ([], 1, {reason: 1}))
                self.assertNotIn("PRIVATE", json.dumps(reasons))
                self.assertFalse((root / ROOT).exists())

    def test_final_package_subgates_distinguish_row_authority_identity_and_representation(self):
        from collections import Counter

        cases = {
            "digest": {"package.row.candidate_digest_mismatch": 1},
            "authority": {"package.row.user_authority_mismatch": 1},
            "source": {"package.row.source_identity_mismatch": 1},
            "status": {"package.row.status_unsupported": 1,
                       "package.rows.acceptance_identity_set_mismatch": 1},
            "receipt": {"package.row.acceptance_digest_mismatch": 1},
            "serialized_cache": {"package.row.acceptance_digest_mismatch": 1,
                                 "package.row.acceptance_digest_matches_serialized_only": 1},
            "duplicate": {"package.rows.count_mismatch": 1, "package.rows.duplicate_identity": 1},
            "reviewed_count": {"package.rows.reviewed_count_invalid": 1},
        }
        for change, expected in cases.items():
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                _, task_path, receipt_path = self.package(root)
                result_path = root / "export/results.json"
                payload = json.loads(result_path.read_bytes())
                row = payload["results"][0]
                if change == "digest":
                    row["candidate_digest"] = "0" * 64
                elif change == "authority":
                    row["metadata"]["delivery_inclusion_authority"] = "PRIVATE_AUTHORITY"
                elif change == "source":
                    row["source"] = "PRIVATE_OTHER_SOURCE"
                elif change == "status":
                    row["status"] = "failed"
                elif change == "serialized_cache":
                    row["from_cache"] = True
                elif change == "duplicate":
                    payload["results"].append(dict(row))
                self.write(result_path, payload)
                task = json.loads(task_path.read_bytes())
                binding = task["verified_partial_package"]
                if change == "reviewed_count":
                    binding["reviewed"] = -1
                binding["result_sha256"] = hashlib.sha256(result_path.read_bytes()).hexdigest()
                proof = json.loads(receipt_path.read_bytes())
                proof["result_sha256"] = binding["result_sha256"]
                proof["targets"][row["segment_id"]] = (
                    "0" * 64 if change == "receipt" else stable_hash(row))
                self.write(receipt_path, proof)
                binding["acceptance_receipt"]["sha256"] = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                task["task_id"] = stable_hash({k: v for k, v in task.items() if k != "task_id"})
                self.write(task_path, task)
                catalog = {"artifacts": {p.relative_to(root).as_posix(): {
                    "state": "file", "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                    for p in root.rglob("*") if p.is_file()}}
                diagnostics = {"package_user_acceptance": [{"path": task_path.relative_to(root).as_posix(),
                    "mismatch_keys": ["binding.current_snapshot"]}], "review_queue": [], "review_queue_counts": {}}
                counts = Counter()
                records, held, reasons = _derive(root, diagnostics, catalog, subgate_counts=counts)
                self.assertEqual((records, held, reasons), ([], 1, {"package.acceptance_rows_invalid": 1}))
                self.assertEqual(dict(counts), expected)
                self.assertNotIn("PRIVATE", json.dumps(counts))
                self.assertFalse((root / ROOT).exists())

    def test_held_reasons_aggregate_without_exception_details_or_duplicate_queue_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            diagnostics = {"package_user_acceptance": [
                {"path": "PRIVATE_PATH", "mismatch_keys": ["binding.current_snapshot"]}] * 2,
                "review_queue": [{"kind": "review_queue", "path": "PRIVATE_PATH", "row_index": 0}] * 2 +
                    [{"kind": "PRIVATE_KIND"}], "review_queue_counts": {}}
            with patch("game_l10n.historical_catalog._package_record", side_effect=ValueError("PRIVATE_MESSAGE")), \
                    patch("game_l10n.historical_catalog._queue_record", side_effect=OSError("PRIVATE_PATH")):
                records, held, reasons = _derive(root, diagnostics, {})
            self.assertEqual(records, [])
            self.assertEqual(held, 4)
            self.assertEqual(reasons, {"package.structure_invalid": 2,
                "queue.structure_invalid": 1, "queue.diagnostic_scope_unsupported": 1})
            self.assertNotIn("PRIVATE", json.dumps(reasons))

    def queues(self, root, *, registered=True, collector=True, ambiguous=False):
        from game_l10n.native_pass import import_native_wave, prepare_native_tasks
        from tests import write_semantic_result_rows
        original = Segment("unit", "PRIVATE_SOURCE", previous="PRIVATE_BEFORE", next="PRIVATE_AFTER")
        current = self.source(root, [original, Segment("absent", "Other")])
        pending = replace(original, metadata={CANDIDATE_METADATA_KEY: {
            "text": "\ud6c4\ubcf4", "provider": "fixture", "generation": 1, "digest": stable_hash("\ud6c4\ubcf4")}})
        result = _bound_result(pending)
        result.attempts = [AttemptRecord("review", "native-review", "rewrite", candidate_generation=1)]
        result.metadata["rewrite_issues"] = ["meaning"]
        pending = _pending_segment(pending, result)
        _issue_review_queue(root, [pending], "escalation", "synthetic", {})
        parent = pending.metadata[REVIEW_STATE_KEY]["queue_receipt"]
        pending = _pending_segment(pending, _bound_result(pending))
        _issue_review_queue(root, [pending], "rewrite", "synthetic", {pending.id: parent})
        parent = pending.metadata[REVIEW_STATE_KEY]["queue_receipt"]
        pending = _pending_segment(pending, _bound_result(pending))
        _issue_review_queue(root, [pending], "rewrite_retry", "synthetic-retry", {pending.id: parent})
        parent = pending.metadata[REVIEW_STATE_KEY]["queue_receipt"]
        source = self.write(root / "original-rewrite.json", {"schema": "parr0t.native-review-queue.v1",
            "adjacency": "bound", "segments": [asdict(pending)]})
        tasks = root / "batches/collector/tasks"
        prepare_native_tasks(root, source, [pending], tasks, pass_kind="rewrite", min_records=1,
            max_records=1, max_workers=1, route_binding={"provider": "native-rewrite", "model": "fixture/model", "attempt": 1})
        manifest = json.loads((tasks / "manifest.json").read_bytes())
        write_semantic_result_rows(root / "incoming/task-0001.jsonl", [{"target_id": pending.id,
            "status": "error", "text": "", "issues": ["refused"]}], manifest=manifest)
        if collector:
            import_native_wave(root, tasks / "manifest.json", root / "incoming", 1)
        result = _bound_result(pending)
        result.attempts.append(AttemptRecord("review-rewrite", "native-rewrite", "error", issues=["refused"],
            ordinal=1, candidate_generation=1, model="fixture/model"))
        result.status = "failed"
        successor = _pending_segment(pending, result)
        _issue_review_queue(root, [successor], "rewrite_retry", stable_hash(manifest), {pending.id: parent})
        key = successor.metadata[REVIEW_STATE_KEY]["queue_receipt"]
        valid_receipt = json.loads(_review_receipt_path(root, key).read_bytes())
        if registered:
            successor_source = self.write(root / "registered.json", {"schema": "parr0t.native-review-queue.v1",
                "adjacency": "bound", "segments": [asdict(successor)]})
            prepare_native_tasks(root, successor_source, [successor], root / "batches/successor/tasks",
                pass_kind="rewrite", min_records=1, max_records=1, max_workers=1,
                route_binding={"provider": "native-rewrite", "model": "fixture/other", "attempt": 1})
        rejected_receipt = {**valid_receipt, "route": "judge_fallback"}
        rejected_key = stable_hash(rejected_receipt)
        self.write(_review_receipt_path(root, rejected_key), rejected_receipt)
        rejected = replace(successor, metadata={**successor.metadata, REVIEW_STATE_KEY: {
            **successor.metadata[REVIEW_STATE_KEY], "queue_receipt": rejected_key}})
        rejected_path = self.write(root / "batches/rejected/fallback-input.jsonl", {})
        rejected_path.write_text(json.dumps(asdict(rejected)) + "\n", encoding="utf-8")
        if ambiguous:
            alternative = {**valid_receipt, "predecessor": "competing-authority"}
            self.write(_review_receipt_path(root, stable_hash(alternative)), alternative)
        return current, rejected_path, rejected

    def test_live_queue_gates_distinguish_schema_hash_identity_and_route(self):
        cases = {"schema": "queue.receipt_schema_unsupported", "hash": "queue.receipt_hash_mismatch",
            "identity": "queue.receipt_identity_mismatch", "route": "queue.rejected_route_unsupported"}
        for change, reason in cases.items():
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                _, path, row = self.queues(root)
                key = row.metadata[REVIEW_STATE_KEY]["queue_receipt"]
                receipt_path = _review_receipt_path(root, key)
                receipt = json.loads(receipt_path.read_bytes())
                if change == "schema":
                    receipt["schema"] = "PRIVATE_UNSUPPORTED_SCHEMA"
                elif change == "identity":
                    receipt["entries"][row.id]["binding"] = "0" * 64
                elif change == "route":
                    receipt["route"] = "rewrite_retry"
                else:
                    receipt["predecessor"] = "PRIVATE_WRONG_HASH"
                if change != "hash":
                    key = stable_hash(receipt)
                    receipt_path = _review_receipt_path(root, key)
                    row = replace(row, metadata={**row.metadata, REVIEW_STATE_KEY: {
                        **row.metadata[REVIEW_STATE_KEY], "queue_receipt": key}})
                    path.write_text(json.dumps(asdict(row)) + "\n", encoding="utf-8")
                self.write(receipt_path, receipt)
                catalog = {"artifacts": {p.relative_to(root).as_posix(): {
                    "state": "file", "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                    for p in root.rglob("*") if p.is_file()}}
                diagnostics = {"package_user_acceptance": [], "review_queue": [{"kind": "review_queue",
                    "path": path.relative_to(root).as_posix(), "row_index": 0}], "review_queue_counts": {}}
                records, held, reasons = _derive(root, diagnostics, catalog)
                self.assertEqual((records, held, reasons), ([], 1, {reason: 1}))
                self.assertNotIn("PRIVATE", json.dumps(reasons))
                self.assertFalse((root / ROOT).exists())

    def test_only_registered_exact_successor_and_independent_collector_supersede_rejected_rows(self):
        for failure in (None, "unregistered", "missing_collector", "ambiguous"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source, rejected, row = self.queues(root, registered=failure != "unregistered",
                    collector=failure != "missing_collector", ambiguous=failure == "ambiguous")
                original = rejected.read_bytes()
                operation, _ = self.prepare(root, source)
                result = self.execute(root, operation)
                after = self.catalog_after(root, result)
                self.assertEqual(rejected.read_bytes(), original)
                with self.assertRaisesRegex(ValueError, "E_NATIVE_REVIEW_EVIDENCE_INVALID"):
                    _review_admission(root, [row], {}, stage="review", require_receipts=True)
                if failure:
                    self.assertEqual(result["reconciled_records"], 0)
                    self.assertFalse(after["bound_evidence_scan_complete"])
                    reason = {"unregistered": "queue.registered_successor_missing",
                        "missing_collector": "queue.collector_target_missing",
                        "ambiguous": "queue.successor_authority_not_unique"}[failure]
                    self.assertEqual(result["held_reason_counts"], {reason: result["held_records"]})
                    if failure == "unregistered":
                        self.assertEqual(result["held_subgate_counts"], {
                            "queue.successor.manifest_receipt_binding_missing": 1,
                            "queue.successor.receipt_without_registered_source": 1,
                            "queue.collector.reconstruction_valid": 1})
                else:
                    self.assertEqual(result["reconciled_records"], 1)
                    self.assertEqual(result["held_reason_counts"], {})
                    self.assertEqual(result["held_subgate_counts"], {})
                    self.assertTrue(after["bound_evidence_scan_complete"])
                    self.assertEqual(after["issue_counts"]["reconciled_superseded_queue_rows"], 1)
                    self.assertEqual(after["state_counts"], {"existing_candidate": 1, "absent": 1})
                    self.assertFalse((root / ".game-l10n/native/review-approvals").exists())

    def test_missing_successor_subgates_separate_receipt_queue_and_collector_source(self):
        from collections import Counter
        from game_l10n.native_pass import prepare_native_tasks

        for mode in ("receipt_only", "queue_only", "manifest_representation", "collector_missing"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                _, rejected_path, row = self.queues(root, registered=False, collector=mode != "collector_missing")
                receipt = json.loads(_review_receipt_path(
                    root, row.metadata[REVIEW_STATE_KEY]["queue_receipt"]).read_bytes())
                successor = {**receipt, "route": "rewrite_retry"}
                normalized = replace(row, metadata={**row.metadata, REVIEW_STATE_KEY: {
                    **row.metadata[REVIEW_STATE_KEY], "queue_receipt": stable_hash(successor)}})
                if mode in ("queue_only", "manifest_representation"):
                    queue_path = self.write(root / "batches/successor/rewrite_retry.json", {
                        "schema": "parr0t.native-review-queue.v1", "adjacency": "bound",
                        "segments": [asdict(normalized)]})
                    if mode == "manifest_representation":
                        changed = replace(normalized, metadata={**normalized.metadata, "PRIVATE_NOTE": True})
                        prepare_native_tasks(root, queue_path, [changed], root / "batches/successor/tasks",
                            pass_kind="rewrite", min_records=1, max_records=1, max_workers=1,
                            route_binding={"provider": "native-rewrite", "model": "fixture/other", "attempt": 1})
                catalog = {"artifacts": {p.relative_to(root).as_posix(): {
                    "state": "file", "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                    for p in root.rglob("*") if p.is_file()}}
                diagnostics = {"package_user_acceptance": [], "review_queue": [{"kind": "review_queue",
                    "path": rejected_path.relative_to(root).as_posix(), "row_index": 0}], "review_queue_counts": {}}
                counts = Counter()
                records, held, reasons = _derive(root, diagnostics, catalog, subgate_counts=counts)
                self.assertEqual((records, held, reasons), ([], 1, {"queue.registered_successor_missing": 1}))
                expected = {
                    "queue.successor.manifest_row_representation_mismatch" if mode == "manifest_representation"
                    else "queue.successor.manifest_receipt_binding_missing": 1,
                    "queue.successor.registered_queue_artifact_present" if mode in ("queue_only", "manifest_representation")
                    else "queue.successor.receipt_without_registered_source": 1,
                    "queue.collector_target_missing" if mode == "collector_missing"
                    else "queue.collector.reconstruction_valid": 1,
                }
                self.assertEqual(dict(counts), expected)
                self.assertNotIn("PRIVATE", json.dumps(counts))
                self.assertFalse((root / ROOT).exists())

    def test_cli_preparation_and_official_run(self):
        from game_l10n.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, _, _ = self.package(root)
            path, bound, report = self.bind(root, source)
            self.write(root / "report.json", report)
            with patch("game_l10n.cli.require_control_plane_ready"), patch("game_l10n.cli.require_control_plane_entry"), \
                    patch("builtins.print") as printed:
                self.assertEqual(main(["prepare-historical-catalog-reconciliation", "--workspace", str(root),
                    "--binding", path.name, "--binding-sha256", bound["binding_sha256"],
                    "--catalog-report", "report.json", "--output", "request.json"]), 0)
                prepared = json.loads(printed.call_args.args[0])
                self.assertEqual(main(["run-historical-catalog-reconciliation", "--workspace", str(root),
                    "--request", prepared["request"], "--request-sha256", prepared["request_sha256"]]), 0)
                result = json.loads(printed.call_args.args[0])
            self.assertEqual(result["reconciled_records"], 1)
            self.assertFalse(result["acceptance_or_approval_created"])


if __name__ == "__main__":
    unittest.main()
