"""Count physical RPG Maker MZ message operands without exposing source text."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .errors import ConfigurationError
from .inventory_scope import inventory_scope

_SCHEMA = "parr0t.mz-common-event-count-audit.v1"
_METRICS = (
    "events", "direct_trigger_events", "command_rows", "message_headers", "scroll_headers",
    "raw_message_lines", "raw_scroll_lines", "bound_nonempty_message_lines",
    "bound_nonempty_scroll_lines", "events_with_bound_lines", "largest_event_by_bound_lines",
)
_CALLER_METRICS = (
    "registered_maps", "registered_troops", "fixed_origin_maps", "registered_map_message_headers",
    "direct_map_common_event_ids", "registered_item_skill_common_event_ids",
    "fixed_entry_common_events", "fixed_entry_common_lines",
    "registered_caller_common_events", "registered_caller_common_lines",
    "common_events_without_numeric_caller_path", "lines_without_numeric_caller_path",
    "opaque_command_rows",
)
_COMMENT_REFERENCES = {
    "explicit_accessor_scripts": re.compile(r"\b(?:command108|command408|_comments)\b"),
    "literal_command_code_scripts": re.compile(r"\b(?:case\s+(?:108|408)\s*:|code\s*[!=]=+\s*(?:108|408)\b)"),
    "event_list_reader_scripts": re.compile(r"\b(?:event|commonEvent)\s*\([^)]*\)\s*\.\s*list\b|\$dataCommonEvents\b"),
    "message_sink_scripts": re.compile(r"\b(?:drawText(?:Ex)?|Window_Message|Game_Message|addText)\b|\$gameMessage\b"),
    "opaque_loader_scripts": re.compile(r"\b(?:eval\s*\(|new\s+Function\s*\(|loadScript\s*\()"),
}
_COMMENT_CONSUMER_COUNTS = {
    "registered_enabled", "read_scripts", "unavailable_enabled_scripts", "direct_marker_and_sink_scripts",
    *_COMMENT_REFERENCES,
}
_CATALOG_METRICS = {"physical_speaker_labels", "physical_choice_labels", "physical_choice_branch_labels",
                    "primary", "independent"}
_CATALOG_COUNTS = {"rows", "common_event_rows", "common_event_blank_rows", "common_event_distinct_sources",
                   "common_event_rows_with_exact_operand", "common_event_operand_mismatches",
                   "matched_message_lines", "matched_speaker_labels", "matched_visible_choices",
                   "matched_choice_branch_labels", "matched_other_operands"}
_CORRECTION_COUNTS = {"retired_rows", "proven_non_display_rows", "control_projection_rows",
                      "active_comment_projection_rows", "active_same_operand_comment_projection_rows",
                      "projection_constraints", "active_storage_projection_rows",
                      "active_projection_with_non_display_peer", "pending_common_event_origins",
                      "pending_map_origins", "pending_troop_origins", "pending_other_origins"}
_PROJECTION_ERROR_COUNTS = {"projection_error_" + reason for reason in (
    "undeclared", "missing", "ambiguous", "wrong_origin", "storage", "no_display_evidence",
)}
_COMMON_RESOURCE = re.compile(r"(?<![a-z])common[-_ ]?events?(?![a-z])", re.IGNORECASE)
_MAP_RESOURCE = re.compile(r"(?<![a-z])map\d+(?=[.\/:#\\]|$)", re.IGNORECASE)
_TROOP_RESOURCE = re.compile(r"(?<![a-z])troops?(?=[.\/:#\\]|$)", re.IGNORECASE)
_COMMON_OPERAND = re.compile(r"(?:^|[/:#])(\d+)[/:]list[/:](\d+)[/:]parameters[/:](\d+)(?:[/:](\d+))?(?:[/:#]|$)")
_RESIDUAL_REASONS = {"dynamic-display-expression", "plugin-display-review", "unresolved-runtime-script-route"}
_RESIDUAL_SITE_PATTERNS = {
    "common_event": re.compile(r"\bCommonEvents\.json\b", re.IGNORECASE),
    "map_event": re.compile(r"\bMap\d+\.json\b", re.IGNORECASE),
    "troop_event": re.compile(r"\bTroops\.json\b", re.IGNORECASE),
    "script_asset": re.compile(r"\b(?:js[\\/]|plugins[\\/])[\w .\\/()-]+\.js\b", re.IGNORECASE),
    "command_locator": re.compile(r"(?:[/:#]list[/:]\d+\b|\.list\[\d+\])"),
}
_RESIDUAL_METRICS = {"records", "numeric_opcode", "no_known_locator", *_RESIDUAL_SITE_PATTERNS}


def validate_common_event_audit(
    report: dict[str, Any], task_id: str, *, trace_callers: bool = False, compare_inventory: bool = False,
    trace_comment_consumers: bool = False,
) -> None:
    fields = {"schema", "task_id", "source_sha256", "counts"}
    if trace_callers:
        fields.update(("caller_evidence_sha256", "callers"))
    if compare_inventory:
        fields.add("catalog")
    if trace_comment_consumers:
        fields.update(("comment_consumer_evidence_sha256", "comment_consumers"))
    if (not isinstance(report, dict) or set(report) != fields
            or report["schema"] != _SCHEMA or report["task_id"] != task_id
            or not re.fullmatch(r"[a-f0-9]{64}", str(report["source_sha256"]))
            or not isinstance(report["counts"], dict) or set(report["counts"]) != set(_METRICS)
            or any(type(value) is not int or value < 0 for value in report["counts"].values())):
        raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
    if trace_callers and (
        not re.fullmatch(r"[a-f0-9]{64}", str(report["caller_evidence_sha256"]))
        or not isinstance(report["callers"], dict) or set(report["callers"]) != set(_CALLER_METRICS)
        or any(type(value) is not int or value < 0 for value in report["callers"].values())
    ):
        raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
    if trace_comment_consumers and (
        not re.fullmatch(r"[a-f0-9]{64}", str(report["comment_consumer_evidence_sha256"]))
        or not isinstance(report["comment_consumers"], dict)
        or set(report["comment_consumers"]) != _COMMENT_CONSUMER_COUNTS
        or any(type(value) is not int or value < 0 for value in report["comment_consumers"].values())
    ):
        raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
    if compare_inventory:
        catalog = report["catalog"]
        if not isinstance(catalog, dict) or set(catalog) != _CATALOG_METRICS:
            raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
        for key, value in catalog.items():
            if key in {"primary", "independent"}:
                if (not isinstance(value, dict)
                        or set(value) - {"operand_slots", "residual_witnesses"}
                        - _CORRECTION_COUNTS - _PROJECTION_ERROR_COUNTS != _CATALOG_COUNTS
                        or any(type(count) is not int or count < 0 for name, count in value.items()
                               if name not in {"operand_slots", "residual_witnesses"})):
                    raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
                slots = value.get("operand_slots", {})
                if (not isinstance(slots, dict)
                        or any(not re.fullmatch(r"\d{1,4}:\d{1,4}", key)
                               or not isinstance(entry, dict) or set(entry) != {"occurrences", "distinct_nonempty"}
                               or any(type(count) is not int or count < 0 for count in entry.values())
                               or entry["distinct_nonempty"] > entry["occurrences"]
                               for key, entry in slots.items())):
                    raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
                residuals = value.get("residual_witnesses", {})
                if (not isinstance(residuals, dict) or set(residuals) - (_RESIDUAL_REASONS | {"other"})
                        or any(not isinstance(entry, dict) or set(entry) != _RESIDUAL_METRICS
                               or type(entry["records"]) is not int
                               or any(type(count) is not int or not 0 <= count <= entry["records"]
                                      for count in entry.values())
                               for entry in residuals.values())):
                    raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
            elif type(value) is not int or value < 0:
                raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")


def run_common_event_audit(work_dir: Path, task: dict[str, Any]) -> None:
    from .data_plane_task import _atomic_json

    binding = task["mz_common_event_audit"]
    system = Path(binding["path"])
    common = system.with_name("CommonEvents.json")
    roots = [Path(value).resolve() for value in task["source_roots"]]
    output = work_dir / task["output_artifact"]
    if (system.name != "System.json" or system.parent.name != "data"
            or system.resolve() != system or common.resolve() != common
            or not any(common.is_relative_to(root) for root in roots)
            or not system.is_file() or not common.is_file()
            or not output.resolve().is_relative_to(work_dir)):
        raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_MEDIA_BINDING")
    system_bytes = system.read_bytes()
    if hashlib.sha256(system_bytes).hexdigest() != binding["sha256"]:
        raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_MEDIA_BINDING")
    raw = common.read_bytes()
    document = json.loads(raw)
    line_counts: dict[int, int] = {}
    report = {"schema": _SCHEMA, "task_id": task["task_id"],
              "source_sha256": hashlib.sha256(raw).hexdigest(),
              "counts": count_common_event_dialogue(document, line_counts=line_counts)}
    if binding.get("trace_callers"):
        evidence = hashlib.sha256(system_bytes)

        def read_sibling(name: str) -> Any:
            path = system.with_name(name)
            if path.resolve() != path or not path.is_file():
                raise ConfigurationError("E_MZ_COMMON_EVENT_CALLER_ASSET_INVALID")
            data = path.read_bytes()
            evidence.update(name.encode("ascii"))
            evidence.update(hashlib.sha256(data).digest())
            return json.loads(data)

        report["callers"] = trace_numeric_callers(json.loads(system_bytes), document, line_counts, read_sibling)
        report["caller_evidence_sha256"] = evidence.hexdigest()
    if binding.get("trace_comment_consumers"):
        scripts = system.parent.parent / "js"
        registry = scripts / "plugins.js"
        if registry.resolve() != registry or not registry.is_file():
            raise ConfigurationError("E_MZ_COMMENT_CONSUMER_REGISTRY_UNAVAILABLE")
        report["comment_consumers"], report["comment_consumer_evidence_sha256"] = _profile_comment_consumers(
            registry.read_bytes(), scripts / "plugins",
        )
    if "inventory_bindings" in binding:
        report["catalog"] = compare_catalog_to_physical_operands(work_dir, document, binding["inventory_bindings"])
    validate_common_event_audit(
        report, task["task_id"], trace_callers=binding.get("trace_callers", False),
        compare_inventory="inventory_bindings" in binding,
        trace_comment_consumers=binding.get("trace_comment_consumers", False),
    )
    if output.exists():
        if json.loads(output.read_bytes()) != report:
            raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
    else:
        _atomic_json(output, report)


def _profile_comment_consumers(registry: bytes, plugins: Path) -> tuple[dict[str, int], str]:
    """Triage exact registered scripts; lexical matches do not prove dataflow or non-display."""
    try:
        text = registry.decode("utf-8-sig")
        assignment = re.search(r"(?m)^[ \t]*var[ \t]+\$plugins[ \t]*=[ \t\r\n]*", text)
        if assignment is None:
            raise ValueError
        entries, end = json.JSONDecoder().raw_decode(text, assignment.end())
        if not isinstance(entries, list) or text[end:].strip() not in {";", ""}:
            raise ValueError
        if any(not isinstance(row, dict) or type(row.get("status")) is not bool
               or not isinstance(row.get("name"), str) for row in entries):
            raise ValueError
    except (UnicodeError, ValueError):
        raise ConfigurationError("E_MZ_COMMENT_CONSUMER_REGISTRY_INVALID") from None
    counts = dict.fromkeys(_COMMENT_CONSUMER_COUNTS, 0)
    evidence = hashlib.sha256(registry)
    for name in dict.fromkeys(row["name"] for row in entries if row["status"]):
        counts["registered_enabled"] += 1
        if any(not part or part in {".", ".."} or re.search(r"[:\\\x00-\x1f]", part)
               for part in name.split("/")):
            counts["unavailable_enabled_scripts"] += 1
            continue
        path = plugins / (name + ".js")
        if not path.is_relative_to(plugins) or path.resolve() != path or not path.is_file():
            counts["unavailable_enabled_scripts"] += 1
            continue
        try:
            raw = path.read_bytes()
            script = raw.decode("utf-8-sig")
        except (OSError, UnicodeError):
            counts["unavailable_enabled_scripts"] += 1
            continue
        counts["read_scripts"] += 1
        evidence.update(hashlib.sha256(raw).digest())
        matched = {key for key, pattern in _COMMENT_REFERENCES.items() if pattern.search(script)}
        for key in matched:
            counts[key] += 1
        counts["direct_marker_and_sink_scripts"] += (
            "message_sink_scripts" in matched
            and bool(matched & {"explicit_accessor_scripts", "literal_command_code_scripts"})
        )
    return counts, evidence.hexdigest()


def count_common_event_dialogue(document: Any, *, line_counts: dict[int, int] | None = None) -> dict[str, int]:
    if not isinstance(document, list) or not document or document[0] is not None:
        raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
    anchors = {101: 401, 105: 405}
    continuations = {401: 101, 405: 105}
    counts: Counter[str] = Counter(dict.fromkeys(_METRICS, 0))
    for event_index, event in enumerate(document[1:], 1):
        if event is None:
            continue
        if not isinstance(event, dict) or event.get("id") != event_index or not isinstance(event.get("list"), list):
            raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
        commands = event["list"]
        if any(not isinstance(row, dict) or type(row.get("code")) is not int
               or type(row.get("indent")) is not int or not isinstance(row.get("parameters"), list)
               for row in commands):
            raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_INVALID")
        counts["events"] += 1
        counts["direct_trigger_events"] += event.get("trigger") in (1, 2)
        counts["command_rows"] += len(commands)
        # Forward interpreter: a header consumes its consecutive continuation commands.
        forward = []
        index = 0
        while index < len(commands):
            row = commands[index]
            code = row["code"]
            if code in anchors:
                counts["message_headers" if code == 101 else "scroll_headers"] += 1
                index += 1
                while index < len(commands) and commands[index]["code"] == anchors[code] and commands[index]["indent"] == row["indent"]:
                    parameters = commands[index]["parameters"]
                    if parameters and isinstance(parameters[0], str) and parameters[0].strip():
                        forward.append(index)
                    index += 1
            else:
                index += 1
        # Independent operand census: start at each continuation run and look back to its owner.
        reverse = []
        previous_code = previous_indent = owner_code = None
        for index, row in enumerate(commands):
            code, indent, parameters = row["code"], row["indent"], row["parameters"]
            if code in continuations:
                counts["raw_message_lines" if code == 401 else "raw_scroll_lines"] += 1
                if (code, indent) != (previous_code, previous_indent):
                    owner_code = previous_code if previous_indent == indent else None
                if owner_code == continuations[code] and parameters and isinstance(parameters[0], str) and parameters[0].strip():
                    reverse.append(index)
            previous_code, previous_indent = code, indent
        if forward != reverse:
            raise ConfigurationError("E_MZ_COMMON_EVENT_COUNT_DISAGREEMENT")
        counts["events_with_bound_lines"] += bool(forward)
        counts["largest_event_by_bound_lines"] = max(counts["largest_event_by_bound_lines"], len(forward))
        if line_counts is not None:
            line_counts[event_index] = len(forward)
        for index in forward:
            counts["bound_nonempty_message_lines" if commands[index]["code"] == 401 else "bound_nonempty_scroll_lines"] += 1
    return dict(counts)


def trace_numeric_callers(system, common_events, line_counts, read_sibling) -> dict[str, int]:
    """Trace literal engine links; this intentionally cannot prove non-reachability."""
    # Map, common-event, and troop identifiers are different namespaces.
    edges: dict[tuple[str, int], set[tuple[str, int]]] = {}
    opaque = map_headers = 0

    def scan(key, commands):
        nonlocal opaque, map_headers
        links = edges.setdefault(key, set())
        for row in commands:
            code, operands = row["code"], row["parameters"]
            if key[0] == "map" and code == 101:
                map_headers += 1
            if code == 117 and operands and type(operands[0]) is int and operands[0] > 0:
                links.add(("common", operands[0]))
            elif (code in (201, 301) and len(operands) >= 2 and operands[0] == 0
                  and type(operands[1]) is int and operands[1] > 0):
                links.add(("map" if code == 201 else "troop", operands[1]))
            elif code in (117, 201, 301, 355, 356, 357):
                opaque += 1

    start = ("map", system["startMapId"])
    fixed = {start}
    for event in common_events[1:]:
        if event is not None:
            key = ("common", event["id"])
            scan(key, event["list"])
            if event.get("trigger") in (1, 2):
                fixed.add(key)
    maps = {row["id"] for row in read_sibling("MapInfos.json")[1:] if row is not None}
    if any(type(map_id) is not int or map_id <= 0 for map_id in maps) or start[1] not in maps:
        raise ConfigurationError("E_MZ_COMMON_EVENT_CALLER_ASSET_INVALID")
    for map_id in sorted(maps):
        node = ("map", map_id)
        payload = read_sibling(f"Map{map_id:03d}.json")
        links = edges.setdefault(node, set())
        links.update(("troop", row["troopId"]) for row in payload["encounterList"])
        for event in payload["events"]:
            if event is not None:
                for page in event["pages"]:
                    scan(node, page["list"])
    troops = set()
    for troop in read_sibling("Troops.json")[1:]:
        if troop is not None:
            node = ("troop", troop["id"])
            troops.add(node)
            for page in troop["pages"]:
                scan(node, page["list"])
    item_skill_roots = {
        ("common", effect["dataId"])
        for asset in ("Items.json", "Skills.json") for entry in read_sibling(asset)[1:] if entry is not None
        for effect in entry["effects"] if effect["code"] == 44
    }

    def closure(roots):
        pending = list(roots)
        seen = set()
        while pending:
            node = pending.pop()
            if node in seen:
                continue
            seen.add(node)
            pending.extend(edges.get(node, ()))
        return seen

    from_start = closure(fixed)
    mapped = {("map", map_id) for map_id in maps}
    registered = closure(fixed | mapped | troops | item_skill_roots)
    fixed_ids = {key for kind, key in from_start if kind == "common" and key in line_counts}
    registered_ids = {key for kind, key in registered if kind == "common" and key in line_counts}
    uncovered = line_counts.keys() - registered_ids
    return {
        "registered_maps": len(maps),
        "registered_troops": len(troops),
        "fixed_origin_maps": len(from_start & mapped),
        "registered_map_message_headers": map_headers,
        "direct_map_common_event_ids": len({target for node in mapped for target in edges[node] if target[0] == "common"}),
        "registered_item_skill_common_event_ids": len(item_skill_roots),
        "fixed_entry_common_events": len(fixed_ids),
        "fixed_entry_common_lines": sum(line_counts[key] for key in fixed_ids),
        "registered_caller_common_events": len(registered_ids),
        "registered_caller_common_lines": sum(line_counts[key] for key in registered_ids),
        "common_events_without_numeric_caller_path": len(uncovered),
        "lines_without_numeric_caller_path": sum(line_counts[key] for key in uncovered),
        "opaque_command_rows": opaque,
    }


def compare_catalog_to_physical_operands(work_dir, document, bindings) -> dict[str, Any]:
    def authored(value):
        return isinstance(value, str) and bool(value.strip())

    result = dict.fromkeys(("physical_speaker_labels", "physical_choice_labels", "physical_choice_branch_labels"), 0)
    for event in document[1:]:
        if event is None:
            continue
        for command in event["list"]:
            code, parameters = command["code"], command["parameters"]
            if code == 101 and len(parameters) > 4:
                result["physical_speaker_labels"] += authored(parameters[4])
            elif code == 102 and parameters and isinstance(parameters[0], list):
                result["physical_choice_labels"] += sum(map(authored, parameters[0]))
            elif code == 402 and len(parameters) > 1:
                result["physical_choice_branch_labels"] += authored(parameters[1])
    basis_cache = {}
    for role, binding in zip(("primary", "independent"), bindings, strict=True):
        path = Path(binding["path"])
        if path.resolve() != path or not path.is_relative_to(work_dir):
            raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_INVENTORY_BINDING")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != binding["sha256"]:
            raise ConfigurationError("E_MZ_COMMON_EVENT_AUDIT_INVENTORY_BINDING")
        payload = json.loads(raw)
        del raw
        physical_history = {}
        projection_errors: dict[tuple[str, str], int] = {}
        rows, correction = inventory_scope(
            payload, path, defer_projection_constraints=True,
            _basis_cache=basis_cache, _projection_errors=projection_errors,
        )
        counts = dict.fromkeys(_CATALOG_COUNTS, 0)
        counts["rows"] = len(rows)
        counts["residual_witnesses"] = _summarize_residual_witnesses(
            payload.get("coverage", {}).get("pending_display_dependencies", ()),
        )
        correction_records = payload["coverage"]["scope_correction"]["records"] if correction else ()
        if correction_records:
            record_keys = {record["comparison_key"] for record in correction_records}
            for row in payload["segments"]:
                metadata = row.get("metadata", {})
                key = metadata.get("inventory_comparison_key", row["id"])
                if key in record_keys:
                    physical_history[key] = row
        storage_projections = {
            record["comparison_key"]: record["projection_ids"] for record in correction_records
            if record["classification"] == "control_storage_with_projection"
        }
        counts.update(dict.fromkeys(_CORRECTION_COUNTS, 0))
        counts.update(dict.fromkeys(_PROJECTION_ERROR_COUNTS, 0))
        counts["retired_rows"] = correction["retired_count"] if correction else 0
        counts["projection_constraints"] = correction["projection_constraint_count"] if correction else 0
        counts["control_projection_rows"] = len(storage_projections)
        counts["proven_non_display_rows"] = counts["retired_rows"] - counts["control_projection_rows"]
        non_display_peers = set()
        for record in correction_records:
            key = record["comparison_key"]
            root = _correction_origin(key, physical_history)
            if record["classification"] == "proven_non_display":
                if root is not None:
                    non_display_peers.add((root, record["source_sha256"]))
        for (key, reason), instances in projection_errors.items():
            root = _correction_origin(key, physical_history)
            bound_root = physical_history.get(root or key, {})
            locators = (root or key, bound_root.get("id", ""))
            bucket = next((label for label, pattern in (
                ("common_event", _COMMON_RESOURCE), ("map", _MAP_RESOURCE), ("troop", _TROOP_RESOURCE),
            ) if any(pattern.search(value) for value in locators)), "other")
            counts[f"pending_{bucket}_origins"] += instances
            counts[f"projection_error_{reason}"] += instances
        distinct_sources = set()
        slot_counts: Counter[tuple[int, int]] = Counter()
        slot_sources: dict[tuple[int, int], set[str]] = {}
        for row in rows:
            metadata = row.get("metadata", {})
            origin = metadata.get("display_projection_of")
            is_storage_projection = (isinstance(origin, str)
                                     and metadata.get("display_binding_id") in storage_projections.get(origin, ()))
            if is_storage_projection:
                counts["active_storage_projection_rows"] += 1
                root = _correction_origin(origin, physical_history)
                source_digest = hashlib.sha256(row["source"].encode("utf-8")).hexdigest()
                counts["active_projection_with_non_display_peer"] += (root, source_digest) in non_display_peers
            locators = [row["id"], *(metadata.get(key) for key in (
                "inventory_comparison_key", "display_binding_id", "resource_path", "file", "source_path",
            ))]
            locators = [value for value in locators if isinstance(value, str)]
            if not any(_COMMON_RESOURCE.search(value) for value in locators):
                continue
            counts["common_event_rows"] += 1
            if authored(row["source"]):
                distinct_sources.add(row["source"])
            else:
                counts["common_event_blank_rows"] += 1
            match = next((match for value in locators if (match := _COMMON_OPERAND.search(value))), None)
            if match is None:
                continue
            event_index, command_index, argument_index = map(int, match.groups()[:3])
            try:
                command = document[event_index]["list"][command_index]
                value = command["parameters"][argument_index]
                if isinstance(value, list):
                    if match[4] is None:
                        continue
                    value = value[int(match[4])]
                equal = row["source"] == value
            except (IndexError, TypeError, KeyError):
                equal = False
            if not equal:
                counts["common_event_operand_mismatches"] += 1
                continue
            counts["common_event_rows_with_exact_operand"] += 1
            kind = {(401, 0): "matched_message_lines", (101, 4): "matched_speaker_labels",
                    (102, 0): "matched_visible_choices", (402, 1): "matched_choice_branch_labels"}.get(
                        (command["code"], argument_index), "matched_other_operands")
            counts[kind] += 1
            slot = command["code"], argument_index
            slot_counts[slot] += 1
            if slot == (408, 0) and is_storage_projection:
                counts["active_comment_projection_rows"] += 1
                old = _COMMON_OPERAND.search(origin)
                counts["active_same_operand_comment_projection_rows"] += bool(
                    _COMMON_RESOURCE.search(origin) and old and old.groups() == match.groups()
                )
            if authored(row["source"]):
                slot_sources.setdefault(slot, set()).add(row["source"])
        counts["common_event_distinct_sources"] = len(distinct_sources)
        counts["operand_slots"] = {
            f"{code}:{argument}": {"occurrences": size,
                                   "distinct_nonempty": len(slot_sources.get((code, argument), ()))}
            for (code, argument), size in sorted(slot_counts.items())
        }
        result[role] = counts
        del payload, rows, distinct_sources, slot_sources
    return result


def _summarize_residual_witnesses(records: Any) -> dict[str, dict[str, int]]:
    """Categorize cached witnesses without exposing any locator or snippet."""
    if not isinstance(records, list):
        return {}
    summary = {}
    for record in records:
        hint = record.get("reason") if isinstance(record, dict) else None
        reason = hint if isinstance(hint, str) and hint in _RESIDUAL_REASONS else "other"
        group = summary.setdefault(reason, dict.fromkeys(_RESIDUAL_METRICS, 0))
        group["records"] += 1
        if not isinstance(record, dict):
            group["no_known_locator"] += 1
            continue
        stack = [record]
        markers = set()
        numeric_opcode = False
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                numeric_opcode = numeric_opcode or any(
                    type(value.get(key)) is int and 0 <= value[key] <= 999
                    for key in ("opcode", "code", "command_code")
                )
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
            elif isinstance(value, str):
                markers.update(key for key, expr in _RESIDUAL_SITE_PATTERNS.items() if expr.search(value))
        for key in markers:
            group[key] += 1
        group["numeric_opcode"] += numeric_opcode
        group["no_known_locator"] += not markers
    return summary


def _correction_origin(key: str, history: dict[str, Any]) -> str | None:
    """Follow recorded aliases only; count unknown or cyclic origins separately."""
    seen = set()
    while key in history:
        if key in seen:
            return None
        seen.add(key)
        parent = history[key].get("metadata", {}).get("display_projection_of")
        if not isinstance(parent, str) or not parent:
            return key
        key = parent
    return None
