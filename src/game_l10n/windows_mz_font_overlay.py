"""Stage a value-only MZ font overlay from an exact offline media relay."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import subprocess
from pathlib import Path

_FAMILY = 'Malgun Gothic'
_SLOT = re.compile(r'"fallbackFonts"\s*:\s*("(?:[^"\\]|\\.)*")')
_MAIN = re.compile(r'Game_System\.prototype\.mainFontFace\s*=\s*function\s*\(\s*\)\s*\{\s*return\s*["\']rmmz-mainfont, ["\']\s*\+\s*\$dataSystem\.advanced\.fallbackFonts\s*;\s*\}')
_NUMBER = re.compile(r'Game_System\.prototype\.numberFontFace\s*=\s*function\s*\(\s*\)\s*\{\s*return\s*["\']rmmz-numberfont, ["\']\s*\+\s*this\.mainFontFace\(\s*\)\s*;\s*\}')


def _font_slot(original: bytes) -> tuple[str, dict, dict, str, tuple[int, int]]:
    text = original.decode('utf-8')
    system = json.loads(text.removeprefix('\ufeff'))
    advanced = system.get('advanced') if isinstance(system, dict) else None
    before = advanced.get('fallbackFonts') if isinstance(advanced, dict) else None
    matches = list(_SLOT.finditer(text))
    if not isinstance(before, str) or len(matches) != 1 or json.loads(matches[0][1]) != before:
        raise ValueError('E_MZ_FONT_SLOT_UNVERIFIED')
    return text, system, advanced, before, matches[0].span(1)


def _replace_font_slot(slot: tuple[str, dict, dict, str, tuple[int, int]], after: str) -> bytes:
    text, system, advanced, before, (start, end) = slot
    token = json.dumps(after, ensure_ascii=False)
    staged = text if before == after else text[:start] + token + text[end:]
    verified = json.loads(staged.removeprefix('\ufeff'))
    expected = {**system, 'advanced': {**advanced, 'fallbackFonts': after}}
    if verified != expected or (before != after and staged[:start] + text[start:end] + staged[start + len(token):] != text):
        raise ValueError('E_MZ_FONT_OVERLAY_NOT_REVERSIBLE')
    return staged.encode('utf-8')


def _overlay_system(original: bytes, consumer: str) -> tuple[bytes, dict, str, str]:
    if len(_MAIN.findall(consumer)) != 1 or len(_NUMBER.findall(consumer)) != 1:
        raise ValueError('E_MZ_FONT_CONSUMER_UNVERIFIED')
    slot = _font_slot(original)
    advanced, before = slot[2:4]
    families = {value.strip().strip('"\'').casefold() for value in before.split(',')}
    after = before if _FAMILY.casefold() in families else f'"{_FAMILY}"' + (f', {before}' if before else '')
    return _replace_font_slot(slot, after), advanced, before, after


def _merge_verified_font_overlay(
    original: bytes, translated: bytes, overlay: bytes, *, before: str, after: str,
) -> bytes:
    """Merge the sealed value delta without copying untranslated System fields."""
    base = _font_slot(original)
    target = _font_slot(translated)
    if base[3] != before or target[3] != before or _replace_font_slot(base, after) != overlay:
        raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
    return _replace_font_slot(target, after)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_WPF_LAYOUT = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName PresentationCore, WindowsBase
$inputData = ConvertFrom-Json ([Console]::In.ReadToEnd())
$culture = [Globalization.CultureInfo]::GetCultureInfo('ko-KR')
$type = [Windows.Media.Typeface]::new('Malgun Gothic')
$widths = [Collections.Generic.List[double]]::new()
foreach ($line in $inputData.lines) {
  $formatted = [Windows.Media.FormattedText]::new([string]$line, $culture,
    [Windows.FlowDirection]::LeftToRight, $type, $inputData.size, [Windows.Media.Brushes]::Black, 1.0)
  $widths.Add($formatted.WidthIncludingTrailingWhitespace)
}
ConvertTo-Json -InputObject @($widths.ToArray()) -Compress
'''
_DYNAMIC_LAYOUT = re.compile(r'\\|%[1-9]|%[a-zA-Z]|[\x00-\x08\x0b-\x1f\x7f]')
_LINE_BREAK = re.compile(r'\r\n|\n|\r')
_LAYOUT_KEYS = frozenset({'font_px', 'ui_canvas_px', 'total_records', 'measured_records', 'dynamic_records',
                          'overflow_at_canvas_width', 'changed_line_break_counts'})


def _synthetic_layout(rows: list, advanced: dict) -> dict[str, int]:
    size = advanced.get('fontSize')
    canvas = advanced.get('uiAreaWidth')
    if type(size) is not int or not 4 <= size <= 160 or type(canvas) is not int or not 64 <= canvas <= 8192:
        raise ValueError('E_MZ_FONT_LAYOUT_METRICS_UNBOUND')
    line_counts, lines = [], []
    changes = 0
    for row in rows:
        before = _LINE_BREAK.split(row.source)
        after = _LINE_BREAK.split(row.text)
        changes += len(before) != len(after)
        if not any(_DYNAMIC_LAYOUT.search(line) for line in after):
            line_counts.append(len(after))
            lines.extend(after)
    widths = []
    if lines:
        env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'USERPROFILE', 'PATH')
               if key in os.environ}
        powershell = Path(env['SYSTEMROOT']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        result = subprocess.run(
            [str(powershell), '-NoProfile', '-NonInteractive', '-STA', '-EncodedCommand',
             base64.b64encode(_WPF_LAYOUT.encode('utf-16le')).decode('ascii')],
            input=json.dumps({'lines': lines, 'size': size}).encode('ascii'), capture_output=True, env=env,
        )
        if result.returncode:
            raise ValueError('E_MZ_FONT_LAYOUT_MEASUREMENT_FAILED')
        widths = json.loads(result.stdout)
        if not isinstance(widths, list) or len(widths) != len(lines) or not all(
            type(width) in {int, float} and 0 <= width < 2**31 for width in widths
        ):
            raise ValueError('E_MZ_FONT_LAYOUT_MEASUREMENT_FAILED')
    overflow = offset = 0
    for count in line_counts:
        overflow += max(widths[offset:offset + count]) > canvas
        offset += count
    return {'font_px': size, 'ui_canvas_px': canvas, 'total_records': len(rows),
            'measured_records': len(line_counts), 'dynamic_records': len(rows) - len(line_counts),
            'overflow_at_canvas_width': overflow, 'changed_line_break_counts': changes}


def _proof_path(artifact: Path) -> Path:
    return artifact.with_suffix('.font-overlay.json')


def _verify_locale_merge(work: Path, task: dict, rows: list, system_path: Path, overlay: bytes,
                         before: str, after: str, read_bound) -> dict:
    from game_l10n.coverage import _inventory_document

    binding = task['windows_mz_font_overlay']['locale_merge']
    tools = work / 'tools'
    for name, digest in binding['tools'].items():
        path = tools / name
        if path.resolve() != path or _digest(path.read_bytes()) != digest:
            raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
    sys.path.insert(0, str(tools))
    try:
        from locale_apply import apply, restore
    finally:
        sys.path.pop(0)
    inventory_path = work / binding['inventory']
    if inventory_path.resolve() != inventory_path or _digest(inventory_path.read_bytes()) != binding['inventory_sha256']:
        raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
    inventory = _inventory_document(inventory_path)
    changes = {}
    for record, segment in zip(rows, inventory.active_rows, strict=True):
        if record.segment_id != segment['id'] or record.source != segment['source']:
            raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
        metadata = segment['metadata']
        key = metadata['source_root_index'], metadata['file']
        changes.setdefault(key, {})[record.segment_id] = record.text
    merged = 0
    catalogs = inventory.payload['coverage']['source_bindings']
    for catalog in catalogs:
        index, relative = catalog['source_root_index'], catalog['relative_path']
        path = Path(task['source_roots'][index]) / relative
        raw = read_bound(path)
        translations = changes.pop((index, relative), None)
        if not translations:
            raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
        patched, journal = apply(relative, raw.decode('utf-8'), translations, catalog['sha256'], index)
        if path == system_path:
            combined = _merge_verified_font_overlay(raw, patched.encode('utf-8'), overlay, before=before, after=after)
            patched = _replace_font_slot(_font_slot(combined), before).decode('utf-8')
            merged += 1
        if restore(patched, journal).encode('utf-8') != raw:
            raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
    if changes:
        raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
    if not merged and _replace_font_slot(_font_slot(overlay), before) != read_bound(system_path):
        raise ValueError('E_MZ_FONT_PACK_BINDING_MISMATCH')
    return {'catalog_files': len(catalogs), 'text_values': len(rows), 'shared_system_file': bool(merged),
            'exact_byte_restoration': True}


def _probe(work: Path, relay_path: Path, *, synthetic_layout: bool = False, verify_locale_merge: bool = False) -> dict:
    from game_l10n.data_plane_task import _atomic_bytes, _atomic_json, _load_bound_data_plane_relay
    from game_l10n.font_coverage import _cmap, _supported, _text_codepoints
    from game_l10n.formats import read_translation_results
    from game_l10n.tooling import _require_pack_input_binding

    relay, task = _load_bound_data_plane_relay(work, relay_path)
    from game_l10n.sdk_operations import bind_operation
    from game_l10n.workspace import load_config, require_sdk_activation

    operation = task.get('sdk_operation')
    activation = require_sdk_activation(work, load_config(work))
    if (not operation or activation != task['sdk_activation']
            or bind_operation(work, activation, {key: operation[key] for key in ('operation', 'payload')}) != operation):
        raise ValueError('E_MZ_FONT_OVERLAY_NOT_BOUND')
    task = {**task, **operation['payload']}
    script = Path(__file__).resolve()
    binding = {'argv': [str(script), *sys.argv[1:]], 'sha256': _digest(script.read_bytes())}
    if (os.name != 'nt' or relay['worker_role'] != 'image_ui_inventory'
            or task.get('purpose') != 'engine_media_bindings' or not task.get('windows_mz_font_overlay')
            or not any(all(entry.get(key) == value for key, value in binding.items())
                       for entry in task.get('offline_processing', []))):
        raise ValueError('E_MZ_FONT_OVERLAY_NOT_BOUND')
    by_path = {Path(item['path']): item['sha256'] for item in task['bound_local_assets']}
    systems = [path for path in by_path if path.name == 'System.json' and path.parent.name == 'data']
    if len(systems) != 1:
        raise ValueError('E_MZ_FONT_REGISTRY_UNVERIFIED')
    system = systems[0]
    base = system.parent.parent

    def read_bound(path: Path) -> bytes:
        expected = by_path.get(path)
        if not expected or path.resolve() != path:
            raise ValueError('E_MZ_FONT_SOURCE_NOT_BOUND')
        data = path.read_bytes()
        if _digest(data) != expected:
            raise ValueError('E_MZ_FONT_SOURCE_CHANGED')
        return data

    original = read_bound(system)
    objects = read_bound(base / 'js/rmmz_objects.js').decode('utf-8-sig')
    overlay, advanced, before, after = _overlay_system(original, objects)
    originals = []
    for role in ('mainFontFilename', 'numberFontFilename'):
        filename = advanced.get(role)
        if not isinstance(filename, str) or not filename or '/' in filename or '\\' in filename or Path(filename).name != filename:
            raise ValueError('E_MZ_FONT_SLOT_UNVERIFIED')
        path = base / 'fonts' / filename
        read_bound(path)
        originals.append(path)
    source = Path(task['windows_mz_font_overlay']['result_path'])
    if _require_pack_input_binding(work, source) != task['windows_mz_font_overlay']['result_sha256']:
        raise ValueError('E_MZ_FONT_RESULT_CHANGED')
    rows = read_translation_results(source)
    wanted = _text_codepoints(row.text for row in rows)
    if not wanted:
        raise ValueError('E_MZ_FONT_FINAL_TEXT_REQUIRED')
    installed = Path(os.environ['WINDIR']).resolve() / 'Fonts' / 'malgun.ttf'
    fallback = _supported(_cmap(installed), wanted)
    main = _supported(_cmap(originals[0]), wanted)
    number = _supported(_cmap(originals[1]), wanted)
    main_supported = len(main | fallback)
    number_supported = len(number | main | fallback)
    if main_supported != len(wanted) or number_supported != len(wanted):
        raise ValueError('E_MZ_FONT_GLYPH_COVERAGE_INCOMPLETE')
    proof_path = _proof_path(work / task['output_artifact'])
    localized = proof_path.with_suffix('.System.json')
    if any(path.resolve() != path or not path.is_relative_to(work) or path.exists() for path in (proof_path, localized)):
        raise ValueError('E_MZ_FONT_OUTPUT_NOT_NEW')
    root_index, root = next((i, Path(value)) for i, value in enumerate(task['source_roots']) if system.is_relative_to(value))
    proof = {
        'schema': 'parr0t.windows-mz-font-overlay.v1', 'task_id': task['task_id'],
        'system_binding': {'root_index': root_index, 'relative_path': system.relative_to(root).as_posix(),
                           'sha256': _digest(original)},
        'json_pointer': '/advanced/fallbackFonts', 'before': before, 'after': after,
        'existing_font_files_preserved': True, 'bundled_font_files': 0,
        'system_font_family': _FAMILY,
        'final_text_glyphs': {'unique_codepoints': len(wanted), 'main_supported': main_supported,
                              'number_supported': number_supported},
        'layout_validation': 'static_font_stack_only_real_runtime_not_executed',
        'overlay': localized.relative_to(work).as_posix(), 'overlay_sha256': _digest(overlay),
    }
    if synthetic_layout:
        proof['synthetic_layout'] = _synthetic_layout(rows, advanced)
        proof['layout_validation'] = 'windows_typography_fixture_canvas_only_runtime_not_executed'
    if verify_locale_merge:
        proof['locale_merge'] = _verify_locale_merge(work, task, rows, system, overlay, before, after, read_bound)
    _atomic_bytes(localized, overlay)
    _atomic_json(proof_path, proof)
    return {'schema': proof['schema'], 'status': 'staged', 'proof': proof_path.relative_to(work).as_posix(),
            'final_text_glyphs': proof['final_text_glyphs'], 'layout_validation': proof['layout_validation'],
            **{key: proof[key] for key in ('synthetic_layout', 'locale_merge') if key in proof}}


def _font_overlay_status(work: Path, task: dict, artifact: Path, artifact_paths: list[str]) -> dict:
    proof_path = _proof_path(artifact)
    if proof_path.relative_to(work).as_posix() not in artifact_paths:
        return {'status': 'pending'}
    if proof_path.resolve() != proof_path:
        raise ValueError('E_MZ_FONT_OVERLAY_INVALID')
    proof = json.loads(proof_path.read_bytes())
    overlay = proof_path.with_suffix('.System.json')
    glyphs = proof.get('final_text_glyphs', {})
    count = glyphs.get('unique_codepoints')
    binding = proof.get('system_binding', {})
    roots = task['source_roots']
    index = binding.get('root_index')
    if (type(index) is not int or not 0 <= index < len(roots)
            or not isinstance(binding.get('relative_path'), str)):
        raise ValueError('E_MZ_FONT_OVERLAY_INVALID')
    system = Path(roots[index]) / binding['relative_path']
    if (proof.get('schema') != 'parr0t.windows-mz-font-overlay.v1' or proof.get('task_id') != task['task_id']
            or proof.get('json_pointer') != '/advanced/fallbackFonts' or proof.get('system_font_family') != _FAMILY
            or not any(entry['path'] == str(system) and entry['sha256'] == binding.get('sha256')
                       for entry in task['bound_local_assets'])
            or proof.get('existing_font_files_preserved') is not True or proof.get('bundled_font_files') != 0
            or type(count) is not int or count <= 0 or glyphs != {
                'unique_codepoints': count, 'main_supported': count, 'number_supported': count,
            }
            or proof.get('overlay') != overlay.relative_to(work).as_posix()
            or overlay.resolve() != overlay or _digest(overlay.read_bytes()) != proof.get('overlay_sha256')):
        raise ValueError('E_MZ_FONT_OVERLAY_INVALID')
    layout = proof.get('synthetic_layout')
    if layout is not None and (
        not isinstance(layout, dict) or set(layout) != _LAYOUT_KEYS
        or any(type(n) is not int or n < 0 for n in layout.values())
        or not 4 <= layout['font_px'] <= 160 or not 64 <= layout['ui_canvas_px'] <= 8192
        or layout['measured_records'] + layout['dynamic_records'] != layout['total_records']
        or layout['overflow_at_canvas_width'] > layout['measured_records']
        or layout['changed_line_break_counts'] > layout['total_records']
    ):
        raise ValueError('E_MZ_FONT_OVERLAY_INVALID')
    merge = proof.get('locale_merge')
    if merge is not None and (
        not isinstance(merge, dict) or set(merge) != {
            'catalog_files', 'text_values', 'shared_system_file', 'exact_byte_restoration',
        }
        or type(merge['catalog_files']) is not int or merge['catalog_files'] <= 0
        or type(merge['text_values']) is not int or merge['text_values'] <= 0
        or type(merge['shared_system_file']) is not bool or merge['exact_byte_restoration'] is not True
        or (layout is not None and layout['total_records'] != merge['text_values'])
    ):
        raise ValueError('E_MZ_FONT_OVERLAY_INVALID')
    return {'status': 'staged', 'family': _FAMILY, 'bundled_font_files': 0, 'final_text_glyphs': glyphs,
            'layout_validation': ('windows_typography_fixture_canvas_only_runtime_not_executed' if layout is not None
                                  else 'static_font_stack_only_real_runtime_not_executed'),
            'proof': proof_path.relative_to(work).as_posix(),
            **{key: proof[key] for key in ('synthetic_layout', 'locale_merge') if key in proof}}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--core-src', type=Path, required=True)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--relay', type=Path, required=True)
    parser.add_argument('--synthetic-layout', action='store_true')
    parser.add_argument('--verify-locale-merge', action='store_true')
    args = parser.parse_args()
    core_src = args.core_src.resolve(strict=True)
    if not (core_src / 'game_l10n/sdk_operations.py').is_file():
        raise SystemExit('E_CURRENT_CORE_REQUIRED')
    sys.path.insert(0, str(core_src))
    import game_l10n
    if Path(game_l10n.__file__).resolve().parent != core_src / 'game_l10n':
        raise SystemExit('E_CURRENT_CORE_REQUIRED')
    work = args.workspace.resolve()
    try:
        print(json.dumps(_probe(work, work / args.relay, synthetic_layout=args.synthetic_layout,
                                verify_locale_merge=args.verify_locale_merge)))
    except ValueError as exc:
        code = str(exc)
        raise SystemExit(code if re.fullmatch(r'E_MZ_FONT_[A-Z_]+', code) else 'E_MZ_FONT_OVERLAY_INVALID') from None
    except (OSError, KeyError, StopIteration):
        raise SystemExit('E_MZ_FONT_OVERLAY_INVALID') from None


if __name__ == '__main__':
    main()
