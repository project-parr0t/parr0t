from __future__ import annotations

from hashlib import sha256
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from game_l10n.coverage import (
    validate_inventory_display_scope,
    completion_attestation,
    inventory_fingerprint,
    record_inventory_display_skip,
    record_runtime_coverage,
    require_inventory_attestation,
    runtime_coverage_state,
    save_inventory_attestation,
    verify_inventory_pair,
)

from game_l10n.cli import _finalize_translation_results, _public_inventory_gate
from game_l10n.errors import ConfigurationError
from game_l10n.failure_queue import load_failure_queue, update_failure_queue
from game_l10n.inventory_constraints import observe_inventory_constraints
from game_l10n.models import AttemptRecord, FailureCode, Segment, TranslationResult
from game_l10n.store import stable_hash
from game_l10n.workspace import initialize_workspace


DEFAULT_LANGUAGE_BINDING = {
    "source_language": "en",
    "target_language": "ko",
    "policy_revision": 0,
    "policy_digest": stable_hash(
        {
            "target_language": "ko",
            "revision": 0,
            "authorization": "default_korean",
        }
    ),
}


def write_inventory(
    path: Path,
    method: str,
    segments: list[dict],
    *,
    declared_complete: bool = True,
    exclusions: list[dict] | None = None,
    static_scope: dict | None = None,
) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "parr0t.source-inventory.v1",
                "method": method,
                "implementation_fingerprint": f"{method}-implementation",
                "coverage": {
                    "declared_complete": declared_complete,
                    "exclusions": exclusions or [],
                    **({"static_scope": static_scope} if static_scope is not None else {}),
                },
                "segments": segments,
            }
        ),
        encoding="utf-8",
    )


class DisplayScopeContractTests(unittest.TestCase):
    def test_display_skip_admits_only_the_approved_unchanged_pair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / ".game-l10n").mkdir()
            primary, independent = work / "primary.json", work / "independent.json"
            row = {"id": "visible", "source": "Synthetic visible value"}
            for path, method in ((primary, "primary"), (independent, "independent")):
                write_inventory(path, method, [row], declared_complete=False)
                payload = json.loads(path.read_bytes())
                payload["coverage"]["extraction_evidence"] = {
                    "pending_display_keys": ["1" * 64],
                    "telemetry": dict.fromkeys(
                        ("scanned_files", "reused_files", "managed_ms", "serialized_ms", "inventory_ms"), 0,
                    ),
                }
                path.write_text(json.dumps(payload), encoding="utf-8")
            state = save_inventory_attestation(work, primary, independent)
            with self.assertRaisesRegex(ConfigurationError, "inventory is incomplete"):
                require_inventory_attestation(work, primary)
            grant = record_inventory_display_skip(work, state)
            admitted = require_inventory_attestation(work, primary)
            self.assertEqual(admitted["user_display_skip"], grant)
            self.assertEqual(grant["unresolved_display_dependencies"], 1)
            self.assertFalse(admitted["static_complete"])
            changed = json.loads(independent.read_bytes())
            changed["segments"][0]["source"] += " changed"
            independent.write_text(json.dumps(changed), encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_INVENTORY_DISPLAY_SKIP_STALE"):
                require_inventory_attestation(work, primary)
            mismatch = save_inventory_attestation(work, primary, independent)
            with self.assertRaisesRegex(ConfigurationError, "E_INVENTORY_DISPLAY_SKIP_SCOPE"):
                record_inventory_display_skip(work, mismatch)

    def test_display_skip_binds_legacy_per_method_counts_without_claiming_a_union(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / ".game-l10n").mkdir()
            primary, independent = work / "primary.json", work / "independent.json"
            for path, method in ((primary, "primary"), (independent, "independent")):
                write_inventory(path, method, [{"id": "v", "source": "Visible"}], declared_complete=False)
                payload = json.loads(path.read_bytes())
                payload["coverage"]["pending_display_dependencies"] = [{"reason": "dynamic-display-expression"}]
                path.write_text(json.dumps(payload), encoding="utf-8")
            grant = record_inventory_display_skip(work, save_inventory_attestation(work, primary, independent))
            self.assertEqual(grant["unresolved_display_dependencies"], 1)
            self.assertEqual(grant["count_basis"], "matching_per_method_witness_counts")
            self.assertEqual(require_inventory_attestation(work, primary)["user_display_skip"], grant)
            payload["coverage"]["pending_display_dependencies"].append({"reason": "dynamic-display-expression"})
            independent.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "E_INVENTORY_DISPLAY_SKIP_SCOPE"):
                record_inventory_display_skip(work, save_inventory_attestation(work, primary, independent))

    def test_new_contract_rejects_raw_only_but_accepts_uncertain_display_dependency(self) -> None:
        payload = {
            "coverage": {"declared_complete": True},
            "segments": [{"id": "raw", "source": "SYNTHETIC"}],
        }
        validate_inventory_display_scope(payload)
        with self.assertRaises(ConfigurationError):
            validate_inventory_display_scope(payload, required=True)
        payload["coverage"]["display_scope"] = {
            "schema": "parr0t.display-scope.v1",
            "raw_occurrence_count": 4,
            "display_candidate_count": 1,
            "control_only_count": 2,
            "unclassified_count": 1,
            "evidence_fingerprint": "synthetic-source-map",
        }
        payload["segments"][0]["metadata"] = {
            "display_binding_id": "synthetic-render-sink",
            "display_scope_evidence": {
                "kind": "possible_display_dependency",
                "evidence_fingerprint": "a" * 64,
                "source_sha256": sha256(b"SYNTHETIC").hexdigest(),
            }
        }
        validate_inventory_display_scope(payload, required=True)
        payload["segments"][0]["source"] = "CHANGED SYNTHETIC SOURCE"
        with self.assertRaises(ConfigurationError):
            validate_inventory_display_scope(payload, required=True)

    def test_control_storage_needs_a_distinct_display_projection(self) -> None:
        payload = {
            "coverage": {"display_scope": {
                "schema": "parr0t.display-scope.v1", "raw_occurrence_count": 1,
                "display_candidate_count": 1, "control_only_count": 0,
                "unclassified_count": 0, "evidence_fingerprint": "synthetic-map",
            }},
            "segments": [{"id": "synthetic-control", "source": "SYNTHETIC_KEY", "metadata": {
                "storage_role": "lookup_key", "display_binding_id": "synthetic-render",
                "display_scope_evidence": {
                    "kind": "positive_display_binding", "evidence_fingerprint": "b" * 64,
                    "source_sha256": sha256(b"SYNTHETIC_KEY").hexdigest(),
                },
            }}],
        }
        with self.assertRaises(ConfigurationError):
            validate_inventory_display_scope(payload, required=True)
        payload["segments"][0]["metadata"]["display_projection_required"] = True
        with self.assertRaises(ConfigurationError):
            validate_inventory_display_scope(payload, required=True)
        payload["segments"][0]["id"] = "synthetic-projection"
        payload["segments"][0]["metadata"].update(
            storage_role="display_only", display_projection_of="synthetic-control",
        )
        validate_inventory_display_scope(payload, required=True)
        payload["coverage"]["display_scope"]["unclassified_count"] = 2
        with self.assertRaises(ConfigurationError):
            validate_inventory_display_scope(payload, required=True)


class TextEligibilityContractTests(unittest.TestCase):
    @staticmethod
    def inventory(method: str = "primary", *, locale: bool = False) -> dict:
        return {
            "schema": "parr0t.source-inventory.v1",
            "method": method,
            "implementation_fingerprint": f"{method}-implementation",
            "coverage": {
                "declared_complete": True,
                "text_source": {
                    "route": "locale_data" if locale else "display_extraction",
                    "locale_probe": "applicable" if locale else "unavailable",
                    "screen_review": "not_applicable" if locale else "static",
                    "pending_display_count": 0,
                    "evidence_fingerprint": sha256(method.encode()).hexdigest(),
                },
                "display_scope": {
                    "schema": "parr0t.display-scope.v1",
                    "raw_occurrence_count": 1,
                    "display_candidate_count": 1,
                    "control_only_count": 0,
                    "unclassified_count": 0,
                    "evidence_fingerprint": "synthetic-map",
                },
            },
            "segments": [{"id": "target", "source": "SOURCE", "metadata": {
                "storage_role": "locale_value" if locale else "display_value",
                "display_binding_id": "synthetic-binding",
                "display_scope_evidence": {
                    "kind": "locale_value" if locale else "positive_display_binding",
                    "binding_basis": "locale_catalog" if locale else "render_argument",
                    "source_sha256": sha256(b"SOURCE").hexdigest(),
                    "evidence_fingerprint": sha256(f"{method}-binding".encode()).hexdigest(),
                },
            }}],
        }

    def test_declaration_required_for_new_tasks_and_validated_on_legacy_reads(self) -> None:
        payload = self.inventory()
        validate_inventory_display_scope(payload, required_text_source=True, screen_review_skip=True)
        declaration = payload["coverage"].pop("text_source")
        with self.assertRaisesRegex(ConfigurationError, "requires a coverage.text_source"):
            validate_inventory_display_scope(payload, required_text_source=True)
        for invalid in (
            None, {**declaration, "extra": True},
            {**declaration, "evidence_fingerprint": "A" * 64},
            {**declaration, "locale_probe": "applicable"},
            {**declaration, "pending_display_count": False},
        ):
            with self.subTest(invalid=invalid):
                payload["coverage"]["text_source"] = invalid
                with self.assertRaises(ConfigurationError):
                    validate_inventory_display_scope(payload)

    def test_locale_targets_cannot_use_extraction_accounting_or_scope_controls(self) -> None:
        payload = self.inventory(locale=True)
        validate_inventory_display_scope(payload, required_text_source=True)
        for field, count in (("raw_occurrence_count", 2), ("control_only_count", 1), ("unclassified_count", 1)):
            with self.subTest(field=field):
                scope = payload["coverage"]["display_scope"]
                original = scope[field]
                scope[field] = count
                with self.assertRaisesRegex(ConfigurationError, "locale accounting"):
                    validate_inventory_display_scope(payload)
                scope[field] = original
        for field in ("scope_correction", "static_scope"):
            with self.subTest(field=field):
                payload["coverage"][field] = None
                with self.assertRaisesRegex(ConfigurationError, "cannot use scope correction or static scope"):
                    validate_inventory_display_scope(payload)
                del payload["coverage"][field]
        payload["segments"] = self.inventory()["segments"]
        with self.assertRaisesRegex(ConfigurationError, "locale value storage"):
            validate_inventory_display_scope(payload)

    def test_rows_require_route_storage_and_positive_structured_evidence(self) -> None:
        for locale in (False, True):
            with self.subTest(locale=locale):
                payload = self.inventory(locale=locale)
                row = payload["segments"][0]
                row["metadata"]["storage_role"] = "lookup_key"
                with self.assertRaisesRegex(ConfigurationError, "INVENTORY_ACTIVE_CONTROL_STORAGE"):
                    validate_inventory_display_scope(payload)
        payload = self.inventory()
        row = payload["segments"][0]
        row["storage_role"] = "lookup_key"
        with self.assertRaisesRegex(ConfigurationError, "must appear only in metadata"):
            validate_inventory_display_scope(payload)
        del row["storage_role"]
        evidence = row["metadata"]["display_scope_evidence"]
        evidence["kind"] = "possible_display_dependency"
        with self.assertRaisesRegex(ConfigurationError, "positive format or render binding"):
            validate_inventory_display_scope(payload)
        evidence["kind"] = "positive_display_binding"
        evidence["binding_basis"] = "free-form claim"
        with self.assertRaisesRegex(ConfigurationError, "positive format or render binding"):
            validate_inventory_display_scope(payload)
        evidence["binding_basis"] = "format_field"
        validate_inventory_display_scope(payload)
        row["source"] = "CHANGED SOURCE"
        with self.assertRaisesRegex(ConfigurationError, "source-bound eligibility"):
            validate_inventory_display_scope(payload)

    def test_task_skip_proof_and_pending_completeness(self) -> None:
        payload = self.inventory()
        coverage = payload["coverage"]
        declaration = coverage["text_source"]
        declaration["screen_review"] = "user_skipped"
        with self.assertRaisesRegex(ConfigurationError, "skip requires task approval"):
            validate_inventory_display_scope(payload, required_text_source=True, screen_review_skip=False)
        with self.assertRaisesRegex(ConfigurationError, "skip requires task approval"):
            validate_inventory_display_scope(payload, required_text_source=True)
        validate_inventory_display_scope(payload, required_text_source=True, screen_review_skip=True)
        validate_inventory_display_scope(payload)
        declaration["pending_display_count"] = 1
        with self.assertRaisesRegex(ConfigurationError, "pending display text"):
            validate_inventory_display_scope(payload)
        coverage["declared_complete"] = False
        validate_inventory_display_scope(payload)

    def test_pair_route_mismatch_contributes_to_reconciliation_gap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            primary.write_text(json.dumps(self.inventory(locale=True)), encoding="utf-8")
            independent.write_text(json.dumps(self.inventory("independent")), encoding="utf-8")

            result = save_inventory_attestation(root, primary, independent)
            self.assertTrue(result["text_source_route_mismatch"])
            self.assertIn("INVENTORY_TEXT_SOURCE_ROUTE_MISMATCH", result["issue_codes"])
            self.assertFalse(result["static_complete"])
            self.assertEqual(result["gap_score"], result["ui_composition_mismatch_count"] + 1)
            self.assertTrue(result["reconciliation"]["gap_vector"]["text_source_route_mismatch"])

            independent.write_text(json.dumps(self.inventory("independent", locale=True)), encoding="utf-8")
            result = verify_inventory_pair(primary, independent)
            self.assertFalse(result["text_source_route_mismatch"])
            self.assertTrue(result["static_complete"])

            same_routes = self.inventory(), self.inventory("independent")
            for path, payload, pending in zip((primary, independent), same_routes, (1, 2), strict=True):
                payload["coverage"]["declared_complete"] = False
                payload["coverage"]["text_source"]["pending_display_count"] = pending
                path.write_text(json.dumps(payload), encoding="utf-8")
            result = verify_inventory_pair(primary, independent)
            self.assertFalse(result["text_source_route_mismatch"])
            self.assertEqual(result["issue_codes"], ["INVENTORY_NOT_DECLARED_COMPLETE"])

    def test_workspace_attestations_require_skip_approval_but_pair_reads_do_not(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            payload = self.inventory()
            payload["coverage"]["text_source"]["screen_review"] = "user_skipped"
            primary.write_text(json.dumps(payload), encoding="utf-8")
            independent.write_text(json.dumps(self.inventory("independent")), encoding="utf-8")
            self.assertTrue(verify_inventory_pair(primary, independent)["static_complete"])
            with self.assertRaisesRegex(ConfigurationError, "skip requires task approval"):
                save_inventory_attestation(root, primary, independent)
            with self.assertRaisesRegex(ConfigurationError, "skip requires task approval"):
                require_inventory_attestation(root, primary, config={
                    "coverage": {"require_independent_inventory": False},
                })


class ExtractionEvidenceTests(unittest.TestCase):
    @staticmethod
    def evidence(*keys: str) -> dict:
        return {"pending_display_keys": list(keys), "telemetry": {
            "scanned_files": 2, "reused_files": 1, "managed_ms": 3.25,
            "serialized_ms": 4, "inventory_ms": 5,
        }}

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.primary = self.root / "primary.json"
        self.independent = self.root / "independent.json"

    @staticmethod
    def write(path: Path, payload: dict) -> None:
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_extraction_summary_separates_unique_dependencies_and_compared_scope(self) -> None:
        primary = TextEligibilityContractTests.inventory()
        independent = TextEligibilityContractTests.inventory("independent")
        primary["segments"].append({**primary["segments"][0], "id": "extra-synthetic-target"})
        primary["coverage"]["display_scope"].update(raw_occurrence_count=2, display_candidate_count=2)
        primary_evidence = self.evidence("a" * 64, "a" * 64, "b" * 64)
        independent_evidence = self.evidence("a" * 64, "c" * 64, "d" * 64)
        independent_evidence["telemetry"]["reused_files"] = 0
        primary["coverage"]["extraction_evidence"] = primary_evidence
        independent["coverage"]["extraction_evidence"] = independent_evidence
        self.write(self.primary, primary)
        self.write(self.independent, independent)
        state = save_inventory_attestation(self.root, self.primary, self.independent)
        self.assertFalse(state["static_complete"])
        self.assertEqual(state["agreed_target_count"], 1)
        expected = {
            "common_unresolved_dependency_count": 1,
            "primary_only_unresolved_dependency_count": 1,
            "independent_only_unresolved_dependency_count": 2,
            "primary": {
                "unresolved_dependency_count": 2,
                "uncovered_active_display_candidate_count": 1,
                "telemetry": primary_evidence["telemetry"],
            },
            "independent": {
                "unresolved_dependency_count": 3,
                "uncovered_active_display_candidate_count": 0,
                "telemetry": independent_evidence["telemetry"],
            },
        }
        saved = json.loads((self.root / ".game-l10n" / "inventory-attestation.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["extraction_summary"], expected)
        self.assertEqual(_public_inventory_gate(saved)["extraction_summary"], expected)

    def test_unresolved_display_counts_do_not_forward_unrecognized_reason_or_path(self) -> None:
        for path, name in ((self.primary, "primary"), (self.independent, "independent")):
            inventory = TextEligibilityContractTests.inventory(name)
            inventory["coverage"]["declared_complete"] = False
            inventory["coverage"]["text_source"]["pending_display_count"] = 2
            inventory["coverage"]["pending_display_dependencies"] = [
                {"reason": "original-source-bytes-unavailable", "file": "private-source"},
                {"reason": "untrusted-source-literal", "file": "private-source"},
            ]
            self.write(path, inventory)
        state = save_inventory_attestation(self.root, self.primary, self.independent)
        summary = _public_inventory_gate(state)["extraction_summary"]
        self.assertFalse(state["static_complete"])
        self.assertEqual(summary["primary"]["pending_display_reason_counts"],
                         {"original-source-bytes-unavailable": 1, "other": 1})
        self.assertNotIn("untrusted-source-literal", json.dumps(summary))
        self.assertNotIn("private-source", json.dumps(summary))
        with self.assertRaisesRegex(ConfigurationError, "inventory is incomplete"):
            require_inventory_attestation(self.root, self.primary)
        admitted = require_inventory_attestation(self.root, self.primary, allow_agreed_work_cohort=True)
        self.assertTrue(admitted["agreed_work_cohort_only"])
        self.assertFalse(admitted["static_complete"])

    def test_absent_extraction_evidence_does_not_imply_an_empty_peer_set(self) -> None:
        primary = TextEligibilityContractTests.inventory()
        primary["coverage"]["extraction_evidence"] = self.evidence("a" * 64)
        independent = TextEligibilityContractTests.inventory("independent")
        del independent["coverage"]["text_source"]
        del independent["coverage"]["display_scope"]
        self.write(self.primary, primary)
        self.write(self.independent, independent)
        summary = verify_inventory_pair(self.primary, self.independent)["extraction_summary"]
        self.assertEqual(set(summary), {"primary"})
        self.assertEqual(summary["primary"]["unresolved_dependency_count"], 1)
        independent["coverage"]["extraction_evidence"] = self.evidence()
        self.write(self.independent, independent)
        summary = verify_inventory_pair(self.primary, self.independent)["extraction_summary"]
        self.assertEqual(summary["common_unresolved_dependency_count"], 0)
        self.assertEqual(summary["primary_only_unresolved_dependency_count"], 1)
        self.assertEqual(summary["independent_only_unresolved_dependency_count"], 0)
        self.assertNotIn("uncovered_active_display_candidate_count", summary["independent"])

    def test_extraction_evidence_changes_neither_source_identity_nor_completeness(self) -> None:
        primary = TextEligibilityContractTests.inventory()
        independent = TextEligibilityContractTests.inventory("independent")
        self.write(self.primary, primary)
        self.write(self.independent, independent)
        baseline = save_inventory_attestation(self.root, self.primary, self.independent)
        primary["coverage"]["extraction_evidence"] = self.evidence("a" * 64)
        self.write(self.primary, primary)
        self.assertEqual(inventory_fingerprint(primary), baseline["primary_fingerprint"])
        self.assertTrue(require_inventory_attestation(self.root, self.primary)["static_complete"])
        current = save_inventory_attestation(self.root, self.primary, self.independent)
        for name in ("static_complete", "gap_score", "issue_codes", "identity_gate"):
            self.assertEqual(current[name], baseline[name])
        self.assertEqual(current["extraction_summary"]["primary"]["unresolved_dependency_count"], 1)
        observation = observe_inventory_constraints(
            self.root, {key: value for key, value in current.items() if key != "extraction_summary"},
            {}, {}, {},
        )
        self.assertEqual(observation["gap_score"], current["gap_score"])

    def test_malformed_extraction_evidence_is_rejected_without_payload_details(self) -> None:
        primary = TextEligibilityContractTests.inventory()
        self.write(self.independent, TextEligibilityContractTests.inventory("independent"))
        valid = self.evidence()
        for invalid in (
            None,
            {**valid, "extra": "PRIVATE-SYNTHETIC"},
            {**valid, "pending_display_keys": "PRIVATE-SYNTHETIC"},
            {**valid, "pending_display_keys": ["A" * 64]},
            {**valid, "pending_display_keys": ["a" * 63]},
            {**valid, "telemetry": {}},
            {**valid, "telemetry": {**valid["telemetry"], "scanned_files": True}},
            {**valid, "telemetry": {**valid["telemetry"], "reused_files": -1}},
            {**valid, "telemetry": {**valid["telemetry"], "serialized_ms": float("inf")}},
            {**valid, "telemetry": {**valid["telemetry"], "inventory_ms": "PRIVATE-SYNTHETIC"}},
        ):
            with self.subTest(invalid=invalid):
                primary["coverage"]["extraction_evidence"] = invalid
                self.write(self.primary, primary)
                with self.assertRaises(ConfigurationError) as caught:
                    verify_inventory_pair(self.primary, self.independent)
                self.assertEqual(str(caught.exception), "Inventory coverage.extraction_evidence has an invalid shape")


class CoverageTests(unittest.TestCase):
    def test_primary_only_assurance_is_effective_without_independent_claim(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "primary.json"
            write_inventory(source, "synthetic", [{"id": "one", "source": "SOURCE"}])
            inventory = require_inventory_attestation(
                root, source, config={"coverage": {"require_independent_inventory": False}},
            )
            self.assertFalse(inventory["static_complete"])
            self.assertFalse(inventory["independent_verified"])
            self.assertTrue(inventory["assurance_complete"])
            segment = Segment("one", "SOURCE")
            result = TranslationResult(
                segment_id="one", source="SOURCE", text="TARGET", status="accepted_unreviewed",
            )
            state = completion_attestation(
                [segment], [result], inventory_segments=[segment], inventory=inventory,
                runtime={}, review_required=False,
            )
            self.assertTrue(state["assurance_completion"])
            self.assertFalse(state["static_completion"])
            self.assertEqual(state["source_inventory"]["assurance_mode"], "primary_only")
            persisted = json.loads((root / ".game-l10n/inventory-attestation.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted, inventory)
            (root / "game-l10n.json").write_text(json.dumps({
                "coverage": {"require_independent_inventory": False},
            }), encoding="utf-8")
            report = root / "runtime.json"
            report.write_text(json.dumps({
                "schema": "parr0t.runtime-coverage.v1",
                "inventory_fingerprint": inventory["primary_fingerprint"],
                "observation_method": "synthetic-observation",
                "observed_target_ids": ["one"],
            }), encoding="utf-8")
            runtime = record_runtime_coverage(root, report)
            self.assertTrue(runtime["runtime_complete"])
            reloaded = json.loads((root / ".game-l10n/inventory-attestation.json").read_text(encoding="utf-8"))
            self.assertFalse(reloaded["static_complete"])
            self.assertFalse(reloaded["independent_verified"])

    def test_primary_only_rejects_incomplete_and_visible_exclusions_before_binding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "primary.json"
            for complete, exclusions in (
                (False, []),
                (True, [{"reason_code": "not-examined", "affects_user_visible_text": True}]),
            ):
                with self.subTest(complete=complete, exclusions=exclusions):
                    write_inventory(
                        source, "synthetic", [{"id": "one", "source": "SOURCE"}],
                        declared_complete=complete, exclusions=exclusions,
                    )
                    with self.assertRaises(ConfigurationError):
                        require_inventory_attestation(
                            root, source, config={"coverage": {"require_independent_inventory": False}},
                        )
                    self.assertFalse((root / ".game-l10n/inventory-attestation.json").exists())

    def test_explicit_incomplete_artifact_keeps_blocking_hold_and_integrity_truth(self) -> None:
        segment = Segment("one", "SOURCE", metadata={"blocking_on_failure": True})
        result = TranslationResult(
            segment_id="one", source="SOURCE", text="SOURCE", status="source_preserved",
        )
        inventory = {
            "status": "static_verified", "static_complete": True,
            "primary_segments": 1, "primary_fingerprint": "synthetic",
        }
        arguments = dict(inventory_segments=[segment], inventory=inventory, runtime={}, review_required=True)
        ordinary = completion_attestation([segment], [result], **arguments)
        explicit = completion_attestation([segment], [result], **arguments, allow_incomplete_artifact=True)
        self.assertFalse(ordinary["incomplete_artifact_authorized"])
        self.assertTrue(explicit["incomplete_artifact_authorized"])
        self.assertFalse(explicit["target_completion"])
        self.assertFalse(explicit["static_completion"])
        self.assertEqual(explicit["artifact_assurance"], "explicit_incomplete")
        result.resolution_code = FailureCode.INTEGRITY_INVALID.value
        denied = completion_attestation([segment], [result], **arguments, allow_incomplete_artifact=True)
        self.assertFalse(denied["incomplete_artifact_authorized"])

    @staticmethod
    def _static_scope(*, unused: int = 1) -> dict:
        return {
            "schema": "parr0t.static-scope.v1",
            "claim": "static_reachability_only",
            "engine_capability": "synthetic-fixed-path-graph-v1",
            "candidate_count": 2,
            "included_count": 2 - unused,
            "proven_unused_count": unused,
            "conservative_retained_count": 0,
            "unresolved_dynamic_reference_count": 0,
            "methods": [
                {"name": "synthetic-bfs", "implementation_fingerprint": "bfs-v1"},
                {"name": "synthetic-fixed-point", "implementation_fingerprint": "fixed-point-v1"},
            ],
            "methods_agree": True,
            "evidence_fingerprint": "fixture-scope-evidence",
        }

    def test_independent_static_scope_can_account_for_proven_unused_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-active", "source": "SOURCE_ACTIVE"}]
            scope = self._static_scope()
            exclusions = [{
                "reason_code": "SYNTHETIC_STATIC_UNREACHABLE",
                "affects_user_visible_text": False,
                "scope": "static_reachability",
                "target_count": 1,
                "evidence_fingerprint": "fixture-exclusion-evidence",
            }]
            write_inventory(primary, "synthetic-bfs", rows, exclusions=exclusions, static_scope=scope)
            write_inventory(independent, "synthetic-fixed-point", rows, exclusions=exclusions, static_scope=scope)

            state = verify_inventory_pair(primary, independent)

        self.assertTrue(state["static_complete"])
        self.assertEqual(state["static_scope"]["proven_unused_count"], 1)
        self.assertFalse(state["static_scope_tracking_mismatch"])

    def test_static_scope_disagreement_cannot_silently_filter_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-active", "source": "SOURCE_ACTIVE"}]
            exclusions = [{
                "reason_code": "SYNTHETIC_STATIC_UNREACHABLE",
                "affects_user_visible_text": False,
                "scope": "static_reachability",
                "target_count": 1,
                "evidence_fingerprint": "fixture-exclusion-evidence",
            }]
            first = self._static_scope()
            second = {**first, "evidence_fingerprint": "different-evidence"}
            write_inventory(primary, "synthetic-bfs", rows, exclusions=exclusions, static_scope=first)
            write_inventory(independent, "synthetic-fixed-point", rows, exclusions=exclusions, static_scope=second)

            state = verify_inventory_pair(primary, independent)

        self.assertFalse(state["static_complete"])
        self.assertTrue(state["static_scope_tracking_mismatch"])
        self.assertIn("STATIC_SCOPE_TRACKING_MISMATCH", state["issue_codes"])

    def test_static_scope_included_count_must_match_physical_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-active", "source": "SOURCE"}]
            scope = self._static_scope(unused=0)
            scope["conservative_retained_count"] = 1
            write_inventory(primary, "primary", rows, static_scope=scope)
            write_inventory(independent, "independent", rows, static_scope=scope)

            with self.assertRaisesRegex(ConfigurationError, "included count"):
                verify_inventory_pair(primary, independent)

    def test_static_reachability_exclusion_requires_scope_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-active", "source": "SOURCE"}]
            exclusions = [{
                "reason_code": "SYNTHETIC_STATIC_UNREACHABLE",
                "affects_user_visible_text": False,
                "scope": "static_reachability",
                "target_count": 1,
                "evidence_fingerprint": "fixture-exclusion-evidence",
            }]
            write_inventory(primary, "primary", rows, exclusions=exclusions)
            write_inventory(independent, "independent", rows, exclusions=exclusions)

            with self.assertRaisesRegex(ConfigurationError, "require scope tracking"):
                verify_inventory_pair(primary, independent)

    def test_unresolved_reference_can_retain_multiple_equal_valued_occurrences(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [
                {"id": "synthetic-first", "source": "SOURCE"},
                {"id": "synthetic-second", "source": "SOURCE"},
            ]
            scope = self._static_scope(unused=0)
            scope.update(conservative_retained_count=2, unresolved_dynamic_reference_count=1)
            exclusions = [{
                "reason_code": "SYNTHETIC_PROVEN_NON_DISPLAY",
                "affects_user_visible_text": False,
                "target_count": 5,
                "evidence_fingerprint": "fixture-format-role-evidence",
            }]
            write_inventory(primary, "primary", rows, exclusions=exclusions, static_scope=scope)
            write_inventory(independent, "independent", rows, exclusions=exclusions, static_scope=scope)

            state = verify_inventory_pair(primary, independent)

        self.assertTrue(state["static_complete"])
        self.assertEqual(state["primary_segments"], 2)
        self.assertEqual(state["static_scope"]["conservative_retained_count"], 2)

    def test_malformed_inventory_unicode_preserves_existing_attestations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-active", "source": "SOURCE"}]
            write_inventory(primary, "primary", rows)
            write_inventory(independent, "independent", rows)
            save_inventory_attestation(root, primary, independent)
            state_path = root / ".game-l10n" / "inventory-attestation.json"
            identity_path = root / ".game-l10n" / "inventory-primary-identity.json"
            saved_state = state_path.read_bytes()
            saved_identity = identity_path.read_bytes()
            malformed_rows = [
                [{"id": "synthetic-active", "source": "\ud800"}],
                [{"id": "synthetic-active", "source": "\udfff"}],
                [{"id": "\ud800", "source": "SOURCE"}],
                [{"id": "synthetic-active", "source": "SOURCE", "metadata": {"value": "\udfff"}}],
                [{"id": "synthetic-active", "source": "SOURCE", "metadata": {"\ud800": "value"}}],
            ]
            for malformed in malformed_rows:
                with self.subTest(case=malformed_rows.index(malformed)):
                    write_inventory(primary, "primary", malformed)
                    with self.assertRaisesRegex(ConfigurationError, "E_INVENTORY_INVALID_UNICODE"):
                        save_inventory_attestation(root, primary, independent)
                    self.assertEqual(state_path.read_bytes(), saved_state)
                    self.assertEqual(identity_path.read_bytes(), saved_identity)

    def test_inventory_fingerprint_rejects_malformed_unicode_categorically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            write_inventory(path, "primary", [{"id": "synthetic-active", "source": "\ud800"}])
            payload = json.loads(path.read_text(encoding="utf-8"))

        with self.assertRaisesRegex(ConfigurationError, "E_INVENTORY_INVALID_UNICODE"):
            inventory_fingerprint(payload)

    def test_inventory_rejects_invalid_utf8_categorically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            primary.write_bytes(b'"\xed\xa0\x80"')

            with self.assertRaisesRegex(ConfigurationError, "E_INVENTORY_INVALID_UNICODE"):
                verify_inventory_pair(primary, independent)

    def test_supplementary_unicode_preserves_inventory_fingerprints_and_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{
                "id": "synthetic-\U0001f642",
                "source": "SOURCE_\U0001f680",
                "metadata": {"\U0001f642": "\U0001f680"},
            }]
            write_inventory(primary, "primary", rows)
            write_inventory(independent, "independent", rows)
            independent_payload = json.loads(independent.read_text(encoding="utf-8"))
            independent.write_text(json.dumps(independent_payload, ensure_ascii=False), encoding="utf-8")
            primary_payload = json.loads(primary.read_text(encoding="utf-8"))

            state = save_inventory_attestation(root, primary, independent)
            identity = json.loads(
                (root / ".game-l10n" / "inventory-primary-identity.json").read_text(encoding="utf-8")
            )

        self.assertTrue(state["static_complete"])
        self.assertEqual(state["primary_fingerprint"], stable_hash(primary_payload))
        self.assertEqual(state["independent_fingerprint"], stable_hash(independent_payload))
        self.assertEqual(identity["ids"], [rows[0]["id"]])

    def test_verified_inventory_uses_unchanged_file_binding_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "fixture-1", "source": "SOURCE"}]
            write_inventory(primary, "primary", rows)
            write_inventory(independent, "independent", rows)
            saved = save_inventory_attestation(root, primary, independent)

            with patch(
                "game_l10n.coverage._inventory_document",
                side_effect=AssertionError("unchanged inventory was reparsed"),
            ):
                loaded = require_inventory_attestation(root, primary)

        self.assertEqual(loaded["primary_fingerprint"], saved["primary_fingerprint"])

    def test_legacy_attestation_rebinds_unchanged_pair_without_advancing_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            rows = [{"id": "synthetic-1", "source": "SYNTHETIC LABEL"}]
            write_inventory(primary, "primary", rows)
            write_inventory(independent, "independent", rows)
            saved = save_inventory_attestation(root, primary, independent)
            state_path = root / ".game-l10n/inventory-attestation.json"
            legacy = dict(saved)
            legacy.pop("display_scope_validation_version")
            state_path.write_text(json.dumps(legacy), encoding="utf-8")
            identity_path = root / ".game-l10n/inventory-primary-identity.json"
            identity = identity_path.read_bytes()

            self.assertEqual(require_inventory_attestation(root, primary), saved)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), saved)
            self.assertEqual(identity_path.read_bytes(), identity)

            write_inventory(independent, "independent", [
                {"id": "synthetic-1", "source": "CHANGED SYNTHETIC LABEL"},
            ])
            with self.assertRaisesRegex(ConfigurationError, "Independent inventory changed"):
                require_inventory_attestation(root, primary)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), saved)

    def test_retry_approval_requires_current_generation_and_approved_status(self) -> None:
        segment = Segment("synthetic-retry", "SOURCE")
        for stage in ("review-grace-retry", "review-refusal-retry"):
            for generation, verdict, expected in (
                (2, "approved", True),
                (1, "approved", False),
                (2, "error", False),
            ):
                with self.subTest(stage=stage, generation=generation, verdict=verdict):
                    result = TranslationResult(
                        segment_id=segment.id,
                        source=segment.source,
                        text="TARGET",
                        status="reviewed",
                        acceptance_authority="reviewer",
                        candidate_generation=2,
                        candidate_digest=stable_hash("TARGET"),
                        attempts=[
                            AttemptRecord(
                                stage,
                                "synthetic-reviewer",
                                verdict,
                                candidate_generation=generation,
                            )
                        ],
                    )
                    state = completion_attestation(
                        [segment],
                        [result],
                        inventory_segments=[segment],
                        inventory={
                            "status": "static_verified",
                            "static_complete": True,
                            "primary_segments": 1,
                            "primary_fingerprint": "synthetic",
                        },
                        runtime={"runtime_complete": False},
                        review_required=True,
                    )
                    self.assertEqual(state["semantic_review"]["complete"], expected)
                    self.assertEqual(state["static_completion"], expected)

    def test_selected_strong_target_cannot_complete_with_triage_verdict_only(self) -> None:
        segment = Segment("synthetic-selected", "SOURCE")
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text="TARGET",
            status="reviewed",
            acceptance_authority="reviewer",
            candidate_generation=1,
            candidate_digest=stable_hash("TARGET"),
            metadata={"review_tier": "strong_pending"},
            attempts=[
                AttemptRecord(
                    "review-triage",
                    "synthetic-triager",
                    "approved",
                    candidate_generation=1,
                )
            ],
        )

        state = completion_attestation(
            [segment],
            [result],
            inventory_segments=[segment],
            inventory={
                "status": "static_verified",
                "static_complete": True,
                "primary_segments": 1,
                "primary_fingerprint": "synthetic",
            },
            runtime={"runtime_complete": False},
            review_required=True,
        )

        self.assertFalse(state["semantic_review"]["complete"])
        self.assertFalse(state["static_completion"])

    def test_independent_inventory_gate_is_bound_to_primary_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-1", "source": "SOURCE_ONE"}]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-runtime-table", rows)
            state = save_inventory_attestation(root, primary, independent)

            self.assertTrue(state["static_complete"])
            self.assertEqual(
                require_inventory_attestation(root, primary)["status"], "static_verified"
            )

            write_inventory(
                primary,
                "synthetic-ast",
                [*rows, {"id": "synthetic-2", "source": "SOURCE_TWO"}],
            )
            with self.assertRaisesRegex(ConfigurationError, "changed"):
                require_inventory_attestation(root, primary)

    def test_user_visible_exclusion_prevents_static_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [{"id": "synthetic-1", "source": "SOURCE_ONE"}]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(
                independent,
                "synthetic-secondary",
                rows,
                exclusions=[
                    {
                        "reason_code": "SYNTHETIC_DYNAMIC_SCOPE",
                        "affects_user_visible_text": True,
                    }
                ],
            )

            state = verify_inventory_pair(primary, independent)

            self.assertFalse(state["static_complete"])
            self.assertIn("USER_VISIBLE_SCOPE_EXCLUDED", state["issue_codes"])

    def test_independent_inventory_must_confirm_source_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [
                {"id": "synthetic-1", "source": "SOURCE_ONE"},
                {"id": "synthetic-2", "source": "SOURCE_TWO"},
            ]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-secondary", list(reversed(rows)))

            state = verify_inventory_pair(primary, independent)

        self.assertFalse(state["static_complete"])
        self.assertTrue(state["order_mismatch"])
        self.assertIn("INVENTORY_ORDER_MISMATCH", state["issue_codes"])

    def test_inventory_requires_matching_localization_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            authority = {
                "schema": "parr0t.source-language-authority/v1",
                "language": "synthetic-original",
                "reason_code": "original_implementation",
                "evidence_sha256": "c" * 64,
            }
            primary_rows = [
                {
                    "id": "synthetic-1",
                    "source": "SOURCE",
                    "metadata": {
                        "source_language_authority": authority,
                        "terminology_concept_ids": ["synthetic.concept"],
                    },
                }
            ]
            independent_rows = [
                {
                    "id": "synthetic-1",
                    "source": "SOURCE",
                    "metadata": {
                        "source_language_authority": authority,
                        "terminology_concept_ids": ["synthetic.other"],
                    },
                }
            ]
            write_inventory(primary, "synthetic-ast", primary_rows)
            write_inventory(independent, "synthetic-table", independent_rows)

            state = verify_inventory_pair(primary, independent)

        self.assertFalse(state["static_complete"])
        self.assertEqual(state["localization_authority_mismatch_count"], 1)
        self.assertIn(
            "INVENTORY_LOCALIZATION_AUTHORITY_MISMATCH", state["issue_codes"]
        )

    def test_inventory_rejects_malformed_localization_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [
                {
                    "id": "synthetic-1",
                    "source": "SOURCE",
                    "metadata": {
                        "source_language_authority": {
                            "schema": "parr0t.source-language-authority/v1",
                            "language": "synthetic-original",
                            "reason_code": "presentation_language",
                            "evidence_sha256": "d" * 64,
                        }
                    },
                }
            ]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-table", rows)

            with self.assertRaisesRegex(
                ConfigurationError, "localization authority is invalid"
            ):
                verify_inventory_pair(primary, independent)

    def test_method_specific_ids_can_share_a_canonical_comparison_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            primary_rows = [
                {
                    "id": "primary-label-id",
                    "source": "SOURCE_LABEL",
                    "metadata": {
                        "inventory_comparison_key": "physical-label-occurrence",
                        "ui_slot_role": "label",
                    },
                },
                {
                    "id": "primary-resource-id",
                    "source": "SOURCE_ONE",
                    "metadata": {
                        "inventory_comparison_key": "physical-occurrence-1",
                        "ui_slot_role": "value",
                        "ui_composed_with_ids": ["primary-label-id"],
                    },
                }
            ]
            independent_rows = [
                {
                    "id": "independent-label-id",
                    "source": "SOURCE_LABEL",
                    "metadata": {
                        "inventory_comparison_key": "physical-label-occurrence",
                        "ui_slot_role": "label",
                    },
                },
                {
                    "id": "independent-resource-id",
                    "source": "SOURCE_ONE",
                    "metadata": {
                        "inventory_comparison_key": "physical-occurrence-1",
                        "ui_slot_role": "value",
                        "ui_composed_with_ids": ["independent-label-id"],
                    },
                }
            ]
            write_inventory(primary, "synthetic-ast", primary_rows)
            write_inventory(independent, "synthetic-secondary", independent_rows)

            state = verify_inventory_pair(primary, independent)

        self.assertTrue(state["static_complete"])
        self.assertEqual(state["missing_from_primary_count"], 0)
        self.assertEqual(state["missing_from_independent_count"], 0)
        self.assertFalse(state["order_mismatch"])

    def test_disjoint_id_namespaces_are_not_counted_as_whole_content_loss(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            primary_rows = [
                {"id": f"primary-{index}", "source": f"SOURCE_{index}"}
                for index in range(10)
            ]
            independent_rows = [
                {"id": f"secondary-{index}", "source": f"SOURCE_{index}"}
                for index in range(10)
            ]
            write_inventory(primary, "synthetic-ast", primary_rows)
            write_inventory(independent, "synthetic-table", independent_rows)

            state = verify_inventory_pair(primary, independent)

        self.assertFalse(state["static_complete"])
        self.assertIn(
            "INVENTORY_IDENTITY_NAMESPACE_MISMATCH", state["issue_codes"]
        )
        self.assertEqual(state["identity_gate"]["status"], "namespace_mismatch")
        self.assertEqual(state["identity_gate"]["raw_id_overlap_count"], 0)
        self.assertTrue(
            state["identity_gate"]["source_multiset_overlap_measured"]
        )
        self.assertEqual(
            state["identity_gate"]["source_multiset_overlap_ratio"], 1.0
        )
        self.assertEqual(state["gap_score"], 2)

    def test_physical_comparison_keys_distinguish_extra_targets_from_namespace_loss(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            rows = [{"id": f"primary-{i}", "source": f"SOURCE_{i}",
                     "metadata": {"inventory_comparison_key": f"physical-slot-{i}"}} for i in range(10)]
            other = [{**row, "id": f"independent-{i}"} for i, row in enumerate(rows)]
            other.append({"id": "new-target", "source": "NEW SOURCE",
                          "metadata": {"inventory_comparison_key": "physical-slot-new"}})
            write_inventory(primary, "synthetic-primary", rows)
            write_inventory(independent, "synthetic-independent", other)
            state = verify_inventory_pair(primary, independent)
        self.assertNotIn("INVENTORY_IDENTITY_NAMESPACE_MISMATCH", state["issue_codes"])
        self.assertEqual(state["missing_from_primary_count"], 1)
        self.assertFalse(state["static_complete"])

    def test_equal_text_never_aliases_different_physical_occurrences(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            def row(identifier, slot):
                return {"id": identifier, "source": "REPEATED SYNTHETIC TEXT",
                        "metadata": {"inventory_comparison_key": slot}}
            write_inventory(primary, "synthetic-primary", [row("p-a", "slot-a"), row("p-b", "slot-b")])
            write_inventory(independent, "synthetic-independent", [row("s-a", "slot-a"), row("s-c", "slot-c")])
            state = verify_inventory_pair(primary, independent)
        self.assertEqual(state["missing_from_primary_count"], 1)
        self.assertEqual(state["missing_from_independent_count"], 1)
        self.assertFalse(state["static_complete"])

    def test_namespace_repair_cannot_hide_a_primary_union_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            rows = [{"id": f"p-{i}", "source": f"SOURCE_{i}"} for i in range(3)]
            write_inventory(primary, "synthetic-primary", rows)
            write_inventory(independent, "synthetic-independent", [{**row, "id": f"s-{i}"} for i, row in enumerate(rows)])
            first = save_inventory_attestation(root, primary, independent)
            self.assertIn("INVENTORY_IDENTITY_NAMESPACE_MISMATCH", first["issue_codes"])
            attestation = root / ".game-l10n/inventory-attestation.json"
            original = attestation.read_bytes()
            expanded = rows + [{"id": "added", "source": "ADDED SOURCE"}]
            write_inventory(primary, "synthetic-primary", expanded)
            write_inventory(independent, "synthetic-independent", expanded)
            with self.assertRaisesRegex(ConfigurationError, "before primary expansion"):
                save_inventory_attestation(root, primary, independent)
            self.assertEqual(attestation.read_bytes(), original)

    def test_saved_primary_identity_is_append_only_across_handoffs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [
                {"id": "stable-1", "source": "SOURCE_ONE"},
                {"id": "stable-2", "source": "SOURCE_TWO"},
            ]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-table", rows)
            first = save_inventory_attestation(root, primary, independent)

            extended = [*rows, {"id": "stable-3", "source": "SOURCE_THREE"}]
            write_inventory(primary, "synthetic-ast", extended)
            write_inventory(independent, "synthetic-table", extended)
            second = save_inventory_attestation(root, primary, independent)

            rewritten = [
                {"id": "replacement-1", "source": "SOURCE_ONE"},
                {"id": "replacement-2", "source": "SOURCE_TWO"},
                {"id": "replacement-3", "source": "SOURCE_THREE"},
            ]
            write_inventory(primary, "synthetic-ast", rewritten)
            write_inventory(independent, "synthetic-table", rewritten)
            with self.assertRaisesRegex(
                ConfigurationError, "E_INVENTORY_PRIMARY_IDENTITY_DRIFT"
            ):
                save_inventory_attestation(root, primary, independent)

        self.assertEqual(
            first["primary_identity_binding"]["policy"],
            "append_only_preserve_existing_id_order",
        )
        self.assertEqual(second["primary_identity_binding"]["records"], 3)

    def test_inventory_comparison_keys_must_be_unique(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [
                {
                    "id": "first",
                    "source": "SOURCE_ONE",
                    "metadata": {"inventory_comparison_key": "same-occurrence"},
                },
                {
                    "id": "second",
                    "source": "SOURCE_TWO",
                    "metadata": {"inventory_comparison_key": "same-occurrence"},
                },
            ]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-secondary", rows)

            with self.assertRaisesRegex(ConfigurationError, "duplicate comparison key"):
                verify_inventory_pair(primary, independent)

    def test_independent_inventory_must_confirm_control_storage_projection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            metadata = {"storage_role": "lookup_key", "display_projection_required": True,
                        "display_binding_id": "synthetic-render-sink"}
            write_inventory(primary, "synthetic-primary", [{"id": "same-target", "source": "SYNTHETIC",
                            "metadata": metadata}])
            write_inventory(independent, "synthetic-independent", [{"id": "same-target", "source": "SYNTHETIC",
                            "metadata": {**metadata, "display_projection_required": False}}])
            state = verify_inventory_pair(primary, independent)
        self.assertEqual(state["ui_composition_mismatch_count"], 1)
        self.assertFalse(state["static_complete"])

    def test_denominator_growth_does_not_reset_no_progress_observations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            rows = [{"id": f"stable-{i}", "source": f"SOURCE_{i}"} for i in range(3)]
            write_inventory(primary, "synthetic-primary", rows[:2])
            write_inventory(independent, "synthetic-independent", rows[:1])
            first = save_inventory_attestation(root, primary, independent)
            write_inventory(primary, "synthetic-primary", rows)
            changed = save_inventory_attestation(root, primary, independent)
        self.assertGreater(changed["gap_score"], first["gap_score"])
        self.assertEqual(changed["reconciliation"]["progress_state"], "changed")
        self.assertEqual(changed["reconciliation"]["unchanged_observations"], 1)

    def test_partial_authority_repair_is_progress_before_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            rows = [{"id": "stable", "source": "SYNTHETIC",
                     "metadata": {"terminology_concept_ids": ["synthetic-concept"]}}]
            write_inventory(primary, "synthetic-primary", rows, declared_complete=False)
            write_inventory(independent, "synthetic-independent", [
                {"id": "stable", "source": "SYNTHETIC"}
            ], declared_complete=False)
            first = save_inventory_attestation(root, primary, independent)
            write_inventory(independent, "synthetic-independent", rows, declared_complete=False)
            repaired = save_inventory_attestation(root, primary, independent)

        self.assertEqual(first["gap_score"], 2)
        self.assertEqual(first["agreed_target_count"], 0)
        self.assertEqual(repaired["gap_score"], 1)
        self.assertEqual(repaired["agreed_target_count"], 1)
        self.assertEqual(repaired["reconciliation"]["progress_state"], "improved")
        self.assertEqual(repaired["reconciliation"]["unchanged_observations"], 0)
        self.assertEqual(repaired["reconciliation"]["gap_vector"]["localization_authority_mismatch_count"], 0)
        self.assertEqual(repaired["issue_codes"], ["INVENTORY_NOT_DECLARED_COMPLETE"])
        self.assertTrue(repaired["continuation_required"])

    def test_input_churn_is_changed_not_identical_evidence_or_progress(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, independent = root / "primary.json", root / "independent.json"
            rows = [{"id": "stable", "source": "SYNTHETIC"}]
            for path, method in ((primary, "synthetic-primary"), (independent, "synthetic-independent")):
                write_inventory(path, method, rows, declared_complete=False)
            save_inventory_attestation(root, primary, independent)
            write_inventory(independent, "synthetic-independent", [
                {**rows[0], "metadata": {"synthetic_evidence_revision": 2}}
            ], declared_complete=False)
            changed = save_inventory_attestation(root, primary, independent)
            unchanged = save_inventory_attestation(root, primary, independent)

        self.assertEqual(changed["gap_score"], 1)
        self.assertEqual(changed["agreed_target_count"], 1)
        self.assertEqual(changed["reconciliation"]["progress_state"], "changed")
        self.assertEqual(changed["reconciliation"]["unchanged_observations"], 1)
        self.assertEqual(unchanged["reconciliation"]["progress_state"], "unchanged")
        self.assertEqual(unchanged["reconciliation"]["unchanged_observations"], 2)

    def test_saved_inventory_attestation_records_measured_gap_progress(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            rows = [
                {"id": "first", "source": "SOURCE_ONE"},
                {"id": "second", "source": "SOURCE_TWO"},
            ]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-secondary", rows[:1])
            first = save_inventory_attestation(root, primary, independent)

            write_inventory(independent, "synthetic-secondary", rows)
            second = save_inventory_attestation(root, primary, independent)

        self.assertEqual(first["reconciliation"]["progress_state"], "initial")
        self.assertTrue(first["reconciliation"]["continuation_required"])
        self.assertEqual(second["reconciliation"]["progress_state"], "complete")
        self.assertFalse(second["reconciliation"]["continuation_required"])
        self.assertFalse(second["reconciliation"]["terminal"])

    def test_independent_inventory_must_confirm_ui_composition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            primary_rows = [
                {
                    "id": "synthetic-state",
                    "source": "SOURCE_STATE",
                    "metadata": {
                        "ui_slot_role": "state_value",
                        "ui_state_semantics": "enabled",
                        "ui_composed_with_ids": ["synthetic-label"],
                    },
                }
            ]
            independent_rows = [
                {
                    "id": "synthetic-state",
                    "source": "SOURCE_STATE",
                    "metadata": {"ui_slot_role": "standalone"},
                }
            ]
            write_inventory(primary, "synthetic-ast", primary_rows)
            write_inventory(independent, "synthetic-secondary", independent_rows)

            state = verify_inventory_pair(primary, independent)

        self.assertFalse(state["static_complete"])
        self.assertEqual(state["ui_composition_mismatch_count"], 1)
        self.assertIn("INVENTORY_UI_COMPOSITION_MISMATCH", state["issue_codes"])

    def test_completion_separates_manifest_review_and_runtime_claims(self) -> None:
        segment = Segment("synthetic-1", "SOURCE_ONE")
        text = "TARGET_ONE"
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text=text,
            status="reviewed",
            reviewer="synthetic-reviewer",
            acceptance_authority="reviewer",
            candidate_digest=stable_hash(text),
            candidate_generation=1,
            attempts=[
                AttemptRecord(
                    stage="review",
                    provider="synthetic-reviewer",
                    status="approved",
                    candidate_generation=1,
                )
            ],
        )
        inventory = {
            "status": "static_verified",
            "static_complete": True,
            "primary_segments": 1,
            "primary_fingerprint": "synthetic-inventory-fingerprint",
        }
        runtime = {"status": "not_run", "runtime_complete": False, "issue_codes": ["REAL_RUNTIME_NOT_EXECUTED"]}

        state = completion_attestation(
            [segment],
            [result],
            inventory_segments=[segment],
            inventory=inventory,
            runtime=runtime,
            review_required=True,
        )

        self.assertTrue(state["result_alignment"]["complete"])
        self.assertTrue(state["semantic_review"]["complete"])
        self.assertTrue(state["static_completion"])
        self.assertEqual(
            state["source_inventory"]["fingerprint"],
            "synthetic-inventory-fingerprint",
        )
        self.assertFalse(state["runtime_completion"])
        self.assertIn("REAL_RUNTIME_NOT_EXECUTED", state["issue_codes"])

    def test_operational_blocking_failure_is_queued_and_patch_must_hold(self) -> None:
        segment = Segment(
            "synthetic-critical",
            "SOURCE_CRITICAL",
            metadata={"blocking_on_failure": True},
        )
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text=segment.source,
            status="source_preserved",
            attempts=[
                AttemptRecord(
                    stage="translate",
                    provider="synthetic-provider",
                    status="error",
                    reason="rate_limited",
                    issue_code="rate_limited",
                )
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = update_failure_queue(
                root,
                [segment],
                [result],
                inventory_fingerprint="synthetic-fingerprint",
            )
            loaded = load_failure_queue(root, "synthetic-fingerprint")

        self.assertEqual(state["operational_count"], 1)
        self.assertEqual(state["blocking_count"], 1)
        self.assertEqual(state["pending_count"], 0)
        self.assertEqual(state["terminal_count"], 1)
        self.assertFalse(
            loaded["terminal_entries"][0]["retryable"]
        )

    def test_integrity_source_preservation_keeps_terminal_provenance(self) -> None:
        segment = Segment("synthetic-integrity", "SOURCE_INTEGRITY")
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text=segment.source,
            status="source_preserved",
            resolution_code=FailureCode.INTEGRITY_INVALID.value,
            attempts=[
                AttemptRecord(
                    stage="translate",
                    provider="synthetic-provider",
                    status="error",
                    issue_code=FailureCode.TIMEOUT.value,
                ),
                AttemptRecord(
                    stage="delivery-integrity",
                    provider="core",
                    status="rejected",
                    issue_code=FailureCode.INTEGRITY_INVALID.value,
                ),
            ],
        )
        completion = completion_attestation(
            [segment],
            [result],
            inventory_segments=[segment],
            inventory={
                "status": "static_verified",
                "static_complete": True,
                "primary_segments": 1,
                "primary_fingerprint": "synthetic-fingerprint",
            },
            runtime={"runtime_complete": False, "issue_codes": []},
            review_required=True,
        )
        with tempfile.TemporaryDirectory() as directory:
            queue = update_failure_queue(
                Path(directory),
                [segment],
                [result],
                inventory_fingerprint="synthetic-fingerprint",
            )

        self.assertIn(
            "SOURCE_PRESERVED_AFTER_INTEGRITY_REJECTION",
            completion["issue_codes"],
        )
        self.assertNotIn(
            "SOURCE_PRESERVED_AFTER_ROUTE_EXHAUSTION",
            completion["issue_codes"],
        )
        self.assertEqual(queue["operational_count"], 0)
        self.assertEqual(queue["terminal_entries"][0]["category"], "integrity")
        self.assertEqual(
            queue["terminal_entries"][0]["failure_codes"],
            [FailureCode.INTEGRITY_INVALID.value, FailureCode.TIMEOUT.value],
        )

    def test_completion_rejects_reviewed_output_in_the_wrong_language(self) -> None:
        segment = Segment("dialogue-1", "Original source dialogue")
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text="This remains untranslated English prose.",
            status="reviewed",
            acceptance_authority="reviewer",
            candidate_generation=1,
            candidate_digest=stable_hash("This remains untranslated English prose."),
            attempts=[
                AttemptRecord(
                    stage="review",
                    provider="synthetic-reviewer",
                    status="approved",
                    candidate_generation=1,
                )
            ],
        )
        state = completion_attestation(
            [segment],
            [result],
            inventory_segments=[segment],
            inventory={
                "status": "static_verified",
                "static_complete": True,
                "primary_segments": 1,
                "primary_fingerprint": "fixture",
            },
            runtime={"runtime_complete": False, "issue_codes": []},
            review_required=True,
            target_language="ko",
            language_binding=DEFAULT_LANGUAGE_BINDING,
        )

        self.assertFalse(state["target_language"]["complete"])
        self.assertEqual(state["target_language"]["mismatch_count"], 1)
        self.assertFalse(state["target_completion"])
        self.assertIn("TARGET_LANGUAGE_MISMATCH", state["issue_codes"])

    def test_blocking_failure_emits_checkpoint_but_no_patch(self) -> None:
        segment = Segment(
            "synthetic-critical",
            "SOURCE_CRITICAL",
            metadata={"blocking_on_failure": True},
        )
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text=segment.source,
            status="source_preserved",
            attempts=[
                AttemptRecord(
                    stage="translate",
                    provider="synthetic-provider",
                    status="error",
                    reason="timeout",
                    issue_code="timeout",
                )
            ],
        )
        inventory = {
            "status": "static_verified",
            "static_complete": True,
            "primary_segments": 1,
            "primary_fingerprint": "synthetic-fingerprint",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            sdk.mkdir()
            root = root / "work"
            initialize_workspace(root, sdk, git_choice="disabled")
            destination = root / "patch.json"
            summary, exit_code = _finalize_translation_results(
                work_dir=root,
                target_segments=[segment],
                inventory_segments=[segment],
                results=[result],
                destination=destination,
                inventory_state=inventory,
                review_required=True,
                language_binding_state=DEFAULT_LANGUAGE_BINDING,
            )

            self.assertFalse(destination.exists())
            self.assertTrue(Path(summary["held_checkpoint"]).exists())
        self.assertEqual(exit_code, 3)
        self.assertEqual(summary["status"], "held")
        self.assertFalse(summary["artifact_emitted"])

    def test_nonblocking_source_preservation_is_terminal_and_packable(self) -> None:
        segment = Segment("synthetic-optional", "SOURCE_OPTIONAL")
        result = TranslationResult(
            segment_id=segment.id,
            source=segment.source,
            text=segment.source,
            status="source_preserved",
            attempts=[
                AttemptRecord(
                    stage="translate",
                    provider="synthetic-provider",
                    status="error",
                    reason="quota_exhausted",
                    issue_code="quota_exhausted",
                )
            ],
        )
        inventory = {
            "status": "static_verified",
            "static_complete": True,
            "primary_segments": 1,
            "primary_fingerprint": "synthetic-fingerprint",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "sdk"
            sdk.mkdir()
            root = root / "work"
            initialize_workspace(root, sdk, git_choice="disabled")
            destination = root / "patch.json"
            summary, exit_code = _finalize_translation_results(
                work_dir=root,
                target_segments=[segment],
                inventory_segments=[segment],
                results=[result],
                destination=destination,
                inventory_state=inventory,
                review_required=True,
                language_binding_state=DEFAULT_LANGUAGE_BINDING,
            )
            queue = json.loads(
                (root / ".game-l10n" / "failure-queue.json").read_text(
                    encoding="utf-8"
                )
            )
            completion = json.loads(
                (root / ".game-l10n" / "completion-attestation.json").read_text(
                    encoding="utf-8"
                )
            )
            destination_exists = destination.exists()

        self.assertEqual(exit_code, 0)
        self.assertTrue(destination_exists)
        self.assertTrue(summary["artifact_emitted"])
        self.assertEqual(queue["pending_count"], 0)
        self.assertEqual(queue["terminal_count"], 1)
        self.assertTrue(completion["static_completion"])
        self.assertFalse(completion["semantic_completion"])

    def test_runtime_defaults_to_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = runtime_coverage_state(Path(directory), "synthetic-fingerprint")
        self.assertEqual(state["status"], "not_run")
        self.assertFalse(state["runtime_complete"])

    def test_runtime_completion_requires_observing_every_inventory_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.json"
            independent = root / "independent.json"
            report = root / "runtime.json"
            rows = [
                {"id": "synthetic-1", "source": "SOURCE_ONE"},
                {"id": "synthetic-2", "source": "SOURCE_TWO"},
            ]
            write_inventory(primary, "synthetic-ast", rows)
            write_inventory(independent, "synthetic-secondary", rows)
            inventory = save_inventory_attestation(root, primary, independent)
            report.write_text(
                json.dumps(
                    {
                        "schema": "parr0t.runtime-coverage.v1",
                        "inventory_fingerprint": inventory["primary_fingerprint"],
                        "observation_method": "synthetic-observer",
                        "observed_target_ids": ["synthetic-1"],
                        "unmatched_visible_count": 0,
                        "untranslated_visible_count": 0,
                        "unvisited_state_count": 0,
                        "known_unobservable_categories": [],
                    }
                ),
                encoding="utf-8",
            )

            state = record_runtime_coverage(root, report)

        self.assertFalse(state["runtime_complete"])
        self.assertEqual(state["unobserved_target_count"], 1)


if __name__ == "__main__":
    unittest.main()
