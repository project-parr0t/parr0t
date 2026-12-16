from __future__ import annotations

import csv
import json
from dataclasses import fields, replace
from pathlib import Path
from typing import Any, Iterable

from .inventory_scope import _validate_active_display_scope, inventory_scope
from .models import AttemptRecord, Segment, TranslationResult


def load_dataclass_list(path: Path, cls: type) -> list[Any]:
    """Load a user JSON list (glossary, characters) into dataclasses; a missing file is empty."""
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    allowed = {item.name for item in fields(cls)}
    return [cls(**{key: value for key, value in row.items() if key in allowed}) for row in payload]


def read_segments(path: Path, *, context_provenance: dict | None = None) -> list[Segment]:
    suffix = path.suffix.lower()
    corrected_scope = False
    preserve_adjacency = False
    if suffix == ".jsonl":
        def rows() -> Iterable[dict[str, object]]:
            with path.open("r", encoding="utf-8-sig") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError(f"Row {line_number} must be an object")
                    yield row
    elif suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        raw_rows = payload["segments"] if isinstance(payload, dict) else payload
        preserve_adjacency = (
            isinstance(payload, dict)
            and payload.get("schema") in {
                "parr0t.context-qualified-workset.v1", "parr0t.native-review-queue.v1",
                "parr0t.source-inventory.v1",
            }
            and payload.get("adjacency") == "bound"
        )
        if isinstance(payload, dict) and payload.get("schema") == "parr0t.source-inventory.v1":
            raw_rows, correction = inventory_scope(payload, path)
            corrected_scope = correction is not None
            _validate_active_display_scope(payload, raw_rows)
        if not isinstance(raw_rows, list):
            raise ValueError("JSON segment input must contain a list")

        def rows() -> Iterable[dict[str, object]]:
            yield from raw_rows
    elif suffix == ".csv":
        def rows() -> Iterable[dict[str, object]]:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                yield from csv.DictReader(handle)
    else:
        raise ValueError(f"Unsupported segment format: {suffix}; use .jsonl, .json, or .csv")

    segments: list[Segment] = []
    seen: set[str] = set()
    known = {"id", "source", "speaker", "scene", "previous", "next", "metadata"}
    for index, row in enumerate(rows(), start=1):
        if not isinstance(row, dict):
            raise ValueError(f"Row {index} must be an object")
        segment_id = str(row.get("id", "")).strip()
        source = row.get("source")
        if not segment_id or not isinstance(source, str):
            raise ValueError(f"Row {index} requires string fields 'id' and 'source'")
        if segment_id in seen:
            raise ValueError(f"Duplicate segment id: {segment_id}")
        seen.add(segment_id)
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        metadata = {**metadata, **{key: value for key, value in row.items() if key not in known}}
        segments.append(
            Segment(
                id=segment_id,
                source=source,
                speaker=str(row.get("speaker", "") or ""),
                scene=str(row.get("scene", "") or ""),
                previous="" if corrected_scope and not preserve_adjacency else str(row.get("previous", "") or ""),
                next="" if corrected_scope and not preserve_adjacency else str(row.get("next", "") or ""),
                metadata=metadata,
            )
        )
        if context_provenance is not None:
            context_provenance[segment_id] = {
                "scope": "corrected_inventory" if corrected_scope else "source_records",
                **{name: ("serialized_bound" if preserve_adjacency else
                          "scope_rebuilt" if corrected_scope else
                          "serialized_explicit" if getattr(segments[-1], name) else
                          "serialized_empty" if name in row else "absent")
                   for name in ("previous", "next")},
            }
    if not preserve_adjacency and suffix == ".jsonl" and segments and all(
        isinstance(seg.metadata.get("_parr0t_review_state"), dict)
        and isinstance(seg.metadata["_parr0t_review_state"].get("queue_receipt"), str)
        and bool(seg.metadata["_parr0t_review_state"].get("queue_receipt"))
        for seg in segments
    ):
        preserve_adjacency = True
        if context_provenance is not None:
            for provenance in context_provenance.values():
                provenance["previous"] = "serialized_bound"
                provenance["next"] = "serialized_bound"
    if preserve_adjacency:
        return segments
    for index, segment in enumerate(segments):
        previous = segment.previous
        following = segment.next
        if not previous and index > 0:
            previous = segments[index - 1].source
        if not following and index + 1 < len(segments):
            following = segments[index + 1].source
        if previous != segment.previous or following != segment.next:
            segments[index] = replace(segment, previous=previous, next=following)
        if context_provenance is not None:
            provenance = context_provenance[segment.id]
            if not segment.previous and index > 0:
                provenance["previous"] = "inferred_record_neighbor"
            if not segment.next and index + 1 < len(segments):
                provenance["next"] = "inferred_record_neighbor"
    return segments


def write_results(path: Path, results: Iterable[TranslationResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    items = list(results)
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        body = "\n".join(json.dumps(item.to_dict(), ensure_ascii=False) for item in items)
        path.write_text(body + ("\n" if body else ""), encoding="utf-8")
    elif suffix == ".json":
        path.write_text(
            json.dumps({"results": [item.to_dict() for item in items]}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    elif suffix == ".csv":
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["id", "source", "text", "status", "translator", "reviewer", "from_cache", "errors"],
            )
            writer.writeheader()
            for item in items:
                writer.writerow(
                    {
                        "id": item.segment_id,
                        "source": item.source,
                        "text": item.text,
                        "status": item.status,
                        "translator": item.translator,
                        "reviewer": item.reviewer,
                        "from_cache": item.from_cache,
                        "errors": " | ".join(item.errors),
                    }
                )
    else:
        raise ValueError(f"Unsupported output format: {suffix}; use .jsonl, .json, or .csv")


def read_existing_translations(
    path: Path, *, empty_allowed_ids: set[str] | frozenset[str] = frozenset()
) -> dict[str, dict[str, str]]:
    """Read a prior result artifact as candidates for an explicit full review pass."""

    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        rows = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8-sig").split("\n")
            if line.strip()
        ]
    elif suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict):
            rows = payload.get("results", payload.get("segments", []))
        else:
            rows = payload
    elif suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    else:
        raise ValueError(f"Unsupported prior result format: {suffix}; use .jsonl, .json, or .csv")
    if not isinstance(rows, list):
        raise ValueError("Prior result artifact must contain a result list")

    candidates: dict[str, dict[str, str]] = {}
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"Prior result row {index} must be an object")
        target_id = row.get("segment_id", row.get("id"))
        source = row.get("source")
        text = row.get("text", row.get("translation"))
        if not isinstance(target_id, str) or not target_id:
            raise ValueError(f"Prior result row {index} requires a target ID")
        valid_text = isinstance(source, str) and isinstance(text, str) and (
            bool(text.strip())
            or (not source.strip() and text == source)
            or (text == "" and target_id in empty_allowed_ids)
        )
        if not valid_text:
            raise ValueError(f"Prior result {target_id!r} requires source and non-empty text")
        if target_id in candidates:
            raise ValueError(f"Prior result contains duplicate target ID: {target_id}")
        candidates[target_id] = {"source": source, "text": text}
    return candidates


def read_translation_results(path: Path) -> list[TranslationResult]:
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        def rows() -> Iterable[Any]:
            with path.open("r", encoding="utf-8-sig") as handle:
                for line in handle:
                    if line.strip():
                        yield json.loads(line)
    elif suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        raw_rows = payload.get("results", []) if isinstance(payload, dict) else []
        if not isinstance(raw_rows, list):
            raise ValueError("Held result artifact is malformed")

        def rows() -> Iterable[Any]:
            yield from raw_rows
    else:
        raise ValueError("Authoritative results require lossless JSON or JSONL, not CSV exports")
    results: list[TranslationResult] = []
    for row in rows():
        if not isinstance(row, dict):
            raise ValueError("Held result rows must be objects")
        value = dict(row)
        value["attempts"] = [AttemptRecord(**item) for item in value.get("attempts", [])]
        value["from_cache"] = False
        results.append(TranslationResult(**value))
    return results
