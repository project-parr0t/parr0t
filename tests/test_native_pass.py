from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from game_l10n.formats import read_segments
from game_l10n.models import Segment
from game_l10n.native_pass import (
    _imported_native_waves,
    _validate_manifest_rows,
    import_native_shard as _import_native_shard,
    import_native_wave,
    merge_native_pass,
    native_control_step,
    prepare_native_tasks as _prepare_native_tasks,
    seal_native_wave_relay,
)
from game_l10n.native_followup import CANDIDATE_METADATA_KEY
from game_l10n.native_resume import native_translation_failure_counts
from game_l10n.store import stable_hash
from tests.test_validators import optional_slot_fixture
from tests import _result_manifest, write_semantic_result_rows as _write_semantic_result_rows

FIXTURE_ROUTE = "native-fixture"
FIXTURE_MODEL = "fixture-exact-model"


def prepare_native_tasks(*args, **kwargs):
    """Bind offline fixture execution explicitly, preserving per-test overrides."""
    binding = dict(kwargs.get("route_binding") or {"provider": FIXTURE_ROUTE, "attempt": 1})
    binding.setdefault("model", FIXTURE_MODEL)
    kwargs["route_binding"] = binding
    return _prepare_native_tasks(*args, **kwargs)


def write_semantic_result_rows(path, rows, **bindings):
    if not isinstance(rows, list):
        rows = list(rows)
    manifest = bindings.get("manifest") or _result_manifest(path, rows)
    if manifest is not None:
        bindings["manifest"] = manifest
    bindings.setdefault("route", FIXTURE_ROUTE)
    bindings.setdefault("model", FIXTURE_MODEL)
    route = ((manifest or {}).get("route_binding") or {}).get("provider") or bindings["route"]
    copied = [
        {**row, **({"provider": route} if {"target_id", "status", "text"} <= set(row)
                   and "provider" not in row else {})}
        for row in rows
    ]
    return _write_semantic_result_rows(path, copied, **bindings)


def import_native_shard(*args, **kwargs):
    kwargs.setdefault("model", FIXTURE_MODEL)
    return _import_native_shard(*args, **kwargs)


def review_segment(segment_id: str, source: str = "S", candidate: str = "T") -> Segment:
    return Segment(
        segment_id,
        source,
        metadata={
            CANDIDATE_METADATA_KEY: {
                "text": candidate,
                "generation": 1,
                "digest": stable_hash(candidate),
                "provider": "fixture",
            }
        },
    )


class NativePassTests(unittest.TestCase):
    def test_completed_wave_imports_without_launch_telemetry(self) -> None:
        from game_l10n.native_runtime import configure_native_runtime, native_launch_evidence

        for telemetry in ("absent", "preflight_only", "start_only"):
            for legacy_receipt in ("unsealed", "unsealed_partial", "none", "complete", "partial", "preflight_complete", "preflight_partial"):
                with self.subTest(telemetry=telemetry, legacy_receipt=legacy_receipt), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    configure_native_runtime(root, "codex", {FIXTURE_ROUTE: FIXTURE_MODEL})
                    source = root / "source.jsonl"
                    source.write_text("fixture", encoding="utf-8")
                    tasks, results = root / "tasks", root / "results"
                    segments = [Segment("line", "S")]
                    partial = legacy_receipt in {"partial", "preflight_partial", "unsealed_partial"}
                    if partial:
                        segments.append(Segment("pending", "S2"))
                    prepare_native_tasks(root, source, segments, tasks, max_records=1, min_records=1)
                    step = native_control_step(root, tasks / "manifest.json", results)
                    dispatch = root / step["relay"]["dispatch"]
                    payload = json.loads(dispatch.read_text(encoding="utf-8"))
                    if telemetry != "absent":
                        workers = {} if telemetry == "preflight_only" else {
                            payload["task_bindings"][0]["task"]: {
                                "worker_id": "fixture-worker", "model": FIXTURE_MODEL, "observed_model": None,
                            },
                        }
                        dispatch.with_name(dispatch.stem + "-launch.json").write_text(json.dumps({
                            "schema": "parr0t.native-launch.v1", "relay_fingerprint": stable_hash(payload),
                            "capability": "available", "workers": workers, "issue_code": "",
                        }), encoding="utf-8")
                    result = results / "task-0001.jsonl"
                    self._write_rows(result, [{"target_id": "line", "status": "success", "text": "T"}])
                    original = result.read_bytes()
                    manifest_bytes = (tasks / "manifest.json").read_bytes()
                    dispatch_bytes = dispatch.read_bytes()
                    configure_native_runtime(root, "codex", {FIXTURE_ROUTE: "replacement-exact-model"})
                    if not legacy_receipt.startswith("unsealed"):
                        sealed = seal_native_wave_relay(root, dispatch, relay_ended=not partial)
                    if legacy_receipt not in {"none", "unsealed", "unsealed_partial"}:
                        receipt_path = root / sealed["receipt"]
                        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                        receipt["issue_codes"] = [
                            "E_NATIVE_RELAY_PREFLIGHT_REQUIRED" if legacy_receipt.startswith("preflight")
                            else "E_NATIVE_WORKER_NOT_STARTED"
                        ]
                        receipt["receipt_fingerprint"] = stable_hash({
                            key: value for key, value in receipt.items() if key != "receipt_fingerprint"
                        })
                        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    completed = native_control_step(
                        root, tasks / "manifest.json", results, require_relay_receipt=True,
                        resume_relay=legacy_receipt.startswith("preflight"), require_runtime=True,
                    )
                    self.assertEqual((tasks / "manifest.json").read_bytes(), manifest_bytes)
                    self.assertEqual(dispatch.read_bytes(), dispatch_bytes)
                    if legacy_receipt == "unsealed_partial":
                        self.assertEqual(completed["action"], "wait_for_active_wave")
                        self.assertEqual(result.read_bytes(), original)
                        self.assertFalse(dispatch.with_name(dispatch.stem + "-receipt.json").exists())
                        continue
                    self.assertEqual(completed["action"], "aggregate_completed_pass")
                    self.assertEqual(completed["imported_wave"]["success"], 1)
                    self.assertEqual(completed["imported_wave"]["failed"], int(partial))
                    self.assertEqual(result.read_bytes(), original)
                    summary = native_launch_evidence(root, dispatch)
                    self.assertEqual(summary["observed_model_workers"], 0)
                    self.assertEqual(summary["started_workers"], int(telemetry == "start_only"))
                    self.assertEqual(summary["model"], FIXTURE_MODEL)

        # A model switch before any launch uses the ordinary collector/source
        # continuation, never a new worker under the obsolete manifest binding.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configure_native_runtime(root, "codex", {FIXTURE_ROUTE: FIXTURE_MODEL})
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(root, source, [Segment("pending", "S")], tasks)
            original = (tasks / "manifest.json").read_bytes()
            configure_native_runtime(root, "codex", {FIXTURE_ROUTE: "replacement-exact-model"})
            pending = native_control_step(root, tasks / "manifest.json", results, require_runtime=True)
            self.assertEqual(pending["action"], "aggregate_completed_pass")
            self.assertTrue(pending["continuation_required"])
            self.assertEqual(pending["counts"]["pending_tasks"], 1)
            self.assertIsNone(pending["relay"])
            self.assertEqual((tasks / "manifest.json").read_bytes(), original)

    def test_completed_wave_still_rejects_observed_model_mismatch_and_denial(self) -> None:
        from game_l10n.native_runtime import configure_native_runtime

        for issue in ("E_NATIVE_WORKER_MODEL_MISMATCH", "E_NATIVE_WORKER_MODEL_UNAVAILABLE"):
            with self.subTest(issue=issue), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                configure_native_runtime(root, "codex", {FIXTURE_ROUTE: FIXTURE_MODEL})
                source = root / "source.jsonl"
                source.write_text("fixture", encoding="utf-8")
                tasks, results = root / "tasks", root / "results"
                prepare_native_tasks(root, source, [Segment("line", "S")], tasks)
                step = native_control_step(root, tasks / "manifest.json", results)
                dispatch = root / step["relay"]["dispatch"]
                payload = json.loads(dispatch.read_text(encoding="utf-8"))
                denied = issue == "E_NATIVE_WORKER_MODEL_UNAVAILABLE"
                workers = {} if denied else {
                    payload["task_bindings"][0]["task"]: {
                        "worker_id": "fixture-worker", "model": FIXTURE_MODEL, "observed_model": "wrong-model",
                    },
                }
                dispatch.with_name(dispatch.stem + "-launch.json").write_text(json.dumps({
                    "schema": "parr0t.native-launch.v1", "relay_fingerprint": stable_hash(payload),
                    "capability": "unavailable" if denied else "available", "workers": workers,
                    "issue_code": issue, "model_failure_code": "host_dispatch_denied" if denied else None,
                }), encoding="utf-8")
                result = results / "task-0001.jsonl"
                self._write_rows(result, [{"target_id": "line", "status": "success", "text": "T"}])
                original = result.read_bytes()
                configure_native_runtime(root, "codex", {FIXTURE_ROUTE: "replacement-exact-model"})
                sealed = seal_native_wave_relay(root, dispatch, relay_ended=True)
                self.assertEqual(sealed["issue_codes"], [issue])
                with self.assertRaisesRegex(ValueError, issue):
                    import_native_wave(root, tasks / "manifest.json", results, 1)
                self.assertEqual(result.read_bytes(), original)

    def test_standalone_import_requires_exact_model_not_provider_alias(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = root / "result.jsonl"
            write_semantic_result_rows(result, [{"target_id": "line", "status": "success", "text": "T"}])
            with self.assertRaisesRegex(ValueError, "E_NATIVE_MODEL_BINDING_REQUIRED"):
                _import_native_shard(root, result, "fixture")
            imported = _import_native_shard(root, result, "fixture", model=FIXTURE_MODEL)
            self.assertEqual(imported["success"], 1)

    def test_review_split_uses_bound_depth_without_hidden_amplification_limit(self) -> None:
        from game_l10n.native_pass import _review_split_stop_reason
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [review_segment(str(index)) for index in range(8)]
            prepare_native_tasks(
                root, source, segments, root / "tasks", pass_kind="review",
                max_records=4096, max_material_tokens=2_000_000,
                review_split_max_depth=24,
            )
            manifest = json.loads((root / "tasks/manifest.json").read_text())
            manifest["review_split"].update(depth=4, semantic_passes=5)
            self.assertEqual(manifest["task_max_records"], 4096)
            self.assertEqual(manifest["task_max_material_tokens"], 2_000_000)
            self.assertEqual(manifest["worker_contract"]["failure_split"]["max_depth"], 24)
            self.assertEqual(_review_split_stop_reason(
                manifest, segments, attempted_records=40, root_records=8
            ), "")
            self.assertEqual(_review_split_stop_reason(
                manifest, segments, attempted_records=40, root_records=8,
                review_call_budget=5,
            ), "review_call_limit")
            manifest["review_split"]["depth"] = 24
            self.assertEqual(_review_split_stop_reason(
                manifest, segments, attempted_records=40, root_records=8
            ), "split_depth_limit")

    def test_user_budget_dimensions_are_independently_optional(self) -> None:
        from game_l10n.native_pass import _native_budget_issue, _new_native_control_state
        for field, value, expected in (
            ("max_input_tokens", 7, "E_NATIVE_INPUT_BUDGET_EXHAUSTED"),
            ("max_elapsed_minutes", 1, "E_NATIVE_ELAPSED_BUDGET_EXHAUSTED"),
            ("max_provider_cost_usd", 0.5, "E_NATIVE_COST_BUDGET_EXHAUSTED"),
        ):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.jsonl"
                source.write_text("fixture", encoding="utf-8")
                prepare_native_tasks(
                    root, source, [Segment("line", "S")], root / "tasks",
                    user_approved_budget=True, **{field: value},
                )
                manifest = json.loads((root / "tasks/manifest.json").read_text())
                state = _new_native_control_state(manifest, "fixture")
                self.assertEqual(_native_budget_issue(manifest["execution_contract"], state, 1), "")
                state.update(input_tokens=7, provider_cost_usd=0.5,
                             budget_started_at_epoch=state["created_at_epoch"] - 61)
                self.assertEqual(_native_budget_issue(manifest["execution_contract"], state, 1), expected)

    def test_oversized_single_target_reports_capacity_repair_not_user_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "E_NATIVE_INPUT_CAPACITY_EXCEEDED: compact"):
                prepare_native_tasks(
                    root, source, [Segment("line", "S" * 1000)], root / "tasks",
                    max_material_tokens=1,
                )
            self.assertFalse((root / "tasks/manifest.json").exists())

    def test_terminal_seal_classifies_alternate_text_schema_without_losing_peer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment("a", "S"), Segment("b", "S")],
                tasks,
                max_records=2,
                max_workers=1,
                route_binding={"provider": "native-luna", "attempt": 1},
            )
            first = native_control_step(root, tasks / "manifest.json", results)
            result = results / "task-0001.jsonl"
            self._write_rows(
                result,
                [
                    {
                        "target_id": "a",
                        "status": "success",
                        "text": "A",
                        "provider": "native-luna",
                    },
                    {
                        "target_id": "b",
                        "translation": "B",
                        "provider": "native-luna",
                    },
                ],
            )
            original = result.read_bytes()

            sealed = seal_native_wave_relay(
                root, root / first["relay"]["dispatch"], relay_ended=True
            )
            repaired = [json.loads(line) for line in result.read_text().splitlines()]
            completed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )

            self.assertEqual(sealed["counts"]["ready_tasks"], 1)
            self.assertEqual(repaired[0]["text"], "A")
            self.assertEqual(repaired[1]["status"], "error")
            self.assertEqual(repaired[1]["issues"], ["worker_result_schema_invalid"])
            archives = list(results.glob("task-0001.jsonl.ended-original-*"))
            self.assertEqual(len(archives), 1)
            self.assertEqual(archives[0].read_bytes(), original)
            self.assertEqual(completed["action"], "aggregate_completed_pass")

    def test_ended_route_failure_resumes_without_reopening_valid_candidates(self) -> None:
        from game_l10n import native_pass as module

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(
                root, source, [Segment(item, "S") for item in ("a", "b", "c", "d")],
                tasks, max_records=2, max_workers=2,
                route_binding={"provider": "native-sol", "attempt": 1},
            )
            first = native_control_step(root, tasks / "manifest.json", results)
            dispatch_path = root / first["relay"]["dispatch"]
            legacy_dispatch = json.loads(dispatch_path.read_text(encoding="utf-8"))
            legacy_dispatch.pop("dispatch_revision")
            unsigned = {
                key: value
                for key, value in legacy_dispatch.items()
                if key != "dispatch_fingerprint"
            }
            legacy_dispatch["dispatch_fingerprint"] = stable_hash(unsigned)
            dispatch_path.write_text(
                json.dumps(legacy_dispatch, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            mixed = results / "task-0001.jsonl"
            peer = results / "task-0002.jsonl"
            self._write_rows(mixed, [
                {"target_id": "a", "status": "success", "text": "A", "provider": "native-sol"},
                {"target_id": "b", "status": "success", "text": "B", "provider": "native-luna"},
            ])
            self._write_rows(peer, [
                {"target_id": "c", "status": "success", "text": "C", "provider": "native-sol"},
                {"target_id": "d", "status": "success", "text": "D", "provider": "native-sol"},
            ])
            original, peer_bytes = mixed.read_bytes(), peer.read_bytes()
            # Reproduce a receipt made by the older shape-only terminal seal.
            with patch.object(module, "_validate_manifest_rows", side_effect=(
                lambda work_dir, manifest, rows, **kwargs: [module._validate_row(row) for row in rows]
            )):
                seal_native_wave_relay(root, root / first["relay"]["dispatch"], relay_ended=True)
            with (
                patch.object(module, "RESULT_VALIDATION_REVISION", 3),
                patch.object(module, "seal_native_wave_relay", return_value={}),
            ):
                stopped = native_control_step(
                    root, tasks / "manifest.json", results, require_relay_receipt=True,
                )
            self.assertEqual(stopped["action"], "checkpoint_and_stop")

            resumed = native_control_step(
                root, tasks / "manifest.json", results, require_relay_receipt=True,
            )
            self.assertEqual(resumed["action"], "aggregate_completed_pass")
            self.assertEqual(resumed["imported_wave"]["success"], 3)
            self.assertEqual(resumed["imported_wave"]["failed"], 1)
            rows = [json.loads(line) for line in mixed.read_text().splitlines()]
            self.assertEqual(rows[0]["text"], "A")
            self.assertEqual(rows[1]["status"], "error")
            self.assertEqual(rows[1]["issues"], ["worker_result_provider_mismatch"])
            self.assertEqual(peer.read_bytes(), peer_bytes)
            archives = list(results.glob("task-0001.jsonl.ended-original-*"))
            self.assertEqual(len(archives), 1)
            self.assertEqual(archives[0].read_bytes(), original)

    def test_route_failure_without_terminal_receipt_is_not_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(
                root, source, [Segment("a", "S")], tasks,
                route_binding={"provider": "native-sol", "attempt": 1},
            )
            native_control_step(root, tasks / "manifest.json", results, require_relay_receipt=True)
            result = results / "task-0001.jsonl"
            self._write_rows(result, [
                {"target_id": "a", "status": "success", "text": "A", "provider": "native-luna"},
            ])
            original = result.read_bytes()
            stopped = native_control_step(
                root, tasks / "manifest.json", results, require_relay_receipt=True,
            )
            self.assertEqual(stopped["action"], "wait_for_active_wave")
            self.assertEqual(stopped["issue_codes"], [])
            self.assertEqual(result.read_bytes(), original)
            self.assertFalse(list(results.glob("*.ended-original-*")))

    def test_ended_invalid_binding_archives_task_and_preserves_ready_peer(self) -> None:
        for invalid_ids in (("c", "c"), ("c", "foreign"), ("d", "c")):
            with self.subTest(invalid_ids=invalid_ids), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.jsonl"
                source.write_text("fixture", encoding="utf-8")
                tasks, results = root / "tasks", root / "results"
                prepare_native_tasks(
                    root,
                    source,
                    [Segment(item, "S") for item in ("a", "b", "c", "d")],
                    tasks,
                    max_records=2,
                    max_workers=2,
                )
                step = native_control_step(root, tasks / "manifest.json", results)
                good_result = results / "task-0001.jsonl"
                self._write_rows(
                    good_result,
                    [
                        {"target_id": item, "status": "success", "text": "T"}
                        for item in ("a", "b")
                    ],
                )
                good_bytes = good_result.read_bytes()
                invalid_result = results / "task-0002.jsonl"
                self._write_rows(
                    invalid_result,
                    [
                        {"target_id": item, "status": "success", "text": "T"}
                        for item in invalid_ids
                    ],
                )
                original = invalid_result.read_bytes()
                sealed = seal_native_wave_relay(
                    root,
                    root / step["relay"]["dispatch"],
                    ended_tasks=("task-0001.jsonl", "task-0002.jsonl"),
                )
                self.assertEqual(sealed["counts"]["pending_tasks"], 0)
                self.assertEqual(good_result.read_bytes(), good_bytes)
                archives = list(results.glob("task-0002.jsonl.ended-original-*"))
                self.assertEqual(len(archives), 1)
                self.assertEqual(archives[0].read_bytes(), original)
                rows = [
                    json.loads(line) for line in invalid_result.read_text().splitlines()
                ]
                self.assertEqual([row["target_id"] for row in rows], ["c", "d"])
                self.assertEqual([row["status"] for row in rows], ["error", "error"])
                completed = native_control_step(root, tasks / "manifest.json", results)
                self.assertEqual(completed["action"], "aggregate_completed_pass")
                self.assertEqual(completed["imported_wave"]["success"], 2)
                self.assertEqual(completed["imported_wave"]["failed"], 2)

    def test_ended_malformed_transport_archives_bytes_and_keeps_good_rows(self) -> None:
        from game_l10n.native_pass import _complete_ended_task_result

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                [Segment("a", "S"), Segment("b", "S")],
                tasks,
                max_records=2,
            )
            result = root / "result.jsonl"
            original = b'{"target_id":"a","status":"success","text":"T"}\n{broken\n'
            result.write_bytes(original)

            self.assertTrue(
                _complete_ended_task_result(
                    tasks / "task-0001.jsonl", result, expected_records=2
                )
            )
            rows = [json.loads(line) for line in result.read_text().splitlines()]
            self.assertEqual(rows[0]["text"], "T")
            self.assertEqual(rows[1]["status"], "error")
            archives = list(root.glob("result.jsonl.ended-original-*"))
            self.assertEqual(len(archives), 1)
            self.assertEqual(archives[0].read_bytes(), original)
            self.assertFalse(
                _complete_ended_task_result(
                    tasks / "task-0001.jsonl", result, expected_records=2
                )
            )

    def test_ready_review_resumes_after_validator_revision_without_reset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks, results = root / "tasks", root / "results"
            prepare_native_tasks(
                root,
                source,
                [review_segment("fixture-1")],
                tasks,
                pass_kind="review",
            )
            first = native_control_step(root, tasks / "manifest.json", results)
            self._write_rows(
                results / "task-0001.jsonl",
                [{"target_id": "fixture-1", "status": "success", "text": "OK"}],
            )
            from game_l10n import native_pass as module

            with patch.object(module, "import_native_wave", side_effect=ValueError):
                stopped = native_control_step(root, tasks / "manifest.json", results)
            state_path = root / stopped["state"]
            state = json.loads(state_path.read_text())
            state["control_steps_in_wave"] = 100
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with patch.object(
                module, "RESULT_VALIDATION_REVISION", module.RESULT_VALIDATION_REVISION + 1
            ):
                resumed = native_control_step(root, tasks / "manifest.json", results)

            self.assertEqual(first["action"], "dispatch_isolated_wave_relay")
            self.assertEqual(resumed["action"], "aggregate_completed_pass")
            self.assertEqual(resumed["imported_wave"]["success"], 1)

    def test_review_pass_uses_safe_initial_batches_and_core_owned_split_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            summary = prepare_native_tasks(
                root,
                source,
                [review_segment(f"fixture-{index}") for index in range(4096)],
                tasks,
                pass_kind="review",
                max_material_tokens=1_000_000,
            )
            manifest = json.loads((tasks / "manifest.json").read_text(encoding="utf-8"))

        self.assertEqual(summary["pass_kind"], "review")
        self.assertEqual(summary["max_records"], 256)
        self.assertEqual(summary["task_max_records"], 256)
        self.assertEqual(summary["task_max_material_tokens"], 1_000_000)
        self.assertEqual(
            [item["records"] for item in manifest["tasks"]],
            [256] * 16,
        )
        split = manifest["worker_contract"]["failure_split"]
        self.assertTrue(split["enabled"])
        self.assertEqual(split["strategy"], "failed_subset_binary")
        self.assertEqual(split["owner"], "deterministic_core")
        self.assertTrue(split["successful_rows_locked"])
        self.assertEqual(split["max_depth"], 11)
        self.assertEqual(split["max_semantic_calls"], 1)
        self.assertEqual(
            manifest["worker_contract"]["max_semantic_model_calls_per_task"], 1
        )
        self.assertEqual(manifest["worker_contract"]["failure_result_proof_fields"], [])
        self.assertFalse(manifest["worker_contract"]["per_record_semantic_call_loop_allowed"])

    def test_review_core_splits_failed_subset_and_merges_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            segments = [review_segment(f"fixture-{index}") for index in range(4)]
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                pass_kind="review",
                max_records=4,
                max_workers=1,
            )
            first = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                usage_event_id="review-root-start",
                input_tokens=100,
            )
            self.assertEqual(first["action"], "dispatch_isolated_wave_relay")
            task_rows = [
                json.loads(line)
                for line in (tasks / "task-0001.jsonl").read_text().splitlines()
            ]
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success" if index < 2 else "refused",
                        "text": "T" if index < 2 else "",
                    }
                    for index, row in enumerate(task_rows)
                ],
            )
            split_step = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                usage_event_id="review-root-finish",
                input_tokens=200,
            )
            relay = json.loads((root / split_step["relay"]["dispatch"]).read_text())
            self.assertEqual(len(relay["task_bindings"]), 1)
            binding = relay["task_bindings"][0]
            child_rows = [
                json.loads(line)
                for line in (root / binding["task"]).read_text().splitlines()
            ]
            self._write_rows(
                root / binding["result"],
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success",
                        "text": "RECOVERED",
                    }
                    for row in child_rows
                ],
            )
            completed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                usage_event_id="review-child-finish",
                input_tokens=50,
            )

            merged = merge_native_pass(
                root,
                segments,
                root / "merged.jsonl",
                manifest_path=tasks / "manifest.json",
            )

        self.assertEqual(split_step["action"], "dispatch_isolated_wave_relay")
        self.assertEqual(split_step["review_split"]["depth"], 1)
        self.assertEqual(split_step["review_split"]["failed_records"], 2)
        self.assertEqual(split_step["usage"]["input_tokens"], 300)
        self.assertEqual([row["target_id"] for row in child_rows], ["fixture-2", "fixture-3"])
        self.assertEqual(completed["action"], "aggregate_completed_pass")
        self.assertEqual(completed["usage"]["input_tokens"], 350)
        self.assertEqual(completed["usage"]["events"], 3)
        self.assertTrue(completed["review_split"]["chain_complete"])
        self.assertEqual(merged["success"], 4)
        self.assertEqual(merged["failed"], 0)
        self.assertEqual(merged["imported_shards"], 2)
        self.assertTrue(merged["review_split_complete"])

    def test_review_single_failure_is_terminal_without_reprocessing_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            segments = [review_segment(f"fixture-{index}") for index in range(4)]
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                pass_kind="review",
                max_records=4,
                max_workers=1,
            )
            native_control_step(root, tasks / "manifest.json", results)
            task_rows = [
                json.loads(line)
                for line in (tasks / "task-0001.jsonl").read_text().splitlines()
            ]
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success" if index < 3 else "refused",
                        "text": "T" if index < 3 else "",
                    }
                    for index, row in enumerate(task_rows)
                ],
            )
            completed = native_control_step(root, tasks / "manifest.json", results)
            merged_path = root / "merged.jsonl"
            merged = merge_native_pass(
                root,
                segments,
                merged_path,
                manifest_path=tasks / "manifest.json",
            )
            rows = [json.loads(line) for line in merged_path.read_text().splitlines()]

        self.assertEqual(completed["action"], "aggregate_completed_pass")
        self.assertTrue(completed["review_split"]["chain_complete"])
        self.assertEqual(completed["review_split"]["failed_records"], 1)
        self.assertEqual(completed["imported_wave"]["success"], 3)
        self.assertEqual(completed["imported_wave"]["failed"], 1)
        self.assertEqual(merged["success"], 3)
        self.assertEqual(rows[0]["status"], "success")
        self.assertEqual(rows[1]["status"], "success")
        self.assertEqual(rows[2]["status"], "success")
        self.assertEqual(rows[3]["status"], "refused")

    def test_review_split_honors_explicit_record_amplification_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            segments = [review_segment(f"fixture-{index}") for index in range(4)]
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                pass_kind="review",
                route_binding={"provider": "native-luna", "attempt": 1},
                max_records=4,
                max_workers=8,
                review_split_max_record_amplification=2.0,
            )

            root_step = native_control_step(root, tasks / "manifest.json", results)
            root_relay = json.loads((root / root_step["relay"]["dispatch"]).read_text())
            for binding in root_relay["task_bindings"]:
                rows = [
                    json.loads(line)
                    for line in (root / binding["task"]).read_text().splitlines()
                ]
                self._write_rows(
                    root / binding["result"],
                    [
                        {"target_id": row["target_id"], "status": "refused", "text": "", "provider": "native-luna"}
                        for row in rows
                    ],
                )

            child_step = native_control_step(root, tasks / "manifest.json", results)
            child_relay = json.loads(
                (root / child_step["relay"]["dispatch"]).read_text()
            )
            for binding in child_relay["task_bindings"]:
                rows = [
                    json.loads(line)
                    for line in (root / binding["task"]).read_text().splitlines()
                ]
                self._write_rows(
                    root / binding["result"],
                    [
                        {"target_id": row["target_id"], "status": "refused", "text": "", "provider": "native-luna"}
                        for row in rows
                    ],
                )

            completed = native_control_step(root, tasks / "manifest.json", results)

        self.assertEqual(completed["action"], "aggregate_completed_pass")
        self.assertTrue(completed["review_split"]["chain_complete"])
        self.assertEqual(completed["review_split"]["record_attempts"], 8)
        self.assertEqual(
            completed["review_split"]["record_amplification_ratio"], 2.0
        )
        self.assertEqual(
            completed["review_split"]["terminal_reason"],
            "record_amplification_limit",
        )

    def test_review_split_rejects_changed_failed_subset_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            segments = [review_segment(f"fixture-{index}") for index in range(4)]
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                pass_kind="review",
                max_records=4,
                max_workers=1,
            )
            first = native_control_step(root, tasks / "manifest.json", results)
            relay = json.loads((root / first["relay"]["dispatch"]).read_text())
            binding = relay["task_bindings"][0]
            parent_rows = [
                json.loads(line)
                for line in (root / binding["task"]).read_text().splitlines()
            ]
            self._write_rows(
                root / binding["result"],
                [
                    {
                        "target_id": row["target_id"],
                        "status": "refused",
                        "text": "",
                    }
                    for row in parent_rows
                ],
            )
            child_step = native_control_step(root, tasks / "manifest.json", results)
            child_relay = json.loads(
                (root / child_step["relay"]["dispatch"]).read_text()
            )
            child_binding = child_relay["task_bindings"][0]
            child_task = root / child_binding["task"]
            child_rows = [
                json.loads(line) for line in child_task.read_text().splitlines()
            ]
            self._write_rows(child_task, reversed(child_rows))
            child_manifest_path = root / child_relay["manifest"]
            child_manifest = json.loads(child_manifest_path.read_text())
            child_manifest["tasks"][0]["sha256"] = hashlib.sha256(
                child_task.read_bytes()
            ).hexdigest()
            child_manifest["tasks"][0]["size"] = child_task.stat().st_size
            child_manifest_path.write_text(
                json.dumps(child_manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ValueError, "E_NATIVE_REVIEW_SPLIT_STATE_INVALID"
            ):
                native_control_step(root, tasks / "manifest.json", results)

    def test_review_one_record_task_bound_routes_failures_without_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            segments = [review_segment(f"fixture-{index}") for index in range(2)]
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                pass_kind="review",
                max_records=1,
                max_workers=2,
            )
            native_control_step(root, tasks / "manifest.json", results)
            for task_path in sorted(tasks.glob("task-*.jsonl")):
                row = json.loads(task_path.read_text().splitlines()[0])
                self._write_rows(
                    results / task_path.name,
                    [
                        {
                            "target_id": row["target_id"],
                            "status": "refused",
                            "text": "",
                        }
                    ],
                )
            completed = native_control_step(root, tasks / "manifest.json", results)

        self.assertEqual(completed["action"], "aggregate_completed_pass")
        self.assertEqual(completed["review_split"]["depth"], 0)
        self.assertEqual(completed["review_split"]["failed_records"], 2)
        self.assertTrue(completed["review_split"]["chain_complete"])

    def test_review_relay_ended_worker_is_operational_failure_not_invalid_wave(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            segments = [review_segment(f"fixture-{index}") for index in range(2)]
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                pass_kind="review",
                max_records=3,
                max_workers=1,
            )
            step = native_control_step(root, tasks / "manifest.json", results)
            dispatch = root / step["relay"]["dispatch"]
            first = json.loads(
                (tasks / "task-0001.jsonl").read_text().splitlines()[0]
            )
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": first["target_id"],
                        "status": "success",
                        "text": "T",
                    }
                ],
            )
            seal_native_wave_relay(
                root,
                dispatch,
                ended_tasks=("task-0001.jsonl",),
            )
            completed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )
            merged_path = root / "merged.jsonl"
            merged = merge_native_pass(
                root,
                segments,
                merged_path,
                manifest_path=tasks / "manifest.json",
            )
            rows = [json.loads(line) for line in merged_path.read_text().splitlines()]

        self.assertEqual(completed["action"], "aggregate_completed_pass")
        self.assertEqual(completed["imported_wave"]["success"], 1)
        self.assertEqual(completed["imported_wave"]["failed"], 1)
        self.assertEqual(merged["success"], 1)
        self.assertEqual(rows[0]["status"], "success")
        self.assertEqual(
            [row["issues"] for row in rows[1:]],
            [["worker_result_missing_target"]],
        )

    def test_native_step_hashes_only_the_selected_wave_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                [Segment(f"fixture-{index}", "S") for index in range(20)],
                tasks,
                max_records=1,
                max_workers=1,
            )
            from game_l10n import native_pass as native_module

            with patch.object(
                native_module,
                "_file_sha256",
                wraps=native_module._file_sha256,
            ) as digest:
                step = native_control_step(root, tasks / "manifest.json", root / "results")

        self.assertEqual(step["action"], "dispatch_isolated_wave_relay")
        self.assertEqual(digest.call_count, 1)


    def _prepare_optional_wave(self, root: Path, *, slots: int = 1):
        source = root / "source.jsonl"
        self._write_rows(source, [
            asdict(Segment("fixture-label", "SYNTHETIC_LABEL")),
            *(asdict(optional_slot_fixture(target_id=f"fixture-slot-{index}"))
              for index in range(slots)),
        ])
        segments = read_segments(source)
        tasks = root / "tasks"
        prepare_native_tasks(
            root, source, segments, tasks, max_records=1, max_workers=slots + 1
        )
        results = root / "results"
        results.mkdir()
        for task in tasks.glob("task-*.jsonl"):
            rows = [json.loads(line) for line in task.read_text().splitlines()]
            self._write_rows(results / task.name, [{
                "target_id": row["target_id"], "status": "success",
                "text": "TARGET_LABEL" if row["target_id"] == "fixture-label" else "",
            } for row in rows])
        return source, segments, tasks, results

    def test_unbound_manual_shard_merge_rejects_empty_even_with_slot_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shard = root / ".game-l10n/native/shards/manual.jsonl"
            shard.parent.mkdir(parents=True)
            segment = optional_slot_fixture()
            self._write_rows(shard, [{
                "target_id": segment.id, "status": "success", "text": "",
            }])
            output = root / "merged.jsonl"
            with self.assertRaisesRegex(ValueError, "without text"):
                merge_native_pass(root, [segment], output)
            self.assertFalse(output.exists())

    def test_optional_wave_rejects_malformed_source_paths_with_fixed_error(self) -> None:
        missing = object()
        for value in (missing, None, 1, [], {}, "", ".", "missing.jsonl", "../outside.jsonl", "/outside.jsonl", "bad\0path"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _, _, tasks, results = self._prepare_optional_wave(root)
                manifest_path = tasks / "manifest.json"
                manifest = json.loads(manifest_path.read_text())
                if value is missing:
                    del manifest["source_artifact"]
                else:
                    manifest["source_artifact"] = value
                manifest_path.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "^E_NATIVE_WAVE_RESULT_INVALID:"):
                    import_native_wave(root, manifest_path, results, 1)
                self.assertFalse((root / ".game-l10n/native/shards").exists())

    def test_multiple_empty_tasks_read_bound_source_once_per_wave_and_legacy_scan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _, tasks, results = self._prepare_optional_wave(root, slots=2)
            manifest_path = tasks / "manifest.json"
            with patch("game_l10n.formats.read_segments", wraps=read_segments) as reader:
                summary = import_native_wave(root, manifest_path, results, 1)
                reader.assert_called_once_with(source.resolve())
            self.assertEqual(summary["tasks"], 3)
            self.assertEqual(summary["success"], 3)
            # Simulate only the missing legacy receipt; retain imported shards.
            (root / summary["receipt"]).unlink()
            manifest = json.loads(manifest_path.read_text())
            with patch("game_l10n.formats.read_segments", wraps=read_segments) as reader:
                imported, count = _imported_native_waves(root, manifest_path, manifest)
                reader.assert_called_once_with(source.resolve())
            self.assertEqual(imported, [1])
            self.assertEqual(count, 3)
            self.assertTrue((root / summary["receipt"]).exists())

    def test_optional_wave_rejects_related_ids_absent_from_bound_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, segments, _, results = self._prepare_optional_wave(root)
            slot = segments[1]
            source.write_text(json.dumps(asdict(slot)) + "\n")
            tasks = root / "unbound-related-tasks"
            prepare_native_tasks(root, source, [slot], tasks)
            self._write_rows(results / "task-0001.jsonl", [{
                "target_id": slot.id, "status": "success", "text": "",
            }])
            manifest = json.loads((tasks / "manifest.json").read_text())
            with self.assertRaisesRegex(ValueError, "references an unbound target"):
                _validate_manifest_rows(root, manifest, [{
                    "target_id": slot.id, "status": "success", "text": "",
                }], bound_segments={})
            with self.assertRaisesRegex(ValueError, "^E_NATIVE_WAVE_RESULT_INVALID:"):
                import_native_wave(root, tasks / "manifest.json", results, 1)
            self.assertFalse((root / ".game-l10n/native/shards").exists())

    def test_result_owned_empty_authority_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = root / "result.jsonl"
            self._write_rows(result, [{
                "target_id": "fixture-slot", "status": "success", "text": "",
                "allow_empty": True,
                "ui_empty_target": optional_slot_fixture().metadata["ui_empty_target"],
            }])
            with self.assertRaisesRegex(ValueError, "without text"):
                import_native_shard(root, result, "fixture")

    def test_optional_empty_wave_joins_bound_source_and_merges_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, segments, tasks, results = self._prepare_optional_wave(root)
            summary = import_native_wave(root, tasks / "manifest.json", results, 1)
            self.assertEqual(summary["success"], 2)
            output = root / "merged.jsonl"
            merge_native_pass(root, segments, output, manifest_path=tasks / "manifest.json")
            row = json.loads(output.read_text().splitlines()[1])
            self.assertEqual(row["text"], "")
            self.assertEqual(row["candidate_generation"], 1)
            self.assertTrue(row["candidate_digest"])
            # Import and merge retain candidate state; neither claims review.
            self.assertNotIn("reviewer", row)
            self.assertNotEqual(row["status"], "reviewed")

    def test_terminal_receipt_preserves_source_authorized_empty_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, _, tasks, prepared = self._prepare_optional_wave(root)
            results = root / "active-results"
            first = native_control_step(
                root, tasks / "manifest.json", results, require_relay_receipt=True,
            )
            originals = {}
            for result in prepared.glob("task-*.jsonl"):
                originals[result.name] = result.read_bytes()
                (results / result.name).write_bytes(originals[result.name])
            seal_native_wave_relay(root, root / first["relay"]["dispatch"], relay_ended=True)
            completed = native_control_step(
                root, tasks / "manifest.json", results, require_relay_receipt=True,
            )
            self.assertEqual(completed["action"], "aggregate_completed_pass")
            self.assertEqual(completed["imported_wave"]["success"], 2)
            for name, original in originals.items():
                self.assertEqual((results / name).read_bytes(), original)
            self.assertFalse(list(results.glob("*.ended-original-*")))

    def test_optional_empty_wave_rejects_changed_inventory_before_any_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, segments, tasks, results = self._prepare_optional_wave(root)
            changed = asdict(segments[1])
            changed["source"] = "SOURCE_CHANGED"
            self._write_rows(source, [asdict(segments[0]), changed])
            with self.assertRaisesRegex(ValueError, "invalid"):
                import_native_wave(root, tasks / "manifest.json", results, 1)
            self.assertFalse((root / ".game-l10n/native/shards").exists())

    def _write_rows(self, path: Path, rows: list[dict]) -> None:
        write_semantic_result_rows(path, rows)

    def test_exclusive_shards_merge_in_source_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            second = root / "second.jsonl"
            first = root / "first.jsonl"
            self._write_rows(
                second,
                [{"target_id": "fixture-2", "status": "success", "text": "TARGET_2"}],
            )
            self._write_rows(
                first,
                [{"target_id": "fixture-1", "status": "refused", "text": ""}],
            )
            import_native_shard(root, second, "worker-2")
            import_native_shard(root, first, "worker-1")
            output = root / "merged.jsonl"
            summary = merge_native_pass(
                root,
                [Segment("fixture-1", "SOURCE_1"), Segment("fixture-2", "SOURCE_2")],
                output,
            )
            rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]

        self.assertTrue(summary["complete"])
        self.assertEqual([row["target_id"] for row in rows], ["fixture-1", "fixture-2"])
        self.assertEqual(rows[0]["status"], "refused")
        self.assertEqual(rows[1]["candidate_generation"], 1)
        self.assertTrue(rows[1]["candidate_digest"])

    def test_overlapping_shards_fail_instead_of_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, text in (("one", "TARGET_A"), ("two", "TARGET_B")):
                source = root / f"{name}.jsonl"
                self._write_rows(
                    source,
                    [{"target_id": "fixture-1", "status": "success", "text": text}],
                )
                import_native_shard(root, source, name)
            with self.assertRaisesRegex(ValueError, "overlap"):
                merge_native_pass(
                    root,
                    [Segment("fixture-1", "SOURCE")],
                    root / "merged.jsonl",
                )

    def test_wave_import_validates_all_results_then_manifest_merge_ignores_stale_shards(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [
                Segment(f"fixture-{index}", f"SOURCE_{index}") for index in range(4)
            ]
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                max_records=2,
                max_workers=2,
            )
            results = root / "results"
            results.mkdir()
            for number in (1, 2):
                task_path = tasks / f"task-{number:04d}.jsonl"
                task_rows = [
                    json.loads(line)
                    for line in task_path.read_text(encoding="utf-8").splitlines()
                ]
                self._write_rows(
                    results / task_path.name,
                    [
                        {
                            "target_id": row["target_id"],
                            "status": "success",
                            "text": f"TARGET_{row['ordinal']}",
                        }
                        for row in task_rows
                    ],
                )

            summary = import_native_wave(root, tasks / "manifest.json", results, 1)
            receipt = root / summary["receipt"]
            receipt_exists = receipt.is_file()
            stale = root / ".game-l10n" / "native" / "shards" / "stale.jsonl"
            self._write_rows(
                stale,
                [{"target_id": "not-in-source", "status": "success", "text": "STALE"}],
            )
            output = root / "merged.jsonl"
            merged = merge_native_pass(
                root,
                segments,
                output,
                manifest_path=tasks / "manifest.json",
            )
            rows = [
                json.loads(line)
                for line in output.read_text(encoding="utf-8").splitlines()
            ]
            from unittest.mock import patch
            from game_l10n.native_pass import _read_native_pass

            before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            with patch("game_l10n.native_pass.require_control_plane_ready", side_effect=RuntimeError("held")):
                inspected, inspected_summary = _read_native_pass(root, segments, manifest_path=tasks / "manifest.json")
                self.assertEqual(inspected, rows)
                self.assertEqual(inspected_summary, {k: v for k, v in merged.items() if k != "artifact"})
                with self.assertRaisesRegex(RuntimeError, "held"):
                    merge_native_pass(root, segments, root / "forbidden.jsonl", manifest_path=tasks / "manifest.json")
            self.assertEqual(before, {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()})

        self.assertEqual(summary["tasks"], 2)
        self.assertEqual(summary["records"], 4)
        self.assertEqual(summary["success"], 4)
        self.assertEqual(summary["failed"], 0)
        self.assertTrue(receipt_exists)
        self.assertNotIn("fixture-", json.dumps(summary))
        self.assertNotIn("TARGET_", json.dumps(summary))
        self.assertTrue(merged["manifest_bound"])
        self.assertEqual(merged["expected_shards"], 2)
        self.assertEqual(merged["imported_shards"], 2)
        self.assertTrue(merged["complete"])
        self.assertEqual(
            [row["target_id"] for row in rows],
            [f"fixture-{index}" for index in range(4)],
        )

    def test_wave_import_keeps_valid_peer_and_rejects_entire_invalid_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment(f"fixture-{index}", "SOURCE") for index in range(4)]
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                max_records=2,
                max_workers=2,
            )
            results = root / "results"
            results.mkdir()
            first_rows = [
                json.loads(line)
                for line in (tasks / "task-0001.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                    for row in first_rows
                ],
            )
            self._write_rows(
                results / "task-0002.jsonl",
                [
                    {
                        "target_id": "wrong-binding",
                        "status": "success",
                        "text": "TARGET",
                    }
                ],
            )

            with self.assertRaisesRegex(ValueError, "exclusive task binding"):
                import_native_wave(root, tasks / "manifest.json", results, 1)
            shard_root = root / ".game-l10n" / "native" / "shards"
            imported = list(shard_root.glob("*.jsonl")) if shard_root.exists() else []
            self.assertEqual(len(imported), 1)
            original = imported[0].read_bytes()
            partial = merge_native_pass(
                root, segments, root / "partial.jsonl", manifest_path=tasks / "manifest.json"
            )
            self.assertEqual(partial["records"], 2)
            self.assertFalse(partial["complete"])
            self.assertEqual(
                [json.loads(line)["target_id"] for line in original.splitlines()],
                ["fixture-0", "fixture-1"],
            )
            self._write_rows(results / "task-0002.jsonl", [
                {"target_id": s.id, "status": "success", "text": "TARGET"} for s in segments[2:]
            ])
            repaired = import_native_wave(root, tasks / "manifest.json", results, 1)
            self.assertEqual(repaired["success"], 4)
            self.assertEqual(imported[0].read_bytes(), original)
            self._write_rows(results / "task-0001.jsonl", [
                {"target_id": s.id, "status": "success", "text": "CHANGED"} for s in segments[:2]
            ])
            with self.assertRaisesRegex(ValueError, "E_NATIVE_IMPORTED_TASK_CHANGED"):
                import_native_wave(root, tasks / "manifest.json", results, 1)
            self.assertEqual(imported[0].read_bytes(), original)

    def test_review_tier_is_explicit_even_when_route_has_a_legacy_alias(self) -> None:
        from game_l10n.native_pass import _native_review_call_budget
        from game_l10n.native_review import collect_native_review
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            segments = [review_segment("line")]
            source.write_text(json.dumps(asdict(segments[0])) + "\n", encoding="utf-8")
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "review_triagers": ["native-luna"], "reviewers": ["native-luna"],
                "triage_max_workers": 17, "strong_max_workers": 3,
                "triage_max_calls": 1, "strong_max_calls": 5,
                "review_attempt_limits": {"native-luna": 4},
            }}))
            binding = {"provider": "native-luna", "model": "configured-model", "attempt": 1}
            with self.assertRaisesRegex(ValueError, "E_NATIVE_REVIEW_EVIDENCE_REQUIRED"):
                prepare_native_tasks(root, source, segments, root / "untriaged", pass_kind="review",
                                     review_tier="strong", route_binding=binding)
            triage_tasks = root / "triage-tasks"
            prepare_native_tasks(root, source, segments, triage_tasks, pass_kind="review",
                                 review_tier="triage", route_binding=binding)
            results = root / "triage-tasks-results"
            results.mkdir()
            write_semantic_result_rows(results / "task-0001.jsonl", [
                {"target_id": "line", "status": "success", "text": "REWRITE voice"},
            ])
            triage_manifest = triage_tasks / "manifest.json"
            import_native_wave(root, triage_manifest, results, 1)
            collect_native_review(root, source, triage_manifest, root / "triage", tier="triage")
            source = root / "triage/strong-input.jsonl"
            segments = read_segments(source)
            prepared = prepare_native_tasks(
                root, source, segments, root / "tasks",
                pass_kind="review", review_tier="strong", max_workers=128,
                route_binding=binding,
            )
            manifest = json.loads((root / "tasks/manifest.json").read_text())
            self.assertEqual(prepared["max_workers"], 3)
            self.assertEqual(manifest["execution_contract"]["review_tier"], "strong")
            self.assertEqual(_native_review_call_budget(root, root / "tasks/manifest.json", manifest), 4)
            original = (root / "tasks/manifest.json").read_bytes()
            with self.assertRaisesRegex(ValueError, "E_NATIVE_TASK_MANIFEST_IMMUTABLE"):
                prepare_native_tasks(
                    root, source, segments, root / "tasks",
                    pass_kind="review", review_tier="strong", max_workers=128,
                    route_binding=binding,
                    review_split_max_depth=24,
                )
            self.assertEqual((root / "tasks/manifest.json").read_bytes(), original)


    def test_translation_route_binding_rejects_a_result_from_another_model(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            results.mkdir()
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE")],
                tasks,
                route_binding={"provider": "native-sol", "attempt": 2},
            )
            manifest = json.loads((tasks / "manifest.json").read_text())
            self.assertEqual(
                manifest["route_binding"],
                {"provider": "native-sol", "model": FIXTURE_MODEL, "attempt": 2},
            )
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": "fixture-1",
                        "status": "success",
                        "text": "TARGET",
                        "provider": "native-luna",
                    }
                ],
            )

            with self.assertRaisesRegex(ValueError, "^E_NATIVE_WAVE_RESULT_INVALID:"):
                import_native_wave(root, tasks / "manifest.json", results, 1)
            self.assertFalse((root / ".game-l10n/native/shards").exists())

            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": "fixture-1",
                        "status": "success",
                        "text": "TARGET",
                        "provider": "native-sol",
                    }
                ],
            )

            summary = import_native_wave(
                root, tasks / "manifest.json", results, 1
            )

        self.assertEqual(summary["success"], 1)
        self.assertEqual(summary["failed"], 0)


    def test_native_tasks_are_exclusive_and_cached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment(f"fixture-{index}", f"SOURCE_{index}") for index in range(5)]
            output = root / "fixture-tasks"
            first = prepare_native_tasks(root, source, segments, output, max_records=2)
            second = prepare_native_tasks(root, source, segments, output, max_records=2)
            task_rows = [
                json.loads(line)
                for task in sorted(output.glob("task-*.jsonl"))
                for line in task.read_text(encoding="utf-8").splitlines()
            ]
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))

        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(first["tasks"], 3)
        self.assertEqual(first["task_payload_schema"], "parr0t.native-task-payload.v1")
        self.assertEqual([row["target_id"] for row in task_rows], [f"fixture-{index}" for index in range(5)])
        self.assertEqual([row["ordinal"] for row in task_rows], list(range(5)))
        self.assertEqual(
            [row["segment"]["source"] for row in task_rows],
            [f"SOURCE_{index}" for index in range(5)],
        )
        self.assertEqual(
            [row["segment"]["id"] for row in task_rows],
            [row["target_id"] for row in task_rows],
        )
        self.assertEqual(manifest["language_binding"]["target_language"], "ko")
        self.assertEqual(
            manifest["result_contract"]["canonical_fields"],
            [
                "target_id",
                "status",
                "text",
                "provider",
                "issues",
                "content_provenance",
            ],
        )
        self.assertFalse(
            manifest["result_contract"]["alternate_text_fields_allowed"]
        )
        self.assertTrue(
            all(row["language_binding"] == manifest["language_binding"] for row in task_rows)
        )

    def test_legacy_v5_id_only_manifest_remains_readable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment("fixture-1", "SOURCE")]
            tasks = root / "tasks"
            prepare_native_tasks(root, source, segments, tasks)
            manifest_path = tasks / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["version"] = 5
            task_path = tasks / manifest["tasks"][0]["file"]
            rows = [
                {
                    "target_id": row["target_id"],
                    "ordinal": row["ordinal"],
                }
                for row in (
                    json.loads(line)
                    for line in task_path.read_text(encoding="utf-8").splitlines()
                )
            ]
            self._write_rows(task_path, rows)
            manifest["tasks"][0]["sha256"] = hashlib.sha256(
                task_path.read_bytes()
            ).hexdigest()
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            summary = merge_native_pass(
                root,
                segments,
                root / "merged.jsonl",
                manifest_path=manifest_path,
            )

        self.assertFalse(summary["complete"])

    def test_native_tasks_bound_fresh_workers_by_records_and_material(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [
                Segment(f"fixture-{index}", "S" * 700)
                for index in range(3)
            ]
            output = root / "fixture-tasks"
            summary = prepare_native_tasks(
                root,
                source,
                segments,
                output,
                max_records=32,
                max_material_tokens=300,
            )
            manifest = json.loads(
                (output / "manifest.json").read_text(encoding="utf-8")
            )

        self.assertEqual(summary["tasks"], 3)
        self.assertTrue(summary["fresh_worker_per_task"])
        self.assertEqual(summary["history_mode"], "none")
        self.assertEqual(manifest["version"], 7)
        self.assertEqual(
            manifest["task_payload_schema"],
            "parr0t.native-task-payload.v1",
        )
        self.assertEqual(manifest["min_records"], 8)
        self.assertEqual(manifest["max_material_tokens"], 300)
        self.assertEqual(manifest["max_workers"], 8)
        self.assertEqual(
            [(task["wave"], task["slot"]) for task in manifest["tasks"]],
            [(1, 1), (1, 2), (1, 3)],
        )
        self.assertEqual(manifest["worker_contract"]["max_followup_tasks"], 0)
        self.assertEqual(manifest["worker_contract"]["max_agent_depth"], 1)
        self.assertFalse(manifest["worker_contract"]["delegation_allowed"])
        self.assertTrue(
            manifest["worker_contract"]["task_payload_contains_bound_segments"]
        )
        self.assertEqual(
            manifest["worker_contract"]["full_source_artifact_access"],
            "validation_only",
        )
        self.assertFalse(
            manifest["worker_contract"]["model_controller_role_allowed"]
        )
        self.assertEqual(
            manifest["worker_contract"]["max_semantic_model_calls_per_task"], 1
        )
        self.assertFalse(
            manifest["worker_contract"]["per_record_semantic_call_loop_allowed"]
        )
        self.assertTrue(
            manifest["worker_contract"]["single_batched_result_required"]
        )
        self.assertEqual(
            manifest["worker_contract"]["max_parent_progress_messages"], 0
        )
        self.assertEqual(manifest["worker_contract"]["parent_result"], "metadata_only")
        self.assertEqual(
            manifest["worker_contract"]["control_envelope_schema"],
            "parr0t.control-envelope.v2",
        )
        self.assertEqual(
            manifest["worker_contract"]["worker_final_response"],
            "workspace_relative_envelope_path_only",
        )
        self.assertFalse(manifest["worker_contract"]["free_form_parent_response_allowed"])
        self.assertEqual(
            manifest["detail_contract"]["schema"],
            "parr0t.detail-contract.v1",
        )
        self.assertEqual(
            manifest["detail_contract"]["authority"], "supplemental_only"
        )
        self.assertFalse(
            manifest["detail_contract"]["free_form_execution_contract_allowed"]
        )
        self.assertTrue(manifest["contract_fingerprint"])
        self.assertEqual(
            manifest["execution_contract"]["strategy"],
            "bounded_slot_queue",
        )
        self.assertFalse(
            manifest["execution_contract"]["job_local_controller_allowed"]
        )
        self.assertFalse(
            manifest["execution_contract"]["model_controller_allowed"]
        )
        self.assertFalse(
            manifest["execution_contract"]["worker_delegation_allowed"]
        )
        self.assertEqual(manifest["execution_contract"]["max_agent_depth"], 2)
        self.assertFalse(
            manifest["execution_contract"]["root_direct_semantic_worker_allowed"]
        )
        self.assertEqual(
            manifest["execution_contract"]["root_dispatch_role"],
            "isolated_wave_relay",
        )
        self.assertTrue(
            manifest["execution_contract"]["relay_delegation_allowed"]
        )
        self.assertFalse(
            manifest["execution_contract"]["relay_model_controller_allowed"]
        )
        self.assertEqual(
            manifest["execution_contract"]["orchestration_owner"],
            "deterministic_core_via_isolated_wave_relay",
        )
        self.assertFalse(
            manifest["execution_contract"]["control_turn_budget_user_approved"]
        )
        self.assertIsNone(
            manifest["execution_contract"]["max_root_model_calls_per_wave"]
        )
        self.assertIsNone(
            manifest["execution_contract"]["max_root_model_calls_per_turn"]
        )
        self.assertIsNone(
            manifest["execution_contract"]["max_root_input_tokens_per_turn"]
        )
        self.assertEqual(
            manifest["execution_contract"]["budget_exhaustion_action"],
            "continue_until_terminal_or_actionable_blocker",
        )
        self.assertFalse(
            manifest["execution_contract"]["self_inferred_control_turn_limit_allowed"]
        )
        self.assertFalse(
            manifest["execution_contract"]["automatic_root_turn_restart_allowed"]
        )
        self.assertEqual(
            manifest["execution_contract"]["progress_reporting"],
            "completion_checkpoint_or_blocker_only",
        )
        self.assertEqual(
            manifest["execution_contract"]["max_root_progress_messages_per_wave"],
            0,
        )
        self.assertTrue(
            all(task["records"] == 1 for task in manifest["tasks"])
        )

    def test_control_turn_budget_requires_explicit_user_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment("fixture", "SOURCE")]

            with self.assertRaisesRegex(ValueError, "explicit user approval"):
                prepare_native_tasks(
                    root,
                    source,
                    segments,
                    root / "unapproved",
                    max_root_model_calls_per_turn=20,
                )

            tasks = root / "approved"
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                max_root_model_calls_per_wave=8,
                max_root_model_calls_per_turn=20,
                max_root_input_tokens_per_turn=100_000,
                control_turn_budget_user_approved=True,
            )
            manifest = json.loads(
                (tasks / "manifest.json").read_text(encoding="utf-8")
            )

        contract = manifest["execution_contract"]
        self.assertTrue(contract["control_turn_budget_user_approved"])
        self.assertEqual(contract["max_root_model_calls_per_wave"], 8)
        self.assertEqual(contract["max_root_model_calls_per_turn"], 20)
        self.assertEqual(contract["max_root_input_tokens_per_turn"], 100_000)
        self.assertEqual(
            contract["budget_exhaustion_action"], "checkpoint_and_return_control"
        )

    def test_bulk_pass_does_not_infer_a_limit_from_inventory_size(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment(f"fixture-{index}", "SOURCE") for index in range(4)]
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                max_records=2,
                max_workers=1,
            )
            manifest = json.loads(
                (tasks / "manifest.json").read_text(encoding="utf-8")
            )
            results = root / "results"
            results.mkdir()
            second_rows = [
                json.loads(line)
                for line in (tasks / "task-0002.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            self._write_rows(
                results / "task-0002.jsonl",
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                    for row in second_rows
                ],
            )

            summary = import_native_wave(root, tasks / "manifest.json", results, 2)

        self.assertFalse(manifest["execution_contract"]["bulk_budget_gate"]["active"])
        self.assertFalse(
            manifest["execution_contract"]["bulk_budget_gate"]["user_approved"]
        )
        self.assertTrue(all(task["dispatch_authorized"] for task in manifest["tasks"]))
        self.assertEqual(summary["wave"], 2)
        self.assertEqual(summary["records"], 2)

    def test_changed_detail_contract_is_rejected_before_import(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE")],
                tasks,
            )
            manifest_path = tasks / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["detail_contract"]["per_record_semantic_call_loop_allowed"] = True
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            results = root / "results"
            results.mkdir()

            with self.assertRaisesRegex(ValueError, "E_DETAIL_CONTRACT_CONFLICT"):
                import_native_wave(root, manifest_path, results, 1)

    def test_positive_worker_counts_above_old_ceiling_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            summary = prepare_native_tasks(
                root, source, [Segment("line", "S")], root / "tasks", max_workers=128
            )
            self.assertEqual(summary["max_workers"], 128)

    def test_exact_model_worker_limit_packs_new_waves_without_widening_other_models(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            (root / "game-l10n.json").write_text(json.dumps({"routing": {
                "max_workers": 8, "native_model_max_workers": {"fixture/qwen": 20},
            }}), encoding="utf-8")
            segments = [Segment(f"line-{i}", f"Source {i}") for i in range(21)]
            for name, model, requested, expected in (
                ("qwen-default", "fixture/qwen", None, [20, 1]),
                ("qwen-at-most-twenty", "fixture/qwen", 25, [20, 1]),
                ("qwen-narrower", "fixture/qwen", 4, [4, 4, 4, 4, 4, 1]),
                ("other-model", "fixture/luna", None, [8, 8, 5]),
            ):
                with self.subTest(name=name):
                    output = root / name
                    prepare_native_tasks(root, source, segments, output, max_records=1, max_workers=requested,
                                         route_binding={"provider": FIXTURE_ROUTE, "model": model, "attempt": 1})
                    tasks = json.loads((output / "manifest.json").read_text(encoding="utf-8"))["tasks"]
                    self.assertEqual([task["wave"] for task in tasks],
                                     [wave for wave, width in enumerate(expected, 1) for _ in range(width)])

    def test_small_residual_pass_uses_one_direct_task_without_controller(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            output = root / "fixture-tasks"
            summary = prepare_native_tasks(
                root,
                source,
                [Segment(f"fixture-{index}", f"SOURCE_{index}") for index in range(4)],
                output,
                max_records=32,
            )

        contract = summary["execution_contract"]
        self.assertEqual(summary["tasks"], 1)
        self.assertEqual(contract["strategy"], "direct_single_task")
        self.assertFalse(contract["job_local_controller_allowed"])
        self.assertFalse(contract["task_replanning_allowed"])
        self.assertFalse(contract["new_proof_layers_allowed"])
        self.assertEqual(
            contract["capacity_failure_action"],
            "defer_task_and_end_worker_attempt",
        )

    def test_small_tail_is_rebalanced_instead_of_creating_one_record_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture-source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            output = root / "fixture-tasks"
            summary = prepare_native_tasks(
                root,
                source,
                [Segment(f"fixture-{index}", "S") for index in range(65)],
                output,
                max_records=64,
                min_records=8,
                max_material_tokens=1_000_000,
            )
            manifest = json.loads(
                (output / "manifest.json").read_text(encoding="utf-8")
            )

        self.assertEqual(summary["tasks"], 2)
        self.assertEqual(
            [task["records"] for task in manifest["tasks"]],
            [32, 33],
        )

    def test_native_control_step_dispatches_imports_and_advances_one_wave(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment(f"fixture-{index}", "SOURCE") for index in range(4)]
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                max_records=2,
                max_workers=1,
            )

            first = native_control_step(root, tasks / "manifest.json", results)
            self.assertEqual(first["action"], "dispatch_isolated_wave_relay")
            self.assertEqual(first["wave"], 1)
            self.assertNotIn("tasks", first)
            self.assertEqual(first["relay"]["role"], "isolated_wave_relay")
            self.assertEqual(first["relay"]["tasks"], 1)
            relay_path = root / first["relay"]["dispatch"]
            relay = json.loads(relay_path.read_text(encoding="utf-8"))
            self.assertEqual(relay["schema"], "parr0t.native-wave-relay.v1")
            self.assertEqual(relay["dispatch_revision"], 2)
            self.assertEqual(len(relay["task_bindings"]), 1)
            self.assertTrue(relay["relay_contract"]["relay_delegation_allowed"])
            self.assertTrue(relay["relay_contract"]["all_task_bindings_must_be_attempted_once"])
            self.assertFalse(relay["relay_contract"]["semantic_worker_delegation_allowed"])
            worker_message = relay["relay_contract"]["worker_message_template"].format(
                workspace=root, pass_kind=relay["pass_kind"],
                task=relay["task_bindings"][0]["task"],
                result=relay["task_bindings"][0]["result"],
                manifest=relay["manifest"],
            )
            self.assertIn(relay["manifest"], worker_message)
            self.assertIn(relay["task_bindings"][0]["result"], worker_message)
            self.assertFalse(
                relay["relay_contract"]["raw_child_response_forwarding_allowed"]
            )

            for number in (1, 2):
                task_path = tasks / f"task-{number:04d}.jsonl"
                rows = [
                    json.loads(line)
                    for line in task_path.read_text(encoding="utf-8").splitlines()
                ]
                self._write_rows(
                    results / task_path.name,
                    [
                        {
                            "target_id": row["target_id"],
                            "status": "success",
                            "text": "TARGET",
                        }
                        for row in rows
                    ],
                )
                step = native_control_step(
                    root,
                    tasks / "manifest.json",
                    results,
                    usage_event_id=f"wave-{number}",
                    input_tokens=100,
                )
                if number == 1:
                    self.assertEqual(step["action"], "dispatch_isolated_wave_relay")
                    self.assertEqual(step["wave"], 2)
                    self.assertEqual(step["imported_wave"]["wave"], 1)
                else:
                    self.assertEqual(step["action"], "aggregate_completed_pass")
                    self.assertEqual(step["wave"], 0)
                    self.assertEqual(step["imported_wave"]["wave"], 2)

        self.assertEqual(step["counts"]["imported_waves"], 2)
        self.assertEqual(step["usage"]["events"], 2)
        self.assertEqual(step["usage"]["input_tokens"], 200)
        self.assertTrue(step["usage"]["input_tokens_known"])
        self.assertEqual(step["usage"]["telemetry_status"], "measured")
        self.assertGreater(step["usage"]["estimated_material_tokens_imported"], 0)
        self.assertNotIn("SOURCE", json.dumps(step))
        self.assertNotIn("TARGET", json.dumps(step))

    def test_native_wave_relay_receipt_is_categorical_and_digest_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root, source, [Segment("fixture-1", "SOURCE")], tasks
            )
            step = native_control_step(root, tasks / "manifest.json", results)
            dispatch = root / step["relay"]["dispatch"]
            incomplete = seal_native_wave_relay(root, dispatch)
            task_row = json.loads(
                (tasks / "task-0001.jsonl").read_text(encoding="utf-8").splitlines()[0]
            )
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": task_row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                ],
            )
            complete = seal_native_wave_relay(root, dispatch)
            receipt = json.loads(
                (root / complete["receipt"]).read_text(encoding="utf-8")
            )

        self.assertEqual(incomplete["issue_codes"], ["E_NATIVE_WAVE_INCOMPLETE"])
        self.assertEqual(complete["issue_codes"], [])
        self.assertEqual(complete["counts"]["ready_tasks"], 1)
        self.assertEqual(
            receipt["schema"], "parr0t.native-wave-relay-receipt.v1"
        )
        self.assertNotIn("SOURCE", json.dumps(receipt))
        self.assertNotIn("TARGET", json.dumps(receipt))

    def test_compact_worker_view_seals_and_imports_the_original_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, tasks, results = root / "source.jsonl", root / "tasks", root / "results"
            segment = Segment("fixture-1", "SOURCE", metadata={
                "display_scope_evidence": {"provenance": "x" * 200_000},
            })
            source.write_text(json.dumps(asdict(segment)) + "\n", encoding="utf-8")
            prepare_native_tasks(root, source, [segment], tasks, max_material_tokens=80_000)
            manifest = tasks / "manifest.json"
            step = native_control_step(root, manifest, results)
            dispatch = root / step["relay"]["dispatch"]
            binding = json.loads(dispatch.read_text(encoding="utf-8"))["task_bindings"][0]
            view = root / binding["worker_view"]["file"]
            original_view = view.read_bytes()
            view.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "compact worker material changed"):
                seal_native_wave_relay(root, dispatch)
            view.write_bytes(original_view)
            self._write_rows(results / "task-0001.jsonl", [
                {"target_id": segment.id, "status": "success", "text": "TARGET"},
            ])
            sealed = seal_native_wave_relay(root, dispatch, relay_ended=True)
            self.assertEqual(sealed["counts"]["ready_tasks"], 1)
            self.assertEqual(native_control_step(root, manifest, results)["action"], "aggregate_completed_pass")

    def test_residual_pool_excludes_queued_surface_and_retains_other_imported_results(self) -> None:
        from hashlib import sha256
        from game_l10n.native_followup import _pool_residual_native_candidates

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, tasks, results = root / "source.jsonl", root / "tasks", root / "results"
            segments = [Segment("queued", "first"), Segment("duplicate", "first"), Segment("fresh", "second")]
            self._write_rows(source, [asdict(s) for s in segments])
            prepare_native_tasks(root, source, read_segments(source), tasks)
            manifest = tasks / "manifest.json"
            step = native_control_step(root, manifest, results)
            self._write_rows(results / "task-0001.jsonl", [
                {"target_id": s.id, "status": "success", "text": f"target {s.id}"} for s in segments
            ])
            seal_native_wave_relay(root, root / step["relay"]["dispatch"], relay_ended=True)
            native_control_step(root, manifest, results)
            excluded, output = root / "excluded.jsonl", root / "review.json"
            self._write_rows(excluded, [asdict(segments[0])])
            first = sha256(b"first").hexdigest()
            second = sha256(b"second").hexdigest()
            cohort = {"targets": {"queued": first, "duplicate": first, "fresh": second},
                      "surface_groups": {first: ["queued", "duplicate"], second: ["fresh"]}}
            report = _pool_residual_native_candidates(root, cohort, [manifest], [excluded], output)
            self.assertEqual((report["records"], report["already_queued"]), (1, 1))
            self.assertEqual([s.id for s in read_segments(output)], ["fresh"])

    def test_refusal_successor_excludes_success_errors_and_unstarted_waves(self) -> None:
        from game_l10n.native_operational_wave import prepare_translation_refusal_successor

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segments = [Segment(key, "Synthetic source") for key in ("okay", "refused", "error", "untouched")]
            source, tasks, results = root / "source.jsonl", root / "tasks", root / "results"
            source.write_text("".join(json.dumps(asdict(s)) + "\n" for s in segments), encoding="utf-8")
            prepare_native_tasks(root, source, segments, tasks, max_records=1, min_records=1, max_workers=3)
            manifest = tasks / "manifest.json"
            step = native_control_step(root, manifest, results)
            for i, (target, status, text) in enumerate((
                ("okay", "success", "Syn"), ("refused", "refused", ""), ("error", "error", ""),
            ), 1):
                self._write_rows(results / f"task-{i:04d}.jsonl", [
                    {"target_id": target, "status": status, "text": text},
                ])
            seal_native_wave_relay(root, root / step["relay"]["dispatch"], relay_ended=True)
            native_control_step(root, manifest, results)
            plan = [
                {"provider": FIXTURE_ROUTE, "model": FIXTURE_MODEL, "max_retries": 0},
                {"provider": "native-next", "model": "fixture-next", "max_retries": 0},
            ]
            successor = prepare_translation_refusal_successor(root, manifest, 1, plan)
            self.assertEqual(successor["successor"], {
                "provider": "native-next", "model": "fixture-next", "attempt": 1,
            })
            self.assertEqual([segment.id for segment in read_segments(root / successor["input"])], ["refused"])
            with self.assertRaisesRegex(ValueError, "WAVE_NOT_IMPORTED"):
                prepare_translation_refusal_successor(root, manifest, 2, plan)

    def test_output_repair_shrinks_only_sealed_output_failures_and_cannot_repeat_singletons(self) -> None:
        from game_l10n.native_operational_wave import prepare_translation_output_repair

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            segments = [Segment(key, "Synthetic source") for key in (
                "okay", "refused", "reported-error", "missing",
                "never-started-1", "never-started-2", "never-started-3", "never-started-4",
            )]
            source, tasks, results = root / "source.jsonl", root / "tasks", root / "results"
            self._write_rows(source, [asdict(segment) for segment in segments])
            prepare_native_tasks(root, source, segments, tasks, max_records=4, min_records=4, max_workers=1)
            manifest = tasks / "manifest.json"
            step = native_control_step(root, manifest, results)
            plan = [{"provider": FIXTURE_ROUTE, "model": FIXTURE_MODEL, "max_retries": 0}]
            with self.assertRaisesRegex(ValueError, "WAVE_NOT_IMPORTED"):
                prepare_translation_output_repair(root, manifest, 1, plan)
            self._write_rows(results / "task-0001.jsonl", [
                {"target_id": "okay", "status": "success", "text": "Translated"},
                {"target_id": "refused", "status": "refused", "text": ""},
                {"target_id": "reported-error", "status": "error", "text": ""},
            ])
            seal_native_wave_relay(root, root / step["relay"]["dispatch"], relay_ended=True)
            native_control_step(root, manifest, results)

            repair = prepare_translation_output_repair(root, manifest, 1, plan)
            self.assertEqual([segment.id for segment in read_segments(root / repair["input"])], ["missing"])
            self.assertEqual(repair["successor"], {"provider": FIXTURE_ROUTE, "model": FIXTURE_MODEL, "attempt": 1})
            self.assertEqual(repair["semantic_attempts_consumed"], 0)
            repaired_manifest = root / repair["manifest"]
            self.assertEqual(json.loads(repaired_manifest.read_bytes())["max_records"], 2)
            self.assertEqual(prepare_translation_output_repair(root, manifest, 1, plan)["manifest"], repair["manifest"])
            with self.assertRaisesRegex(ValueError, "WAVE_NOT_IMPORTED"):
                prepare_translation_output_repair(root, manifest, 2, plan)

            repaired_results = root / repair["results_dir"]
            repaired_step = native_control_step(root, repaired_manifest, repaired_results)
            seal_native_wave_relay(root, root / repaired_step["relay"]["dispatch"], relay_ended=True)
            native_control_step(root, repaired_manifest, repaired_results)
            held = prepare_translation_output_repair(root, repaired_manifest, 1, plan)
            self.assertEqual((held["status"], held["failed_targets"]), ("held_at_single_record", 1))
            self.assertNotIn("manifest", held)

    def test_native_wave_relay_records_ended_workers_without_overwriting_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE_1"), Segment("fixture-2", "SOURCE_2")],
                tasks,
                max_records=1,
                max_workers=2,
            )
            step = native_control_step(root, tasks / "manifest.json", results)
            dispatch = root / step["relay"]["dispatch"]
            first_row = json.loads(
                (tasks / "task-0001.jsonl").read_text(encoding="utf-8").splitlines()[0]
            )
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": first_row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                ],
            )

            sealed = seal_native_wave_relay(
                root,
                dispatch,
                ended_tasks=("task-0001.jsonl", "task-0002.jsonl"),
            )
            ended_rows = [
                json.loads(line)
                for line in (results / "task-0002.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            resumed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )

        self.assertEqual(sealed["counts"]["ready_tasks"], 2)
        self.assertEqual(sealed["counts"]["pending_tasks"], 0)
        self.assertEqual(sealed["ended_tasks_recorded"], 1)
        self.assertEqual(ended_rows[0]["target_id"], "fixture-2")
        self.assertEqual(ended_rows[0]["status"], "error")
        self.assertEqual(ended_rows[0]["text"], "")
        self.assertEqual(ended_rows[0]["issues"], ["worker_ended_without_result"])
        self.assertEqual(resumed["action"], "aggregate_completed_pass")
        self.assertEqual(resumed["imported_wave"]["success"], 1)
        self.assertEqual(resumed["imported_wave"]["failed"], 1)

    def test_native_wave_relay_terminal_seal_closes_every_missing_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE_1"), Segment("fixture-2", "SOURCE_2"),
                 Segment("fixture-3", "SOURCE_3"), Segment("fixture-4", "SOURCE_4")],
                tasks,
                max_records=1,
                max_workers=4,
            )
            step = native_control_step(root, tasks / "manifest.json", results)
            dispatch = root / step["relay"]["dispatch"]
            first_row = json.loads(
                (tasks / "task-0001.jsonl").read_text(encoding="utf-8").splitlines()[0]
            )
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": first_row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                ],
            )
            self._write_rows(results / "task-0003.jsonl", [{
                "target_id": "fixture-3", "status": "refused", "text": "",
            }])
            (results / "task-0004.jsonl").write_text(
                '[{"target_id":"fixture-4","status":"success","text":"SYNTHETIC"}]\n',
                encoding="utf-8",
            )

            sealed = seal_native_wave_relay(root, dispatch, relay_ended=True)
            resumed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )
            self.assertEqual(native_translation_failure_counts(root, (tasks / "manifest.json").resolve()), {
                "waves": 1, "records": 4,
                "counts": {"success": 1, "worker_ended_without_result": 1,
                           "fallback_required": 1, "worker_result_schema_invalid": 1},
                "latest_wave_rejected_task_shapes": {"json_array": 1},
            })

        self.assertEqual(sealed["counts"]["ready_tasks"], 4)
        self.assertEqual(sealed["counts"]["pending_tasks"], 0)
        self.assertEqual(sealed["ended_tasks_recorded"], 2)
        self.assertEqual(resumed["action"], "aggregate_completed_pass")
        self.assertEqual(resumed["imported_wave"]["success"], 1)
        self.assertEqual(resumed["imported_wave"]["failed"], 3)

    def test_native_wave_relay_seals_waves_wider_than_default_workers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment(f"fixture-{index}", f"SOURCE_{index}") for index in range(12)],
                tasks,
                max_records=1,
                min_records=1,
                max_workers=12,
            )
            step = native_control_step(root, tasks / "manifest.json", results)
            dispatch = root / step["relay"]["dispatch"]
            bindings = json.loads(dispatch.read_text(encoding="utf-8"))["task_bindings"]

            sealed = seal_native_wave_relay(root, dispatch, relay_ended=True)

        self.assertGreater(len(bindings), 8)
        self.assertEqual(sealed["ended_tasks_recorded"], len(bindings))

    def test_native_wave_relay_rejects_more_bindings_than_manifest_workers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            prepare_native_tasks(
                root, source, [Segment(f"fixture-{index}", f"SOURCE_{index}") for index in range(3)],
                tasks, max_records=1, min_records=1, max_workers=2,
            )
            step = native_control_step(root, tasks / "manifest.json", root / "results")
            dispatch = root / step["relay"]["dispatch"]
            payload = json.loads(dispatch.read_text(encoding="utf-8"))
            extra = dict(payload["task_bindings"][0], task="tasks/task-0003.jsonl")
            payload["task_bindings"].append(extra)
            unsigned = {key: value for key, value in payload.items() if key != "dispatch_fingerprint"}
            payload["dispatch_fingerprint"] = stable_hash(unsigned)
            dispatch.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "bound manifest is invalid"):
                seal_native_wave_relay(root, dispatch, relay_ended=True)

    def test_translation_batches_end_at_scene_change_once_mostly_full(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            scenes = ["fixture-a"] * 7 + ["fixture-b"] * 5
            prepare_native_tasks(
                root, source,
                [Segment(f"fixture-{i}", f"SOURCE_{i}", scene=scene) for i, scene in enumerate(scenes)],
                root / "tasks", max_records=8, min_records=1,
            )
            sizes = [
                len((root / "tasks" / task["file"]).read_text(encoding="utf-8").splitlines())
                for task in json.loads((root / "tasks" / "manifest.json").read_text(encoding="utf-8"))["tasks"]
            ]

        self.assertEqual(sizes, [7, 5])

    def test_translation_coalesces_small_scene_tail_when_two_minimum_batches_cannot_fit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            scenes = ["fixture-a"] * 6 + ["fixture-b"]
            segments = [Segment(f"fixture-{i}", f"SOURCE_{i}", scene=scene) for i, scene in enumerate(scenes)]
            output = root / "tasks"
            prepare_native_tasks(root, source, segments, output, max_records=8, min_records=4)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual([task["records"] for task in manifest["tasks"]], [7])
            task = output / manifest["tasks"][0]["file"]
            rows = [json.loads(line) for line in task.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["target_id"] for row in rows], [segment.id for segment in segments])

    def test_native_wave_relay_rejects_mixed_terminal_modes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(root, source, [Segment("fixture-1", "SOURCE")], tasks)
            step = native_control_step(root, tasks / "manifest.json", results)

            with self.assertRaisesRegex(ValueError, "mutually exclusive"):
                seal_native_wave_relay(
                    root,
                    root / step["relay"]["dispatch"],
                    ended_tasks=("task-0001.jsonl",),
                    relay_ended=True,
                )

    def test_native_wave_relay_rejects_unbound_ended_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(root, source, [Segment("fixture-1", "SOURCE")], tasks)
            step = native_control_step(root, tasks / "manifest.json", results)

            with self.assertRaisesRegex(ValueError, "ended task is not bound"):
                seal_native_wave_relay(
                    root,
                    root / step["relay"]["dispatch"],
                    ended_tasks=("task-9999.jsonl",),
                )

        self.assertFalse((results / "task-9999.jsonl").exists())

    def test_native_wave_relay_preserves_partial_success_and_fills_only_missing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [
                    Segment("fixture-1", "SOURCE_1"),
                    Segment("fixture-2", "SOURCE_2"),
                    Segment("fixture-3", "SOURCE_3"),
                ],
                tasks,
                max_records=3,
                max_workers=1,
            )
            step = native_control_step(root, tasks / "manifest.json", results)
            dispatch = root / step["relay"]["dispatch"]
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": "fixture-1",
                        "status": "success",
                        "text": "TARGET_1",
                    }
                ],
            )

            incomplete = seal_native_wave_relay(root, dispatch)
            sealed = seal_native_wave_relay(
                root,
                dispatch,
                ended_tasks=("task-0001.jsonl",),
            )
            rows = [
                json.loads(line)
                for line in (results / "task-0001.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]

        self.assertEqual(incomplete["counts"]["ready_tasks"], 0)
        self.assertEqual(incomplete["counts"]["pending_tasks"], 1)
        self.assertEqual(sealed["counts"]["ready_tasks"], 1)
        self.assertEqual(sealed["ended_tasks_recorded"], 1)
        self.assertEqual([row["target_id"] for row in rows], [
            "fixture-1",
            "fixture-2",
            "fixture-3",
        ])
        self.assertEqual(rows[0]["status"], "success")
        self.assertEqual(rows[0]["text"], "TARGET_1")
        self.assertEqual([row["status"] for row in rows[1:]], ["error", "error"])

    def test_cli_mode_requires_relay_receipt_before_wave_import(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root, source, [Segment("fixture-1", "SOURCE")], tasks
            )
            first = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )
            task_row = json.loads(
                (tasks / "task-0001.jsonl").read_text(encoding="utf-8").splitlines()[0]
            )
            self._write_rows(
                results / "task-0001.jsonl",
                [
                    {
                        "target_id": task_row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                ],
            )
            blocked = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )
            seal_native_wave_relay(root, root / first["relay"]["dispatch"])
            resumed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                require_relay_receipt=True,
            )

        self.assertEqual(blocked["action"], "wait_for_active_wave")
        self.assertEqual(blocked["issue_codes"], [])
        self.assertEqual(blocked["counts"]["imported_tasks"], 0)
        self.assertEqual(resumed["action"], "aggregate_completed_pass")

    def test_native_control_step_waits_for_owned_worker_without_invented_progress_cap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE")],
                tasks,
            )
            results = root / "results"

            first = native_control_step(root, tasks / "manifest.json", results)
            second = native_control_step(root, tasks / "manifest.json", results)

        self.assertEqual(first["action"], "dispatch_isolated_wave_relay")
        self.assertEqual(second["action"], "wait_for_active_wave")
        self.assertEqual(second["issue_codes"], [])

    def test_legacy_unapproved_root_limit_is_not_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment(f"fixture-{index}", "SOURCE") for index in range(14)],
                tasks,
                max_records=1,
                min_records=1,
                max_workers=20,
            )
            manifest_path = tasks / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            contract = manifest["execution_contract"]
            contract.pop("control_turn_budget_user_approved", None)
            contract["max_root_model_calls_per_wave"] = 12
            contract["max_root_model_calls_per_turn"] = 64
            contract["max_root_input_tokens_per_turn"] = 5_000_000
            contract["budget_exhaustion_action"] = "checkpoint_and_return_control"
            manifest["contract_fingerprint"] = stable_hash(
                {
                    "worker_contract": manifest["worker_contract"],
                    "detail_contract": manifest["detail_contract"],
                    "execution_contract": contract,
                    "result_contract": manifest["result_contract"],
                    "language_binding": manifest["language_binding"],
                    "route_binding": manifest["route_binding"],
                    "execution_namespace": manifest["execution_namespace"],
                }
            )
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2)
                + "\n",
                encoding="utf-8",
            )

            native_control_step(root, manifest_path, results)
            last = None
            for task in manifest["tasks"][:12]:
                task_row = json.loads(
                    (tasks / task["file"]).read_text(encoding="utf-8").splitlines()[0]
                )
                self._write_rows(
                    results / task["file"],
                    [
                        {
                            "target_id": task_row["target_id"],
                            "status": "success",
                            "text": "TARGET",
                        }
                    ],
                )
                last = native_control_step(root, manifest_path, results)

        self.assertEqual(last["action"], "wait_for_active_wave")
        self.assertNotIn("E_NATIVE_WAVE_CONTROL_LIMIT", last["issue_codes"])

    def test_explicit_user_root_wave_limit_is_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE"), Segment("fixture-2", "SOURCE")],
                tasks,
                max_records=1,
                min_records=1,
                max_workers=2,
                max_root_model_calls_per_wave=1,
                control_turn_budget_user_approved=True,
            )
            manifest = json.loads(
                (tasks / "manifest.json").read_text(encoding="utf-8")
            )
            native_control_step(root, tasks / "manifest.json", results)
            first_task = manifest["tasks"][0]
            first_row = json.loads(
                (tasks / first_task["file"])
                .read_text(encoding="utf-8")
                .splitlines()[0]
            )
            self._write_rows(
                results / first_task["file"],
                [
                    {
                        "target_id": first_row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                ],
            )
            stopped = native_control_step(root, tasks / "manifest.json", results)

        self.assertEqual(stopped["action"], "checkpoint_and_stop")
        self.assertEqual(stopped["issue_codes"], ["E_NATIVE_WAVE_CONTROL_LIMIT"])

    def test_native_control_step_normalizes_invalid_wave_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE")],
                tasks,
            )
            native_control_step(root, tasks / "manifest.json", results)
            self._write_rows(
                results / "task-0001.jsonl",
                [{"target_id": "wrong-target", "status": "success", "text": "TARGET"}],
            )
            stopped = native_control_step(root, tasks / "manifest.json", results)
            self._write_rows(
                results / "task-0001.jsonl",
                [{"target_id": "fixture-1", "status": "success", "text": "TARGET"}],
            )
            recovered = native_control_step(root, tasks / "manifest.json", results)

        self.assertEqual(stopped["action"], "checkpoint_and_stop")
        self.assertEqual(stopped["issue_codes"], ["E_NATIVE_WAVE_RESULT_INVALID"])
        self.assertNotIn("wrong-target", json.dumps(stopped))
        self.assertEqual(recovered["action"], "aggregate_completed_pass")

    def test_native_control_step_releases_legacy_inferred_pilot_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            segments = [Segment(f"fixture-{index}", "SOURCE") for index in range(4)]
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                segments,
                tasks,
                max_records=2,
                max_workers=1,
            )
            manifest_path = tasks / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            gate = manifest["execution_contract"]["bulk_budget_gate"]
            gate["active"] = True
            gate["pilot_waves_without_approved_budget"] = 1
            gate["missing_budget_action"] = "checkpoint_and_request_user_limit"
            for task in manifest["tasks"]:
                task["dispatch_authorized"] = task["wave"] <= 1
            manifest["contract_fingerprint"] = stable_hash(
                {
                    "worker_contract": manifest["worker_contract"],
                    "detail_contract": manifest["detail_contract"],
                    "execution_contract": manifest["execution_contract"],
                    "result_contract": manifest["result_contract"],
                    "language_binding": manifest["language_binding"],
                    "route_binding": manifest["route_binding"],
                    "execution_namespace": manifest["execution_namespace"],
                }
            )
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            native_control_step(root, tasks / "manifest.json", results)
            task_path = tasks / "task-0001.jsonl"
            rows = [
                json.loads(line)
                for line in task_path.read_text(encoding="utf-8").splitlines()
            ]
            self._write_rows(
                results / task_path.name,
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                    for row in rows
                ],
            )
            resumed = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                usage_event_id="pilot",
                input_tokens=100,
            )

        self.assertEqual(resumed["action"], "dispatch_isolated_wave_relay")
        self.assertEqual(resumed["wave"], 2)
        self.assertEqual(resumed["counts"]["imported_waves"], 1)
        self.assertEqual(resumed["usage"]["input_tokens"], 100)
        self.assertEqual(resumed["issue_codes"], [])

    def test_v2_approved_state_preserves_existing_elapsed_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment("fixture-1", "SOURCE")],
                tasks,
                max_elapsed_minutes=1,
                max_input_tokens=1_000,
                provider_cost_unmetered=True,
                user_approved_budget=True,
            )
            first = native_control_step(root, tasks / "manifest.json", results)
            state_path = root / first["state"]
            legacy_state = json.loads(state_path.read_text(encoding="utf-8"))
            legacy_state["schema"] = "parr0t.native-control-state.v2"
            legacy_state.pop("budget_started_at_epoch")
            legacy_state["created_at_epoch"] -= 2 * 60
            state_path.write_text(
                json.dumps(legacy_state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            stopped = native_control_step(root, tasks / "manifest.json", results)

        self.assertEqual(stopped["action"], "checkpoint_and_stop")
        self.assertEqual(
            stopped["issue_codes"], ["E_NATIVE_ELAPSED_BUDGET_EXHAUSTED"]
        )
        self.assertGreaterEqual(stopped["usage"]["elapsed_minutes"], 2)

    def test_native_control_step_imports_completed_wave_before_budget_stop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text("fixture", encoding="utf-8")
            tasks = root / "tasks"
            results = root / "results"
            prepare_native_tasks(
                root,
                source,
                [Segment(f"fixture-{index}", "SOURCE") for index in range(4)],
                tasks,
                max_records=2,
                max_workers=1,
                max_elapsed_minutes=60,
                max_input_tokens=100,
                provider_cost_unmetered=True,
                user_approved_budget=True,
            )
            native_control_step(root, tasks / "manifest.json", results)
            task_path = tasks / "task-0001.jsonl"
            rows = [
                json.loads(line)
                for line in task_path.read_text(encoding="utf-8").splitlines()
            ]
            self._write_rows(
                results / task_path.name,
                [
                    {
                        "target_id": row["target_id"],
                        "status": "success",
                        "text": "TARGET",
                    }
                    for row in rows
                ],
            )
            stopped = native_control_step(
                root,
                tasks / "manifest.json",
                results,
                usage_event_id="wave-1",
                input_tokens=100,
            )

        self.assertEqual(stopped["action"], "checkpoint_and_stop")
        self.assertEqual(
            stopped["issue_codes"], ["E_NATIVE_INPUT_BUDGET_EXHAUSTED"]
        )
        self.assertEqual(stopped["counts"]["imported_waves"], 1)
        self.assertEqual(stopped["imported_wave"]["wave"], 1)

    def test_whitespace_only_success_loads_bound_segments_without_empty_string_row(self) -> None:
        from game_l10n.native_pass import _validate_manifest_rows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "source.jsonl"
            results = root / "results"
            segments = [Segment("syn-ws-1", " "), Segment("syn-txt-2", "SYNTHETIC")]
            self._write_rows(source, [asdict(s) for s in segments])
            tasks = root / "tasks"
            prepare_native_tasks(root, source, read_segments(source), tasks, max_records=2, max_workers=1)
            manifest = json.loads((tasks / "manifest.json").read_text(encoding="utf-8"))

            res_path = results / "task-0001.jsonl"
            self._write_rows(
                res_path,
                [
                    {"target_id": "syn-ws-1", "status": "success", "text": " "},
                    {"target_id": "syn-txt-2", "status": "success", "text": "SYNTHETIC_KO"},
                ],
            )
            stamped_ok = [json.loads(line) for line in res_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            bound_segments: dict[str, Segment] = {}
            validated = _validate_manifest_rows(
                root, manifest, stamped_ok, bound_segments=bound_segments
            )
            self.assertEqual(validated[0]["text"], " ")
            self.assertIn("syn-ws-1", bound_segments)

            # Without empty_target_allowed metadata, replacing whitespace-only source with "" still fails.
            bad_rows = [
                {**stamped_ok[0], "text": ""},
                stamped_ok[1],
            ]
            fresh_segments: dict[str, Segment] = {}
            with self.assertRaisesRegex(ValueError, "reports success without text"):
                _validate_manifest_rows(root, manifest, bad_rows, bound_segments=fresh_segments)

    def test_default_translation_shard_material_token_cap_and_workspace_default(self) -> None:
        from game_l10n.native_pass import DEFAULT_MAX_MATERIAL_TOKENS, DEFAULT_MAX_RECORDS
        from game_l10n.workspace import initialize_workspace, load_config

        self.assertEqual(DEFAULT_MAX_MATERIAL_TOKENS, 24_000)
        self.assertEqual(DEFAULT_MAX_RECORDS, 64)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            work = root / "work"
            sdk.mkdir()
            initialize_workspace(work, sdk, git_choice="disabled")
            execution = load_config(work)["execution"]
            self.assertEqual(execution["native_shard_material_tokens"], 24_000)

    def test_estimated_material_tokens_excludes_bookkeeping_and_keeps_raw_worker_view_trigger(self) -> None:
        from game_l10n.native_pass import (
            _compact_worker_material,
            _estimated_material_tokens,
            _pack_native_batches,
        )

        bloated_meta = {
            "display_scope_evidence": {"provenance": "Z" * 12_000},
            "display_scope": "statically_reachable",
            "display_binding_id": "b" * 64,
            "storage_role": "display_value",
            "json_pointer": "/0/list/0/parameters/0",
            "inventory_comparison_key": "k" * 64,
            "source_root_index": 0,
            "location": "scenes/s1.json#1",
            "file": "scenes/s1.json",
            "order": 1,
            "protected_tokens": [],
            "_parr0t_candidate": {
                "text": "SYNTHETIC KO",
                "generation": 2,
                "digest": "d" * 64,
                "history": [{"generation": 1, "text": "OLD" * 200}],
            },
            "_parr0t_review_state": {
                "metadata": {"target_language_risk": ["target_script_absent"]},
                "attempts": [{"stage": "review", "issues": ["meaning"], "blob": "A" * 4_000}],
            },
        }
        seg = Segment("syn-est-1", "SYNTHETIC SRC", speaker="Guide", metadata=bloated_meta)
        trans_tokens = _estimated_material_tokens(seg, pass_kind="translation")
        rev_tokens = _estimated_material_tokens(seg, pass_kind="review")
        self.assertLess(trans_tokens, 60)
        self.assertLess(rev_tokens, 120)
        self.assertGreater(rev_tokens, trans_tokens)

        segments = [
            Segment(f"syn-pack-{i}", f"SYNTHETIC SRC {i}", metadata=dict(bloated_meta))
            for i in range(6)
        ]
        batches = _pack_native_batches(
            segments,
            pass_kind="translation",
            task_max_records=64,
            task_min_records=1,
            task_max_material_tokens=400,
        )
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]), 6)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, tasks = root / "source.jsonl", root / "tasks"
            big_meta = {
                "display_scope_evidence": {"provenance": "Y" * 200_000},
                "display_scope": "statically_reachable",
                "storage_role": "display_value",
                "json_pointer": "/0/parameters/0",
            }
            big_seg = Segment("syn-view-1", "SYNTHETIC SHORT", metadata=big_meta)
            self._write_rows(source, [asdict(big_seg)])
            prepare_native_tasks(
                root, source, [big_seg], tasks, max_material_tokens=24_000
            )
            manifest_data = json.loads((tasks / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("worker_view", manifest_data["tasks"][0])
            view = _compact_worker_material(
                [{"target_id": big_seg.id, "segment": asdict(seg)}]
            )
            rec = dict(zip(view["columns"], view["records"][0], strict=True))
            self.assertNotIn("display_scope", rec["metadata_refs"])
            self.assertNotIn("storage_role", rec["metadata_refs"])
            self.assertNotIn("json_pointer", rec["metadata_refs"])
            self.assertEqual(
                view["values"][rec["metadata_refs"]["_parr0t_candidate"]],
                {"text": "SYNTHETIC KO"},
            )

            review_row = {
                "target_id": "rev-1",
                "segment": {
                    "id": "rev-1",
                    "source": "SYNTHETIC",
                    "speaker": "",
                    "scene": "S",
                    "previous": "",
                    "next": "",
                    "metadata": {
                        "_parr0t_candidate": {"text": "KO"},
                        "_parr0t_review_state": {
                            "metadata": {
                                "target_language_risk": ["target_script_absent"],
                                "rewrite_issues": ["meaning"],
                                "rewrite_findings": [{"issue": "meaning"}],
                            },
                            "attempts": [{"stage": "review-rewrite", "status": "error", "operational": False, "issues": ["meaning"]}],
                        },
                    },
                },
            }
            rev_view = _compact_worker_material([review_row], pass_kind="review")
            rev_rec = dict(zip(rev_view["columns"], rev_view["records"][0], strict=True))
            rs_val = rev_view["values"][rev_rec["metadata_refs"]["_parr0t_review_state"]]
            self.assertEqual(rs_val, {"metadata": {"target_language_risk": ["target_script_absent"]}})

            tone_dir = root / "tone-tasks"
            s0 = Segment("tone-0", "SYNTHETIC A")
            s1 = Segment("tone-1", "SYNTHETIC B", metadata={"dialogue_tone_priority": True, "display_scope_evidence": {"p": "Z" * 100}})
            prepare_native_tasks(root, source, [s0, s1], tone_dir)
            tone_manifest = json.loads((tone_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("worker_view", tone_manifest["tasks"][0])


if __name__ == "__main__":
    unittest.main()
