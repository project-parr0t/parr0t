"""Start a fresh, no-history OMP control plane with an optional execution guard."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from .control_plane import (
    CONTROL_HANDOFF_PATH, _validated_control_plane_handoff,
    control_plane_entry_state, control_plane_state, public_control_plane_state,
)
from .framework_session import framework_session_state
from .errors import ConfigurationError
from .user_request import user_request_binding
from .model_policy import exact_native_model
from .native_host import resolve_native_model
from .native_runtime import native_runtime
from .omp_host_policy import operator_config_paths


def _startup_prompt(
    workspace: Path, core: Path, mode: str, request: dict, *, guarded: bool = False,
) -> str:
    return (
        "Parr0t의 기존 게임 현지화 작업을 새 text-free 최상위 제어 세션으로 이어가라. "
        "이 세션은 이전 세션의 대화·요약·하위 에이전트 기록을 상속하거나 열람하지 않는다. "
        f"코어 위치: {core.as_posix()}. 외부 작업 폴더: {workspace.as_posix()}. "
        "먼저 코어 AGENTS.md, docs/agent-usage.md, docs/control-plane-contract.md 및 "
        "작업 폴더 AGENTS.md를 읽고 메타데이터 상태만 확인하라. "
        "함께 첨부한 파일은 대화 요약이 아니라 최초 사용자 요청의 보존된 원문이다. "
        f"요청 경로: {request['path']}, SHA-256: {request['sha256']}, 바이트 수: {request['bytes']}. "
        "원문 전체의 모든 요구사항을 적용하되, 이후 명시적으로 기록된 사용자 정책·승인과 "
        "완료 결과를 원문의 초기화 지시로 되돌리지 마라. 이미 초기화된 작업 폴더를 다시 초기화하지 마라. "
        "이미지·폰트·기존 한국어 중단 조건·문맥·검수·모델 ID·호출 제한 등 원문의 요청을 "
        "일반 재개 안내로 대체하거나 누락하지 마라. 미바인딩 모델은 정확한 요청을 pending으로 보존한다. "
        "첨부된 최초 요청 외에 이전 대화·로그·요약을 원래 요청으로 대신 읽지 마라. "
        "다음 정확한 코어 argv에 필요한 명령을 덧붙여 실행하라: "
        f"{json.dumps([sys.executable, '-I', '-B', str(core / 'src/game_l10n/templates/native-python.py')], ensure_ascii=False)}. "
        "user-request --workspace를 사용해 요청 바인딩을 검증한 뒤 상태에 맞는 진입 절차를 수행하라. "
        "OMP 모델은 카탈로그 등록과 실제 호스트 승인이 별개다. read cfg://modelRoles, "
        "read cfg://task/perCallModelAllow, read cfg://task/agentModelOverrides로 현재 정책을 "
        "확인하라. 모델 이름을 해석해야 하면 실제로 승인된 정확한 ID들만 --eligible-model로 "
        "제공하여 native-model-match를 실행하라. exact만 자동 바인딩한다. confirmation_required이면 "
        "제안된 ID를 사용자에게 보여 주고 선택을 받은 뒤에만 바인딩한다. pending이면 선택을 보존한다. "
        "미지정 역할은 기존 명시적 바인딩을 먼저 보존하고, 없을 때만 승인·호환된 실제 카탈로그로 "
        "native-model-match --default-role을 사용하라. Codex/OpenCodex 기본 계열은 로직 수정·검증 Astra, "
        "오케스트레이션·강검수·수정 Sol, 기초 번역·약검수 Luna다. 숫자 버전 근거가 있는 같은 계열의 "
        "최신 모델만 선택하고 동률·불명확한 계열은 확인하며 이름으로 능력을 추측하지 마라. "
        "문맥 역할·기존 root·시작된 워커·성공 바인딩은 변경하지 마라. 폴백에는 자동 기본 모델이 없다. "
        "기존 정확한 폴백과 횟수를 보존하고 미지정이면 실행 전에 명시적 선택을 요청하라. "
        "확정한 모델만 native-runtime에 바인딩하라. 실제 호스트의 승인 거부를 가용성 부족·번역 거부로 "
        "오인하지 말고, 승인 복구 후 변경된 호스트 정책 지문으로 새 작업을 준비하라. "
        +
        (
            f"정식 인계 영수증 {CONTROL_HANDOFF_PATH}만 사용하여 새 세션 재개 절차를 수행하라. "
            "실제로 새 세션임을 확인한 뒤에만 fresh-session-confirmed를 사용하라. "
            if mode == "rotation" else
            "새 history-free 작업 세션이다. status의 entry gate가 pending이면 계약을 읽고 "
            "source-unopened 조건을 확인한 뒤 enter-control-plane을 수행하라. "
            "이미 ready이면 재진입하거나 resume-control-plane을 실행하지 마라. "
            "최초 사용자 요청은 첨부된 검증 대상 원문으로 이미 전달되었다. "
            "이를 누락된 요청으로 취급하거나 동일한 모델·호출 제한을 다시 묻지 마라. "
        )
        +
        "게임 폴더는 읽기 전용이며 최상위는 게임 내용·번역 가능성을 직접 조사하지 않는다. "
        "기존 한국어·엔진·전체 번역 범위는 코어가 준비한 릴레이/데이터 워커만 조사한다. "
        "기존 한국어 개선을 포함하여 기록된 사용자 요청 범위만 수행하고 범위를 새로 추가하거나 줄이지 마라. "
        "기존 SDK와 캐시·완료된 증거·대상 ID를 재사용하고 보고된 미완료 범위만 이어가라. "
        "코드·식별자·플레이스홀더·제어 코드·게임 동작을 보존하라. "
        "폰트·이미지 작업은 사용자 범위와 계약이 허용할 때만 수행하라. "
        "설정된 기본 번역 재시도와 사전 폴백을 완료한 뒤 남은 항목에만 설정된 후순위 폴백 경로를 사용하라. "
        "실패 항목 때문에 다른 항목을 중단하거나 범위를 줄이지 마라. "
        "번역·재작성·검토·현지화 문맥 워커는 바인딩된 로컬 입력과 정확한 선택 모델만 사용하고 기본적으로 콘텐츠 네트워크를 거부한다. "
        "명시적인 사용자 승인 또는 불변 검증 세션 계약이 태스크에 직접 바인딩되지 않으면 웹 검색·브라우저 번역·외부 번역 API·원격 사전을 사용하지 마라. "
        +
        (
            "현재 세션의 OMP 실행 가드가 등록된 후 native-runtime --omp-isolation guarded로 다시 바인딩하고 "
            "기존 정확한 모델 매핑을 보존하라. "
            "릴레이/워커는 launch_contract의 메시지 격리·parr0t_exec 실행 규약을 따르며 agent:// 메시지를 보내지 않는다. "
            if guarded else
            "native-runtime --omp-isolation prompt로 다시 바인딩하고 기존 정확한 모델 매핑을 보존하라. "
            "릴레이/워커는 launch_contract에 따라 메시지 전송·대화 및 세션 기록 열람을 하지 않는다. "
            "agent:// 메시지와 history:// 열람을 사용하지 마라. 하위 에이전트의 Python·프로세스 실행은 "
            "공식 도우미의 parr0t_process에 실행 파일부터 시작하는 argv로 전달하라. "
            "이 도구는 새로 실행된 현재 호스트 세션에 속한다. 호출자 세션의 도구 목록이나 "
            "작업 폴더의 entry ready 상태를 이 호스트의 도우미 등록 증거로 취급하지 마라. "
            "최상위 함수 목록만으로 도구 누락을 판단하지 말고 read xd://parr0t_process와 "
            "read xd://parr0t_framework_mode로 실제 등록을 각각 확인하라. "
            "최초 사용자 요청에 따른 진입은 추가 확인 대화 없이 완료하라. 일반 호출자에서는 "
            "parr0t_session 또는 현재 Core의 omp-session 명령으로 공식 도우미를 연결한다. "
            "별도 세션의 PID나 등록 상태는 현재 사용자의 실행 요청을 대신하거나 차단하지 않는다. "
            "도우미는 마커가 빠진 하위 세션에도 메시지·기록 접근과 내장 bash/eval 브리지를 차단한다. "
            "일반 네이티브 프로세스는 샌드박스화하지 않으며 실행 가드 등록을 기다리지 마라. "
        )
        +
        "최상위가 새 릴레이를 시작할 때 코어가 반환한 상대 릴레이 경로를 PARR0T_OMP_RELAY=경로 형식의 단독 줄로 전달하라. "
        "게임에 설치·실행하지 말고 외부 작업 폴더에 복원 가능한 패치를 완성·검증한 뒤 보고하라. "
        "기존 게임 작업의 Git 선택 및 잠긴 대상 언어·제공자 정책을 보존하라. 사용량 상한을 새로 만들거나 요청하지 마라. "
        "중간 계획이나 단계 완료를 최종 완료로 취급하지 말고 local_patch_ready 또는 실제 외부 차단까지 진행하라."
    )


def _resolve_mode(workspace: Path, mode: str) -> str:
    if mode not in {"auto", "rotation", "workspace"}:
        raise ValueError("E_OMP_CONTROL_MODE_REQUIRED")
    state = control_plane_state(workspace)
    session = framework_session_state(workspace)
    public = public_control_plane_state(state)
    if (
        state["status"] != "rotation_required" and session["mode"] != "localization"
    ) or (
        state["status"] == "rotation_required" and public.get("same_session_resume_allowed")
    ):
        raise ValueError(
            "E_OMP_CONTROL_CLEAN_RESUME_REQUIRED: explicitly resume the clean session "
            "through the root framework-mode tool; no generation rotation is required"
        )
    if mode == "auto":
        mode = "rotation" if state["status"] == "rotation_required" else "workspace"
    if mode == "workspace":
        if state["status"] == "rotation_required" or session["mode"] != "localization":
            raise ValueError("E_OMP_CONTROL_ROTATION_REQUIRED: use --mode rotation")
    else:
        if state["status"] != "rotation_required":
            raise ValueError("E_OMP_CONTROL_ROTATION_REQUIRED")
        receipt = _validated_control_plane_handoff(workspace, workspace / CONTROL_HANDOFF_PATH)
        if (
            receipt["incident_id"] != state["incident_id"]
            or receipt["from_generation"] != state["generation"]
            or receipt["issue_code"] != state["issue_code"]
        ):
            raise ValueError("E_OMP_CONTROL_HANDOFF_INVALID")
    return mode


def _guarded_selection(workspace: Path, guarded: bool | None) -> bool:
    if guarded is not None:
        return guarded
    runtime = native_runtime(workspace, allow_stale_generation=True)
    return bool(
        runtime is not None and runtime["host"] == "omp"
        and runtime.get("transport", "collaboration") == "collaboration"
        and runtime.get("omp_isolation", "guarded") == "guarded"
    )


def _control_runtime_root(workspace: Path) -> Path:
    """Keep mutable controller/child sessions outside immutable job snapshots."""
    workspace = workspace.resolve()
    root = (Path(tempfile.gettempdir()).resolve() / "parr0t-omp-control"
            / sha256(str(workspace).encode("utf-8")).hexdigest())
    if root.is_relative_to(workspace) or root.resolve() != root:
        raise ValueError("E_OMP_CONTROL_RUNTIME_OUTSIDE_WORKSPACE_REQUIRED")
    return root


def _plan_command(
    workspace: Path, model: str, mode: str = "auto", *, guarded: bool | None = None,
    thinking: str | None = None,
) -> tuple[list[str], Path, Path | None]:
    """Validate prerequisites and plan a fresh session without writing anything."""
    workspace = workspace.resolve()
    guarded = _guarded_selection(workspace, guarded)
    if not exact_native_model(model):
        raise ValueError("E_OMP_CONTROL_EXACT_MODEL_REQUIRED")
    if not (workspace / "game-l10n.json").is_file():
        raise ValueError("E_OMP_CONTROL_WORKSPACE_REQUIRED")
    model = resolve_native_model(workspace, "omp", model)
    mode = _resolve_mode(workspace, mode)
    control_plane_entry_state(workspace)
    executable = shutil.which("omp")
    if executable is None:
        raise ValueError("E_OMP_CONTROL_EXECUTABLE_REQUIRED")
    core = Path(__file__).resolve().parents[2]
    templates = Path(__file__).with_name("templates")
    extension = templates / ("omp-isolation-guard.mjs" if guarded else "omp-prompt-isolation.mjs")
    if not extension.is_file():
        raise ValueError("E_OMP_CONTROL_GUARD_REQUIRED" if guarded else "E_OMP_CONTROL_PROMPT_HELPER_REQUIRED")
    guard = extension if guarded else None
    launch_dir = _control_runtime_root(workspace) / uuid4().hex
    session_dir = launch_dir / "sessions"
    command = [
        executable, "--cwd", str(workspace), "--model", model,
        "--session-dir", str(session_dir), "--no-prewalk", "--no-title",
    ]
    if thinking is not None:
        if not isinstance(thinking, str) or not thinking.strip() or "\0" in thinking:
            raise ValueError("E_OMP_CONTROL_THINKING_INVALID")
        command.extend(["--thinking", thinking])
    for config in operator_config_paths():
        command.extend(["--config", str(config)])
    command.extend(["--trusted-extension", str(extension.resolve()), "--parr0t-workspace", str(workspace)])
    request = user_request_binding(workspace)
    command.append(_startup_prompt(workspace, core, mode, request, guarded=guarded))
    command.append("@" + str(workspace / request["path"]))
    return command, launch_dir, guard


def _read_registration(launch_dir: Path, digest: str, *, guarded: bool) -> dict | None:
    try:
        proof = json.loads((launch_dir / "ready.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(proof, dict)
        and proof.get("schema") == "parr0t.omp-control-ready.v1"
        and proof.get("launch_id") == launch_dir.name
        and type(proof.get("process_id")) is int and proof["process_id"] > 0
        and proof.get("guard_sha256" if guarded else "helper_sha256") == digest
        and isinstance(proof.get("session_id"), str)
        and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", proof["session_id"])
        and proof.get("process_tool") == ("parr0t_exec" if guarded else "parr0t_process")
        and proof.get("framework_tool") == "parr0t_framework_mode"
    ):
        return proof
    return None


def _launch(
    workspace: Path, model: str, startup_seconds: float = 45.0,
    *, mode: str = "auto", foreground: bool = False, guarded: bool | None = None,
    thinking: str | None = None,
) -> dict:
    workspace = workspace.resolve()
    guarded = _guarded_selection(workspace, guarded)
    if os.name != "nt" and not foreground:
        raise ValueError("E_OMP_CONTROL_TERMINAL_REQUIRED: use --foreground")
    mode = _resolve_mode(workspace, mode)
    command, launch_dir, guard = _plan_command(
        workspace, model, mode, guarded=guarded, thinking=thinking,
    )
    session_dir = launch_dir / "sessions"
    launch_dir.mkdir(parents=True, mode=0o700)
    session_dir.mkdir(mode=0o700)
    record = {
        "schema": "parr0t.omp-control-launch.v1", "status": "starting",
        "model": command[command.index("--model") + 1], "requested_model": model,
        "session_directory": str(session_dir),
        "thinking": thinking,
        "handoff_receipt": CONTROL_HANDOFF_PATH if mode == "rotation" else None,
        "mode": mode, "omp_isolation": "guarded" if guarded else "prompt", "process_id": None,
        "user_request": user_request_binding(workspace),
    }
    record_path = launch_dir / "launch.json"
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    environment = dict(os.environ)
    # Registration belongs to the new process, never the caller's host session.
    environment.pop("PARR0T_OMP_GUARD_SESSION", None)
    environment.pop("PARR0T_OMP_GUARD_WORKSPACE", None)
    environment.pop("PARR0T_OMP_CONTROL_DIRECTORY", None)
    environment.pop("PARR0T_OMP_PROMPT_WORKSPACE", None)
    environment["PARR0T_OMP_CONTROL_DIRECTORY"] = str(launch_dir)
    extension = Path(command[command.index("--trusted-extension") + 1])
    digest = sha256(extension.read_bytes()).hexdigest()
    process = subprocess.Popen(
        command, cwd=workspace, env=environment,
        creationflags=0 if foreground else subprocess.CREATE_NEW_CONSOLE, close_fds=True,
    )
    record["launcher_process_id"] = process.pid
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if foreground:
        record["exit_code"] = process.wait()
        proof = _read_registration(launch_dir, digest, guarded=guarded)
        record["status"] = "startup_failed"
    else:
        deadline = time.monotonic() + startup_seconds
        while True:
            proof = _read_registration(launch_dir, digest, guarded=guarded)
            if proof is not None:
                break
            exit_code = process.poll()
            if exit_code is not None:
                record["status"] = "startup_failed"
                record["exit_code"] = exit_code
                break
            if time.monotonic() >= deadline:
                # This observation limit never restarts or replaces the live process.
                record["status"] = "startup_pending"
                break
            time.sleep(0.1)
    if proof is not None:
        record["status"] = "guard_registered" if guarded else "helper_registered"
        record["process_id"] = proof["process_id"]
        record["session_id"] = proof["session_id"]
        if foreground:
            record["registration_status"] = record["status"]
            record["status"] = "exited"
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return {**record, "launch_record": str(record_path)}


def add_session_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--model", required=True, help="Exact approved provider/model identifier")
    parser.add_argument("--thinking", help="Current host thinking level, forwarded unchanged")
    parser.add_argument("--mode", choices=("auto", "rotation", "workspace"), default="auto")
    parser.add_argument("--foreground", action="store_true", help="Use the current terminal")
    parser.add_argument("--guarded", action="store_true", default=None,
                        help="Require the guard; otherwise preserve configured OMP isolation or use prompt for new work")
    parser.add_argument("--print-command", action="store_true", help="Print JSON argv without launching")


def run_session(args: argparse.Namespace) -> int:
    try:
        if args.print_command:
            command, _, _ = _plan_command(
                args.workspace, args.model, args.mode, guarded=args.guarded, thinking=args.thinking,
            )
            print(json.dumps(command, ensure_ascii=False))
            return 0
        result = _launch(
            args.workspace, args.model, mode=args.mode, foreground=args.foreground, guarded=args.guarded,
            thinking=args.thinking,
        )
    except (ConfigurationError, OSError, ValueError) as error:
        issue = str(error).split(":", 1)[0]
        if not re.fullmatch(r"E_[A-Z_]+", issue):
            issue = "E_OMP_CONTROL_START_FAILED"
        print(json.dumps({"status": "error", "issue_code": issue}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    if args.foreground:
        if result["exit_code"] != 0:
            return result["exit_code"]
        return 0 if result["status"] == "exited" else 1
    return 0 if result["status"] in {"helper_registered", "guard_registered"} else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_session_arguments(parser)
    return run_session(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
