"""Exact, evidence-preserving catalog migrations; never approval or queue issuance.

Preparation takes source-free catalog diagnostics. Only the isolated operation reads
historical rows. Consumers rederive every interpretation from the pinned authority.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
import subprocess
import sys

# Also the official isolated entry point, independent of workspace import paths.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_l10n.errors import ConfigurationError
from game_l10n.store import stable_hash

ROOT = ".game-l10n/catalog-reconciliations"
SCHEMA = "parr0t.exact-historical-catalog-reconciliation.v1"
REQUEST_SCHEMA = "parr0t.exact-historical-catalog-reconciliation-request.v1"


def _fail():
    raise ConfigurationError("E_HISTORICAL_CATALOG_AUTHORITY_INVALID")


def _reference(work, name):
    from game_l10n.native_review import _delivery_catalog_path
    path = _delivery_catalog_path(work, name)
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"path": path.relative_to(work).as_posix(), "sha256": digest}


def _pinned_reference(work, name, catalog):
    reference = _reference(work, name)
    if catalog["artifacts"].get(reference["path"]) != {"state": "file", "sha256": reference["sha256"]}:
        _fail()
    return reference


def _unsealed(row):
    from game_l10n.native_review import REVIEW_STATE_KEY
    return replace(row, metadata={**row.metadata, REVIEW_STATE_KEY: {
        k: v for k, v in row.metadata[REVIEW_STATE_KEY].items() if k != "queue_receipt"}})


def _package_record(work, name, catalog):
    from game_l10n.coverage import _inventory_document, inventory_fingerprint
    from game_l10n.data_plane_task import DATA_PLANE_TASK_SCHEMA, _package_user_approval_rows
    from game_l10n.formats import read_translation_results
    from game_l10n.native_review import _approved_package_row

    artifact = _pinned_reference(work, name, catalog)
    task = json.loads((work / name).read_bytes())
    binding = task["verified_partial_package"]
    if (task.get("schema") != DATA_PLANE_TASK_SCHEMA
            or task.get("task_id") != stable_hash({k: v for k, v in task.items() if k != "task_id"})
            or binding.get("schema") != "parr0t.reviewed-text-package-input.v1"
            or "current_snapshot" in binding or binding.get("base_package")):
        _fail()
    inventory = _pinned_reference(work, binding["inventory"], catalog)
    result = _pinned_reference(work, binding["result"], catalog)
    receipt = _pinned_reference(work, binding["acceptance_receipt"]["path"], catalog)
    proof = json.loads((work / receipt["path"]).read_bytes())
    document = _inventory_document(work / inventory["path"])
    if (proof.get("schema") != "parr0t.integrity-snapshot-user-acceptance.v1"
            or result["sha256"] != binding["result_sha256"]
            or inventory_fingerprint(document.payload) != binding["inventory_fingerprint"]):
        _fail()
    normalized = {**binding, "current_snapshot": True}
    targets = _package_user_approval_rows(work, normalized)
    rows = read_translation_results(work / result["path"])
    sources = {row["id"]: row["source"] for row in document.active_rows}
    if (type(binding.get("reviewed")) is not int or binding["reviewed"] < 0
            or len(rows) != binding["reviewed"] + len(targets)
            or len({row.segment_id for row in rows}) != len(rows)
            or set(targets) != {row.segment_id for row in rows if row.status == "accepted_unreviewed"}
            or any(sources.get(row.segment_id) != row.source
                   or not _approved_package_row(work, row, targets) for row in rows)):
        _fail()
    return {"kind": "legacy_current_snapshot", "artifact": artifact,
            "evidence": [inventory, result, receipt],
            "normalized_interpretation": {"current_snapshot": True, "user_accepted": len(targets),
                                          "reviewed": binding["reviewed"]}}


def _collector_validates(work, row, receipt, manifest_path, cache):
    """Reconstruct only a failed native rewrite collector row, without running it."""
    from game_l10n.models import AttemptRecord
    from game_l10n.native_followup import _bound_translation_segments
    from game_l10n.native_pass import _load_task_manifest, _read_native_pass
    from game_l10n.native_review import _bound_result, _pending_segment, _review_admission

    if manifest_path not in cache:
        manifest = _load_task_manifest(work, manifest_path)
        if manifest.get("pass_kind") != "rewrite" or stable_hash(manifest) != receipt["predecessor"]:
            _fail()
        segments = _bound_translation_segments(work, manifest_path, manifest)
        _review_admission(work, segments, {}, stage="review-rewrite", require_receipts=True)
        native, _ = _read_native_pass(work, segments, manifest_path=manifest_path)
        cache[manifest_path] = (manifest, {s.id: s for s in segments}, {s["target_id"]: s for s in native})
    manifest, segments, native = cache[manifest_path]
    original = segments[row.id]
    result = _bound_result(original)
    from game_l10n.review_policy import JUDGE_STAGES
    if (not result.metadata.get("rewrite_issues") or not any(
            a.stage in JUDGE_STAGES and a.candidate_generation == result.candidate_generation
            for a in result.attempts)):
        _fail()
    native_row = native[row.id]
    if native_row["status"] == "success":
        _fail()  # Integrity-rejected successes need their original policy, not an inference.
    binding = manifest.get("route_binding") or {}
    provider = binding.get("provider") or native_row.get("provider") or "native-worker"
    interrupted = native_row["provider"] == "native-control" and native_row.get("issues") in (
        ["worker_not_started"], ["worker_interrupted"])
    result.attempts.append(AttemptRecord(
        "review-rewrite", provider, "error", issues=list(native_row.get("issues", [])),
        ordinal=1 + sum(a.stage == "review-rewrite" and a.provider == provider
                        and a.operational is not True for a in result.attempts),
        candidate_generation=result.candidate_generation, model=binding.get("model", ""),
        operational=True if interrupted else None))
    result.status, result.acceptance_authority, result.review_outcome = "failed", "", ""
    if asdict(_pending_segment(original, result)) != asdict(_unsealed(row)):
        _fail()


def _queue_authorities(work, catalog):
    from game_l10n.native_followup import _bound_translation_segments
    from game_l10n.native_pass import _load_task_manifest
    registered, collectors, receipts = {}, {}, {}
    for name in catalog["artifacts"]:
        if not name.endswith("/manifest.json"):
            continue
        path = work / name
        payload = json.loads(path.read_bytes())
        if payload.get("pass_kind") != "rewrite":
            continue
        manifest = _load_task_manifest(work, path)
        collectors.setdefault(stable_hash(manifest), []).append(path)
        for row in _bound_translation_segments(work, path, manifest):
            registered.setdefault(stable_hash(asdict(row)), []).append(path)
    for path in (work / ".game-l10n/native/review-queue-receipts").glob("*.json"):
        candidate = json.loads(path.read_bytes())
        if candidate.get("route") != "rewrite_retry":
            continue
        if path.stem != stable_hash(candidate):
            _fail()
        for target, entry in candidate["entries"].items():
            receipts.setdefault((target, stable_hash(entry)), []).append(path.stem)
    return registered, collectors, receipts


def _queue_record(work, name, indices, catalog, cache):
    from game_l10n.native_review import (
        REVIEW_STATE_KEY, _queue_transition_path, _review_admission, _review_receipt_path)

    # Read the serialized rows directly: signed intentional blank adjacency is evidence.
    path = work / name
    artifact = _pinned_reference(work, name, catalog)
    if name not in cache["serialized"]:
        cache["serialized"][name] = (json.loads(path.read_bytes())["segments"] if path.suffix == ".json"
            else [json.loads(line) if line.strip() else None
                  for line in path.read_text(encoding="utf-8-sig").splitlines()])
    serialized = cache["serialized"][name]
    from game_l10n.models import Segment
    records = []
    for index in sorted(set(indices)):
        row = Segment(**serialized[index])
        key = row.metadata[REVIEW_STATE_KEY]["queue_receipt"]
        receipt_path = _review_receipt_path(work, key)
        receipt = json.loads(receipt_path.read_bytes())
        _pinned_reference(work, receipt_path.relative_to(work), catalog)
        failures = []
        try:
            _review_admission(work, [row], {}, stage="review", require_receipts=True, diagnostics=failures)
        except ValueError:
            pass
        if (len(failures) != 1 or failures[0]["gate"] != "queue.ancestry.route"
                or failures[0].get("ancestry_child_route") != "judge_fallback"
                or failures[0].get("ancestry_parent_route") != "rewrite_retry"
                or stable_hash(receipt) != key or receipt.get("route") != "judge_fallback"):
            _fail()
        entry = receipt["entries"][row.id]
        transition_path = _queue_transition_path(work, row.id, entry["parent"])
        transition = json.loads(transition_path.read_bytes())
        successor_key = transition["first_successor"]
        successor_path = _review_receipt_path(work, successor_key)
        successor = json.loads(successor_path.read_bytes())
        _pinned_reference(work, successor_path.relative_to(work), catalog)
        _pinned_reference(work, transition_path.relative_to(work), catalog)
        if (stable_hash(successor) != successor_key or successor.get("route") != "rewrite_retry"
                or successor.get("entries", {}).get(row.id) != entry
                or successor.get("predecessor") != receipt.get("predecessor")):
            _fail()
        # No selection among competing same-binding successors is authorized.
        if "authorities" not in cache:
            cache["authorities"] = _queue_authorities(work, catalog)
        registered_index, collector_index, receipt_index = cache["authorities"]
        if receipt_index.get((row.id, stable_hash(entry))) != [successor_key]:
            _fail()
        normalized = replace(row, metadata={**row.metadata, REVIEW_STATE_KEY: {
            **row.metadata[REVIEW_STATE_KEY], "queue_receipt": successor_key}})
        _review_admission(work, [normalized], {}, stage="review-rewrite", require_receipts=True)
        registered = registered_index.get(stable_hash(asdict(normalized)), [])
        collectors = collector_index.get(receipt.get("predecessor"), [])
        if not registered or len(collectors) != 1:
            _fail()
        _collector_validates(work, row, receipt, collectors[0], cache["collectors"])
        records.append({"row_index": index, "identity_sha256": stable_hash(row.id),
                        "row_sha256": stable_hash(asdict(row)), "rejected_receipt": key,
                        "supported_successor": successor_key,
                        "collector": _reference(work, collectors[0].relative_to(work)),
                        "registered_manifests": [_reference(work, p.relative_to(work)) for p in registered],
                        "transition": _reference(work, transition_path.relative_to(work))})
    return {"kind": "superseded_invalid_fallback", "artifact": artifact,
            "normalized_interpretation": {"superseded_rows": records}}


def _derive(work, diagnostics, catalog):
    records, held = [], 0
    if set(diagnostics) != {"package_user_acceptance", "review_queue", "review_queue_counts"}:
        _fail()
    cache = {"serialized": {}, "collectors": {}}
    for item in diagnostics["package_user_acceptance"]:
        try:
            if item["mismatch_keys"] != ["binding.current_snapshot"]:
                _fail()
            records.append(_package_record(work, item["path"], catalog))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration, ConfigurationError):
            held += 1
    queues = {}
    for item in diagnostics["review_queue"]:
        if item.get("kind") == "review_queue" and type(item.get("row_index")) is int:
            queues.setdefault(item["path"], []).append(item["row_index"])
        else:
            held += 1
    for name, indices in sorted(queues.items()):
        # Each exact row can reconcile independently; unrelated broken rows stay held.
        for index in sorted(set(indices)):
            try:
                records.append(_queue_record(work, name, [index], catalog, cache))
            except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration, ConfigurationError):
                held += 1
    return records, held


def load_reconciliations(work, issues):
    """Validate hash-bound evidence and rederive; sidecar assertions alone grant nothing."""
    from game_l10n.native_review import _delivery_catalog_path, _DELIVERY_CATALOG_SCHEMA
    packages, queues = {}, set()
    for path in sorted((work / ROOT).glob("*.json")):
        try:
            _delivery_catalog_path(work, path.relative_to(work))
            proof = json.loads(path.read_bytes())
            body = {k: v for k, v in proof.items() if k != "reconciliation_sha256"}
            if (set(proof) != {"schema", "catalog_binding", "catalog_sha256", "diagnostics", "records",
                               "reconciliation_sha256"}
                    or proof.get("schema") != SCHEMA
                    or stable_hash(body) != proof.get("reconciliation_sha256")
                    or path.stem != proof["reconciliation_sha256"]):
                _fail()
            reference = proof["catalog_binding"]
            if _reference(work, reference["path"]) != reference:
                _fail()
            binding = json.loads((work / reference["path"]).read_bytes())
            if (binding.get("schema") != _DELIVERY_CATALOG_SCHEMA
                    or binding.get("catalog_sha256") != stable_hash(binding.get("catalog"))
                    or proof["catalog_sha256"] != binding["catalog_sha256"]):
                _fail()
            for name, evidence in binding["catalog"]["artifacts"].items():
                if evidence["state"] == "file":
                    if _reference(work, name)["sha256"] != evidence["sha256"]:
                        _fail()
            derived, _ = _derive(work, proof["diagnostics"], binding["catalog"])
            if proof["records"] != derived or not derived:
                _fail()
            for record in derived:
                name = record["artifact"]["path"]
                if record["kind"] == "legacy_current_snapshot":
                    packages[name] = True
                else:
                    queues.update((name, row["row_index"], row["row_sha256"]) for row in
                                  record["normalized_interpretation"]["superseded_rows"])
            issues["validated_historical_reconciliations"] += 1
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ConfigurationError):
            issues["unverified_historical_reconciliation"] += 1
    return packages, queues


def prepare_historical_catalog_reconciliation(work: Path, binding_path: Path, *, binding_sha256: str,
                                               diagnostics: dict, destination: Path) -> dict:
    """Metadata-only preparation. The returned argv runs the private isolated operation."""
    from game_l10n.native_review import _read_delivery_candidate_binding, _delivery_catalog_path, _DELIVERY_CATALOG_ROOTS
    from game_l10n.native_followup import _atomic_json
    binding = _read_delivery_candidate_binding(work, binding_path, binding_sha256)
    _delivery_catalog_path(work, destination.relative_to(work))
    if (destination.exists() or any(destination.is_relative_to(work / p) for p in _DELIVERY_CATALOG_ROOTS)
            or set(diagnostics) != {"package_user_acceptance", "review_queue", "review_queue_counts"}):
        _fail()
    request = {"schema": REQUEST_SCHEMA, "catalog_binding": _reference(work, binding_path.relative_to(work)),
               "catalog_sha256": binding["catalog_sha256"], "diagnostics": diagnostics}
    _atomic_json(destination, request)
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    return {"request": destination.relative_to(work).as_posix(), "request_sha256": digest,
            "catalog_sha256": binding["catalog_sha256"], "private_scan_performed": False,
            "run_argv": [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                         "--workspace", str(work), "--request", str(destination), "--request-sha256", digest]}


def execute_historical_catalog_reconciliation(work: Path, request_path: Path, request_sha256: str) -> dict:
    """Isolated operation implementation. SDK callers use prepare + run, not this reader."""
    from game_l10n.formats import read_segments
    from game_l10n.native_followup import _atomic_json
    from game_l10n.native_review import (_read_delivery_candidate_binding, _validate_delivery_candidate_catalog,
        _scan_delivery_candidate_catalog, _review_queue_diagnostic_counts, prepare_delivery_candidate_catalog,
        _delivery_catalog_path)
    _delivery_catalog_path(work, request_path.relative_to(work))
    if hashlib.sha256(request_path.read_bytes()).hexdigest() != request_sha256:
        _fail()
    request = json.loads(request_path.read_bytes())
    if set(request) != {"schema", "catalog_binding", "catalog_sha256", "diagnostics"} or request["schema"] != REQUEST_SCHEMA:
        _fail()
    ref = request["catalog_binding"]
    for output_path in (request_path.with_suffix(".result.json"),
                        request_path.with_suffix(".reconciled-catalog.json")):
        _delivery_catalog_path(work, output_path.relative_to(work))
        if output_path.exists():
            _fail()
    binding = _read_delivery_candidate_binding(work, work / ref["path"], ref["sha256"])
    if request["catalog_sha256"] != binding["catalog_sha256"]:
        _fail()
    current = {s.id: s for s in read_segments(work / binding["source"])}
    scan = _scan_delivery_candidate_catalog(work, current)
    diagnostics = {"package_user_acceptance": scan["diagnostics"], "review_queue": scan["queue_diagnostics"],
                   "review_queue_counts": _review_queue_diagnostic_counts(scan["queue_diagnostics"])}
    if request["diagnostics"] != diagnostics:
        _fail()
    records, held = _derive(work, diagnostics, binding["catalog"])
    proof = {"schema": SCHEMA, "catalog_binding": ref, "catalog_sha256": binding["catalog_sha256"],
             "diagnostics": diagnostics, "records": records}
    proof["reconciliation_sha256"] = stable_hash(proof)
    output = work / ROOT / (proof["reconciliation_sha256"] + ".json")
    _validate_delivery_candidate_catalog(work, binding)
    if records:
        _delivery_catalog_path(work, output.relative_to(work))
        if output.exists():
            if json.loads(output.read_bytes()) != proof:
                _fail()
        else:
            _atomic_json(output, proof)
    renewed_path = request_path.with_suffix(".reconciled-catalog.json")
    renewed = prepare_delivery_candidate_catalog(work, work / binding["source"], renewed_path)
    report = {"schema": "parr0t.exact-historical-catalog-reconciliation-result.v1",
              "request_sha256": request_sha256, "original_catalog_sha256": binding["catalog_sha256"],
              "reconciled_records": len(records), "held_records": held,
              "reconciliation": output.relative_to(work).as_posix() if records else None,
              "reconciliation_sha256": hashlib.sha256(output.read_bytes()).hexdigest() if records else None,
              "catalog": renewed, "acceptance_or_approval_created": False, "history_modified": False,
              "source_only_reuse_performed": False}
    _atomic_json(request_path.with_suffix(".result.json"), report)
    return report


def run_historical_catalog_reconciliation(work: Path, request_path: Path, *, request_sha256: str) -> dict:
    """Official runnable operation: isolate private reads and return only sealed metadata."""
    from game_l10n.native_review import _delivery_catalog_path
    _delivery_catalog_path(work, request_path.relative_to(work))
    completed = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
        "--workspace", str(work), "--request", str(request_path), "--request-sha256", request_sha256],
        cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if completed.returncode:
        raise ConfigurationError("E_HISTORICAL_CATALOG_OPERATION_FAILED")
    return json.loads(request_path.with_suffix(".result.json").read_bytes())


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--request", required=True)
    parser.add_argument("--request-sha256", required=True)
    args = parser.parse_args()
    execute_historical_catalog_reconciliation(Path(args.workspace).resolve(), Path(args.request), args.request_sha256)
