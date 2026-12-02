import base64
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest

from game_l10n.store import stable_hash
from game_l10n.windows_image_preview import _bind_preview_sheets, _render, _select_preview_ordinals
from tests.test_image_localization import rgba_png


class PreviewBindingTests(unittest.TestCase):
    def test_svg_contact_sheet_keeps_outlined_and_inline_text_and_rejects_active_content(self):
        from game_l10n.static_svg_preview import _sheet, _static_svg
        import xml.etree.ElementTree as ET

        fixture = b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="20"><path d="M1 10H19"/><text x="3" y="18">UI</text></svg>'
        svg = _static_svg(fixture)
        contact = ET.fromstring(_sheet([(15, svg)]))
        namespace = {"svg": "http://www.w3.org/2000/svg"}
        self.assertEqual([node.text for node in contact.findall(".//svg:text", namespace)], ["15", "UI"])
        self.assertIsNotNone(contact.find(".//svg:path", namespace))
        for node in (
            b'<script>alert(1)</script>',
            b'<use href="https://example.invalid/icon.svg#x"/>',
            b'<rect fill="url(https://example.invalid/pattern.svg#x)"/>',
            b'<rect onload="alert(1)"/>',
        ):
            with self.subTest(node=node), self.assertRaisesRegex(ValueError, "unsupported_svg"):
                _static_svg(fixture.replace(b"</svg>", node + b"</svg>"))
        with self.assertRaisesRegex(ValueError, "unsupported_svg"):
            _static_svg(b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///private.txt">]>' + fixture)

    def test_svg_gradient_references_are_local_to_each_original_candidate(self):
        from game_l10n.static_svg_preview import _sheet, _static_svg

        glyph = (b'<svg viewBox="0 0 20 20"><defs><linearGradient id="g"><stop offset="0" stop-color="black"/>'
                 b'</linearGradient></defs><path style="fill:url(#g);stroke:none" d="M1 1L9 9"/></svg>')
        body = _sheet([(2, _static_svg(glyph)), (7, _static_svg(glyph))])
        for ordinal in (2, 7):
            self.assertIn(f'id="candidate{ordinal}-g"'.encode(), body)
            self.assertIn(f'fill:url(#candidate{ordinal}-g)'.encode(), body)
        for ref in (b'url(#unknown)', b'url(https://example.invalid/other.svg)', b'url(#g)\\6a'):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "unsupported_svg"):
                _static_svg(glyph.replace(b'url(#g)', ref))

    def test_svg_geometry_clip_does_not_reference_other_candidates_or_itself(self):
        from game_l10n.static_svg_preview import _sheet, _static_svg

        svg = (b'<svg version="1.1" role="img" viewBox="0 0 20 20"><defs>'
               b'<clipPath id="cut"><rect width="10" height="10"/></clipPath></defs>'
               b'<path clip-path="url(#cut)" d="M1 1L9 9"/></svg>')
        result = _sheet([(17, _static_svg(svg))])
        self.assertIn(b'<clipPath id="candidate17-cut">', result)
        self.assertIn(b'clip-path="url(#candidate17-cut)"', result)
        with self.assertRaisesRegex(ValueError, "unsupported_svg"):
            _static_svg(svg.replace(b'<rect ', b'<rect clip-path="url(#cut)" '))
        with self.assertRaisesRegex(ValueError, "unsupported_svg"):
            _static_svg(svg.replace(b'url(#cut)', b'url(https://example.invalid/unsafe.svg)'))

    def test_svg_use_binds_only_local_nonrecursive_shape_references(self):
        from game_l10n.static_svg_preview import _sheet, _static_svg

        svg = (b'<svg viewBox="0 0 20 20" xmlns:xlink="http://www.w3.org/1999/xlink"><defs>'
               b'<symbol id="icon" viewBox="0 0 10 10"><path d="M1 1L9 9"/></symbol></defs>'
               b'<use xlink:href="#icon" width="12" height="12"/></svg>')
        self.assertIn(b'href="#candidate19-icon"', _sheet([(19, _static_svg(svg))]))
        for invalid in (svg.replace(b'#icon', b'https://example.invalid/svg#icon'),
                        svg.replace(b'<path d="M1 1L9 9"/>', b'<use href="#icon"/>')):
            with self.assertRaisesRegex(ValueError, "unsupported_svg"):
                _static_svg(invalid)

    def test_svg_stylesheet_scopes_simple_rules_and_refuses_active_or_complex_css(self):
        from game_l10n.static_svg_preview import _sheet, _static_svg

        svg = (b'<svg viewBox="0 0 20 20"><style type="text/css">.plate { fill: red; }</style>'
               b'<path class="plate" d="M1 1L9 9"/></svg>')
        composited = _sheet([(20, _static_svg(svg)), (21, _static_svg(svg))])
        for n in (20, 21):
            self.assertIn(f'.candidate{n}-plate{{fill:red}}'.encode(), composited)
            self.assertIn(f'class="candidate{n}-plate"'.encode(), composited)
        for style in (b'@import "local.css";', b'.plate > * {fill:red}', b'.plate {fill:url(https://example.invalid/a)}'):
            with self.assertRaisesRegex(ValueError, "unsupported_svg"):
                _static_svg(svg.replace(b'.plate { fill: red; }', style))

    def test_only_selected_sheet_ordinals_are_bound_to_the_exact_candidate_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            task_id = "a" * 64
            folder = root / ".game-l10n/data-plane/windows-image-preview" / task_id
            folder.mkdir(parents=True)
            assets = [{"path": "one", "sha256": "b" * 64}, {"path": "two", "sha256": "c" * 64}]
            names = ["sheet-0001.png", "sheet-0002.png"]
            image = rgba_png()
            (folder / names[1]).write_bytes(image)
            index = folder / "index.json"
            index.write_text(json.dumps({
                "schema": "parr0t.windows-image-inspection-preview.v1", "task_id": task_id,
                "asset_binding": stable_hash(assets), "sheets": names,
                "assets": [{"ordinal": i, "sheet": name, "status": "previewed"} for i, name in enumerate(names, 1)],
            }), encoding="utf-8")
            binding = _bind_preview_sheets(root, index, [2], assets)
            self.assertEqual(binding["sheets"], [{
                "path": (folder / names[1]).relative_to(root).as_posix(),
                "sha256": hashlib.sha256(image).hexdigest(), "asset_ordinals": [2],
            }])
            with self.assertRaisesRegex(ValueError, "BINDING_INVALID"):
                _bind_preview_sheets(root, index, [2], list(reversed(assets)))
            with self.assertRaisesRegex(ValueError, "BINDING_INVALID"):
                _select_preview_ordinals(binding, [1])

    def test_continuation_binds_only_the_requested_ordinal_from_a_shared_sheet(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            task_id = "a" * 64
            folder = root / ".game-l10n/data-plane/windows-image-preview" / task_id
            folder.mkdir(parents=True)
            assets = [{"path": str(n), "sha256": "b" * 64} for n in (1, 2)]
            name = "sheet-0001.png"
            (folder / name).write_bytes(rgba_png())
            index = folder / "index.json"
            index.write_text(json.dumps({
                "schema": "parr0t.windows-image-inspection-preview.v1", "task_id": task_id,
                "asset_binding": stable_hash(assets), "sheets": [name],
                "assets": [{"ordinal": i, "sheet": name, "status": "previewed"} for i in (1, 2)],
            }), encoding="utf-8")
            binding = _select_preview_ordinals(_bind_preview_sheets(root, index, [1], assets), [2])
            self.assertEqual(binding["sheets"][0]["asset_ordinals"], [2])
            self.assertEqual(binding["asset_count"], 1)
            from game_l10n.windows_image_preview import _preview_index_status

            self.assertEqual(_preview_index_status(root, index, assets), {
                "sheet_count": 1, "asset_count": 2, "visible_ordinals": [[1, 2]],
                "unpreviewed_ordinals_by_reason": {},
                "unpreviewed_ordinals_by_format": {},
            })


@unittest.skipUnless(os.name == 'nt', 'uses Windows WIC')
class WindowsImagePreviewTests(unittest.TestCase):
    def test_renders_exact_png_and_webp_and_marks_changed_inputs(self):
        webp = base64.b64decode('UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            png_path, webp_path = root / 'fixture.png', root / 'fixture.webp'
            png_path.write_bytes(rgba_png((8, 4)))
            webp_path.write_bytes(webp)
            assets = [{'path': str(path), 'ordinal': index, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                      for index, path in enumerate((png_path, webp_path), 1)]
            assets.append({**assets[0], 'ordinal': 3, 'sha256': '0' * 64})
            result = _render(root, assets)
            self.assertEqual(result['sheets'], ['sheet-0001.png'])
            self.assertEqual([(row['status'], row.get('width'), row.get('height')) for row in result['assets']],
                             [('previewed', 64, 32), ('previewed', 1, 1), ('changed', None, None)])
            sheet = (root / result['sheets'][0]).read_bytes()
            self.assertEqual(sheet[:8], b'\x89PNG\r\n\x1a\n')
            self.assertEqual(struct.unpack_from('>II', sheet, 16), (1170, 840))

    def test_constant_raster_proof_rejects_even_one_visible_nonuniform_pixel(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            assets = []
            for ordinal, changed in ((12, None), (13, (2, 2))):
                body = rgba_png(changed)
                target = work / f"{ordinal}.png"
                target.write_bytes(body)
                assets.append({"path": str(target), "ordinal": ordinal, "sha256": hashlib.sha256(body).hexdigest()})
            rows = _render(work, assets, original_scale=True, blank_proof=True)["assets"]
            self.assertEqual([row["status"] for row in rows], ["constant_raster", "nonuniform_raster"])
            self.assertTrue(all("file" not in row for row in rows))

    def test_original_scale_preview_keeps_native_dimensions_and_rejects_changed_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "fixture.png"
            body = rgba_png((8, 4))
            path.write_bytes(body)
            assets = [{"path": str(path), "ordinal": 7, "sha256": hashlib.sha256(body).hexdigest()},
                      {"path": str(path), "ordinal": 8, "sha256": "0" * 64}]
            rows = _render(root, assets, original_scale=True, contrast=True)["assets"]
            self.assertEqual([row["status"] for row in rows], ["original_scale", "changed"])
            self.assertEqual(struct.unpack_from(">II", (root / rows[0]["file"]).read_bytes(), 16), (64, 32))
            self.assertNotIn("file", rows[1])
            for theme in ("light", "dark"):
                data = (root / rows[0][theme]).read_bytes()
                self.assertEqual(struct.unpack_from(">II", data, 16), (64, 32))
            self.assertNotEqual((root / rows[0]["light"]).read_bytes(), (root / rows[0]["dark"]).read_bytes())
            self.assertNotIn("light", rows[1])

    def test_bound_korean_text_render_preserves_samples_outside_the_exact_region(self):
        from game_l10n.image_region_pixels import _decode_png, verify_rgba_png_preservation
        from game_l10n.windows_png_text_draft import _encode, _masks, _paint

        original = rgba_png((1, 1))
        bbox = [8, 4, 34, 20]
        row = {"width": 34, "height": 20, "text": "\ud55c\uae00", "font_px": 12, "minimum_font_px": 10, "align": "center"}
        mask, = _masks([row])
        pixels = _decode_png(original, (64, 32))
        _paint(pixels, 257, bbox, mask, [195, 210, 240], "transparent")
        rendered = _encode(original, pixels, 64, 32)
        self.assertNotEqual(original, rendered)
        with tempfile.TemporaryDirectory() as directory:
            source, output = (Path(directory) / name for name in ("source.png", "rendered.png"))
            source.write_bytes(original)
            output.write_bytes(rendered)
            verify_rgba_png_preservation(source, output, hashlib.sha256(original).hexdigest(),
                                         hashlib.sha256(rendered).hexdigest(), (64, 32), [bbox])
        tight, = _masks([{**row, "height": 15, "minimum_font_px": 12}])
        self.assertTrue(any(tight[34:-34]))
        with self.assertRaisesRegex(ValueError, "E_PNG_DRAFT_TEXT_FIT_FAILED") as failure:
            _masks([row, {**row, "width": 3}])
        self.assertEqual(failure.exception.regions, [2])

    def test_bound_gradient_background_is_reconstructed_without_erasing_unexplained_art(self):
        from game_l10n.windows_png_text_draft import _paint

        backdrop = b''.join(bytes((40 + col * 10, 35, 25, 255)) for col in range(4))
        pixels = bytearray((b'\0' + backdrop) * 3)
        pixels[22:26] = bytes((255, 255, 255, 255))
        _paint(pixels, 17, [0, 0, 4, 3], bytes(12), [255, 255, 255], "solid")
        self.assertEqual(pixels, (b'\0' + backdrop) * 3)
        pixels[22:26] = bytes((100, 0, 100, 255))
        with self.assertRaisesRegex(ValueError, "E_PNG_DRAFT_BACKGROUND_UNVERIFIED"):
            _paint(pixels, 17, [0, 0, 4, 3], bytes(12), [255, 255, 255], "solid")

    def test_translucent_gradient_requires_the_same_ink_composite_and_recovers_original_alpha(self):
        from game_l10n.windows_png_text_draft import _blend, _paint

        background = [bytes((45, 75, 143, alpha)) for alpha in (40, 125, 210)]
        expected = b''.join(b'\0' + color * 5 for color in background)
        source = bytearray(expected)
        ink = [237, 243, 255]
        source[30:34] = _blend(background[1], ink, 171)
        clean = source[:]
        _paint(clean, 21, [0, 0, 5, 3], bytes(15), ink, "solid")
        self.assertEqual(clean, expected)
        source[30:34] = bytes((240, 10, 70, 210))
        rejected = source[:]
        with self.assertRaisesRegex(ValueError, "E_PNG_DRAFT_BACKGROUND_UNVERIFIED"):
            _paint(rejected, 21, [0, 0, 5, 3], bytes(15), ink, "solid")
        self.assertEqual(rejected, source)

    def test_mixed_outline_proof_requires_an_observed_palette_color_and_explains_every_pixel(self):
        from game_l10n.windows_png_text_draft import _blend, _paint

        background = [bytes((28, 75, 90, alpha)) for alpha in (50, 130, 200)]
        expected = b''.join(b'\0' + color * 5 for color in background)
        source = bytearray(expected)
        ink = [250, 155, 25]
        source[26:30] = b'\0\0\0\xff'
        source[30:34] = _blend(_blend(background[1], [0, 0, 0], 140), ink, 111)
        output = source[:]
        _paint(output, 21, [0, 0, 5, 3], bytes(15), ink, "solid", check_outline=True)
        self.assertEqual(output, expected)
        source[30:34] = bytes((60, 255, 110, 232))
        output = source[:]
        with self.assertRaisesRegex(ValueError, "E_PNG_DRAFT_BACKGROUND_UNVERIFIED"):
            _paint(output, 21, [0, 0, 5, 3], bytes(15), ink, "solid", check_outline=True)
        self.assertEqual(output, source)
        matte = source[:]
        _paint(matte, 21, [0, 0, 5, 3], bytes(15), ink, "solid", matte_draft=True)
        self.assertEqual(matte, expected)


    def test_background_reference_reconstructs_only_when_the_uncovered_source_agrees(self):
        from game_l10n.windows_png_text_draft import _paint_reference

        colors = [bytes((30 + i, 40 + i, 10 + i, 255)) for i in range(12)]
        original = bytearray()
        for y in range(3):
            row = b''.join(colors[y * 4:y * 4 + 4])
            original += b'\0' + row + row
        expected = original[:]
        offset = 33 + 5
        original[offset:offset + 4] = b'\xff' * 4
        out = original[:]
        _paint_reference(out, bytes(original), (8, 3), [0, 0, 4, 3], [4, 0], bytes(12), [255] * 3, [255] * 3)
        self.assertEqual(out, expected)
        original[offset:offset + 4] = bytes((250, 0, 100, 255))
        out = original[:]
        with self.assertRaisesRegex(ValueError, "E_PNG_DRAFT_BACKGROUND_UNVERIFIED"):
            _paint_reference(out, bytes(original), (8, 3), [0, 0, 4, 3], [4, 0], bytes(12), [255] * 3, [255] * 3)
        self.assertEqual(out, original)
