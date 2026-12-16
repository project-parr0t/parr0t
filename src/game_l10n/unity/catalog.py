"""Preserve catalog identities while rebinding a rebuilt UnityFS bundle."""
from __future__ import annotations
import base64
import copy
import hashlib
import json
import struct
import zlib
from UnityPy.files import BundleFile
from UnityPy.streams import EndianBinaryReader


def block_data(raw):
    # Parse only the UnityFS container; no managed assembly is loaded or executed.
    reader = EndianBinaryReader(raw)
    signature = reader.read_string_to_null()
    version = reader.read_u_int()
    vp = reader.read_string_to_null()
    ve = reader.read_string_to_null()
    if signature != 'UnityFS':
        raise ValueError('catalog_bundle_signature_invalid')
    obj = object.__new__(BundleFile)
    obj.signature = signature
    obj.version = version
    obj.version_player = vp
    obj.version_engine = ve
    nodes, blocks = obj.read_fs(reader)
    blocks.Position = 0
    return blocks.read_bytes(blocks.Length)


def crc(raw):
    return zlib.crc32(block_data(raw))


def entries(catalog):
    raw = base64.b64decode(catalog['m_EntryDataString'], validate=True)
    if len(raw) < 4:
        raise ValueError('catalog_entry_data_length_invalid')
    n = struct.unpack_from('<i', raw)[0]
    if n < 0 or len(raw) != 4 + 28 * n:
        raise ValueError('catalog_entry_data_length_invalid')
    return [list(struct.unpack_from('<7i', raw, 4 + 28 * i)) for i in range(n)], raw


def options_at(extra, offset):
    if offset < 0 or offset >= len(extra):
        raise ValueError('catalog_options_offset_invalid')
    p = offset
    if extra[p] != 7:
        raise ValueError('catalog_options_type_tag_invalid')
    p += 1
    if p >= len(extra):
        raise ValueError('catalog_options_truncated')
    n = extra[p]
    p += 1
    if p + n > len(extra):
        raise ValueError('catalog_options_truncated')
    assembly = extra[p:p + n].decode('ascii')
    p += n
    if p >= len(extra):
        raise ValueError('catalog_options_truncated')
    n = extra[p]
    p += 1
    if p + n > len(extra):
        raise ValueError('catalog_options_truncated')
    typ = extra[p:p + n].decode('ascii')
    p += n
    if not (
        assembly.startswith('Unity.ResourceManager,')
        and typ == 'UnityEngine.ResourceManagement.ResourceProviders.AssetBundleRequestOptions'
    ):
        raise ValueError('catalog_options_type_invalid')
    if p + 4 > len(extra):
        raise ValueError('catalog_options_truncated')
    length_pos = p
    n = struct.unpack_from('<i', extra, p)[0]
    p += 4
    if n <= 0 or n % 2 != 0 or p + n > len(extra):
        raise ValueError('catalog_options_length_invalid')
    data = json.loads(extra[p:p + n].decode('utf-16-le'))
    return data, length_pos, p + n


def patch_catalog(raw, bundle_suffix, bundle):
    catalog = json.loads(raw.decode('utf-8-sig'))
    before = copy.deepcopy(catalog)
    rows, entry_raw = entries(catalog)
    extra = base64.b64decode(catalog['m_ExtraDataString'], validate=True)
    suffix = bundle_suffix.replace('\\', '/').lstrip('/')
    if not suffix:
        raise ValueError('catalog_bundle_suffix_invalid')
    internal_ids = catalog['m_InternalIds']
    found = []
    for i, r in enumerate(rows):
        if 0 <= r[0] < len(internal_ids):
            entry = internal_ids[r[0]].replace('\\', '/')
            if entry == suffix or entry.endswith('/' + suffix):
                found.append((i, r))
    if len(found) != 1:
        raise ValueError('catalog_bundle_entry_not_unique')
    index, row = found[0]
    if (
        not (0 <= row[1] < len(catalog['m_ProviderIds']))
        or catalog['m_ProviderIds'][row[1]]
        != 'UnityEngine.ResourceManagement.ResourceProviders.AssetBundleProvider'
    ):
        raise ValueError('catalog_bundle_provider_invalid')
    offset = row[4]
    if offset < 0:
        raise ValueError('catalog_bundle_options_offset_invalid')
    old, length_pos, end = options_at(extra, offset)
    new = copy.deepcopy(old)
    # The hash is a cache identity in Addressables, not an additional AssetBundle CRC.
    # Content-addressing it avoids reusing an old cached download after this rebuild.
    new.update(m_Crc=crc(bundle), m_BundleSize=len(bundle), m_Hash=hashlib.md5(bundle).hexdigest())
    if new['m_Crc'] == 0:
        raise ValueError('catalog_bundle_crc_zero')
    option_bytes = json.dumps(new, ensure_ascii=False, separators=(',', ':')).encode('utf-16-le')
    fresh = extra[:length_pos] + struct.pack('<i', len(option_bytes)) + option_bytes + extra[end:]
    delta = len(fresh) - len(extra)
    new_rows = copy.deepcopy(rows)
    for r in new_rows:
        if r[4] > offset:
            r[4] += delta
    entry_fresh = struct.pack('<i', len(new_rows)) + b''.join(struct.pack('<7i', *r) for r in new_rows)
    replacements = {'m_ExtraDataString': base64.b64encode(fresh).decode('ascii')}
    if entry_fresh != entry_raw:
        replacements['m_EntryDataString'] = base64.b64encode(entry_fresh).decode('ascii')
    result = raw
    for key, value in replacements.items():
        old_quoted = json.dumps(before[key]).encode('ascii')
        new_quoted = json.dumps(value).encode('ascii')
        if result.count(old_quoted) != 1:
            raise ValueError('catalog_replacement_not_unique')
        result = result.replace(old_quoted, new_quoted)
    after = json.loads(result.decode('utf-8-sig'))
    expected = copy.deepcopy(before)
    expected.update(replacements)
    if after != expected:
        raise ValueError('catalog_json_verification_failed')
    arows, _ = entries(after)
    aextra = base64.b64decode(after['m_ExtraDataString'])
    checked, _, _ = options_at(aextra, arows[index][4])
    if checked != new:
        raise ValueError('catalog_options_verification_failed')
    # All catalog keys, labels, paths, providers, dependencies and resource identities stay exact.
    if not all(after[k] == before[k] for k in before if k not in replacements):
        raise ValueError('catalog_unrelated_keys_modified')
    if len(rows) != len(arows):
        raise ValueError('catalog_entry_count_modified')
    for i, (r0, r1) in enumerate(zip(rows, arows)):
        if not all(r0[k] == r1[k] for k in range(7) if k != 4):
            raise ValueError('catalog_entry_fields_modified')
        if r0[4] >= 0:
            if i == index:
                continue
            try:
                o0, _, _ = options_at(extra, r0[4])
                o1, _, _ = options_at(aextra, r1[4])
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError, struct.error):
                # Non-option data records may exist; ensure their bytes are unchanged as slices.
                next0 = min([r[4] for r in rows if r[4] > r0[4]] + [len(extra)])
                next1 = min([r[4] for r in arows if r[4] > r1[4]] + [len(aextra)])
                if extra[r0[4]:next0] != aextra[r1[4]:next1]:
                    raise ValueError('catalog_non_option_record_modified') from None
            else:
                if o0 != o1:
                    raise ValueError('catalog_other_options_modified')
    return result, {
        'entry_index': index,
        'original': old,
        'replacement': new,
        'extra_offset_delta': delta,
        'catalog_keys_ids_urls_and_other_records_preserved': True,
    }
