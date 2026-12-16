"""Public synthetic Unity 2022.3 bytes for the pre-inventory extractor validation gate."""
from __future__ import annotations

import struct


def string(value: str, padding: bytes = b'\0') -> bytes:
    encoded = value.encode('utf-8')
    return struct.pack('<i', len(encoded)) + encoded + padding * ((-len(encoded)) % 4)


def node(level: int, ty: str, name: str, size: int = -1, flags: int = 0, meta: int = 0) -> dict:
    return dict(level=level, type=ty, name=name, size=size, flags=flags, meta=meta)


def typetree(nodes: list[dict]) -> bytes:
    strings, offsets = bytearray(), {}
    for n in nodes:
        for key in ('type', 'name'):
            text = n[key]
            if text not in offsets:
                offsets[text] = len(strings)
                strings.extend(text.encode('utf-8') + b'\0')
    records = b''.join(struct.pack('<HBBIIiiiQ', 1, n['level'], n['flags'],
        offsets[n['type']], offsets[n['name']], n['size'], i, n['meta'], 0)
        for i, n in enumerate(nodes))
    return struct.pack('<ii', len(nodes), len(strings)) + records + strings


def serialized(types_, payloads, *, trees: bool = True, externals=(), ref_types=()):
    """payloads: (path ID, type index, exact object bytes)."""
    metadata = bytearray(b'2022.3.99f1\0' + struct.pack('<iBi', 19, trees, len(types_)))
    for cid, nodes in types_:
        metadata.extend(struct.pack('<iBh', cid, 0, -1))
        if cid == 114:
            metadata.extend(bytes(16))
        metadata.extend(bytes(16))
        if trees:
            metadata.extend(typetree(nodes) + struct.pack('<i', 0))
    metadata.extend(struct.pack('<i', len(payloads)))
    data = bytearray()
    for pid, tid, payload in payloads:
        metadata.extend(bytes((-(48 + len(metadata))) % 4))
        metadata.extend(struct.pack('<qqIi', pid, len(data), len(payload), tid))
        data.extend(payload)
        data.extend(b'G' * ((-len(data)) % 8))
    metadata.extend(struct.pack('<ii', 0, len(externals)))
    for external in externals:
        metadata.extend(b'\0' + bytes(16) + struct.pack('<i', 0) + external.encode() + b'\0')
    metadata.extend(struct.pack('<i', len(ref_types)))
    for cid, klass, ns, asm, nodes in ref_types:
        metadata.extend(struct.pack('<iBh', cid, 0, 0))
        metadata.extend(bytes(16) + bytes(16))
        if trees:
            metadata.extend(typetree(nodes))
            metadata.extend(klass.encode('utf-8') + b'\0')
            metadata.extend(ns.encode('utf-8') + b'\0')
            metadata.extend(asm.encode('utf-8') + b'\0')
    metadata.extend(b'\0')
    offset = (48 + len(metadata) + 15) & ~15
    header = bytearray(48)
    struct.pack_into('>IIII', header, 0, 0, 0, 22, 0)
    struct.pack_into('>IQQQ', header, 20, len(metadata), offset + len(data), offset, 0)
    return bytes(header + metadata + b'M' * (offset - 48 - len(metadata)) + data)


def text_tree(cid: int = 102) -> list[dict]:
    return [node(0, 'TextMesh' if cid == 102 else 'Synthetic', 'Base'),
            node(1, 'string', 'm_Text'), node(2, 'Array', 'Array', flags=1),
            node(3, 'int', 'size', 4), node(3, 'char', 'data', 1)]


def nested_tree() -> list[dict]:
    return [node(0, 'Synthetic', 'Base'),
            node(1, 'string', 'first'), node(2, 'Array', 'Array', flags=1),
            node(3, 'int', 'size', 4), node(3, 'char', 'data', 1),
            node(1, 'vector', 'items'), node(2, 'Array', 'Array', flags=1),
            node(3, 'int', 'size', 4), node(3, 'SyntheticItem', 'data'),
            node(4, 'string', 'caption'), node(5, 'Array', 'Array', flags=1),
            node(6, 'int', 'size', 4), node(6, 'char', 'data', 1),
            node(1, 'PPtr<TextAsset>', 'resource', 12),
            node(2, 'int', 'm_FileID', 4), node(2, 'SInt64', 'm_PathID', 8)]


def _string_nodes(level: int, name: str, *, meta: int = 0x8000) -> list[dict]:
    return [
        node(level, 'string', name, meta=meta),
        node(level + 1, 'Array', 'Array', flags=1, meta=0x4001),
        node(level + 2, 'int', 'size', 4, meta=0x1),
        node(level + 2, 'char', 'data', 1, meta=0x1),
    ]


def _pptr_nodes(level: int, ty: str, name: str) -> list[dict]:
    return [
        node(level, ty, name, 12),
        node(level + 1, 'int', 'm_FileID', 4),
        node(level + 1, 'SInt64', 'm_PathID', 8),
    ]


def serialize_reference_tree() -> tuple[list[dict], list[dict]]:
    nodes = [
        node(0, 'MonoBehaviour', 'Base', meta=0x8000),
        *_pptr_nodes(1, 'PPtr<GameObject>', 'm_GameObject'),
        node(1, 'UInt8', 'm_Enabled', 1, meta=0x4101),
        *_pptr_nodes(1, 'PPtr<MonoScript>', 'm_Script'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        node(1, 'ManagedReferencesRegistry', 'references', flags=4, meta=0x8001),
        node(2, 'int', 'version', 4, meta=0x1),
        node(2, 'vector', 'RefIds', meta=0x8001),
        node(3, 'Array', 'Array', flags=1, meta=0xc001),
        node(4, 'int', 'size', 4, meta=0x1),
        node(4, 'ReferencedObject', 'data', meta=0x8001),
        node(5, 'SInt64', 'rid', 8, meta=0x1),
        node(5, 'ReferencedManagedType', 'type', meta=0x8001),
        *_string_nodes(6, 'class', meta=0x8001),
        *_string_nodes(6, 'ns', meta=0x8001),
        *_string_nodes(6, 'asm', meta=0x8001),
        node(5, 'ReferencedObjectData', 'data', 0, meta=0x1),
    ]
    ref_cmd = [
        node(0, 'SyntheticCommand', 'Base', meta=0x8000),
        *_string_nodes(1, 'text', meta=0x8000),
    ]
    return nodes, ref_cmd


def unityfs(entries, *, flags: int = 0x243, version: int = 8, compress_lz4: bool = True) -> bytes:
    payload, info = bytearray(), bytearray(bytes(16))
    positions = []
    for name, value, kind in entries:
        positions.append((name, len(payload), len(value), kind))
        payload.extend(value)
    codec = 2 if compress_lz4 else 0
    if compress_lz4:
        import lz4.block
        compressed_payload = lz4.block.compress(bytes(payload), store_size=False)
        info.extend(struct.pack('>iIIH', 1, len(payload), len(compressed_payload), codec))
        body = compressed_payload
    else:
        flags = flags & ~0x3f
        info.extend(struct.pack('>iIIH', 1, len(payload), len(payload), 0))
        body = bytes(payload)
    info.extend(struct.pack('>i', len(entries)))
    for name, offset, size, kind in positions:
        info.extend(struct.pack('>qqI', offset, size, kind) + name.encode() + b'\0')
    info_raw = bytes(info)
    if compress_lz4:
        import lz4.block
        info_packed = lz4.block.compress(info_raw, store_size=False)
    else:
        info_packed = info_raw
    header = bytearray(b'UnityFS\0' + struct.pack('>I', version) + b'5.x.x\0' + b'2022.3.99f1\0')
    size_at = len(header)
    header.extend(struct.pack('>QIII', 0, len(info_packed), len(info_raw), flags))
    if version >= 7:
        header.extend(bytes((-len(header)) % 16))
    if flags & 0x80:
        if flags & 0x200:
            header.extend(bytes((-len(header)) % 16))
        header.extend(body)
        header.extend(info_packed)
    else:
        header.extend(info_packed)
        if flags & 0x200:
            header.extend(bytes((-len(header)) % 16))
        header.extend(body)
    struct.pack_into('>Q', header, size_at, len(header))
    return bytes(header)


CONTAINER_ENTRY = 'synthetic.assets'
EXPECTED_STRINGS = [
    'SOURCE_TEXT', 'SOURCE_TEXT', '', 'LAST_TEXT',
    'SYNTHETIC_TABLE', '{"rows":["TABLE_TEXT","TABLE_TEXT",""]}',
    'TABLE_TEXT', 'TABLE_TEXT', '',
    'SYNTHETIC_MANAGED_TEXT', '; Synthetic comment\nSYNTHETIC_KEY: MANAGED_TEXT_SOURCE\n',
    'MANAGED_TEXT_SOURCE',
    'SYNTHETIC_SCRIPT', 'SyntheticScript', 'Synthetic', 'Assembly-CSharp',
    'SYNTHETIC_REF_HOLDER', 'SyntheticCommand', 'Synthetic', 'Assembly-CSharp',
    'SYNTHETIC_REF_TEXT',
]


def build_fixture() -> bytes:
    """Real v22 LE bytes: native UI, nested arrays, JSON/ManagedText TextAssets, SerializeReference, opaque bytes."""
    display_nodes = nested_tree()
    display_nodes[0]['type'] = 'TextMesh'
    display_nodes[1]['name'] = 'm_Text'
    payload = string('SOURCE_TEXT') + struct.pack('<i', 3)
    payload += string('SOURCE_TEXT') + string('') + string('LAST_TEXT')
    payload += struct.pack('<iq', 0, 2)
    asset_nodes = [
        node(0, 'TextAsset', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        *_string_nodes(1, 'm_Script', meta=0x8001),
    ]
    script_nodes = [
        node(0, 'MonoScript', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        node(1, 'int', 'm_ExecutionOrder', 4),
        node(1, 'Hash128', 'm_PropertiesHash', 16),
        *[node(2, 'UInt8', f'bytes[{i}]', 1) for i in range(16)],
        *_string_nodes(1, 'm_ClassName', meta=0x8001),
        *_string_nodes(1, 'm_Namespace', meta=0x8001),
        *_string_nodes(1, 'm_AssemblyName', meta=0x8001),
    ]
    mb_nodes, ref_cmd = serialize_reference_tree()
    opaque_nodes = [node(0, 'SyntheticOpaque', 'Base'),
                    node(1, 'UInt64', 'unownedA', 8), node(1, 'UInt32', 'unownedB', 4)]
    asset_json = string('SYNTHETIC_TABLE') + string('{"rows":["TABLE_TEXT","TABLE_TEXT",""]}')
    asset_mt = string('SYNTHETIC_MANAGED_TEXT') + string('; Synthetic comment\nSYNTHETIC_KEY: MANAGED_TEXT_SOURCE\n')
    script_obj = (string('SYNTHETIC_SCRIPT') + struct.pack('<i', 0) + bytes(16)
                  + string('SyntheticScript') + string('Synthetic') + string('Assembly-CSharp'))
    mb_obj = (struct.pack('<iqB', 0, 0, 1) + bytes(3)
              + struct.pack('<iq', 0, 5) + string('SYNTHETIC_REF_HOLDER')
              + struct.pack('<ii', 2, 1)
              + struct.pack('<q', 1000)
              + string('SyntheticCommand') + string('Synthetic') + string('Assembly-CSharp')
              + string('SYNTHETIC_REF_TEXT'))
    return serialized(
        [(102, display_nodes), (49, asset_nodes), (115, script_nodes), (114, mb_nodes), (28, opaque_nodes)],
        [(1, 0, payload), (2, 1, asset_json), (4, 1, asset_mt), (5, 2, script_obj), (6, 3, mb_obj), (3, 4, b'OPAQUE_BYTES')],
        ref_types=[(114, 'SyntheticCommand', 'Synthetic', 'Assembly-CSharp', ref_cmd)],
    )


def build_bundle_fixture(*, flags: int = 0x243, version: int = 8, compress_lz4: bool = True) -> bytes:
    return unityfs(
        [(CONTAINER_ENTRY, build_fixture(), 4), ('synthetic.resS', b'UNOWNED_RESOURCE_BYTES', 0)],
        flags=flags, version=version, compress_lz4=compress_lz4,
    )


def build_synthetic_sfnt(
    *, units: int = 1000, ascent: int = 800, descent: int = -200, gap: int = 100,
    cap: int = 700, mean: int = 500, strike: int = 300, strike_size: int = 50,
    underline: int = -100, underline_size: int = 50,
) -> bytes:
    """Build minimal valid SFNT table bytes (head, hhea, OS/2, post) with zero real font data."""
    head = bytearray(54)
    struct.pack_into('>I', head, 12, 0x5F0F3CF5)
    struct.pack_into('>H', head, 18, units)
    hhea = bytearray(36)
    struct.pack_into('>hhh', hhea, 4, ascent, descent, gap)
    os2 = bytearray(96)
    struct.pack_into('>H', os2, 0, 4)
    struct.pack_into('>hh', os2, 26, strike_size, strike)
    struct.pack_into('>hh', os2, 86, mean, cap)
    post = bytearray(32)
    struct.pack_into('>hh', post, 8, underline, underline_size)
    tables = [(b'OS/2', bytes(os2)), (b'head', bytes(head)), (b'hhea', bytes(hhea)), (b'post', bytes(post))]
    offset = 12 + 16 * len(tables)
    directory = bytearray()
    payload = bytearray()
    for tag, data in tables:
        directory.extend(tag + struct.pack('>III', 0, offset + len(payload), len(data)))
        payload.extend(data)
        payload.extend(bytes((-len(payload)) % 4))
    sfnt_header = struct.pack('>IHHHH', 0x00010000, len(tables), 64, 2, 0)
    return sfnt_header + bytes(directory) + bytes(payload)


def _vector_nodes(level: int, ty: str, name: str, elem_nodes: list[dict], *, align_elem: bool = False) -> list[dict]:
    meta = 0x4000 if align_elem else 0
    return [
        node(level, ty, name, meta=0x8000),
        node(level + 1, 'Array', 'Array', flags=1, meta=0x4001),
        node(level + 2, 'int', 'size', 4, meta=0x1),
        *elem_nodes,
    ]


def build_tmp_dynamic_fixture(*, bundle: bool = False) -> bytes:
    """Build synthetic Unity 2022.3 Font/Texture2D/Material/Shader/TMP_FontAsset container."""
    sfnt = build_synthetic_sfnt()
    font_nodes = [
        node(0, 'Font', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        *_pptr_nodes(1, 'PPtr<Material>', 'm_DefaultMaterial'),
        *_pptr_nodes(1, 'PPtr<Texture>', 'm_Texture'),
        node(1, 'vector', 'm_CharacterRects', meta=0x8000),
        node(2, 'Array', 'Array', flags=1, meta=0x4001),
        node(3, 'int', 'size', 4, meta=0x1),
        node(3, 'int', 'data', 4),
        node(1, 'vector', 'm_FontData', meta=0xc001),
        node(2, 'Array', 'Array', flags=1, meta=0x4001),
        node(3, 'int', 'size', 4, meta=0x1),
        node(3, 'char', 'data', 1, meta=0x1),
        node(1, 'vector', 'm_FontNames', meta=0x8001),
        node(2, 'Array', 'Array', flags=1, meta=0xc001),
        node(3, 'int', 'size', 4, meta=0x1),
        *_string_nodes(3, 'data', meta=0x8000),
    ]
    tex_nodes = [
        node(0, 'Texture2D', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        node(1, 'int', 'm_Width', 4),
        node(1, 'int', 'm_Height', 4),
        node(1, 'int', 'm_CompleteImageSize', 4),
        node(1, 'int', 'm_MipsStripped', 4),
        node(1, 'int', 'm_TextureFormat', 4),
        node(1, 'int', 'm_MipCount', 4),
        node(1, 'int', 'm_ImageCount', 4),
        node(1, 'int', 'm_TextureDimension', 4),
        node(1, 'bool', 'm_IsPreProcessed', 1, meta=0x4001),
        node(1, 'StreamingInfo', 'm_StreamData'),
        node(2, 'UInt64', 'offset', 8),
        node(2, 'UInt32', 'size', 4),
        *_string_nodes(2, 'path', meta=0x8000),
        node(1, 'TypelessData', 'image data'),
        node(2, 'int', 'size', 4),
        node(2, 'UInt8', 'data', 1),
    ]
    mat_nodes = [
        node(0, 'Material', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        *_pptr_nodes(1, 'PPtr<Shader>', 'm_Shader'),
        node(1, 'UnityPropertySheet', 'm_SavedProperties'),
        node(2, 'vector', 'm_TexEnvs'),
        node(3, 'Array', 'Array', flags=1, meta=0x4001),
        node(4, 'int', 'size', 4, meta=0x1),
        node(4, 'pair', 'data'),
        *_string_nodes(5, 'first', meta=0x8000),
        node(5, 'UnityTexEnv', 'second'),
        *_pptr_nodes(6, 'PPtr<Texture>', 'm_Texture'),
        node(6, 'Vector2f', 'm_Scale'),
        node(7, 'float', 'x', 4),
        node(7, 'float', 'y', 4),
        node(6, 'Vector2f', 'm_Offset'),
        node(7, 'float', 'x', 4),
        node(7, 'float', 'y', 4),
        node(2, 'vector', 'm_Floats'),
        node(3, 'Array', 'Array', flags=1, meta=0x4001),
        node(4, 'int', 'size', 4, meta=0x1),
        node(4, 'pair', 'data'),
        *_string_nodes(5, 'first', meta=0x8000),
        node(5, 'float', 'second', 4),
    ]
    shader_nodes = [
        node(0, 'Shader', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
    ]
    script_nodes = [
        node(0, 'MonoScript', 'Base'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        node(1, 'int', 'm_ExecutionOrder', 4),
        node(1, 'Hash128', 'm_PropertiesHash', 16),
        *[node(2, 'UInt8', f'bytes[{i}]', 1) for i in range(16)],
        *_string_nodes(1, 'm_ClassName', meta=0x8001),
        *_string_nodes(1, 'm_Namespace', meta=0x8001),
        *_string_nodes(1, 'm_AssemblyName', meta=0x8001),
    ]
    tmp_nodes = [
        node(0, 'MonoBehaviour', 'Base', meta=0x8000),
        *_pptr_nodes(1, 'PPtr<GameObject>', 'm_GameObject'),
        node(1, 'UInt8', 'm_Enabled', 1, meta=0x4101),
        *_pptr_nodes(1, 'PPtr<MonoScript>', 'm_Script'),
        *_string_nodes(1, 'm_Name', meta=0x8001),
        node(1, 'FaceInfo', 'm_FaceInfo', meta=0x8000),
        *_string_nodes(2, 'm_FamilyName', meta=0x8000),
        *_string_nodes(2, 'm_StyleName', meta=0x8000),
        node(2, 'int', 'm_PointSize', 4),
        node(2, 'float', 'm_Scale', 4),
        node(2, 'int', 'm_UnitsPerEM', 4),
        node(2, 'float', 'm_LineHeight', 4),
        node(2, 'float', 'm_AscentLine', 4),
        node(2, 'float', 'm_CapLine', 4),
        node(2, 'float', 'm_MeanLine', 4),
        node(2, 'float', 'm_Baseline', 4),
        node(2, 'float', 'm_DescentLine', 4),
        node(2, 'float', 'm_SuperscriptOffset', 4),
        node(2, 'float', 'm_SubscriptOffset', 4),
        node(2, 'float', 'm_UnderlineOffset', 4),
        node(2, 'float', 'm_UnderlineThickness', 4),
        node(2, 'float', 'm_StrikethroughOffset', 4),
        node(2, 'float', 'm_StrikethroughThickness', 4),
        node(2, 'float', 'm_TabWidth', 4),
        *_pptr_nodes(1, 'PPtr<Material>', 'material'),
        *_pptr_nodes(1, 'PPtr<Font>', 'm_SourceFontFile'),
        node(1, 'int', 'm_AtlasPopulationMode', 4),
        node(1, 'vector', 'm_GlyphTable'),
        node(2, 'Array', 'Array', flags=1, meta=0x4001),
        node(3, 'int', 'size', 4),
        node(3, 'int', 'data', 4),
        node(1, 'vector', 'm_CharacterTable'),
        node(2, 'Array', 'Array', flags=1, meta=0x4001),
        node(3, 'int', 'size', 4),
        node(3, 'int', 'data', 4),
        node(1, 'vector', 'm_AtlasTextures'),
        node(2, 'Array', 'Array', flags=1, meta=0x4001),
        node(3, 'int', 'size', 4),
        *_pptr_nodes(3, 'PPtr<Texture2D>', 'data'),
        node(1, 'int', 'm_AtlasTextureIndex', 4),
        node(1, 'UInt8', 'm_IsMultiAtlasTexturesEnabled', 1, meta=0x4001),
        node(1, 'UInt8', 'm_ClearDynamicDataOnBuild', 1, meta=0x4001),
        node(1, 'int', 'm_AtlasWidth', 4),
        node(1, 'int', 'm_AtlasHeight', 4),
        node(1, 'int', 'm_AtlasPadding', 4),
        node(1, 'vector', 'm_FallbackFontAssetTable'),
        node(2, 'Array', 'Array', flags=1, meta=0x4001),
        node(3, 'int', 'size', 4),
        *_pptr_nodes(3, 'PPtr<MonoBehaviour>', 'data'),
        *_pptr_nodes(1, 'PPtr<Texture2D>', 'atlas'),
    ]

    font_obj = (
        string('SYNTHETIC_FONT')
        + struct.pack('<iq', 0, 3)
        + struct.pack('<iq', 0, 2)
        + struct.pack('<i', 0)
        + struct.pack('<i', len(sfnt)) + sfnt + bytes((-len(sfnt)) % 4)
        + struct.pack('<i', 1) + string('SyntheticFont')
    )
    tex_obj = (
        string('SYNTHETIC_ATLAS')
        + struct.pack('<iiiiiiiiB', 1, 1, 1, 0, 1, 1, 1, 2, 0) + bytes(3)
        + struct.pack('<QI', 0, 0) + string('')
        + struct.pack('<i', 1) + b'\x00'
    )
    mat_obj = (
        string('SYNTHETIC_MAT')
        + struct.pack('<iq', 0, 4)
        + struct.pack('<i', 1)
        + string('_MainTex') + struct.pack('<iqffff', 0, 2, 1.0, 1.0, 0.0, 0.0)
        + struct.pack('<i', 3)
        + string('_TextureWidth') + struct.pack('<f', 1.0)
        + string('_TextureHeight') + struct.pack('<f', 1.0)
        + string('_GradientScale') + struct.pack('<f', 10.0)
    )
    shader_obj = string('SYNTHETIC_SHADER')
    script_obj = (
        string('TMP_FontAsset') + struct.pack('<i', 0) + bytes(16)
        + string('TMP_FontAsset') + string('TMPro') + string('Unity.TextMeshPro')
    )
    tmp_obj = (
        struct.pack('<iqB', 0, 0, 1) + bytes(3)
        + struct.pack('<iq', 0, 5)
        + string('SYNTHETIC_TMP')
        + string('SyntheticFont') + string('Regular')
        + struct.pack('<ififffffffffffff', 90, 1.0, 1000, 99.0, 72.0, 63.0, 45.0, 0.0, -18.0, 72.0, -18.0, -9.0, 4.5, 27.0, 4.5, 22.5)
        + struct.pack('<iq', 0, 3)
        + struct.pack('<iq', 0, 1)
        + struct.pack('<iii', 1, 0, 0)
        + struct.pack('<i', 1) + struct.pack('<iq', 0, 2)
        + struct.pack('<i', 0) + b'\x00\x00\x00\x00' + b'\x01\x00\x00\x00'
        + struct.pack('<iii', 1, 1, 9)
        + struct.pack('<i', 0)
        + struct.pack('<iq', 0, 2)
    )
    raw = serialized(
        [(128, font_nodes), (28, tex_nodes), (21, mat_nodes), (48, shader_nodes), (115, script_nodes), (114, tmp_nodes)],
        [(1, 0, font_obj), (2, 1, tex_obj), (3, 2, mat_obj), (4, 3, shader_obj), (5, 4, script_obj), (6, 5, tmp_obj)],
    )
    if bundle:
        return unityfs([(CONTAINER_ENTRY, raw, 4)], flags=0x243, version=8, compress_lz4=True)
    return raw
