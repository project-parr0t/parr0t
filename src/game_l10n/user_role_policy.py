"""User-only, workspace-external locked role bindings and denied model prefixes."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Iterable

from .errors import ConfigurationError
from .model_policy import NATIVE_ROLE_ROUTES, exact_native_model

USER_ROLE_POLICY_SCHEMA = "parr0t.user-role-policy.v1"
_USER_CONTROLS_ROOT: Path | None = None
_STORE_LOCK = threading.Lock()


def _controls_root() -> Path:
    if _USER_CONTROLS_ROOT is not None:
        return _USER_CONTROLS_ROOT
    return Path.home() / ".parr0t" / "user-controls"


def user_role_policy_path(work_dir: Path) -> Path:
    """Return workspace-external store path for user-locked role policies."""
    resolved = str(work_dir.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]
    return _controls_root() / f"{digest}.role-policy.json"


def is_subagent_model(model: str) -> bool:
    """Return True when a bound model targets an Antigravity subagent."""
    return isinstance(model, str) and model.startswith("antigravity/")


def is_model_denied(model: str, denied_prefixes: Iterable[str]) -> bool:
    """Return True if model or its stripped opencodex selector matches a denied prefix."""
    if not isinstance(model, str) or not model:
        return False
    candidates = [model.casefold()]
    if model.startswith("opencodex/"):
        candidates.append(model[len("opencodex/"):].casefold())
    for raw_prefix in denied_prefixes or ():
        if not isinstance(raw_prefix, str):
            continue
        prefix = raw_prefix.strip().casefold()
        if not prefix:
            continue
        if any(item.startswith(prefix) for item in candidates):
            return True
    return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        for attempt in range(8):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _empty_policy() -> dict[str, Any]:
    return {
        "schema": USER_ROLE_POLICY_SCHEMA,
        "locked_roles": {},
        "locked_routes": {},
        "denied_model_prefixes": [],
    }


def read_user_role_policy(work_dir: Path) -> dict[str, Any]:
    """Read strictly validated user-only role locks and denied model prefixes."""
    path = user_role_policy_path(work_dir)
    with _STORE_LOCK:
        if not path.is_file():
            return _empty_policy()
        try:
            payload = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            return _empty_policy()
    if not isinstance(payload, dict) or payload.get("schema") != USER_ROLE_POLICY_SCHEMA:
        return _empty_policy()

    locked_roles: dict[str, str] = {}
    raw_roles = payload.get("locked_roles")
    if isinstance(raw_roles, dict):
        for role, model in sorted(raw_roles.items()):
            if role in NATIVE_ROLE_ROUTES and exact_native_model(model):
                locked_roles[role] = model

    denied: list[str] = []
    seen_denied: set[str] = set()
    raw_denied = payload.get("denied_model_prefixes")
    if isinstance(raw_denied, list):
        for item in raw_denied:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            if not cleaned or cleaned.casefold() in seen_denied:
                continue
            seen_denied.add(cleaned.casefold())
            denied.append(cleaned)

    locked_routes = {NATIVE_ROLE_ROUTES[role]: model for role, model in locked_roles.items()}
    return {
        "schema": USER_ROLE_POLICY_SCHEMA,
        "locked_roles": locked_roles,
        "locked_routes": locked_routes,
        "denied_model_prefixes": denied,
    }


def save_user_role_policy(
    work_dir: Path,
    *,
    locked_roles: dict[str, str] | None = None,
    denied_model_prefixes: list[str] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Persist validated user-only role locks and denied prefixes outside the workspace."""
    path = user_role_policy_path(work_dir)
    existing = _empty_policy() if replace else read_user_role_policy(work_dir)
    merged_roles = dict(existing["locked_roles"])
    merged_denied = list(existing["denied_model_prefixes"])

    if locked_roles is not None:
        if not isinstance(locked_roles, dict):
            raise ValueError("E_USER_ROLE_POLICY_INVALID: locked_roles must be a mapping")
        for role, model in locked_roles.items():
            if role not in NATIVE_ROLE_ROUTES or not exact_native_model(model):
                raise ValueError("E_USER_ROLE_POLICY_INVALID: invalid role or model selector")
            merged_roles[role] = model

    if denied_model_prefixes is not None:
        if not isinstance(denied_model_prefixes, (list, tuple)):
            raise ValueError("E_USER_ROLE_POLICY_INVALID: denied_model_prefixes must be a sequence")
        seen = {item.casefold() for item in merged_denied}
        for item in denied_model_prefixes:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("E_USER_ROLE_POLICY_INVALID: denied prefix must be a non-empty string")
            cleaned = item.strip()
            if cleaned.casefold() not in seen:
                seen.add(cleaned.casefold())
                merged_denied.append(cleaned)

    for model in merged_roles.values():
        if is_model_denied(model, merged_denied):
            raise ValueError("E_USER_ROLE_POLICY_CONFLICT: locked role model matches denied prefix")

    payload = {
        "schema": USER_ROLE_POLICY_SCHEMA,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "locked_roles": dict(sorted(merged_roles.items())),
        "denied_model_prefixes": sorted(merged_denied, key=str.casefold),
    }
    with _STORE_LOCK:
        _atomic_write_json(path, payload)
    return read_user_role_policy(work_dir)


def validate_role_policy_assignment(
    work_dir: Path,
    *,
    role_models: dict[str, str] | None = None,
    route_models: dict[str, str] | None = None,
) -> None:
    """Reject any role or route assignment violating user-locked SDK policy."""
    policy = read_user_role_policy(work_dir)
    locked_roles = policy["locked_roles"]
    locked_routes = policy["locked_routes"]
    denied = policy["denied_model_prefixes"]
    if not locked_roles and not denied:
        return

    for role, model in (role_models or {}).items():
        if is_model_denied(model, denied):
            raise ConfigurationError(
                "E_USER_ROLE_POLICY_MODEL_DENIED: model is denied by user-locked SDK policy"
            )
        if role in locked_roles and locked_roles[role] != model:
            raise ConfigurationError(
                "E_USER_ROLE_POLICY_LOCKED: role model is locked by user-only SDK policy"
            )

    for route, model in (route_models or {}).items():
        if is_model_denied(model, denied):
            raise ConfigurationError(
                "E_USER_ROLE_POLICY_MODEL_DENIED: model is denied by user-locked SDK policy"
            )
        if route in locked_routes and locked_routes[route] != model:
            raise ConfigurationError(
                "E_USER_ROLE_POLICY_LOCKED: route model is locked by user-only SDK policy"
            )


def enforce_runtime_against_user_role_policy(work_dir: Path, route: str, model: str) -> None:
    """Enforce user-locked SDK policy for a single runtime route and bound model."""
    validate_role_policy_assignment(work_dir, route_models={route: model})
