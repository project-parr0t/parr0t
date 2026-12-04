from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from game_l10n import data_plane_task
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.data_plane_task import prepare_data_plane_task, seal_data_plane_task
from game_l10n.errors import ConfigurationError
from game_l10n.image_localization import record_image_localization_policy, verify_image_ui_inventory, public_image_localization_state
from tests import test_image_localization as image_fixture
from tests.image_candidate_fixture import ready_image_candidate_fixture


class DataPlaneAssetTests(unittest.TestCase):
    def test_private_draft_subset_keeps_exact_asset_and_never_replaces_canonical_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            path = work / "scope.json"
            original = {"assets": [{"id": "held", "text_regions": ["one"]}, {"id": "ready", "text_regions": ["two", "three"]}],
                        "coverage": {"requested_scope": "fixture"}}
            path.write_text(json.dumps(original), encoding="utf-8")
            before = path.read_bytes()
            scope = {"inventory_path": path.name, "inventory_sha256": hashlib.sha256(before).hexdigest(),
                     "status": "scope_incomplete", "target_count": 2}
            picked = data_plane_task._selected_image_draft_scope(work, scope, [2])
            self.assertEqual(json.loads((work / picked["inventory_path"]).read_bytes())["assets"], [original["assets"][1]])
            self.assertEqual((picked["status"], picked["target_count"], picked["region_count"]), ("scope_incomplete", 1, 2))
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaisesRegex(ConfigurationError, "E_IMAGE_COHORT_DRAFT_REQUIRED"):
                data_plane_task._selected_image_draft_scope(work, scope, [2, 2])

    def _fixture(self, root: Path) -> tuple[Path, Path, Path, dict]:
        work, game, inventory = image_fixture.ImageLocalizationTests._fixture(self, root)
        establish_control_plane_entry(work)
        config = {"game_roots": [str(game)], "sdk_root": str(root / "sdk")}
        return work, game, inventory, config

    def test_localizer_binds_only_verified_assets_and_validated_offline_processing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory))
            record_image_localization_policy(work, requested=True, user_requested=True)
            verify_image_ui_inventory(work, inventory, game_roots=[game])
            script = Path(data_plane_task.__file__).resolve()
            processing = {"argv": [str(script)], "sha256": hashlib.sha256(script.read_bytes()).hexdigest()}
            output = work / ".game-l10n/data-plane/image_localizer"
            prepared = prepare_data_plane_task(
                work, output, worker_role="image_localizer", config=config,
                sdk_activation={"status": "active"}, offline_processing=[processing],
            )
            self.assertEqual(prepared["status"], "ready")
            task = json.loads((output / "task.json").read_text(encoding="utf-8"))
            source = (game / "fixture-ui/title.png").resolve()
            self.assertEqual(task["bound_local_assets"], [{
                "path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }])
            self.assertEqual(task["offline_processing"], [{**processing, "reusable": True}])
            self.assertEqual(task["content_source_policy"]["allowed_external_sources"], [])
            self.assertTrue(task["content_source_policy"]["semantic_content_generation"])

    def test_failed_consumption_does_not_publish_or_corrupt_a_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory))
            record_image_localization_policy(work, requested=True, user_requested=True)
            verify_image_ui_inventory(work, inventory, game_roots=[game])
            script = Path(data_plane_task.__file__).resolve()
            entries = [{"argv": [str(script)], "sha256": hashlib.sha256(script.read_bytes()).hexdigest()}]
            output = work / ".game-l10n/data-plane/image_localizer"

            def reject_after_binding(*args, binding_path):
                self.assertTrue(binding_path.is_file())
                raise ConfigurationError("synthetic consumption rejection")

            with patch("game_l10n.third_party_approval.consume_offline_processing", side_effect=reject_after_binding):
                with self.assertRaisesRegex(ConfigurationError, "synthetic consumption rejection"):
                    prepare_data_plane_task(
                        work, output, worker_role="image_localizer", config=config,
                        sdk_activation={"status": "active"}, offline_processing=entries,
                    )
            self.assertFalse((output / "task.json").exists())
            self.assertFalse((output / "relay.json").exists())
            prepare_data_plane_task(
                work, output, worker_role="image_localizer", config=config,
                sdk_activation={"status": "active"},
            )
            seal_data_plane_task(work, output / "relay.json", worker_ended=True)
            previous_task = (output / "task.json").read_bytes()
            previous_relay = (output / "relay.json").read_bytes()
            with patch("game_l10n.third_party_approval.consume_offline_processing", side_effect=reject_after_binding):
                with self.assertRaisesRegex(ConfigurationError, "synthetic consumption rejection"):
                    prepare_data_plane_task(
                        work, output, worker_role="image_localizer", config=config,
                        sdk_activation={"status": "active"}, offline_processing=entries,
                    )
            self.assertEqual((output / "task.json").read_bytes(), previous_task)
            self.assertEqual((output / "relay.json").read_bytes(), previous_relay)

    def test_inspection_only_binds_explicit_files_without_translation_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, _, config = self._fixture(Path(directory))
            source = game / "fixture-ui/title.png"
            record_image_localization_policy(
                work, requested=True, user_requested=True,
                inspection_only=True, requested_scope="font_visual_inspection",
            )
            output = work / ".game-l10n/data-plane/image_ui_inventory"
            prepared = prepare_data_plane_task(
                work, output, worker_role="image_ui_inventory", config=config,
                sdk_activation={"status": "active"}, inspection_assets=[source],
            )
            self.assertEqual(prepared["status"], "ready")
            task = json.loads((output / "task.json").read_text(encoding="utf-8"))
            self.assertEqual([entry["path"] for entry in task["bound_local_assets"]], [str(source.resolve())])
            self.assertFalse(task["content_source_policy"]["semantic_content_generation"])
            with self.assertRaisesRegex(ConfigurationError, "USER_REQUEST_REQUIRED"):
                prepare_data_plane_task(
                    work, work / ".game-l10n/data-plane/image_localizer",
                    worker_role="image_localizer", config=config, sdk_activation={"status": "active"},
                )
            with self.assertRaises(ConfigurationError):
                prepare_data_plane_task(
                    work, work / ".game-l10n/data-plane/invalid-inspection",
                    worker_role="image_ui_inventory", config=config,
                    sdk_activation={"status": "active"}, inspection_assets=[game],
                )

    def test_scoped_image_relay_does_not_replace_canonical_inventory_or_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory).resolve())
            record_image_localization_policy(work, requested=True, user_requested=True)
            role = "image_ui_inventory"
            canonical = data_plane_task.data_plane_receipt_path(work, role)
            canonical.parent.mkdir(parents=True, exist_ok=True)
            canonical.write_bytes(b"earlier receipt")
            original = inventory.read_bytes()
            canonical_inventory = work / "inputs/image-ui-inventory.json"
            canonical_inventory.parent.mkdir(parents=True, exist_ok=True)
            canonical_inventory.write_bytes(original)
            stage = canonical.parent.with_name("bounded-image-scope")
            prepared = prepare_data_plane_task(
                work, stage, worker_role=role, config=config, sdk_activation={"status": "active"},
                inspection_assets=[game / "fixture-ui/title.png"],
            )
            task = json.loads((stage / "task.json").read_bytes())
            scoped_output = work / task["output_artifact"]
            self.assertEqual(scoped_output.parent, stage)
            report = json.loads(original)
            report["coverage"].update(candidate_asset_count=1, non_ui_asset_count=0,
                                      requested_scope=task["image_inspection_requested_scope"])
            scoped_output.write_text(json.dumps(report), encoding="utf-8")
            (work / task["output_envelope"]).write_text(json.dumps({
                "schema": "parr0t.control-envelope.v2", "worker_role": role,
                "stage": "image_inventory", "status": "success", "target_ids": [],
                "counts": {"total": 1, "success": 1}, "issue_codes": [],
                "artifact_paths": [task["output_artifact"]], "queue_transitions": [], "route_evidence_path": "",
            }), encoding="utf-8")
            receipt = seal_data_plane_task(work, work / prepared["relay_path"], worker_ended=True)
            self.assertEqual(receipt["status"], "partial")
            self.assertEqual(work / receipt["receipt_path"], stage / "receipt.json")
            self.assertEqual(canonical.read_bytes(), b"earlier receipt")
            self.assertEqual(canonical_inventory.read_bytes(), original)
            self.assertEqual(public_image_localization_state(work)["status"], "scope_required")

    def test_cohort_join_only_counts_exact_complete_negative_classifications(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory).resolve())
            policy = record_image_localization_policy(work, requested=True, user_requested=True)
            title = game / "fixture-ui/title.png"
            other, unknown = title.with_name("other.png"), title.with_name("unknown.png")
            for path in (other, unknown):
                path.write_bytes(title.read_bytes())
            role = "image_ui_inventory"
            stage = data_plane_task.data_plane_receipt_path(work, role).parent
            activation = {"status": "active"}
            base = prepare_data_plane_task(work, stage, worker_role=role, config=config, sdk_activation=activation)
            discovery_path = work / base["candidate_discovery"]
            verify_image_ui_inventory(work, inventory, game_roots=[game],
                                      candidate_discovery=json.loads(discovery_path.read_bytes()))
            cached, inputs = data_plane_task._cached_preview_discovery(work, config["game_roots"])
            self.assertEqual(cached, json.loads(discovery_path.read_bytes()))
            self.assertEqual(inputs["input_image_candidates"], base["candidate_discovery"])
            root_inventory = json.loads(inventory.read_bytes())
            ready_relays = []
            for name, candidate, done in (("other", other, True), ("unknown", unknown, False)):
                output = stage.with_name(name)
                prepared = prepare_data_plane_task(
                    work, output, worker_role=role, config=config, sdk_activation=activation,
                    inspection_assets=[candidate],
                )
                task = json.loads((output / "task.json").read_bytes())
                report = {**root_inventory, "assets": [], "coverage": {
                    "requested_scope": policy["requested_scope"], "candidate_asset_count": 1,
                    "declared_complete": done, "confirmed_ui_text_asset_count": 0,
                    "uncertain_asset_count": 0, "non_ui_asset_count": int(done), "unexamined_asset_count": int(not done),
                }}
                (work / task["output_artifact"]).write_text(json.dumps(report), encoding="utf-8")
                (work / task["output_envelope"]).write_text(json.dumps({
                    "schema": "parr0t.control-envelope.v2", "worker_role": role,
                    "stage": "image_inventory", "status": "success" if done else "partial", "target_ids": [],
                    "counts": {"total": 1, "success": int(done), "pending": int(not done)}, "issue_codes": [],
                    "artifact_paths": [task["output_artifact"]], "queue_transitions": [], "route_evidence_path": "",
                }), encoding="utf-8")
                relay = work / prepared["relay_path"]
                self.assertEqual(seal_data_plane_task(work, relay, worker_ended=True)["status"], "partial")
                ready_relays.append(relay)
            base_relay = work / base["relay_path"]
            joined = data_plane_task._collect_image_cohorts(work, base_relay, ready_relays)
            self.assertEqual((joined["status"], joined["target_count"], joined["classified_assets"], joined["unexamined_assets"]),
                             ("scope_incomplete", 1, 2, 1))
            self.assertEqual(joined["target_source_kinds"], {"loose_source": 1})
            with self.assertRaisesRegex(ConfigurationError, "E_IMAGE_COHORT_PREDECESSOR_REQUIRED"):
                data_plane_task._collect_image_cohorts(work, base_relay, ready_relays[1:])

    def test_join_recovers_exact_ordinals_without_relabeling_a_failed_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory).resolve())
            policy = record_image_localization_policy(work, requested=True, user_requested=True)
            title = game / "fixture-ui/title.png"
            other = title.with_name("other.png")
            other.write_bytes(image_fixture.rgba_png((2, 2)))
            other.with_name("copy.png").write_bytes(other.read_bytes())
            role = "image_ui_inventory"
            stage = data_plane_task.data_plane_receipt_path(work, role).parent
            activation = {"status": "active"}
            base = prepare_data_plane_task(work, stage, worker_role=role, config=config, sdk_activation=activation)
            discovery = json.loads((work / base["candidate_discovery"]).read_bytes())
            verify_image_ui_inventory(work, inventory, game_roots=[game], candidate_discovery=discovery)
            ordinal = next(i for i, row in enumerate(discovery["bound_local_assets"], 1)
                           if row["path"] == str(other))
            binding = {"sheets": [{"asset_ordinals": [ordinal]}], "asset_count": 1}
            output = stage.with_name("scoped")
            with patch("game_l10n.windows_image_preview._bind_preview_sheets", return_value=binding):
                prepared = prepare_data_plane_task(
                    work, output, worker_role=role, config=config, sdk_activation=activation,
                    image_preview_index=inventory, image_preview_sheets=[1],
                )
            task = json.loads((output / "task.json").read_bytes())
            report = json.loads(inventory.read_bytes())
            report["assets"] = []
            report["coverage"] = {
                "requested_scope": policy["requested_scope"], "candidate_asset_count": 1,
                "declared_complete": True, "confirmed_ui_text_asset_count": 0,
                "uncertain_asset_count": 0, "non_ui_asset_count": 1, "unexamined_asset_count": 0,
            }
            (work / task["output_artifact"]).write_text(json.dumps(report), encoding="utf-8")
            observations = work / task["image_cohort_observations"]
            evidence = {"schema": "parr0t.image-cohort-observations.v1", "task_id": task["task_id"],
                        "records": [{"ordinal": ordinal, "decision": "no_text"}]}
            observations.write_text(json.dumps(evidence), encoding="utf-8")
            (work / task["output_envelope"]).write_text(json.dumps({
                "schema": "parr0t.control-envelope.v2", "worker_role": role,
                "stage": "image_inventory", "status": "partial", "target_ids": [],
                "counts": {"total": 1, "success": 1}, "issue_codes": ["rejected-fixture-code"],
                "artifact_paths": [task["output_artifact"], task["image_cohort_observations"]],
                "queue_transitions": [], "route_evidence_path": "",
            }), encoding="utf-8")
            relay = work / prepared["relay_path"]
            failed = seal_data_plane_task(work, relay, worker_ended=True)
            self.assertEqual(failed["issue_codes"], ["malformed_response", "invalid_envelope_issue_codes"])
            receipt = work / failed["receipt_path"]
            rejected = receipt.read_bytes()
            base_relay = work / base["relay_path"]
            joined = data_plane_task._collect_image_cohorts(work, base_relay, [relay])
            self.assertEqual((joined["recovered_cohorts"], joined["classified_assets"], joined["unexamined_assets"]),
                             (1, 3, 0))
            self.assertEqual(joined["identical_no_text_reuses"], 1)
            self.assertEqual(receipt.read_bytes(), rejected)
            evidence["records"][0]["decision"] = "uncertain"
            observations.write_text(json.dumps(evidence), encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_IMAGE_COHORT_BINDING_INVALID"):
                data_plane_task._collect_image_cohorts(work, base_relay, [relay])

    def test_partial_cohort_observations_never_credit_pending_ordinals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            artifact = work / "observations.json"
            task = {"task_id": "fixture", "image_cohort_observations": artifact.name,
                    "image_preview": {"sheets": [{"asset_ordinals": [2, 3]}]},
                    "bound_local_assets": [{"path": name} for name in ("out-of-scope", "checked", "pending")]}
            coverage = {"non_ui_asset_count": 1, "uncertain_asset_count": 0, "unexamined_asset_count": 1}
            payload = {"schema": "parr0t.image-cohort-observations.v1", "task_id": "fixture",
                       "records": [{"ordinal": 2, "decision": "no_text"}, {"ordinal": 3, "decision": "unexamined"}]}
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            collect = data_plane_task._image_cohort_observations
            self.assertEqual(collect(work, task, [artifact.name], coverage, {}, sealing=True), {"checked"})
            self.assertEqual(collect(work, task, [artifact.name], coverage, {}), {"checked"})
            payload["records"][1]["ordinal"] = 1
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_IMAGE_COHORT_OBSERVATIONS_INVALID"):
                collect(work, task, [artifact.name], coverage, {})
    def test_scoped_raw_ordinals_keep_global_identity_when_only_selected_assets_are_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            artifact = work / "observations.json"
            task = {"task_id": "fixture", "image_cohort_observations": artifact.name,
                    "image_candidate_ordinals": [421, 105],
                    "bound_local_assets": [{"path": "pending"}, {"path": "inspected"}]}
            coverage = {"non_ui_asset_count": 1, "uncertain_asset_count": 0, "unexamined_asset_count": 1}
            records = [{"ordinal": 105, "decision": "no_text"}, {"ordinal": 421, "decision": "unexamined"}]
            payload = {"schema": "parr0t.image-cohort-observations.v1", "task_id": "fixture", "records": records}
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            collect = data_plane_task._image_cohort_observations
            self.assertEqual(collect(work, task, [artifact.name], coverage, {}, sealing=True), {"inspected"})
            records[0]["ordinal"] = 2
            artifact.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_IMAGE_COHORT_OBSERVATIONS_INVALID"):
                collect(work, task, [artifact.name], coverage, {}, sealing=True)


    def test_media_binding_probe_seals_only_seed_references(self) -> None:
        import contextlib
        import io
        from argparse import Namespace
        from game_l10n.cli import cmd_engine_media_bindings_status, main

        with tempfile.TemporaryDirectory() as directory:
            work, game, _, config = self._fixture(Path(directory).resolve())
            seed = game / "registry.json"
            seed.write_text('{"ui": "fixture-ui/title.png"}', encoding="utf-8")
            record_image_localization_policy(work, requested=True, user_requested=True)
            role, purpose = "image_ui_inventory", data_plane_task.ENGINE_MEDIA_BINDINGS_PURPOSE
            output = data_plane_task.data_plane_receipt_path(work, role, purpose=purpose).parent
            activation = {"status": "active"}
            with patch("game_l10n.workspace.require_sdk_activation", return_value=activation):
                with self.assertRaisesRegex(ConfigurationError, "INSPECTION_ASSET_REQUIRED"):
                    prepare_data_plane_task(
                        work, output, worker_role=role, config=config, sdk_activation=activation, purpose=purpose,
                    )
                prepared = prepare_data_plane_task(
                    work, output, worker_role=role, config=config, sdk_activation=activation,
                    purpose=purpose, inspection_assets=[seed],
                )
            relay = work / prepared["relay_path"]
            task = json.loads((output / "task.json").read_text(encoding="utf-8"))
            artifact = work / task["output_artifact"]
            artifact.write_text(json.dumps({
                "schema": "parr0t.engine-media-bindings.v1", "task_id": task["task_id"],
                "references": [{"root_index": 0, "relative_path": "fixture-ui/title.png", "kind": "ui_image",
                                "evidence_sha256": hashlib.sha256(seed.read_bytes()).hexdigest()}],
                "unresolved_bindings": 1,
            }), encoding="utf-8")
            contract = task["control_envelope_contract"]
            observed = {"status": "success", "target_ids": [], "counts": {"total": 1, "success": 1},
                        "issue_codes": [], "artifact_paths": [task["output_artifact"]],
                        "queue_transitions": [], "route_evidence_path": ""}
            envelope = {key: (contract["properties"][key]["const"]
                              if "const" in contract["properties"][key] else observed[key])
                        for key in contract["required"]}
            envelope_path = work / task["output_envelope"]
            from game_l10n.control_plane import validate_control_envelope

            for invalid in ({**envelope, "status": "complete"},
                            {key: value for key, value in envelope.items() if key != "worker_role"},
                            {**envelope, "message": "not a control field"}):
                envelope_path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaisesRegex(ConfigurationError, "E_CONTROL_ENVELOPE_INVALID"):
                    validate_control_envelope(work, envelope_path, expected_role=role, expected_stage="image_inventory")
            envelope_path.write_text(json.dumps(envelope), encoding="utf-8")
            self.assertEqual(seal_data_plane_task(work, relay, worker_ended=True)["status"], "success")
            self.assertEqual(artifact.with_suffix(".sha256.txt").read_text(encoding="ascii"),
                             hashlib.sha256(artifact.read_bytes()).hexdigest())
            self.assertEqual(public_image_localization_state(work)["status"], "scope_required")
            args = Namespace(workspace=str(work), relay=str(relay), verify_fonts=False)
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(cmd_engine_media_bindings_status(args), 0)
            metadata = json.loads(stdout.getvalue())
            self.assertEqual(metadata["references"], [
                {"path": str(game / "fixture-ui/title.png"), "kind": "ui_image", "exists": True},
            ])
            self.assertEqual(metadata["unresolved_bindings"], 1)
            seed.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "bound seed changed"):
                cmd_engine_media_bindings_status(args)
            refresh = [
                "prepare-data-plane-task", "--workspace", str(work),
                "--worker-role", role, "--purpose", purpose,
                "--output", ".game-l10n/data-plane/font-refresh",
            ]
            with (
                patch("game_l10n.cli.load_config", return_value=config),
                patch("game_l10n.cli.native_runtime", return_value={"host": "omp", "omp_isolation": "prompt"}),
                patch("game_l10n.cli.bind_data_plane_launch"),
                patch("game_l10n.cli.require_sdk_activation", return_value=activation),
                patch("game_l10n.workspace.require_sdk_activation", return_value=activation),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(main([*refresh, "--refresh-engine-media-assets-from", str(relay)]), 0)
            new_relay = work / json.loads(stdout.getvalue())["relay_path"]
            relay_binding = json.loads(new_relay.read_bytes())
            new_task = json.loads((work / relay_binding["task_path"]).read_bytes())
            self.assertEqual(
                [(item["path"], item["sha256"]) for item in new_task["bound_local_assets"]],
                [(str(seed), hashlib.sha256(seed.read_bytes()).hexdigest())],
            )
            self.assertNotEqual(new_task["task_id"], task["task_id"])
            with self.assertRaisesRegex(ConfigurationError, "bound seed changed"):
                cmd_engine_media_bindings_status(args)
            (work / new_task["output_envelope"]).write_text("not-json", encoding="utf-8")
            failed = seal_data_plane_task(work, new_relay, worker_ended=True)
            self.assertEqual(failed["status"], "error")
            args.relay = str(new_relay)
            with contextlib.redirect_stdout(io.StringIO()) as failure_stdout:
                self.assertEqual(cmd_engine_media_bindings_status(args), 0)
            self.assertEqual(json.loads(failure_stdout.getvalue())["probe_output"], {
                "envelope_exists": True, "envelope_json_valid": False,
                "artifact_exists": False, "receipt_matches_task": True,
            })
            with (
                patch("game_l10n.cli.load_config", return_value=config),
                patch("game_l10n.cli.native_runtime", return_value={"host": "omp", "omp_isolation": "prompt"}),
                patch("game_l10n.cli.bind_data_plane_launch"),
                patch("game_l10n.cli.require_sdk_activation", return_value=activation),
                patch("game_l10n.workspace.require_sdk_activation", return_value=activation),
                contextlib.redirect_stdout(io.StringIO()) as recovered_stdout,
            ):
                self.assertEqual(main([
                    *refresh, "--output", ".game-l10n/data-plane/font-recovered",
                    "--refresh-engine-media-assets-from", str(new_relay),
                ]), 0)
            recovered = work / json.loads(recovered_stdout.getvalue())["relay_path"]
            recovered_binding = json.loads(recovered.read_bytes())
            recovered_task = json.loads((work / recovered_binding["task_path"]).read_bytes())
            self.assertEqual(recovered_task["bound_local_assets"], new_task["bound_local_assets"])


    def test_full_request_automatically_binds_candidates_and_holds_unchanged_opaque_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory))
            poster = game / "fixture-scenery/poster.webp"
            poster.parent.mkdir()
            poster.write_bytes(b"RIFF\x10\x00\x00\x00WEBPsynthetic")
            font = game / "face.resource"
            font.write_bytes(b"OTTOsynthetic-font")
            package = game / "packed.pak"
            package.write_bytes(b"opaque-synthetic-package")
            note = game / "notes.txt"
            note.write_text("not an inspection asset", encoding="utf-8")
            before = {path: path.read_bytes() for path in game.rglob("*") if path.is_file()}
            scope = "player_visible_ui_cg_scenery_text_assets"
            record_image_localization_policy(work, requested=True, user_requested=True, requested_scope=scope)
            output = work / ".game-l10n/data-plane/image_ui_inventory"
            prepared = prepare_data_plane_task(
                work, output, worker_role="image_ui_inventory", config=config,
                sdk_activation={"status": "active"},
            )
            self.assertEqual(prepared["status"], "ready")
            task = json.loads((output / "task.json").read_text(encoding="utf-8"))
            discovery_path = work / prepared["candidate_discovery"]
            discovery = json.loads(discovery_path.read_text(encoding="utf-8"))
            self.assertEqual(prepared["candidate_discovery"], task["input_image_candidates"])
            self.assertEqual(hashlib.sha256(discovery_path.read_bytes()).hexdigest(), task["input_image_candidates_sha256"])
            self.assertEqual(discovery["requested_scope"], scope)
            self.assertEqual(discovery["bound_local_assets"], task["bound_local_assets"])
            self.assertEqual(
                {entry["path"] for entry in task["bound_local_assets"]},
                {str((game / "fixture-ui/title.png").resolve()), str(poster.resolve()), str(font.resolve())},
            )
            self.assertEqual([item["relative_path"] for item in discovery["unexamined_sources"]], ["packed.pak"])
            report = json.loads(inventory.read_text(encoding="utf-8"))
            report["assets"] = []
            report["coverage"] = {
                "declared_complete": True, "candidate_asset_count": 0,
                "confirmed_ui_text_asset_count": 0, "uncertain_asset_count": 0,
                "non_ui_asset_count": 0, "requested_scope": scope,
            }
            inventory.write_text(json.dumps(report), encoding="utf-8")
            (work / task["output_envelope"]).write_text(json.dumps({
                "schema": "parr0t.control-envelope.v2", "worker_role": "image_ui_inventory",
                "stage": "image_inventory", "status": "success", "target_ids": [],
                "counts": {"total": 1, "success": 1, "pending": 0}, "issue_codes": [],
                "artifact_paths": ["inputs/image-ui-inventory.json"],
                "queue_transitions": [], "route_evidence_path": "",
            }), encoding="utf-8")
            sealed = seal_data_plane_task(work, work / prepared["relay_path"], worker_ended=True)
            self.assertEqual(sealed["status"], "partial")
            self.assertEqual(public_image_localization_state(work)["status"], "scope_incomplete")
            original_task = (output / "task.json").read_bytes()
            held = prepare_data_plane_task(
                work, output, worker_role="image_ui_inventory", config=config,
                sdk_activation={"status": "active"},
            )
            self.assertEqual(held["next_action"], "prepare_and_validate_extractors")
            self.assertFalse(held["dispatch_allowed"])
            self.assertEqual((output / "task.json").read_bytes(), original_task)
            requirements_path = work / held["extractor_requirements_path"]
            self.assertEqual(hashlib.sha256(requirements_path.read_bytes()).hexdigest(), held["extractor_requirements_sha256"])
            requirements = json.loads(requirements_path.read_text(encoding="utf-8"))
            self.assertIn("bounded-image-font-candidate-discovery", requirements["required_capabilities"])
            self.assertEqual(requirements["source_metadata"]["image_candidate_discovery"]["path"], held["candidate_discovery"])
            for path, body in before.items():
                self.assertEqual(path.read_bytes(), body)

    def test_opaque_only_source_routes_to_real_sdk_repair_then_admits_exact_derived_input(self) -> None:
        fixture, initial, payload = ready_image_candidate_fixture(self)
        self.assertEqual(initial["next_action"], "prepare_and_validate_extractors")
        self.assertFalse((fixture.work / ".game-l10n/data-plane/image_ui_inventory/task.json").exists())
        output = fixture.work / ".game-l10n/data-plane/image_ui_inventory"
        prepared = prepare_data_plane_task(
            fixture.work, output, worker_role="image_ui_inventory", config=fixture.config,
            sdk_activation=fixture.activation,
        )
        self.assertEqual(prepared["status"], "ready")
        task = json.loads((output / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task["source_roots"], [str(fixture.game.resolve())])
        self.assertEqual(task["bound_local_assets"], payload["bound_local_assets"])
        self.assertEqual(fixture.config["game_roots"], [str(fixture.game.resolve())])
        self.assertEqual(task["image_source_roots"], [str(fixture.game.resolve()), str((fixture.work / "inputs/image-assets").resolve())])
        discovery = json.loads((fixture.work / task["input_image_candidates"]).read_text(encoding="utf-8"))
        self.assertEqual(discovery["unexamined_sources"], [])
        self.assertEqual(discovery["bound_local_assets"], payload["bound_local_assets"])
        self.assertEqual(discovery["resolved_source_bindings"], payload["source_bindings"])
        self.assertTrue((fixture.work / task["input_image_sdk_candidates"]).is_file())

    def test_successor_image_contract_requires_all_previously_resolved_sources(self) -> None:
        fixture, _, payload = ready_image_candidate_fixture(self)
        config = json.loads(json.dumps(fixture.config))
        context = config["extractor_requirements"]["source_metadata"]["image_candidate_discovery"]
        original = json.loads((fixture.work / context["path"]).read_text(encoding="utf-8"))
        next_source = fixture.game / "next.pak"
        next_source.write_bytes((fixture.game / "packed.pak").read_bytes())
        next_binding = {
            "source_root_index": 0, "relative_path": "next.pak",
            "sha256": hashlib.sha256(next_source.read_bytes()).hexdigest(), "status": "complete",
        }
        original["resolved_source_bindings"] = payload["source_bindings"]
        original["unexamined_sources"] = [{key: value for key, value in next_binding.items() if key != "status"}]
        successor = fixture.work / ".game-l10n/successor-image-discovery.json"
        successor.write_text(json.dumps(original), encoding="utf-8")
        context["path"] = successor.relative_to(fixture.work).as_posix()
        context["sha256"] = hashlib.sha256(successor.read_bytes()).hexdigest()
        sdk_output = fixture.work / "inputs/image-inspection-candidates.json"

        def validate(bindings: list[dict]) -> None:
            successor_payload = {**payload, "source_bindings": bindings}
            sdk_output.write_text(json.dumps(successor_payload), encoding="utf-8")
            evidence = {"checks": [{"outputs": {
                "inputs/image-inspection-candidates.json": hashlib.sha256(sdk_output.read_bytes()).hexdigest(),
            }}]}
            data_plane_task.validate_image_candidate_preparation(fixture.work, config, evidence)

        validate([*payload["source_bindings"], next_binding])
        with self.assertRaises(ConfigurationError):
            validate([next_binding])

    def test_image_source_inventory_input_is_metadata_not_narrative_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, game, inventory, config = self._fixture(Path(directory))
            record_image_localization_policy(work, requested=True, user_requested=True)
            primary = work / "inputs/primary.jsonl"
            primary.write_text('{"source":"PRIVATE_SYNTHETIC_NARRATIVE_NOT_AN_IMAGE_INPUT"}\n', encoding="utf-8")
            (work / ".game-l10n/inventory-attestation.json").write_text(
                json.dumps({"primary_path": str(primary)}), encoding="utf-8",
            )
            info = primary.stat()
            verified = {"file_bindings": {"primary": {"size": info.st_size, "mtime_ns": info.st_mtime_ns}}}
            with patch.object(data_plane_task, "require_inventory_attestation", return_value=verified):
                _, inputs = data_plane_task._image_inventory_candidates(
                    work, work / ".game-l10n/data-plane/image_ui_inventory", [game], inventory, config, None,
                )
            bound = work / inputs["input_image_source_inventory"]
            self.assertNotEqual(bound, primary)
            self.assertNotIn("PRIVATE_SYNTHETIC_NARRATIVE_NOT_AN_IMAGE_INPUT", bound.read_text(encoding="utf-8"))
            metadata = json.loads(bound.read_text(encoding="utf-8"))
            self.assertTrue(metadata["raw_source_text_is_not_bound"])
            self.assertEqual(metadata["primary_sha256"], hashlib.sha256(primary.read_bytes()).hexdigest())

    def test_unexamined_requested_scope_cannot_seal_as_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work, _, inventory, config = self._fixture(Path(directory))
            record_image_localization_policy(work, requested=True, user_requested=True)
            payload = json.loads(inventory.read_text(encoding="utf-8"))
            payload["coverage"].update(candidate_asset_count=2, unexamined_asset_count=1)
            inventory.write_text(json.dumps(payload), encoding="utf-8")
            output = work / ".game-l10n/data-plane/image_ui_inventory"
            prepared = prepare_data_plane_task(
                work, output, worker_role="image_ui_inventory", config=config,
                sdk_activation={"status": "active"},
            )
            task = json.loads((output / "task.json").read_text(encoding="utf-8"))
            envelope = work / task["output_envelope"]
            envelope.write_text(json.dumps({
                "schema": "parr0t.control-envelope.v2", "worker_role": "image_ui_inventory",
                "stage": "image_inventory", "status": "success", "target_ids": [],
                "counts": {"total": 1, "success": 1, "pending": 0}, "issue_codes": [],
                "artifact_paths": ["inputs/image-ui-inventory.json"],
                "queue_transitions": [], "route_evidence_path": "",
            }), encoding="utf-8")
            sealed = seal_data_plane_task(work, work / prepared["relay_path"], worker_ended=True)
            self.assertEqual(sealed["status"], "partial")
            self.assertIn("image_scope_unexamined", sealed["issue_codes"])
            self.assertGreater(sealed["counts"]["pending"], 0)


if __name__ == "__main__":
    unittest.main()
