"""MZ operation runner; the caller must bind the current Core source explicitly."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys


def bootstrap(core_src: Path):
    core_src = core_src.resolve(strict=True)
    if not (core_src / "game_l10n/sdk_operations.py").is_file():
        raise ValueError("E_CURRENT_CORE_REQUIRED")
    sys.path.insert(0, str(core_src))
    import game_l10n
    here = Path(__file__).resolve().parent
    module_root = here / "mz_sdk" if (here / "mz_sdk").is_dir() else here.parent / "src/game_l10n"
    game_l10n.__path__.append(str(module_root))
    if Path(game_l10n.__file__).resolve().parent != core_src / "game_l10n":
        raise ValueError("E_CURRENT_CORE_REQUIRED")


def execute(request):
    from game_l10n.errors import ConfigurationError
    from game_l10n.mz_cli import bind_task, prepare_options
    from game_l10n.workspace import load_config
    work = Path(request["workspace"])
    phase = request["phase"]
    if phase == "prepare":
        return prepare_options(work, request["payload"]["arguments"], load_config(work), request["activation"])
    if phase == "bind-task":
        return bind_task(work, request["task"], request["arguments"]["inspection_assets"])
    task = {**request["task"], **request["payload"]}
    reviewed = task.get("mz_reviewed_package_audit")
    common = task.get("mz_common_event_audit")
    if phase == "run":
        if reviewed:
            from game_l10n.mz_reviewed_package_audit import run_reviewed_package_audit
            if reviewed["source_roots"] != task["source_roots"]:
                raise ConfigurationError("E_MZ_REVIEWED_AUDIT_ROOT")
            run_reviewed_package_audit(work, task)
            return {"checks": 1, "cases": 1}
        if common:
            from game_l10n.mz_event_audit import run_common_event_audit
            run_common_event_audit(work, task)
            return {"checks": 2, "cases": 2}
        raise ConfigurationError("E_MZ_OPERATION_INVALID")
    if phase != "validate":
        raise ConfigurationError("E_MZ_OPERATION_INVALID")
    artifact = work / task["output_artifact"]
    if reviewed:
        from game_l10n.mz_reviewed_package_audit import validate_reviewed_package_audit
        report = json.loads(artifact.read_bytes())
        validate_reviewed_package_audit(report, task["task_id"], reviewed["scope"])
        return {key: report[key] for key in ("scope", "groups", "included", "included_changed", "files",
                                             "distinct_dialogue", "work_cohort") if key in report}
    if common:
        from game_l10n.mz_event_audit import validate_common_event_audit
        report = json.loads(artifact.read_bytes())
        validate_common_event_audit(report, task["task_id"], trace_callers=common.get("trace_callers", False),
                                    compare_inventory="inventory_bindings" in common,
                                    trace_comment_consumers=common.get("trace_comment_consumers", False))
        return {key: report[key] for key in ("counts", "callers", "catalog", "comment_consumers", "source_sha256",
                                            "comment_consumer_evidence_sha256") if key in report}
    if task.get("windows_mz_font_overlay"):
        from game_l10n.data_plane_task import _atomic_bytes, _digest
        from game_l10n.windows_mz_font_overlay import _font_overlay_status
        status = _font_overlay_status(work, task, artifact, request["arguments"]["artifact_paths"])
        if status["status"] == "staged":
            proof = work / status["proof"]
            _atomic_bytes(proof.with_suffix(".sha256.txt"), _digest(proof).encode("ascii"))
        return {"font_overlay": {key: value for key, value in status.items() if key not in {"proof", "family"}}}
    return {"status": "verified"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--core-src", type=Path, required=True)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    bootstrap(args.core_src)
    request = json.loads(args.request.read_bytes())
    if request.get("schema") != "parr0t.sdk-operation-request.v1" or request.get("operation") != "mz-task":
        raise ValueError("E_MZ_OPERATION_INVALID")
    data = execute(request)
    args.result.write_text(json.dumps({"schema": "parr0t.sdk-operation-result.v1",
                                      "request_id": request["request_id"], "data": data}), encoding="utf-8")


if __name__ == "__main__":
    main()
