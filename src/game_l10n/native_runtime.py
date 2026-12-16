"""Text-free native host/model bindings and relay launch evidence.

These are launcher records, not provider self-reports or authentication proofs.
No session log or semantic result is read to determine the executing model.
"""
from __future__ import annotations

import json
import os
import re
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any

from .control_plane import control_plane_state, require_control_plane_ready, require_control_plane_entry
from .store import exclusive_file_lock, stable_hash
from .omp_isolation import ISOLATION_ENV, ISOLATION_ISSUE, runtime_isolation, tool_transport_contract
from .model_policy import apply_native_role_models, exact_native_model, model_selection_authorization, native_role_bindings, native_role_models
from .user_role_policy import enforce_runtime_against_user_role_policy, validate_role_policy_assignment

RUNTIME_PATH = ".game-l10n/native/runtime.json"
RUNTIME_SCHEMA = "parr0t.native-runtime.v1"
LAUNCH_SCHEMA = "parr0t.native-launch.v1"
MODEL_FAILURE_CODES = ("host_dispatch_denied", "host_model_not_found", "host_model_unavailable")
# Read historical records without reviving telemetry-only progress gates.
RETIRED_PROGRESS_BLOCKERS = frozenset({
    "E_NATIVE_WORKER_NOT_STARTED",
    "E_NATIVE_WORKER_TERMINATION_UNVERIFIED",
    "E_NATIVE_RELAY_PREFLIGHT_REQUIRED",
    "E_NATIVE_MODEL_REPLAN_REQUIRED",
})
RUNTIME_ISSUES = {
    "E_NATIVE_RELAY_PREFLIGHT_REQUIRED", "E_NATIVE_DISPATCH_UNAVAILABLE",
    "E_NATIVE_WORKER_NOT_STARTED", "E_NATIVE_WORKER_MODEL_MISMATCH",
    "E_NATIVE_WORKER_MODEL_UNAVAILABLE",
    ISOLATION_ISSUE,
}


def core_runtime() -> dict[str, Any]:
    """Identify the running Core and its exact isolated Python launcher."""
    module = Path(__file__).resolve().with_name("cli.py")
    return {
        "module": str(module),
        "python": sys.executable,
        "cli_argv": [
            sys.executable, "-I", "-B",
            str(module.with_name("templates") / "native-python.py"),
        ],
    }


def active_execution_environment_policy(work_dir: Path) -> dict[str, Any] | None:
    """Load the host-selected text-free policy for binding into newly created jobs."""
    runtime = native_runtime(work_dir)
    if runtime is None or runtime["host"] != "omp":
        return None
    selected = os.environ.get("PARR0T_EXECUTION_ENVIRONMENT_POLICY")
    path = (Path(selected) if selected else
            Path(os.environ.get("OMP_AGENT_DIR", str(Path.home() / ".omp/agent")))
            / "parr0t-execution-environment.json")
    if not path.is_file():
        return None
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(policy, dict)
            or set(policy) != {"schema", "host", "authorization", "fallback_on", "fallback_strategy",
                               "preserve_successes", "preserve_isolation", "silent_model_switch_allowed"}
            or policy["schema"] != "parr0t.execution-environment-policy.v1"
            or policy["host"] != "omp" or policy["authorization"] != "user_requested"
            or not isinstance(policy["fallback_on"], list) or not policy["fallback_on"]
            or len(set(policy["fallback_on"])) != len(policy["fallback_on"])
            or set(policy["fallback_on"]) - {"provider_operational_error", "execution_guard_denied"}
            or policy["fallback_strategy"] != "next_configured_native_route"
            or policy["preserve_successes"] is not True
            or policy["preserve_isolation"] is not True
            or policy["silent_model_switch_allowed"] is not False
        ):
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("E_EXECUTION_ENVIRONMENT_POLICY_INVALID") from None
    return policy


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _translation_suffix_checkpoint_path(work_dir: Path, plan: str) -> Path:
    return work_dir / ".game-l10n/native/translation-suffix-checkpoints" / f"{plan}.json"


def _translation_suffix_checkpoint(work_dir: Path, plan: str | None) -> dict | None:
    if not isinstance(plan, str) or not re.fullmatch(r"[a-f0-9]{64}", plan):
        return None
    path = _translation_suffix_checkpoint_path(work_dir, plan)
    if not os.path.lexists(path):
        return None
    receipt = json.loads(path.read_bytes())
    if (not isinstance(receipt, dict) or receipt.get("schema") != "parr0t.translation-suffix-checkpoint.v1"
            or receipt.get("parent_plan") != plan or type(receipt.get("after_wave")) is not int
            or receipt["after_wave"] < 0 or not isinstance(receipt.get("result"), dict)
            or receipt.get("fingerprint") != stable_hash({k: v for k, v in receipt.items() if k != "fingerprint"})):
        raise ValueError("E_NATIVE_TRANSLATION_SUFFIX_CHECKPOINT_INVALID")
    return receipt


def _require_native_wave_open(work_dir: Path, plan: str | None, wave: int) -> None:
    receipt = _translation_suffix_checkpoint(work_dir, plan)
    if receipt is not None and wave > receipt["after_wave"]:
        raise ValueError("E_NATIVE_TRANSLATION_SUFFIX_REBATCHED: continue the bound successor")


def configure_native_runtime(work_dir: Path, host: str, models: dict[str, str],
                             *, transport: str | None = None,
                             omp_isolation: str | None = None,
                             role_models: dict[str, str] | None = None,
                             user_requested_models: bool = False,
                             host_policy_fingerprint: str | None = None,
                             retired_routes: tuple[str, ...] = ()) -> dict[str, Any]:
    validate_role_policy_assignment(work_dir, role_models=role_models, route_models=models)
    if retired_routes and (not user_requested_models or not all(
        re.fullmatch(r"native-[a-z0-9][a-z0-9._-]*", route) for route in retired_routes
    )):
        raise ValueError("E_MODEL_POLICY_USER_REQUEST_REQUIRED")
    policy_config = {}
    config_path = work_dir / "game-l10n.json"
    if role_models:
        if not user_requested_models:
            raise ValueError("E_MODEL_POLICY_USER_REQUEST_REQUIRED")
        from .workspace import load_config
        from .provider_policy import validate_provider_policy
        policy_config = apply_native_role_models(load_config(work_dir), role_models)
        validate_provider_policy(policy_config)
    elif config_path.is_file():
        # Runtime repair also works with a malformed legacy configuration.
        # A present model policy, however, must validate rather than disappear.
        try:
            stored = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            policy_config = stored
    if host == "omp":
        bindings = {"native-luna": "openai-codex/gpt-6-luna:high", "native-sol": "openai-codex/gpt-6.1-sol:high"}
    elif host == "codex":
        bindings = {"native-luna": "gpt-6-luna", "native-sol": "gpt-6.1-sol"}
    else:
        bindings = {}
    routing = policy_config.get("routing", {})
    routing = routing if isinstance(routing, dict) else {}
    configured_routes = {
        route for key in ("translators", "review_triagers", "reviewers", "rewriters", "context_analyzers")
        if isinstance(routing.get(key), list)
        for route in routing[key] if isinstance(route, str)
    }
    if configured_routes or models:
        bindings = {route: model for route, model in bindings.items() if route in configured_routes}
    try:
        previous = native_runtime(work_dir, allow_stale_generation=True)
    except ValueError:
        previous = None  # An explicit bind may repair invalid runtime metadata.
    if previous is not None and previous["host"] == host:
        if not configured_routes:
            bindings = {}
        bindings.update(previous["models"])
        if transport is None:
            transport = previous.get("transport", "collaboration")
    elif previous is not None and host == "neon":
        # Preserve already-approved exact model bindings when switching to Neon routing.
        bindings.update(previous["models"])
    if transport is None and host == "neon":
        transport = "native-host-api"
    transport = transport or "collaboration"
    from .native_host import resolve_native_model
    selector_host = host if transport == "collaboration" else ""
    models = {route: resolve_native_model(work_dir, selector_host, model) for route, model in models.items()}
    requested_roles = native_role_models(policy_config)
    resolved_roles = {role: resolve_native_model(work_dir, selector_host, model) for role, model in requested_roles.items()}
    policy_changed = bool(role_models) or resolved_roles != requested_roles
    if resolved_roles != requested_roles:
        policy_config = apply_native_role_models(policy_config, resolved_roles)
    if transport not in {"collaboration", "native-host-api"} or (transport == "collaboration" and host not in {"codex", "omp"}):
        raise ValueError("E_NATIVE_RUNTIME_INVALID: unsupported host or transport")
    if (
        not all(re.fullmatch(r"native-[a-z0-9][a-z0-9._-]*", route) for route in models)
        or not all(exact_native_model(value) for value in models.values())
    ):
        raise ValueError("E_NATIVE_RUNTIME_INVALID: use exact route=model bindings")
    bindings.update(models)
    requested_bindings = native_role_bindings(policy_config)
    if any(route in models and models[route] != model for route, model in requested_bindings.items()):
        raise ValueError("E_MODEL_POLICY_BINDING_CONFLICT: explicit role models take precedence")
    bindings.update(requested_bindings)
    for route in retired_routes:
        if route in configured_routes or route in requested_bindings or route in models:
            raise ValueError("E_MODEL_POLICY_ROUTE_STILL_CONFIGURED")
        bindings.pop(route, None)
    effective_roles = dict(resolved_roles)
    policy_routing = policy_config.get("routing") or {}
    if isinstance(policy_routing, dict):
        for role, key in (
            ("translation", "translators"),
            ("triage", "review_triagers"),
            ("strong-review", "reviewers"),
            ("rewrite", "rewriters"),
            ("context", "context_analyzers"),
        ):
            routes_for_role = policy_routing.get(key)
            if (
                role not in effective_roles
                and isinstance(routes_for_role, list)
                and len(routes_for_role) == 1
                and routes_for_role[0] in bindings
            ):
                effective_roles[role] = bindings[routes_for_role[0]]
    validate_role_policy_assignment(work_dir, role_models=effective_roles, route_models=bindings)
    payload = {
        "schema": RUNTIME_SCHEMA, "host": host, "models": bindings,
        "control_generation": int(control_plane_state(work_dir).get("generation", 0)),
    }
    if host == "omp" and transport == "collaboration":
        if omp_isolation is None:
            omp_isolation = (
                previous.get("omp_isolation", "guarded")
                if previous is not None and previous["host"] == host
                and previous.get("transport", "collaboration") == "collaboration"
                else "guarded" if os.environ.get(ISOLATION_ENV) else "prompt"
            )
        if omp_isolation not in {"prompt", "guarded"}:
            raise ValueError("E_NATIVE_RUNTIME_INVALID: unsupported OMP isolation mode")
        payload["omp_isolation"] = omp_isolation
        from .omp_host_policy import host_policy_fingerprint as policy_identity
        observed_policy = policy_identity(host_policy_fingerprint)
        if observed_policy is None and previous is not None and previous["host"] == host:
            observed_policy = previous.get("host_policy_fingerprint")
        if observed_policy is not None:
            payload["host_policy_fingerprint"] = observed_policy
    elif omp_isolation is not None:
        raise ValueError("E_NATIVE_RUNTIME_INVALID: OMP isolation requires OMP collaboration")
    if host_policy_fingerprint is not None and (host != "omp" or transport != "collaboration"):
        raise ValueError("E_NATIVE_HOST_POLICY_FINGERPRINT_INVALID")
    if transport == "native-host-api":
        from .native_host import native_host_profile
        payload.update(transport=transport, host_profile_fingerprint=native_host_profile(work_dir, host)["fingerprint"])
    runtime_isolation(work_dir, payload)
    _write(work_dir / RUNTIME_PATH, {**payload, "fingerprint": stable_hash(payload)})
    if policy_changed:
        from .workspace import _write_config
        _write_config(work_dir, policy_config)
    return {**payload, "runtime_path": RUNTIME_PATH}


def native_runtime(work_dir: Path, *, required: bool = False,
                   allow_stale_generation: bool = False) -> dict[str, Any] | None:
    path = work_dir / RUNTIME_PATH
    if not path.is_file():
        if required:
            raise ValueError("E_NATIVE_RUNTIME_REQUIRED: run native-runtime --host codex or omp")
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        unsigned = {key: item for key, item in value.items() if key != "fingerprint"}
        broker = value.get("transport") == "native-host-api"
        required_keys = {"schema", "host", "models", "control_generation", "fingerprint"}
        if broker:
            from .native_host import native_host_profile
            required_keys |= {"transport", "host_profile_fingerprint"}
            profile = native_host_profile(work_dir, value["host"])
        if "omp_isolation" in value:
            required_keys.add("omp_isolation")
        if "host_policy_fingerprint" in value:
            required_keys.add("host_policy_fingerprint")
        valid = (
            set(value) == required_keys
            and value["schema"] == RUNTIME_SCHEMA
            and (value["host_profile_fingerprint"] == profile["fingerprint"] if broker else value["host"] in {"codex", "omp"})
            and ("omp_isolation" not in value or (
                value["host"] == "omp" and not broker
                and value["omp_isolation"] in {"prompt", "guarded"}
            ))
            and ("host_policy_fingerprint" not in value or (
                value["host"] == "omp" and not broker
                and isinstance(value["host_policy_fingerprint"], str)
                and re.fullmatch(r"[a-f0-9]{64}", value["host_policy_fingerprint"]) is not None
            ))
            and value["fingerprint"] == stable_hash(unsigned)
            and (allow_stale_generation or value["control_generation"] == int(control_plane_state(work_dir).get("generation", 0)))
            and isinstance(value["models"], dict)
            and all(re.fullmatch(r"native-[a-z0-9][a-z0-9._-]*", route) for route in value["models"])
            and all(exact_native_model(model) for model in value["models"].values())
        )
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        valid = False
    if not valid:
        raise ValueError("E_NATIVE_RUNTIME_INVALID: rebind the current host and generation")
    return value


def launch_contract(work_dir: Path, route: str, tasks: list[str]) -> dict[str, Any] | None:
    require_control_plane_ready(work_dir)
    runtime = native_runtime(work_dir)
    if runtime is None:
        return None  # Legacy library/checkpoint compatibility; public CLI requires binding.
    if route not in runtime["models"]:
        raise ValueError("E_NATIVE_RUNTIME_INVALID: native route has no exact model")
    policy_config = {}
    config_path = work_dir / "game-l10n.json"
    if config_path.is_file():
        policy_config = json.loads(config_path.read_text(encoding="utf-8"))
        requested = native_role_bindings(policy_config).get(route)
        if requested is not None and runtime["models"][route] != requested:
            raise ValueError("E_MODEL_POLICY_BINDING_REQUIRED: requested role model is not bound")
    enforce_runtime_against_user_role_policy(work_dir, route, runtime["models"][route])
    contract = {
        "host": runtime["host"], "runtime_fingerprint": runtime["fingerprint"],
        "route": route, "model": runtime["models"][route], "tasks": tasks,
        "history_mode": "none", "inherit_model_allowed": False,
        "relay_prompt": (
            "Check dispatch capability in this relay's own callable tool namespace. "
            "For OMP, use the built-in task tool directly; a deferred task tool may be "
            "resolved through xd://task. Do not use eval agent(), workpool(), a "
            "model-bearing process, or an extra agent to test dispatch capability. "
            "Start only the exact bound tasks, using the exact model and worker prompt. "
            "A capability-test child would consume the worker depth and cannot establish "
            "this relay's capability; its inability to spawn grandchildren is not evidence "
            "that this relay cannot start workers. Record capability-unavailable only "
            "from this relay's own dispatch surface, never a descendant's report."
        ),
        "worker_prompt": (
            "You are the native worker selected for this binding, not the relay. "
            "For semantic work, this session is already the exact requested model: "
            "perform the bound task using your own current model inference. "
            "No separate model-dispatch tool or API is required or permitted; "
            "its absence alone is not model unavailability. "
            "Read and verify only the exact task locator, digest and slot supplied with this prompt, "
            "then follow that immutable task and write its bound outputs. "
            "For a finalizer binding, run only the bound deterministic finalization command. "
            "Do not delegate or send agent/IRC messages to any parent or sibling. "
            "Return only the bound result or envelope path."
        ),
        "capability_preflight_required": True,
        "spawn_model_parameter": "tasks[].model" if runtime["host"] == "omp" else "model",
        "preflight": "verify_dispatch_and_live_host_operator_grants_then_attempt_only_exact_bound_model",
        "launch_policy": "pass_model_explicitly_then_record_returned_worker_id; skip_already_started_tasks",
        "unavailable_action": "record_capability_unavailable_or_model_unavailable_then_seal_without_results",
        "record_command": "game-l10n record-native-launch --workspace <workspace> --relay <relay-path>",
        "model_evidence": "explicit_spawn_arguments_and_host_model_metadata_when_available",
        "model_authorization": model_selection_authorization(policy_config, route, runtime["models"][route]),
        "unavailability_evidence": "observed_host_result_only_not_absence_from_advertised_models",
        "lifecycle_observation": "finite_interruptible_per_call_only_not_a_job_timeout",
        "cancellation_priority": "cancel_owned_child_promptly_on_observed_operational_error_before_replacement",
        "operational_failure_policy": "record_only_observed_provider_or_guard_errors; terminal_owner_cancellation_required_before_replacement",
    }
    if runtime["host"] == "omp" and runtime.get("transport", "collaboration") == "collaboration":
        contract.update(
            host_policy_fingerprint=runtime.get("host_policy_fingerprint"),
            host_policy_repair=(
                "Read the actual host model-role, per-call allowlist and agent-override settings. "
                "An available catalog model is not an operator grant. After a genuine policy repair, "
                "bind its changed host-policy fingerprint through native-runtime and prepare a fresh task; "
                "preserve exact models and old terminal evidence. Never repeat an unchanged denied binding."
            ),
        )
    isolation = runtime_isolation(work_dir, runtime)
    if isolation is not None:
        contract.update(message_isolation=isolation,
                        tool_transport=tool_transport_contract(prompt=runtime.get("omp_isolation") == "prompt"))
    if runtime.get("transport") == "native-host-api":
        from .native_host import verified_host_probe
        verified_host_probe(work_dir, runtime, route)
        contract.update(transport="native-host-api", host_profile_fingerprint=runtime["host_profile_fingerprint"],
                        spawn_model_parameter="model", preflight="verified_native_host_live_probe",
                        model_evidence="native_host_explicit_model_and_observed_model")
    return contract


def native_model_worker_width(
    routing: dict[str, Any], model: str, default: int, *, requested: int | None = None,
) -> int:
    limits = routing.get("native_model_max_workers", {})
    if not isinstance(limits, dict):
        raise ValueError("native_model_max_workers must map exact models to positive integers")
    if model not in limits:
        return default if requested is None else requested
    limit = limits[model]
    if type(limit) is not int or limit < 1:
        raise ValueError("native_model_max_workers must map exact models to positive integers")
    return limit if requested is None else min(requested, limit)


def native_worker_ceiling(work_dir: Path, route: str, requested: int) -> int:
    runtime = native_runtime(work_dir)
    if runtime:
        runtime_isolation(work_dir, runtime)
    if runtime and runtime.get("transport") == "native-host-api":
        from .native_host import verified_host_probe
        from .user_model_limits import get_user_model_limit

        probe_cap = verified_host_probe(work_dir, runtime, route)["max_workers"]
        bound_model = str((runtime.get("models") or {}).get(route) or "")
        user_max = get_user_model_limit(work_dir, bound_model) if bound_model else None
        if user_max is not None:
            return user_max
        return min(requested, probe_cap)
    return requested


def _ledger_path(work_dir: Path, relay_path: Path) -> Path:
    legacy = relay_path.with_name(relay_path.stem + "-launch.json")
    relay = json.loads(relay_path.read_text(encoding="utf-8"))
    if not str(relay.get("schema", "")).startswith("parr0t.data-plane-relay."):
        return legacy
    task_id = relay.get("task_id", "")
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{64}", task_id):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: data-plane task binding changed")
    current = relay_path.with_name(f"{relay_path.stem}-{task_id}-launch.json")
    if current.is_file() or any(current.parent.glob(current.name + ".legacy-*")):
        return current
    old_ledgers = _metadata_versions(legacy)
    if any(row.get("relay_fingerprint") == stable_hash(relay) for row in old_ledgers):
        return legacy
    if old_ledgers:
        # A pre-namespace completed attempt may have left its canonical ledger.
        # Preserve it; only an independently sealed earlier task permits a new key.
        from .data_plane_task import _load_bound_data_plane_relay, data_plane_receipt_path
        _, task = _load_bound_data_plane_relay(work_dir, relay_path)
        receipt_path = data_plane_receipt_path(
            work_dir, str(relay["worker_role"]), purpose=task.get("purpose", "")
        )
        receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else {}
        if not (
            receipt.get("schema") in {"parr0t.data-plane-receipt.v1", "parr0t.data-plane-receipt.v2"}
            and isinstance(receipt.get("task_id"), str)
            and receipt["task_id"] != task_id
            and receipt.get("worker_role") == relay.get("worker_role")
            and receipt.get("stage") == relay.get("stage")
            and isinstance(relay.get("attempt"), int) and relay["attempt"] > 1
        ):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: launcher evidence changed")
    return current


def _metadata_versions(path: Path) -> list[dict[str, Any]]:
    """Use archives only when a repair already removed the canonical file."""
    paths = [path] if path.is_file() else sorted(path.parent.glob(path.name + ".legacy-*"))
    values = []
    for candidate in paths:
        original = candidate.read_bytes()
        if candidate != path and candidate.name != path.name + ".legacy-" + sha256(original).hexdigest():
            continue
        value = json.loads(original)
        if isinstance(value, dict):
            values.append(value)
    return values


def _unstarted_launch_ledger(work_dir: Path, relay_path: Path, relay: dict) -> dict:
    matched = []
    for ledger in _metadata_versions(_ledger_path(work_dir, relay_path)):
        if ledger.get("relay_fingerprint") != stable_hash(relay):
            continue
        if (ledger.get("schema") != LAUNCH_SCHEMA or ledger.get("workers") != {}
                or ledger.get("capability") not in {"unknown", "available", "unavailable"}
                or ledger.get("issue_code", "") not in RUNTIME_ISSUES | {""}):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: cannot rebind a started or unverified worker")
        matched.append(ledger)
    if matched:
        return matched[-1]
    raise ValueError("E_NATIVE_LAUNCH_INVALID: cannot rebind a started or unverified worker")


def _archive_metadata(path: Path) -> None:
    if path.is_file():
        original = path.read_bytes()
        archive = path.with_name(path.name + ".legacy-" + sha256(original).hexdigest())
        if archive.exists() and archive.read_bytes() != original:
            raise ValueError("E_NATIVE_LAUNCH_INVALID: metadata archive changed")
        archive.write_bytes(original)


def _relay_command_argv(work_dir: Path, relay_path: Path, relay: dict) -> dict[str, Any]:
    """Supply complete argv; only the returned worker ID remains host-provided."""
    contract = relay.get("launch_contract")
    if (not isinstance(contract, dict) or not isinstance(contract.get("model"), str)
            or not isinstance(contract.get("tasks"), list)
            or not all(isinstance(task, str) for task in contract["tasks"])
            or len(set(contract["tasks"])) != len(contract["tasks"])):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: lifecycle commands need a bound model and tasks")
    prefix = contract.get("tool_transport", {}).get("relay_python_argv_prefix", ["-m", "game_l10n.cli"])
    workspace = ["--workspace", str(work_dir.resolve())]
    relative = relay_path.resolve().relative_to(work_dir.resolve()).as_posix()
    launch = [*prefix, "record-native-launch", *workspace, "--relay", relative]
    commands: dict[str, Any] = {
        event: [*launch, "--event", event]
        for event in ("capability-available", "capability-unavailable", "model-unavailable")
    }
    if "model_authorization" in contract:
        del commands["model-unavailable"]
        commands.update({
            f"model-unavailable:{code}": [*launch, "--event", "model-unavailable", "--failure-code", code]
            for code in MODEL_FAILURE_CODES
        })
    commands["worker-started"] = {
        task: [*launch, "--event", "worker-started", "--task", task,
               "--model", contract["model"], "--worker-id", "<worker-id>"]
        for task in contract["tasks"]
    }
    native = relay.get("schema") == "parr0t.native-wave-relay.v1"
    commands["seal"] = [*prefix, "seal-native-wave-relay" if native else "seal-data-plane-task",
                        *workspace, "--dispatch" if native else "--relay", relative,
                        "--relay-ended" if native else "--worker-ended"]
    plan = relay.get("execution_plan", {})
    if not native and plan.get("tracking_required"):
        base = [*prefix, "record-data-plane-relay-event", *workspace, "--relay", relative]
        commands["relay-events"] = {
            f"{event}:{slot}": [*base, "--event", event, "--slot", str(slot)]
            for slot in plan["required_worker_slots"]
            for event in ("worker-started", "worker-ended")
        }
        if plan.get("finalizer_required"):
            commands["relay-events"].update({
                event: [*base, "--event", event]
                for event in ("finalizer-started", "finalizer-ended")
            })
    if not native and "operational_failure_policy" in contract:
        failure_base = [
            *prefix, "record-data-plane-failure", *workspace, "--relay", relative
        ]
        commands["operational-failure"] = {
            code: [*failure_base, "--failure-code", code]
            for code in ("provider_operational_error", "execution_guard_denied")
        }
    return commands


_WAVE_WORKER_DISPATCH_REVISION = 2


def _relay_worker_dispatches(work_dir: Path, relay_path: Path, relay: dict, contract: dict) -> dict:
    """Compile metadata-only, complete native task prompts; never forward task contents."""
    root = work_dir.resolve()
    marker = "PARR0T_OMP_RELAY=" + relay_path.resolve().relative_to(root).as_posix()
    native = relay.get("schema") == "parr0t.native-wave-relay.v1"
    bindings = {row["task"]: row for row in relay.get("task_bindings", [])}
    dispatches = {}
    for key in contract["tasks"]:
        binding = bindings[key] if native else {
            "task": relay["task_path"], "task_sha256": relay["task_sha256"],
        }
        task = (root / binding["task"]).resolve()
        digest = binding["task_sha256"]
        if not task.is_relative_to(root) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: worker task binding changed")
        slot = key if native or key == "finalizer" else int(key.removeprefix("worker-"))
        prompt = (
            f"{contract['worker_prompt']}\n\n{marker}\nPARR0T_OMP_TASK={key}\n"
            f"Workspace: {root}\nTask: {task}\nTask SHA-256: {digest}\nSlot: {slot}\n"
            "Use the absolute workspace as the native process working directory. "
            "Do not search for another workspace or task."
        )
        if native:
            manifest = (root / relay["manifest"]).resolve()
            result = (root / binding["result"]).resolve()
            if contract.get("worker_dispatch_revision") == _WAVE_WORKER_DISPATCH_REVISION:
                instruction = relay["relay_contract"]["worker_message_template"].format(
                    workspace=root, pass_kind=relay["pass_kind"], task=task,
                    manifest=manifest, result=result,
                )
                prompt += f"\n\n{instruction}"
            else:
                prompt += f"\nManifest: {manifest}\nResult: {result}"
            if view := binding.get("worker_view"):
                view_path = root / view["file"]
                if (view_path.resolve() != view_path or view_path.parent != task.parent
                        or view_path != task.with_suffix(".worker-view.json")
                        or not view_path.is_file()
                        or sha256(view_path.read_bytes()).hexdigest() != view["sha256"]):
                    raise ValueError("E_NATIVE_LAUNCH_INVALID: compact worker material changed")
                prompt += (
                    f"\nRead {view_path} (SHA-256 {view['sha256']}) instead of opening the original task JSONL. "
                    "This is the exact bound task's compact material. Its columns describe each record. "
                    "Resolve each *_ref and each metadata or focused-context leaf index against the shared "
                    "values array (0 is null). For focused context, a section may itself be one reference. "
                    "Use the exact language and source policy once from the manifest, not once per record."
                )
        else:
            prompt += (
                "\nWhen your binding writes output_envelope, use the task's control_envelope_contract JSON Schema. "
                "Keep output_artifact separate; do not invent an envelope schema, status, or field names. "
                "Populate status and counts only from observed work; follow your slot's output ownership."
            )
        dispatches[key] = {
            "model": contract["model"], "task_path": str(task), "task_sha256": digest,
            "slot": slot, "worker_prompt": prompt,
        }
    return dispatches


def _stale_unadmitted_omp_relay(work_dir: Path, relay_path: Path, relay: dict) -> bool:
    """Require the durable single-worker OMP protocol and no launch or admission evidence."""
    contract = relay.get("launch_contract") or {}
    if (
        contract.get("host") != "omp"
        or contract.get("transport", "collaboration") != "collaboration"
        or relay.get("execution_plan", {}).get("tracking_required") is not False
        or contract.get("tasks") != ["worker-0"]
        or set(contract.get("worker_dispatches") or {}) != {"worker-0"}
    ):
        return False
    try:
        _load(work_dir, relay_path)
    except ValueError as exc:
        if str(exc) not in {"E_NATIVE_LAUNCH_INVALID: runtime binding changed", ISOLATION_ISSUE}:
            raise
    else:
        return False
    ledger = _ledger_path(work_dir, relay_path)
    if os.path.lexists(ledger) or next(ledger.parent.glob(ledger.name + ".legacy-*"), None):
        return False
    relay_digest = sha256(relay_path.read_bytes()).hexdigest()
    key = sha256(f"{relay_digest}\0worker-0".encode()).hexdigest()
    admission = work_dir / ".game-l10n/native/omp-launch-admissions" / f"{key}.json"
    return not (
        os.path.lexists(admission)
        or next(admission.parent.glob(admission.name + ".failed-*"), None)
    )


def _omp_admission_path(work_dir: Path, fingerprint: str, task: str) -> Path:
    key = sha256(f"{fingerprint}\0{task}".encode()).hexdigest()
    return work_dir / ".game-l10n/native/omp-launch-admissions" / f"{key}.json"


def _read_omp_admission(path: Path, fingerprint: str, task: str) -> dict:
    record = json.loads(path.read_bytes())
    if (not isinstance(record, dict) or record.get("schema") != "parr0t.omp-native-admission.v1"
            or record.get("relay_sha256") != fingerprint or record.get("task") != task
            or record.get("state") not in {"reserved", "started", "ending", "ended", "failed"}):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: host admission changed")
    return record


def _closed_omp_reservations(path: Path, fingerprint: str, task: str) -> dict:
    if not os.path.lexists(path):
        return {}
    evidence = json.loads(path.read_bytes())
    if (not isinstance(evidence, dict) or evidence.get("schema") != "parr0t.omp-closed-reservations.v1"
            or evidence.get("relay_sha256") != fingerprint or evidence.get("task") != task
            or not isinstance(evidence.get("reservations"), dict)):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: closed reservation binding changed")
    for owner, record in evidence["reservations"].items():
        if (not isinstance(record, dict) or not owner or record.get("parent_id") != owner
                or record.get("schema") != "parr0t.omp-native-admission.v1"
                or record.get("relay_sha256") != fingerprint or record.get("task") != task
                or record.get("state") != "reserved" or record.get("worker_id") is not None):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: closed reservation binding changed")
    return evidence["reservations"]


def _observed_omp_relay_end(work_dir: Path, fingerprint: str, owner: str) -> bool:
    key = sha256(f"{fingerprint}\0{owner}".encode()).hexdigest()
    path = work_dir.resolve() / ".game-l10n/native/omp-relay-ends" / f"{key}.json"
    if not os.path.lexists(path):
        return False
    if path.resolve() != path or json.loads(path.read_bytes()) != {
        "schema": "parr0t.omp-native-relay-end.v1", "relay_sha256": fingerprint, "owner": owner,
    }:
        raise ValueError("E_NATIVE_LAUNCH_INVALID: relay end binding changed")
    return True


def _release_closed_omp_reservations(
    work_dir: Path, relay_path: Path, owner: str | None = None, results_dir: Path | None = None,
) -> None:
    """Recover observed-ended reservations under their immutable launch, never dispatch."""
    with exclusive_file_lock(work_dir / ".game-l10n/native/launch.lock", issue_code="E_NATIVE_LAUNCH_BUSY", blocking=True):
        relay, contract, ledger = _load_launch_evidence(work_dir, relay_path)
        if (relay.get("schema") != "parr0t.native-wave-relay.v1" or contract["host"] != "omp"
                or contract.get("transport", "collaboration") != "collaboration" or not contract.get("worker_dispatches")
                or (results_dir is not None and any(
                    (work_dir / binding["result"]).resolve().parent != results_dir.resolve()
                    for binding in relay["task_bindings"]))):
            raise ValueError("E_NATIVE_CLOSED_OMP_RESERVATION_INVALID: exact OMP wave and results directory required")
        fingerprint = sha256(relay_path.read_bytes()).hexdigest()
        releasable = []
        previously_released = False
        for task in contract["tasks"]:
            path = _omp_admission_path(work_dir, fingerprint, task)
            archive = path.with_suffix(".closed.json")
            closed = _closed_omp_reservations(archive, fingerprint, task)
            previously_released |= owner in closed
            worker = ledger["workers"].get(task)
            record = _read_omp_admission(path, fingerprint, task) if os.path.lexists(path) else None
            state = record["state"] if record is not None else None
            if state == "reserved" and record.get("worker_id") is None and worker is None:
                parent = record.get("parent_id")
                owns_reservation = isinstance(parent, str) and bool(parent) and (
                    parent == owner if owner is not None else _observed_omp_relay_end(work_dir, fingerprint, parent)
                )
                if not owns_reservation:
                    raise ValueError("E_NATIVE_WORKER_ACTIVE: reserved slot has no matching relay end")
                if parent in closed and closed[parent] != record:
                    raise ValueError("E_NATIVE_CLOSED_OMP_RESERVATION_INVALID: reservation changed")
                releasable.append((path, archive, closed, record))
            elif state in {"reserved", "started", "ending"}:
                raise ValueError("E_NATIVE_WORKER_ACTIVE: a different or already started slot remains active")
            elif state == "ended" and worker is not None and record.get("worker_id") and record["worker_id"] != worker["worker_id"]:
                raise ValueError("E_NATIVE_LAUNCH_INVALID: terminal worker identity changed")
        if not releasable and not previously_released:
            raise ValueError("E_NATIVE_CLOSED_OMP_RESERVATION_INVALID: no reservation belongs to the ended relay")
        for path, archive, closed, record in releasable:
            closed[record["parent_id"]] = record
            # Publish the old owner's fence before making the slot available.
            _write(archive, {"schema": "parr0t.omp-closed-reservations.v1",
                             "relay_sha256": fingerprint, "task": record["task"], "reservations": closed})
            _write(path, {**record, "state": "failed"})


def _require_recovered_omp_slot_owner(work_dir: Path, relay_path: Path, task: str, worker_id: str) -> None:
    fingerprint = sha256(relay_path.read_bytes()).hexdigest()
    owner = worker_id.rpartition(".")[0]
    if owner and _observed_omp_relay_end(work_dir, fingerprint, owner):
        raise ValueError("E_NATIVE_CLOSED_OMP_RESERVATION_INVALID: the worker's relay has ended")
    path = _omp_admission_path(work_dir, fingerprint, task)
    closed = _closed_omp_reservations(path.with_suffix(".closed.json"), fingerprint, task)
    if closed:
        record = _read_omp_admission(path, fingerprint, task)
        if not owner or owner in closed or record.get("parent_id") != owner or record["state"] not in {"reserved", "started"}:
            raise ValueError("E_NATIVE_CLOSED_OMP_RESERVATION_INVALID: worker is not owned by the fresh relay")


def require_native_workers_ended(
    work_dir: Path, relay_path: Path, *, require_terminal_evidence: bool = False,
    operator_confirmed_stop: bool = False,
) -> None:
    """Reject observed live admissions, never infer activity from missing telemetry."""
    relay_bytes = relay_path.read_bytes()
    relay = json.loads(relay_bytes)
    contract = relay.get("launch_contract")
    if contract is None or "worker_dispatches" not in contract:
        return
    fingerprint = sha256(relay_bytes).hexdigest()
    ledger = None
    for task in contract["tasks"]:
        admission = _omp_admission_path(work_dir, fingerprint, task)
        if not os.path.lexists(admission):
            continue
        record = _read_omp_admission(admission, fingerprint, task)
        if record["state"] in {"reserved", "started", "ending"} and not operator_confirmed_stop:
            raise ValueError("E_NATIVE_WORKER_ACTIVE: wait for the admitted worker before sealing")
        if require_terminal_evidence and record["state"] == "ended" and record.get("worker_id"):
            if ledger is None:
                ledger = _load_launch_evidence(work_dir, relay_path)[2]
            worker = ledger["workers"].get(task)
            if worker is not None and worker["worker_id"] != record["worker_id"]:
                raise ValueError("E_NATIVE_LAUNCH_INVALID: terminal worker identity changed")


def bind_data_plane_launch(work_dir: Path, relay_path: Path) -> None:
    """Attach host routing to an existing core-bound task without rebuilding it."""
    if not relay_path.resolve().is_relative_to(work_dir.resolve() / ".game-l10n"):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: relay escaped control metadata")
    from .data_plane_task import _require_current_data_plane_relay

    _require_current_data_plane_relay(relay_path)
    runtime = native_runtime(work_dir, required=True)
    runtime_isolation(work_dir, runtime)
    relay = json.loads(relay_path.read_text(encoding="utf-8"))
    if "launch_contract" in relay:
        try:
            _load(work_dir, relay_path)
            return
        except ValueError as error:
            if str(error) not in {"E_NATIVE_LAUNCH_INVALID: runtime binding changed", ISOLATION_ISSUE}:
                raise
        # Only an ended, operationally blocked task with evidence of zero
        # starts can follow a newly approved host/model binding.
        from .data_plane_task import _load_bound_data_plane_relay, data_plane_receipt_path
        _, task = _load_bound_data_plane_relay(work_dir, relay_path)
        _unstarted_launch_ledger(work_dir, relay_path, relay)
        role = relay.get("worker_role")
        if not isinstance(role, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", role):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: data-plane role changed")
        receipt_path = data_plane_receipt_path(work_dir, role, purpose=task.get("purpose", ""))
        ended = any(
            receipt.get("task_id") == relay["task_id"] and receipt.get("status") == "error"
            and receipt.get("worker_role") == role and receipt.get("stage") == relay["stage"]
            and receipt.get("control_generation") == int(control_plane_state(work_dir).get("generation", 0))
            and isinstance(receipt.get("issue_codes"), list) and receipt["issue_codes"]
            and all(isinstance(code, str) and code in RUNTIME_ISSUES for code in receipt["issue_codes"])
            for receipt in _metadata_versions(receipt_path)
        )
        if not ended:
            raise ValueError("E_NATIVE_LAUNCH_INVALID: ended data-plane receipt required")
        envelope_path = (work_dir / relay["expected_envelope"]).resolve()
        if not envelope_path.is_relative_to(work_dir.resolve()):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: data-plane envelope escaped workspace")
        paths = (relay_path, receipt_path, _ledger_path(work_dir, relay_path), envelope_path)
        for path in paths:
            _archive_metadata(path)
        for path in paths[1:]:
            path.unlink(missing_ok=True)
    relay["launch_contract"] = _contract_for_relay(work_dir, relay, relay_path)
    if relay.get("schema") == "parr0t.data-plane-relay.v4":
        relay["command_argv"] = _relay_command_argv(work_dir, relay_path, relay)
    _write(relay_path, relay)


def _preserve_legacy_launch_fields(contract: dict | None, previous: dict | None) -> None:
    """Regenerate old launches without introducing new immutable policy fields."""
    if contract is None or not isinstance(previous, dict):
        return
    if "model_authorization" not in previous:
        contract.pop("model_authorization", None)
        contract.pop("unavailability_evidence", None)
        if contract.get("transport") != "native-host-api":
            contract["preflight"] = "inspect_available_dispatch_tool_and_exact_model_before_starting_any_worker"
    for field in (
        "lifecycle_observation",
        "cancellation_priority",
        "operational_failure_policy",
        "worker_prompt",
        "relay_prompt",
    ):
        if field not in previous:
            contract.pop(field, None)


def _contract_for_relay(work_dir: Path, relay: dict, relay_path: Path) -> dict | None:
    if relay.get("schema") == "parr0t.native-wave-relay.v1":
        tasks = [binding["task"] for binding in relay["task_bindings"]]
        route = (relay.get("route_binding") or {}).get("provider") or (
            "native-luna" if relay["pass_kind"] == "translation" else "native-sol"
        )
    else:
        plan = relay.get("execution_plan", {})
        slots = plan.get("required_worker_slots", []) if plan.get("tracking_required") else [0]
        tasks = [f"worker-{slot}" for slot in slots]
        if plan.get("finalizer_required"):
            tasks.append("finalizer")
        route = relay.get("worker_route") or "native-sol"
    legacy_results = (relay.get("launch_contract") or {}).get("legacy_results", [])
    if legacy_results:
        from hashlib import sha256
        by_task = {binding["task"]: binding for binding in relay.get("task_bindings", [])}
        if (not isinstance(legacy_results, list) or any(
            not isinstance(row, dict) or set(row) != {"task", "result_sha256"}
            or not isinstance(row["task"], str) or not isinstance(row["result_sha256"], str)
            for row in legacy_results
        ) or len({row["task"] for row in legacy_results}) != len(legacy_results)):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: legacy result bindings changed")
        for row in legacy_results:
            if not isinstance(row, dict) or set(row) != {"task", "result_sha256"} or row["task"] not in by_task:
                raise ValueError("E_NATIVE_LAUNCH_INVALID: legacy result bindings changed")
            result = (work_dir / by_task[row["task"]]["result"]).resolve()
            if not result.is_relative_to(work_dir.resolve()) or not result.is_file() or sha256(result.read_bytes()).hexdigest() != row["result_sha256"]:
                raise ValueError("E_NATIVE_LAUNCH_INVALID: preserved legacy result changed")
        tasks = [task for task in tasks if task not in {row["task"] for row in legacy_results}]
    contract = launch_contract(work_dir, route, tasks)
    _preserve_legacy_launch_fields(contract, relay.get("launch_contract"))
    if contract is not None and "message_isolation" in contract:
        marker = "PARR0T_OMP_RELAY=" + relay_path.resolve().relative_to(work_dir.resolve()).as_posix()
        contract.update(relay_prompt_line=marker, worker_prompt_line=marker)
        previous = relay.get("launch_contract")
        if "worker_prompt" in contract and (previous is None or "worker_dispatches" in previous):
            if (relay.get("schema") == "parr0t.native-wave-relay.v1" and previous
                    and previous.get("worker_dispatch_revision") == _WAVE_WORKER_DISPATCH_REVISION):
                contract["worker_dispatch_revision"] = _WAVE_WORKER_DISPATCH_REVISION
            contract["worker_dispatches"] = _relay_worker_dispatches(work_dir, relay_path, relay, contract)
    if legacy_results and contract is not None:
        contract["legacy_results"] = legacy_results
    return contract


def _load_launch_evidence(work_dir: Path, relay_path: Path) -> tuple[dict, dict, dict]:
    require_control_plane_ready(work_dir)
    return _read_launch_evidence(work_dir, relay_path)


def _read_launch_evidence(work_dir: Path, relay_path: Path) -> tuple[dict, dict, dict]:
    relay_path = relay_path.resolve()
    if not relay_path.is_relative_to(work_dir.resolve() / ".game-l10n"):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: relay escaped control metadata")
    relay = json.loads(relay_path.read_text(encoding="utf-8"))
    contract = relay.get("launch_contract")
    if not isinstance(contract, dict):
        runtime = native_runtime(work_dir)
        if runtime and runtime["host"] == "omp" and runtime.get("transport", "collaboration") == "collaboration":
            raise ValueError(ISOLATION_ISSUE)
        raise ValueError("E_NATIVE_LAUNCH_INVALID: legacy relay has no launch contract")
    tasks = contract.get("tasks")
    if (
        not isinstance(contract.get("host"), str) or not contract["host"]
        or not exact_native_model(contract.get("model"))
        or not isinstance(tasks, list) or not all(isinstance(task, str) for task in tasks)
        or len(set(tasks)) != len(tasks)
    ):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: recorded launch contract changed")
    path = _ledger_path(work_dir, relay_path)
    ledger = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {
        "schema": LAUNCH_SCHEMA, "relay_fingerprint": stable_hash(relay),
        "capability": "unknown", "workers": {}, "issue_code": "",
    }
    if (
        not isinstance(ledger, dict) or ledger.get("schema") != LAUNCH_SCHEMA
        or ledger.get("relay_fingerprint") != stable_hash(relay)
        or ledger.get("capability") not in {"unknown", "available", "unavailable"}
        or not isinstance(ledger.get("workers"), dict)
        or set(ledger["workers"]) - set(contract["tasks"])
        or not all(
            isinstance(row, dict) and set(row) == {"worker_id", "model", "observed_model"}
            and isinstance(row["worker_id"], str) and bool(row["worker_id"])
            and isinstance(row["model"], str)
            and (row["observed_model"] is None or isinstance(row["observed_model"], str))
            for row in ledger["workers"].values()
        )
        or ledger.get("issue_code", "") not in RUNTIME_ISSUES | {""}
        or ledger.get("model_failure_code") not in (None, *MODEL_FAILURE_CODES)
    ):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: launcher evidence changed")
    return relay, contract, ledger


def _load(work_dir: Path, relay_path: Path) -> tuple[dict, dict, dict]:
    relay, contract, ledger = _load_launch_evidence(work_dir, relay_path)
    if str(relay.get("schema", "")).startswith("parr0t.data-plane-relay."):
        from .data_plane_task import _require_current_data_plane_relay

        _require_current_data_plane_relay(relay_path)
    if contract.get("host") == "omp" and contract.get("transport", "collaboration") == "collaboration":
        runtime = native_runtime(work_dir, required=True)
        isolation = runtime_isolation(work_dir, runtime)
        if isolation is None or contract.get("message_isolation") != isolation:
            raise ValueError(ISOLATION_ISSUE)
    expected = _contract_for_relay(work_dir, relay, relay_path)
    if isinstance(expected, dict):
        # Unrelated routes do not change this launch's locked execution identity.
        expected["runtime_fingerprint"] = contract.get("runtime_fingerprint")
        if (relay.get("schema") == "parr0t.native-wave-relay.v1" or ledger["workers"]) and "host_policy_fingerprint" in contract:
            # A policy observation cannot rebind started work or strand its finalizer.
            # Preserve provenance; the live host still authorizes every new admission.
            expected["host_policy_fingerprint"] = contract["host_policy_fingerprint"]
    if contract != expected:
        raise ValueError("E_NATIVE_LAUNCH_INVALID: runtime binding changed")
    if "command_argv" in relay and relay["command_argv"] != _relay_command_argv(work_dir, relay_path, relay):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: lifecycle commands changed")
    return relay, contract, ledger


def record_native_launch(
    work_dir: Path, relay_path: Path, *, event: str, task: str | None = None,
    worker_id: str | None = None, model: str | None = None, observed_model: str | None = None,
    failure_code: str | None = None,
) -> dict[str, Any]:
    require_control_plane_ready(work_dir)
    require_control_plane_entry(work_dir)
    with exclusive_file_lock(work_dir / ".game-l10n/native/launch.lock", issue_code="E_NATIVE_LAUNCH_BUSY", blocking=True):
        return _record_native_launch(
            work_dir, relay_path, event=event, task=task, worker_id=worker_id,
            model=model, observed_model=observed_model, failure_code=failure_code,
        )


def _record_native_launch(
    work_dir: Path, relay_path: Path, *, event: str, task: str | None = None,
    worker_id: str | None = None, model: str | None = None, observed_model: str | None = None,
    failure_code: str | None = None,
) -> dict[str, Any]:
    relay, contract, ledger = _load(work_dir, relay_path)
    if relay.get("schema") == "parr0t.native-wave-relay.v1":
        _require_native_wave_open(work_dir, relay.get("plan_fingerprint"), relay["wave"])
    if failure_code is not None and (event != "model-unavailable" or failure_code not in MODEL_FAILURE_CODES):
        raise ValueError("E_NATIVE_LAUNCH_INVALID: failure evidence is only for an observed model dispatch failure")
    if event in {"capability-available", "capability-unavailable", "model-unavailable"}:
        if any(item is not None for item in (task, worker_id, model, observed_model)):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: preflight takes no worker fields")
        if event == "model-unavailable" and "model_authorization" in contract and failure_code is None:
            raise ValueError("E_NATIVE_MODEL_FAILURE_EVIDENCE_REQUIRED: an observed host result is required")
        if event == "model-unavailable":
            if contract["tasks"] and len(ledger["workers"]) == len(contract["tasks"]):
                raise ValueError("E_NATIVE_LAUNCH_INVALID: no remaining slot for a model dispatch failure")
            ledger["model_failure_code"] = failure_code
        else:
            ledger.pop("model_failure_code", None)
        ledger["capability"] = "available" if event == "capability-available" else "unavailable"
        ledger["issue_code"] = {
            "capability-available": "", "capability-unavailable": "E_NATIVE_DISPATCH_UNAVAILABLE",
            "model-unavailable": "E_NATIVE_WORKER_MODEL_UNAVAILABLE",
        }[event]
    elif event == "worker-started":
        if task not in contract["tasks"] or not (
            isinstance(worker_id, str) and re.fullmatch(r"[A-Za-z0-9/][A-Za-z0-9._:/\-]{0,255}", worker_id)
        ):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: exact task and worker identity required")
        if contract["host"] == "omp" and contract.get("worker_dispatches"):
            _require_recovered_omp_slot_owner(work_dir, relay_path, task, worker_id)
        prior = ledger["workers"].get(task)
        if prior is not None and (prior["worker_id"] != worker_id or prior["model"] != model):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: worker already started; do not replay it")
        if any(item.get("worker_id") == worker_id for key, item in ledger["workers"].items() if key != task):
            raise ValueError("E_NATIVE_LAUNCH_INVALID: worker must be fresh for each task")
        if model != contract["model"] or (observed_model is not None and observed_model != model):
            ledger["issue_code"] = "E_NATIVE_WORKER_MODEL_MISMATCH"
            # Quarantine a racing wrong-model result before another launch can
            # be recorded. Preserve its bytes; never relabel it as the new model.
            for binding in relay.get("task_bindings", []):
                if binding["task"] == task:
                    result = (work_dir / binding["result"]).resolve()
                    if not result.is_relative_to(work_dir.resolve()):
                        raise ValueError("E_NATIVE_LAUNCH_INVALID: result escaped workspace")
                    if result.is_file():
                        from hashlib import sha256
                        rejected = result.with_name(result.name + ".model-rejected-" + sha256(result.read_bytes()).hexdigest())
                        result.replace(rejected)
        else:
            worker = {"worker_id": worker_id, "model": model, "observed_model": observed_model}
            if prior:
                # Polling can add host evidence; it cannot replace a worker or
                # erase a previously observed exact model.
                worker["observed_model"] = prior["observed_model"] or observed_model
            ledger["workers"][task] = worker
    else:
        raise ValueError("E_NATIVE_LAUNCH_INVALID: unsupported event")
    _write(_ledger_path(work_dir, relay_path), ledger)
    summary = native_launch_summary(work_dir, relay_path)
    if event == "capability-available" and not summary["issue_codes"] and summary["unstarted_tasks"]:
        summary = {**summary, "launch_state": "awaiting_worker_start"}
        task_input = _omp_wave_task_input(relay, contract, summary["unstarted_tasks"])
        if task_input is not None:
            summary["omp_task_input"] = task_input
    return summary


def _omp_wave_task_input(relay: dict, contract: dict, unstarted: list[str]) -> dict | None:
    dispatches = contract.get("worker_dispatches")
    if (
        relay.get("schema") != "parr0t.native-wave-relay.v1"
        or contract["host"] != "omp" or contract.get("transport", "collaboration") != "collaboration"
        or not dispatches or not unstarted
    ):
        return None
    return {
        "i": "Dispatching Core-bound native workers",
        "context": "Execute only the exact Core-bound native wave tasks.",
        "tasks": [
            {"task": f"PARR0T_OMP_TASK={key}", "model": dispatches[key]["model"],
             "solutionSpace": "Exact bound task only."}
            for key in unstarted
        ],
    }


def _omp_wave_first_call(work_dir: Path, relay_path: Path) -> tuple[dict, list[str]] | None:
    """Prepare the first task call without claiming capability or admission."""
    relay, contract, ledger = _load(work_dir, relay_path)
    summary = _summarize_native_launch(work_dir, relay_path, contract, ledger)
    if set(summary["issue_codes"]) - {"E_NATIVE_RELAY_PREFLIGHT_REQUIRED", "E_NATIVE_WORKER_NOT_STARTED"}:
        return None
    task_input = _omp_wave_task_input(relay, contract, summary["unstarted_tasks"])
    if task_input is None:
        return None
    return task_input, _relay_command_argv(work_dir, relay_path, relay)["seal"]


def native_launch_summary(work_dir: Path, relay_path: Path) -> dict[str, Any]:
    try:
        _, contract, ledger = _load(work_dir, relay_path)
    except ValueError as error:
        if str(error) != ISOLATION_ISSUE:
            raise
        # Inspection and categorical sealing remain possible, but old/stale
        # evidence never certifies a launch or permits a result import.
        relay = json.loads(relay_path.read_text(encoding="utf-8"))
        contract = relay.get("launch_contract") or {}
        tasks = contract.get("tasks", [binding["task"] for binding in relay.get("task_bindings", [])])
        return {
            "expected_workers": len(tasks), "started_workers": 0,
            "launch_observed": None,
            "unstarted_tasks": tasks, "issue_codes": [ISOLATION_ISSUE],
            "model": contract.get("model"), "host": contract.get("host"),
            "legacy_unverified_results": len(contract.get("legacy_results", [])),
            "observed_model_workers": 0, "model_evidence": "message_isolation_unverified",
        }
    return _summarize_native_launch(work_dir, relay_path, contract, ledger)


def native_launch_evidence(work_dir: Path, relay_path: Path) -> dict[str, Any]:
    """Read checkpoint observations; analysis never certifies dispatch readiness."""
    from .framework_session import framework_session_state

    reader = (_read_launch_evidence if framework_session_state(work_dir)["mode"] == "analysis"
              else _load_launch_evidence)
    _, contract, ledger = reader(work_dir, relay_path)
    summary = _summarize_native_launch(work_dir, relay_path, contract, ledger)
    if contract.get("host") == "omp" and contract.get("transport", "collaboration") == "collaboration":
        try:
            isolation = runtime_isolation(work_dir, native_runtime(work_dir, required=True))
        except ValueError as error:
            if str(error) != ISOLATION_ISSUE:
                raise
            isolation = None
        if isolation is None or contract.get("message_isolation") != isolation:
            summary["issue_codes"] = [ISOLATION_ISSUE]
    return summary


def _summarize_native_launch(
    work_dir: Path, relay_path: Path, contract: dict, ledger: dict,
) -> dict[str, Any]:
    launch_observed = ledger["capability"] != "unknown" or bool(ledger["workers"])
    if not launch_observed and contract.get("host") == "omp":
        relay_digest = sha256(relay_path.read_bytes()).hexdigest()
        for task in contract["tasks"]:
            key = sha256(f"{relay_digest}\0{task}".encode()).hexdigest()
            admission = work_dir / ".game-l10n/native/omp-launch-admissions" / f"{key}.json"
            if not admission.exists():
                continue
            try:
                record = json.loads(admission.read_text(encoding="utf-8"))
                if (record.get("schema") != "parr0t.omp-native-admission.v1"
                        or record.get("relay_sha256") != relay_digest or record.get("task") != task
                        or record.get("state") not in {"reserved", "started", "ending", "ended", "failed"}):
                    raise ValueError()
            except (OSError, ValueError, TypeError, AttributeError):
                raise ValueError("E_NATIVE_LAUNCH_INVALID: host admission changed") from None
            launch_observed = True
    workers = ledger["workers"]
    valid = [task for task, row in workers.items() if (
        isinstance(row, dict) and row.get("worker_id") and row.get("model") == contract["model"]
        and row.get("observed_model") in {None, contract["model"]}
    )]
    issue = ledger["issue_code"]
    if issue in RETIRED_PROGRESS_BLOCKERS:
        issue = ""
    return {
        "expected_workers": len(contract["tasks"]), "started_workers": len(valid),
        "launch_observed": launch_observed,
        "unstarted_tasks": [task for task in contract["tasks"] if task not in valid],
        "issue_codes": [issue] if issue else [],
        "model_authorization": contract.get("model_authorization"),
        "model_failure_code": ledger.get("model_failure_code"),
        "model": contract["model"], "host": contract["host"],
        "legacy_unverified_results": len(contract.get("legacy_results", [])),
        "observed_model_workers": sum(workers[task].get("observed_model") is not None for task in valid),
        "model_evidence": (
            "legacy_results_unverified_recorded_workers_separate"
            if contract.get("legacy_results")
            else "host_metadata_when_present_otherwise_explicit_spawn_arguments"
        ),
    }
