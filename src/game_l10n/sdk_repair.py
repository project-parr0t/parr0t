"""Source-backed SDK repair grants on the existing extractor-preparation lane.

The projection is private. Historical evidence is never executable authority, and
successful synthetic checks require owner activation before ordinary SDK use.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys

from .errors import ConfigurationError
from .store import stable_hash


REPAIR_ERROR_CODES = frozenset({
    "E_SDK_REPAIR_SCOPE_INVALID", "E_SDK_REPAIR_RECOVERY_REQUIRED",
    "E_SDK_REPAIR_TEST_FAILED", "E_SDK_REPAIR_TEST_TIMEOUT",
    "E_SDK_REPAIR_TEST_LAUNCH_FAILED", "E_SDK_REPAIR_POST_CHECK_DRIFT",
})


def _fail(code="E_SDK_REPAIR_SCOPE_INVALID"):
    raise ConfigurationError(code)


def _path(work: Path, name: str, *, exists=True) -> Path:
    if (not isinstance(name, str) or not name or "\\" in name or ":" in name
            or PurePosixPath(name).as_posix() != name
            or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
            or any(part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                   for part in PurePosixPath(name).parts)):
        _fail()
    path = work / name
    if path.resolve() != path or (exists and not path.is_file()):
        _fail()
    return path


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        from hashlib import file_digest
        return file_digest(stream, "sha256").hexdigest()


def _binding(work: Path, path: Path) -> dict:
    name = path.relative_to(work).as_posix()
    return {"path": name, "sha256": _digest(_path(work, name))}


def _pointer(document, pointer):
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        _fail()
    try:
        for part in pointer[1:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            document = document[int(part)] if isinstance(document, list) else document[part]
        return document
    except (KeyError, IndexError, TypeError, ValueError):
        _fail()


def _workspace_files(work: Path) -> dict:
    """Snapshot all non-SDK state, including approval and operation history."""
    result = {}
    for directory in work.iterdir():
        if directory.name in {"tools", ".git"}:
            continue
        paths = directory.rglob("*") if directory.is_dir() else [directory]
        for path in paths:
            name = path.relative_to(work).as_posix()
            if path.is_symlink():
                _fail()
            if path.is_file():
                result[name] = _digest(_path(work, name))
    return result


def _generated_files(work: Path, task: dict) -> set[str]:
    """Allow only this task's exact Core outputs, never a control subtree."""
    grant = task["sdk_repair"]
    root = _path(work, grant["output_root"], exists=False)
    if not root.is_relative_to(work / ".game-l10n/data-plane"):
        _fail()
    artifact = root / "sdk-repair.json"
    if task["output_artifact"] != artifact.relative_to(work).as_posix():
        _fail()
    paths = {root / name for name in (
        "task.json", "relay.json", "receipt.json", "relay-lifecycle.json",
        "sdk-repair.json", "sdk-repair.sdk-metadata.json", "sdk-repair-diagnostic.json",
        f"relay-{task['task_id']}-launch.json",
    )}
    if envelope := task.get("output_envelope"):
        path = _path(work, envelope, exists=False)
        if path.parent != root:
            _fail()
        paths.add(path)
    sidecar = artifact.with_suffix(".sha256.txt")
    if sidecar.exists():
        if _path(work, sidecar.relative_to(work).as_posix()).read_bytes() != _digest(_path(
                work, task["output_artifact"])).encode("ascii"):
            _fail()
        paths.add(sidecar)
    recovery_lock = root / "sdk-repair-completed-seal.lock"
    if recovery_lock.exists():
        if _path(work, recovery_lock.relative_to(work).as_posix()).read_bytes() != b"0":
            _fail()
        paths.add(recovery_lock)
    completed = root / "sdk-repair-completed-seal-recovery.json"
    if completed.exists():
        record = json.loads(_path(work, completed.relative_to(work).as_posix()).read_bytes())
        if record != _completed_recovery_record(work, task, root / "relay.json"):
            _fail()
        paths.update((completed, root / "sdk-repair-ended-error-receipt.json"))
    checks = root / "sdk-repair-checks"
    paths.add(checks / "failure.json")
    # Synthetic checks may create fixtures only in their Core-bound scratch root.
    # Existing files there remain protected by the baseline like every other path.
    paths.update(path for path in (checks / "scratch").rglob("*") if path.is_file())
    for index, test in enumerate(grant["tests"]):
        paths.update(checks / f"{index}.{suffix}" for suffix in ("task.json", "log", "success.json"))
        check_task = checks / f"{index}.task.json"
        if check_task.is_file():
            from hashlib import sha256

            identity = sha256(json.dumps(
                [str(check_task), _digest(check_task), [str(work / test["argv"][3])]],
                ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            paths.add(work / ".game-l10n/native/offline-processing" / f"{identity}.json")
    relay_path = root / "relay.json"
    if relay_path.is_file():
        from hashlib import sha256
        from .native_runtime import _ledger_path

        relay = json.loads(relay_path.read_bytes())
        paths.add(_ledger_path(work, relay_path))
        relay_digest = _digest(relay_path)
        for slot in relay.get("launch_contract", {}).get("tasks", []):
            key = sha256(f"{relay_digest}\0{slot}".encode()).hexdigest()
            paths.add(work / ".game-l10n/native/omp-launch-admissions" / f"{key}.json")
        paths.add(work / ".game-l10n/native/launch.lock")
    diagnostic = root / "sdk-repair-diagnostic.json"
    if diagnostic.exists():
        record = json.loads(_path(work, diagnostic.relative_to(work).as_posix()).read_bytes())
        if (set(record) != {"schema", "task_id", "grant_sha256", "output", "request"}
                or record["schema"] != "parr0t.sdk-repair-diagnostic-outputs.v1"
                or record["task_id"] != task["task_id"]
                or record["grant_sha256"] != stable_hash(grant)):
            _fail()
        output = _path(work, record["output"]["path"])
        request = output.with_name(output.stem + ".recovery-request.json")
        if (not output.is_relative_to(work / ".game-l10n") or output.is_relative_to(root)
                or output.suffix != ".json" or record["output"] != _binding(work, output)
                or record["request"] != _binding(work, request)):
            _fail()
        from .data_plane_task import _data_plane_relay_receipt_path

        relay = json.loads(_path(work, relay_path.relative_to(work).as_posix()).read_bytes())
        receipt = _data_plane_relay_receipt_path(work, relay, task)
        expected_request, expected_result = _diagnostic_documents(
            work, relay_path, relay, task, receipt if receipt.is_file() else None,
            _checker_failure_evidence(work, task, relay_path), output.relative_to(work).as_posix())
        if (json.loads(output.read_bytes()) != expected_result
                or json.loads(request.read_bytes()) != expected_request):
            _fail()
        paths.update((output, request))
    control = root / "sdk-repair-recovery-control.json"
    if control.exists():
        record = json.loads(_path(work, control.relative_to(work).as_posix()).read_bytes())
        relay, bound_task, receipt = _ended_failure_task(work, relay_path)
        if bound_task != task:
            _fail()
        request_path = _path(work, record["request"]["path"])
        expected = _recovery_control_record(work, relay_path, relay, task, receipt, request_path)
        if record != expected or json.loads(request_path.read_bytes()) != _recovery_request(task, relay_path, work):
            _fail()
        paths.update((control, request_path))
    return {path.relative_to(work).as_posix() for path in paths}



def require_repair_sdk_identity(work: Path, config: dict) -> dict:
    """Read selection identity only; neither old nor edited SDK code is active.

    Preparation snapshots current workspace tools separately. It never invokes
    the historical runtime or the unactivated SDK; only the owner can activate
    either after the isolated repair is sealed.
    """
    from .workspace import _sdk_activation_identity, _workspace_tool_binding, _sdk_reference_binding

    activation = _sdk_activation_identity(work, config)
    if (activation.get("mode") not in {"derive-new", "private-new"}
            or not activation.get("workspace_tools")
            or _workspace_tool_binding(work)["default_pass_through_tools"]):
        _fail()
    reference = activation.get("reference")
    if reference is not None and _sdk_reference_binding(Path(reference["path"]), reference["commit"]) != reference:
        _fail()
    return activation


def prepare_repair(work: Path, activation: dict, selection: dict, *, output: str) -> tuple[dict, dict]:
    """Bind a sealed prior operation, not a caller-supplied source snippet."""
    from .cli import _sealed_sdk_operation
    from .data_plane_task import _data_plane_relay_receipt_path
    from .workspace import load_config, _workspace_tool_binding

    if isinstance(selection, dict) and set(selection) == {"recovery_relay"}:
        return _prepare_recovery(work, activation, selection["recovery_relay"], output=output)

    if (not isinstance(selection, dict) or set(selection) != {
            "prior_relay", "evidence_pointer", "source_witness_pointer", "writable_paths", "tests"}
            or activation.get("mode") not in {"derive-new", "private-new"}
            or not activation.get("workspace_tools")):
        _fail()
    output_path = _path(work, output, exists=False)
    if (not output_path.is_relative_to(work / ".game-l10n/data-plane")
            or output_path == work / ".game-l10n/data-plane" or output_path.exists()):
        _fail()
    relay_path = _path(work, selection["prior_relay"])
    if not relay_path.is_relative_to(work / ".game-l10n/data-plane"):
        _fail()
    task, _, artifact = _sealed_sdk_operation(work, relay_path)
    relay = json.loads(relay_path.read_bytes())
    receipt_path = _data_plane_relay_receipt_path(work, relay, task)
    receipt = json.loads(receipt_path.read_bytes())
    prior_activation = task.get("sdk_activation", {})
    if (receipt.get("status") != "success"
            or any(prior_activation.get(key) != activation.get(key) for key in ("selection_fingerprint", "target"))
            or task.get("sdk_repair")):
        _fail()
    report = json.loads(artifact.read_bytes())
    sites = _pointer(report, selection["evidence_pointer"])
    witnesses = _pointer(report, selection["source_witness_pointer"])
    if not isinstance(sites, list) or not sites or not isinstance(witnesses, list):
        _fail()
    bound = {}
    for witness in witnesses:
        if not isinstance(witness, dict):
            _fail()
        index, name, digest = (witness.get(key) for key in ("source_root_index", "relative_path", "sha256"))
        if (type(index) is not int or not 0 <= index < len(task.get("source_roots", []))
                or not isinstance(digest, str) or len(digest) != 64
                or any(value not in "0123456789abcdef" for value in digest)):
            _fail()
        # Validate the literal path without opening any raw source.
        _path(work, name, exists=False)
        if (index, name) in bound:
            _fail()
        bound[index, name] = digest
    selected = {}
    for site in sites:
        if (not isinstance(site, dict) or type(site.get("source_root_index")) is not int
                or not isinstance(site.get("file"), str)
                or bound.get((site["source_root_index"], site["file"])) != site.get("source_sha256")):
            _fail()
        selected[site["source_root_index"], site["file"]] = site["source_sha256"]
    writable = selection["writable_paths"]
    if not isinstance(writable, list) or not writable or len(set(writable)) != len(writable):
        _fail()
    for name in writable:
        path = _path(work, name, exists=False)
        if (not name.startswith("tools/") or path.suffix != ".py" or path.is_dir()):
            _fail()
    tests = selection["tests"]
    if not isinstance(tests, list) or not 1 <= len(tests) <= 8:
        _fail()
    for test in tests:
        if (not isinstance(test, dict) or set(test) != {"argv", "timeout_seconds"}
                or type(test["timeout_seconds"]) is not int or not 1 <= test["timeout_seconds"] <= 120):
            _fail()
        argv = test["argv"]
        if (not isinstance(argv, list) or len(argv) != 4
                or argv[:3] != [sys.executable, "-I", "-B"] or argv[3] not in writable):
            _fail()
    manifest = _workspace_tool_binding(work)["manifest"]
    baseline = [{"path": "tools/" + item["path"], "sha256": item["sha256"]} for item in manifest]
    for item in baseline:
        if _digest(_path(work, item["path"])) != item["sha256"]:
            _fail()
    authorities = [_binding(work, path) for path in (
        relay_path, work / relay["task_path"], receipt_path, artifact, artifact.with_suffix(".sdk-metadata.json"),
        work / ".game-l10n/sdk-activation.json")]
    inventory_state = work / ".game-l10n/inventory-attestation.json"
    if inventory_state.is_file():
        authorities.append(_binding(work, inventory_state))
    grant = {"schema": "parr0t.sdk-repair-grant.v1", "selection_sha256": stable_hash(load_config(work)["sdk_selection"]),
            "activation_sha256": stable_hash(activation), "authorities": authorities,
            "source_witnesses": [{"source_root_index": index, "relative_path": name, "sha256": digest}
                                 for (index, name), digest in sorted(selected.items())],
            "source_evidence": sites, "writable_paths": writable, "tests": tests,
            "sdk_baseline": baseline, "output_root": output,
            "protected_workspace": _workspace_files(work)}
    return grant, task["sdk_operation"]


def _prepare_recovery(work: Path, activation: dict, prior: str, *, output: str) -> tuple[dict, dict]:
    """Prepare a fresh verification of an ended repair, never replay its relay."""
    from copy import deepcopy

    output_path = _path(work, output, exists=False)
    relay_path = _path(work, prior)
    if (not output_path.is_relative_to(work / ".game-l10n/data-plane")
            or output_path == work / ".game-l10n/data-plane" or output_path.exists()
            or not relay_path.is_relative_to(work / ".game-l10n/data-plane")
            or output_path.is_relative_to(relay_path.parent)):
        _fail()
    relay, task, receipt_path = _ended_failure_task(work, relay_path)
    if (activation.get("mode") not in {"derive-new", "private-new"}
            or not activation.get("workspace_tools")
            or any(task["sdk_activation"].get(key) != activation.get(key)
                   for key in ("selection_fingerprint", "target"))):
        _fail()
    # A fresh grant may include further edits to the same approved SDK files.
    # The predecessor's snapshot remains immutable and fences only its own check.
    changed = _validate_repair(work, task, recovery_fence=False)
    grant = deepcopy(task["sdk_repair"])
    grant["activation_sha256"] = stable_hash(activation)
    grant["output_root"] = output
    # Keep the original baseline, evidence, authority and command grant intact.
    # Only the new activation binding/output and an exact predecessor fence differ.
    grant["authorities"].extend(_binding(work, path) for path in (
        relay_path, _path(work, relay["task_path"])))
    if receipt_path is not None:
        grant["authorities"].append(_binding(work, receipt_path))
    if (relay_path.parent / "sdk-repair-checks").exists():
        checker = _checker_failure_evidence(work, task, relay_path)
        grant["authorities"].extend(item for item in checker["evidence"].values() if item is not None)
    grant["recovery"] = {"prior_relay": prior, "task_id": task["task_id"], "changed_sdk": changed}
    # The predecessor's outputs are now immutable, not fresh-task exceptions.
    grant["protected_workspace"] = _workspace_files(work)
    return grant, task["sdk_operation"]


def validate_repair(work: Path, task: dict) -> dict:
    return _validate_repair(work, task)


_END_GATES = ("relay_path_valid", "relay_task_binding", "task_role_valid", "launch_contract_present",
              "workers_ended", "launch_evidence_valid", "repair_artifact_absent", "receipt_valid",
              "immutable_bindings")


def _grant_type_gates(task: dict) -> dict:
    grant = task.get("sdk_repair")
    mapping = isinstance(grant, dict)
    return {"grant_inspected": True, "task_sdk_repair_missing": "sdk_repair" not in task,
            "grant_mapping": mapping,
            "grant_schema_supported": mapping and grant.get("schema") == "parr0t.sdk-repair-grant.v1",
            "grant_protected_workspace_mapping": mapping and isinstance(grant.get("protected_workspace"), dict),
            "grant_authorities_list": mapping and isinstance(grant.get("authorities"), list),
            "grant_sdk_baseline_list": mapping and isinstance(grant.get("sdk_baseline"), list),
            "grant_writable_paths_list": mapping and isinstance(grant.get("writable_paths"), list),
            "grant_tests_list": mapping and isinstance(grant.get("tests"), list)}


_DRIFT_CATEGORIES = ("core_task_output", "core_other_control", "sdk_authority", "source_inventory", "private_other")
_DRIFT_DETAILS = ("core_task_bound", "core_task_unbound", "control_host_policy_evidence",
                  "control_host_launch_evidence", "control_host_timing_evidence", "control_host_runtime_metadata",
                  "control_host_session_history", "control_host_launch_bookkeeping", "control_other")


def _scope_drift_defaults() -> dict:
    return {f"scope_{change}_{category}": 0 for change in ("changed", "removed", "new")
            for category in (*_DRIFT_CATEGORIES, *_DRIFT_DETAILS)}


def _scope_drift_counts(task: dict, protected: dict, current: dict, generated: set) -> dict:
    """Classify namespaces, not authorship; classification never admits a write."""
    grant = task["sdk_repair"]
    authorities = {item["path"] for item in grant["authorities"]}
    authorities.add("game-l10n.json")
    root = grant["output_root"] + "/"
    counts = _scope_drift_defaults()
    totals = {"changed": "protected_existing_changed", "removed": "protected_existing_removed", "new": "unallowed_new"}
    deltas = {"changed": (name for name, digest in protected.items()
                           if name in current and current[name] != digest),
              "removed": protected.keys() - current.keys(),
              "new": current.keys() - protected.keys() - generated}
    for change, names in deltas.items():
        counts[totals[change]] = 0
        for name in names:
            counts[totals[change]] += 1
            detail = None
            if name in authorities:
                category = "sdk_authority"
            elif name.startswith(root):
                category = "core_task_output"
                detail = "core_task_bound" if name in generated else "core_task_unbound"
            elif (name.startswith((".game-l10n/native/review-", ".game-l10n/inventory", ".game-l10n/catalog"))
                  or name.partition("/")[0].partition(".")[0] in {
                      "input", "inputs", "source", "sources", "inventory", "segments", "translations", "reviews", "approvals"}):
                category = "source_inventory"
            elif name.startswith((".game-l10n/", "logs/native-wave-timing/")):
                category = "core_other_control"
                if name.startswith(".game-l10n/native/omp-isolation"):
                    detail = "control_host_policy_evidence"
                elif name.startswith(".game-l10n/omp-control/"):
                    if name.split("/")[3:4] == ["sessions"]:
                        detail = "control_host_session_history"
                    elif name.endswith("/ready.json"):
                        detail = "control_host_policy_evidence"
                    else:
                        detail = "control_host_launch_bookkeeping"
                elif name.startswith((".game-l10n/native/omp-launch-admissions/", ".game-l10n/native/omp-relay-ends/")):
                    detail = "control_host_launch_evidence"
                elif name.startswith("logs/native-wave-timing/"):
                    detail = "control_host_timing_evidence"
                elif name in {".game-l10n/native/runtime.json", ".game-l10n/native/host-models.json"}:
                    detail = "control_host_runtime_metadata"
                else:
                    detail = "control_other"
            else:
                category = "private_other"
            counts[f"scope_{change}_{category}"] += 1
            if detail is not None:
                counts[f"scope_{change}_{detail}"] += 1
    return counts


def _scope_defaults() -> dict:
    return {"grant_schema": False, "activation": False, "selection": False,
            "protected_existing_changed": 0, "protected_existing_removed": 0,
            "unallowed_new": 0, "authority_digest": False, "ungranted_sdk": 0,
            "unsafe_writable": 0, "recovery_fence": False, "scope_predicates_evaluated": False,
            "generated_bindings_valid": False,
            **_scope_drift_defaults(),
            **{key: False for key in ("completed_checks_valid", "completed_report_valid",
                "completed_metadata_present", "completed_metadata_valid", "completed_envelope_missing",
                "completed_envelope_matches", "completed_receipt_success", "completed_error_receipt_valid",
                "completed_recovery_marker_valid",
                "completed_recovery_eligible", "completed_recovery_sealed")},
            **{key: False for key in _END_GATES}, **{key: False for key in _grant_type_gates({})}}


def _repair_scope(work: Path, task: dict) -> tuple[dict, dict]:
    """Use the enforcement predicates themselves; never project names or hashes."""
    from .workspace import load_config, _workspace_tool_binding

    gates = _scope_defaults()
    types = _grant_type_gates(task)
    gates.update(types)
    gates["grant_schema"] = all(value for key, value in types.items() if key != "task_sdk_repair_missing")
    if not gates["grant_schema"]:
        return gates, {}
    grant = task["sdk_repair"]
    gates["activation"] = grant.get("activation_sha256") == stable_hash(task.get("sdk_activation"))
    gates["selection"] = grant.get("selection_sha256") == stable_hash(load_config(work)["sdk_selection"])
    protected = grant["protected_workspace"]
    current_workspace = _workspace_files(work)
    try:
        generated = _generated_files(work, task)
        gates["generated_bindings_valid"] = True
    except (ConfigurationError, OSError, ValueError, TypeError, KeyError, AttributeError):
        # Invalid generated-output bindings are not an exemption from scope.
        generated = set()
    gates.update(_scope_drift_counts(task, protected, current_workspace, generated))
    gates["authority_digest"] = True
    for item in grant["authorities"]:
        try:
            if _digest(_path(work, item["path"])) != item["sha256"]:
                gates["authority_digest"] = False
        except (ConfigurationError, OSError, TypeError, KeyError):
            gates["authority_digest"] = False
    baseline = {item["path"]: item["sha256"] for item in grant["sdk_baseline"]}
    current = {"tools/" + item["path"]: item["sha256"]
               for item in _workspace_tool_binding(work)["manifest"]}
    changed = {name for name in baseline.keys() | current.keys() if baseline.get(name) != current.get(name)}
    writable = grant["writable_paths"]
    gates["ungranted_sdk"] = len(changed - set(writable))
    for name in writable:
        try:
            path = _path(work, name)
            if not name.startswith("tools/") or path.suffix != ".py":
                gates["unsafe_writable"] += 1
        except (ConfigurationError, OSError, TypeError):
            gates["unsafe_writable"] += 1
    changed_sdk = {name: current[name] for name in sorted(changed) if name in current}
    gates["recovery_fence"] = grant.get("recovery", {}).get("changed_sdk", changed_sdk) == changed_sdk
    gates["scope_predicates_evaluated"] = True
    return gates, changed_sdk


def _scope_passes(gates: dict, *, recovery_fence=True) -> bool:
    return (all(gates[key] for key in ("grant_schema", "activation", "selection", "authority_digest",
                                      "generated_bindings_valid"))
            and not any(gates[key] for key in ("protected_existing_changed", "protected_existing_removed",
                                               "unallowed_new", "ungranted_sdk", "unsafe_writable"))
            and (not recovery_fence or gates["recovery_fence"]))


def _validate_repair(work: Path, task: dict, *, recovery_fence=True) -> dict:
    """Enforce exactly the same predicates exposed by categorical metadata."""
    gates, changed = _repair_scope(work, task)
    if not _scope_passes(gates, recovery_fence=recovery_fence):
        _fail()
    return changed


def repair_scope_status(work: Path, relay_path: Path) -> dict:
    """Preserve precise closed gates even when ended-task admission fails."""
    gates = _scope_defaults()
    try:
        relay, task, receipt = _ended_failure_task(work, relay_path, diagnostic_gates=gates)
        bindings = [_binding(work, path) for path in (
            relay_path, _path(work, relay["task_path"]), *([receipt] if receipt is not None else []))]
        if gates["grant_schema"]:
            scope, changed = _repair_scope(work, task)
            gates.update({key: value for key, value in scope.items() if key not in _END_GATES})
            if not gates["repair_artifact_absent"]:
                _completed_status(work, relay_path, relay, task, receipt, changed, gates)
        gates["immutable_bindings"] = all(
            _binding(work, _path(work, item["path"])) == item for item in bindings)
    except (ConfigurationError, OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    if not all(gates[key] for key in _END_GATES if key != "repair_artifact_absent"):
        gates["completed_recovery_eligible"] = False
        gates["completed_recovery_sealed"] = False
    return gates


def _recovery_request(task: dict, relay_path: Path, work: Path) -> dict:
    return {"operation": task["sdk_operation"]["operation"], "payload": {},
            "repair": {"recovery_relay": relay_path.relative_to(work).as_posix()}}


def _recovery_control_record(work: Path, relay_path: Path, relay: dict, task: dict,
                             receipt: Path | None, request_path: Path) -> dict:
    if (not request_path.is_relative_to(work / ".game-l10n")
            or request_path.is_relative_to(work / ".game-l10n/data-plane")
            or request_path.suffix != ".json"):
        _fail()
    return {"schema": "parr0t.sdk-repair-recovery-control.v1", "task_id": task["task_id"],
            "grant_sha256": stable_hash(task["sdk_repair"]), "relay": _binding(work, relay_path),
            "task": _binding(work, _path(work, relay["task_path"])),
            "receipt": _binding(work, receipt) if receipt is not None else None,
            "request": _binding(work, request_path)}


def prepare_recovery_request(work: Path, relay_path: Path, *, output: str) -> dict:
    """Create only an exact Core-bound control envelope, never source payload.

    Validate the predecessor before creating anything. A caller-authored new
    request is not retroactively adopted, and original protected files never
    become generated-output exceptions. Reuse requires the existing full binding.
    """
    relay, task, receipt = _ended_failure_task(work, relay_path)
    request_path = _path(work, output, exists=False)
    if (not request_path.is_relative_to(work / ".game-l10n")
            or request_path.is_relative_to(work / ".game-l10n/data-plane")
            or request_path.suffix != ".json"):
        _fail()
    marker = relay_path.parent / "sdk-repair-recovery-control.json"
    gates, _ = _repair_scope(work, task)
    if not _scope_passes(gates, recovery_fence=False):
        _fail()
    if marker.exists():
        record = json.loads(marker.read_bytes())
        if record["request"]["path"] != output:
            _fail()
        return gates
    if request_path.exists():
        _fail()
    before = [_binding(work, path) for path in (
        relay_path, _path(work, relay["task_path"]), *([receipt] if receipt is not None else []))]
    request_path.parent.mkdir(parents=True, exist_ok=True)
    with request_path.open("x", encoding="utf-8") as stream:
        json.dump(_recovery_request(task, relay_path, work), stream, sort_keys=True)
        stream.write("\n")
    record = _recovery_control_record(work, relay_path, relay, task, receipt, request_path)
    if any(_binding(work, _path(work, item["path"])) != item for item in before):
        _fail()
    with marker.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, sort_keys=True)
        stream.write("\n")
    return gates


def check_repair(work: Path, task: dict, relay_path: Path) -> dict:
    """Execute only the prepared synthetic argv; logs stay in the private task."""
    changed = validate_repair(work, task)
    grant = task["sdk_repair"]
    check_root = relay_path.parent / "sdk-repair-checks"
    if (check_root.exists() or (work / task["output_artifact"]).exists()
            or task.get("output_envelope") and (work / task["output_envelope"]).exists()):
        _fail("E_SDK_REPAIR_RECOVERY_REQUIRED")
    if relay_path.is_file():
        from .data_plane_task import _data_plane_relay_receipt_path
        relay = json.loads(relay_path.read_bytes())
        if _data_plane_relay_receipt_path(work, relay, task).exists():
            _fail("E_SDK_REPAIR_RECOVERY_REQUIRED")
    check_root.mkdir()
    sdk_files = _sdk_files(work)
    assets = [{"path": str(work / name), "sha256": digest} for name, digest in sdk_files.items()]
    launcher = Path(__file__).with_name("templates") / "native-python.py"
    for index, test in enumerate(grant["tests"]):
        # Recheck even on direct callers; a hand-edited task is not a command grant.
        argv = test["argv"]
        if (len(argv) != 4 or argv[:3] != [sys.executable, "-I", "-B"]
                or argv[3] not in grant["writable_paths"]
                or type(test["timeout_seconds"]) is not int or not 1 <= test["timeout_seconds"] <= 120):
            _fail()
        script = _path(work, argv[3])
        offline = {"offline_processing": [{"argv": [str(script)], "sha256": _digest(script)}],
                   "bound_local_assets": assets, "input_sdk_directory": "tools",
                   "output_image_root": (check_root / "scratch").relative_to(work).as_posix()}
        for directory_index, directory in enumerate(sorted({
                str(Path(asset['path']).parent.relative_to(work)) for asset in assets})):
            offline[f'input_sdk_module_directory_{directory_index}'] = directory
        check_task = check_root / f"{index}.task.json"
        check_task.write_text(json.dumps(offline, sort_keys=True), encoding="utf-8")
        command = [*argv[:3], str(launcher), "--offline-task", str(check_task), "--", str(script)]
        failure = None
        with (check_root / f"{index}.log").open("wb") as log:
            try:
                process = subprocess.run(command, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                                         timeout=test["timeout_seconds"], check=False)
            except subprocess.TimeoutExpired:
                failure = "E_SDK_REPAIR_TEST_TIMEOUT"
            except OSError:
                failure = "E_SDK_REPAIR_TEST_LAUNCH_FAILED"
        if failure:
            _record_check_failure(work, task, relay_path, index, failure)
            _fail(failure)
        try:
            current = validate_repair(work, task)
        except (ConfigurationError, OSError, ValueError, TypeError, KeyError, AttributeError):
            _record_check_failure(work, task, relay_path, index, "E_SDK_REPAIR_POST_CHECK_DRIFT")
            _fail("E_SDK_REPAIR_POST_CHECK_DRIFT")
        if current != changed:
            _record_check_failure(work, task, relay_path, index, "E_SDK_REPAIR_POST_CHECK_DRIFT")
            _fail("E_SDK_REPAIR_POST_CHECK_DRIFT")
        if process.returncode:
            _record_check_failure(work, task, relay_path, index, "E_SDK_REPAIR_TEST_FAILED")
            _fail("E_SDK_REPAIR_TEST_FAILED")
        outcome = _success_evidence(work, task, relay_path, index, changed, sdk_files)
        with (check_root / f"{index}.success.json").open("x", encoding="utf-8") as stream:
            json.dump(outcome, stream, sort_keys=True)
            stream.write("\n")
    metadata = {"checks": len(grant["tests"]), "changed_files": len(changed),
                "owner_activation_required": True, "source_acceptance_granted": False}
    artifact = _path(work, task["output_artifact"], exists=False)
    artifact.write_text(json.dumps({"schema": "parr0t.sdk-repair-result.v1", "task_id": task["task_id"],
                                   "grant_sha256": stable_hash(grant), "changed_sdk": changed,
                                   "checks": [_binding(work, check_root / f"{i}.success.json")
                                              for i in range(len(grant["tests"]))],
                                   "metadata": metadata}, sort_keys=True) + "\n", encoding="utf-8")
    return {"status": "ready", "counts": {"checks": len(grant["tests"]), "cases": len(grant["tests"])},
            "attestation_path": task["output_artifact"]}


def _sdk_files(work: Path) -> dict:
    from .workspace import _workspace_tool_binding

    return {"tools/" + item["path"]: item["sha256"] for item in _workspace_tool_binding(work)["manifest"]}


def _success_evidence(work: Path, task: dict, relay_path: Path, index: int,
                      changed: dict, sdk_files: dict) -> dict:
    root = relay_path.parent / "sdk-repair-checks"
    return {"schema": "parr0t.sdk-repair-check-success.v1", "task_id": task["task_id"],
            "grant_sha256": stable_hash(task["sdk_repair"]), "check_index": index,
            "test": task["sdk_repair"]["tests"][index], "changed_sdk": changed, "sdk_files": sdk_files,
            "complete": True, "returncode": 0,
            "relay": _binding(work, relay_path) if relay_path.is_file() else None,
            "check_task": _binding(work, root / f"{index}.task.json"),
            "log": _binding(work, root / f"{index}.log")}


def seal_repair(work: Path, task: dict) -> dict:
    return _repair_result_metadata(work, task, validate_repair(work, task))


def _repair_result_metadata(work: Path, task: dict, changed: dict, gates: dict | None = None) -> dict:
    """Validate existing checker attestations and report without rerunning code."""
    root = _path(work, task["sdk_repair"]["output_root"], exists=False)
    check_root = root / "sdk-repair-checks"
    if not check_root.is_dir() or (check_root / "failure.json").exists():
        _fail()
    checks = []
    sdk_files = _sdk_files(work)
    for index in range(len(task["sdk_repair"]["tests"])):
        path = check_root / f"{index}.success.json"
        evidence = json.loads(_path(work, path.relative_to(work).as_posix()).read_bytes())
        if (evidence.get("complete") is not True or type(evidence.get("returncode")) is not int
                or evidence != _success_evidence(work, task, root / "relay.json", index, changed, sdk_files)):
            _fail()
        checks.append(_binding(work, path))
    if gates is not None:
        gates["completed_checks_valid"] = True
    report = json.loads(_path(work, task["output_artifact"]).read_bytes())
    metadata = {"checks": len(task["sdk_repair"]["tests"]), "changed_files": len(changed),
                "owner_activation_required": True, "source_acceptance_granted": False}
    if report != {"schema": "parr0t.sdk-repair-result.v1", "task_id": task["task_id"],
                  "grant_sha256": stable_hash(task["sdk_repair"]), "changed_sdk": changed,
                  "checks": checks, "metadata": metadata}:
        _fail()
    if gates is not None:
        gates["completed_report_valid"] = True
    return metadata


def _repair_envelope(task: dict) -> dict:
    checks = len(task["sdk_repair"]["tests"])
    return {"schema": "parr0t.control-envelope.v2", "worker_role": task["worker_role"],
            "stage": task["stage"], "status": "success", "target_ids": [],
            "counts": {"total": checks, "success": checks, "error": 0, "pending": 0},
            "issue_codes": [], "artifact_paths": [task["output_artifact"]],
            "queue_transitions": [], "route_evidence_path": ""}


def _require_completed_error_receipt(work: Path, task: dict, relay: dict, receipt: dict) -> None:
    from .data_plane_task import DATA_PLANE_RECEIPT_SCHEMA, _relay_execution_summary

    expected = {"schema": DATA_PLANE_RECEIPT_SCHEMA, "task_id": task["task_id"],
                "worker_role": task["worker_role"], "stage": task["stage"], "status": "error",
                "counts": {"total": 1, "success": 0, "error": 1, "pending": 1},
                "issue_codes": receipt.get("issue_codes"), "artifact_paths": [], "queue_transitions": [],
                "control_generation": task["control_generation"],
                "execution": _relay_execution_summary(work, relay)}
    if (receipt != expected or receipt.get("issue_codes") not in (
            ["malformed_response"], ["malformed_response", "invalid_envelope_issue_codes"])
            or expected["execution"].get("complete") is not True):
        _fail()


def _completed_recovery_record(work: Path, task: dict, relay_path: Path) -> dict:
    root = relay_path.parent
    archive = _path(work, (root / "sdk-repair-ended-error-receipt.json").relative_to(work).as_posix())
    relay = json.loads(_path(work, relay_path.relative_to(work).as_posix()).read_bytes())
    _require_completed_error_receipt(work, task, relay, json.loads(archive.read_bytes()))
    return {"schema": "parr0t.sdk-repair-completed-seal-recovery.v1", "task_id": task["task_id"],
            "grant_sha256": stable_hash(task["sdk_repair"]), "relay": _binding(work, relay_path),
            "task": _binding(work, _path(work, relay["task_path"])),
            "artifact": _binding(work, _path(work, task["output_artifact"])),
            "checks": [_binding(work, root / "sdk-repair-checks" / f"{i}.success.json")
                       for i in range(len(task["sdk_repair"]["tests"]))],
            "prior_receipt": _binding(work, archive)}


def _completed_status(work: Path, relay_path: Path, relay: dict, task: dict,
                      receipt_path: Path | None, changed: dict, gates: dict) -> None:
    from .data_plane_task import DATA_PLANE_RECEIPT_SCHEMA, _relay_execution_summary

    metadata = _repair_result_metadata(work, task, changed, gates)
    artifact = _path(work, task["output_artifact"])
    proof = artifact.with_suffix(".sdk-metadata.json")
    gates["completed_metadata_present"] = proof.exists()
    if proof.exists():
        gates["completed_metadata_valid"] = json.loads(_path(work, proof.relative_to(work).as_posix()).read_bytes()) == {
            "schema": "parr0t.sdk-operation-metadata.v1", "task_id": task["task_id"],
            "operation_sha256": stable_hash(task["sdk_operation"]), "artifact_sha256": _digest(artifact),
            "metadata": metadata}
    envelope = _path(work, task["output_envelope"], exists=False)
    if relay["expected_envelope"] != task["output_envelope"] or envelope.parent != relay_path.parent:
        _fail()
    gates["completed_envelope_missing"] = not envelope.exists()
    gates["completed_envelope_matches"] = envelope.exists() and json.loads(envelope.read_bytes()) == _repair_envelope(task)
    if receipt_path is None:
        return
    receipt = json.loads(receipt_path.read_bytes())
    marker = relay_path.parent / "sdk-repair-completed-seal-recovery.json"
    if marker.exists():
        gates["completed_recovery_marker_valid"] = json.loads(marker.read_bytes()) == _completed_recovery_record(
            work, task, relay_path)
    expected_success = {"schema": DATA_PLANE_RECEIPT_SCHEMA, "task_id": task["task_id"],
                        "worker_role": task["worker_role"], "stage": task["stage"], "status": "success",
                        "counts": _repair_envelope(task)["counts"], "issue_codes": [],
                        "artifact_paths": [task["output_artifact"]], "queue_transitions": [],
                        "control_generation": task["control_generation"],
                        "sdk_metadata_sha256": stable_hash(metadata), "execution": _relay_execution_summary(work, relay)}
    gates["completed_receipt_success"] = receipt == expected_success
    if receipt.get("status") == "error":
        _require_completed_error_receipt(work, task, relay, receipt)
        gates["completed_error_receipt_valid"] = True
        gates["completed_recovery_eligible"] = (
            task.get("sdk_operation_standalone") is True and _scope_passes(gates)
            and (not proof.exists() or gates["completed_metadata_valid"])
            and (gates["completed_envelope_missing"] or (
                gates["completed_recovery_marker_valid"] and gates["completed_envelope_matches"])))
    gates["completed_recovery_sealed"] = (gates["completed_recovery_marker_valid"]
        and gates["completed_receipt_success"] and gates["completed_envelope_matches"]
        and gates["completed_metadata_valid"] and _scope_passes(gates))


@contextmanager
def _completed_seal_lock(path: Path):
    """Keep Windows mandatory byte-range locks out of workspace snapshots."""
    if os.name != "nt":
        from .store import exclusive_file_lock

        with exclusive_file_lock(path, issue_code="E_SDK_REPAIR_SCOPE_INVALID", blocking=True):
            yield
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    name = "Local\\parr0t-sdk-repair-completed-seal-" + stable_hash(os.path.normcase(str(path.resolve())))
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        _fail()
    try:
        # WAIT_ABANDONED also grants ownership; the normal immutable evidence
        # and scope checks still reject any incomplete predecessor transaction.
        if kernel.WaitForSingleObject(handle, 0xFFFFFFFF) not in (0, 0x80):
            _fail()
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def recover_completed_repair_seal(work: Path, relay_path: Path) -> dict:
    """Recover only missing control delivery of an already attested success.

    The original error receipt is archived byte-for-byte and bound before the
    ordinary Core sealer replaces the current receipt. Relay/task/grant, report,
    checker receipts and logs remain unchanged. No SDK or checker is executed.
    """
    from .data_plane_task import _atomic_json, seal_data_plane_task

    relay_path = _path(work, relay_path.relative_to(work).as_posix())
    if not relay_path.is_relative_to(work / ".game-l10n/data-plane"):
        _fail()
    with _completed_seal_lock(relay_path.parent / "sdk-repair-completed-seal.lock"):
        gates = repair_scope_status(work, relay_path)
        if gates["completed_recovery_sealed"]:
            return gates
        if (not all(gates[key] for key in _END_GATES if key != "repair_artifact_absent")
                or not gates["completed_recovery_eligible"]):
            _fail()
        relay, task, receipt_path = _ended_failure_task(work, relay_path, diagnostic_gates={})
        marker = relay_path.parent / "sdk-repair-completed-seal-recovery.json"
        archive = relay_path.parent / "sdk-repair-ended-error-receipt.json"
        envelope = _path(work, task["output_envelope"], exists=False)
        targets = [marker, archive, envelope, receipt_path,
                   _path(work, task["output_artifact"]).with_suffix(".sdk-metadata.json"),
                   _path(work, task["output_artifact"]).with_suffix(".sha256.txt")]
        if any(path.relative_to(work).as_posix() in task["sdk_repair"]["protected_workspace"]
               for path in targets):
            _fail()
        immutable = [_binding(work, path) for path in (
            relay_path, _path(work, relay["task_path"]), _path(work, task["output_artifact"]),
            *(relay_path.parent / "sdk-repair-checks" / f"{i}.{suffix}"
              for i in range(len(task["sdk_repair"]["tests"])) for suffix in ("success.json", "task.json", "log")))]
        if not marker.exists():
            with archive.open("xb") as stream:
                stream.write(receipt_path.read_bytes())
            _atomic_json(marker, _completed_recovery_record(work, task, relay_path))
        validate_repair(work, task)
        seal_repair(work, task)
        if not envelope.exists():
            _atomic_json(envelope, _repair_envelope(task))
        # The existing envelope, SDK metadata and receipt validators perform the
        # seal. Do not use worker_ended=True, which would hide a failed seal.
        result = seal_data_plane_task(work, relay_path, worker_ended=False)
        if (result["status"] != "success" or any(
                _binding(work, _path(work, item["path"])) != item for item in immutable)):
            _fail()
        final = repair_scope_status(work, relay_path)
        if not final["completed_recovery_sealed"]:
            _fail()
        return final


def _record_check_failure(work: Path, task: dict, relay_path: Path, index: int, code: str) -> None:
    """Persist checker provenance, never an exception message or log excerpt."""
    root = relay_path.parent / "sdk-repair-checks"
    evidence = {"schema": "parr0t.sdk-repair-check-failure.v1", "task_id": task["task_id"],
                "grant_sha256": stable_hash(task["sdk_repair"]), "check_index": index,
                "error_code": code, "complete": True,
                "relay": _binding(work, relay_path) if relay_path.is_file() else None,
                "check_task": _binding(work, root / f"{index}.task.json"),
                "log": _binding(work, root / f"{index}.log")}
    with (root / "failure.json").open("x", encoding="utf-8") as stream:
        json.dump(evidence, stream, sort_keys=True)
        stream.write("\n")


_EXCEPTION_CATEGORIES = {
    "PermissionError": "permission", "ImportError": "import", "ModuleNotFoundError": "import",
    "AssertionError": "assertion", "SyntaxError": "python_exception",
    "IndentationError": "python_exception", "TabError": "python_exception",
    "TypeError": "python_exception", "ValueError": "python_exception",
    "KeyError": "python_exception", "IndexError": "python_exception",
    "AttributeError": "python_exception", "NameError": "python_exception",
    "UnboundLocalError": "python_exception", "RuntimeError": "python_exception",
    "RecursionError": "python_exception", "OSError": "python_exception",
    "FileNotFoundError": "python_exception", "FileExistsError": "python_exception",
    "IsADirectoryError": "python_exception", "NotADirectoryError": "python_exception",
    "UnicodeDecodeError": "python_exception", "UnicodeEncodeError": "python_exception",
    "ZeroDivisionError": "python_exception", "OverflowError": "python_exception",
    "MemoryError": "python_exception", "SystemExit": "python_exception",
    "KeyboardInterrupt": "python_exception", "Exception": "python_exception",
}


def _categorize_check_log(log: Path, script: Path) -> dict:
    """Reduce the exact checker-owned log to closed vocabularies inside Core."""
    launcher = Path(__file__).with_name("templates") / "native-python.py"

    def normalized(value):
        # No path from a traceback is opened or returned.
        return value.replace(b"\\", b"/").lower()

    guard = normalized(str(launcher).encode("utf-8"))
    sdk = normalized(str(script).encode("utf-8"))
    result = {"category": "unknown", "exception_type": "unknown", "site": "unknown"}
    active, site = False, "unknown"
    with log.open("rb") as stream:
        while chunk := stream.readline(16385):
            if len(chunk) > 16384:
                # Discard an oversized line without allocating the whole message.
                while chunk and not chunk.endswith(b"\n"):
                    chunk = stream.readline(16385)
                continue
            line = chunk.rstrip(b"\r\n")
            if line == b"Traceback (most recent call last):":
                active, site = True, "unknown"
                result = {"category": "unknown", "exception_type": "unknown", "site": "unknown"}
                continue
            if not active:
                continue
            frame = re.fullmatch(rb'  File "([^"\r\n]+)", line [0-9]+, in ([A-Za-z_][A-Za-z_0-9]*|<module>)', line)
            if frame:
                path, function = frame.groups()
                if normalized(path) == guard and function in {b"deny", b"audit", b"allowed", b"offline_task"}:
                    site = "offline_guard"
                elif normalized(path) == sdk:
                    site = "sdk_check"
                else:
                    site = "python_runtime" if site == "unknown" else site
                continue
            error = re.fullmatch(rb"([A-Za-z_][A-Za-z_0-9]*)(?::.*)?", line)
            if error:
                name = error[1].decode("ascii")
                category = _EXCEPTION_CATEGORIES.get(name, "unknown")
                result = {"category": category,
                          "exception_type": name if name in _EXCEPTION_CATEGORIES else "unknown",
                          "site": site if category != "unknown" else "unknown"}
                active = False
    return result


def _ended_failure_task(work: Path, relay_path: Path, *, diagnostic_gates: dict | None = None) -> tuple[dict, dict, Path | None]:
    from .data_plane_task import _data_plane_relay_receipt_path, _load_bound_data_plane_relay
    from .native_runtime import native_launch_evidence, require_native_workers_ended

    relay_path = _path(work, relay_path.relative_to(work).as_posix())
    if not relay_path.is_relative_to(work / ".game-l10n/data-plane"):
        _fail()
    if diagnostic_gates is not None:
        diagnostic_gates["relay_path_valid"] = True
    relay, task = _load_bound_data_plane_relay(work, relay_path)
    if diagnostic_gates is not None:
        diagnostic_gates["relay_task_binding"] = True
        types = _grant_type_gates(task)
        diagnostic_gates.update(types)
        diagnostic_gates["grant_schema"] = all(
            value for key, value in types.items() if key != "task_sdk_repair_missing")
        diagnostic_gates["task_role_valid"] = (
            task.get("purpose") == "extractor_preparation" and task.get("worker_role") == "source_probe")
        diagnostic_gates["launch_contract_present"] = "launch_contract" in relay
    if (task.get("purpose") != "extractor_preparation" or task.get("worker_role") != "source_probe"
            or (not task.get("sdk_repair") and diagnostic_gates is None) or "launch_contract" not in relay):
        _fail()
    require_native_workers_ended(work, relay_path, require_terminal_evidence=True)
    if diagnostic_gates is not None:
        diagnostic_gates["workers_ended"] = True
    receipt_path = _data_plane_relay_receipt_path(work, relay, task)
    receipt_path = _path(work, receipt_path.relative_to(work).as_posix(), exists=False)
    launch = native_launch_evidence(work, relay_path)
    if diagnostic_gates is not None:
        diagnostic_gates["launch_evidence_valid"] = not launch["issue_codes"]
        diagnostic_gates["repair_artifact_absent"] = not _path(work, task["output_artifact"], exists=False).exists()
    if launch["issue_codes"] or (diagnostic_gates is None and _path(work, task["output_artifact"], exists=False).exists()):
        _fail()
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_bytes())
        allowed_statuses = {"error", "success"} if diagnostic_gates is not None else {"error"}
        if (receipt.get("task_id") != task["task_id"] or receipt.get("status") not in allowed_statuses
                or receipt.get("execution", {}).get("complete") is not True):
            _fail()
    else:
        # Owner-run verification has no worker receipt. No admitted worker may
        # have started, and a bound checker launch must exist instead. Legacy
        # launches explicitly retain an unknown terminal outcome below.
        if (launch.get("launch_observed") is not False or launch.get("started_workers") != 0
                or not (relay_path.parent / "sdk-repair-checks").is_dir()):
            _fail()
        receipt_path = None
    if diagnostic_gates is not None:
        diagnostic_gates["receipt_valid"] = True
    return relay, task, receipt_path


def _checker_failure_evidence(work: Path, task: dict, relay_path: Path) -> dict:
    root = relay_path.parent / "sdk-repair-checks"
    outcome_path = _path(work, (root / "failure.json").relative_to(work).as_posix(), exists=False)
    grant = task["sdk_repair"]
    if outcome_path.exists():
        outcome = json.loads(outcome_path.read_bytes())
        index = outcome.get("check_index")
        if (outcome.get("schema") != "parr0t.sdk-repair-check-failure.v1"
                or outcome.get("task_id") != task["task_id"]
                or outcome.get("grant_sha256") != stable_hash(grant)
                or outcome.get("complete") is not True or type(index) is not int
                or not 0 <= index < len(grant["tests"])
                or outcome.get("error_code") not in {
                    "E_SDK_REPAIR_TEST_FAILED", "E_SDK_REPAIR_TEST_TIMEOUT",
                    "E_SDK_REPAIR_TEST_LAUNCH_FAILED", "E_SDK_REPAIR_POST_CHECK_DRIFT"}
                or outcome.get("relay") != _binding(work, relay_path)):
            _fail()
        error_code, evidence_kind = outcome["error_code"], "checker_terminal_outcome"
    else:
        indexes = [i for i in range(len(grant["tests"])) if (root / f"{i}.task.json").exists()]
        if not indexes or indexes != list(range(len(indexes))):
            _fail()
        index = indexes[-1]
        outcome = None
        error_code, evidence_kind = "E_SDK_REPAIR_RECOVERY_REQUIRED", "legacy_checker_outcome_unrecorded"
    log_path = _path(work, (root / f"{index}.log").relative_to(work).as_posix())
    check_path = _path(work, (root / f"{index}.task.json").relative_to(work).as_posix())
    log_binding, check_binding = _binding(work, log_path), _binding(work, check_path)
    if outcome and (outcome.get("log") != log_binding or outcome.get("check_task") != check_binding):
        _fail()
    test = grant["tests"][index]
    argv = test["argv"]
    if (len(argv) != 4 or argv[:3] != [sys.executable, "-I", "-B"] or argv[3] not in grant["writable_paths"]):
        _fail()
    script = _path(work, argv[3])
    launch = json.loads(check_path.read_bytes())
    assets = launch.get("bound_local_assets", [])
    baseline = {str(work / item["path"]): item["sha256"] for item in grant["sdk_baseline"]}
    writable = {str(work / name) for name in grant["writable_paths"]}
    asset_hashes = {}
    for asset in assets:
        name, digest = asset.get("path"), asset.get("sha256")
        if (name in asset_hashes or name not in baseline.keys() | writable
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or name not in writable and digest != baseline[name]):
            _fail()
        asset_hashes[name] = digest
    if (set(asset_hashes) != baseline.keys() | writable
            or launch.get("offline_processing") != [{"argv": [str(script)], "sha256": asset_hashes[str(script)]}]
            or launch.get("input_sdk_directory") != "tools"
            or launch.get("output_image_root") != (root / "scratch").relative_to(work).as_posix()):
        _fail()
    diagnosis = (_categorize_check_log(log_path, script) if error_code in {
        "E_SDK_REPAIR_TEST_FAILED", "E_SDK_REPAIR_RECOVERY_REQUIRED"} else
        {"category": {"E_SDK_REPAIR_TEST_TIMEOUT": "timeout", "E_SDK_REPAIR_TEST_LAUNCH_FAILED": "launch",
                      "E_SDK_REPAIR_POST_CHECK_DRIFT": "drift"}[error_code],
         "exception_type": "unknown", "site": "unknown"})
    if _binding(work, log_path) != log_binding or _binding(work, check_path) != check_binding:
        _fail()
    return {"error_code": error_code, "evidence_kind": evidence_kind, "check_index": index,
            "checker_completion_attested": outcome is not None, "diagnosis": diagnosis,
            "evidence": {"log": log_binding, "check_task": check_binding,
                         "outcome": _binding(work, outcome_path) if outcome else None}}


def _diagnostic_documents(work: Path, relay_path: Path, relay: dict, task: dict,
                          receipt_path: Path | None, checker: dict, output: str) -> tuple[dict, dict]:
    request_name = str(PurePosixPath(output).with_name(PurePosixPath(output).stem + ".recovery-request.json"))
    recovery_root = ".game-l10n/data-plane/sdk-repair-recovery-" + stable_hash({
        "relay": _binding(work, relay_path), "diagnostic": output})[:16]
    request = {"operation": task["sdk_operation"]["operation"], "payload": {},
               "repair": {"recovery_relay": relay_path.relative_to(work).as_posix()}}
    result = {"schema": "parr0t.sdk-repair-failure-diagnostic.v1", **checker,
              "evidence": {**checker["evidence"], "relay": _binding(work, relay_path),
                           "task": _binding(work, _path(work, relay["task_path"])),
                           "receipt": _binding(work, receipt_path) if receipt_path is not None else None},
              "next_action": "prepare_fresh_recovery", "rerun_existing_check_allowed": False,
              "source_acceptance_granted": False, "owner_activation_required": True,
              "private_log_inspection_required": False,
              "next_cli": [sys.executable, "-I", "-B",
                           str(Path(__file__).with_name("templates") / "native-python.py"),
                           "prepare-data-plane-task",
                           "--workspace", str(work), "--worker-role", "source_probe",
                           "--purpose", "extractor_preparation", "--sdk-request", request_name,
                           "--output", recovery_root]}
    return request, result


def diagnose_repair_failure(work: Path, relay_path: Path, *, output: str) -> dict:
    """Emit fixed categories and fresh preparation, never logs or acceptance.

    Older checks have no terminal outcome. Their exact launch/log bindings may
    be described, but must not be relabeled as a failed test or a timeout.
    """
    relay, task, receipt_path = _ended_failure_task(work, relay_path)
    checker = _checker_failure_evidence(work, task, relay_path)
    output_path = _path(work, output, exists=False)
    marker = relay_path.parent / "sdk-repair-diagnostic.json"
    if (not output_path.is_relative_to(work / ".game-l10n") or output_path.exists()
            or output_path.is_relative_to(relay_path.parent) or output_path.suffix != ".json" or marker.exists()):
        _fail()
    request_path = output_path.with_name(output_path.stem + ".recovery-request.json")
    request_name = request_path.relative_to(work).as_posix()
    _path(work, request_name, exists=False)
    if request_path.exists():
        _fail()
    request, result = _diagnostic_documents(work, relay_path, relay, task, receipt_path, checker, output)
    if _path(work, result["next_cli"][-1], exists=False).exists():
        _fail()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with request_path.open("x", encoding="utf-8") as stream:
        json.dump(request, stream, sort_keys=True)
        stream.write("\n")
    with output_path.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True)
        stream.write("\n")
    with marker.open("x", encoding="utf-8") as stream:
        json.dump({"schema": "parr0t.sdk-repair-diagnostic-outputs.v1", "task_id": task["task_id"],
                   "grant_sha256": stable_hash(task["sdk_repair"]),
                   "output": _binding(work, output_path), "request": _binding(work, request_path)},
                  stream, sort_keys=True)
        stream.write("\n")
    return result


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Categorical diagnosis of an ended SDK repair check; never reruns it.")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--relay", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        work = Path(args.workspace).resolve()
        relay = _path(work, args.relay)
        diagnose_repair_failure(work, relay, output=args.output)
    except (ConfigurationError, OSError, ValueError, TypeError, KeyError, AttributeError):
        print(json.dumps({"error_code": "E_SDK_REPAIR_SCOPE_INVALID"}))
        return 1
    print(json.dumps({"diagnostic_path": args.output}))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
