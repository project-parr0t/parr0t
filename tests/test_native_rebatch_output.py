from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from game_l10n.models import Segment
from game_l10n.native_operational_wave import prepare_unstarted_translation_rebatch
from game_l10n.native_pass import native_control_step
from game_l10n.native_runtime import configure_native_runtime
from tests.test_native_pass import (
    FIXTURE_MODEL, FIXTURE_ROUTE, prepare_native_tasks, write_semantic_result_rows,
)


class NativeRebatchOutputTests(unittest.TestCase):
    def test_unobserved_results_continue_collection_without_successor(self):
        for valid in (True, False):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                configure_native_runtime(root, "codex", {FIXTURE_ROUTE: FIXTURE_MODEL})
                source = root / "source.jsonl"
                source.write_text("fixture", encoding="utf-8")
                tasks, results = root / "tasks", root / "results"
                prepare_native_tasks(root, source, [Segment("line", "S")], tasks,
                                     max_records=1, min_records=1)
                manifest = tasks / "manifest.json"
                step = native_control_step(root, manifest, results)
                dispatch = root / step["relay"]["dispatch"]
                binding = json.loads(dispatch.read_bytes())["task_bindings"][0]
                result = root / binding["result"]
                if valid:
                    write_semantic_result_rows(result, [
                        {"target_id": "line", "status": "success", "text": "T"},
                    ])
                else:
                    result.parent.mkdir(parents=True, exist_ok=True)
                    result.write_text("not-json\n", encoding="utf-8")
                original = result.read_bytes()
                with patch("game_l10n.native_operational_wave._bound_manifest_content_source_policy",
                           return_value={}), patch(
                    "game_l10n.native_operational_wave._prepare_bound_successor"
                ) as successor:
                    continuation = prepare_unstarted_translation_rebatch(
                        root, manifest,
                        [{"provider": FIXTURE_ROUTE, "model": FIXTURE_MODEL, "max_retries": 0}],
                        1, retain_approved=root / "approved.jsonl",
                    )
                self.assertEqual(continuation["status"], "existing_results")
                self.assertEqual(continuation["action"], "collect_existing_wave_results")
                self.assertEqual(continuation["dispatch"], dispatch.relative_to(root).as_posix())
                self.assertEqual(continuation["wave"], 1)
                self.assertEqual(continuation["existing_results"], 1)
                self.assertEqual(continuation["valid_results"], int(valid))
                self.assertEqual(result.read_bytes(), original)
                successor.assert_not_called()
