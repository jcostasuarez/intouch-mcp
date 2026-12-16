"""Synthetic tests for verified InTouch 2012 & 2017 bytecode decoder and offline substitute_tags engine."""
from __future__ import annotations

from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import binscripts, bytecode, tagdb, tlv, winfiles, winobjects


# ------------------------------------------------------------------ synthetic binary builders


def _pad8(data: bytes, tail: bytes = b'') -> bytes:
    """Pad bytecode payload to an 8-byte boundary (optionally injecting residual garbage past terminator)."""
    raw = data + tail
    rem = len(raw) % 8
    return raw + (b'\x00' * ((8 - rem) % 8))


def _placeholder_rec(text: str | None = None, garbage: bytes = b'\xAA\xBB\xCC') -> tlv.TlvRecord:
    """Build a 38-byte 0x802D placeholder record (active or empty terminator)."""
    if text is None:
        buf = b'\x00' + garbage
    else:
        buf = text.encode('cp1252') + b'\x00' + garbage
    buf = (buf + b'\x00' * 38)[:38]
    return tlv.build_record(0x802D, buf)


def _bc_pair(
    s1: bytes,
    s2: bytes,
    *,
    placeholders: list[str] | None = None,
) -> list[tlv.TlvRecord]:
    """Build a canonical pair of (0x802C, 0x802B, 0x802D+) blocks."""
    recs: list[tlv.TlvRecord] = []
    for block in (s1, s2):
        recs.append(tlv.build_record(0x802C, tlv.encode_u32(len(block))))
        recs.append(tlv.build_record(0x802B, block))
        for ph in (placeholders or []):
            recs.append(_placeholder_rec(ph))
        recs.append(_placeholder_rec(None))
    return recs


def _s1_tag_assign(lhs_id: int, rhs_id: int, lhs_df: int | None = None, tail: bytes = b'') -> bytes:
    """Stream 1: ``LHS[.df] = RHS;``."""
    out = bytearray()
    if lhs_df is not None:
        out += struct.pack('<BHH', 0x26, lhs_id, lhs_df)
    else:
        out += struct.pack('<BH', 0x06, lhs_id)
    out += bytes([0x07]) + b' \x00' + bytes([0x05, 0x07]) + b' \x00'
    out += struct.pack('<BH', 0x06, rhs_id)
    out += bytes([0x09, 0x08])
    return _pad8(bytes(out), tail)


def _s2_tag_assign(
    lhs_id: int,
    rhs_id: int,
    *,
    tcode: int = 1,
    lhs_df: int | None = None,
    tail: bytes = b'',
) -> bytes:
    """Stream 2: ``0x05 <lhs> <rhs> 0x08 0x5A``."""
    out = bytearray([0x05])
    if lhs_df is not None:
        out += struct.pack('<BBHH', 0x26, tcode, lhs_id, lhs_df)
    else:
        out += struct.pack('<BBH', 0x06, tcode, lhs_id)
    out += struct.pack('<BHH', 0x06, rhs_id, 0)
    out += bytes([0x08, 0x5A])
    return _pad8(bytes(out), tail)


def _s1_expr_tag(tag_id: int, dotfield: int | None = None, tail: bytes = b'') -> bytes:
    if dotfield is not None:
        return _pad8(struct.pack('<BHHB', 0x26, tag_id, dotfield, 0x08), tail)
    return _pad8(struct.pack('<BHB', 0x06, tag_id, 0x08), tail)


def _s2_expr_tag(tag_id: int, dotfield: int | None = None, tail: bytes = b'') -> bytes:
    if dotfield is not None:
        return _pad8(struct.pack('<BHHB', 0x26, tag_id, dotfield, 0x08), tail)
    return _pad8(struct.pack('<BHHB', 0x06, tag_id, 0, 0x08), tail)


def _s2_dll_call(
    dll: str,
    func: str,
    args: list[tuple[int, int, bytes]],
) -> bytes:
    """Build a Stream 2 0x40 DLL call node."""
    dll_b = dll.encode('cp1252') + b'\x00'
    fn_b = func.encode('cp1252') + b'\x00'
    extra = b'\x00' * (4 * len(args))
    out = bytearray([0x40])
    out += struct.pack('<H', len(dll_b)) + dll_b
    out += struct.pack('<H', len(fn_b)) + fn_b
    out += struct.pack('<IBH', 0, 1, len(extra)) + extra
    out += struct.pack('<HHH', 2, 2, len(args))
    for mode, atype, body in args:
        out += struct.pack('<BHH', 0x41, mode, atype) + body
    return bytes(out)


def _byref_arg_body(tag_id: int, dotfield: int = 0, scratch_len: int = 4) -> bytes:
    return struct.pack('<HHIH', tag_id, dotfield, 0, scratch_len) + (b'\x00' * scratch_len)


def _sample_tag_by_name() -> dict[str, dict]:
    tags = [
        {'id': 1, 'name': '$System', 'type': 'AlarmGroup', 'is_system': True},
        {'id': 10, 'name': 'Pump1_Run', 'type': 'MemoryDisc', 'is_system': False},
        {'id': 11, 'name': 'Pump2_Run', 'type': 'MemoryDisc', 'is_system': False},
        {'id': 12, 'name': 'Pump_IO_RO', 'type': 'IODisc', 'read_only': True, 'is_system': False},
        {'id': 20, 'name': 'Tank_Level', 'type': 'MemoryInt', 'is_system': False},
        {'id': 21, 'name': 'Tank2_Level', 'type': 'IOInt', 'read_only': False, 'is_system': False},
        {'id': 30, 'name': 'Temp_PV', 'type': 'MemoryReal', 'is_system': False},
        {'id': 31, 'name': 'Temp2_PV', 'type': 'IOReal', 'read_only': False, 'is_system': False},
        {'id': 40, 'name': 'Batch_Code', 'type': 'MemoryMsg', 'is_system': False},
        {'id': 41, 'name': 'Batch2_Code', 'type': 'IOMsg', 'read_only': False, 'is_system': False},
        {'id': 50, 'name': 'Unit1\\Motor', 'type': 'MemoryDisc', 'is_system': False},
        {'id': 51, 'name': 'Unit2\\Motor', 'type': 'MemoryDisc', 'is_system': False},
    ]
    return {t['name'].lower(): t for t in tags}


def _build_synthetic_tagname_x(tags: list[dict], *, is_2017: bool = False) -> bytes:
    """Build a valid synthetic tagname.x binary readable by tagdb.read_tagname_x()."""
    type_to_byte = {
        'AlarmGroup': 0xD9,
        'MemoryDisc': 0xD1,
        'IODisc': 0xCA,
        'MemoryInt': 0xD3,
        'IOInt': 0xCC,
        'MemoryReal': 0xD5,
        'IOReal': 0xCE,
        'MemoryMsg': 0xD7,
        'IOMsg': 0xD0,
    }
    max_id = max(t['id'] for t in tags)
    header = bytearray(512)
    struct.pack_into('<II', header, 0, tagdb.TAGNAME_X_MAGIC, 8)
    struct.pack_into('<HH', header, 12, max_id, 0)
    if is_2017:
        header[44:48] = b'XDB_'
    else:
        struct.pack_into('<I', header, 44, 1)

    body = bytearray(512 * max_id)
    for t in tags:
        slot = bytearray(512)
        name_b = t['name'].encode('cp1252')[:32]
        slot[0:len(name_b)] = name_b
        raw_byte = type_to_byte[t['type']]
        if t.get('read_only') and t['type'] == 'IODisc':
            raw_byte = 0xC9
        slot[84] = raw_byte
        slot[86] = 0xFF if t.get('is_system') else (0x02 if t['type'].startswith('IO') else 0x00)
        struct.pack_into('<H', slot, 88, 0 if t['id'] == 1 else 1)
        off = (t['id'] - 1) * 512
        body[off:off + 512] = slot
    return bytes(header + body)


def _build_synthetic_win(
    *,
    title: str = 'MainWin',
    format_version: int = 2020,
    header_script: tuple[str, list[tlv.TlvRecord]] | None = None,
    objects_list: list[bytes] | None = None,
) -> bytes:
    """Build a valid synthetic .win binary."""
    hdr: list[tlv.TlvRecord] = [
        tlv.build_record(0x003C, tlv.encode_u32(format_version)),
        tlv.build_record(0x0013, tlv.encode_tlv_text(title)),
        tlv.build_record(0x0021, tlv.encode_i32(800)),
        tlv.build_record(0x0022, tlv.encode_i32(600)),
    ]
    if header_script is not None:
        src, bc_recs = header_script
        hdr.append(tlv.build_record(0x00FB, tlv.encode_i32(1)))
        hdr.append(tlv.build_record(0x8004, tlv.encode_tlv_text(src)))
        hdr.extend(bc_recs)
        hdr.append(tlv.build_record(0x00FB, tlv.encode_i32(0)))
        hdr.append(tlv.build_record(0x00FB, tlv.encode_i32(0)))

    parts = [r.to_bytes() for r in hdr]
    parts.extend(objects_list or [])
    parts.append(tlv.build_record(0x0033).to_bytes())
    parts.append(tlv.build_record(0x0000).to_bytes())
    return b''.join(parts)


def _build_simple_obj(
    obj_type: int = 9,
    bbox: tuple[int, int, int, int] = (10, 10, 110, 60),
    extra_body: list[bytes] | None = None,
    link_recs: list[tlv.TlvRecord] | None = None,
) -> bytes:
    parts = [
        tlv.build_record(0x002A).to_bytes(),
        tlv.build_record(0x002D, tlv.encode_u32(obj_type)).to_bytes(),
        tlv.build_record(0x0037, struct.pack('<4i', *bbox)).to_bytes(),
    ]
    parts.extend(extra_body or [])
    parts.append(tlv.build_record(0x002F).to_bytes())
    if link_recs:
        parts.append(tlv.build_record(0x0031).to_bytes())
        parts.extend(r.to_bytes() for r in link_recs)
        parts.append(tlv.build_record(0x800F).to_bytes())
    return b''.join(parts)


def _link_expr(link_type: int, expr: str, bc_recs: list[tlv.TlvRecord], src_rid: int = 0x8004) -> list[tlv.TlvRecord]:
    return [
        tlv.build_record(0x8001),
        tlv.build_record(0x8002, tlv.encode_u32(link_type)),
        tlv.build_record(src_rid, tlv.encode_tlv_text(expr)),
        *bc_recs,
        tlv.build_record(0x800E),
    ]


def _link_direct_tag(link_type: int, tag_name: str, tag_id: int) -> list[tlv.TlvRecord]:
    return [
        tlv.build_record(0x8001),
        tlv.build_record(0x8002, tlv.encode_u32(link_type)),
        tlv.build_record(0x8009, tlv.encode_tlv_text(tag_name)),
        tlv.build_record(0x802A, tlv.encode_u32(tag_id)),
        tlv.build_record(0x800E),
    ]


# ------------------------------------------------------------------ 1. inspect_bytecode_tag_refs


def test_inspect_802c_and_802d_records():
    c_info = bytecode.inspect_bytecode_tag_refs(0x802C, struct.pack('<I', 56))
    assert c_info['supported'] is True
    assert c_info['declared_length'] == 56
    assert c_info['tag_refs'] == []

    c_bad = bytecode.inspect_bytecode_tag_refs(0x802C, b'\x01\x02')
    assert c_bad['supported'] is False
    assert '4-byte' in c_bad['reason']

    d_term = bytecode.inspect_bytecode_tag_refs(0x802D, _placeholder_rec(None).payload)
    assert d_term['supported'] is True
    assert d_term['stream_kind'] == 'placeholder_terminator'
    assert d_term['placeholder'] is None

    d_active = bytecode.inspect_bytecode_tag_refs(0x802D, _placeholder_rec('?i:Tank_Level').payload)
    assert d_active['supported'] is True
    assert d_active['stream_kind'] == 'placeholder_entry'
    assert d_active['placeholder'] == '?i:Tank_Level'

    d_bad = bytecode.inspect_bytecode_tag_refs(0x802D, b'\x00' * 10)
    assert d_bad['supported'] is False

    bad_rid = bytecode.inspect_bytecode_tag_refs(0x1234, b'\x00\x00')
    assert bad_rid['supported'] is False


def test_inspect_stream1_and_stream2_with_trailing_garbage():
    # Embed bytes equal to tag_id 10 (0x0A 0x00) inside trailing garbage AFTER 0x08 terminator!
    garbage = b'\x06\x0a\x00\x26\x0a\x00\x28\x00'
    s1 = _s1_tag_assign(lhs_id=20, rhs_id=10, lhs_df=0x2B, tail=garbage)
    s2 = _s2_tag_assign(lhs_id=20, rhs_id=10, tcode=1, lhs_df=0x2B, tail=garbage)

    i1 = bytecode.inspect_bytecode_tag_refs(0x802B, s1)
    assert i1['supported'] is True
    assert i1['stream_kind'] == 'tokenized'
    assert [(r['tag_id'], r['dotfield']) for r in i1['tag_refs']] == [(20, 0x2B), (10, None)]
    assert i1['unique_tag_ids'] == [10, 20]

    i2 = bytecode.inspect_bytecode_tag_refs(0x802B, s2)
    assert i2['supported'] is True
    assert i2['stream_kind'] == 'pcode'
    assert [(r['tag_id'], r['dotfield'], r['role']) for r in i2['tag_refs']] == [
        (20, 0x2B, 'write'),
        (10, None, 'read'),
    ]
    assert i2['unique_tag_ids'] == [10, 20]


def test_inspect_stream2_complex_if_else_dll_byref_activex_and_concat():
    # IF (Tank_Level > 100) THEN
    #   Batch_Code = Batch_Code + " OK";
    # ELSE
    #   SQLConnect(Tank_Level, Batch_Code);  (Tank_Level by-ref mode 0x0B, Batch_Code by-ref mode 0x0E)
    # ENDIF;
    then_body = (
        bytes([0x05, 0x06, 0x04]) + struct.pack('<H', 40)
        + bytes([0x3F])
        + struct.pack('<BHH', 0x06, 40, 0)
        + bytes([0x0F]) + b' OK\x00'
        + bytes([0x08])
    )
    else_body = (
        _s2_dll_call(
            'WWSQL',
            'SQLConnect',
            [
                (0x000B, 0x0002, _byref_arg_body(20, 0, 4)),
                (0x000E, 0x0004, _byref_arg_body(40, 0, 132)),
            ],
        )
        + bytes([0x08])
    )
    cond = (
        bytes([0x1E, 0x02])
        + struct.pack('<BHH', 0x06, 20, 0)
        + struct.pack('<BI', 0x0D, 100)
    )
    if_stmt = (
        bytes([0x18])
        + cond
        + struct.pack('<HH', len(then_body), len(then_body) + len(else_body))
        + then_body
        + else_body
    )
    # ActiveX method call: Batch_Code = #ThisControl.GetText(0);
    activex_stmt = (
        bytes([0x05, 0x06, 0x04]) + struct.pack('<H', 40)
        + bytes([0x48, 0x04, 0x65, 0x0B, 0x01]) + b'.GetText\x00'
        + bytes([0x49, 0x01, 0x01, 0x0C, 0x00, 0x4A])
    )
    s2 = _pad8(if_stmt + activex_stmt + bytes([0x08, 0x5A]))

    info = bytecode.inspect_bytecode_tag_refs(0x802B, s2, stream_kind='pcode')
    assert info['supported'] is True
    assert [(r['tag_id'], r['role']) for r in info['tag_refs']] == [
        (20, 'read'),
        (40, 'write'),
        (40, 'read'),
        (20, 'byref'),
        (40, 'byref'),
        (40, 'write'),
    ]

    # Corrupt IF else_off by +1 -> must reject cleanly!
    bad_if = (
        bytes([0x18])
        + cond
        + struct.pack('<HH', len(then_body) + 1, len(then_body) + len(else_body))
        + then_body
        + else_body
        + bytes([0x08, 0x5A])
    )
    bad_info = bytecode.inspect_bytecode_tag_refs(0x802B, _pad8(bad_if), stream_kind='pcode')
    assert bad_info['supported'] is False
    assert 'offset mismatch' in bad_info['reason']


def test_inspect_and_rewrite_reject_unknown_opcode():
    bad_payload = _pad8(bytes([0xFE, 0x06, 0x0A, 0x00, 0x08]))
    info = bytecode.inspect_bytecode_tag_refs(0x802B, bad_payload)
    assert info['supported'] is False
    assert '0xFE' in info['reason']

    with pytest.raises(ValueError, match='Cannot safely rewrite'):
        bytecode.rewrite_bytecode_tag_ids(0x802B, bad_payload, {10: 11})


# ------------------------------------------------------------------ 2. rewrite_bytecode_tag_ids


def test_rewrite_bytecode_preserves_trailing_garbage_and_noop_identity():
    # Put 0x0A 0x00 (tag_id=10) inside trailing padding AND inside an int32 literal (0x0000000A)!
    # ONLY the real tag_id slot must change; the int32 literal 10 and trailing garbage must stay identical!
    s2 = _pad8(
        bytes([0x1C, 0x02])
        + struct.pack('<BHH', 0x06, 10, 0)
        + struct.pack('<BI', 0x0D, 10)  # literal integer 10 == 0x0A000000!
        + bytes([0x08]),
        tail=b'\x06\x0a\x00\x00\x00',
    )

    # No-op: tag 99 not present -> exact byte identity!
    same, cnt0 = bytecode.rewrite_bytecode_tag_ids(0x802B, s2, {99: 100})
    assert cnt0 == 0
    assert same == s2

    # Rewrite 10 -> 11: ONLY offset 3..5 changes!
    rewritten, cnt1 = bytecode.rewrite_bytecode_tag_ids(0x802B, s2, {10: 11})
    assert cnt1 == 1
    assert len(rewritten) == len(s2)
    assert struct.unpack_from('<H', rewritten, 3)[0] == 11
    # Literal integer 10 at offset 8..12 is untouched!
    assert struct.unpack_from('<I', rewritten, 8)[0] == 10
    # Trailing garbage past 0x08 is untouched!
    assert rewritten[13:] == s2[13:]

    # Placeholder tag (>= 0xF000) is NOT rewritten by numeric id_map
    ph_s2 = _s2_expr_tag(0xF000)
    ph_out, ph_cnt = bytecode.rewrite_bytecode_tag_ids(0x802B, ph_s2, {10: 11})
    assert ph_cnt == 0 and ph_out == ph_s2

    # Invalid IDs rejected
    with pytest.raises(ValueError, match='Invalid target tag ID'):
        bytecode.rewrite_bytecode_tag_ids(0x802B, s2, {10: 0xF000})


# ------------------------------------------------------------------ 3. substitute_tags_in_win_bytes


def test_substitute_tags_in_win_lockstep_scoping_and_preservation():
    tags = _sample_tag_by_name()

    # Header script: On Show sets Pump1_Run = 1 (with comment & string literal mentioning Pump1_Run!)
    hdr_src = '{ Pump1_Run comment } Pump1_Run = Pump1_Run; { "Pump1_Run" }'
    hdr_s1 = _pad8(
        bytes([0x07]) + b'{ Pump1_Run comment } \x00'
        + struct.pack('<BH', 0x06, 10)
        + bytes([0x07]) + b' \x00' + bytes([0x05, 0x07]) + b' \x00'
        + struct.pack('<BH', 0x06, 10)
        + bytes([0x09, 0x07]) + b' { "Pump1_Run" }\x00' + bytes([0x08])
    )
    hdr_s2 = _s2_tag_assign(10, 10, tcode=1)

    # Object 0: visibility expression + direct tag link (0x8009/0x802A) + inline DIB (0x00D0)
    dib_bytes = b'BM_FAKE_DIB_PAYLOAD_WITH_Pump1_Run_INSIDE'
    obj0 = _build_simple_obj(
        obj_type=2,
        extra_body=[
            tlv.build_record(0x00D0, tlv.encode_u32(len(dib_bytes))).to_bytes() + dib_bytes,
        ],
        link_recs=(
            _link_expr(581, 'Pump1_Run', _bc_pair(_s1_expr_tag(10), _s2_expr_tag(10)))
            + _link_direct_tag(401, 'Pump1_Run', 10)
        ),
    )

    # Object 1: GOT ActiveX blob (0x00E2 + 0xABCD1235) + placeholder expression (?i:Pump1_Run)
    got_payload = b'FAKE_ACTIVEX_GOT_Pump1_Run_DO_NOT_TOUCH'
    got_blob = tlv.encode_inline_got(got_payload)
    obj1 = _build_simple_obj(
        obj_type=21,
        extra_body=[
            tlv.build_record(0x00E2, tlv.encode_tlv_text('ocxgot')).to_bytes() + got_blob,
        ],
        link_recs=_link_expr(
            581,
            '?i:Pump1_Run',
            _bc_pair(_s1_expr_tag(0xF000), _s2_expr_tag(0xF000), placeholders=['?i:Pump1_Run']),
        ),
    )

    # Object 2: 2017 ArchestrA 0x01A2 referencing InTouch:Pump1_Run -> MUST NOT be mutated, MUST warn!
    arch_payload = b'\x00\x01SymbolName\x00InTouch:Pump1_Run\x00\xff'
    obj2 = _build_simple_obj(
        obj_type=24,
        extra_body=[tlv.build_record(0x01A2, arch_payload).to_bytes()],
    )

    # Object 3: Action Script with string literal & escaped quote protecting Pump1_Run, plus SuperTag Unit1\Motor
    script3 = 'Show "Pump1_Run \\"Pump1_Run\\"";\r\nUnit1\\Motor = Pump1_Run;'
    s1_3 = _pad8(
        bytes([0x27, 0x07]) + b' \x00'
        + bytes([0x0F]) + b'Pump1_Run "Pump1_Run"\x00'
        + bytes([0x09, 0x07]) + b'\r\n\x00'
        + struct.pack('<BH', 0x06, 50)
        + bytes([0x07]) + b' \x00' + bytes([0x05, 0x07]) + b' \x00'
        + struct.pack('<BH', 0x06, 10)
        + bytes([0x09, 0x08])
    )
    s2_3 = _pad8(
        bytes([0x27, 0x0F]) + b'Pump1_Run "Pump1_Run"\x00'
        + bytes([0x05, 0x06, 0x01]) + struct.pack('<H', 50)
        + struct.pack('<BHH', 0x06, 10, 0)
        + bytes([0x08, 0x5A])
    )
    obj3 = _build_simple_obj(
        obj_type=17,
        link_recs=_link_expr(402, script3, _bc_pair(s1_3, s2_3), src_rid=0x800D),
    )

    win_bytes = _build_synthetic_win(
        format_version=2160,
        header_script=(hdr_src, _bc_pair(hdr_s1, hdr_s2)),
        objects_list=[obj0, obj1, obj2, obj3],
    )

    # Test 1: object_index=0 ONLY touches object 0 (header, obj1, obj2, obj3 byte-for-byte identical!)
    sub_obj0, info0 = bytecode.substitute_tags_in_win_bytes(
        win_bytes, {'Pump1_Run': 'Pump2_Run'}, tags, object_index=0
    )
    assert info0['touched_objects'] == [0]
    assert info0['text_replacements'] == 2
    assert info0['bytecode_replacements'] == 3  # S1 + S2 + 0x802A
    doc_orig = winobjects.parse_win(win_bytes)
    doc_sub0 = winobjects.parse_win(sub_obj0)
    assert [t.to_bytes() for t in doc_sub0.header_records] == [t.to_bytes() for t in doc_orig.header_records]
    assert doc_sub0.objects[1].to_bytes() == doc_orig.objects[1].to_bytes()
    assert doc_sub0.objects[2].to_bytes() == doc_orig.objects[2].to_bytes()
    assert doc_sub0.objects[3].to_bytes() == doc_orig.objects[3].to_bytes()
    # DIB preserved verbatim!
    assert doc_sub0.objects[0].blobs[0].raw == dib_bytes

    # Test 2: Whole-window substitution (including SuperTag Unit1\Motor -> Unit2\Motor)
    sub_all, info_all = bytecode.substitute_tags_in_win_bytes(
        win_bytes,
        {'pump1_run': 'Pump2_Run', 'Unit1\\Motor': 'Unit2\\Motor'},
        tags,
    )
    assert info_all['touched_objects'] == [0, 1, 3]
    assert len(info_all['skipped_archestra']) == 1
    assert info_all['skipped_archestra'][0]['object_index'] == 2
    assert any('ArchestrA 0x01A2' in w for w in info_all['warnings'])

    doc_all = winobjects.parse_win(sub_all)
    # Header script: comment untouched, code updated!
    hdr_meta = doc_all.header_metadata()
    assert hdr_meta['on_show'] == '{ Pump1_Run comment } Pump2_Run = Pump2_Run; { "Pump1_Run" }'
    # Object 0: link & direct tag updated, DIB untouched!
    assert doc_all.objects[0].links[0]['expression'] == 'Pump2_Run'
    assert doc_all.objects[0].links[1]['tagname'] == 'Pump2_Run'
    assert doc_all.objects[0].blobs[0].raw == dib_bytes
    # Object 1: GOT untouched, placeholder 0x8004 AND 0x802D updated!
    assert doc_all.objects[1].blobs[0].raw == got_blob
    assert doc_all.objects[1].links[0]['expression'] == '?i:Pump2_Run'
    d_entries = [
        bytecode.inspect_bytecode_tag_refs(0x802D, r.payload)['placeholder']
        for r in doc_all.objects[1].link_records
        if isinstance(r, tlv.TlvRecord) and r.rid == 0x802D and r.payload[0] != 0
    ]
    assert d_entries == ['?i:Pump2_Run', '?i:Pump2_Run']
    # Object 2: ArchestrA 0x01A2 preserved 100% byte-for-byte!
    assert doc_all.objects[2].to_bytes() == doc_orig.objects[2].to_bytes()
    # Object 3: quoted strings preserved, code & SuperTag updated!
    assert doc_all.objects[3].links[0]['statement'] == (
        'Show "Pump1_Run \\"Pump1_Run\\"";\r\nUnit2\\Motor = Pump2_Run;'
    )
    # Verify ALL rewritten 0x802B records decode to the new tag IDs (11, 51)!
    bc_recs_obj3 = [
        r for r in doc_all.objects[3].link_records
        if isinstance(r, tlv.TlvRecord) and r.rid == 0x802B
    ]
    assert len(bc_recs_obj3) == 2
    assert bytecode.inspect_bytecode_tag_refs(0x802B, bc_recs_obj3[0].payload, stream_kind='tokenized')['unique_tag_ids'] == [11, 51]
    assert bytecode.inspect_bytecode_tag_refs(0x802B, bc_recs_obj3[1].payload, stream_kind='pcode')['unique_tag_ids'] == [11, 51]


def test_substitute_tags_validation_and_type_compatibility():
    tags = _sample_tag_by_name()
    win_bytes = _build_synthetic_win()

    with pytest.raises(ValueError, match='does not exist'):
        bytecode.substitute_tags_in_win_bytes(win_bytes, {'MissingTag': 'Pump1_Run'}, tags)

    with pytest.raises(ValueError, match='does not exist'):
        bytecode.substitute_tags_in_win_bytes(win_bytes, {'Pump1_Run': 'MissingTag'}, tags)

    # Incompatible value-type swaps rejected (Discrete -> Message, Integer -> Real)
    with pytest.raises(ValueError, match='Incompatible tag types'):
        bytecode.substitute_tags_in_win_bytes(win_bytes, {'Pump1_Run': 'Batch_Code'}, tags)

    with pytest.raises(ValueError, match='Incompatible tag types'):
        bytecode.substitute_tags_in_win_bytes(win_bytes, {'Tank_Level': 'Temp_PV'}, tags)

    # Compatible family swap (MemoryDisc -> Read-Only IODisc) succeeds with warning!
    out, info = bytecode.substitute_tags_in_win_bytes(win_bytes, {'Pump1_Run': 'Pump_IO_RO'}, tags)
    assert out == win_bytes
    assert any('Read-Only I/O' in w for w in info['warnings'])


# ------------------------------------------------------------------ 4. substitute_tags_in_script_bytes


def test_substitute_tags_in_dch_csc_and_applogic():
    tags = _sample_tag_by_name()

    # .dch Data Change script: trigger=Pump1_Run (id=10), body="Tank_Level.01 = Pump1_Run;"
    dch_records = [
        tlv.build_record(0x00F3),
        tlv.build_record(0x003C, tlv.encode_u32(2020)),
        tlv.build_record(0x00F8, tlv.encode_u32(10)),
        tlv.build_record(0x0116, tlv.encode_tlv_text('Pump1_Run')),
        tlv.build_record(0x00F9, tlv.encode_u32(0)),
        tlv.build_record(0x00F5, tlv.encode_u32(1)),
        tlv.build_record(0x00F6, tlv.encode_tlv_text('Tank_Level.01 = Pump1_Run;')),
        *_bc_pair(_s1_tag_assign(20, 10, lhs_df=0x27), _s2_tag_assign(20, 10, tcode=1, lhs_df=0x27)),
        tlv.build_record(0x00F7),
        tlv.build_record(0x0000),
    ]
    dch_raw = tlv.serialize(dch_records)
    dch_sub, dch_info = bytecode.substitute_tags_in_script_bytes(
        dch_raw, {'Pump1_Run': 'Pump2_Run', 'Tank_Level': 'Tank2_Level'}, tags
    )
    assert dch_info['trigger_replaced'] is True
    assert dch_info['text_replacements'] == 3  # trigger + 2 in body
    assert dch_info['bytecode_replacements'] == 5  # 0x00F8 + 2 in S1 + 2 in S2
    parsed_dch = binscripts.data_change(list(binscripts.records(dch_sub)))
    assert parsed_dch['tag'] == 'Pump2_Run'
    assert parsed_dch['script'] == 'Tank2_Level.01 = Pump2_Run;'
    parsed_recs = tlv.parse(dch_sub)
    assert tlv.decode_u32(tlv.find_record(parsed_recs, 0x00F8).payload) == 11
    bc_recs = tlv.find_all(parsed_recs, 0x802B)
    assert bytecode.inspect_bytecode_tag_refs(0x802B, bc_recs[0].payload)['unique_tag_ids'] == [11, 21]
    assert bytecode.inspect_bytecode_tag_refs(0x802B, bc_recs[1].payload)['unique_tag_ids'] == [11, 21]

    # .csc Condition script: condition=Pump1_Run, on_true=Pump1_Run = 0; (with comment protecting Pump1_Run)
    csc_records = [
        tlv.build_record(0x00E7),
        tlv.build_record(0x00EC, tlv.encode_tlv_text('Pump1_Run')),
        *_bc_pair(_s1_expr_tag(10), _s2_expr_tag(10)),
        tlv.build_record(0x00EF, tlv.encode_tlv_text('{ Pump1_Run } Tank_Level = Tank_Level;')),
        *_bc_pair(_s1_tag_assign(20, 20), _s2_tag_assign(20, 20, tcode=2)),
        tlv.build_record(0x00E8),
        tlv.build_record(0x0000),
    ]
    csc_raw = tlv.serialize(csc_records)
    csc_sub, csc_info = bytecode.substitute_tags_in_script_bytes(csc_raw, {'Pump1_Run': 'Pump2_Run'}, tags)
    assert csc_info['trigger_replaced'] is False
    assert csc_info['text_replacements'] == 1
    assert csc_info['bytecode_replacements'] == 2
    parsed_csc = binscripts.condition(list(binscripts.records(csc_sub)))
    assert parsed_csc['condition'] == 'Pump2_Run'
    assert parsed_csc['on_true'] == '{ Pump1_Run } Tank_Level = Tank_Level;'

    # applogic.lgc with by-ref 0x41 mode 0x000E Message tag
    lgc_s1 = _pad8(
        bytes([0x40]) + b'FileReadMessage\x00'
        + bytes([0x0A, 0x0F]) + b'cfg.ini\x00' + bytes([0x34])
        + struct.pack('<BH', 0x06, 40) + bytes([0x0B, 0x09, 0x08])
    )
    lgc_s2 = _pad8(
        _s2_dll_call(
            'wwscript',
            'FileReadMessage',
            [
                (0x0005, 0x0004, bytes([0x0F]) + b'cfg.ini\x00'),
                (0x000E, 0x0004, _byref_arg_body(40, 0, 132)),
            ],
        )
        + bytes([0x08, 0x5A])
    )
    lgc_raw = tlv.serialize([
        tlv.build_record(0x0100),
        tlv.build_record(0x0102, tlv.encode_tlv_text('FileReadMessage("cfg.ini", Batch_Code);')),
        *_bc_pair(lgc_s1, lgc_s2),
        tlv.build_record(0x0101),
        tlv.build_record(0x0000),
    ])
    lgc_sub, lgc_info = bytecode.substitute_tags_in_script_bytes(lgc_raw, {'Batch_Code': 'Batch2_Code'}, tags)
    assert lgc_info['text_replacements'] == 1
    assert lgc_info['bytecode_replacements'] == 2
    assert 'Batch2_Code' in binscripts.application(list(binscripts.records(lgc_sub)))['on_startup']
    lgc_bcs = tlv.find_all(tlv.parse(lgc_sub), 0x802B)
    assert bytecode.inspect_bytecode_tag_refs(0x802B, lgc_bcs[1].payload)['unique_tag_ids'] == [41]


# ------------------------------------------------------------------ 5. substitute_tags_in_project


def test_substitute_tags_in_project_cache_invalidation_and_rollback(tmp_path: Path):
    tags_dict = _sample_tag_by_name()
    tags_list = list(tags_dict.values())

    app = tmp_path / 'synth_app'
    app.mkdir()
    (app / 'tagname.x').write_bytes(_build_synthetic_tagname_x(tags_list, is_2017=True))
    winfiles.write_index_file(app, [(1, 'Overview'), (2, 'Alarms')])

    # win00001.win references Pump1_Run; win00002.win does NOT reference Pump1_Run.
    w1_obj = _build_simple_obj(link_recs=_link_expr(581, 'Pump1_Run', _bc_pair(_s1_expr_tag(10), _s2_expr_tag(10))))
    w2_obj = _build_simple_obj(link_recs=_link_expr(581, 'Tank_Level', _bc_pair(_s1_expr_tag(20), _s2_expr_tag(20))))
    (app / 'win00001.win').write_bytes(_build_synthetic_win(title='Overview', objects_list=[w1_obj]))
    (app / 'win00002.win').write_bytes(_build_synthetic_win(title='Alarms', objects_list=[w2_obj]))

    # Stale derived caches for BOTH windows + windowcache.inf
    for name in ('win00001.wvw', 'win00001.bmp', 'win00002.wvw', 'win00002.bmp', 'windowcache.inf'):
        (app / name).write_bytes(b'stale')

    # .dch script referencing Pump1_Run
    dch_raw = tlv.serialize([
        tlv.build_record(0x00F3),
        tlv.build_record(0x00F8, tlv.encode_u32(10)),
        tlv.build_record(0x0116, tlv.encode_tlv_text('Pump1_Run')),
        tlv.build_record(0x00F6, tlv.encode_tlv_text('Pump1_Run = Pump1_Run;')),
        *_bc_pair(_s1_tag_assign(10, 10), _s2_tag_assign(10, 10)),
        tlv.build_record(0x00F7),
        tlv.build_record(0x0000),
    ])
    (app / '00000001.dch').write_bytes(dch_raw)

    res = bytecode.substitute_tags_in_project(app, {'Pump1_Run': 'Pump2_Run'})
    assert res['files_scanned'] == 3
    assert res['files_modified'] == 2  # win00001.win + 00000001.dch
    assert res['text_replacements'] == 4
    assert res['bytecode_replacements'] == 7
    # Cache invalidated ONLY for modified win00001 + windowcache.inf; win00002 caches untouched!
    assert not (app / 'win00001.wvw').exists()
    assert not (app / 'win00001.bmp').exists()
    assert not (app / 'windowcache.inf').exists()
    assert (app / 'win00002.wvw').exists()
    assert (app / 'win00002.bmp').exists()

    # All-or-nothing rollback test: inject an unknown opcode into win00002.win -> NOTHING on disk changes!
    bad_bc = _bc_pair(_pad8(bytes([0xFE, 0x08])), _pad8(bytes([0xFE, 0x08])))
    bad_obj = _build_simple_obj(link_recs=_link_expr(581, 'Pump2_Run', bad_bc))
    (app / 'win00002.win').write_bytes(_build_synthetic_win(title='Alarms', objects_list=[bad_obj]))
    w1_before = (app / 'win00001.win').read_bytes()
    dch_before = (app / '00000001.dch').read_bytes()

    with pytest.raises(ValueError, match='Cannot safely rewrite'):
        bytecode.substitute_tags_in_project(app, {'Pump2_Run': 'Pump1_Run'})

    # Because win00002 failed in staging phase, win00001.win & 00000001.dch remain 100% untouched!
    assert (app / 'win00001.win').read_bytes() == w1_before
    assert (app / '00000001.dch').read_bytes() == dch_before


def test_nested_group_and_smartsymbol_and_standalone_disambiguation():
    tags = _sample_tag_by_name()

    # S2 prefix AND expression: 0x23 0x26(20, 0x28) 0x26(20, 0x29) 0x08
    s1_and = _pad8(
        struct.pack('<BHH', 0x26, 20, 0x28)
        + bytes([0x07]) + b' \x00' + bytes([0x23, 0x07]) + b' \x00'
        + struct.pack('<BHH', 0x26, 20, 0x29)
        + bytes([0x08])
    )
    s2_and = _pad8(
        bytes([0x23])
        + struct.pack('<BHH', 0x26, 20, 0x28)
        + struct.pack('<BHH', 0x26, 20, 0x29)
        + bytes([0x08])
    )
    # Standalone auto-detection MUST cleanly identify S1 vs S2 with exact offsets!
    i1 = bytecode.inspect_bytecode_tag_refs(0x802B, s1_and)
    i2 = bytecode.inspect_bytecode_tag_refs(0x802B, s2_and)
    assert i1['supported'] and i1['stream_kind'] == 'tokenized'
    assert i2['supported'] and i2['stream_kind'] == 'pcode'
    assert [(r['tag_id'], r['dotfield']) for r in i1['tag_refs']] == [(20, 0x28), (20, 0x29)]
    assert [(r['tag_id'], r['dotfield']) for r in i2['tag_refs']] == [(20, 0x28), (20, 0x29)]

    # Build a Group (0x2B..0x2E) containing a child object with the AND link!
    child_obj = _build_simple_obj(
        link_recs=_link_expr(581, 'Tank_Level.02 AND Tank_Level.03', _bc_pair(s1_and, s2_and)),
    )
    group_bytes = (
        tlv.build_record(0x002B).to_bytes()
        + tlv.build_record(0x002D, tlv.encode_u32(4)).to_bytes()
        + child_obj
        + tlv.build_record(0x002E).to_bytes()
    )
    win_bytes = _build_synthetic_win(objects_list=[group_bytes])

    sub_bytes, info = bytecode.substitute_tags_in_win_bytes(win_bytes, {'Tank_Level': 'Tank2_Level'}, tags)
    assert info['text_replacements'] == 2
    assert info['bytecode_replacements'] == 4
    assert info['touched_objects'] == [0]
    doc = winobjects.parse_win(sub_bytes)
    assert doc.objects[0].children[0].links[0]['expression'] == 'Tank2_Level.02 AND Tank2_Level.03'


def test_substitute_tags_in_ksc_nmd_oes_and_project_filters(tmp_path: Path):
    tags = _sample_tag_by_name()

    # .ksc Key script (0x10D)
    ksc_raw = tlv.serialize([
        tlv.build_record(0x0106),
        tlv.build_record(0x010D, tlv.encode_tlv_text('Pump1_Run = Pump1_Run;')),
        *_bc_pair(_s1_tag_assign(10, 10), _s2_tag_assign(10, 10)),
        tlv.build_record(0x0107),
        tlv.build_record(0x0000),
    ])
    ksc_sub, ksc_info = bytecode.substitute_tags_in_script_bytes(ksc_raw, {'Pump1_Run': 'Pump2_Run'}, tags)
    assert ksc_info['text_replacements'] == 2 and ksc_info['bytecode_replacements'] == 4
    assert binscripts.key(list(binscripts.records(ksc_sub)))['on_key_down'] == 'Pump2_Run = Pump2_Run;'

    # .nmd QuickFunction (0x11B) with by-ref 0x41 mode 0x000B integer tag
    nmd_s1 = _pad8(
        bytes([0x40]) + b'SQLConnect\x00' + bytes([0x0A])
        + struct.pack('<BH', 0x06, 20) + bytes([0x0B, 0x09, 0x08])
    )
    nmd_s2 = _pad8(
        _s2_dll_call('WWSQL', 'SQLConnect', [(0x000B, 0x0002, _byref_arg_body(20, 0, 4))])
        + bytes([0x08, 0x5A])
    )
    nmd_raw = tlv.serialize([
        tlv.build_record(0x0118),
        tlv.build_record(0x011F, tlv.encode_tlv_text('ConnectDb')),
        tlv.build_record(0x011B, tlv.encode_tlv_text('SQLConnect(Tank_Level);')),
        *_bc_pair(nmd_s1, nmd_s2),
        tlv.build_record(0x011C),
        tlv.build_record(0x0000),
    ])
    nmd_sub, nmd_info = bytecode.substitute_tags_in_script_bytes(nmd_raw, {'Tank_Level': 'Tank2_Level'}, tags)
    assert nmd_info['text_replacements'] == 1 and nmd_info['bytecode_replacements'] == 2
    assert binscripts.quickfunction(list(binscripts.records(nmd_sub)))['script'] == 'SQLConnect(Tank2_Level);'

    # .oes ActiveX Event script (0x12D)
    oes_s1 = _pad8(
        struct.pack('<BH', 0x06, 40) + bytes([0x05, 0x65]) + b'.Value\x00'
        + bytes([0x0A, 0x0C, 0x00, 0x0B, 0x09, 0x08])
    )
    oes_s2 = _pad8(
        bytes([0x05, 0x06, 0x04]) + struct.pack('<H', 40)
        + bytes([0x48, 0x04, 0x65, 0x0B, 0x01]) + b'.Value\x00'
        + bytes([0x49, 0x01, 0x01, 0x0C, 0x00, 0x4A, 0x08, 0x5A])
    )
    oes_raw = tlv.serialize([
        tlv.build_record(0x0126),
        tlv.build_record(0x0129, tlv.encode_tlv_text('Grid1')),
        tlv.build_record(0x012D, tlv.encode_tlv_text('Batch_Code = #ThisControl.Value(0);')),
        *_bc_pair(oes_s1, oes_s2),
        tlv.build_record(0x012E),
        tlv.build_record(0x0000),
    ])
    oes_sub, oes_info = bytecode.substitute_tags_in_script_bytes(oes_raw, {'Batch_Code': 'Batch2_Code'}, tags)
    assert oes_info['text_replacements'] == 1 and oes_info['bytecode_replacements'] == 2
    assert binscripts.activex(list(binscripts.records(oes_sub)))['script'] == 'Batch2_Code = #ThisControl.Value(0);'

    # Project filtering: windows=['WinA'], include_scripts=False leaves WinB and scripts untouched
    app = tmp_path / 'proj_filter'
    app.mkdir()
    (app / 'tagname.x').write_bytes(_build_synthetic_tagname_x(list(tags.values())))
    winfiles.write_index_file(app, [(1, 'WinA'), (2, 'WinB')])
    obj_a = _build_simple_obj(link_recs=_link_expr(581, 'Pump1_Run', _bc_pair(_s1_expr_tag(10), _s2_expr_tag(10))))
    (app / 'win00001.win').write_bytes(_build_synthetic_win(title='WinA', objects_list=[obj_a]))
    (app / 'win00002.win').write_bytes(_build_synthetic_win(title='WinB', objects_list=[obj_a]))
    (app / '00000001.ksc').write_bytes(ksc_raw)
    win2_before = (app / 'win00002.win').read_bytes()

    res = bytecode.substitute_tags_in_project(app, {'Pump1_Run': 'Pump2_Run'}, windows=['WinA'], include_scripts=False)
    assert res['files_scanned'] == 1
    assert res['files_modified'] == 1
    assert (app / 'win00002.win').read_bytes() == win2_before
    assert (app / '00000001.ksc').read_bytes() == ksc_raw


def test_bytecode_has_zero_dependency_on_objects_or_engineering():
    """Verify bytecode.py (and its transitive internal imports) never imports objects or engineering."""
    import ast
    import inspect

    pkg_dir = Path(inspect.getfile(bytecode)).resolve().parent

    def _internal_imports(mod_name: str) -> set[str]:
        path = pkg_dir / f'{mod_name}.py'
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    if node.module:
                        deps.add(node.module.split('.', 1)[0])
                    else:
                        for alias in node.names:
                            deps.add(alias.name.split('.', 1)[0])
                elif node.module and node.module.startswith('windowsmaker_mcp.'):
                    deps.add(node.module.split('.', 2)[1])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith('windowsmaker_mcp.'):
                        deps.add(alias.name.split('.', 2)[1])
        return deps

    visited: set[str] = set()
    stack = ['bytecode']
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        for dep in _internal_imports(cur):
            if (pkg_dir / f'{dep}.py').is_file():
                stack.append(dep)

    assert 'objects' not in visited
    assert 'engineering' not in visited
    assert 'windows' not in _internal_imports('winfiles')


def test_real_intouch_2017_opcodes_and_nonzero_pcode_tag_tail():
    """Verify real 17.3 patterns: 0x25 NOT, 0x33 Ack, 0x2F ShowHome, unary 0x04, and non-zero 0x06 tail."""
    # 1. Stream 2 tag read with non-zero heap tail (e.g. 0xF800) must rewrite tag_id and preserve tail bytes.
    s2_nonzero_tail = struct.pack('<BHHB', 0x06, 0x0017, 0xF800, 0x08)
    rewritten, count = bytecode.rewrite_bytecode_tag_ids(0x802B, s2_nonzero_tail, {0x0017: 0x0024}, stream_kind='pcode')
    assert count == 1
    assert rewritten == struct.pack('<BHHB', 0x06, 0x0024, 0xF800, 0x08)

    # 2. Stream 1 & Stream 2 logical NOT (0x25)
    s1_not = struct.pack('<BBHB', 0x25, 0x06, 0x0018, 0x08)
    s2_not = struct.pack('<BBHHB', 0x25, 0x06, 0x0018, 0x1400, 0x08)
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s1_not, stream_kind='tokenized')['unique_tag_ids'] == [0x0018]
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s2_not, stream_kind='pcode')['unique_tag_ids'] == [0x0018]

    # 3. Ack <tag>; (0x33) — direct u16 tag_id in Stream 2
    s1_ack = struct.pack('<BBHBB', 0x33, 0x06, 0x002A, 0x09, 0x08)
    s2_ack = struct.pack('<BHB', 0x33, 0x002A, 0x08)
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s1_ack, stream_kind='tokenized')['unique_tag_ids'] == [0x002A]
    r_ack, cnt_ack = bytecode.rewrite_bytecode_tag_ids(0x802B, s2_ack, {0x002A: 0x0030}, stream_kind='pcode')
    assert cnt_ack == 1 and r_ack == struct.pack('<BHB', 0x33, 0x0030, 0x08)

    # 4. ShowHome; (0x2F) — 0 operands in both streams
    s1_home = bytes([0x2F, 0x09, 0x08])
    s2_home = bytes([0x2F, 0x08])
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s1_home, stream_kind='tokenized')['supported'] is True
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s2_home, stream_kind='pcode')['supported'] is True

    # 5. Unary minus (0x04) in Stream 1 after '=' (0x05)
    s1_unary_minus = struct.pack('<BHB', 0x06, 0x0010, 0x05) + bytes([0x04, 0x0D, 1, 0, 0, 0, ord('1'), 0, 0x09, 0x08])
    assert bytecode.inspect_bytecode_tag_refs(0x802B, s1_unary_minus, stream_kind='tokenized')['unique_tag_ids'] == [0x0010]


def test_decode_and_rewrite_native_0x35_unary_0x10_and_for_0x42():
    """Verify 17.3 opcodes 0x35 (Text/StringToIntg/StringToReal), 0x10 (unary -), and 0x42 (FOR)."""
    # 1. Native built-in 0x35 (StringToIntg tag_id=0x0028)
    s1_35 = struct.pack('<BHB', 0x35, 0x0005, 0x0A) + struct.pack('<BH', 0x06, 0x0028) + b'\x0B\x08'
    s2_35 = struct.pack('<BHH', 0x35, 0x0005, 1) + struct.pack('<BHH', 0x06, 0x0028, 0) + b'\x08'
    r1, c1 = bytecode.rewrite_bytecode_tag_ids(0x802B, s1_35, {0x0028: 0x0029}, stream_kind='tokenized')
    r2, c2 = bytecode.rewrite_bytecode_tag_ids(0x802B, s2_35, {0x0028: 0x0029}, stream_kind='pcode')
    assert c1 == 1 and c2 == 1
    assert bytecode.inspect_bytecode_tag_refs(0x802B, r1, stream_kind='tokenized')['unique_tag_ids'] == [0x0029]
    assert bytecode.inspect_bytecode_tag_refs(0x802B, r2, stream_kind='pcode')['unique_tag_ids'] == [0x0029]

    # 2. Stream 2 unary minus 0x10 on tag
    s2_neg = b'\x10' + struct.pack('<BHHB', 0x06, 0x0020, 0, 0x08)
    rn, cn = bytecode.rewrite_bytecode_tag_ids(0x802B, s2_neg, {0x0020: 0x0021}, stream_kind='pcode')
    assert cn == 1 and rn == b'\x10' + struct.pack('<BHHB', 0x06, 0x0021, 0, 0x08)

    # 3. FOR ... TO ... NEXT (0x42/0x43/0x45) with tag counter, end tag, and body tag
    s1_for = (
        bytes([0x42]) + struct.pack('<BH', 0x06, 0x0014) + bytes([0x05, 0x0C, 0x01, 0x43])
        + struct.pack('<BH', 0x06, 0x0015)
        + struct.pack('<BH', 0x06, 0x0016) + bytes([0x05, 0x0C, 0x01, 0x09, 0x45, 0x09, 0x08])
    )
    body = b'\x05\x06\x01' + struct.pack('<H', 0x0016) + b'\x0C\x01\x08'
    s2_for = (
        b'\x42\x05\x06\x02' + struct.pack('<H', 0x0014) + b'\x16\x0C\x01'
        + struct.pack('<BHH', 0x06, 0x0015, 0)
        + b'\x00' + struct.pack('<H', len(body)) + body + b'\x08\x5A'
    )
    rf1, cf1 = bytecode.rewrite_bytecode_tag_ids(0x802B, s1_for, {0x0014: 0x0024, 0x0015: 0x0025, 0x0016: 0x0026}, stream_kind='tokenized')
    rf2, cf2 = bytecode.rewrite_bytecode_tag_ids(0x802B, s2_for, {0x0014: 0x0024, 0x0015: 0x0025, 0x0016: 0x0026}, stream_kind='pcode')
    assert cf1 == 3 and cf2 == 3
    assert bytecode.inspect_bytecode_tag_refs(0x802B, rf1, stream_kind='tokenized')['unique_tag_ids'] == [0x0024, 0x0025, 0x0026]
    assert bytecode.inspect_bytecode_tag_refs(0x802B, rf2, stream_kind='pcode')['unique_tag_ids'] == [0x0024, 0x0025, 0x0026]

    # 4. Corrupted FOR body_len or non-zero STEP flag must fail safely
    bad_step = s2_for.replace(b'\x00' + struct.pack('<H', len(body)), b'\x01' + struct.pack('<H', len(body)), 1)
    assert bytecode.inspect_bytecode_tag_refs(0x802B, bad_step, stream_kind='pcode')['supported'] is False
    bad_len = s2_for.replace(b'\x00' + struct.pack('<H', len(body)), b'\x00' + struct.pack('<H', len(body) + 1), 1)
    assert bytecode.inspect_bytecode_tag_refs(0x802B, bad_len, stream_kind='pcode')['supported'] is False
