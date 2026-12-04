"""Render only verified text rectangles into a private, unreviewed RGBA PNG draft."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import zlib
from pathlib import Path

_MASK_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName PresentationCore, WindowsBase
$inputs = (ConvertFrom-Json ([Console]::In.ReadToEnd())).rows
$results = [Collections.Generic.List[string]]::new()
$family = [Windows.Media.FontFamily]::new('Malgun Gothic')
$font = [Windows.Media.Typeface]::new($family, [Windows.FontStyles]::Normal,
  [Windows.FontWeights]::Normal, [Windows.FontStretches]::Normal)
$culture = [Globalization.CultureInfo]::GetCultureInfo('ko-KR')
foreach($row in $inputs) {
  $w = [int]$row.width; $h = [int]$row.height
  $size = [int]$row.font_px
  $foreground = [Windows.Media.Brushes]::White
  $fitted = $false
  while($size -ge [int]$row.minimum_font_px) {
    $text = [Windows.Media.FormattedText]::new([string]$row.text, $culture,
      [Windows.FlowDirection]::LeftToRight, $font, $size, $foreground, 1.0)
    $ink = $text.BuildGeometry([Windows.Point]::new(0,0)).Bounds
    if(!$ink.IsEmpty -and $ink.Width -le $w - 2 -and $ink.Height -le $h - 2) { $fitted = $true; break }
    $size--
  }
  if(!$fitted) { $results.Add(''); continue }
  $visual = [Windows.Media.DrawingVisual]::new()
  $context = $visual.RenderOpen()
  try {
    $left = if($row.align -eq 'center'){ ($w - $ink.Width) / 2 }else{ 1 }
    $context.DrawText($text, [Windows.Point]::new($left - $ink.Left, ($h - $ink.Height) / 2 - $ink.Top))
  } finally { $context.Close() }
  $bitmap = [Windows.Media.Imaging.RenderTargetBitmap]::new($w,$h,96,96,[Windows.Media.PixelFormats]::Pbgra32)
  $bitmap.Render($visual)
  $pixels = [byte[]]::new($w*$h*4)
  $bitmap.CopyPixels($pixels,$w*4,0)
  $results.Add([Convert]::ToBase64String($pixels))
}
ConvertTo-Json -InputObject @($results.ToArray()) -Compress
'''


class _FitFailure(ValueError):
    def __init__(self, regions: list[int]) -> None:
        super().__init__('E_PNG_DRAFT_TEXT_FIT_FAILED')
        self.regions = regions
        self.asset = 0


def _masks(rows: list[dict]) -> list[bytes]:
    env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'USERPROFILE', 'PATH') if key in os.environ}
    powershell = Path(env['SYSTEMROOT']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run(
        [str(powershell), '-NoProfile', '-NonInteractive', '-STA', '-EncodedCommand',
         base64.b64encode(_MASK_SCRIPT.encode('utf-16le')).decode('ascii')],
        input=json.dumps({'rows': rows}, ensure_ascii=True).encode('ascii'), env=env, capture_output=True, check=False,
    )
    if result.returncode:
        raise ValueError('E_PNG_DRAFT_RENDER_PROCESS_FAILED')
    output = json.loads(result.stdout)
    if not isinstance(output, list) or len(output) != len(rows):
        raise ValueError('E_PNG_DRAFT_RENDER_INVALID')
    failed = [i for i, data in enumerate(output, 1) if data == '']
    if failed:
        raise _FitFailure(failed)
    masks = [base64.b64decode(data, validate=True)[3::4] for data in output]
    if any(len(mask) != row['width'] * row['height'] or not any(mask) for row, mask in zip(rows, masks, strict=True)):
        raise ValueError('E_PNG_DRAFT_RENDER_INVALID')
    return masks


class _BackgroundFailure(ValueError):
    def __init__(self) -> None:
        super().__init__('E_PNG_DRAFT_BACKGROUND_UNVERIFIED')
        self.asset = 0
        self.regions: list[int] = []


def _blend(background: bytes, foreground: list[int], alpha: int) -> bytes:
    if alpha == 0:
        return background
    if background[3] == 255:
        return bytes((*((foreground[i] * alpha + background[i] * (255 - alpha) + 127) // 255
                        for i in range(3)), 255))
    fore_weight = alpha * 255
    back_weight = background[3] * (255 - alpha)
    total = fore_weight + back_weight
    return bytes((*((foreground[i] * fore_weight + background[i] * back_weight + total // 2) // total
                    for i in range(3)), (total + 127) // 255))


def _matches_ink(pixel: bytes, background: bytes, ink: list[int]) -> bool:
    if pixel == background or pixel[3] == background[3] == 0:
        return True
    if pixel[3] < background[3]:
        return False
    if background[3] == 255:
        channel = max(range(3), key=lambda i: abs(ink[i] - background[i]))
        delta = ink[channel] - background[channel]
        alpha = round((pixel[channel] - background[channel]) * 255 / delta) if delta else 0
    else:
        base = [value * background[3] for value in (*background[:3], 255)]
        current = [value * pixel[3] for value in (*pixel[:3], 255)]
        toward = [value * 255 - base[i] for i, value in enumerate((*ink, 255))]
        channel = max(range(4), key=lambda i: abs(toward[i]))
        alpha = round(255 * (current[channel] - base[channel]) / toward[channel])
    if not -2 <= alpha <= 257:
        return False
    base_alpha = min(255, max(0, alpha))
    expected = _blend(background, ink, base_alpha)
    return abs(pixel[3] - expected[3]) <= 1 and all(
        abs(pixel[i] - expected[i]) <= 2 if pixel[3] == 255 else
        abs(pixel[i] * pixel[3] - expected[i] * expected[3]) <= 600 for i in range(3)
    )


def _matches_outline(pixel: bytes, background: bytes, ink: list[int], outline: tuple[int, int, int]) -> bool:
    if _matches_ink(pixel, background, ink):
        return True
    if pixel[3] < background[3]:
        return False
    base = (*[c * background[3] / 255 for c in background[:3]], background[3])
    shown = (*[c * pixel[3] / 255 for c in pixel[:3]], pixel[3])
    relative = tuple(value - base[i] for i, value in enumerate(shown))
    main = tuple(value - base[i] for i, value in enumerate((*ink, 255)))
    edge = tuple(value - base[i] for i, value in enumerate((*outline, 255)))
    aa = sum(x * x for x in main)
    bb = sum(y * y for y in edge)
    ab = sum(x * y for x, y in zip(main, edge, strict=True))
    ar = sum(x * z for x, z in zip(main, relative, strict=True))
    br = sum(y * z for y, z in zip(edge, relative, strict=True))
    determinant = aa * bb - ab * ab
    if determinant < 1:
        return False
    u, v = (bb * ar - ab * br) / determinant, (aa * br - ab * ar) / determinant
    if min(u, v) < -1 / 255 or u + v > 1 + 1 / 255:
        return False
    u, v = max(0.0, u), max(0.0, v)
    if u + v > 1:
        u, v = u / (u + v), v / (u + v)
    return all(abs(z - u * x - v * y) <= (1 if i == 3 else 2)
               for i, (z, x, y) in enumerate(zip(relative, main, edge, strict=True)))


def _paint(pixels: bytearray, stride: int, bbox: list[int], mask: bytes,
           foreground: list[int], mode: str, *, check_outline: bool = False, matte_draft: bool = False) -> None:
    x, y, width, height = bbox
    def at(row: int, col: int) -> int:
        return (y + row) * stride + 1 + (x + col) * 4

    def sample(row: int, col: int) -> bytes:
        start = at(row, col)
        return bytes(pixels[start:start + 4])

    corners = [sample(0, 0), sample(0, width - 1), sample(height - 1, 0), sample(height - 1, width - 1)]
    if mode == 'transparent' and not any(color[3] for color in corners):
        # The manually bound transparent lettering may use multiple inks, such as an outline.
        # This path is a draft only; independent review must check the full rectangle.
        background_rows = [b'\0\0\0\0'] * height
        background_columns = None
    else:
        background_rows = [sample(row, 0) for row in range(height)]
        background_columns = [sample(0, col) for col in range(width)]
        if all(sample(row, width - 1) == color for row, color in enumerate(background_rows)):
            background_columns = None
        elif not all(sample(height - 1, col) == color for col, color in enumerate(background_columns)):
            raise _BackgroundFailure()
        def samples():
            for row in range(height):
                for col in range(width):
                    yield sample(row, col), background_rows[row] if background_columns is None else background_columns[col]

        if not all(_matches_ink(pixel, bg, foreground) for pixel, bg in samples()):
            if not check_outline or not any(
                any(pixel == bytes((*ink, 255)) and pixel != bg for pixel, bg in samples())
                and all(_matches_outline(pixel, bg, foreground, ink) for pixel, bg in samples())
                for ink in ((0, 0, 0), (255, 255, 255)) if tuple(foreground) != ink
            ):
                if not matte_draft or sum(pixel == bg for pixel, bg in samples()) * 2 < width * height:
                    raise _BackgroundFailure()
    palettes: dict[bytes, list[bytes]] = {}
    for color in set(background_columns if background_columns is not None else background_rows):
        palettes[color] = [_blend(color, foreground, alpha) for alpha in range(256)]
    for row in range(height):
        start = at(row, 0)
        indices = mask[row * width:(row + 1) * width]
        if background_columns is None:
            palette = palettes[background_rows[row]]
            line = b''.join(palette[alpha] for alpha in indices)
        else:
            line = b''.join(palettes[color][alpha] for color, alpha in zip(background_columns, indices, strict=True))
        pixels[start:start + width * 4] = line


def _background_profile(pixels: bytearray, dims: tuple[int, int], bbox: list[int]) -> dict:
    x, y, width, height = bbox
    stride = dims[0] * 4 + 1

    def sample(row: int, col: int) -> bytes:
        start = (y + row) * stride + (x + col) * 4 + 1
        return bytes(pixels[start:start + 4])

    top = [sample(0, col) for col in range(width)]
    bottom = [sample(height - 1, col) for col in range(width)]
    left = [sample(row, 0) for row in range(height)]
    right = [sample(row, width - 1) for row in range(height)]
    alpha = {pixels[(y + row) * stride + (x + col) * 4 + 4]
             for row in range(height) for col in range(width)}
    return {'alpha': 'opaque' if alpha == {255} else 'transparent' if alpha == {0} else 'mixed',
            'flat_border': len(set(top + bottom + left + right)) == 1,
            'horizontal_edges_match': top == bottom, 'vertical_edges_match': left == right}


def _paint_reference(
    pixels: bytearray, original: bytes, dims: tuple[int, int],
    bbox: list[int], reference: list[int], mask: bytes, foreground: list[int], ink: list[int],
) -> None:
    x, y, width, height = bbox
    ix, iy = reference
    stride = dims[0] * 4 + 1
    if not (0 <= ix <= dims[0] - width and 0 <= iy <= dims[1] - height):
        raise _BackgroundFailure()
    offsets = [(y + row) * stride + x * 4 + 1 for row in range(height)]
    backdrop = [original[(iy + row) * stride + ix * 4 + 1:(iy + row) * stride + (ix + width) * 4 + 1]
                for row in range(height)]
    witnessed = 0
    for row, (start, source) in enumerate(zip(offsets, backdrop, strict=True)):
        for col in range(width):
            i = col * 4
            bg = source[i:i + 4]
            sample = original[start + i:start + i + 4]
            if bg[3] != 255 or sample[3] != 255:
                raise _BackgroundFailure()
            if sample == bg:
                witnessed += 1
            elif row in {0, height - 1} or col in {0, width - 1} or not _matches_ink(sample, bg, ink):
                raise _BackgroundFailure()
    if witnessed * 2 < width * height or witnessed == width * height:
        raise _BackgroundFailure()
    for row, (start, source) in enumerate(zip(offsets, backdrop, strict=True)):
        alpha = mask[row * width:(row + 1) * width]
        pixels[start:start + width * 4] = b''.join(
            _blend(source[col * 4:col * 4 + 4], foreground, value) for col, value in enumerate(alpha)
        )


def _background_references(work: Path, task: dict, binding: dict) -> tuple[dict[tuple[int, int], dict], str]:
    if 'background_evidence' not in binding:
        return {}, ''
    path = work / binding['background_evidence']
    if not path.is_relative_to(work) or path.resolve() != path or not path.is_file():
        raise ValueError('E_PNG_DRAFT_BACKGROUND_EVIDENCE_REQUIRED')
    body = path.read_bytes()
    report = json.loads(body)
    exact = binding['background_failure']
    if (not isinstance(report, dict) or set(report) != {'schema', 'task_id', 'regions'}
            or report['schema'] != 'parr0t.png-draft-background-reference.v1'
            or report['task_id'] != task['task_id'] or not isinstance(report['regions'], list)):
        raise ValueError('E_PNG_DRAFT_BACKGROUND_EVIDENCE_INVALID')
    references = {}
    expected = {(exact['asset_ordinal'], n) for n in exact['region_ordinals']}
    for row in report['regions']:
        if (not isinstance(row, dict) or set(row) != {'asset_ordinal', 'region_ordinal', 'reference_xy', 'source_ink'}
                or any(type(row[key]) is not int for key in ('asset_ordinal', 'region_ordinal'))
                or not isinstance(row['reference_xy'], list) or len(row['reference_xy']) != 2
                or any(type(n) is not int for n in row['reference_xy'])
                or not isinstance(row['source_ink'], list) or len(row['source_ink']) != 3
                or any(type(n) is not int or not 0 <= n <= 255 for n in row['source_ink'])):
            raise ValueError('E_PNG_DRAFT_BACKGROUND_EVIDENCE_INVALID')
        key = (row['asset_ordinal'], row['region_ordinal'])
        if key not in expected or key in references:
            raise ValueError('E_PNG_DRAFT_BACKGROUND_EVIDENCE_INVALID')
        references[key] = row
    if references.keys() != expected:
        raise ValueError('E_PNG_DRAFT_BACKGROUND_EVIDENCE_REQUIRED')
    return references, _digest(body)


def _encode(original: bytes, pixels: bytearray, width: int, height: int) -> bytes:
    pixels[::width * 4 + 1] = bytes(height)
    payload = zlib.compress(pixels)
    output = bytearray(original[:8])
    offset, wrote = 8, False
    while offset + 12 <= len(original):
        length, kind = struct.unpack_from('>I4s', original, offset)
        end = offset + 12 + length
        if kind in {b'acTL', b'fcTL', b'fdAT'}:
            raise ValueError('E_PNG_DRAFT_ANIMATION_UNSUPPORTED')
        if kind == b'IDAT':
            if not wrote:
                output.extend(struct.pack('>I4s', len(payload), kind) + payload)
                output.extend(struct.pack('>I', zlib.crc32(payload, zlib.crc32(kind))))
                wrote = True
        else:
            output.extend(original[offset:end])
        offset = end
    return bytes(output)


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _stage(work: Path, relay_path: Path, *, webp_staging: bool = False, diagnose: bool = False) -> dict:
    from game_l10n.data_plane_task import _atomic_bytes, _atomic_json, _load_bound_data_plane_relay
    from game_l10n.image_localization import _validate_inventory
    from game_l10n.image_region_pixels import _bound_png, _decode_png, verify_rgba_png_preservation
    from game_l10n.models import Segment
    from game_l10n.review_selection import target_language_review_reasons
    from game_l10n.validators import validate_integrity

    relay, task = _load_bound_data_plane_relay(work, relay_path)
    script = Path(__file__).resolve()
    argv = [str(script), *sys.argv[1:]]
    module_digest = _digest(script.read_bytes())
    if (os.name != 'nt' or relay['worker_role'] != 'image_localizer' or not task.get('image_draft_scope')
            or not any(item['argv'] == argv and item['sha256'] == module_digest
                       for item in task.get('offline_processing', []))):
        raise ValueError('E_PNG_DRAFT_NOT_BOUND')
    if webp_staging and not task.get('webp_revision'):
        raise ValueError('E_PNG_DRAFT_NOT_BOUND')
    binding = task['windows_png_text_draft']
    prior = binding.get('prior_plan')
    plan_path = work / (prior['path'] if prior else binding['plan'])
    inventory_path = work / task['input_image_inventory']
    if plan_path.resolve() != plan_path or inventory_path.resolve() != inventory_path:
        raise ValueError('E_PNG_DRAFT_NOT_BOUND')
    plan_bytes = plan_path.read_bytes()
    plan = json.loads(plan_bytes)
    plan_digest = _digest(plan_bytes)
    inventory_digest = _digest(inventory_path.read_bytes())
    if (not isinstance(plan, dict) or set(plan) != {'schema', 'task_id', 'assets'}
            or plan['schema'] != 'parr0t.windows-png-text-draft.v1'
            or plan['task_id'] != (prior['task_id'] if prior else task['task_id'])
            or (prior and plan_digest != prior['sha256'])
            or inventory_digest != task['input_image_inventory_sha256']):
        raise ValueError('E_PNG_DRAFT_PLAN_INVALID')
    _, inventory, _, sources = _validate_inventory(work, inventory_path, [Path(root) for root in task['source_roots']])
    if diagnose:
        failure = binding['background_failure']
        asset_no = failure['asset_ordinal']
        asset = inventory['assets'][asset_no - 1]
        if asset['format'].casefold() != 'png':
            raise ValueError('E_PNG_DRAFT_NOT_BOUND')
        original = sources.roots[asset['source_root_index']] / asset['relative_path']
        dims = (asset['width'], asset['height'])
        pixels = _decode_png(_bound_png(original, asset['source_sha256']), dims)
        profiles = [{'ordinal': n, **_background_profile(pixels, dims, asset['text_regions'][n - 1]['bbox'])}
                    for n in failure['region_ordinals']]
        report = work / binding['background_profile']
        if report.resolve() != report or not report.is_relative_to(work) or report.exists():
            raise ValueError('E_PNG_DRAFT_OUTPUT_NOT_NEW')
        _atomic_json(report, {'task_id': task['task_id'], 'asset_ordinal': asset_no, 'profiles': profiles})
        return {'status': 'background_diagnosed', 'regions': len(profiles)}
    target_language = task['language_binding']['target_language']
    output_root = work / task['output_image_root']
    result_path = work / task['output_artifact']
    if any(path.resolve() != path or not path.is_relative_to(work) or path.exists() for path in (output_root, result_path)):
        raise ValueError('E_PNG_DRAFT_OUTPUT_NOT_NEW')
    references, reference_digest = _background_references(work, task, binding)
    proof_digest = _digest((plan_digest + reference_digest).encode('ascii')) if references else plan_digest
    originals = {row['id']: row for row in task['webp_revision']['failed']} if webp_staging else {}
    outputs = []
    plan_assets = plan['assets']
    if 'selected_asset_ids' in binding:
        selected_ids = set(binding['selected_asset_ids'])
        plan_assets = [entry for entry in plan_assets if entry['id'] in selected_ids]
    for ordinal, (asset, entry) in enumerate(zip(inventory['assets'], plan_assets, strict=True), 1):
        allowed = {'webp', 'image/webp'} if webp_staging else {'png'}
        if set(entry) != {'id', 'regions'} or entry['id'] != asset['id'] or asset['format'].casefold() not in allowed:
            raise ValueError('E_PNG_DRAFT_PLAN_INVALID')
        mask_rows = []
        for region, row in zip(asset['text_regions'], entry['regions'], strict=True):
            if (set(row) != {'id', 'source', 'text', 'font_px', 'minimum_font_px', 'align', 'foreground', 'background'}
                    or row['id'] != region['id'] or not isinstance(row['source'], str)
                    or not isinstance(row['text'], str) or not row['text'].strip()
                    or _digest(row['source'].encode('utf-8')) != region['source_text_sha256']
                    or validate_integrity(Segment(region['id'], row['source']), row['text'], [])
                    or target_language_review_reasons(row['text'], target_language)
                    or row['align'] not in {'left', 'center'} or row['background'] not in {'solid', 'transparent'}
                    or not isinstance(row['foreground'], list) or len(row['foreground']) != 3
                    or any(type(value) is not int or not 0 <= value <= 255 for value in row['foreground'])):
                raise ValueError('E_PNG_DRAFT_PLAN_INVALID')
            _, _, width, height = region['bbox']
            if (type(row['font_px']) is not int or type(row['minimum_font_px']) is not int
                    or not 4 <= row['minimum_font_px'] <= row['font_px'] <= height):
                raise ValueError('E_PNG_DRAFT_PLAN_INVALID')
            mask_rows.append({**{key: row[key] for key in ('text', 'font_px', 'minimum_font_px', 'align')},
                              'width': width, 'height': height})
        original = sources.roots[asset['source_root_index']] / asset['relative_path']
        dims = (asset['width'], asset['height'])
        original_digest = asset['source_sha256']
        if webp_staging:
            bound = originals[asset['id']]
            original = Path(bound['before'])
            if not original.is_relative_to(work) or original.resolve() != original:
                raise ValueError('E_PNG_DRAFT_NOT_BOUND')
            original_digest = bound['before_sha256']
        original_bytes = _bound_png(original, original_digest)
        pixels = _decode_png(original_bytes, dims)
        original_alpha = None
        if webp_staging:
            stride = dims[0] * 4 + 1
            original_alpha = [pixels[y * stride + 4:(y + 1) * stride:4] for y in range(dims[1])]
        source_pixels = bytes(pixels) if any(asset_no == ordinal for asset_no, _ in references) else b''
        try:
            masks = _masks(mask_rows)
        except _FitFailure as exc:
            exc.asset = ordinal
            raise
        for region_ordinal, (region, row, mask) in enumerate(
            zip(asset['text_regions'], entry['regions'], masks, strict=True), 1,
        ):
            try:
                if evidence := references.get((ordinal, region_ordinal)):
                    ix, iy = evidence['reference_xy']
                    _, _, width, height = region['bbox']
                    if any(ix < x + w and x < ix + width and iy < y + h and y < iy + height
                           for x, y, w, h in (r['bbox'] for r in asset['text_regions'])):
                        raise _BackgroundFailure()
                    _paint_reference(pixels, source_pixels, dims, region['bbox'], [ix, iy], mask,
                                     row['foreground'], evidence['source_ink'])
                else:
                    failed = binding.get('outline_check')
                    matte = binding.get('matte_draft')
                    _paint(pixels, dims[0] * 4 + 1, region['bbox'], mask, row['foreground'], row['background'],
                           check_outline=bool(failed and ordinal == failed['asset_ordinal']
                                              and region_ordinal in failed['region_ordinals']),
                           matte_draft=bool(matte and ordinal == matte['asset_ordinal']
                                            and region_ordinal in matte['region_ordinals']))
            except _BackgroundFailure as exc:
                exc.asset, exc.regions = ordinal, [region_ordinal]
                raise
        if original_alpha is not None:
            for y, alpha in enumerate(original_alpha):
                pixels[y * stride + 4:(y + 1) * stride:4] = alpha
        payload = _encode(original_bytes, pixels, *dims)
        output = output_root / f'asset-{ordinal:04d}.png'
        _atomic_bytes(output, payload)
        digest = _digest(payload)
        verify_rgba_png_preservation(original, output, original_digest, digest, dims,
                                     [region['bbox'] for region in asset['text_regions']])
        if webp_staging:
            continue  # The bound encoder validates and publishes the WebP, not this PNG.
        outputs.append({'id': asset['id'], 'source_sha256': asset['source_sha256'],
                        'output_path': output.relative_to(work).as_posix(), 'output_sha256': digest,
                        'width': dims[0], 'height': dims[1], 'translated_region_ids': [r['id'] for r in asset['text_regions']],
                        'review_status': 'pending', 'user_acceptance_evidence_sha256': '',
                        'integrity': dict.fromkeys(('format_valid', 'dimensions_preserved', 'alpha_preserved_or_not_applicable',
                                                  'atlas_layout_preserved_or_not_applicable', 'outside_text_regions_preserved'), True)
                                     | {'evidence_sha256': proof_digest}})
    if webp_staging:
        return {'status': 'webp_png_staging_ready', 'assets': len(inventory['assets'])}
    _atomic_json(result_path, {'schema': 'parr0t.image-ui-results.v1', 'inventory_sha256': inventory_digest, 'assets': outputs})
    return {'status': 'staged_unreviewed', 'assets': len(outputs)}


def _record_failure(work: Path, relay_path: Path, code: str, detail: dict) -> None:
    from game_l10n.data_plane_task import _atomic_json, _load_bound_data_plane_relay

    relay, task = _load_bound_data_plane_relay(work, relay_path)
    script = Path(__file__).resolve()
    if relay['worker_role'] != 'image_localizer' or task.get('purpose') not in {'image_cohort_draft', 'image_cohort_revision'} or not any(
        item['argv'] == [str(script), *sys.argv[1:]] and item['sha256'] == _digest(script.read_bytes())
        for item in task.get('offline_processing', [])
    ):
        return
    path = work / task['windows_png_text_draft']['failure']
    if path.resolve() == path and path.is_relative_to(work) and not path.exists():
        _atomic_json(path, {'task_id': task['task_id'], 'code': code, **detail})


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--relay', type=Path, required=True)
    parser.add_argument('--background-reference', action='store_true')
    parser.add_argument('--webp-staging', action='store_true')
    parser.add_argument('--diagnose-background', action='store_true')
    parser.add_argument('--verify-ink-outline', action='store_true')
    parser.add_argument('--candidate-matte', action='store_true')
    args = parser.parse_args()
    if args.diagnose_background and (args.background_reference or args.webp_staging or args.candidate_matte):
        parser.error('--diagnose-background does not render a draft')
    try:
        work = args.workspace.resolve()
        print(json.dumps(_stage(work, work / args.relay, webp_staging=args.webp_staging, diagnose=args.diagnose_background)))
    except Exception as exc:
        code = str(exc)
        if not re.fullmatch(r'E_PNG_DRAFT_[A-Z_]+', code):
            code = 'E_PNG_DRAFT_VALIDATION_FAILED'
        try:
            work = args.workspace.resolve()
            detail = ({'asset_ordinal': exc.asset, 'region_ordinals': exc.regions}
                      if isinstance(exc, (_FitFailure, _BackgroundFailure)) else {})
            _record_failure(work, work / args.relay, code, detail)
        except (OSError, KeyError, ValueError):
            pass
        raise SystemExit(code) from None


if __name__ == '__main__':
    main()
