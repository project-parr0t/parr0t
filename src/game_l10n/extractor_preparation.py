"""Content-bound extractor readiness; deliberately separate from inventory coverage."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .errors import ConfigurationError
from .privacy import is_within
from .store import stable_hash

PROFILE_PATH = "tools/extractor-preparation.json"
ATTESTATION_PATH = ".game-l10n/extractor-preparation.json"
DISPLAY_ATTESTATION_PATH = ".game-l10n/display-extractor-preparation.json"
DISPLAY_CAPABILITY = "display-inventory-bound-task"
IMAGE_CANDIDATE_ATTESTATION_PATH = ".game-l10n/image-candidate-preparation.json"
IMAGE_CANDIDATE_OUTPUT = "inputs/image-inspection-candidates.json"
IMAGE_CANDIDATE_SCHEMA = "parr0t.image-candidate-preparation.v1"
PROFILE_SCHEMA = "parr0t.extractor-preparation-profile.v1"
CHECK_SCHEMA = "parr0t.extractor-preparation-check.v1"
REQUEST_SCHEMA = "parr0t.extractor-preparation-request.v1"
ATTESTATION_SCHEMA = "parr0t.extractor-preparation.v1"
PURPOSE = "extractor_preparation"
ACTION = "prepare_and_validate_extractors"


def _fail(reason: str = "bound extractor preparation is required") -> None:
    raise ConfigurationError(f"E_EXTRACTOR_PREPARATION_PENDING: {reason}")


def _file(work_dir: Path, relative: Any) -> Path:
    from .control_plane import safe_artifact_path
    if not isinstance(relative, str) or not safe_artifact_path(Path(relative)):
        _fail()
    path = (work_dir / relative).resolve()
    if not is_within(path, work_dir.resolve()):
        _fail()
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        _fail()
    return value


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _codes(value: Any) -> list[str]:
    if (
        not isinstance(value, list) or not value
        or any(not isinstance(item, str) or re.fullmatch(r"[a-z0-9][a-z0-9._-]*", item) is None for item in value)
        or len(set(value)) != len(value)
    ):
        _fail()
    return sorted(value)


def apply_extractor_requirements(
    work_dir: Path, requirements_path: Path, expected_sha256: str,
) -> dict[str, Any]:
    """Apply an exact Core-produced additive repair without changing other policy."""
    from .workspace import _write_config, load_config

    work_dir = work_dir.resolve()
    try:
        relative = (work_dir / requirements_path).resolve().relative_to(work_dir).as_posix()
    except ValueError as exc:
        raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: workspace artifact required") from exc
    path = _file(work_dir, relative)
    if (
        not isinstance(expected_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
        or not path.is_file() or _digest(path) != expected_sha256
    ):
        raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: artifact binding changed")
    requirements = _read(path)
    capabilities = set(_codes(requirements.get("required_capabilities")))
    formats = set(_codes(requirements.get("required_formats")))
    metadata = requirements.get("source_metadata")
    if not isinstance(metadata, dict) or not metadata:
        raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: source metadata required")
    config = load_config(work_dir)
    previous = config.get("extractor_requirements") or {}
    if not isinstance(previous, dict):
        raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: existing requirements malformed")
    if previous:
        prior_metadata = previous.get("source_metadata")
        if not isinstance(prior_metadata, dict):
            raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: existing source metadata malformed")
        image_fields = ("image_candidate_discovery", "image_candidate_discovery_history")
        if any(key in prior_metadata or key in metadata for key in image_fields):
            prior_image = prior_metadata.get("image_candidate_discovery")
            image = metadata.get("image_candidate_discovery")
            prior_history = prior_metadata.get("image_candidate_discovery_history", [])
            history = metadata.get("image_candidate_discovery_history", [])
            if (
                not isinstance(image, dict) or not image
                or prior_image is not None and not isinstance(prior_image, dict)
                or not isinstance(prior_history, list) or not isinstance(history, list)
                or any(not isinstance(item, dict) for item in history)
                or history[:len(prior_history)] != prior_history
                or (prior_image is None or prior_image == image) and history != prior_history
                or prior_image is not None and prior_image != image and prior_image not in history
            ):
                raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: image revisions require retained history")
        if (
            not set(_codes(previous.get("required_capabilities"))) <= capabilities
            or not set(_codes(previous.get("required_formats"))) <= formats
            or any(
                key not in metadata
                or (key not in image_fields and metadata[key] != value)
                for key, value in prior_metadata.items()
            )
            or any(
                requirements.get(key) != value
                for key, value in previous.items()
                if key not in {"required_capabilities", "required_formats", "source_metadata"}
            )
        ):
            raise ConfigurationError("E_EXTRACTOR_REQUIREMENTS_INVALID: repair must preserve existing requirements")
    if requirements != previous:
        config["extractor_requirements"] = requirements
        _write_config(work_dir, config)
    return requirements


def preparation_required(work_dir: Path, config: dict[str, Any]) -> bool:
    selection = config.get("sdk_selection", {})
    decision = selection.get("decision") or {}
    evaluation = selection.get("evaluations", {}).get(decision.get("branch"), {})
    requirements = config.get("extractor_requirements", {})
    return bool(
        decision.get("mode") in {"extend", "derive-new", "private-new"}
        or evaluation.get("result") == "partial"
        or requirements
        or (work_dir / PROFILE_PATH).exists()
        or (work_dir / ATTESTATION_PATH).exists()
    )


def _binding(work_dir: Path, config: dict[str, Any], activation: dict[str, Any], *,
             display_only: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    from .workspace import _workspace_tool_binding
    requirements = config.get("extractor_requirements")
    if not isinstance(requirements, dict) or not isinstance(requirements.get("source_metadata"), dict) or not requirements["source_metadata"]:
        _fail()
    capabilities = _codes(requirements.get("required_capabilities"))
    formats = _codes(requirements.get("required_formats"))
    profile = _read(work_dir / PROFILE_PATH)
    if (
        profile.get("schema") != PROFILE_SCHEMA
        or _codes(profile.get("required_capabilities")) != capabilities
        or _codes(profile.get("required_formats")) != formats
        or profile.get("source_metadata") != requirements["source_metadata"]
    ):
        _fail()
    paths = profile.get("extractor_paths")
    checks = profile.get("checks")
    if not isinstance(paths, list) or not paths or len(set(paths)) != len(paths) or not isinstance(checks, list) or not checks:
        _fail()
    files = {relative: _digest(_file(work_dir, relative)) for relative in paths}
    seen: set[str] = set()
    covered_formats: set[str] = set()
    covered_capabilities: set[str] = set()
    outputs: set[str] = set()
    inputs: set[str] = set()
    for check in checks:
        if not isinstance(check, dict):
            _fail()
        identifier = _codes([check.get("id")])[0]
        if identifier in seen or check.get("format") not in formats:
            _fail()
        seen.add(identifier)
        covered_formats.add(check["format"])
        check_capabilities = _codes(check.get("capabilities"))
        if not set(check_capabilities) <= set(capabilities):
            _fail()
        covered_capabilities.update(check_capabilities)
        runner = check.get("runner")
        if runner not in files or _file(work_dir, runner).suffix != ".py":
            _fail()
        arguments = check.get("arguments", [])
        if not isinstance(arguments, list) or any(not isinstance(arg, str) for arg in arguments):
            _fail()
        cases = check.get("cases")
        if not isinstance(cases, list) or not cases:
            _fail()
        case_ids: set[str] = set()
        for case in cases:
            if not isinstance(case, dict) or set(case) != {"id", "input_path", "expected_path", "actual_path"}:
                _fail()
            case_id = _codes([case["id"]])[0]
            if case_id in case_ids:
                _fail()
            case_ids.add(case_id)
            for field in ("input_path", "expected_path"):
                relative = case[field]
                files[relative] = _digest(_file(work_dir, relative))
                inputs.add(relative)
            output = case["actual_path"]
            _file(work_dir, output)
            if output in outputs:
                _fail()
            outputs.add(output)
    if covered_formats != set(formats) or covered_capabilities != set(capabilities) or outputs & (inputs | set(files)):
        _fail()
    if display_only:
        checks = [check for check in checks if check["format"] not in {"active-locale-catalog", "image-font-resources"}]
        if not any(DISPLAY_CAPABILITY in check["capabilities"] for check in checks):
            _fail()
        profile = {**profile, "checks": checks}
    return {
        "selection": config.get("sdk_selection"),
        "activation": activation,
        "workspace_tools": _workspace_tool_binding(work_dir),
        "requirements": requirements,
        "profile_sha256": _digest(work_dir / PROFILE_PATH),
        "implemented_files": files,
        **({"scope": "display_inventory"} if display_only else {}),
    }, profile


def _validate_evidence(
    work_dir: Path, evidence: dict[str, Any], binding: dict[str, Any],
    profile: dict[str, Any], config: dict[str, Any],
) -> int:
    if evidence.get("schema") != ATTESTATION_SCHEMA or evidence.get("status") != "ready" or evidence.get("binding") != binding:
        _fail()
    records = evidence.get("checks")
    if not isinstance(records, list) or len(records) != len(profile["checks"]):
        _fail()
    count = 0
    for check, record in zip(profile["checks"], records):
        if not isinstance(record, dict) or record.get("id") != check["id"]:
            _fail()
        request_path = _file(work_dir, record.get("request_path"))
        result_path = _file(work_dir, record.get("result_path"))
        request = _read(request_path)
        result = _read(result_path)
        unsigned = {key: value for key, value in request.items() if key != "request_id"}
        if (
            request.get("schema") != REQUEST_SCHEMA
            or request.get("request_id") != stable_hash(unsigned)
            or request.get("binding_fingerprint") != stable_hash(binding)
            or request.get("task_id") != evidence.get("task_id")
            or request.get("check") != check
            or result.get("schema") != CHECK_SCHEMA
            or set(result) != {"schema", "request_id", "cases"}
            or result.get("request_id") != request.get("request_id")
            or result.get("cases") != check["cases"]
            or record.get("request_sha256") != _digest(request_path)
            or record.get("result_sha256") != _digest(result_path)
        ):
            _fail(f"invalid fixture result for {check['id']}")
        actual = {}
        for case in check["cases"]:
            actual[case["actual_path"]] = _digest(_file(work_dir, case["actual_path"]))
            if actual[case["actual_path"]] != _digest(_file(work_dir, case["expected_path"])):
                _fail(f"unexpected fixture output for {check['id']}/{case['id']}")
            count += 1
        if actual != record.get("outputs"):
            _fail()
    if binding.get("scope") != "display_inventory":
        from .data_plane_task import validate_image_candidate_preparation
        validate_image_candidate_preparation(work_dir, config, evidence)
    return count


def require_extractor_preparation(work_dir: Path, config: dict[str, Any], activation: dict[str, Any], *,
                                  display_only: bool = False) -> dict[str, Any]:
    if not preparation_required(work_dir, config):
        return {"status": "not_required"}
    path = DISPLAY_ATTESTATION_PATH if display_only else ATTESTATION_PATH
    try:
        binding, profile = _binding(work_dir, config, activation, display_only=display_only)
        evidence = _read(work_dir / path)
        from .data_plane_task import _load_bound_data_plane_relay
        relay, task = _load_bound_data_plane_relay(work_dir, _file(work_dir, evidence.get("relay_path")))
        if task.get("purpose") != PURPOSE or task.get("task_id") != evidence.get("task_id") or relay.get("task_id") != evidence.get("task_id"):
            _fail()
        if bool(task.get("display_inventory_preparation")) != display_only:
            _fail()
        if task.get("sdk_activation", {}).get("selection_fingerprint") != activation.get("selection_fingerprint"):
            _fail()
        original = task.get("extractor_requirements")
        if original is not None and original != config.get("extractor_requirements"):
            _fail()
        count = _validate_evidence(work_dir, evidence, binding, profile, config)
        return {"status": "ready", "counts": {"checks": len(profile["checks"]), "cases": count}, "attestation_path": path}
    except (ConfigurationError, OSError, ValueError, TypeError, KeyError, AttributeError):
        _fail()


def preparation_state(work_dir: Path, config: dict[str, Any], activation: dict[str, Any]) -> dict[str, Any]:
    try:
        return require_extractor_preparation(work_dir, config, activation)
    except ConfigurationError:
        return {"status": "pending", "issue_codes": ["E_EXTRACTOR_PREPARATION_PENDING"], "next_action": ACTION, "dispatch_allowed": False}


def display_preparation_failure_status(work_dir: Path) -> dict[str, str] | None:
    """Return only Core-generated fixture diagnostics for the sealed local check."""
    from .data_plane_task import _active_data_plane_dir, _load_bound_data_plane_relay, data_plane_receipt_path

    receipt_path = data_plane_receipt_path(work_dir, "source_probe", purpose=PURPOSE)
    try:
        _, task = _load_bound_data_plane_relay(work_dir, _active_data_plane_dir(receipt_path.parent) / "relay.json")
        if task.get("display_inventory_preparation", {}).get("verification_only") is not True:
            return None
        receipt = _read(receipt_path)
        if (receipt.get("task_id") != task["task_id"] or receipt.get("status") != "error"
                or receipt.get("issue_codes") != ["integrity_invalid"] or not receipt.get("execution", {}).get("complete")):
            return None
        envelope = _file(work_dir, task["output_envelope"])
        report = envelope.with_name(envelope.name.replace("control-envelope.", "preparation-failure.", 1))
        if report == envelope or report.relative_to(work_dir).as_posix() not in receipt.get("artifact_paths", ()):
            return None
        document = _read(report)
        if set(document) != {"task_id", "fixture_error"} or document["task_id"] != task["task_id"]:
            return None
        match = re.fullmatch(
            r"E_EXTRACTOR_PREPARATION_PENDING: "
            r"(fixture runner failed|unexpected fixture output|invalid fixture result) for "
            r"([a-z0-9][a-z0-9._-]{0,63})(?:/([a-z0-9][a-z0-9._-]{0,63}))?"
            r"(?: \(exit (-?[0-9]{1,12})\))?",
            document["fixture_error"],
        )
        if not match:
            return {"category": "binding_invalid"}
        reason, check_id, case_id, exit_code = match.groups()
        check = next((row for row in _read(work_dir / PROFILE_PATH)["checks"] if row["id"] == check_id), None)
        if check is None or case_id and not any(row["id"] == case_id for row in check["cases"]):
            return {"category": "binding_invalid"}
        return {"category": reason.replace(" ", "_"), "check_id": check_id,
                **({"case_id": case_id} if case_id else {}),
                **({"exit_code": exit_code} if exit_code else {})}
    except (ConfigurationError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _seal_image_candidate_check(work_dir: Path, config: dict[str, Any], record: dict[str, Any]) -> int:
    from .data_plane_task import _validated_image_candidate_preparation

    evidence = {"schema": IMAGE_CANDIDATE_SCHEMA, "selection_sha256": stable_hash(config["sdk_selection"]),
                "checks": [record]}
    document, _ = _validated_image_candidate_preparation(work_dir, config, evidence)
    _write(work_dir / IMAGE_CANDIDATE_ATTESTATION_PATH, evidence)
    return len(document["bound_local_assets"])


def recover_image_candidate_check(work_dir: Path, relay_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Salvage an exact candidate check when a later, unrelated check failed."""
    from .control_plane import require_control_plane_ready
    from .data_plane_task import _data_plane_relay_receipt_path, _load_bound_data_plane_relay
    from .native_runtime import native_launch_evidence, require_native_workers_ended
    from .workspace import SDK_ACTIVATION_PATH, SDK_ACTIVATION_SCHEMA

    require_control_plane_ready(work_dir)
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    if task.get("purpose") != PURPOSE or task.get("worker_role") != "source_probe" or "launch_contract" not in relay:
        _fail()
    require_native_workers_ended(work_dir, relay_path)
    receipt = _read(_data_plane_relay_receipt_path(work_dir, relay, task))
    if (receipt.get("task_id") != task["task_id"] or not receipt.get("execution", {}).get("complete")
            or native_launch_evidence(work_dir, relay_path)["issue_codes"]):
        _fail()
    # Reconstruct the historical check request; a Core edit does not rerun it.
    activation = _read(work_dir / SDK_ACTIVATION_PATH)
    if (activation.get("schema") != SDK_ACTIVATION_SCHEMA
            or task["sdk_activation"]["selection_fingerprint"] != activation.get("selection_fingerprint")
            or task["sdk_activation"]["target"] != activation.get("target")):
        _fail()
    binding, profile = _binding(work_dir, config, activation)
    root = relay_path.parent / "checks"
    binding_fingerprint = stable_hash(binding)

    def request_for(item: dict[str, Any]) -> dict[str, Any]:
        request = {"schema": REQUEST_SCHEMA, "task_id": task["task_id"],
                   "binding_fingerprint": binding_fingerprint, "check": item}
        return {**request, "request_id": stable_hash(request)}

    for index, check in enumerate(profile["checks"][:-1]):
        cases = check["cases"]
        if not any(case["actual_path"] == IMAGE_CANDIDATE_OUTPUT for case in cases):
            continue
        request = request_for(check)
        next_check = profile["checks"][index + 1]
        result = {"schema": CHECK_SCHEMA, "request_id": request["request_id"], "cases": cases}
        # Starting the next check proves the candidate runner itself exited successfully.
        if (_read(root / (check["id"] + ".request.json")) != request
                or _read(root / (check["id"] + ".result.json")) != result
                or _read(root / (next_check["id"] + ".request.json")) != request_for(next_check)):
            _fail()
        outputs = {case["actual_path"]: _digest(_file(work_dir, case["actual_path"])) for case in cases}
        if any(outputs[case["actual_path"]] != _digest(_file(work_dir, case["expected_path"])) for case in cases):
            _fail()
        count = _seal_image_candidate_check(work_dir, config, {"outputs": outputs})
        return {"status": "verified", "candidate_count": count}
    _fail()


def _check_extractor_preparation(work_dir: Path, relay_path: Path) -> dict[str, Any]:
    """Run activated local checks inside the isolated worker, never in status."""
    from .data_plane_task import _load_bound_data_plane_relay
    from .workspace import load_config, require_sdk_activation
    relay, task = _load_bound_data_plane_relay(work_dir, relay_path)
    if task.get("purpose") != PURPOSE or task.get("worker_role") != "source_probe":
        _fail()
    if task.get("sdk_repair"):
        from .sdk_repair import check_repair
        return check_repair(work_dir, task, relay_path)
    if task.get("sdk_operation_standalone"):
        from .sdk_operations import invoke_operation

        activation = require_sdk_activation(work_dir, load_config(work_dir))
        result = invoke_operation(work_dir, activation, task["sdk_operation"], "run", task=task)
        if (set(result) != {"checks", "cases"}
                or any(type(value) is not int or value < 1 for value in result.values())):
            _fail("E_SDK_OPERATION_RESULT_INVALID")
        return {"status": "ready", "counts": result, "attestation_path": task["output_artifact"]}
    if task["output_artifact"] not in {ATTESTATION_PATH, DISPLAY_ATTESTATION_PATH}:
        _fail("E_SDK_OPERATION_RECOVERY_REQUIRED")
    display_only = bool(task.get("display_inventory_preparation"))
    path = DISPLAY_ATTESTATION_PATH if display_only else ATTESTATION_PATH
    _write(work_dir / path, {"schema": ATTESTATION_SCHEMA, "status": "pending", "task_id": task["task_id"]})
    config = load_config(work_dir)
    activation = require_sdk_activation(work_dir, config)
    if activation.get("selection_fingerprint") != task.get("sdk_activation", {}).get("selection_fingerprint"):
        _fail()
    if task.get("extractor_requirements") is not None and task["extractor_requirements"] != config.get("extractor_requirements"):
        _fail()
    binding, profile = _binding(work_dir, config, activation, display_only=display_only)
    records = []
    check_root = relay_path.resolve().parent / "checks"
    for check in profile["checks"]:
        request_path = check_root / (check["id"] + ".request.json")
        result_path = check_root / (check["id"] + ".result.json")
        unsigned = {"schema": REQUEST_SCHEMA, "task_id": task["task_id"], "binding_fingerprint": stable_hash(binding), "check": check}
        request = {**unsigned, "request_id": stable_hash(unsigned)}
        _write(request_path, request)
        result_path.unlink(missing_ok=True)
        for case in check["cases"]:
            output = _file(work_dir, case["actual_path"])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.unlink(missing_ok=True)
        process = subprocess.run(
            [sys.executable, "-I", "-B", str(_file(work_dir, check["runner"])), *check.get("arguments", []), "--preparation-request", str(request_path), "--preparation-result", str(result_path)],
            cwd=work_dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if process.returncode != 0:
            _fail(f"fixture runner failed for {check['id']} (exit {process.returncode})")
        records.append({
            "id": check["id"], "request_path": request_path.relative_to(work_dir).as_posix(),
            "result_path": result_path.relative_to(work_dir).as_posix(),
            "request_sha256": _digest(request_path), "result_sha256": _digest(result_path),
            "outputs": {case["actual_path"]: _digest(_file(work_dir, case["actual_path"])) for case in check["cases"]},
        })
    # A check cannot rewrite its implementation, fixtures, requirements or activation.
    current = load_config(work_dir)
    current_binding, _ = _binding(work_dir, current, require_sdk_activation(work_dir, current),
                                  display_only=display_only)
    if current_binding != binding:
        _fail()
    evidence = {"schema": ATTESTATION_SCHEMA, "status": "ready", "task_id": task["task_id"], "relay_path": relay_path.resolve().relative_to(work_dir.resolve()).as_posix(), "binding": binding, "checks": records}
    _validate_evidence(work_dir, evidence, binding, profile, current)
    for record in records:
        if IMAGE_CANDIDATE_OUTPUT in record["outputs"]:
            _seal_image_candidate_check(work_dir, config, record)
            break
    _write(work_dir / path, evidence)
    return require_extractor_preparation(work_dir, config, activation, display_only=display_only)


def check_extractor_preparation(work_dir: Path, relay_path: Path) -> dict[str, Any]:
    try:
        return _check_extractor_preparation(work_dir.resolve(), relay_path)
    except ConfigurationError as exc:
        from .sdk_repair import REPAIR_ERROR_CODES
        if str(exc).startswith("E_EXTRACTOR_PREPARATION_PENDING:") or str(exc) in REPAIR_ERROR_CODES:
            raise
        _fail()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        _fail()
