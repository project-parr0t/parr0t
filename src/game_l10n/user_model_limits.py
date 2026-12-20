"""User-only, workspace-external per-model concurrency ceilings."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any


USER_MODEL_LIMITS_SCHEMA = "parr0t.user-model-limits.v1"
USER_MODEL_LIMIT_MIN = 1
USER_MODEL_LIMIT_MAX = 256
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,160}$")
_USER_CONTROLS_ROOT: Path | None = None
_STORE_LOCK = threading.Lock()


def _controls_root() -> Path:
    if _USER_CONTROLS_ROOT is not None:
        return _USER_CONTROLS_ROOT
    return Path.home() / ".parr0t" / "user-controls"


def user_model_limits_path(work_dir: Path) -> Path:
    resolved = str(work_dir.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]
    return _controls_root() / f"{digest}.json"


def _valid_limit(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not (USER_MODEL_LIMIT_MIN <= value <= USER_MODEL_LIMIT_MAX):
        return None
    return int(value)


def _read_store(path: Path) -> dict[str, int]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema") != USER_MODEL_LIMITS_SCHEMA:
        return {}
    raw_limits = payload.get("limits")
    if not isinstance(raw_limits, dict):
        return {}
    cleaned: dict[str, int] = {}
    for model, raw_val in raw_limits.items():
        if not isinstance(model, str) or _SAFE_MODEL_RE.fullmatch(model) is None:
            continue
        limit = _valid_limit(raw_val)
        if limit is not None:
            cleaned[model] = limit
    return cleaned


def read_user_model_limits(work_dir: Path) -> dict[str, int]:
    """Read strictly validated per-model limits from outside the workspace."""
    path = user_model_limits_path(work_dir)
    with _STORE_LOCK:
        return _read_store(path)


def get_user_model_limit(work_dir: Path, model: str) -> int | None:
    """Return user-configured limit for an exact model ID, if any."""
    if not isinstance(model, str) or _SAFE_MODEL_RE.fullmatch(model) is None:
        return None
    return read_user_model_limits(work_dir).get(model)


def effective_model_limit(work_dir: Path, model: str, *, default: int) -> int:
    """Return active ceiling for a model: user override or positive fallback."""
    override = get_user_model_limit(work_dir, model)
    if override is not None:
        return override
    fallback = int(default) if not isinstance(default, bool) and isinstance(default, int) else 1
    return max(USER_MODEL_LIMIT_MIN, fallback)


def save_user_model_limits(
    work_dir: Path,
    updates: dict[str, int],
    *,
    allowed_models: set[str] | None = None,
) -> dict[str, Any]:
    """Persist validated user-only model limits outside the workspace."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("E_USER_MODEL_LIMITS_INVALID: non-empty updates required")
    normalized: dict[str, int] = {}
    for model, raw_val in updates.items():
        if not isinstance(model, str) or _SAFE_MODEL_RE.fullmatch(model) is None:
            raise ValueError("E_USER_MODEL_LIMITS_INVALID: invalid model identifier")
        if model.startswith("antigravity/"):
            raise ValueError("E_USER_MODEL_LIMITS_INVALID: model is not dynamically controllable")
        if allowed_models is not None and model not in allowed_models:
            raise ValueError("E_USER_MODEL_LIMITS_INVALID: model is not bound in runtime")
        limit = _valid_limit(raw_val)
        if limit is None:
            raise ValueError("E_USER_MODEL_LIMITS_INVALID: limit must be an int in 1..256")
        normalized[model] = limit

    path = user_model_limits_path(work_dir)
    with _STORE_LOCK:
        merged = _read_store(path)
        merged.update(normalized)
        payload = {
            "schema": USER_MODEL_LIMITS_SCHEMA,
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "limits": dict(sorted(merged.items())),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return payload


def _route_configured_limit(routing: dict[str, Any], routes: list[str], model: str, host_max: int) -> int:
    native_map = routing.get("native_model_max_workers")
    if isinstance(native_map, dict):
        raw_model_cap = native_map.get(model)
        if isinstance(raw_model_cap, int) and not isinstance(raw_model_cap, bool) and raw_model_cap > 0:
            return raw_model_cap

    candidates: list[int] = []
    for route in routes:
        if route == "native-luna":
            raw = routing.get("context_max_workers") or routing.get("max_workers")
        elif route == "native-triage":
            raw = routing.get("triage_max_workers") or routing.get("review_max_workers") or routing.get("max_workers")
        elif route in {
            "native-strong-review",
            "native-sol",
            "native-dialogue-sol",
            "native-rewrite",
            "native-rewrite-fallback",
        }:
            raw = routing.get("strong_max_workers") or routing.get("review_max_workers") or routing.get("max_workers")
        elif route == "native-logic":
            raw = routing.get("max_workers")
        else:
            raw = routing.get("max_workers")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            candidates.append(raw)

    if candidates:
        return max(candidates)
    return host_max if host_max > 0 else 1


def compute_model_limits_view(
    work_dir: Path,
    runtime_models: dict[str, str],
    active_workers: list[dict[str, Any]],
    *,
    host_max: int = 0,
) -> list[dict[str, Any]]:
    """Summarize active counts, configured caps, and user overrides per bound model."""
    root = work_dir.resolve()
    routing: dict[str, Any] = {}
    cfg_path = root / "game-l10n.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_bytes().decode("utf-8"))
            if isinstance(cfg, dict) and isinstance(cfg.get("routing"), dict):
                routing = cfg["routing"]
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            routing = {}

    routes_by_model: dict[str, list[str]] = {}
    for route, model in sorted((runtime_models or {}).items()):
        if not isinstance(route, str) or not isinstance(model, str):
            continue
        if _SAFE_MODEL_RE.fullmatch(model) is None:
            continue
        routes_by_model.setdefault(model, []).append(route)

    active_by_model: dict[str, int] = {}
    for row in active_workers or []:
        if not isinstance(row, dict):
            continue
        if row.get("status", "running") != "running":
            continue
        mdl = row.get("model")
        if isinstance(mdl, str):
            active_by_model[mdl] = active_by_model.get(mdl, 0) + 1

    user_limits = read_user_model_limits(root)
    rows: list[dict[str, Any]] = []
    for model in sorted(routes_by_model):
        routes = sorted(routes_by_model[model])
        configured = _route_configured_limit(routing, routes, model, host_max)
        user_limit = user_limits.get(model)
        effective = user_limit if user_limit is not None else configured
        rows.append(
            {
                "model": model,
                "routes": routes,
                "active_count": active_by_model.get(model, 0),
                "configured_limit": configured,
                "user_limit": user_limit,
                "effective_limit": effective,
                "min_limit": USER_MODEL_LIMIT_MIN,
                "max_limit": USER_MODEL_LIMIT_MAX,
                "dynamic_controllable": not model.startswith("antigravity/"),
            }
        )
    return rows
