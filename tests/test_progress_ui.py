from __future__ import annotations

import io
import json
import unittest

from game_l10n.progress_ui import HTML, ProcessingProgress, format_count_with_unique, live_processing_ui


class ProgressUITests(unittest.TestCase):
    def test_progress_state_accepts_only_categorical_counts(self) -> None:
        progress = ProcessingProgress(operation="translation_pipeline", total_records=10)
        progress.apply_event(
            {
                "stage": "translation",
                "completed_records": 4,
                "translation_completed": 6,
                "fallback_pending": 2,
                "attempts": 8,
            }
        )
        snapshot = progress.snapshot()

        self.assertEqual(snapshot["statistics"]["pending_records"], 6)
        self.assertEqual(snapshot["statistics"]["completion_percent"], 40.0)
        self.assertEqual(
            set(snapshot),
            {
                "schema",
                "status",
                "operation",
                "stage",
                "started_at_utc",
                "updated_at_utc",
                "statistics",
                "elapsed_seconds",
            },
        )
        self.assertNotIn("current_text", snapshot["statistics"])
        self.assertNotIn("target_id", snapshot["statistics"])
        with self.assertRaisesRegex(ValueError, "non-statistical"):
            progress.apply_event({"stage": "translation", "current_text": "forbidden"})

    def test_live_ui_uses_os_selected_port_and_stops_with_context(self) -> None:
        stream = io.StringIO()
        with live_processing_ui(
            operation="fallback_processing", total_records=3, stream=stream
        ) as progress:
            announcement = json.loads(stream.getvalue())
            url, token = announcement["url"].split("#", 1)
            port = int(url.rsplit(":", 1)[1].rstrip("/"))
            self.assertGreater(port, 0)
            self.assertTrue(token)
            progress.update(stage="translation_fallback", completed_records=1, attempts=1)
            payload = progress.snapshot()
            second_stream = io.StringIO()
            with live_processing_ui(
                operation="review_pipeline", total_records=1, stream=second_stream
            ):
                second_url = json.loads(second_stream.getvalue())["url"].split("#", 1)[0]
                second_port = int(second_url.rsplit(":", 1)[1].rstrip("/"))
                self.assertNotEqual(port, second_port)

        self.assertEqual(announcement["content_policy"], "aggregate_statistics_only")
        self.assertEqual(payload["statistics"]["completed_records"], 1)
        self.assertEqual(payload["statistics"]["total_records"], 3)

    def test_optional_unique_counts_and_parenthetical_formatting(self) -> None:
        progress = ProcessingProgress(
            operation="translation_pipeline", total_records=100, unique_total_records=20
        )
        progress.apply_event(
            {
                "stage": "translation",
                "completed_records": 40,
                "unique_completed_records": 8,
                "unique_translation_completed": 10,
                "unique_review_completed": 8,
            }
        )
        snapshot = progress.snapshot()
        stats = snapshot["statistics"]
        self.assertEqual(stats["unique_total_records"], 20)
        self.assertEqual(stats["unique_completed_records"], 8)
        self.assertEqual(stats["unique_pending_records"], 12)
        self.assertEqual(stats["unique_completion_percent"], 40.0)
        self.assertEqual(stats["unique_translation_completed"], 10)
        self.assertEqual(stats["unique_review_completed"], 8)

        progress.update(unique_completed_records=25)
        self.assertEqual(progress.snapshot()["statistics"]["unique_completed_records"], 20)
        self.assertEqual(progress.snapshot()["statistics"]["unique_pending_records"], 0)

        with self.assertRaises(ValueError):
            ProcessingProgress(operation="translation_pipeline", total_records=5, unique_total_records=-1)
        with self.assertRaises(ValueError):
            ProcessingProgress(operation="translation_pipeline", total_records=5, unique_total_records=True)  # type: ignore[arg-type]

        label = "\uace0\uc720"
        self.assertEqual(
            format_count_with_unique(160734, 7862, total=204538, unique_total=10695, unique_label=label),
            f"160,734 / 204,538 ({label} 7,862 / 10,695)",
        )
        self.assertEqual(format_count_with_unique(204538, 0, unique_label=label), f"204,538 ({label} 0)")
        self.assertEqual(format_count_with_unique(204538, None, total=204538), "204,538 / 204,538")
        self.assertEqual(format_count_with_unique(204538), "204,538")
        self.assertIn("uniqueKeys", HTML)
        self.assertIn(f"({label} ", HTML)


if __name__ == "__main__":
    unittest.main()
