from __future__ import annotations

import hashlib
import json
import tempfile
import os
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

from game_l10n.errors import ConfigurationError
from game_l10n.windows_webp_review import SCHEMA, _make_pairs, _review_counts, _revision_scope
from tests.test_image_localization import rgba_png


class WindowsWebpReviewTests(unittest.TestCase):
    def test_revision_crop_enlarges_only_the_bound_original_pixels(self):
        from game_l10n.image_region_pixels import _decode_png
        from game_l10n.windows_webp_review import _enlarge_region

        source = bytearray([0, 9, 1, 2, 255, 10, 1, 2, 64,
                            0, 19, 1, 2, 0, 20, 1, 2, 255])
        cropped = _decode_png(_enlarge_region(source, 2, [1, 0, 1, 2]), (4, 8))
        upper = bytes([0] + [10, 1, 2, 64] * 4)
        lower = bytes([0] + [20, 1, 2, 255] * 4)
        self.assertEqual(cropped, upper * 4 + lower * 4)

    def test_final_text_match_excludes_unreviewed_ambiguous_and_nonidentical_transcripts(self):
        from game_l10n.models import TranslationResult
        from game_l10n.windows_webp_review import _match_approved_transcripts

        def record(source, result, outcome="approved"):
            return TranslationResult("fixture", source, result, review_outcome=outcome)

        assets = [{"text_regions": [{"source_text_sha256": hashlib.sha256(text.encode()).hexdigest()}
                                    for text in ("Open", "Save", "Close", "Quit ")]}]
        results = [record("Open", "\uac00\ub098"), record("Save", "\ub098\ub2e4"), record("Save", "\ub2e4\ub77c"),
                   record("Close", "\ub77c\ub9c8", outcome="accepted"), record("Quit", "\ub9c8\ubc14")]
        self.assertEqual(_match_approved_transcripts(assets, results), [
            {"asset_ordinal": 1, "region_ordinal": 1, "source": "Open", "text": "\uac00\ub098"},
        ])

    def test_png_review_stages_original_bytes_and_rejects_a_change_outside_bound_text(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            original, localized = work / "original.png", work / "localized.png"
            original.write_bytes(rgba_png())
            localized.write_bytes(rgba_png((2, 2)))
            asset = {"ordinal": 1, "format": "png", "original": str(original), "edited": localized.name,
                     "dimensions": [64, 32], "regions": [{"bbox": [1, 1, 3, 3]}],
                     "original_sha256": hashlib.sha256(original.read_bytes()).hexdigest(),
                     "edited_sha256": hashlib.sha256(localized.read_bytes()).hexdigest()}
            task = {"task_id": "fixture", "webp_visual_review": {"assets": [asset]},
                    "webp_visual_review_png_root": "fixture-pairs"}
            _make_pairs(work, task)
            self.assertEqual((work / "fixture-pairs/asset-0001.edited.png").read_bytes(), localized.read_bytes())
            localized.write_bytes(rgba_png((9, 9)))
            asset["edited_sha256"] = hashlib.sha256(localized.read_bytes()).hexdigest()
            task["webp_visual_review_png_root"] = "rejected"
            with self.assertRaisesRegex(ConfigurationError, "E_IMAGE_OUTSIDE_TEXT_REGION_CHANGED"):
                _make_pairs(work, task)

    def test_pending_and_rejected_reviews_do_not_count_as_approved(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            png_root = work / "fixture-review-pairs"
            png_root.mkdir()
            fixtures = [("approved", (1, 1)), ("revise", (3, 2)), ("unresolved", (7, 4))]
            assets, pairs, records = [], [], []
            original = rgba_png()
            def digest(body):
                return hashlib.sha256(body).hexdigest()
            for ordinal, (decision, pixel) in enumerate(fixtures, 1):
                body = rgba_png(pixel)
                edited = work / f"fixture-{ordinal}.webp"
                edited.write_bytes(bytes([ordinal]))
                assets.append({"ordinal": ordinal, "edited": edited.name,
                               "edited_sha256": digest(edited.read_bytes())})
                (png_root / f"asset-{ordinal:04d}.source.png").write_bytes(original)
                (png_root / f"asset-{ordinal:04d}.edited.png").write_bytes(body)
                pairs.append({"ordinal": ordinal, "source_sha256": digest(original), "edited_sha256": digest(body)})
                records.append({"ordinal": ordinal, "status": decision})
            (png_root / "pairs.json").write_text(json.dumps({"task_id": "fixture", "pairs": pairs}), encoding="utf-8")
            task = {"task_id": "fixture", "webp_visual_review_png_root": png_root.name,
                    "webp_visual_review": {"draft_task_id": "fixture-draft", "assets": assets}}
            report = {"schema": SCHEMA, "task_id": "fixture", "draft_task_id": "fixture-draft", "records": records}
            path = work / "report.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(_review_counts(work, task, path), {"total": 3, "success": 1, "error": 1, "pending": 1})
            current = []
            for ordinal, asset in enumerate(assets, 1):
                asset.update(id=f"fixture-{ordinal}", original_sha256=digest(original), regions=[{"id": ordinal}])
                current.append({"id": asset["id"], "source_sha256": asset["original_sha256"],
                                "text_regions": asset["regions"]})
            task["output_artifact"] = path.name
            candidate = {"coverage": {"requested_scope": "fixture"}, "assets": current}
            snapshot = {"status": "scope_incomplete", "inventory_path": "fixture.json",
                        "inventory_sha256": digest(b"first")}
            with (patch("game_l10n.windows_webp_review._seal_review_evidence",
                        return_value={"report_sha256": digest(path.read_bytes()), "counts": {"error": 1}}),
                  patch("game_l10n.data_plane_task._load_bound_data_plane_relay", return_value=({}, task)),
                  patch("game_l10n.image_localization._current_scope",
                        return_value=snapshot),
                  patch("game_l10n.image_localization._validate_inventory", return_value=(None, candidate, 3, None))):
                scope, revision = _revision_scope(work, work / "relay.json", [])
                snapshot["inventory_sha256"] = digest(b"second")
                candidate["coverage"]["unexamined_asset_count"] = 1
                next_scope, _ = _revision_scope(work, work / "relay.json", [])
                snapshot["inventory_sha256"] = digest(b"default-scope")
                del candidate["coverage"]["requested_scope"]
                original_inventory = json.dumps(candidate, sort_keys=True)
                default_scope, default_revision = _revision_scope(work, work / "relay.json", [])
                self.assertEqual(json.dumps(candidate, sort_keys=True), original_inventory)
                default_subset = json.loads((work / default_scope["inventory_path"]).read_bytes())
                self.assertNotIn("requested_scope", default_subset["coverage"])
                self.assertEqual([row["id"] for row in default_subset["assets"]], ["fixture-2"])
                self.assertEqual([row["id"] for row in default_revision["failed"]], ["fixture-2"])
            self.assertNotEqual(scope["inventory_path"], next_scope["inventory_path"])
            subset = json.loads((work / scope["inventory_path"]).read_bytes())
            self.assertEqual([row["id"] for row in subset["assets"]], ["fixture-2"])
            self.assertEqual(subset["coverage"]["requested_scope"], "fixture")
            self.assertEqual([row["id"] for row in revision["failed"]], ["fixture-2"])
            edited.write_bytes(b"changed after inspection")
            with self.assertRaisesRegex(ConfigurationError, "REVIEW_BINDING_INVALID"):
                _review_counts(work, task, path)

    @unittest.skipUnless(os.name == "nt", "uses installed Windows rendering")
    def test_failed_webp_revision_stages_png_only_from_original_snapshot(self):
        from game_l10n.bound_webp_encode import _png
        from game_l10n.image_region_pixels import _decode_png
        from game_l10n import windows_png_text_draft as renderer

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            dims = (64, 32)
            pixels = bytearray((b"\0" + bytes([235, 235, 235, 255]) * dims[0]) * dims[1])
            source = work / "fixture-original.png"
            source.write_bytes(_png(pixels, dims))
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            region = {"id": "fixture-region", "bbox": [6, 6, 48, 20],
                      "source_text_sha256": hashlib.sha256(b"Original").hexdigest()}
            asset = {"id": "fixture-asset", "format": "webp", "source_sha256": "a" * 64,
                     "source_root_index": 0, "relative_path": "fixture.webp",
                     "width": dims[0], "height": dims[1], "text_regions": [region]}
            plan = {"schema": "parr0t.windows-png-text-draft.v1", "task_id": "fixture",
                    "assets": [{"id": "fixture-asset", "regions": [
                        {"id": "fixture-region", "source": "Original", "text": "\uac00\ub098",
                         "font_px": 14, "minimum_font_px": 10, "align": "center",
                         "foreground": [0, 0, 0], "background": "solid"}]}]}
            (work / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            (work / "inventory.json").write_bytes(b"{}")
            script = Path(renderer.__file__).resolve()
            argv = ["--webp-staging"]
            task = {"task_id": "fixture", "image_draft_scope": True,
                    "offline_processing": [{"argv": [str(script), *argv],
                                            "sha256": hashlib.sha256(script.read_bytes()).hexdigest()}],
                    "windows_png_text_draft": {"plan": "plan.json"}, "input_image_inventory": "inventory.json",
                    "input_image_inventory_sha256": hashlib.sha256(b"{}").hexdigest(), "source_roots": [str(work)],
                    "language_binding": {"target_language": "ko"}, "output_image_root": "fixture-staged",
                    "output_artifact": "result.json", "webp_revision": {"failed": [
                        {"id": "fixture-asset", "before": str(source), "before_sha256": digest}]}}
            sources = type("SourceRoots", (), {"roots": [work]})()
            with (patch.object(sys, "argv", [str(script), *argv]),
                  patch("game_l10n.data_plane_task._load_bound_data_plane_relay",
                        return_value=({"worker_role": "image_localizer"}, task)),
                  patch("game_l10n.image_localization._validate_inventory",
                        return_value=(None, {"assets": [asset]}, 1, sources))):
                renderer._stage(work, work / "relay.json", webp_staging=True)
            staged = _decode_png((work / "fixture-staged" / "asset-0001.png").read_bytes(), dims)
            self.assertNotEqual(staged, pixels)
            self.assertEqual([staged[n:n + dims[0] * 4:4] for n in range(4, len(staged), 257)],
                             [pixels[n:n + dims[0] * 4:4] for n in range(4, len(pixels), 257)])
            self.assertFalse((work / task["output_artifact"]).exists())
