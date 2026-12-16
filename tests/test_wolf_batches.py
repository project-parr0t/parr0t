from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from game_l10n.wolf.batches import (
    MANUAL_QUEUE_FORMAT,
    apply_batches,
    controls,
    export_manual_queue,
    import_reviewed_results,
    merge_manual_queue,
    prepare_batches,
)
from game_l10n.wolf.inventory import write_inventory_pair

SYNTHETIC_SOURCE_NAME = "\u3042"
SYNTHETIC_SOURCE_CONTROL = "\u3044\\c[1]"
SYNTHETIC_SOURCE_SCENE = "\u3046"
SYNTHETIC_SOURCE_MANUAL = "\u3048"


class WolfBatchTests(unittest.TestCase):
    def test_repeated_source_occurrences_keep_distinct_stable_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "extracted-fixture"
            text_dir = source / "text" / "synthetic-fixture"
            text_dir.mkdir(parents=True)
            (text_dir / "__strings.json").write_text(
                json.dumps(
                    {
                        "files": [
                            {
                                "file": "fixture-script.txt",
                                "lines": [
                                    {"source": "@mes fixture-speaker", "text": "@mes fixture-speaker"},
                                    {"source": SYNTHETIC_SOURCE_SCENE, "text": SYNTHETIC_SOURCE_SCENE},
                                    {"source": SYNTHETIC_SOURCE_SCENE, "text": SYNTHETIC_SOURCE_SCENE},
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            batches = root / "batches"

            manifest = prepare_batches(source, batches)
            items = [
                item
                for path in sorted(batches.glob("batch_*.json"))
                for item in json.loads(path.read_text(encoding="utf-8"))["items"]
            ]

        self.assertEqual(manifest["item_count"], 2)
        self.assertEqual([item["source"] for item in items], [SYNTHETIC_SOURCE_SCENE] * 2)
        self.assertEqual(len({item["id"] for item in items}), 2)

    def test_prepare_and_apply_structured_names_and_text_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "extracted-fixture"
            text_dir = source / "text" / "synthetic-fixture"
            text_dir.mkdir(parents=True)
            (source / "names.json").write_text(
                json.dumps(
                    {
                        "names": [
                            {
                                "source": SYNTHETIC_SOURCE_NAME,
                                "text": SYNTHETIC_SOURCE_NAME,
                                "safety": "safe",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (source / "fixture-structured.json").write_text(
                json.dumps(
                    {
                        "scenes": [
                            {
                                "event": 1,
                                "page": 1,
                                "lines": [
                                    {
                                        "source": SYNTHETIC_SOURCE_CONTROL,
                                        "text": SYNTHETIC_SOURCE_CONTROL,
                                    }
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (text_dir / "__strings.json").write_text(
                json.dumps(
                    {
                        "files": [
                            {
                                "file": "fixture-script.txt",
                                "lines": [
                                    {"source": "@mes fixture-speaker", "text": "@mes fixture-speaker"},
                                    {"source": SYNTHETIC_SOURCE_SCENE, "text": SYNTHETIC_SOURCE_SCENE},
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            batches = root / "batches"
            translated = root / "mutable-fixture-copy"
            manifest = prepare_batches(source, batches, translated_copy=translated)
            self.assertEqual(manifest["item_count"], 3)
            batch_path = next(batches.glob("batch_*.json"))
            batch = json.loads(batch_path.read_text(encoding="utf-8"))
            targets = {
                SYNTHETIC_SOURCE_NAME: "TARGET_NAME",
                SYNTHETIC_SOURCE_CONTROL: "TARGET_CONTROL\\c[1]",
                SYNTHETIC_SOURCE_SCENE: "TARGET_SCENE",
            }
            for item in batch["items"]:
                item["target"] = targets[item["source"]]
            batch_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")

            report = apply_batches(batches, translated)
            self.assertEqual(report["applied_occurrences"], 3)
            names = json.loads((translated / "names.json").read_text(encoding="utf-8"))
            self.assertEqual(names["names"][0]["text"], "TARGET_NAME")
            event = json.loads((translated / "fixture-structured.json").read_text(encoding="utf-8"))
            self.assertEqual(event["scenes"][0]["lines"][0]["text"], "TARGET_CONTROL\\c[1]")
            text = json.loads(
                (translated / "text" / "synthetic-fixture" / "__strings.json").read_text(encoding="utf-8")
            )
            self.assertEqual(text["files"][0]["lines"][1]["text"], "TARGET_SCENE")

    def test_manual_queue_and_sample_share_the_same_format(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batches = root / "batches"
            batches.mkdir()
            batch_path = batches / "batch_0001.json"
            batch_path.write_text(
                json.dumps(
                    {
                        "format": "wolf-rpg-agent-batch-v1",
                        "items": [
                            {
                                "id": "synthetic-manual-item",
                                "kind": "dialogue",
                                "speaker": "fixture-speaker",
                                "source": SYNTHETIC_SOURCE_MANUAL,
                                "context": {},
                                "target": "",
                                "manual": True,
                                "refs": [],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            queue_path = root / "fixture-manual-queue.json"
            sample_path = root / "fixture-sample.json"
            export_manual_queue(batches, queue_path, sample_path=sample_path)
            queue = json.loads(queue_path.read_text(encoding="utf-8"))
            sample = json.loads(sample_path.read_text(encoding="utf-8"))
            self.assertEqual(queue["format"], MANUAL_QUEUE_FORMAT)
            self.assertEqual(sample["format"], queue["format"])
            self.assertEqual(set(sample["items"][0]), set(queue["items"][0]))
            queue["items"][0]["target"] = "TARGET_MANUAL"
            queue_path.write_text(json.dumps(queue, ensure_ascii=False), encoding="utf-8")
            report = merge_manual_queue(queue_path, batches)
            self.assertEqual(report["merged"], 1)
            merged = json.loads(batch_path.read_text(encoding="utf-8"))["items"][0]
            self.assertEqual(merged["target"], "TARGET_MANUAL")
            self.assertNotIn("manual", merged)

    def test_apply_is_transactional_when_validation_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            translated = root / "mutable-fixture-copy"
            translated.mkdir()
            target = translated / "fixture-structured.json"
            original = {"scenes": [{"lines": [{"source": "A\\c[1]", "text": "A\\c[1]"}]}]}
            target.write_text(json.dumps(original), encoding="utf-8")
            batches = root / "batches"
            batches.mkdir()
            (batches / "batch_0001.json").write_text(
                json.dumps(
                    {
                        "format": "wolf-rpg-agent-batch-v1",
                        "items": [
                            {
                                "id": "bad",
                                "source": "A\\c[1]",
                                "target": "B",
                                "refs": [
                                    {
                                        "json": "fixture-structured.json",
                                        "type": "structured",
                                        "path": ["scenes", 0, "lines", 0],
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                apply_batches(batches, translated)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), original)

    def test_sumo_actionlist_lstrip_ascii_ui_controls_excluded_and_speaker_parity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            text_dir = source / "text" / "sub"
            text_dir.mkdir(parents=True)
            (source / "names.json").write_text(
                json.dumps({"names": [{"source": "EXCLUDED_NAME", "text": "EXCLUDED_NAME", "safety": "safe"}]}),
                encoding="utf-8",
            )
            (text_dir / "__strings.json").write_text(
                json.dumps(
                    {
                        "files": [
                            {
                                "file": "scene.txt",
                                "lines": [
                                    {"source": "  @mes   ", "text": "  @mes   "},
                                    {"source": "  @putselect New Game", "text": "  @putselect New Game"},
                                    {"source": "HP", "text": "HP"},
                                    {"source": "YES", "text": "YES"},
                                    {"source": "NO", "text": "NO"},
                                    {"source": "---", "text": "---"},
                                    {"source": "  #comment", "text": "  #comment"},
                                    {
                                        "source": "@sumo_actionlist 1,msg,Hello;World\\1\\|,9;",
                                        "text": "@sumo_actionlist 1,msg,Hello;World\\1\\|,9;",
                                    },
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            excluded_dir = source / "text" / "skip"
            excluded_dir.mkdir(parents=True)
            (excluded_dir / "__strings.json").write_text(
                json.dumps({"files": [{"file": "skip.txt", "lines": [{"source": "SKIP_ME", "text": "SKIP_ME"}]}]}),
                encoding="utf-8",
            )
            batches = root / "batches"
            translated = root / "translated"
            manifest = prepare_batches(
                source,
                batches,
                translated_copy=translated,
                excluded_json_names=["names.json", "text/skip/__strings.json"],
            )
            primary, independent = write_inventory_pair(
                source,
                batches,
                root / "primary.json",
                root / "independent.json",
                excluded_json_names=["names.json", "text/skip/__strings.json"],
            )
            p_data = json.loads(primary.read_text(encoding="utf-8"))
            i_data = json.loads(independent.read_text(encoding="utf-8"))
            self.assertEqual([s["source"] for s in p_data["segments"]], [s["source"] for s in i_data["segments"]])
            self.assertEqual([s["id"] for s in p_data["segments"]], [s["id"] for s in i_data["segments"]])
            self.assertEqual(
                [s["source"] for s in p_data["segments"]],
                ["New Game", "HP", "YES", "NO", "Hello;World\\1\\|"],
            )
            self.assertTrue(all(s["speaker"] == "unknown" for s in p_data["segments"]))
            self.assertEqual(controls("Hello;World\\1\\|"), ["\\1", "\\|"])
            self.assertEqual(manifest["coverage"], p_data["coverage"])

            # Apply translated @sumo_actionlist preserving suffix ,9; and leading whitespace.
            batch_path = batches / "batch_0001.json"
            batch = json.loads(batch_path.read_text(encoding="utf-8"))
            for item in batch["items"]:
                if item["kind"] == "sumo_message":
                    item["target"] = "Alpha;Beta\\1\\|"
                else:
                    item["target"] = "T_" + item["source"]
            batch_path.write_text(json.dumps(batch), encoding="utf-8")
            apply_batches(batches, translated)
            rebuilt = json.loads((text_dir.relative_to(source) and (translated / "text" / "sub" / "__strings.json")).read_text(encoding="utf-8"))
            lines = rebuilt["files"][0]["lines"]
            self.assertEqual(lines[1]["text"], "  @putselect T_New Game")
            self.assertEqual(lines[7]["text"], "@sumo_actionlist 1,msg,Alpha;Beta\\1\\|,9;")

    def test_jsonl_empty_source_preserved_surrogates_encoding_and_path_containment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            translated = root / "translated"
            translated.mkdir()
            (translated / "doc.json").write_text(
                json.dumps({"scenes": [{"lines": [{"source": "", "text": ""}]}]}),
                encoding="utf-8",
            )
            batches = root / "batches"
            batches.mkdir()
            batch_path = batches / "batch_0001.json"
            batch_path.write_text(
                json.dumps(
                    {
                        "format": "wolf-rpg-agent-batch-v2",
                        "items": [
                            {
                                "id": "empty-1",
                                "source": "",
                                "target": "",
                                "refs": [
                                    {"json": "doc.json", "type": "structured", "path": ["scenes", 0, "lines", 0]}
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            jsonl_path = root / "reviewed.jsonl"
            jsonl_path.write_text(
                json.dumps({"id": "empty-1", "source": "", "status": "source_preserved", "text": ""}) + "\n",
                encoding="utf-8",
            )
            summary = import_reviewed_results(jsonl_path, batches)
            self.assertEqual(summary["source_preserved"], 1)
            report = apply_batches(batches, translated)
            self.assertEqual(report["applied_occurrences"], 1)

            # Lone surrogate and encoding incompatibility must be caught cleanly.
            bad_jsonl = root / "surrogate.jsonl"
            bad_jsonl.write_text(
                '{"id":"empty-1","source":"","status":"reviewed","text":"\\ud800"}\n',
                encoding="utf-8",
            )
            bad_sum = import_reviewed_results(bad_jsonl, batches)
            self.assertEqual(bad_sum["source_preserved_invalid"], 1)

            # Path traversal in ref["json"] and entry["batch"] must fail cleanly.
            batch_path.write_text(
                json.dumps(
                    {
                        "format": "wolf-rpg-agent-batch-v2",
                        "items": [
                            {
                                "id": "esc",
                                "source": "A",
                                "target": "B",
                                "refs": [{"json": "../escape.json", "type": "structured", "path": ["x"]}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                apply_batches(batches, translated)

            batch_path.write_text(
                json.dumps(
                    {
                        "format": "wolf-rpg-agent-batch-v2",
                        "items": [{"id": "m1", "source": "A", "target": "", "manual": True, "refs": []}],
                    }
                ),
                encoding="utf-8",
            )
            queue = root / "queue.json"
            queue.write_text(
                json.dumps(
                    {
                        "format": MANUAL_QUEUE_FORMAT,
                        "items": [{"batch": "../bad.json", "id": "m1", "source": "A", "target": "B"}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                merge_manual_queue(queue, batches)


if __name__ == "__main__":
    unittest.main()
