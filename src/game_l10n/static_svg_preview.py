"""Build worker-private contact sheets for inert, exact-bound SVG assets."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import xml.etree.ElementTree as ET

_NS = 'http://www.w3.org/2000/svg'
_MAX_BYTES = 512 * 1024
_TAGS = frozenset(('svg g path rect circle ellipse line polyline polygon text tspan title desc '
                   'defs linearGradient radialGradient stop clipPath use symbol style').split())
_ATTRS = frozenset(('x y x1 y1 x2 y2 width height viewBox preserveAspectRatio d points cx cy r rx ry transform '
                    'fill fill-rule fill-opacity stroke stroke-width stroke-linecap stroke-linejoin stroke-miterlimit '
                    'stroke-dasharray stroke-dashoffset stroke-opacity opacity color vector-effect shape-rendering '
                    'font-family font-size font-weight font-style letter-spacing text-anchor dominant-baseline dx dy '
                    'gradientUnits gradientTransform spreadMethod fx fy fr offset stop-color stop-opacity '
                    'display visibility version baseProfile role aria-hidden focusable clipPathUnits clip-path clip-rule '
                    'paint-order color-interpolation color-rendering text-rendering').split()) | {
                        '{http://www.w3.org/XML/1998/namespace}space', '{http://www.w3.org/XML/1998/namespace}lang',
                    }
_UNSAFE = re.compile(r'url\s*\(|var\s*\(|@import|javascript\s*:|[\\{}]', re.I)
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z_0-9.-]*\Z')
_PAINT_REF = re.compile(r'url\(#([A-Za-z_][A-Za-z_0-9.-]*)\)\Z')
_STYLE_PROPERTIES = frozenset(('fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap '
                               'stroke-linejoin stroke-miterlimit stroke-dasharray stroke-dashoffset opacity color '
                               'font-family font-size font-weight font-style letter-spacing text-anchor '
                               'dominant-baseline stop-color stop-opacity display visibility clip-path clip-rule '
                               'paint-order color-interpolation color-rendering text-rendering').split())
_NUMBER = re.compile(r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:px)?\Z')
_HREFS = {'href', '{http://www.w3.org/1999/xlink}href'}
_USE_TARGETS = {'g', 'path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon', 'symbol'}
_CLASS_SELECTOR = r'\.[A-Za-z_][A-Za-z_0-9-]*'
_STYLE_RULE = re.compile(rf'\s*({_CLASS_SELECTOR}(?:\s*,\s*{_CLASS_SELECTOR})*)\s*\{{([^{{}}]*)\}}')


class _UnsupportedSvg(ValueError):
    def __init__(self, kind: str) -> None:
        super().__init__('unsupported_svg')
        self.kind = kind


UNSUPPORTED_KINDS = frozenset({'size_or_format', 'malformed', 'viewport', 'declaration', 'compound_shape',
                               'embedded_image', 'reference', 'style', 'element', 'attribute', 'identity'})


def _safe_paint(key: str, value: str, definitions: dict[str, str], prefix: str = '') -> str:
    if ref := _PAINT_REF.fullmatch(value):
        target = definitions.get(ref[1])
        if ((key in {'fill', 'stroke'} and target in {'linearGradient', 'radialGradient'})
                or (key == 'clip-path' and target == 'clipPath')):
            return f'url(#{prefix}{ref[1]})'
        raise _UnsupportedSvg('reference')
    if _UNSAFE.search(value):
        raise _UnsupportedSvg('reference')
    return value


def _safe_style(value: str, definitions: dict[str, str], prefix: str = '') -> str:
    result = []
    for declaration in value.split(';'):
        if not declaration.strip():
            continue
        prop, separator, argument = declaration.strip().partition(':')
        prop = prop.strip()
        if not separator or prop not in _STYLE_PROPERTIES or not argument.strip():
            raise _UnsupportedSvg('style')
        result.append(f'{prop}:{_safe_paint(prop, argument.strip(), definitions, prefix)}')
    return ';'.join(result)


def _safe_stylesheet(value: str, ids: dict[str, str], prefix: str = '') -> tuple[str, set[str]]:
    emitted = []
    declared = set()
    end = 0
    while end < len(value):
        rule = _STYLE_RULE.match(value, end)
        if not rule and not value[end:].strip():
            break
        if not rule or re.search(r'(?:^|;)\s*clip-path\s*:', rule[2]):
            raise _UnsupportedSvg('style')
        names = [item.strip()[1:] for item in rule[1].split(',')]
        declared.update(names)
        selectors = ','.join(f'.{prefix}{name}' for name in names)
        emitted.append(f'{selectors}{{{_safe_style(rule[2], ids, prefix)}}}')
        end = rule.end()
    return ''.join(emitted), declared


def _static_svg(body: bytes) -> ET.Element:
    if len(body) > _MAX_BYTES:
        raise _UnsupportedSvg('size_or_format')
    text = body.decode('utf-8-sig')
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)|<\?(?!xml\s)', text, re.I):
        raise _UnsupportedSvg('declaration')
    svg = ET.fromstring(text)
    nodes = list(svg.iter())
    if len(nodes) > 4000:
        raise _UnsupportedSvg('size_or_format')
    ids: dict[str, str] = {}
    targets: dict[str, ET.Element] = {}
    for node in nodes:
        tag = node.tag.removeprefix('{' + _NS + '}')
        if tag not in _TAGS:
            kind = {'clipPath': 'compound_shape', 'mask': 'compound_shape', 'pattern': 'compound_shape',
                    'symbol': 'compound_shape', 'filter': 'compound_shape', 'style': 'style',
                    'use': 'reference', 'image': 'embedded_image'}.get(tag, 'element')
            raise _UnsupportedSvg(kind)
        if 'id' in node.attrib:
            name = node.attrib['id']
            if not _IDENTIFIER.fullmatch(name) or name in ids:
                raise _UnsupportedSvg('identity')
            ids[name] = tag
            targets[name] = node
        node.tag = tag
    for clip in (node for node in nodes if node.tag == 'clipPath'):
        if any('clip-path' in node.attrib or 'clip-path' in node.get('style', '')
               or node.tag in {'svg', 'text', 'tspan', 'filter', 'mask', 'use'} for node in clip.iter()):
            raise _UnsupportedSvg('compound_shape')
    expanded = 0
    for use in (node for node in nodes if node.tag == 'use'):
        hrefs = [value for key, value in use.attrib.items() if key in _HREFS]
        if len(hrefs) != 1 or not hrefs[0].startswith('#'):
            raise _UnsupportedSvg('reference')
        target = targets.get(hrefs[0][1:])
        if target is None or target.tag not in _USE_TARGETS:
            raise _UnsupportedSvg('reference')
        subtree = list(target.iter())
        expanded += len(subtree)
        if expanded > 8192 or any(child.tag == 'use' for child in subtree):
            raise _UnsupportedSvg('reference')
        for key in use.attrib.keys() & _HREFS:
            del use.attrib[key]
        use.set('href', hrefs[0])
    declared_classes: set[str] = set()
    for style in (node for node in nodes if node.tag == 'style'):
        if len(style) or style.get('type', 'text/css') != 'text/css':
            raise _UnsupportedSvg('style')
        _, declared = _safe_stylesheet(style.text or '', ids)
        declared_classes.update(declared)
    for node in nodes:
        for key, value in node.attrib.items():
            if key in _ATTRS:
                _safe_paint(key, value, ids)
            elif key == 'style':
                _safe_style(value, ids)
            elif key == 'class':
                if not value.split() or not set(value.split()).issubset(declared_classes):
                    raise _UnsupportedSvg('style')
            elif key == 'type' and node.tag == 'style':
                continue
            elif key == 'href' and node.tag == 'use':
                continue
            elif key != 'id':
                raise _UnsupportedSvg('reference' if key in _HREFS else 'attribute')
    if svg.tag != 'svg':
        raise _UnsupportedSvg('malformed')
    if 'viewBox' not in svg.attrib:
        width, height = svg.get('width', ''), svg.get('height', '')
        if not (_NUMBER.fullmatch(width) and _NUMBER.fullmatch(height)):
            raise _UnsupportedSvg('viewport')
        w, h = float(width.removesuffix('px')), float(height.removesuffix('px'))
        if not 0 < min(w, h) <= max(w, h) <= 100000:
            raise _UnsupportedSvg('viewport')
        svg.set('viewBox', f'0 0 {w} {h}')
    return svg


def _sheet(items: list[tuple[int, ET.Element]]) -> bytes:
    root = ET.Element('svg', {'xmlns': _NS, 'width': '960', 'height': str(((len(items) + 2) // 3) * 230)})
    for i, (ordinal, widget) in enumerate(items):
        x, y = (i % 3) * 320, (i // 3) * 230
        ET.SubElement(root, 'rect', x=str(x + 4), y=str(y + 4), width='312', height='220', fill='#e7e7e7')
        ET.SubElement(root, 'text', x=str(x + 10), y=str(y + 21), fill='#111', attrib={'font-size': '15'}).text = str(ordinal)
        prefix = f'candidate{ordinal}-'
        ids = {node.attrib['id']: node.tag for node in widget.iter() if 'id' in node.attrib}
        for node in widget.iter():
            if node.tag == 'style':
                node.text, _ = _safe_stylesheet(node.text or '', ids, prefix)
            for key, value in node.attrib.items():
                if key == 'id':
                    node.set(key, prefix + value)
                elif key == 'class':
                    node.set(key, ' '.join(prefix + name for name in value.split()))
                elif key == 'style':
                    node.set(key, _safe_style(value, ids, prefix))
                elif key in {'fill', 'stroke', 'clip-path'}:
                    node.set(key, _safe_paint(key, value, ids, prefix))
                elif key == 'href' and node.tag == 'use':
                    node.set(key, '#' + prefix + value[1:])
        widget.attrib.update({'x': str(x + 12), 'y': str(y + 28), 'width': '296', 'height': '184'})
        root.append(widget)
    return ET.tostring(root, encoding='utf-8')


def _stage(work: Path, relay_path: Path) -> dict:
    from game_l10n.data_plane_task import _load_bound_data_plane_relay, _selected_image_candidates

    relay, task = _load_bound_data_plane_relay(work, relay_path)
    script = Path(__file__).resolve()
    if (relay['worker_role'] != 'image_ui_inventory' or not task.get('image_candidate_ordinals')
            or not any(row['argv'] == [str(script), *sys.argv[1:]]
                       and row['sha256'] == hashlib.sha256(script.read_bytes()).hexdigest()
                       for row in task.get('offline_processing', []))):
        raise ValueError('E_STATIC_SVG_PREVIEW_NOT_BOUND')
    selected = _selected_image_candidates(task)
    if not 1 <= len(selected) <= 32:
        raise ValueError('E_STATIC_SVG_PREVIEW_NOT_BOUND')
    output = work / '.game-l10n/data-plane/static-svg-preview' / task['task_id']
    if output.resolve() != output or output.exists():
        raise ValueError('E_STATIC_SVG_PREVIEW_OUTPUT_NOT_NEW')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        stage = Path(temporary) / 'sheets'
        stage.mkdir()
        rows, candidates = [], []
        for ordinal, asset in selected.items():
            path = Path(asset['path'])
            status = 'unsupported_svg'
            reason = 'size_or_format'
            if path.suffix.casefold() == '.svg' and path.resolve() == path and path.stat().st_size <= _MAX_BYTES:
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != asset['sha256']:
                    status = 'source_changed'
                else:
                    try:
                        widget = _static_svg(raw)
                    except _UnsupportedSvg as exc:
                        reason = exc.kind
                    except (UnicodeError, ValueError, ET.ParseError):
                        reason = 'malformed'
                    else:
                        status = 'previewed'
                        candidates.append((ordinal, widget))
            row = {'ordinal': ordinal, 'status': status}
            if status == 'unsupported_svg':
                row['reason'] = reason
            rows.append(row)
        sheets = []
        for start in range(0, len(candidates), 6):
            group = candidates[start:start + 6]
            name = f'sheet-{start // 6 + 1:03d}.svg'
            (stage / name).write_bytes(_sheet(group))
            sheets.append({'file': name, 'ordinals': [ordinal for ordinal, _ in group]})
        (stage / 'index.json').write_text(json.dumps({'sheets': sheets, 'assets': rows}), encoding='utf-8')
        stage.rename(output)
    return {'preview_dir': output.relative_to(work).as_posix(), 'sheets': len(sheets),
            'counts': dict(Counter(row['status'] for row in rows))}


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--relay', type=Path, required=True)
    args = parser.parse_args()
    work = args.workspace.resolve()
    print(json.dumps(_stage(work, work / args.relay)))


if __name__ == '__main__':
    main()
