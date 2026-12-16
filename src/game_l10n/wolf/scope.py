"""Public roles supported by the adapter's normalized extraction contract.

This is not a WolfDawn-wide schema claim. Unknown source/text objects are a raw
census, not display evidence. Producers enumerate independently against these
same format rules; game-specific words and directory names are never roles.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any


ROLE_SPECIFICATION = "wolf-normalized-display-roles-v1"
SOURCE_RE = re.compile(r"[^\W\d_]", re.UNICODE)
TECHNICAL_SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+){2,}$")
CONTROL_RE = re.compile(
    r"\\(?:[A-Za-z_]+(?:\[[^\]]*\])?|[0-9]+(?:\[[^\]]*\])?|[><!\.\^\\|])"
    r"|<[A-Za-z][A-Za-z0-9_:+?=/\-]*>|@[0-9]+|\$[A-Za-z_][A-Za-z0-9_]*"
)
MES_RE = re.compile(r"^\s*@mes(?:\s+(.*))?$")
SUMO_ACTIONLIST_RE = re.compile(r"^(@sumo_actionlist\s+.*?,msg,)(.*)(,\d+;\s*)$")
VISIBLE_SCRIPT_COMMANDS = (
    (r"^(@putselect\s+)(.*)$", "choice"),
    (r"^(@select\s+\S+\s+\S+\s+)(.*)$", "choice_prompt"),
    (r"^(@toki-teach\s+)(.*)$", "notification"),
    (r"^(@placename\s+)(.*)$", "place_name"),
    (r"^(@subtitle\s+\S+\s+)(.*)$", "subtitle"),
    (r"^(@jimaku\s+)(.*)$", "caption"),
    (r"^(@mono_txt\s+)(.*)$", "monologue"),
)
VISIBLE_PATTERNS = tuple((re.compile(pattern), kind) for pattern, kind in VISIBLE_SCRIPT_COMMANDS)


def has_source_text(text: str) -> bool:
    cleaned = CONTROL_RE.sub("", text).strip()
    if not cleaned or TECHNICAL_SLUG_RE.fullmatch(cleaned):
        return False
    return bool(SOURCE_RE.search(cleaned))


def normalize_speaker(value: str | None) -> str:
    return (value or "").strip() or "unknown"


def is_excluded_json(path: Path, root: Path, excluded_names: set[str]) -> bool:
    if not excluded_names:
        return False
    relative = path.relative_to(root).as_posix()
    return path.name in excluded_names or relative in excluded_names


def is_control_prefix(source: str) -> bool:
    stripped = source.lstrip()
    return not stripped or stripped.startswith(("#", "::", "\ufeff::"))


def parse_visible_payload(source: str) -> tuple[str, str, str, str] | None:
    stripped = source.lstrip()
    leading = source[: len(source) - len(stripped)]
    if not stripped or stripped.startswith(("#", "::", "\ufeff::")):
        return None
    if not stripped.startswith("@"):
        return "dialogue", "", source, ""
    for pattern, kind in VISIBLE_PATTERNS:
        match = pattern.match(stripped)
        if match:
            return kind, leading + match.group(1), match.group(2), ""
    if stripped.startswith("@sumo_actionlist ") and ",msg," in stripped:
        match = SUMO_ACTIONLIST_RE.match(stripped)
        if match:
            return "sumo_message", leading + match.group(1), match.group(2), match.group(3)
    return None


def structured_role(path: tuple[Any, ...]) -> str | None:
    # Existing event extraction exposes scene lines, but does not supply the
    # originating WScript opcode. Retain them as possible dependencies, not as
    # proven direct render operands. Other shapes require parser repair.
    if (len(path) == 4 and path[0] == "scenes" and isinstance(path[1], int)
            and path[2] == "lines" and isinstance(path[3], int)):
        return "event_line_dependency"
    return None


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def occurrence(ref: dict[str, Any], source: str, role: str,
               classification: str) -> dict[str, Any]:
    return {"ref": ref, "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "role": role, "classification": classification,
            "role_specification": ROLE_SPECIFICATION}


def target_metadata(source: str, ref: dict[str, Any], role: str) -> dict[str, Any]:
    kind = "positive_display_binding"
    binding_basis = (
        "format_field"
        if role in {"event_line_dependency", "safe_name_dependency"}
        else "render_argument"
    )
    proof = occurrence(ref, source, role, kind)
    return {
        "storage_role": "display_value",
        "display_binding_id": "wolf:" + fingerprint(ref),
        "display_scope_evidence": {
            "kind": kind,
            "binding_basis": binding_basis,
            "source_sha256": proof["source_sha256"],
            "evidence_fingerprint": fingerprint(proof),
            "binding": proof,
        },
    }


def scope_coverage(records: list[dict[str, Any]], candidate_count: int,
                   excluded_json_names: list[str]) -> dict[str, Any]:
    unclassified = sum(row["classification"] == "unclassified" for row in records)
    exclusions = [{"reason_code": "WOLF_OPERATOR_EXCLUDED_JSON", "affects_user_visible_text": True,
                   "scope": name} for name in sorted(set(excluded_json_names))]
    if unclassified:
        exclusions.append({"reason_code": "WOLF_UNCLASSIFIED_FORMAT_ROLE",
                           "affects_user_visible_text": True, "occurrence_count": unclassified})
    records_fingerprint = fingerprint(records)
    return {"declared_complete": not exclusions, "exclusions": exclusions,
            "text_source": {"route": "display_extraction",
                            "locale_probe": "unavailable",
                            "screen_review": "static",
                            "pending_display_count": unclassified,
                            "evidence_fingerprint": records_fingerprint},
            "display_scope": {"schema": "parr0t.display-scope.v1",
                              "raw_occurrence_count": len(records),
                              "display_candidate_count": candidate_count,
                              "control_only_count": sum(row["classification"] == "control_only" for row in records),
                              "unclassified_count": unclassified,
                              "evidence_fingerprint": records_fingerprint}}
