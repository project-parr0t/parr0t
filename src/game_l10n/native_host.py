"""Opt-in native host API transport. No model response crosses the CLI boundary."""
from __future__ import annotations

import json
import http.client
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .store import stable_hash

PROFILE_SCHEMA = "parr0t.native-host-profile.v1"
HOST_PROTOCOL = "parr0t.native-host-api.v1"
NEON_OPENCODEX_PROTOCOL = "parr0t.neon-opencodex-proxy.v1"
SUPPORTED_HOST_PROTOCOLS = (HOST_PROTOCOL, NEON_OPENCODEX_PROTOCOL)
PROBE_SCHEMA = "parr0t.native-host-probe.v1"
HOST_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
MODEL_SNAPSHOT_PATH = ".game-l10n/native/host-models.json"
MODEL_SNAPSHOT_SCHEMA = "parr0t.native-host-models.v1"


def host_model_snapshot(work_dir: Path) -> dict | None:
    """Read public host identities only; availability never grants authorization."""
    from .model_policy import exact_native_model
    path = work_dir / MODEL_SNAPSHOT_PATH
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(value, dict)
            or set(value) - {"schema", "host", "session_id", "process_id", "models", "current_model"}
            or value["schema"] != MODEL_SNAPSHOT_SCHEMA or value["host"] != "omp"
            or not isinstance(value["session_id"], str) or not value["session_id"].strip()
            or type(value["process_id"]) is not int or value["process_id"] < 1
            or not isinstance(value["models"], list)
            or any(
                not isinstance(row, dict) or set(row) != {"provider", "id", "selector"}
                or not exact_native_model(row["provider"]) or "/" in row["provider"]
                or not isinstance(row["id"], str) or not row["id"]
                or row["selector"] != row["provider"] + "/" + row["id"]
                for row in value["models"]
            )
            or ("current_model" in value and not exact_native_model(value["current_model"]))
        ):
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("E_NATIVE_HOST_MODELS_INVALID") from None
    # OMP publishes its entire registry, including non-concrete aliases.
    # An unrelated alias must not invalidate exact selectable entries.
    value["models"] = [row for row in value["models"] if exact_native_model(row["id"])]
    return value


def resolve_native_model(work_dir: Path, host: str, model: str) -> str:
    """Resolve bare OMP IDs by one exact catalog match, never by provider guessing."""
    from .model_policy import exact_native_model
    if not exact_native_model(model):
        raise ValueError("E_NATIVE_RUNTIME_INVALID: exact model selector required")
    if host != "omp":
        return model
    try:
        snapshot = host_model_snapshot(work_dir)
    except ValueError:
        if "/" in model:
            return model
        raise
    rows = snapshot["models"] if snapshot else []
    if any(row["selector"] == model for row in rows):
        return model
    matches = {row["selector"] for row in rows if row["id"] == model}
    if not matches:
        # Host qualifiers decorate an exact identity; they are not a provider prefix hint.
        identity = model.split("@", 1)[0]
        if "@" not in model and ":" in identity:
            identity = identity.rsplit(":", 1)[0]
        suffix = model[len(identity):]
        if suffix:
            matches = {row["selector"] + suffix for row in rows if row["id"] == identity}
    if len(matches) > 1:
        raise ValueError("E_NATIVE_MODEL_AMBIGUOUS: select the exact provider-qualified model")
    if matches:
        return matches.pop()
    if "/" in model:
        return model  # Explicit qualified choices do not require catalog membership.
    raise ValueError("E_NATIVE_MODEL_METADATA_REQUIRED: no exact host model identity match")


def match_omp_model(
    work_dir: Path, requested: str = "", *, provider: str | None, eligible: list[str],
    default_role: str | None = None,
) -> dict:
    """Match exact requests or evidenced role-family versions within observed host grants."""
    from difflib import SequenceMatcher
    from .model_policy import NATIVE_ROLE_FAMILIES, exact_native_model, native_role_models

    requested = requested.strip()
    if default_role is not None:
        if requested or default_role not in NATIVE_ROLE_FAMILIES:
            raise ValueError("E_NATIVE_MODEL_MATCH_INVALID")
        requested = NATIVE_ROLE_FAMILIES[default_role]
        config_path = work_dir / "game-l10n.json"
        if config_path.is_file():
            explicit = native_role_models(json.loads(config_path.read_text(encoding="utf-8"))).get(default_role)
            if explicit is not None:
                requested, default_role = explicit, None
    if (not requested or any(ord(char) < 32 for char in requested)
            or (provider is not None and (not exact_native_model(provider) or "/" in provider))
            or not all(exact_native_model(model) and "/" in model for model in eligible)):
        raise ValueError("E_NATIVE_MODEL_MATCH_INVALID")
    snapshot = host_model_snapshot(work_dir)
    # Use only exact selectors observed in effective policy. A catalog entry
    # alone is not a grant, and an unlisted effort suffix is not a match.
    allowed = set(eligible)
    rows = {
        (model, row["id"] + model[len(row["selector"]):])
        for row in (snapshot or {}).get("models", [])
        if provider is None or row["provider"] == provider
        for model in allowed
        if model == row["selector"] or model.startswith((row["selector"] + ":", row["selector"] + "@"))
    }
    if default_role is not None:
        versions: dict[tuple[int, ...], set[str]] = {}
        for selector, identity in rows:
            match = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-" + requested + r"(?:[:@].+)?", identity)
            if match is None:
                continue
            version = [int(part) for part in match[1].split(".")]
            while len(version) > 1 and version[-1] == 0:
                version.pop()
            versions.setdefault(tuple(version), set()).add(selector)
        candidates = sorted(versions[max(versions)]) if versions else []
        return {
            "status": "exact" if len(candidates) == 1 else "confirmation_required" if candidates else "pending",
            "model": candidates[0] if len(candidates) == 1 else None,
            "candidates": candidates if len(candidates) != 1 else [],
            "default_role": default_role, "family": requested,
        }
    if any(selector == requested for selector, _ in rows):
        return {"status": "exact", "model": requested, "candidates": []}
    exact = sorted({selector for selector, identity in rows if identity == requested})
    if len(exact) == 1:
        return {"status": "exact", "model": exact[0], "candidates": []}
    if exact:
        return {"status": "confirmation_required", "model": None, "candidates": exact}

    def normalize(value: str) -> str:
        return re.sub(r"[\W_]+", "", value.casefold())

    request_key = normalize(requested)
    if not request_key:
        raise ValueError("E_NATIVE_MODEL_MATCH_INVALID")

    requested_base = requested.split("@", 1)[0].rsplit(":", 1)[0]

    def similarity(row: tuple[str, str]) -> float:
        selector, identity = row
        names = {normalize(value) for value in (selector, identity, identity.rsplit("/", 1)[-1])}
        if requested_base in {selector, identity}:
            return 1.0  # Same identity without the ungranted effort/upstream qualifier.
        return 0.99 * max(SequenceMatcher(None, request_key, value, autojunk=False).ratio() for value in names)

    candidates = list(dict.fromkeys(selector for selector, _ in sorted(
        rows, key=lambda row: (-similarity(row), row[0])
    )))[:3]
    return {"status": "confirmation_required" if candidates else "pending",
            "model": None, "candidates": candidates}


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    try:
        for attempt in range(20):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if attempt >= 19:
                    raise
                time.sleep(0.025)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _profile_path(work_dir: Path, host: str) -> Path:
    if not isinstance(host, str) or not HOST_ID.fullmatch(host):
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID")
    return work_dir / ".game-l10n/native/hosts" / (host + ".json")


def _validate_endpoint(endpoint: str, api_key_env: str | None) -> None:
    if not isinstance(endpoint, str) or (api_key_env is not None and not isinstance(api_key_env, str)):
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID")
    try:
        parts = urllib.parse.urlsplit(endpoint)
        _ = parts.port
    except ValueError:
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID") from None
    if (parts.scheme not in {"http", "https"} or not parts.netloc
            or not parts.hostname or any(c.isspace() for c in endpoint)
            or parts.username or parts.password or parts.query or parts.fragment
            or (api_key_env is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", api_key_env))):
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID")
    if api_key_env and parts.scheme != "https" and parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("E_NATIVE_HOST_CREDENTIAL_TRANSPORT_INVALID")


def configure_native_host(work_dir: Path, host: str, endpoint: str,
                          api_key_env: str | None = None, *,
                          protocol: str = HOST_PROTOCOL,
                          max_workers: int | None = None) -> dict:
    if protocol not in SUPPORTED_HOST_PROTOCOLS:
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID")
    if max_workers is not None and (type(max_workers) is not int or max_workers < 1):
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID")
    _validate_endpoint(endpoint, api_key_env)
    payload = {"schema": PROFILE_SCHEMA, "host": host, "endpoint": endpoint.rstrip("/"),
               "api_key_env": api_key_env, "protocol": protocol}
    if max_workers is not None:
        payload["max_workers"] = max_workers
    value = {**payload, "fingerprint": stable_hash(payload)}
    path = _profile_path(work_dir, host)
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != value:
        raise ValueError("E_NATIVE_HOST_PROFILE_IMMUTABLE: use another host id")
    _write(path, value)
    return {"host": host, "profile": path.relative_to(work_dir).as_posix(),
            "protocol": protocol, "fingerprint": value["fingerprint"], "ready": False}


def native_host_profile(work_dir: Path, host: str) -> dict:
    try:
        value = json.loads(_profile_path(work_dir, host).read_text(encoding="utf-8"))
        unsigned = {key: item for key, item in value.items() if key != "fingerprint"}
        expected_keys = {"schema", "host", "endpoint", "api_key_env", "protocol", "fingerprint"}
        if "max_workers" in value:
            if type(value["max_workers"]) is not int or value["max_workers"] < 1:
                raise ValueError()
            expected_keys.add("max_workers")
        if (set(value) != expected_keys
                or value["schema"] != PROFILE_SCHEMA or value["host"] != host
                or value["protocol"] not in SUPPORTED_HOST_PROTOCOLS
                or value["fingerprint"] != stable_hash(unsigned)):
            raise ValueError()
        _validate_endpoint(value["endpoint"], value["api_key_env"])
        return value
    except (OSError, ValueError, TypeError, AttributeError):
        raise ValueError("E_NATIVE_HOST_PROFILE_INVALID") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NativeHostClient:
    def __init__(self, profile: dict, *, work_dir: Path | None = None):
        self.profile = profile
        self.work_dir = work_dir
        self._local_host = None
        if profile.get("protocol") == NEON_OPENCODEX_PROTOCOL:
            if work_dir is None:
                raise ValueError("E_NATIVE_HOST_PROFILE_INVALID")
            from .neon_host import OpenCodexNativeHost

            self._local_host = OpenCodexNativeHost(work_dir, profile)

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        if self._local_host is not None:
            if method == "GET" and path == "/capabilities":
                return self._local_host.capabilities()
            if method == "GET" and path.startswith("/waves/by-request/"):
                return self._local_host.get_wave(path.rsplit("/", 1)[-1])
            raise ValueError("E_NATIVE_HOST_REPLY_INVALID")
        headers = {"Content-Type": "application/json"}
        variable = self.profile["api_key_env"]
        if variable:
            key = os.environ.get(variable)
            if not key:
                raise ValueError("E_NATIVE_HOST_CREDENTIAL_REQUIRED")
            headers["Authorization"] = "Bearer " + key
        request = urllib.request.Request(self.profile["endpoint"] + path,
                  data=json.dumps(payload).encode("utf-8") if payload is not None else None,
                  headers=headers, method=method)
        try:
            # No implicit generation deadline. Do not log bodies, credentials,
            # host exception prose, or raw worker responses to the parent.
            with urllib.request.build_opener(_NoRedirect()).open(request, timeout=None) as response:
                value = json.load(response)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            raise ValueError("E_NATIVE_HOST_TRANSPORT_ERROR") from None

    def capabilities(self) -> dict:
        value = self.request("GET", "/capabilities")
        required = ("independent_workers", "broker_only_delivery", "fresh_history",
                    "explicit_models", "atomic_wave_start", "idempotent_requests", "shared_workspace")
        if (value.get("protocol") != HOST_PROTOCOL or value.get("host") != self.profile["host"]
                or value.get("worker_runtime") != "native_agent_api"
                or any(value.get(key) is not True for key in required)
                or type(value.get("max_workers")) is not int or value["max_workers"] < 1
                or not isinstance(value.get("models"), list)
                or not all(isinstance(model, str) for model in value["models"])):
            raise ValueError("E_NATIVE_HOST_CAPABILITY_UNSUPPORTED")
        return {key: value[key] for key in ("max_workers", "models")}

    def wave(self, request_id: str, payload: dict, *, reconcile: bool) -> dict:
        if not OPAQUE_ID.fullmatch(request_id):
            raise ValueError("E_NATIVE_HOST_REPLY_INVALID")
        if self._local_host is not None:
            return self._local_host.wave(request_id, payload, reconcile=reconcile)
        if reconcile:
            value = self.request("GET", "/waves/by-request/" + request_id)
            if value.get("request_id") != request_id:
                raise ValueError("E_NATIVE_HOST_REPLY_INVALID")
            if value.get("status") != "not_found":
                return value
            if value.get("retry_safe") is not True:
                raise ValueError("E_NATIVE_HOST_LAUNCH_UNCERTAIN")
        return self.request("POST", "/waves", payload)


def probe_path(work_dir: Path, host: str, route: str) -> Path:
    if not re.fullmatch(r"native-[a-z0-9][a-z0-9._-]*", route):
        raise ValueError("E_NATIVE_HOST_PROBE_INVALID")
    return _profile_path(work_dir, host).with_name(host + "-" + route + "-probe.json")


def verified_host_probe(work_dir: Path, runtime: dict, route: str) -> dict:
    from .user_role_policy import enforce_runtime_against_user_role_policy, is_subagent_model

    model = runtime["models"][route]
    enforce_runtime_against_user_role_policy(work_dir, route, model)
    if is_subagent_model(model):
        return {
            "schema": PROBE_SCHEMA,
            "host": runtime["host"],
            "route": route,
            "model": model,
            "max_workers": 4,
            "ready": True,
            "execution_mode": "antigravity_subagent",
        }
    profile = native_host_profile(work_dir, runtime["host"])
    try:
        value = json.loads(probe_path(work_dir, runtime["host"], route).read_text(encoding="utf-8"))
        unsigned = {key: item for key, item in value.items() if key != "fingerprint"}
        if (value.get("schema") != PROBE_SCHEMA or value.get("ready") is not True
                or value.get("fingerprint") != stable_hash(unsigned)
                or value.get("profile_fingerprint") != profile["fingerprint"]
                or value.get("model") != runtime["models"][route]
                or value.get("route") != route
                or value.get("control_generation") != runtime["control_generation"]
                or type(value.get("max_workers")) is not int or value["max_workers"] < 1):
            raise ValueError()
        return value
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("E_NATIVE_HOST_PROBE_REQUIRED: run probe-native-host --live for the selected route") from None
