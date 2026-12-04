"""Source-backed SDK repair grants on the existing extractor-preparation lane.

The projection is private. Historical evidence is never executable authority, and
successful synthetic checks require owner activation before ordinary SDK use.
"""
from __future__ import annotations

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


def _validate_repair(work: Path, task: dict, *, recovery_fence=True) -> dict:
    """Check grant integrity and all SDK writes without executing the changed SDK."""
    from .workspace import load_config, _workspace_tool_binding

    grant = task["sdk_repair"]
    if (grant.get("schema") != "parr0t.sdk-repair-grant.v1"
            or grant["activation_sha256"] != stable_hash(task["sdk_activation"])
            or grant["selection_sha256"] != stable_hash(load_config(work)["sdk_selection"])):
        _fail()
    protected = grant["protected_workspace"]
    current_workspace = _workspace_files(work)
    generated = _generated_files(work, task)
    if ({name: digest for name, digest in current_workspace.items()
         if name in protected or name not in generated} != protected):
        _fail()
    for item in grant["authorities"]:
        if _digest(_path(work, item["path"])) != item["sha256"]:
            _fail()
    baseline = {item["path"]: item["sha256"] for item in grant["sdk_baseline"]}
    current = {"tools/" + item["path"]: item["sha256"]
               for item in _workspace_tool_binding(work)["manifest"]}
    changed = {name for name in baseline.keys() | current.keys() if baseline.get(name) != current.get(name)}
    if changed - set(grant["writable_paths"]):
        _fail()
    for name in grant["writable_paths"]:
        _path(work, name)
    changed_sdk = {name: current[name] for name in sorted(changed)}
    if recovery_fence and grant.get("recovery", {}).get("changed_sdk", changed_sdk) != changed_sdk:
        _fail()
    return changed_sdk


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
    changed = validate_repair(work, task)
    root = _path(work, task["sdk_repair"]["output_root"], exists=False)
    check_root = root / "sdk-repair-checks"
    if not check_root.is_dir() or (check_root / "failure.json").exists():
        _fail()
    checks = []
    sdk_files = _sdk_files(work)
    for index in range(len(task["sdk_repair"]["tests"])):
        path = check_root / f"{index}.success.json"
        if not path.is_file():
            _fail()
        evidence = json.loads(_path(work, path.relative_to(work).as_posix()).read_bytes())
        if (evidence.get("complete") is not True or type(evidence.get("returncode")) is not int
                or evidence != _success_evidence(work, task, root / "relay.json", index, changed, sdk_files)):
            _fail()
        checks.append(_binding(work, path))
    report = json.loads(_path(work, task["output_artifact"]).read_bytes())
    metadata = {"checks": len(task["sdk_repair"]["tests"]), "changed_files": len(changed),
                "owner_activation_required": True, "source_acceptance_granted": False}
    if report != {"schema": "parr0t.sdk-repair-result.v1", "task_id": task["task_id"],
                  "grant_sha256": stable_hash(task["sdk_repair"]), "changed_sdk": changed,
                  "checks": checks, "metadata": metadata}:
        _fail()
    return metadata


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


def _ended_failure_task(work: Path, relay_path: Path) -> tuple[dict, dict, Path | None]:
    from .data_plane_task import _data_plane_relay_receipt_path, _load_bound_data_plane_relay
    from .native_runtime import native_launch_evidence, require_native_workers_ended

    relay_path = _path(work, relay_path.relative_to(work).as_posix())
    if not relay_path.is_relative_to(work / ".game-l10n/data-plane"):
        _fail()
    relay, task = _load_bound_data_plane_relay(work, relay_path)
    if (task.get("purpose") != "extractor_preparation" or task.get("worker_role") != "source_probe"
            or not task.get("sdk_repair") or "launch_contract" not in relay):
        _fail()
    require_native_workers_ended(work, relay_path, require_terminal_evidence=True)
    receipt_path = _data_plane_relay_receipt_path(work, relay, task)
    receipt_path = _path(work, receipt_path.relative_to(work).as_posix(), exists=False)
    launch = native_launch_evidence(work, relay_path)
    if launch["issue_codes"] or _path(work, task["output_artifact"], exists=False).exists():
        _fail()
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_bytes())
        if (receipt.get("task_id") != task["task_id"] or receipt.get("status") != "error"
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
