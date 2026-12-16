from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..errors import GameL10nError


QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
COMPARE_RIGHT_RE = re.compile(
    r'(?P<ref>(?:S|CSelf)\[[^\]]+\])\s*(?:eq|==|ne|!=)\s*"(?P<value>(?:[^"\\]|\\.)*)"'
)
COMPARE_LEFT_RE = re.compile(
    r'"(?P<value>(?:[^"\\]|\\.)*)"\s*(?:eq|==|ne|!=)\s*(?P<ref>(?:S|CSelf)\[[^\]]+\])'
)
SET_STRING_RE = re.compile(
    r'SetString(?:\(targetRef=|\s+)(?P<ref>(?:S|CSelf)\[[^\]]+\])'
    r'(?:[^)]*\)\s*|\s*=\s*)'
    r'"(?P<value>(?:[^"\\]|\\.)*)"'
)
RESOURCE_LITERAL_RE = re.compile(
    r"(?i)^(?:.+[\\/])?.+\."
    r"(?:txt|png|jpe?g|bmp|gif|webp|ogg|wav|mp3|mps|wolf|dat|project|ttf|otf|ogv|mp4)$"
)
PUTSELECT_RE = re.compile(r"^\s*@putselect\s+(.*)$")
VISIBLE_SCRIPT_COMMANDS = {
    "@jimaku",
    "@mono_txt",
    "@placename",
    "@putselect",
    "@select",
    "@subtitle",
    "@sumo_actionlist",
    "@toki-teach",
}


class WolfIntegrityError(GameL10nError):
    """Raised when localization changes a WOLF runtime identifier or structure."""


@dataclass(slots=True, frozen=True)
class RuntimeAudit:
    files: int
    lines: int
    text_script_commands: int = 0
    translated_visible_commands: int = 0


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _unescape_wscript(value: str) -> str:
    out: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\" and index + 1 < length and value[index + 1] in {'"', "\\"}:
            out.append(value[index + 1])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def looks_like_resource_literal(value: str) -> bool:
    stripped = value.strip()
    return bool(RESOURCE_LITERAL_RE.fullmatch(stripped)) or stripped.startswith("Text_Script/")


def _current_scope(line: str, kind: str, state: tuple[int | None, int | None]) -> tuple[int | None, int | None]:
    event, page = state
    if kind == "common":
        match = re.match(r"^(?:@commonevent|commonEvent)\s+(\d+)\b", line)
        return (int(match.group(1)), None) if match else state
    match = re.match(r"^event\s+(\d+)\b", line)
    if match:
        return int(match.group(1)), None
    match = re.match(r"^\s+page\s+(\d+)\s*\{", line)
    return (event, int(match.group(1))) if match else state


def script_scope_data(path: Path, kind: str) -> tuple[dict[tuple[int, int | None], set[str]], set[str]]:
    if kind not in {"common", "map"}:
        raise ValueError("kind must be 'common' or 'map'")
    controls: dict[tuple[int, int | None], set[str]] = {}
    global_controls: set[str] = set()
    state: tuple[int | None, int | None] = (None, None)
    for line in _read_text_with_fallback(path).splitlines():
        state = _current_scope(line, kind, state)
        if state[0] is None:
            continue
        for pattern in (COMPARE_RIGHT_RE, COMPARE_LEFT_RE):
            for match in pattern.finditer(line):
                value = _unescape_wscript(match.group("value"))
                controls.setdefault(state, set()).add(value)
                if match.group("ref").startswith("S["):
                    global_controls.add(value)
    return controls, global_controls


def _script_call_and_db_keys(path: Path, kind: str) -> tuple[dict[tuple[int, int | None], set[str]], set[str]]:
    scoped: dict[tuple[int, int | None], set[str]] = {}
    all_keys: set[str] = set()
    state: tuple[int | None, int | None] = (None, None)
    for line in _read_text_with_fallback(path).splitlines():
        state = _current_scope(line, kind, state)
        quotes = [_unescape_wscript(q) for q in QUOTED_RE.findall(line)]
        keys: list[str] = []
        if ("CommonEventByName(" in line or re.match(r'^\s*call\s+"', line)) and quotes:
            keys.append(quotes[0])
        if "Database(" in line and len(quotes) > 1:
            keys.extend(quotes[1:])
        if keys:
            all_keys.update(keys)
            if state[0] is not None:
                scoped.setdefault(state, set()).update(keys)
    return scoped, all_keys


def _iter_translation_entries(node: Any) -> Iterable[dict[str, Any]]:
    if isinstance(node, dict):
        if isinstance(node.get("source"), str) and isinstance(node.get("text"), str):
            yield node
        for value in node.values():
            yield from _iter_translation_entries(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_translation_entries(value)


def _iter_scene_lists(node: Any) -> Iterable[list[dict[str, Any]]]:
    if isinstance(node, dict):
        scenes = node.get("scenes")
        if isinstance(scenes, list):
            yield [item for item in scenes if isinstance(item, dict)]
        for key, value in node.items():
            if key != "scenes":
                yield from _iter_scene_lists(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_scene_lists(value)


def _candidate_runtime_keys(source: str) -> tuple[str, ...]:
    match = PUTSELECT_RE.match(source)
    if match:
        payload = match.group(1).strip()
        return (source, payload) if payload else (source,)
    return (source,)


def protect_runtime_identifiers(
    translated_json_root: Path,
    original_scripts: Mapping[str, Path],
    *,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Restore translated values that are runtime keys or resource paths.

    ``original_scripts`` maps names such as ``CommonEvent.dat`` and ``Map001.mps``
    to their original decompiled WScript files.
    """
    repairs: list[dict[str, Any]] = []
    parsed_scripts: dict[str, tuple[str, dict[tuple[int, int | None], set[str]], set[str], dict[tuple[int, int | None], set[str]], set[str]]] = {}
    all_global_controls: set[str] = set()
    all_call_db_keys: set[str] = set()
    for name, script_path in original_scripts.items():
        kind = "common" if name == "CommonEvent.dat" else "map"
        scoped_controls, global_controls = script_scope_data(script_path, kind)
        scoped_keys, flat_keys = _script_call_and_db_keys(script_path, kind)
        parsed_scripts[name] = (kind, scoped_controls, global_controls, scoped_keys, flat_keys)
        all_global_controls.update(global_controls)
        all_call_db_keys.update(flat_keys)

    for json_path in sorted(translated_json_root.rglob("*.json")):
        document = json.loads(json_path.read_text(encoding="utf-8-sig"))
        relative = json_path.relative_to(translated_json_root).as_posix()
        runtime_name = json_path.name.removesuffix(".json")
        if runtime_name not in parsed_scripts:
            rel_name = relative.removesuffix(".json")
            if rel_name in parsed_scripts:
                runtime_name = rel_name
        changed = False
        repaired_entries: set[int] = set()

        if runtime_name in parsed_scripts:
            kind, scoped_controls, global_controls, scoped_keys, flat_keys = parsed_scripts[runtime_name]
            for scenes in _iter_scene_lists(document):
                for scene in scenes:
                    event_id = scene.get("event")
                    raw_page = scene.get("page")
                    page = (1 if raw_page is None else raw_page) if kind == "map" else None
                    scope = (event_id, page)
                    protected = (
                        scoped_controls.get(scope, set())
                        | global_controls
                        | scoped_keys.get(scope, set())
                        | flat_keys
                    )
                    for entry in _iter_translation_entries(scene.get("lines", [])):
                        source = entry["source"]
                        target = entry["text"]
                        if source == target:
                            continue
                        candidates = _candidate_runtime_keys(source)
                        if not any(candidate in protected for candidate in candidates):
                            continue
                        reason = (
                            "call or database lookup key"
                            if any(candidate in (scoped_keys.get(scope, set()) | flat_keys) for candidate in candidates)
                            and not any(candidate in (scoped_controls.get(scope, set()) | global_controls) for candidate in candidates)
                            else "string comparison key"
                        )
                        repairs.append(
                            {
                                "file": relative,
                                "event": event_id,
                                "page": page if kind == "map" else raw_page,
                                "reason": reason,
                                "source": source,
                            }
                        )
                        entry["text"] = source
                        repaired_entries.add(id(entry))
                        changed = True

        for entry in _iter_translation_entries(document):
            if id(entry) in repaired_entries:
                continue
            source = entry["source"]
            if source == entry["text"]:
                continue
            candidates = _candidate_runtime_keys(source)
            if any(looks_like_resource_literal(candidate) for candidate in candidates):
                repairs.append(
                    {
                        "file": relative,
                        "reason": "resource or script path",
                        "source": source,
                    }
                )
                entry["text"] = source
                changed = True
            elif any(candidate in all_call_db_keys for candidate in candidates):
                repairs.append(
                    {
                        "file": relative,
                        "reason": "call or database lookup key",
                        "source": source,
                    }
                )
                entry["text"] = source
                changed = True
            elif any(candidate in all_global_controls for candidate in candidates):
                repairs.append(
                    {
                        "file": relative,
                        "reason": "string comparison key",
                        "source": source,
                    }
                )
                entry["text"] = source
                changed = True

        if changed:
            json_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report = {"restored_count": len(repairs), "repairs": repairs}
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def validate_decompiled_pair(name: str, original_path: Path, localized_path: Path) -> int:
    original_lines = _read_text_with_fallback(original_path).splitlines()
    localized_lines = _read_text_with_fallback(localized_path).splitlines()
    if len(original_lines) != len(localized_lines):
        raise WolfIntegrityError(
            f"Runtime line count changed for {name}: {len(original_lines)} -> {len(localized_lines)}"
        )
    kind = "common" if name == "CommonEvent.dat" else "map"
    scoped_controls, global_controls = script_scope_data(original_path, kind)
    state: tuple[int | None, int | None] = (None, None)
    errors: list[str] = []
    for line_number, (original, localized) in enumerate(zip(original_lines, localized_lines), 1):
        state = _current_scope(original, kind, state)
        original_quotes = [_unescape_wscript(q) for q in QUOTED_RE.findall(original)]
        localized_quotes = [_unescape_wscript(q) for q in QUOTED_RE.findall(localized)]
        if "CommonEventByName(" in original or re.match(r'^\s*call\s+"', original):
            if not original_quotes or not localized_quotes or original_quotes[0] != localized_quotes[0]:
                errors.append(f"line {line_number}: called event name changed")
        if "Database(" in original and original_quotes[1:] != localized_quotes[1:]:
            errors.append(f"line {line_number}: database lookup identifier changed")
        original_resources = [value for value in original_quotes if looks_like_resource_literal(value)]
        localized_resources = [value for value in localized_quotes if looks_like_resource_literal(value)]
        if original_resources != localized_resources:
            errors.append(f"line {line_number}: resource/script path changed")
        setter = SET_STRING_RE.search(original)
        if setter and _unescape_wscript(setter.group("value")) in (scoped_controls.get(state, set()) | global_controls):
            localized_setter = SET_STRING_RE.search(localized)
            if localized_setter is None or _unescape_wscript(localized_setter.group("value")) != _unescape_wscript(setter.group("value")):
                errors.append(f"line {line_number}: string branch key changed")
    if errors:
        preview = "\n".join(errors[:80])
        raise WolfIntegrityError(f"Runtime WScript audit failed for {name}: {len(errors)} issue(s)\n{preview}")
    return len(original_lines)


def _command_skeleton(line: str) -> tuple[str, ...]:
    stripped = line.lstrip()
    parts = stripped.split()
    if not parts:
        return ()
    verb = parts[0]
    if verb in {"@putselect", "@placename", "@toki-teach", "@jimaku", "@mono_txt"}:
        return (verb,)
    if verb == "@select":
        return tuple(parts[:3])
    if verb == "@subtitle":
        return tuple(parts[:2])
    if verb == "@sumo_actionlist":
        match = re.match(r"^(.*?,msg,)(.*)(,\d+;\s*)$", stripped)
        return (verb, match.group(1), match.group(3)) if match else (stripped,)
    return (stripped,)


def validate_text_script_commands(source_root: Path, localized_root: Path) -> tuple[int, int]:
    errors: list[str] = []
    command_count = 0
    translated_visible = 0
    for source in sorted(source_root.rglob("*.txt")):
        relative = source.relative_to(source_root)
        localized = localized_root / relative
        if not localized.is_file():
            errors.append(f"missing text script: {relative}")
            continue
        source_commands = [
            line.rstrip()
            for line in _read_text_with_fallback(source).splitlines()
            if line.lstrip().startswith("@")
        ]
        localized_commands = [
            line.rstrip()
            for line in _read_text_with_fallback(localized).splitlines()
            if line.lstrip().startswith("@")
        ]
        command_count += len(source_commands)
        if len(source_commands) != len(localized_commands):
            errors.append(f"command count changed: {relative}")
            continue
        for index, (original, translated) in enumerate(zip(source_commands, localized_commands), 1):
            if original == translated:
                continue
            verb = original.lstrip().split(maxsplit=1)[0]
            if verb not in VISIBLE_SCRIPT_COMMANDS:
                errors.append(f"runtime command changed: {relative} command#{index}")
            elif _command_skeleton(original) != _command_skeleton(translated):
                errors.append(f"visible command structure changed: {relative} command#{index}")
            else:
                translated_visible += 1
    if errors:
        raise WolfIntegrityError(
            f"Text-script runtime audit failed: {len(errors)} issue(s)\n" + "\n".join(errors[:50])
        )
    return command_count, translated_visible


def audit_runtime_scripts(
    original_scripts: Mapping[str, Path],
    localized_scripts: Mapping[str, Path],
    *,
    original_text_root: Path | None = None,
    localized_text_root: Path | None = None,
    report_path: Path | None = None,
) -> RuntimeAudit:
    missing = sorted(set(original_scripts) - set(localized_scripts))
    if missing:
        raise WolfIntegrityError(f"Localized runtime scripts are missing: {', '.join(missing)}")
    total_lines = sum(
        validate_decompiled_pair(name, original_scripts[name], localized_scripts[name])
        for name in sorted(original_scripts)
    )
    commands = 0
    visible = 0
    if (original_text_root is None) != (localized_text_root is None):
        raise ValueError("Both original_text_root and localized_text_root are required together")
    if original_text_root is not None and localized_text_root is not None:
        commands, visible = validate_text_script_commands(original_text_root, localized_text_root)
    result = RuntimeAudit(len(original_scripts), total_lines, commands, visible)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(asdict(result), indent=2) + "\n", encoding="utf-8")
    return result
