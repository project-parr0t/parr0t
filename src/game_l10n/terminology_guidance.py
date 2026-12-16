"""Compiled workspace terminology, slot safety, readiness checks, and subagent parity contracts."""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Iterable
from types import SimpleNamespace
import urllib.error
import urllib.request

from .models import GlossaryEntry, Segment
from .validators import applicable_glossary_entries, validate_integrity

COMPILED_GUIDANCE_SCHEMA = "parr0t.compiled-terminology-guidance.v1"
COMPILED_GUIDANCE_RELATIVE = "context/compiled-terminology-guidance.json"
REWRITE_FILTERS_SCHEMA = "parr0t.rewrite-finding-filters.v1"
REWRITE_FILTERS_RELATIVE = "context/rewrite-finding-filters.json"
SUBAGENT_WORKER_CONTRACT_SCHEMA = "parr0t.subagent-worker-contract.v1"

_KATAKANA_RE = re.compile(r"[\u30a0-\u30ffー]{2,16}")
_HONORIFIC_RE = re.compile(
    r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]{1,8}(?:さん|様|さま|ちゃん|くん|君|殿|先生|先輩|兄|姉|氏|嬢|姫|王|卿)"
)
_PRONOUN_RE = re.compile(
    r"(?:俺|僕|私|わたし|あたし|お前|あんた|貴様|あなた|貴方|君|きみ|拙者|吾輩|儂|わし|うち)"
)
_SLOT_RE = re.compile(r"(?:\\[NVP]\[\d+\]|%\d+|\{[A-Za-z0-9_]+\})")
_KV_RULE_RE = re.compile(r"^([^:=\->→⇒\n]{1,64}?)\s*(?:->|→|⇒|=|:)\s*(.+)$")
_DIALOGUE_QUOTE_RE = re.compile(r"[「『]")


def extract_entity_tokens(text: str) -> set[str]:
    """Extract katakana and honorific entity tokens used for deterministic rule matching."""
    if not text:
        return set()
    tokens = set(_KATAKANA_RE.findall(text))
    tokens.update(_HONORIFIC_RE.findall(text))
    return tokens


def extract_terminology_tokens(text: str) -> set[str]:
    """Extract entity, honorific, and personal pronoun tokens from dialogue text."""
    tokens = extract_entity_tokens(text)
    if text:
        tokens.update(_PRONOUN_RE.findall(text))
    return tokens


def extract_slot_tokens(text: str) -> set[str]:
    """Extract engine substitution slot tokens such as ``\\N[1]`` or ``{name}``."""
    if not text:
        return set()
    return set(_SLOT_RE.findall(text))


def normalize_context_pack_terminology_rules(rules: Iterable[str]) -> dict[str, Any]:
    """Deduplicate fragment-level terminology rules and isolate conflicting RHS variants."""
    dedup_rules: list[str] = []
    seen_norm: set[str] = set()
    for raw in rules:
        if not isinstance(raw, str):
            continue
        cleaned = " ".join(raw.strip().split())
        if not cleaned or cleaned in seen_norm:
            continue
        seen_norm.add(cleaned)
        dedup_rules.append(cleaned)

    kv_groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
    freeform_rules: list[str] = []
    for rule in dedup_rules:
        m = _KV_RULE_RE.match(rule)
        if m:
            lhs = m.group(1).strip()
            rhs = m.group(2).strip()
            # Only treat compact LHS expressions as glossary-like key-value pairs;
            # full-sentence rules stay as freeform rules.
            if 1 <= len(lhs) <= 32 and len(lhs.split()) <= 4 and rhs:
                kv_groups[lhs].append((rhs, rule))
                continue
        freeform_rules.append(rule)

    canonical_rules: list[dict[str, Any]] = []
    unresolved_conflicts: list[dict[str, Any]] = []
    for lhs in sorted(kv_groups):
        pairs = kv_groups[lhs]
        rhs_variants: list[str] = []
        raw_variants: list[str] = []
        seen_rhs: set[str] = set()
        for rhs, raw_rule in pairs:
            if rhs not in seen_rhs:
                seen_rhs.add(rhs)
                rhs_variants.append(rhs)
            raw_variants.append(raw_rule)
        tokens = sorted(extract_entity_tokens(lhs) or extract_terminology_tokens(lhs))
        if len(rhs_variants) == 1:
            canonical_rules.append({
                "lhs": lhs,
                "rhs": rhs_variants[0],
                "rule": raw_variants[0],
                "tokens": tokens,
            })
        else:
            unresolved_conflicts.append({
                "lhs": lhs,
                "status": "unresolved_conflict",
                "variants": rhs_variants,
                "rules": raw_variants,
                "tokens": tokens,
            })

    return {
        "input_rule_count": sum(1 for r in rules if isinstance(r, str) and r.strip()),
        "dedup_rule_count": len(dedup_rules),
        "canonical_rules": canonical_rules,
        "unresolved_conflicts": unresolved_conflicts,
        "freeform_rules": freeform_rules,
    }


def extract_slot_patterns(segments: Iterable[Segment]) -> dict[str, dict[str, Any]]:
    """Inventory recurring substitution slots with conservative identity/possessive guards."""
    counts: Counter[str] = Counter()
    for seg in segments:
        combined = f"{seg.previous}\n{seg.source}\n{seg.next}"
        for tok in extract_slot_tokens(combined):
            counts[tok] += 1
    out: dict[str, dict[str, Any]] = {}
    for tok, occ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        out[tok] = {
            "slot": tok,
            "occurrences": occ,
            "value_type": "unknown_until_attested",
            "grammatical_role": "context_dependent",
            "do_not_assume_character_name_or_possessive": True,
            "note": (
                "Dynamic engine substitution slot. Do not assume character identity, gender, "
                "grammatical agent, or possessive relation unless explicitly attested by source or bound guidance."
            ),
        }
    return out


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _glossary_path(work_dir: Path) -> Path:
    cfg_path = work_dir / "game-l10n.json"
    rel = "context/glossary.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            rel = str((cfg.get("files") or {}).get("glossary") or rel)
        except Exception:
            pass
    return (work_dir / rel).resolve()


def load_workspace_glossary(work_dir: Path) -> list[GlossaryEntry]:
    """Load canonical ``GlossaryEntry`` items from workspace glossary file if present."""
    path = _glossary_path(work_dir)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    entries: list[GlossaryEntry] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("source"):
            continue
        targets = tuple(str(x) for x in (item.get("targets") or ()) if isinstance(x, str) and x)
        target_ids = tuple(str(x) for x in (item.get("target_ids") or ()) if isinstance(x, str) and x)
        entries.append(
            GlossaryEntry(
                source=str(item["source"]),
                target=str(item.get("target", "")),
                note=str(item.get("note", "")),
                case_sensitive=bool(item.get("case_sensitive", False)),
                authority=str(item.get("authority", "project_glossary")),
                concept_id=str(item.get("concept_id", "")),
                target_ids=target_ids,
                source_language=str(item.get("source_language", "")),
                targets=targets,
            )
        )
    return entries


def prepare_compiled_guidance_index(guidance: dict[str, Any] | None) -> dict[str, Any] | None:
    """Build an O(1) lookup index over compiled guidance rules and conflicts."""
    if not isinstance(guidance, dict) or guidance.get("schema") != COMPILED_GUIDANCE_SCHEMA:
        return None
    if "_index" in guidance:
        return guidance

    by_token: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_lhs: list[tuple[str, dict[str, Any]]] = []
    for entry in guidance.get("canonical_rules") or ():
        if not isinstance(entry, dict) or not entry.get("rule"):
            continue
        toks = entry.get("tokens") or sorted(extract_entity_tokens(str(entry.get("lhs", ""))))
        for tok in toks:
            by_token[tok].append(entry)
        lhs = str(entry.get("lhs", ""))
        if len(lhs) >= 2:
            by_lhs.append((lhs, entry))

    freeform_by_token: dict[str, list[str]] = defaultdict(list)
    for rule in guidance.get("freeform_rules") or ():
        if not isinstance(rule, str):
            continue
        for tok in extract_entity_tokens(rule):
            freeform_by_token[tok].append(rule)

    conflict_by_token: dict[str, list[dict[str, Any]]] = defaultdict(list)
    conflict_by_lhs: list[tuple[str, dict[str, Any]]] = []
    for item in guidance.get("conflicts") or ():
        if not isinstance(item, dict) or not item.get("lhs"):
            continue
        toks = item.get("tokens") or sorted(extract_entity_tokens(str(item["lhs"])))
        for tok in toks:
            conflict_by_token[tok].append(item)
        if len(str(item["lhs"])) >= 2:
            conflict_by_lhs.append((str(item["lhs"]), item))

    indexed = dict(guidance)
    indexed["_index"] = {
        "by_token": dict(by_token),
        "by_lhs": by_lhs,
        "freeform_by_token": dict(freeform_by_token),
        "conflict_by_token": dict(conflict_by_token),
        "conflict_by_lhs": conflict_by_lhs,
    }
    return indexed


def load_compiled_guidance(work_dir: Path) -> dict[str, Any] | None:
    """Load and index ``context/compiled-terminology-guidance.json`` if present."""
    path = work_dir / COMPILED_GUIDANCE_RELATIVE
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    return prepare_compiled_guidance_index(raw)


def load_rewrite_finding_filters(work_dir: Path) -> dict[str, dict[str, Any]]:
    """Load pre-rewrite screening verdicts keyed by ``target_id`` if present."""
    path = work_dir / REWRITE_FILTERS_RELATIVE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != REWRITE_FILTERS_SCHEMA:
        return {}
    filters = raw.get("filters_by_target_id")
    return filters if isinstance(filters, dict) else {}


def matching_rewrite_finding_filter(filt: Any, candidate_meta: Any) -> dict[str, Any] | None:
    """Return compact rewrite filter only if its candidate generation/digest match the current candidate."""
    if not isinstance(filt, dict) or filt.get("filter_verdict") not in {
        "partial_filter_valid_only",
        "false_rewrite_keep_candidate",
    }:
        return None
    filt_gen = filt.get("candidate_generation")
    filt_dig = filt.get("candidate_digest")
    if filt_gen is not None or filt_dig:
        if not isinstance(candidate_meta, dict):
            return None
        if filt_gen is not None and candidate_meta.get("generation") != filt_gen:
            return None
        if filt_dig and str(candidate_meta.get("digest") or "") != str(filt_dig):
            return None
    return {
        "filter_verdict": filt["filter_verdict"],
        "keep_valid_findings": filt.get("keep_valid_findings") or [],
        "drop_ungrounded_findings": filt.get("drop_ungrounded_findings") or [],
        "drop_reasons": filt.get("drop_reasons") or [],
        "guidance_note_ko": filt.get("guidance_note_ko") or "",
    }


def match_guidance_for_segment(
    segment: Segment,
    *,
    compiled_guidance: dict[str, Any] | None = None,
    glossary: list[GlossaryEntry] | None = None,
    max_rules: int = 12,
) -> dict[str, Any]:
    """Return read-only global terminology/slot/conflict guidance relevant to ``segment``.

    Never mutates ``segment`` or ``segment.metadata['parr0t_focused_context']``.
    """
    combined = f"{segment.previous}\n{segment.source}\n{segment.next}"
    local_fc = segment.metadata.get("parr0t_focused_context") or {}
    local_lc = local_fc.get("localization_context") if isinstance(local_fc, dict) else {}
    local_rules = {
        " ".join(str(r).strip().split())
        for r in ((local_lc or {}).get("terminology_rules") or ())
        if isinstance(r, str)
    }

    matched_glossary: list[dict[str, Any]] = []
    if glossary:
        for entry in applicable_glossary_entries(glossary, segment.source, segment=segment):
            row: dict[str, Any] = {
                "source": entry.source,
                "target": entry.target,
                "authority": entry.authority,
            }
            if entry.note:
                row["note"] = entry.note
            if entry.targets:
                row["also_accepted_targets"] = list(entry.targets)
            matched_glossary.append(row)

    matched_rules: list[str] = []
    seen_rules: set[str] = set(local_rules)
    conflict_warnings: list[dict[str, Any]] = []
    seen_conflicts: set[str] = set()

    indexed = prepare_compiled_guidance_index(compiled_guidance)
    src_ent = extract_entity_tokens(combined)
    if indexed is not None:
        idx = indexed["_index"]
        # 1. Exact LHS canonical rules present in source/adjacent lines
        for tok in sorted(src_ent):
            for entry in idx["by_token"].get(tok, ()):
                rule = entry["rule"]
                if rule not in seen_rules and entry["lhs"] in combined:
                    seen_rules.add(rule)
                    matched_rules.append(rule)
                    if len(matched_rules) >= max_rules:
                        break
            if len(matched_rules) >= max_rules:
                break
        if len(matched_rules) < max_rules:
            for lhs, entry in idx["by_lhs"]:
                if lhs in combined:
                    rule = entry["rule"]
                    if rule not in seen_rules:
                        seen_rules.add(rule)
                        matched_rules.append(rule)
                        if len(matched_rules) >= max_rules:
                            break
        # 2. Conflict resolutions / warnings
        for tok in sorted(src_ent):
            for citem in idx["conflict_by_token"].get(tok, ()):
                lhs = citem["lhs"]
                if lhs not in combined or lhs in seen_conflicts:
                    continue
                seen_conflicts.add(lhs)
                if citem.get("status") == "resolved" and citem.get("resolved_rule"):
                    rule = str(citem["resolved_rule"])
                    if rule not in seen_rules and len(matched_rules) < max_rules:
                        seen_rules.add(rule)
                        matched_rules.append(rule)
                else:
                    conflict_warnings.append({
                        "lhs": lhs,
                        "status": citem.get("status", "unresolved_conflict"),
                        "variants": list(citem.get("variants") or ()),
                        "guidance": (
                            "Fragment terminology rules disagree on this term; do not force a rewrite "
                            "to pick one variant unless source meaning requires it."
                        ),
                    })
        for lhs, citem in idx["conflict_by_lhs"]:
            if lhs in combined and lhs not in seen_conflicts:
                seen_conflicts.add(lhs)
                if citem.get("status") == "resolved" and citem.get("resolved_rule"):
                    rule = str(citem["resolved_rule"])
                    if rule not in seen_rules and len(matched_rules) < max_rules:
                        seen_rules.add(rule)
                        matched_rules.append(rule)
                else:
                    conflict_warnings.append({
                        "lhs": lhs,
                        "status": citem.get("status", "unresolved_conflict"),
                        "variants": list(citem.get("variants") or ()),
                        "guidance": (
                            "Fragment terminology rules disagree on this term; do not force a rewrite "
                            "to pick one variant unless source meaning requires it."
                        ),
                    })
        # 3. Freeform rules matching entity tokens in source/adjacent lines
        if len(matched_rules) < max_rules:
            for tok in sorted(src_ent):
                for rule in idx["freeform_by_token"].get(tok, ()):
                    if rule not in seen_rules:
                        seen_rules.add(rule)
                        matched_rules.append(rule)
                        if len(matched_rules) >= max_rules:
                            break
                if len(matched_rules) >= max_rules:
                    break

    slot_defs: list[dict[str, Any]] = []
    slots = sorted(extract_slot_tokens(combined))
    compiled_slots = (indexed or {}).get("slot_definitions") or {}
    for tok in slots:
        sdef = compiled_slots.get(tok)
        if isinstance(sdef, dict):
            slot_defs.append({
                "slot": tok,
                "value_type": sdef.get("value_type", "unknown_until_attested"),
                "grammatical_role": sdef.get("grammatical_role", "context_dependent"),
                "do_not_assume_character_name_or_possessive": bool(
                    sdef.get("do_not_assume_character_name_or_possessive", True)
                ),
                "note": sdef.get("note", ""),
            })
        else:
            slot_defs.append({
                "slot": tok,
                "value_type": "unknown_until_attested",
                "grammatical_role": "context_dependent",
                "do_not_assume_character_name_or_possessive": True,
                "note": (
                    "Undefined substitution slot; do not assume a character name, grammatical agent, "
                    "or possessive relation."
                ),
            })

    result: dict[str, Any] = {}
    if matched_glossary:
        result["matched_glossary"] = matched_glossary
    if matched_rules:
        result["matched_terminology_rules"] = matched_rules
    if slot_defs:
        result["matched_slot_definitions"] = slot_defs
    if conflict_warnings:
        result["active_conflict_warnings"] = conflict_warnings
    return result


def _load_segments_from_workset(work_dir: Path) -> list[Segment]:
    candidates = [
        work_dir / "batches" / "post-context-cleanup" / "context-workset.json",
    ]
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                raw_segs = data.get("segments") if isinstance(data, dict) else data
                if isinstance(raw_segs, list):
                    return [Segment(**row) for row in raw_segs if isinstance(row, dict) and row.get("id")]
            except Exception:
                pass
    return []


def _load_v2_approved_rows(work_dir: Path) -> list[dict[str, Any]]:
    """Collect attested ``v2`` reviewed Segment+text pairs inside the private data plane."""
    paths: list[Path] = []
    tr_dir = work_dir / "translations"
    if tr_dir.is_dir():
        paths.extend(sorted(tr_dir.glob("*v2-approvals.json")))
    batches_dir = work_dir / "batches"
    if batches_dir.is_dir():
        paths.extend(sorted(batches_dir.glob("**/accepted.json")))

    rows_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        rows = (
            data
            if isinstance(data, list)
            else data.get("results") or data.get("segments") or data.get("items") or []
        )
        for item in rows:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("segment_id") or item.get("id") or "")
            src = str(item.get("source") or "")
            txt = str(item.get("text") or "")
            if not txt and isinstance(item.get("metadata"), dict):
                cand = item["metadata"].get("_parr0t_candidate")
                if isinstance(cand, dict):
                    txt = str(cand.get("text") or "")
            if not sid or not src or not txt:
                continue
            auth = item.get("acceptance_authority")
            if auth is not None and auth != "reviewer":
                continue
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            rows_out.append({
                "segment_id": sid,
                "source": src,
                "text": txt,
                "metadata": dict(item.get("metadata") or {}),
            })
    return rows_out


def audit_review_context_readiness(
    work_dir: Path,
    segments: Iterable[Segment] | None = None,
) -> dict[str, Any]:
    """Return metadata-only context/glossary/terminology readiness metrics (zero game text)."""
    work_dir = work_dir.resolve()
    cfg_path = work_dir / "game-l10n.json"
    cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            cfg = {}
    configured_mode = str(((cfg.get("project") or {}).get("context_mode")) or "auto")

    cp_rel = str((cfg.get("files") or {}).get("context_pack") or "context/context-pack.json")
    cp_path = work_dir / cp_rel
    cp: dict[str, Any] = {}
    if cp_path.is_file():
        try:
            cp = json.loads(cp_path.read_text(encoding="utf-8-sig"))
        except Exception:
            cp = {}

    glossary = load_workspace_glossary(work_dir)
    chars_rel = str((cfg.get("files") or {}).get("characters") or "context/characters.json")
    chars_path = work_dir / chars_rel
    chars_count = 0
    if chars_path.is_file():
        try:
            cdata = json.loads(chars_path.read_text(encoding="utf-8-sig"))
            if isinstance(cdata, list):
                chars_count = len(cdata)
        except Exception:
            chars_count = 0

    compiled = load_compiled_guidance(work_dir)
    seg_list = list(segments) if segments is not None else _load_segments_from_workset(work_dir)

    raw_term_rules: list[str] = list(cp.get("terminology_rules") or ())
    norm_rules = normalize_context_pack_terminology_rules(raw_term_rules)
    effective_canonical = (
        list(compiled.get("canonical_rules") or ())
        if compiled is not None
        else list(norm_rules["canonical_rules"])
    )
    if compiled is not None:
        for citem in compiled.get("conflicts") or ():
            if isinstance(citem, dict) and citem.get("status") == "resolved" and citem.get("resolved_rule"):
                effective_canonical.append({
                    "lhs": str(citem["lhs"]),
                    "rule": str(citem["resolved_rule"]),
                    "tokens": list(citem.get("tokens") or sorted(extract_entity_tokens(str(citem["lhs"])))),
                })

    cand_by_tok: dict[str, list[tuple[str, str]]] = defaultdict(list)
    lhs_rules: list[tuple[str, str]] = []
    for entry in effective_canonical:
        if not isinstance(entry, dict) or not entry.get("lhs") or not entry.get("rule"):
            continue
        lhs = str(entry["lhs"])
        rule = str(entry["rule"])
        toks = entry.get("tokens") or sorted(extract_entity_tokens(lhs))
        for tok in toks:
            cand_by_tok[tok].append((lhs, rule))
        if len(lhs) >= 2:
            lhs_rules.append((lhs, rule))

    empty_sp_sc = 0
    dialogue_shaped_empty = 0
    with_global_match = 0
    missing_locally = 0
    missing_after_compiled = 0
    for seg in seg_list:
        if not seg.speaker and not seg.scene:
            empty_sp_sc += 1
            if _DIALOGUE_QUOTE_RE.search(seg.source) or seg.previous or seg.next:
                dialogue_shaped_empty += 1
        combined = f"{seg.previous}\n{seg.source}\n{seg.next}"
        src_ent = extract_entity_tokens(combined)
        matched_raw: set[str] = set()
        for tok in src_ent:
            for lhs, r in cand_by_tok.get(tok, ()):
                if lhs in combined:
                    matched_raw.add(r)
        if not matched_raw:
            for lhs, r in lhs_rules:
                if lhs in combined:
                    matched_raw.add(r)
        if not matched_raw:
            continue
        with_global_match += 1
        fc = seg.metadata.get("parr0t_focused_context") or {}
        lc = fc.get("localization_context") if isinstance(fc, dict) else {}
        local_set = {
            " ".join(str(r).strip().split())
            for r in ((lc or {}).get("terminology_rules") or ())
            if isinstance(r, str)
        }
        if any(r not in local_set for r in matched_raw):
            missing_locally += 1
            if compiled is None:
                missing_after_compiled += 1
            else:
                mg = match_guidance_for_segment(seg, compiled_guidance=compiled, glossary=glossary, max_rules=32)
                covered = local_set | set(mg.get("matched_terminology_rules") or ())
                if any(r not in covered for r in matched_raw):
                    missing_after_compiled += 1

    warnings: list[str] = []
    resolved_mode = cp.get("context_mode")
    if dialogue_shaped_empty > 0 and resolved_mode == "functional":
        warnings.append("dialogue_workset_resolved_as_functional_context_mode")
    if len(glossary) == 0:
        warnings.append("workspace_glossary_empty")
    if chars_count == 0 and len(cp.get("character_guides") or {}) == 0:
        warnings.append("character_guides_and_profiles_empty")
    if compiled is None:
        warnings.append("compiled_terminology_guidance_missing")
    elif norm_rules["unresolved_conflicts"]:
        unresolved = sum(1 for c in (compiled.get("conflicts") or ()) if c.get("status") != "resolved")
        if unresolved > 0:
            warnings.append("unresolved_terminology_rule_conflicts")
    if missing_locally > 0 and compiled is None:
        warnings.append("global_terminology_rules_missing_from_local_focused_context")

    return {
        "configured_context_mode": configured_mode,
        "context_pack_resolved_mode": resolved_mode,
        "character_guides_count": len(cp.get("character_guides") or {}),
        "dialogue_contexts_count": len(cp.get("dialogue_contexts") or {}),
        "scene_summaries_count": len(cp.get("scene_summaries") or {}),
        "relationship_timeline_count": len(cp.get("relationship_timeline") or ()),
        "glossary_entries_count": len(glossary),
        "characters_entries_count": chars_count,
        "compiled_guidance_present": compiled is not None,
        "compiled_canonical_rules": len(effective_canonical),
        "compiled_unresolved_conflicts": (
            sum(1 for c in (compiled.get("conflicts") or ()) if c.get("status") != "resolved")
            if compiled is not None
            else len(norm_rules["unresolved_conflicts"])
        ),
        "compiled_slot_definitions": len((compiled or {}).get("slot_definitions") or {}),
        "segments_checked": len(seg_list),
        "empty_speaker_and_scene_count": empty_sp_sc,
        "dialogue_shaped_with_empty_speaker_count": dialogue_shaped_empty,
        "segments_with_matching_global_rules": with_global_match,
        "segments_missing_global_rules_locally": missing_locally,
        "segments_missing_global_rules_after_compiled_guidance": missing_after_compiled,
        "warnings": warnings,
    }


def _resolve_opencodex_endpoint(work_dir: Path) -> tuple[str, dict[str, str]]:
    from .native_host import native_host_profile
    from .native_runtime import native_runtime

    runtime = native_runtime(work_dir, required=True)
    profile = native_host_profile(work_dir, runtime["host"])
    endpoint = str(profile["endpoint"]).rstrip("/")
    headers = {"Content-Type": "application/json"}
    api_key_env = profile.get("api_key_env")
    if api_key_env:
        key = os.environ.get(str(api_key_env))
        if not key:
            raise ValueError("E_NATIVE_HOST_CREDENTIAL_REQUIRED")
        headers["Authorization"] = f"Bearer {key}"
    return endpoint, headers


def _call_sol_json(
    endpoint: str,
    headers: dict[str, str],
    *,
    instructions: str,
    user_payload: dict[str, Any],
    schema_name: str,
    schema: dict[str, Any],
    retries: int = 3,
    reasoning_effort: str = "high",
) -> dict[str, Any]:
    body = json.dumps(
        {
            "model": "gpt-6.1-sol",
            "reasoning": {"effort": reasoning_effort},
            "instructions": instructions,
            "input": [{"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))}],
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                }
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    delay = 2.0
    for attempt in range(retries + 1):
        req = urllib.request.Request(endpoint + "/responses", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=300.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in {408, 429, 500, 502, 503, 504} and attempt < retries:
                time.sleep(delay)
                delay = min(16.0, delay * 2.0)
                continue
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            raise ValueError(f"E_SOL_HTTP_{exc.code}: {err_body}") from None
        except Exception as exc:
            if attempt < retries:
                time.sleep(delay)
                delay = min(16.0, delay * 2.0)
                continue
            raise ValueError(f"E_SOL_TRANSPORT: {exc}") from None

        status = data.get("status")
        if status in ("incomplete", "failed", "cancelled"):
            details = data.get("incomplete_details") or data.get("error") or {}
            reason = details.get("reason") or details.get("code") or status
            if reason == "content_filter":
                return {"_refused": True}
            raise ValueError(f"E_COMPILED_GUIDANCE_SOL_{str(reason).upper()}")

        parts: list[str] = []
        refused = False
        for item in data.get("output") or ():
            if isinstance(item, dict) and item.get("type") == "message":
                for part in item.get("content") or ():
                    if isinstance(part, dict):
                        if part.get("type") == "refusal":
                            refused = True
                        elif part.get("type") == "output_text" and isinstance(part.get("text"), str):
                            parts.append(part["text"])
        if refused and not parts:
            return {"_refused": True}
        if not parts:
            raise ValueError("E_COMPILED_GUIDANCE_SOL_EMPTY")
        return json.loads("".join(parts))
    raise ValueError("E_COMPILED_GUIDANCE_SOL_RETRY_EXHAUSTED")


def _resolve_conflicts_with_sol(
    work_dir: Path,
    conflicts: list[dict[str, Any]],
    slot_defs: dict[str, dict[str, Any]],
    v2_rows: list[dict[str, Any]],
    segments: list[Segment],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Use ``gpt-6.1-sol:high`` in the private data plane to adjudicate conflicts and slots."""
    endpoint, headers = _resolve_opencodex_endpoint(work_dir)
    seg_by_id = {s.id: s for s in segments}

    # 1. Adjudicate conflicting terminology LHS groups against attested v2 usages
    updated_conflicts = [dict(c) for c in conflicts]
    if updated_conflicts:
        conflict_payload = []
        for idx, item in enumerate(updated_conflicts):
            lhs = item["lhs"]
            samples = []
            for row in v2_rows:
                if lhs in row["source"]:
                    samples.append({"source": row["source"], "approved_target": row["text"]})
                    if len(samples) >= 8:
                        break
            conflict_payload.append({
                "index": idx,
                "lhs": lhs,
                "variants": item["variants"],
                "raw_rules": item["rules"][:12],
                "v2_approved_samples": samples,
            })
        conflict_schema = {
            "type": "object",
            "properties": {
                "decisions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "status": {"type": "string", "enum": ["resolved", "context_dependent"]},
                            "canonical_target": {"type": "string"},
                            "allowed_variants": {"type": "array", "items": {"type": "string"}},
                            "rationale": {"type": "string"},
                        },
                        "required": ["index", "status", "canonical_target", "allowed_variants", "rationale"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["decisions"],
            "additionalProperties": False,
        }
        resp = _call_sol_json(
            endpoint,
            headers,
            instructions=(
                "You are gpt-6.1-sol adjudicating conflicting fragment-level localization terminology rules. "
                "For each item, examine raw_rules and v2_approved_samples. Set status='resolved' ONLY if one canonical_target "
                "(plus any acceptable synonyms in allowed_variants) is clearly standard and the conflicting variant was a mistranslation, "
                "contextual sentence fragment, or obvious drift. Otherwise set status='context_dependent' with allowed_variants listing "
                "valid context-specific renderings so reviewers do not blindly force one form."
            ),
            user_payload={"conflicts": conflict_payload},
            schema_name="terminology_conflict_resolution",
            schema=conflict_schema,
        )
        for dec in resp.get("decisions") or ():
            idx = int(dec["index"])
            if 0 <= idx < len(updated_conflicts):
                target = updated_conflicts[idx]
                target["status"] = dec["status"]
                target["canonical_target"] = dec["canonical_target"]
                target["allowed_variants"] = dec["allowed_variants"]
                target["rationale"] = dec["rationale"]
                if dec["status"] == "resolved" and dec["canonical_target"]:
                    alts = [v for v in dec["allowed_variants"] if v and v != dec["canonical_target"]]
                    suffix = f" (허용 변형: {', '.join(alts)})" if alts else ""
                    target["resolved_rule"] = f"{target['lhs']} -> {dec['canonical_target']}{suffix}"

    # 2. Adjudicate recurring substitution slots (>= 5 occurrences) against v2 samples
    updated_slots = {k: dict(v) for k, v in slot_defs.items()}
    recurring = [tok for tok, meta in updated_slots.items() if int(meta.get("occurrences", 0)) >= 5]
    if recurring:
        slot_payload = []
        for idx, tok in enumerate(recurring):
            samples = []
            for row in v2_rows:
                seg = seg_by_id.get(row["segment_id"])
                prev_txt = seg.previous if seg else ""
                next_txt = seg.next if seg else ""
                if tok in row["source"] or tok in prev_txt or tok in next_txt:
                    samples.append({
                        "previous": prev_txt,
                        "source": row["source"],
                        "next": next_txt,
                        "approved_target": row["text"],
                    })
                    if len(samples) >= 12:
                        break
            slot_payload.append({
                "index": idx,
                "slot": tok,
                "occurrences": updated_slots[tok]["occurrences"],
                "v2_approved_samples": samples,
            })
        slot_schema = {
            "type": "object",
            "properties": {
                "slots": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "value_type": {
                                "type": "string",
                                "enum": [
                                    "character_name",
                                    "descriptor_or_role_noun",
                                    "numeric_or_stat",
                                    "item_or_skill",
                                    "mixed_or_unknown",
                                ],
                            },
                            "grammatical_role": {"type": "string"},
                            "do_not_assume_character_name_or_possessive": {"type": "boolean"},
                            "note": {"type": "string"},
                        },
                        "required": [
                            "index",
                            "value_type",
                            "grammatical_role",
                            "do_not_assume_character_name_or_possessive",
                            "note",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["slots"],
            "additionalProperties": False,
        }
        sresp = _call_sol_json(
            endpoint,
            headers,
            instructions=(
                "You are gpt-6.1-sol classifying RPG substitution slots based on v2_approved_samples. "
                "Be conservative: unless ALL usages prove it is an invariant fixed character name with clear role, "
                "keep do_not_assume_character_name_or_possessive=true and explain how workers should preserve whatever grammatical/referential role is explicit in source."
            ),
            user_payload={"slots": slot_payload},
            schema_name="slot_definition_adjudication",
            schema=slot_schema,
        )
        for sdec in sresp.get("slots") or ():
            idx = int(sdec["index"])
            if 0 <= idx < len(recurring):
                tok = recurring[idx]
                updated_slots[tok].update({
                    "value_type": sdec["value_type"],
                    "grammatical_role": sdec["grammatical_role"],
                    "do_not_assume_character_name_or_possessive": bool(
                        sdec["do_not_assume_character_name_or_possessive"]
                    ),
                    "note": sdec["note"],
                })

    return updated_conflicts, updated_slots


def _is_promotable_proper_noun_candidate(lhs: str, rhs: str) -> bool:
    if not lhs or not rhs or len(lhs) < 2 or len(lhs) > 24:
        return False
    if any(ch.isspace() for ch in lhs):
        return False
    # Focus on katakana proper nouns or explicit honorific terms; skip generic particles/grammar
    if _KATAKANA_RE.fullmatch(lhs) or _HONORIFIC_RE.fullmatch(lhs):
        return True
    return False


def _extract_proper_nouns_with_sol(
    work_dir: Path,
    v2_rows: list[dict[str, Any]],
    freeform_rules: list[str],
    existing_lhs: set[str],
    *,
    max_terms: int = 300,
    max_concurrency: int = 6,
) -> list[dict[str, Any]]:
    """Extract canonical proper-noun / honorific dictionary entries from v2 approvals + freeform rules."""
    endpoint, headers = _resolve_opencodex_endpoint(work_dir)
    v2_by_tok: dict[str, list[dict[str, str]]] = defaultdict(list)
    v2_freq: Counter[str] = Counter()
    for row in v2_rows:
        toks = extract_entity_tokens(row["source"])
        for tok in toks:
            v2_freq[tok] += 1
            if len(v2_by_tok[tok]) < 8:
                v2_by_tok[tok].append({"source": row["source"], "approved_target": row["text"]})

    free_by_tok: dict[str, list[str]] = defaultdict(list)
    free_freq: Counter[str] = Counter()
    for rule in freeform_rules:
        if not isinstance(rule, str):
            continue
        for tok in extract_entity_tokens(rule):
            free_freq[tok] += 1
            if len(free_by_tok[tok]) < 4:
                free_by_tok[tok].append(rule)

    all_toks = set(v2_freq) | set(free_freq)
    candidates = [
        tok
        for tok in all_toks
        if tok not in existing_lhs
        and len(tok) >= 2
        and (v2_freq[tok] >= 3 or free_freq[tok] >= 2)
    ]
    candidates.sort(key=lambda t: (-v2_freq[t], -free_freq[t], t))
    candidates = candidates[:max_terms]
    if not candidates:
        return []

    term_schema = {
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "term": {"type": "string"},
                        "category": {
                            "type": "string",
                            "enum": [
                                "character_name",
                                "place_or_org",
                                "skill_or_item",
                                "honorific_or_address",
                                "common_skip",
                            ],
                        },
                        "canonical_target": {"type": "string"},
                        "allowed_variants": {"type": "array", "items": {"type": "string"}},
                        "note": {"type": "string"},
                    },
                    "required": ["term", "category", "canonical_target", "allowed_variants", "note"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["entries"],
        "additionalProperties": False,
    }
    instructions = (
        "You are gpt-6.1-sol compiling an authoritative Japanese->Korean proper-noun & honorific dictionary "
        "strictly from attested v2_approved_samples and matching_freeform_rules. "
        "For each term: classify it as character_name, place_or_org, skill_or_item, honorific_or_address, or common_skip "
        "(use common_skip for ordinary loanwords, onomatopoeia, adverbs, incomplete katakana fragments, or ambiguous substrings). "
        "Preserve exact established spellings in canonical_target and list valid inflected/contextual renderings seen in v2 samples "
        "inside allowed_variants. Never invent unseen names or spellings."
    )

    batches = [candidates[i : i + 20] for i in range(0, len(candidates), 20)]

    def run_batch(chunk: list[str]) -> list[dict[str, Any]]:
        payload = {
            "terms": [
                {
                    "term": tok,
                    "v2_frequency": v2_freq[tok],
                    "freeform_rule_frequency": free_freq[tok],
                    "v2_approved_samples": v2_by_tok.get(tok, []),
                    "matching_freeform_rules": free_by_tok.get(tok, []),
                }
                for tok in chunk
            ]
        }
        try:
            resp = _call_sol_json(
                endpoint,
                headers,
                instructions=instructions,
                user_payload=payload,
                schema_name="proper_noun_dictionary_batch",
                schema=term_schema,
            )
            if resp.get("_refused") or not isinstance(resp.get("entries"), list):
                raise ValueError("refused_or_malformed")
            return resp["entries"]
        except Exception:
            if len(chunk) > 1:
                mid = len(chunk) // 2
                return run_batch(chunk[:mid]) + run_batch(chunk[mid:])
            return []

    extracted: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, max_concurrency)) as pool:
        for entries in pool.map(run_batch, batches):
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                cat = ent.get("category")
                term = str(ent.get("term") or "").strip()
                tgt = str(ent.get("canonical_target") or "").strip()
                if not term or not tgt or cat == "common_skip":
                    continue
                alts = []
                seen_a = {tgt}
                for a in ent.get("allowed_variants") or ():
                    sa = str(a).strip()
                    if sa and sa not in seen_a:
                        seen_a.add(sa)
                        alts.append(sa)
                extracted.append({
                    "term": term,
                    "category": cat,
                    "canonical_target": tgt,
                    "allowed_variants": alts,
                    "note": str(ent.get("note") or ""),
                    "v2_frequency": int(v2_freq.get(term, 0)),
                    "tokens": sorted(extract_entity_tokens(term) or {term}),
                })
    extracted.sort(key=lambda e: (-e["v2_frequency"], e["term"]))
    return extracted


def compile_terminology_guidance(
    work_dir: Path,
    *,
    resolve_conflicts_via_sol: bool = False,
    extract_proper_nouns_via_sol: bool = False,
    promote_safe_glossary: bool = False,
) -> dict[str, Any]:
    """Compile normalized global terminology & slot definitions into ``context/compiled-terminology-guidance.json``.

    Returns strictly metadata-only counts (never prints or returns game text).
    """
    work_dir = work_dir.resolve()
    cfg_path = work_dir / "game-l10n.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.is_file() else {}
    cp_rel = str((cfg.get("files") or {}).get("context_pack") or "context/context-pack.json")
    cp_path = work_dir / cp_rel
    cp = json.loads(cp_path.read_text(encoding="utf-8-sig")) if cp_path.is_file() else {}

    norm = normalize_context_pack_terminology_rules(cp.get("terminology_rules") or ())
    segments = _load_segments_from_workset(work_dir)
    slots = extract_slot_patterns(segments)
    v2_rows = _load_v2_approved_rows(work_dir)

    conflicts = norm["unresolved_conflicts"]
    if resolve_conflicts_via_sol:
        conflicts, slots = _resolve_conflicts_with_sol(work_dir, conflicts, slots, v2_rows, segments)

    canonical_rules = list(norm["canonical_rules"])
    existing_lhs = {str(e["lhs"]) for e in canonical_rules} | {str(c["lhs"]) for c in conflicts}
    proper_noun_dict: list[dict[str, Any]] = []
    if extract_proper_nouns_via_sol:
        proper_noun_dict = _extract_proper_nouns_with_sol(
            work_dir,
            v2_rows,
            norm["freeform_rules"],
            existing_lhs,
        )
        for item in proper_noun_dict:
            lhs = item["term"]
            if lhs in existing_lhs:
                continue
            existing_lhs.add(lhs)
            alts = item.get("allowed_variants") or []
            suffix = f" (허용 변형: {', '.join(alts)})" if alts else ""
            canonical_rules.append({
                "lhs": lhs,
                "rhs": item["canonical_target"],
                "rule": f"{lhs} -> {item['canonical_target']}{suffix}",
                "tokens": item["tokens"],
                "source_kind": f"sol_extracted:{item['category']}",
            })
    else:
        prior = load_compiled_guidance(work_dir)
        if prior and isinstance(prior.get("proper_noun_dictionary"), list):
            proper_noun_dict = list(prior["proper_noun_dictionary"])
            for item in proper_noun_dict:
                lhs = str(item.get("term") or "")
                tgt = str(item.get("canonical_target") or "")
                if lhs and tgt and lhs not in existing_lhs:
                    existing_lhs.add(lhs)
                    alts = [str(a) for a in (item.get("allowed_variants") or ()) if a]
                    suffix = f" (허용 변형: {', '.join(alts)})" if alts else ""
                    canonical_rules.append({
                        "lhs": lhs,
                        "rhs": tgt,
                        "rule": f"{lhs} -> {tgt}{suffix}",
                        "tokens": list(item.get("tokens") or sorted(extract_entity_tokens(lhs) or {lhs})),
                        "source_kind": f"sol_extracted:{item.get('category', 'proper_noun')}",
                    })

    compiled = {
        "schema": COMPILED_GUIDANCE_SCHEMA,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "input_rule_count": norm["input_rule_count"],
        "dedup_rule_count": norm["dedup_rule_count"],
        "canonical_rules": canonical_rules,
        "conflicts": conflicts,
        "freeform_rules": norm["freeform_rules"],
        "slot_definitions": slots,
        "proper_noun_dictionary": proper_noun_dict,
    }
    _atomic_write_json(work_dir / COMPILED_GUIDANCE_RELATIVE, compiled)

    promoted_count = 0
    rejected_candidates = 0
    v2_regressions = 0
    existing_glossary = load_workspace_glossary(work_dir)

    if promote_safe_glossary:
        default_source_lang = str((cfg.get("project") or {}).get("source_language") or "")
        v2_pairs = [
            (
                Segment(id=row["segment_id"], source=row["source"], metadata=row["metadata"]),
                row["text"],
            )
            for row in v2_rows
        ]
        baseline_fail_ids = {
            seg.id
            for seg, txt in v2_pairs
            if validate_integrity(seg, txt, existing_glossary)
        }
        seen_cand_sources = {g.source for g in existing_glossary}
        candidates: list[GlossaryEntry] = []
        for entry in norm["canonical_rules"]:
            lhs, rhs = entry["lhs"], entry["rhs"]
            if lhs in seen_cand_sources or not _is_promotable_proper_noun_candidate(lhs, rhs):
                continue
            seen_cand_sources.add(lhs)
            candidates.append(
                GlossaryEntry(
                    source=lhs,
                    target=rhs,
                    note="Promoted from conflict-free context-pack terminology rule (verified 0 v2 regressions)",
                    authority="project_glossary",
                    source_language=default_source_lang,
                )
            )
        for citem in conflicts:
            if citem.get("status") != "resolved":
                continue
            lhs = str(citem.get("lhs") or "")
            rhs = str(citem.get("canonical_target") or "")
            alts = tuple(str(x) for x in (citem.get("allowed_variants") or ()) if isinstance(x, str) and x)
            if lhs in seen_cand_sources or not _is_promotable_proper_noun_candidate(lhs, rhs):
                continue
            seen_cand_sources.add(lhs)
            candidates.append(
                GlossaryEntry(
                    source=lhs,
                    target=rhs,
                    targets=alts,
                    note="Promoted from sol-adjudicated context-pack terminology rule (verified 0 v2 regressions)",
                    authority="project_glossary",
                    source_language=default_source_lang,
                )
            )
        for pitem in proper_noun_dict:
            lhs = str(pitem.get("term") or "")
            rhs = str(pitem.get("canonical_target") or "")
            alts = tuple(str(x) for x in (pitem.get("allowed_variants") or ()) if isinstance(x, str) and x)
            if lhs in seen_cand_sources or not _is_promotable_proper_noun_candidate(lhs, rhs):
                continue
            seen_cand_sources.add(lhs)
            candidates.append(
                GlossaryEntry(
                    source=lhs,
                    target=rhs,
                    targets=alts,
                    note=f"Promoted from sol-extracted {pitem.get('category', 'proper_noun')} dictionary (verified 0 v2 regressions)",
                    authority="project_glossary",
                    source_language=default_source_lang,
                )
            )

        accepted_entries: list[GlossaryEntry] = list(existing_glossary)
        for cand in candidates:
            new_fail = False
            for seg, txt in v2_pairs:
                if cand.source in seg.source and seg.id not in baseline_fail_ids:
                    if validate_integrity(seg, txt, [cand]):
                        new_fail = True
                        break
            if new_fail:
                rejected_candidates += 1
            else:
                accepted_entries.append(cand)
                promoted_count += 1

        # Final end-to-end verification across ALL v2 rows
        for seg, txt in v2_pairs:
            if seg.id not in baseline_fail_ids and validate_integrity(seg, txt, accepted_entries):
                v2_regressions += 1
        if v2_regressions > 0:
            raise ValueError(f"E_GLOSSARY_PROMOTION_V2_REGRESSION:{v2_regressions}")

        if promoted_count > 0:
            gpath = _glossary_path(work_dir)
            _atomic_write_json(gpath, [asdict(g) for g in accepted_entries])

    readiness = audit_review_context_readiness(work_dir, segments)
    cat_counts = Counter(str(item.get("category") or "other") for item in proper_noun_dict)
    return {
        "schema": COMPILED_GUIDANCE_SCHEMA,
        "artifact": COMPILED_GUIDANCE_RELATIVE,
        "input_rule_count": norm["input_rule_count"],
        "dedup_rule_count": norm["dedup_rule_count"],
        "canonical_rules_count": len(canonical_rules),
        "conflicts_total": len(conflicts),
        "conflicts_resolved": sum(1 for c in conflicts if c.get("status") == "resolved"),
        "conflicts_context_dependent": sum(1 for c in conflicts if c.get("status") == "context_dependent"),
        "conflicts_unresolved": sum(1 for c in conflicts if c.get("status") not in ("resolved", "context_dependent")),
        "freeform_rules_count": len(norm["freeform_rules"]),
        "proper_nouns_extracted": len(proper_noun_dict),
        "proper_noun_categories": dict(cat_counts),
        "slot_definitions_count": len(slots),
        "v2_rows_checked": len(v2_rows),
        "glossary_promoted": promoted_count,
        "glossary_rejected_for_v2_compat": rejected_candidates,
        "v2_integrity_regressions": v2_regressions,
        "readiness": readiness,
    }


def _has_sol_safety_refusal_history(review_state: dict[str, Any]) -> bool:
    for att in review_state.get("attempts") or ():
        if not isinstance(att, dict):
            continue
        model = str(att.get("model") or "")
        if (
            "gpt-6.1-sol" in model
            and att.get("operational") is not True
            and att.get("status") in {"error", "refused"}
            and not att.get("issues")
        ):
            return True
    return False


def filter_rewrite_queues(
    work_dir: Path,
    queue_paths: list[Path],
    *,
    max_concurrency: int = 6,
) -> dict[str, Any]:
    """Screen unexecuted ``rewrite-input.jsonl`` queues with ``gpt-6.1-sol:low`` while skipping done/cached/pre-refused rows."""
    from .native_review import _review_approval_state, _review_queue_superseded

    work_dir = work_dir.resolve()
    endpoint, headers = _resolve_opencodex_endpoint(work_dir)
    compiled = load_compiled_guidance(work_dir)
    glossary = load_workspace_glossary(work_dir)
    existing_filters = load_rewrite_finding_filters(work_dir)
    v2_rows = _load_v2_approved_rows(work_dir)

    v2_by_tok: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in v2_rows:
        for tok in extract_terminology_tokens(row["source"]):
            if len(v2_by_tok[tok]) < 12:
                v2_by_tok[tok].append({"source": row["source"], "approved_target": row["text"]})

    all_items: list[dict[str, Any]] = []
    pre_refused_entries: dict[str, dict[str, Any]] = {}
    per_queue_counts: dict[str, Counter[str]] = {}
    skipped_completed = 0
    skipped_cached = 0
    skipped_pre_refused = 0
    for qpath in queue_paths:
        qp = (work_dir / qpath).resolve() if not qpath.is_absolute() else qpath.resolve()
        qp.relative_to(work_dir)
        qlabel = qp.relative_to(work_dir).as_posix()
        per_queue_counts[qlabel] = Counter()
        for line in qp.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            seg_dict = json.loads(line)
            seg = Segment(**seg_dict)
            meta = seg.metadata
            cand = meta.get("_parr0t_candidate") or {}
            cand_text = str(cand.get("text") or "")
            cand_gen = int(cand.get("generation") or 0)
            cand_digest = str(cand.get("digest") or "")

            dummy = SimpleNamespace(
                segment_id=seg.id,
                source=seg.source,
                text=cand_text,
                candidate_generation=cand_gen,
                candidate_digest=cand_digest,
            )
            if (
                _review_approval_state(work_dir, dummy, segment=seg, match_result=False)[0] == "valid"
                or _review_queue_superseded(work_dir, seg)
            ):
                skipped_completed += 1
                continue

            cached_entry = existing_filters.get(seg.id)
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("filter_verdict") != "refused"
                and cached_entry.get("candidate_generation") == cand_gen
                and str(cached_entry.get("candidate_digest") or "") == cand_digest
            ):
                skipped_cached += 1
                per_queue_counts[qlabel][str(cached_entry.get("filter_verdict") or "keep_all")] += 1
                continue

            review_state = meta.get("_parr0t_review_state") or {}
            rs_meta = review_state.get("metadata") or {}
            rw_issues = list(rs_meta.get("rewrite_issues") or ())
            raw_rf = rs_meta.get("rewrite_findings")
            if isinstance(raw_rf, dict):
                rw_findings = list(raw_rf.get("items") or raw_rf.get("findings") or ())
            elif isinstance(raw_rf, list):
                rw_findings = list(raw_rf)
            else:
                rw_findings = []

            if _has_sol_safety_refusal_history(review_state):
                skipped_pre_refused += 1
                per_queue_counts[qlabel]["refused"] += 1
                pre_refused_entries[seg.id] = {
                    "filter_verdict": "refused",
                    "keep_finding_indices": list(range(len(rw_findings))),
                    "drop_finding_indices": [],
                    "keep_valid_findings": list(rw_findings),
                    "drop_ungrounded_findings": [],
                    "drop_reasons": [],
                    "guidance_note_ko": "이전 gpt-6.1-sol 거절 이력으로 스크리닝 생략",
                    "queue": qlabel,
                    "candidate_generation": cand_gen,
                    "candidate_digest": cand_digest,
                }
                continue

            local_fc = meta.get("parr0t_focused_context") or {}
            local_rules = list(((local_fc.get("localization_context") or {}).get("terminology_rules") or ()))
            matched_global = match_guidance_for_segment(seg, compiled_guidance=compiled, glossary=glossary)

            seen_v2 = {seg.source}
            v2_comps: list[dict[str, str]] = []
            for tok in sorted(extract_terminology_tokens(f"{seg.previous}\n{seg.source}\n{seg.next}")):
                for comp in v2_by_tok.get(tok, ()):
                    if comp["source"] in seen_v2:
                        continue
                    seen_v2.add(comp["source"])
                    v2_comps.append(comp)
                    if len(v2_comps) >= 6:
                        break
                if len(v2_comps) >= 6:
                    break

            all_items.append({
                "idx": len(all_items),
                "queue": qlabel,
                "target_id": seg.id,
                "candidate_generation": cand_gen,
                "candidate_digest": cand_digest,
                "source": seg.source,
                "previous": seg.previous,
                "next": seg.next,
                "candidate_translation": cand_text,
                "rewrite_issues": rw_issues,
                "rewrite_findings": rw_findings,
                "local_terminology_rules": local_rules,
                "matched_global_guidance": matched_global,
                "v2_comparators": v2_comps,
            })

    drop_reason_enum = [
        "ungrounded_proper_noun_rename",
        "speculative_slot_identity_or_possessive",
        "contradicts_compiled_guidance_or_v2",
        "conflicting_fragment_rule",
        "optional_style_preference",
        "other",
    ]
    filter_schema = {
        "type": "object",
        "properties": {
            "decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "idx": {"type": "integer"},
                        "filter_verdict": {
                            "type": "string",
                            "enum": [
                                "keep_all",
                                "partial_filter_valid_only",
                                "false_rewrite_keep_candidate",
                                "refused",
                            ],
                        },
                        "keep_finding_indices": {"type": "array", "items": {"type": "integer"}},
                        "drop_finding_indices": {"type": "array", "items": {"type": "integer"}},
                        "drop_reasons": {
                            "type": "array",
                            "items": {"type": "string", "enum": drop_reason_enum},
                        },
                        "guidance_note_ko": {"type": "string"},
                    },
                    "required": [
                        "idx",
                        "filter_verdict",
                        "keep_finding_indices",
                        "drop_finding_indices",
                        "drop_reasons",
                        "guidance_note_ko",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["decisions"],
        "additionalProperties": False,
    }
    instructions = (
        "You are gpt-6.1-sol performing pre-rewrite finding screening to stop ungrounded proper-noun renames, "
        "speculative undefined-slot identity/possessive edits, conflicting-fragment rule enforcement, and unnecessary "
        "stylistic rewrites BEFORE rewriters run. "
        "For each item, examine rewrite_findings (0-indexed) against source, previous/next, candidate_translation, "
        "matched_global_guidance (authoritative compiled glossary/rules/slot definitions/conflict warnings), and v2_comparators:\n"
        "- Each entry in rewrite_findings is an object {issue, candidate_span, instruction} (0-indexed). If rewrite_findings is empty, judge based on rewrite_issues and the text itself.\n"
        "- Classify each finding index into keep_finding_indices (genuine meaning/role inversion, omission, concrete token/formatting error, "
        "or violation of an attested non-conflicting rule) or drop_finding_indices (ungrounded proper-noun rename contradicting matched_global_guidance/v2, "
        "guessing a character/possessive role on an undefined substitution slot, conflicting fragment rule, or optional style preference).\n"
        "- Set filter_verdict='keep_all' if all findings are valid; 'partial_filter_valid_only' if some should be kept and some dropped; "
        "'false_rewrite_keep_candidate' if ALL findings should be dropped and candidate_translation is acceptable.\n"
        "- Keep guidance_note_ko concise and strictly grounded in valid kept findings (or state why candidate should stay unchanged)."
    )

    batches = [all_items[i : i + 10] for i in range(0, len(all_items), 10)]

    def run_filter_batch(chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
        payload = {
            "items": [
                {
                    "idx": it["idx"],
                    "source": it["source"],
                    "previous": it["previous"],
                    "next": it["next"],
                    "candidate_translation": it["candidate_translation"],
                    "rewrite_issues": it["rewrite_issues"],
                    "rewrite_findings": it["rewrite_findings"],
                    "local_terminology_rules": it["local_terminology_rules"],
                    "matched_global_guidance": it["matched_global_guidance"],
                    "v2_comparators": it["v2_comparators"],
                }
                for it in chunk
            ]
        }
        try:
            resp = _call_sol_json(
                endpoint,
                headers,
                instructions=instructions,
                user_payload=payload,
                schema_name="rewrite_queue_filter_batch",
                schema=filter_schema,
                reasoning_effort="low",
            )
            if resp.get("_refused") or not isinstance(resp.get("decisions"), list):
                raise ValueError("refused_or_malformed")
            return resp["decisions"]
        except Exception:
            if len(chunk) > 1:
                mid = len(chunk) // 2
                return run_filter_batch(chunk[:mid]) + run_filter_batch(chunk[mid:])
            it = chunk[0]
            return [{
                "idx": it["idx"],
                "filter_verdict": "refused",
                "keep_finding_indices": list(range(len(it["rewrite_findings"]))),
                "drop_finding_indices": [],
                "drop_reasons": [],
                "guidance_note_ko": "스크리닝 거절/오류로 기존 지시 유지",
            }]

    decisions_by_idx: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, max_concurrency)) as pool:
        futs = [pool.submit(run_filter_batch, b) for b in batches]
        for fut in as_completed(futs):
            for dec in fut.result():
                decisions_by_idx[int(dec["idx"])] = dec

    filters_by_target_id: dict[str, dict[str, Any]] = dict(pre_refused_entries)
    drop_reasons_hist: Counter[str] = Counter()
    overall_counts: Counter[str] = Counter()
    if skipped_pre_refused:
        overall_counts["refused"] += skipped_pre_refused
    for it in all_items:
        idx = it["idx"]
        dec = decisions_by_idx.get(idx) or {
            "filter_verdict": "refused",
            "keep_finding_indices": list(range(len(it["rewrite_findings"]))),
            "drop_finding_indices": [],
            "drop_reasons": [],
            "guidance_note_ko": "스크리닝 누락으로 기존 지시 유지",
        }
        fv = str(dec["filter_verdict"])
        findings = it["rewrite_findings"]
        keep_idx = [int(i) for i in (dec.get("keep_finding_indices") or ()) if isinstance(i, int) and 0 <= i < len(findings)]
        drop_idx = [int(i) for i in (dec.get("drop_finding_indices") or ()) if isinstance(i, int) and 0 <= i < len(findings)]
        reasons = [str(r) for r in (dec.get("drop_reasons") or ())]
        filters_by_target_id[it["target_id"]] = {
            "filter_verdict": fv,
            "keep_finding_indices": keep_idx,
            "drop_finding_indices": drop_idx,
            "keep_valid_findings": [findings[i] for i in keep_idx],
            "drop_ungrounded_findings": [findings[i] for i in drop_idx],
            "drop_reasons": reasons,
            "guidance_note_ko": str(dec.get("guidance_note_ko") or ""),
            "queue": it["queue"],
            "candidate_generation": it["candidate_generation"],
            "candidate_digest": it["candidate_digest"],
        }
        overall_counts[fv] += 1
        per_queue_counts[it["queue"]][fv] += 1
        for dr in reasons:
            drop_reasons_hist[dr] += 1

    merged_filters = dict(existing_filters)
    merged_filters.update(filters_by_target_id)
    _atomic_write_json(
        work_dir / REWRITE_FILTERS_RELATIVE,
        {
            "schema": REWRITE_FILTERS_SCHEMA,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "filters_by_target_id": merged_filters,
        },
    )
    return {
        "schema": REWRITE_FILTERS_SCHEMA,
        "artifact": REWRITE_FILTERS_RELATIVE,
        "total_screened": len(all_items),
        "skipped_completed": skipped_completed,
        "skipped_cached": skipped_cached,
        "skipped_pre_refused": skipped_pre_refused,
        "verdict_counts": dict(overall_counts),
        "drop_reasons": dict(drop_reasons_hist),
        "per_queue": {k: dict(v) for k, v in per_queue_counts.items()},
    }


def build_subagent_worker_contract(
    work_dir: Path,
    manifest: dict[str, Any],
    manifest_path: Path,
    *,
    wave: int,
    findings_required: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the private worker-contract sidecar JSON for ``antigravity/neon-subagent`` parity."""
    from .neon_host import _is_confirmation_batch, _system_instructions

    pass_kind = str(manifest.get("pass_kind") or "translation")
    compiled = load_compiled_guidance(work_dir)
    glossary = load_workspace_glossary(work_dir)
    rw_filters = load_rewrite_finding_filters(work_dir) if pass_kind == "rewrite" else {}

    wave_rows: list[dict[str, Any]] = []
    segments: list[Segment] = []
    per_task_guidance: dict[str, dict[str, dict[str, Any]]] = {}
    for task in manifest.get("tasks") or ():
        if task.get("wave") != wave:
            continue
        tfile = (manifest_path.parent / task["file"]).resolve()
        if not tfile.is_file():
            continue
        task_map: dict[str, dict[str, Any]] = {}
        for line in tfile.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            wave_rows.append(row)
            seg_dict = row.get("segment")
            if not isinstance(seg_dict, dict):
                continue
            seg = Segment(**seg_dict)
            segments.append(seg)
            entry_g: dict[str, Any] = {}
            matched = match_guidance_for_segment(seg, compiled_guidance=compiled, glossary=glossary)
            if matched:
                entry_g.update(matched)
            if pass_kind == "rewrite":
                matched_filt = matching_rewrite_finding_filter(
                    rw_filters.get(row["target_id"]),
                    seg.metadata.get("_parr0t_candidate"),
                )
                if matched_filt is not None:
                    entry_g["rewrite_guidance_filter"] = matched_filt
            if entry_g:
                task_map[row["target_id"]] = entry_g
        if task_map:
            per_task_guidance[task["file"]] = task_map

    system_instructions = _system_instructions(
        pass_kind,
        manifest,
        findings_required=findings_required,
        confirmation_pass=_is_confirmation_batch(pass_kind, wave_rows),
    )
    readiness = audit_review_context_readiness(work_dir, segments)
    sidecar = {
        "schema": SUBAGENT_WORKER_CONTRACT_SCHEMA,
        "pass_kind": pass_kind,
        "findings_required": findings_required,
        "system_instructions": system_instructions,
        "forbidden_workspace_reads": [
            "**/accepted-legacy.json",
            "**/legacy*.json",
            "**/*v1*.json",
            ".game-l10n/native/review-approvals/**",
        ],
        "prohibition_note": (
            "NEVER read or rely on unreviewed legacy v1 files (e.g. accepted-legacy.json) as terminology "
            "or tone authority. Ground every finding solely in segment.source, segment.previous/next, "
            "parr0t_focused_context, and matched_global_guidance."
        ),
        "context_readiness": readiness,
        "per_task_guidance": per_task_guidance,
    }
    return sidecar, readiness
