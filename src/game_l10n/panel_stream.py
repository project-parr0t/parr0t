"""Panel-only in-memory sub-session streaming and automatic panel activity recording.

Live prompt/response streaming is held strictly in RAM inside the running dashboard
server process, gated behind panel-browser request verification and rolling single-use
nonces, and never written to disk, workspace artifacts, snapshots, or agent logs.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import threading
import time
from typing import Any
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from .store import exclusive_file_lock
from .user_model_limits import _controls_root as _limits_controls_root

PANEL_STREAM_SINK_SCHEMA = "parr0t.panel-stream-sink.v1"
PANEL_STREAM_RESPONSE_SCHEMA = "parr0t.panel-streams.v1"
PANEL_ACTIVITY_EVENT_SCHEMA = "parr0t.antigravity-activity-event.v1"
PANEL_ACTIVITY_RELATIVE = ".game-l10n/native/panel-activity.jsonl"
ACTIVE_WORKERS_SCHEMA = "parr0t.active-workers.v1"
ACTIVE_WORKERS_RELATIVE = ".game-l10n/native/active-workers.json"

MAX_STREAM_WORKERS = 48
MAX_PROMPT_SYSTEM_CHARS = 8192
MAX_PROMPT_USER_CHARS = 24576
MAX_REASONING_STREAM_CHARS = 16384
MAX_OUTPUT_STREAM_CHARS = 24576
MAX_PANEL_ACTIVITY_LINES = 2000

_CATEGORICAL_RE = re.compile(r"^[a-z0-9_.:-]{1,64}$")
_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,96}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,160}$")
_SCRIPT_UA_TOKENS = (
    "python",
    "urllib",
    "curl",
    "wget",
    "powershell",
    "pwsh",
    "httpx",
    "requests",
    "aiohttp",
    "node-fetch",
    "undici",
    "go-http-client",
    "java/",
    "ruby",
    "perl",
    "httpie",
    "postman",
    "insomnia",
)

# Optional test override matching user_model_limits._USER_CONTROLS_ROOT.
_USER_CONTROLS_ROOT: Path | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _controls_root() -> Path:
    if _USER_CONTROLS_ROOT is not None:
        return _USER_CONTROLS_ROOT
    return _limits_controls_root()


def workspace_control_digest(work_dir: Path) -> str:
    resolved = str(work_dir.resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]


def panel_stream_sink_path(work_dir: Path) -> Path:
    """Return external, workspace-outside sink descriptor path for panel streaming."""

    return _controls_root() / f"{workspace_control_digest(work_dir)}.stream-sink.json"


def _restrict_owner_only(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _valid_sink_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or port is None
        or port < 1
        or port > 65535
        or parsed.path != "/internal/stream-ingest"
        or parsed.query
        or parsed.fragment
    ):
        return None
    return url


def write_panel_stream_sink(
    work_dir: Path,
    *,
    ingest_url: str,
    ingest_token: str,
    pid: int | None = None,
    instance_id: str | None = None,
) -> Path:
    if _valid_sink_url(ingest_url) is None:
        raise ValueError("invalid_panel_stream_sink_url")
    path = panel_stream_sink_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": PANEL_STREAM_SINK_SCHEMA,
        "workspace_hash": workspace_control_digest(work_dir),
        "ingest_url": str(ingest_url),
        "ingest_token": str(ingest_token),
        "pid": int(pid if pid is not None else os.getpid()),
        "instance_id": str(instance_id or secrets.token_hex(12)),
        "updated_at_utc": _utc_now(),
    }
    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        _restrict_owner_only(tmp)
        os.replace(tmp, path)
        _restrict_owner_only(path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return path


def read_panel_stream_sink(work_dir: Path) -> tuple[str, str] | None:
    """Return ``(ingest_url, ingest_token)`` if an active local sink exists, else None."""

    path = panel_stream_sink_path(work_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema") != PANEL_STREAM_SINK_SCHEMA:
        return None
    url = _valid_sink_url(data.get("ingest_url"))
    token = data.get("ingest_token")
    if url is None or not isinstance(token, str) or not token:
        return None
    return url, token


def remove_panel_stream_sink(work_dir: Path, *, instance_id: str | None = None) -> None:
    path = panel_stream_sink_path(work_dir)
    try:
        if not path.is_file():
            return
        if instance_id is not None:
            try:
                data = json.loads(path.read_bytes().decode("utf-8"))
            except (OSError, ValueError, TypeError, UnicodeDecodeError):
                return
            if not isinstance(data, dict) or data.get("instance_id") != instance_id:
                return
        path.unlink()
    except OSError:
        pass


def is_panel_browser_request(headers: Any) -> bool:
    """Allow ONLY browser webview CORS fetch requests from the dashboard panel."""

    if headers is None:
        return False
    if headers.get("X-Parr0t-Stream-Ingest") is not None:
        return False
    user_ctrl = str(headers.get("X-Parr0t-User-Control", "")).strip()
    if user_ctrl != "dashboard-panel":
        return False
    sec_fetch_mode = str(headers.get("Sec-Fetch-Mode", "")).strip().lower()
    if sec_fetch_mode != "cors":
        return False
    origin = headers.get("Origin")
    if not isinstance(origin, str) or not origin.strip():
        return False
    ua = str(headers.get("User-Agent", "")).strip().lower()
    if not ua:
        return False
    if any(token in ua for token in _SCRIPT_UA_TOKENS):
        return False
    return True


def _head_cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 20)] + "\n... [truncated]"


def _tail_append(existing: str, delta: str, limit: int) -> str:
    if not delta:
        return existing
    combined = existing + delta
    if len(combined) <= limit:
        return combined
    keep = max(0, limit - 18)
    if keep <= 0:
        return ""
    return "[...truncated]\n" + combined[-keep:]


class PanelStreamStore:
    """Thread-safe RAM-only ring buffer of active and recent sub-session prompts/streams."""

    def __init__(self, *, max_workers: int = MAX_STREAM_WORKERS) -> None:
        self._max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._nonces: dict[str, float] = {}

    def issue_stream_nonce(self) -> str:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, exp in self._nonces.items() if exp < now]
            for k in expired:
                self._nonces.pop(k, None)
            if len(self._nonces) >= 128:
                self._nonces.clear()
            nonce = secrets.token_urlsafe(20)
            self._nonces[nonce] = now + 120.0
            return nonce

    def consume_stream_nonce(self, nonce: str) -> bool:
        if not isinstance(nonce, str) or not nonce:
            return False
        now = time.monotonic()
        with self._lock:
            exp = self._nonces.pop(nonce, None)
            return exp is not None and exp >= now

    def _evict_if_needed_locked(self) -> None:
        while len(self._entries) > self._max_workers:
            non_streaming = [
                (entry["seq"], wid)
                for wid, entry in self._entries.items()
                if entry.get("status") != "streaming"
            ]
            if non_streaming:
                _, victim = min(non_streaming)
            else:
                _, victim = min((entry["seq"], wid) for wid, entry in self._entries.items())
            self._entries.pop(victim, None)

    def ingest(self, event: dict[str, Any]) -> bool:
        if not isinstance(event, dict):
            return False
        wid = event.get("worker_id")
        kind = event.get("kind")
        if not isinstance(wid, str) or not _OPAQUE_ID_RE.fullmatch(wid):
            return False
        if kind not in {"stream_start", "stream_delta", "stream_end"}:
            return False

        slot_val = event.get("slot")
        if slot_val is not None and (isinstance(slot_val, bool) or not isinstance(slot_val, int) or slot_val < 1):
            return False
        clean_slot = int(slot_val) if slot_val is not None else None

        role_val = event.get("role", "")
        if role_val is not None and not isinstance(role_val, str):
            return False
        role = (role_val or "")[:64]

        model_val = event.get("model", "")
        if model_val is not None and not isinstance(model_val, str):
            return False
        model = (model_val or "")[:160]

        call_id_val = event.get("call_id", "")
        if call_id_val is not None and (not isinstance(call_id_val, str) or (call_id_val and _OPAQUE_ID_RE.fullmatch(call_id_val) is None)):
            return False
        call_id = call_id_val or ""

        for text_key in ("prompt_system", "prompt_user", "reasoning", "output"):
            tv = event.get(text_key)
            if tv is not None and not isinstance(tv, str):
                return False

        end_status = "completed"
        if kind == "stream_end":
            st = event.get("status")
            if st is not None and st not in {"completed", "error"}:
                return False
            if st in {"completed", "error"}:
                end_status = str(st)

        clean_elapsed = 0.0
        if "elapsed_ms" in event and event["elapsed_ms"] is not None:
            raw_el = event["elapsed_ms"]
            if isinstance(raw_el, bool):
                return False
            try:
                f_el = float(raw_el)
            except (TypeError, ValueError):
                return False
            if not math.isfinite(f_el) or f_el < 0.0:
                return False
            clean_elapsed = round(f_el, 1)

        clean_tokens = 0
        if "tokens" in event and event["tokens"] is not None:
            raw_tok = event["tokens"]
            if isinstance(raw_tok, bool) or not isinstance(raw_tok, int) or raw_tok < 0:
                return False
            clean_tokens = int(raw_tok)

        now_iso = _utc_now()
        prompt_sys = _head_cap(event.get("prompt_system") or "", MAX_PROMPT_SYSTEM_CHARS)
        prompt_usr = _head_cap(event.get("prompt_user") or "", MAX_PROMPT_USER_CHARS)
        r_text = event.get("reasoning") or ""
        o_text = event.get("output") or ""

        with self._lock:
            self._seq += 1
            entry = self._entries.get(wid)
            if kind == "stream_start" or entry is None:
                entry = {
                    "worker_id": wid,
                    "call_id": call_id,
                    "slot": clean_slot,
                    "role": role if role else (entry.get("role", "") if entry else ""),
                    "model": model if model else (entry.get("model", "") if entry else ""),
                    "status": "streaming" if kind != "stream_end" else end_status,
                    "started_at_utc": now_iso,
                    "updated_at_utc": now_iso,
                    "elapsed_ms": clean_elapsed if kind == "stream_end" else 0.0,
                    "tokens": clean_tokens if kind == "stream_end" else 0,
                    "prompt_system": prompt_sys,
                    "prompt_user": prompt_usr,
                    "reasoning_stream": "",
                    "output_stream": "",
                    "seq": self._seq,
                }
                self._entries[wid] = entry
                if kind == "stream_delta":
                    entry["reasoning_stream"] = _tail_append("", r_text, MAX_REASONING_STREAM_CHARS)
                    entry["output_stream"] = _tail_append("", o_text, MAX_OUTPUT_STREAM_CHARS)
                elif kind == "stream_end":
                    entry["output_stream"] = _tail_append("", o_text, MAX_OUTPUT_STREAM_CHARS)
                self._evict_if_needed_locked()
                return True

            if call_id and entry.get("call_id") and call_id != entry.get("call_id"):
                return True
            if call_id and not entry.get("call_id"):
                entry["call_id"] = call_id
            if clean_slot is not None:
                entry["slot"] = clean_slot
            if role:
                entry["role"] = role
            if model:
                entry["model"] = model
            entry["updated_at_utc"] = now_iso
            entry["seq"] = self._seq
            if kind == "stream_delta":
                if r_text:
                    entry["reasoning_stream"] = _tail_append(
                        entry["reasoning_stream"], r_text, MAX_REASONING_STREAM_CHARS
                    )
                if o_text:
                    entry["output_stream"] = _tail_append(
                        entry["output_stream"], o_text, MAX_OUTPUT_STREAM_CHARS
                    )
            elif kind == "stream_end":
                entry["status"] = end_status
                if "elapsed_ms" in event and event["elapsed_ms"] is not None:
                    entry["elapsed_ms"] = clean_elapsed
                if "tokens" in event and event["tokens"] is not None:
                    entry["tokens"] = clean_tokens
                if o_text:
                    entry["output_stream"] = _tail_append("", o_text, MAX_OUTPUT_STREAM_CHARS)
            return True

    def snapshot(self, worker_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            ordered = sorted(
                self._entries.values(),
                key=lambda row: (
                    0 if row.get("status") == "streaming" else 1,
                    row.get("slot") if isinstance(row.get("slot"), int) else 999999,
                    -int(row.get("seq", 0)),
                ),
            )
            workers = [
                {
                    "worker_id": row["worker_id"],
                    "slot": row.get("slot"),
                    "role": row.get("role", ""),
                    "model": row.get("model", ""),
                    "status": row.get("status", "streaming"),
                    "started_at_utc": row.get("started_at_utc", ""),
                    "updated_at_utc": row.get("updated_at_utc", ""),
                    "elapsed_ms": row.get("elapsed_ms", 0.0),
                    "tokens": row.get("tokens", 0),
                    "seq": row.get("seq", 0),
                    "prompt_chars": len(row.get("prompt_system", "")) + len(row.get("prompt_user", "")),
                    "output_chars": len(row.get("output_stream", "")),
                }
                for row in ordered
            ]
            selected_row = None
            if worker_id is not None and worker_id != "":
                selected_row = self._entries.get(worker_id)
            elif ordered:
                selected_row = ordered[0]
            selected = dict(selected_row) if selected_row is not None else None
            return {
                "schema": PANEL_STREAM_RESPONSE_SCHEMA,
                "workers": workers,
                "selected": selected,
            }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class PanelStreamEmitter:
    """Best-effort non-blocking producer forwarding live prompt/SSE events to the dashboard."""

    def __init__(self, work_dir: Path, *, queue_size: int = 1024) -> None:
        self.work_dir = work_dir.resolve()
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max(16, int(queue_size)))
        self._stop = threading.Event()
        self._sink_lock = threading.Lock()
        self._sink: tuple[str, str] | None = None
        self._last_sink_check = 0.0
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        self._thread = threading.Thread(target=self._run, name="parr0t-panel-stream-emitter", daemon=True)
        self._thread.start()

    def has_active_sink(self) -> bool:
        return self._refresh_sink() is not None

    def _enqueue(self, payload: dict[str, Any]) -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            pass

    def emit_start(
        self,
        *,
        worker_id: str,
        slot: int | None,
        role: str,
        model: str,
        prompt_system: str,
        prompt_user: str,
        call_id: str = "",
    ) -> None:
        self._enqueue(
            {
                "kind": "stream_start",
                "worker_id": worker_id,
                "call_id": call_id,
                "slot": slot,
                "role": str(role)[:64],
                "model": str(model)[:160],
                "prompt_system": _head_cap(prompt_system, MAX_PROMPT_SYSTEM_CHARS),
                "prompt_user": _head_cap(prompt_user, MAX_PROMPT_USER_CHARS),
            }
        )

    def emit_delta(
        self,
        *,
        worker_id: str,
        slot: int | None = None,
        role: str = "",
        model: str = "",
        reasoning: str = "",
        output: str = "",
        call_id: str = "",
    ) -> None:
        if not reasoning and not output:
            return
        self._enqueue(
            {
                "kind": "stream_delta",
                "worker_id": worker_id,
                "call_id": call_id,
                "slot": slot,
                "role": str(role)[:64],
                "model": str(model)[:160],
                "reasoning": _tail_append("", reasoning, MAX_REASONING_STREAM_CHARS),
                "output": _tail_append("", output, MAX_OUTPUT_STREAM_CHARS),
            }
        )

    def emit_end(
        self,
        *,
        worker_id: str,
        status: str,
        elapsed_ms: float,
        tokens: int = 0,
        output: str = "",
        call_id: str = "",
    ) -> None:
        self._enqueue(
            {
                "kind": "stream_end",
                "worker_id": worker_id,
                "call_id": call_id,
                "status": "completed" if status == "completed" else "error",
                "elapsed_ms": elapsed_ms,
                "tokens": tokens,
                "output": _tail_append("", output, MAX_OUTPUT_STREAM_CHARS),
            }
        )

    def _refresh_sink(self, *, force: bool = False) -> tuple[str, str] | None:
        now = time.monotonic()
        with self._sink_lock:
            if force or self._last_sink_check <= 0.0 or (now - self._last_sink_check) >= 3.0:
                self._sink = read_panel_stream_sink(self.work_dir)
                self._last_sink_check = now
            return self._sink

    def _post_event(self, payload: dict[str, Any]) -> None:
        sink = self._refresh_sink()
        if sink is None:
            return
        url, token = sink
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace")
        except (TypeError, ValueError):
            return
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Parr0t-Stream-Ingest": token,
            },
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=1.5) as resp:
                resp.read(1024)
        except urllib.error.HTTPError:
            # Sink token might have rotated after watcher restart; reload next time.
            with self._sink_lock:
                self._sink = None
                self._last_sink_check = 0.0
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
            with self._sink_lock:
                self._sink = None
                self._last_sink_check = 0.0

    def _run(self) -> None:
        while not self._stop.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self._post_event(item)
            except Exception:
                pass

    def close(self, *, timeout: float = 1.0) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, timeout))


def _clean_categorical(value: Any) -> str | None:
    if not isinstance(value, str) or _CATEGORICAL_RE.fullmatch(value) is None:
        return None
    return value


def _clean_counts(counts: Any) -> dict[str, int]:
    if not isinstance(counts, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in counts.items():
        ck = _clean_categorical(k)
        if ck is not None and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[ck] = v
    return out


class AutoActivityRecorder:
    """Host-agnostic automatic recorder for strictly text-free runtime activity logs."""

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir.resolve()
        self.log_path = self.work_dir / PANEL_ACTIVITY_RELATIVE
        self._lock = threading.Lock()
        self._last_throttled: dict[str, float] = {}

    def record(
        self,
        *,
        stage: str,
        event: str,
        status: str = "info",
        counts: dict[str, int] | None = None,
        throttle_key: str | None = None,
        min_interval_s: float = 2.0,
    ) -> dict[str, Any] | None:
        c_stage = _clean_categorical(stage)
        c_event = _clean_categorical(event)
        c_status = _clean_categorical(status)
        if c_stage is None or c_event is None or c_status is None:
            return None
        cleaned_counts = _clean_counts(counts)
        entry: dict[str, Any] = {
            "schema": PANEL_ACTIVITY_EVENT_SCHEMA,
            "timestamp_utc": _utc_now(),
            "stage": c_stage,
            "event": c_event,
            "status": c_status,
        }
        if cleaned_counts:
            entry["counts"] = cleaned_counts
        with self._lock:
            if throttle_key is not None:
                now = time.monotonic()
                last = self._last_throttled.get(throttle_key, 0.0)
                if (now - last) < min_interval_s:
                    return None
                self._last_throttled[throttle_key] = now
            try:
                lock_path = self.log_path.with_suffix(".lock")
                with exclusive_file_lock(lock_path, issue_code="E_PANEL_ACTIVITY_LOCK", blocking=True):
                    self.log_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.log_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
                    self._trim_if_needed_locked()
            except (OSError, ValueError):
                return None
        return entry

    def _trim_if_needed_locked(self) -> None:
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        if len(lines) <= MAX_PANEL_ACTIVITY_LINES:
            return
        kept = lines[-1500:]
        tmp = self.log_path.with_name(f"{self.log_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, self.log_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _sanitize_active_worker(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    wid = raw.get("worker_id")
    if not isinstance(wid, str) or not _OPAQUE_ID_RE.fullmatch(wid):
        return None
    raw_task = raw.get("task_key", "")
    task_key = raw_task if isinstance(raw_task, str) and _OPAQUE_ID_RE.fullmatch(raw_task) else ""
    raw_role = raw.get("role", "")
    role = raw_role if isinstance(raw_role, str) and _CATEGORICAL_RE.fullmatch(raw_role) else "worker"
    raw_model = raw.get("model", "")
    model = raw_model if isinstance(raw_model, str) and _SAFE_MODEL_RE.fullmatch(raw_model) else ""
    raw_status = raw.get("status", "running")
    status = raw_status if isinstance(raw_status, str) and _CATEGORICAL_RE.fullmatch(raw_status) else "running"
    out: dict[str, Any] = {
        "worker_id": wid,
        "task_key": task_key,
        "role": role,
        "model": model,
        "status": status,
        "completed_units": max(0, int(raw["completed_units"])) if isinstance(raw.get("completed_units"), int) and not isinstance(raw.get("completed_units"), bool) else 0,
        "failed_units": max(0, int(raw["failed_units"])) if isinstance(raw.get("failed_units"), int) and not isinstance(raw.get("failed_units"), bool) else 0,
    }
    slot_val = raw.get("slot")
    if isinstance(slot_val, int) and not isinstance(slot_val, bool) and slot_val >= 1:
        out["slot"] = slot_val
    started_val = raw.get("started_at_utc")
    if isinstance(started_val, str) and started_val:
        try:
            datetime.fromisoformat(started_val.replace("Z", "+00:00"))
            out["started_at_utc"] = started_val[:40]
        except ValueError:
            pass
    return out


def write_active_workers_snapshot(
    work_dir: Path,
    *,
    workers: list[dict[str, Any]],
    host_max_workers: int,
    host_id: str = "unknown",
    extra_paths: tuple[Path, ...] = (),
    extra_schemas: tuple[str, ...] = (),
) -> None:
    """Write host-agnostic active-worker metadata cleanly (zero source/prompt text)."""

    root = work_dir.resolve()
    now_iso = _utc_now()
    pid = os.getpid()
    safe_workers = [item for w in workers if (item := _sanitize_active_worker(w)) is not None]
    safe_host = host_id if isinstance(host_id, str) and _CATEGORICAL_RE.fullmatch(host_id) else "unknown"
    primary = root / ACTIVE_WORKERS_RELATIVE
    primary_payload = {
        "schema": ACTIVE_WORKERS_SCHEMA,
        "host": safe_host,
        "pid": pid,
        "updated_at_utc": now_iso,
        "host_max_workers": int(host_max_workers),
        "workers": safe_workers,
    }
    targets: list[tuple[Path, dict[str, Any]]] = [(primary, primary_payload)]
    for path, schema in zip(extra_paths, extra_schemas):
        targets.append(
            (
                path,
                {
                    "schema": schema,
                    "pid": pid,
                    "updated_at_utc": now_iso,
                    "host_max_workers": int(host_max_workers),
                    "workers": safe_workers,
                },
            )
        )
    for target_path, payload in targets:
        tmp = target_path.with_name(f"{target_path.name}.{pid}.{secrets.token_hex(4)}.tmp")
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, target_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        except OSError:
            pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def read_panel_activity_lines(work_dir: Path) -> list[dict[str, Any]]:
    """Read validated strictly text-free rows from panel-activity.jsonl."""

    path = work_dir.resolve() / PANEL_ACTIVITY_RELATIVE
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if not isinstance(row, dict) or row.get("schema") != PANEL_ACTIVITY_EVENT_SCHEMA:
            continue
        st = _clean_categorical(row.get("stage"))
        ev = _clean_categorical(row.get("event"))
        stat = _clean_categorical(row.get("status"))
        ts = row.get("timestamp_utc")
        if st is None or ev is None or stat is None or not isinstance(ts, str):
            continue
        try:
            datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        item: dict[str, Any] = {
            "timestamp_utc": ts[:40],
            "stage": st,
            "event": ev,
            "status": stat,
        }
        cleaned_counts = _clean_counts(row.get("counts"))
        if cleaned_counts:
            item["counts"] = cleaned_counts
        rows.append(item)
    return rows
