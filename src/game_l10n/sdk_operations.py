"""Current activated SDK operations; no engine interpretation or runtime fallback."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from .errors import ConfigurationError
from .store import stable_hash

DESCRIPTOR = "tools/sdk-operations.json"
SCHEMA = "parr0t.sdk-operations.v1"


def _fail():
    raise ConfigurationError("E_SDK_OPERATION_CAPABILITY_REQUIRED: prepare the selected SDK operation and reactivate")


def _file(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or "\\" in name:
        _fail()
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        _fail()
    path = root / relative
    if path.resolve() != path or not path.is_file():
        _fail()
    return path


def _descriptor(work: Path, activation: dict, *, required: bool = True):
    tools = activation.get("workspace_tools")
    root = work if tools is not None else Path(activation["runtime"]["path"])
    path = root / DESCRIPTOR
    if not path.is_file():
        if required:
            _fail()
        return None
    path = _file(root, DESCRIPTOR)
    raw = path.read_bytes()
    if tools is not None:
        entry = next((row for row in tools["manifest"] if row["path"] == "sdk-operations.json"), None)
        if not entry or entry["sha256"] != sha256(raw).hexdigest():
            _fail()
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) - {"schema", "runner", "operations", "control_pattern", "metadata_categories"}
            or data.get("schema") != SCHEMA or not isinstance(data.get("operations"), list)
            or not data["operations"] or any(not isinstance(x, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", x) for x in data["operations"])):
        _fail()
    categories = data.get("metadata_categories", [])
    if (not isinstance(categories, list)
            or any(not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", value) for value in categories)):
        _fail()
    runner = _file(root, data.get("runner"))
    if runner.suffix != ".py":
        _fail()
    if tools is not None:
        name = runner.relative_to(work / "tools").as_posix()
        entry = next((row for row in tools["manifest"] if row["path"] == name), None)
        if not entry or entry["sha256"] != sha256(runner.read_bytes()).hexdigest():
            _fail()
    return data, {"descriptor_sha256": sha256(raw).hexdigest(), "runner": str(runner),
                  "runner_sha256": sha256(runner.read_bytes()).hexdigest(),
                  "activation_sha256": stable_hash(activation)}


def engine_controls(work: Path, activation: dict):
    """Read literal SDK metadata only; status never imports or executes an adapter."""
    from .workspace import load_config, require_sdk_activation
    if require_sdk_activation(work, load_config(work)) != activation:
        _fail()
    loaded = _descriptor(work, activation, required=False)
    if loaded is None or "control_pattern" not in loaded[0]:
        return None
    pattern = loaded[0]["control_pattern"]
    if not isinstance(pattern, str):
        _fail()
    try:
        return re.compile(pattern)
    except re.error:
        _fail()


def bind_operation(work: Path, activation: dict, request: dict) -> dict:
    data, binding = _descriptor(work, activation)
    if (not isinstance(request, dict) or set(request) != {"operation", "payload"}
            or request["operation"] not in data["operations"] or not isinstance(request["payload"], dict)):
        _fail()
    return {**binding, "metadata_categories": data.get("metadata_categories", []), **request}


def invoke_operation(work: Path, activation: dict, operation: dict, phase: str, *, task=None, arguments=None) -> dict:
    """Run only the bound SDK runner with a private request/result and private logs."""
    from .workspace import load_config, require_sdk_activation
    if phase not in {"prepare", "bind-task", "run", "validate"}:
        _fail()
    if require_sdk_activation(work, load_config(work)) != activation:
        _fail()
    expected = bind_operation(work, activation, {key: operation[key] for key in ("operation", "payload")})
    if expected != operation:
        _fail()
    root = work / ".game-l10n/sdk-operations" / uuid4().hex
    root.mkdir(parents=True)
    request = {"schema": "parr0t.sdk-operation-request.v1", "phase": phase,
               "workspace": str(work), "operation": operation["operation"], "payload": operation["payload"],
               "activation": activation, "task": task, "arguments": arguments}
    request["request_id"] = stable_hash(request)
    request_path, result_path = root / "request.json", root / "result.json"
    request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    with (root / "output.log").open("wb") as log:
        process = subprocess.run([sys.executable, "-I", "-B", operation["runner"],
                                  "--core-src", str(Path(__file__).resolve().parents[1]),
                                  "--request", str(request_path), "--result", str(result_path)],
                                 cwd=work, stdout=log, stderr=subprocess.STDOUT, check=False)
    if process.returncode or not result_path.is_file():
        raise ConfigurationError("E_SDK_OPERATION_FAILED: inspect the private SDK operation result")
    result = json.loads(result_path.read_bytes())
    if (not isinstance(result, dict) or set(result) != {"schema", "request_id", "data"}
            or result["schema"] != "parr0t.sdk-operation-result.v1"
            or result["request_id"] != request["request_id"] or not isinstance(result["data"], dict)):
        _fail()
    if (require_sdk_activation(work, load_config(work)) != activation
            or bind_operation(work, activation, {key: operation[key] for key in ("operation", "payload")}) != operation):
        _fail()
    return result["data"]


def prepare_operation(work: Path, activation: dict, request: dict, arguments: dict) -> dict:
    if isinstance(request, dict) and "repair" in request:
        from .sdk_repair import prepare_repair

        if (set(request) != {"operation", "payload", "repair"}
                or arguments.get("worker_role") != "source_probe"
                or arguments.get("purpose") != "extractor_preparation" or request["payload"] != {}):
            _fail()
        grant, binding = prepare_repair(work, activation, request["repair"], output=arguments.get("output"))
        if binding["operation"] != request["operation"]:
            _fail()
        if binding["runner"] in {str(work / name) for name in grant["writable_paths"]}:
            _fail()
        return {"binding": binding, "standalone": True, "artifact_name": "sdk-repair.json",
                "repair_admission": grant, "requirements": [
                    "repair_only_the_exact_sdk_repair_writable_paths_no_other_workspace_or_game_writes",
                    "inspect_only_the_private_projected_source_evidence_and_approved_sdk_files_no_raw_source_reads",
                    "historical_source_windows_are_not_complete_effect_proof_unknown_or_truncated_boundaries_stay_held",
                    "run_only_the_bound_synthetic_test_argv_via_core_check_extractor_preparation",
                    "do_not_run_the_audit_translate_change_inventory_approvals_or_activate_the_sdk",
                    "return_categorical_receipt_only_owner_activates_changed_sdk_after_sealing",
                ]}
    operation = bind_operation(work, activation, request)
    data = invoke_operation(work, activation, operation, "prepare", arguments=arguments)
    allowed = {"payload", "artifact_name", "requirements", "repair_scope", "inspection_assets", "standalone"}
    if (set(data) - allowed or not isinstance(data.get("payload"), dict)
            or not isinstance(data.get("requirements", []), list)
            or any(not isinstance(x, str) for x in data.get("requirements", []))):
        _fail()
    if type(data.get("standalone", False)) is not bool:
        _fail()
    if "artifact_name" in data and (not isinstance(data["artifact_name"], str)
            or Path(data["artifact_name"]).name != data["artifact_name"] or not data["artifact_name"].endswith(".json")):
        _fail()
    scope = data.get("repair_scope", {})
    if (not isinstance(scope, dict) or set(scope) - {"projection_constraints", "required"}
            or type(scope.get("projection_constraints", 0)) is not int or scope.get("projection_constraints", 0) < 0
            or type(scope.get("required", False)) is not bool):
        _fail()
    assets = data.get("inspection_assets", [])
    if not isinstance(assets, list) or any(not isinstance(x, str) or not Path(x).is_absolute() for x in assets):
        _fail()
    return {"binding": bind_operation(work, activation, {"operation": request["operation"], "payload": data["payload"]}),
            **{key: value for key, value in data.items() if key != "payload"}}


def bind_task_operation(work: Path, activation: dict, operation: dict, task: dict, inspection_assets: list[str]) -> dict:
    if task.get("sdk_repair"):
        return {"binding": operation, "requirements": [], "inspection_assets": []}
    data = invoke_operation(work, activation, operation, "bind-task", task=task,
                            arguments={"inspection_assets": inspection_assets})
    if (set(data) != {"payload", "requirements", "inspection_assets"}
            or not isinstance(data["payload"], dict) or not isinstance(data["requirements"], list)
            or any(not isinstance(value, str) for value in data["requirements"])
            or not isinstance(data["inspection_assets"], list)
            or any(not isinstance(value, str) or not Path(value).is_absolute() for value in data["inspection_assets"])):
        _fail()
    return {"binding": bind_operation(work, activation, {"operation": operation["operation"], "payload": data["payload"]}),
            "requirements": data["requirements"], "inspection_assets": data["inspection_assets"]}


def validate_metadata(value, categories=()):
    """Only categorical keys, counts, booleans, and digests can leave SDK reports."""
    if type(value) in {int, bool}:
        if type(value) is int and value < 0:
            _fail()
        return
    if isinstance(value, str) and (value in categories or re.fullmatch(r"[a-f0-9]{64}", value)):
        return
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", key):
                _fail()
            validate_metadata(child, categories)
        return
    _fail()


def seal_operation(work: Path, task: dict, artifact_paths: list[str]) -> dict:
    if task.get("sdk_repair"):
        from .sdk_repair import seal_repair
        data = seal_repair(work, task)
    else:
        data = invoke_operation(work, task["sdk_activation"], task["sdk_operation"], "validate",
                                task=task, arguments={"artifact_paths": artifact_paths})
    validate_metadata(data, task["sdk_operation"].get("metadata_categories", ()))
    artifact = _file(work, task["output_artifact"])
    proof = {"schema": "parr0t.sdk-operation-metadata.v1", "task_id": task["task_id"],
             "operation_sha256": stable_hash(task["sdk_operation"]),
             "artifact_sha256": sha256(artifact.read_bytes()).hexdigest(), "metadata": data}
    path = artifact.with_suffix(".sdk-metadata.json")
    path.write_text(json.dumps(proof, sort_keys=True) + "\n", encoding="utf-8")
    return data


def operation_metadata(work: Path, task: dict) -> dict:
    """Read previously sealed numeric SDK output without executing SDK code."""
    artifact = _file(work, task["output_artifact"])
    proof = json.loads(artifact.with_suffix(".sdk-metadata.json").read_bytes())
    if (proof.get("schema") != "parr0t.sdk-operation-metadata.v1" or proof.get("task_id") != task["task_id"]
            or proof.get("operation_sha256") != stable_hash(task["sdk_operation"])
            or proof.get("artifact_sha256") != sha256(artifact.read_bytes()).hexdigest()):
        _fail()
    validate_metadata(proof["metadata"], task["sdk_operation"].get("metadata_categories", ()))
    return proof["metadata"]
