"""Read-only MZ reviewed ZIP accounting against hash-bound original operands."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import ZipFile

from .errors import ConfigurationError
from .release_checkpoint import CHECKPOINT_NAME
from .steam import MANIFEST_NAME
from .models import Segment
from .store import stable_hash

SCHEMA = "parr0t.mz-reviewed-package-audit.v1"
SLICES = ("common_events", "other_files", "residual_japanese")
_KANA = re.compile(r"[\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fd-\u30ff\uff66-\uff9d\U0001b000-\U0001b16f]")
_GROUPS = ("dialogue", "scroll", "speaker", "choices", "database_and_ui", "nonlexical_dialogue")
_COLUMNS = ("original", "reviewed_changed", "unchanged", "other_change")
_INCLUDED = ("stock_display", "nonlexical_dialogue", "stock_orphan_continuation", "stock_control_operand", "unclassified", "unavailable_original", "payload_mismatch")
_META = ("bound_source_files", "verified_original_files", "original_from_backup", "included_total")
_DB = {
    "Actors.json": ("name", "nickname", "profile"), "Classes.json": ("name",),
    "Skills.json": ("name", "description", "message1", "message2"),
    "Items.json": ("name", "description"), "Weapons.json": ("name", "description"),
    "Armors.json": ("name", "description"), "Enemies.json": ("name",),
    "States.json": ("name", "message1", "message2", "message3", "message4"),
}


def path_scope(name: str) -> str:
    return "common_events" if PurePosixPath(name).name == "CommonEvents.json" else "other_files"


def _dialogue_reuse_counts(segments: list[Segment], targets: dict[str, str]) -> dict[str, int]:
    """Count strict reuse candidates; do not issue inherited review approvals."""
    groups: set[str] = set()
    eligible = 0
    for segment in segments:
        metadata = segment.metadata
        if targets.get(segment.id) != sha256(segment.source.encode("utf-8")).hexdigest():
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
        occurrence = re.fullmatch(
            r"(root:\d+/(?:[^#]+/)?CommonEvents\.json#/\d+/list/)\d+/parameters/0", segment.id,
        )
        context = metadata.get("parr0t_focused_context")
        evidence = metadata.get("display_scope_evidence", {})
        if (not occurrence or metadata.get("context") not in {"event:401", "event:405"}
                or evidence.get("kind") != "positive_display_binding"
                or evidence.get("binding_basis") != "format_field"
                or metadata.get("display_binding_id") != segment.id
                or not isinstance(context, dict) or not metadata.get("parr0t_context_fragment_id")
                or re.search(r"[\\%{}<>]", segment.source)):
            continue
        narrative = context.get("narrative_context") or {}
        dialogue = narrative.get("current_dialogue_context") or {}
        if (not narrative.get("current_scene") or not dialogue
                or not (segment.speaker or dialogue.get("speaker"))):
            continue
        semantic_metadata = {
            key: value for key, value in metadata.items()
            if key not in {"location", "inventory_comparison_key", "display_binding_id",
                           "display_scope_evidence"}
        }
        groups.add(stable_hash([
            occurrence[1], segment.source, segment.speaker, segment.scene, segment.previous, segment.next,
            semantic_metadata, {key: value for key, value in evidence.items() if key != "evidence_fingerprint"},
        ]))
        eligible += 1
    return {
        "qualified_positions": len(segments), "positions_with_reuse_evidence": eligible,
        "distinct_context_groups": len(groups), "additional_exact_context_matches": eligible - len(groups),
    }


def _original(root: Path, name: str, digest: str, backups: tuple[str, ...]):
    for n, candidate in enumerate((name, *backups)):
        relative = PurePosixPath(candidate)
        if relative.is_absolute() or ".." in relative.parts or "\\" in candidate or ":" in candidate:
            continue
        path = root.joinpath(*relative.parts)
        if path.resolve() != path or not path.is_relative_to(root):
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if sha256(raw).hexdigest() == digest:
            return json.loads(raw.decode("utf-8-sig")), bool(n)
    return None, False


def _value(document, path):
    try:
        for component in path:
            document = document[int(component)] if isinstance(document, list) else document[component]
        return document
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _pointer(parts) -> str:
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _parts(location: str) -> tuple[str, ...]:
    if not location.startswith("/"):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in location[1:].split("/"))


def _event_lists(name, document):
    if name.startswith("Map") and isinstance(document, dict):
        prefix, events = ("events",), document.get("events", ())
    elif isinstance(document, list) and name in {"CommonEvents.json", "Troops.json"}:
        prefix, events = (), document
    else:
        return
    for i, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        if name == "CommonEvents.json":
            yield (i, "list"), event.get("list", ())
        else:
            for j, page in enumerate(event.get("pages", ())):
                yield (*prefix, i, "pages", j, "list"), page.get("list", ())


def stock_operands(name, document):
    """Yield player-display roles and clearly non-display-in-stock command slots."""
    if name in _DB and isinstance(document, list):
        for index, row in enumerate(document):
            if isinstance(row, dict):
                for field in _DB[name]:
                    if field in row:
                        yield (index, field), row[field], "database_and_ui"
    elif name == "System.json" and isinstance(document, dict):
        for field in ("gameTitle", "currencyUnit"):
            yield (field,), document.get(field), "database_and_ui"
        for field in ("armorTypes", "elements", "equipTypes", "skillTypes", "weaponTypes"):
            for i, value in enumerate(document.get(field, ())):
                yield (field, i), value, "database_and_ui"
        terms = document.get("terms", {})
        for field in ("basic", "commands", "params"):
            for i, value in enumerate(terms.get(field, ())):
                yield ("terms", field, i), value, "database_and_ui"
        for key, value in terms.get("messages", {}).items():
            yield ("terms", "messages", key), value, "database_and_ui"
    elif name.startswith("Map") and isinstance(document, dict):
        yield ("displayName",), document.get("displayName"), "database_and_ui"
    for base, rows in _event_lists(name, document):
        expected = indent = None
        for i, command in enumerate(rows):
            code, level, args = command["code"], command["indent"], command["parameters"]
            operand = (*base, i, "parameters")
            if code in (401, 405):
                bound = (code, level) == (expected, indent)
                if args:
                    role = ("dialogue" if code == 401 else "scroll") if bound else "stock_orphan_continuation"
                    yield (*operand, 0), args[0], role
                if not bound:
                    expected = indent = None
                continue
            expected, indent = {101: 401, 105: 405}.get(code), level
            if code == 101 and len(args) > 4:
                yield (*operand, 4), args[4], "speaker"
            elif code == 102 and args and isinstance(args[0], list):
                for j, value in enumerate(args[0]):
                    yield (*operand, 0, j), value, "choices"
            elif code in (320, 324, 325) and len(args) > 1:
                yield (*operand, 1), args[1], "database_and_ui"
            elif code in (108, 408, 118, 119) and args:
                yield (*operand, 0), args[0], "stock_control_operand"
            elif code == 402 and len(args) > 1:
                yield (*operand, 1), args[1], "stock_control_operand"


def account_file(name, original, patched, shipped, controls, groups, included, included_changed, distinct, *, missing=None):
    recognized = {}
    for parts, source, role in stock_operands(name, original):
        if not isinstance(source, str) or not source.strip():
            continue
        location = _pointer(parts)
        if role in ("dialogue", "scroll") and not any(char.isalpha() for char in controls.sub("", source)):
            role = "nonlexical_dialogue"
        if location in shipped:
            recognized[location] = role
        if role not in groups:
            continue
        actual = _value(patched, tuple(map(str, parts)))
        category = groups[role]
        category["original"] += 1
        record = shipped.get(location)
        if source == actual:
            category["unchanged"] += 1
            if missing is not None and record is None and role in {"dialogue", "scroll"}:
                missing[location] = sha256(source.encode("utf-8")).hexdigest()
        elif record and record["target"] == actual:
            category["reviewed_changed"] += 1
        else:
            category["other_change"] += 1
        if role == "dialogue":
            distinct["original"].add(source)
            if source == actual:
                distinct["unchanged"].add(source)
    for location, record in shipped.items():
        parts = _parts(location)
        source, target = _value(original, parts), _value(patched, parts)
        if (not isinstance(source, str) or sha256(source.encode("utf-8")).hexdigest() != record["source_sha256"]
                or target != record["target"]):
            included["payload_mismatch"] += 1
            continue
        role = recognized.get(location, "unclassified")
        category = "stock_display" if role in _GROUPS and role != "nonlexical_dialogue" else role
        included[category] += 1
        included_changed[category] += source != target


def _residual_operands(name, original, patched, shipped, controls):
    roles = {"dialogue", "scroll", "speaker", "choices", "database_and_ui"}
    originals = {parts: (value, role) for parts, value, role in stock_operands(name, original)
                 if role in roles}
    for parts, actual, role in stock_operands(name, patched):
        if role not in roles or not isinstance(actual, str) or not _KANA.search(controls.sub("", actual)):
            continue
        source, source_role = originals.get(parts, (None, None))
        location = _pointer(parts)
        record = shipped.get(location)
        if not isinstance(source, str) or source_role != role:
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
        source_digest = sha256(source.encode("utf-8")).hexdigest()
        if (record is None and source != actual) or (record is not None and (
                record["source_sha256"] != source_digest or record["target"] != actual)):
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
        yield location, source_digest, sha256(actual.encode("utf-8")).hexdigest()


def _residual_seed_rows(cohort, worksets, retained):
    sources = cohort["targets"]
    surfaces = {}
    for surface, ids in cohort["surface_groups"].items():
        for target in ids:
            if target in surfaces:
                raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
            surfaces[target] = surface
    if surfaces.keys() != sources.keys():
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
    reused = {surfaces[target] for target, source in retained.items()
              if target in sources and sources[target] == surfaces[target] == sha256(source.encode("utf-8")).hexdigest()}
    seeds = {}
    for rows in worksets:
        for row in rows:
            if row.id not in sources or not row.metadata.get("parr0t_context_fragment_id"):
                continue
            surface = surfaces[row.id]
            if surface in reused or surface in seeds:
                continue
            if sources[row.id] == surface == sha256(row.source.encode("utf-8")).hexdigest():
                seeds[surface] = row
    return list(seeds.values()), len(reused)




def run_reviewed_package_audit(work: Path, task: dict) -> None:
    from .cli import _reviewed_text_engine_controls
    from .data_plane_task import _atomic_json

    binding = task["mz_reviewed_package_audit"]
    archive_path = work / binding["package"]
    inventory_path = work / binding["inventory"]
    inventory_raw = inventory_path.read_bytes()
    if (sha256(archive_path.read_bytes()).hexdigest() != binding["package_sha256"]
            or sha256(inventory_raw).hexdigest() != binding["inventory_sha256"]):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
    inventory = json.loads(inventory_raw)
    del inventory_raw
    coverage = inventory["coverage"]
    original_files = {(x["source_root_index"], x["relative_path"]): x["sha256"] for x in coverage["source_bindings"]}
    restoration = {(x["source_root_index"], x["relative_path"]): x["backup_relative_path"]
                   for x in coverage.get("source_restore_bindings", ())}
    del inventory, coverage
    controlled = _reviewed_text_engine_controls(work, task["sdk_activation"])
    if controlled is None:
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
    scope = binding["scope"]
    regions = {(i, PurePosixPath(name).parent) for i, name in original_files
               if PurePosixPath(name).name == "CommonEvents.json"
               and (i, str(PurePosixPath(name).with_name("System.json"))) in original_files}
    if len(regions) != 1:
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_ROOT")
    stocked = set(_DB) | {"System.json", "CommonEvents.json", "Troops.json"}
    keys = {(i, name) for i, name in original_files if path_scope(name) == scope
            and (i, PurePosixPath(name).parent) in regions
            and (PurePosixPath(name).name in stocked or re.fullmatch(r"Map\d+\.json", PurePosixPath(name).name))}
    groups = {role: dict.fromkeys(_COLUMNS, 0) for role in _GROUPS}
    included = dict.fromkeys(_INCLUDED, 0)
    included_changed = dict.fromkeys(_INCLUDED, 0)
    meta = dict.fromkeys(_META, 0)
    distinct = {"original": set(), "unchanged": set()}
    pending = {} if binding.get("stage_missing_dialogue") else None
    residual = scope == "residual_japanese"
    surfaces = defaultdict(list) if residual else None
    with ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read(MANIFEST_NAME))
        backups = {x["path"]: x["backup_path"] for x in manifest["installer"]["replace_files"]}
        checkpoint = json.loads(archive.read(CHECKPOINT_NAME))
        names = set(archive.namelist())
        if residual:
            keys = {(i, name) for i, name in original_files
                    if (i, PurePosixPath(name).parent) in regions
                    and (PurePosixPath(name).name in stocked
                         or re.fullmatch(r"Map\d+\.json", PurePosixPath(name).name))}
            packaged_data = {item["path"] for item in manifest["files"]
                             if PurePosixPath(item["path"]).name in stocked
                             or re.fullmatch(r"Map\d+\.json", PurePosixPath(item["path"]).name)}
            if (not any(PurePosixPath(name).name == "CommonEvents.json" for _, name in keys)
                    or not packaged_data <= {name for _, name in keys}
                    or not all("payload/" + name in names for name in packaged_data)):
                raise ConfigurationError("E_MZ_REVIEWED_AUDIT_ROOT")
        records = defaultdict(dict)
        for record in checkpoint["entries"]:
            match = re.fullmatch(r"root:(\d+)/([^#]+)#(.+)", record["id"])
            if not match:
                raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
            i, name, location = match.groups()
            key = int(i), name
            if residual and key not in keys:
                continue
            if not residual and path_scope(name) != scope:
                continue
            if key not in original_files or location in records[key]:
                raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
            if name.endswith(".json") and not location.startswith("/"):
                raise ConfigurationError("E_MZ_REVIEWED_AUDIT_BINDING")
            records[key][location] = record
            keys.add(key)
            meta["included_total"] += 1
        meta["bound_source_files"] = len(keys)
        for key in sorted(keys):
            i, name = key
            shipped = records.get(key, {})
            if not name.endswith(".json"):
                included["unclassified"] += len(shipped)
                continue
            candidates = tuple(x for x in (restoration.get(key), backups.get(name)) if x)
            original, backup = _original(Path(task["source_roots"][i]), name, original_files[key], candidates)
            if original is None:
                included["unavailable_original"] += len(shipped)
                continue
            meta["verified_original_files"] += 1
            meta["original_from_backup"] += backup
            payload_path = "payload/" + name
            if shipped and payload_path not in names:
                included["payload_mismatch"] += len(shipped)
                shipped = {}
            patched = json.loads(archive.read(payload_path).decode("utf-8-sig")) if payload_path in names else original
            missing = {} if pending is not None and not residual else None
            account_file(PurePosixPath(name).name, original, patched, shipped, controlled,
                         groups, included, included_changed, distinct, missing=missing)
            if missing is not None:
                pending.update((f"root:{i}/{name}#{location}", digest) for location, digest in missing.items())
            if residual:
                for location, source_digest, surface_digest in _residual_operands(
                        PurePosixPath(name).name, original, patched, shipped, controlled):
                    target = f"root:{i}/{name}#{location}"
                    pending[target] = source_digest
                    surfaces[surface_digest].append(target)
    report = {"schema": SCHEMA, "task_id": task["task_id"], "scope": scope, "groups": groups,
              "included": included, "included_changed": included_changed, "files": meta,
              "distinct_dialogue": {key: len(values) for key, values in distinct.items()}}
    if pending is not None:
        if meta["verified_original_files"] != meta["bound_source_files"]:
            raise ConfigurationError("E_MZ_REVIEWED_AUDIT_ROOT")
        cohort = (work / task["output_artifact"]).with_suffix(".missing-dialogue.json")
        ledger = {"task_id": task["task_id"], "inventory": binding["inventory"],
                  "inventory_sha256": binding["inventory_sha256"], "targets": pending}
        if residual:
            ledger["surface_groups"] = dict(surfaces)
        _atomic_json(cohort, ledger)
        report["work_cohort"] = {"targets": len(pending), "sha256": sha256(cohort.read_bytes()).hexdigest()}
        if residual:
            report["work_cohort"]["distinct_strings"] = len(surfaces)
    validate_reviewed_package_audit(report, task["task_id"], scope)
    _atomic_json(work / task["output_artifact"], report)


def validate_reviewed_package_audit(report: dict, task_id: str, scope: str) -> None:
    def counts(value, keys):
        return isinstance(value, dict) and set(value) == set(keys) and all(type(n) is int and n >= 0 for n in value.values())

    if not isinstance(report, dict):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_REPORT")
    cohort = report.get("work_cohort")
    cohort_fields = {"targets", "sha256", "distinct_strings"} if scope == "residual_japanese" else {"targets", "sha256"}
    if "work_cohort" in report and (not isinstance(cohort, dict) or set(cohort) != cohort_fields
            or type(cohort["targets"]) is not int or cohort["targets"] < 0
            or not isinstance(cohort["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", cohort["sha256"]) is None):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_REPORT")
    if scope == "residual_japanese" and (not cohort or type(cohort["distinct_strings"]) is not int
            or not 0 <= cohort["distinct_strings"] <= cohort["targets"]):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_REPORT")
    if (set(report) - {"work_cohort"} != {"schema", "task_id", "scope", "groups", "included", "included_changed", "files", "distinct_dialogue"}
            or report["schema"] != SCHEMA or report["task_id"] != task_id or report["scope"] != scope or scope not in SLICES
            or not isinstance(report["groups"], dict) or set(report["groups"]) != set(_GROUPS)
            or any(not counts(g, _COLUMNS) or g["original"] != g["reviewed_changed"] + g["unchanged"] + g["other_change"] for g in report["groups"].values())
            or not counts(report["included"], _INCLUDED) or not counts(report["files"], _META)
            or not counts(report["included_changed"], _INCLUDED)
            or any(n > report["included"][key] for key, n in report["included_changed"].items())
            or sum(report["included"].values()) != report["files"]["included_total"]
            or not counts(report["distinct_dialogue"], ("original", "unchanged"))
            or report["files"]["original_from_backup"] > report["files"]["verified_original_files"]
            or report["files"]["verified_original_files"] > report["files"]["bound_source_files"]):
        raise ConfigurationError("E_MZ_REVIEWED_AUDIT_REPORT")
