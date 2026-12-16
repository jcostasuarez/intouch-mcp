"""Tests for Wizard/ActiveX/WinControl metadata decoding, RealTimeTrend styling/pens, geometry sync, and ActiveX copy guard."""
from __future__ import annotations

import struct

import pytest

from windowsmaker_mcp import bytecode, qscript, tlv, winobjects as wo


# ------------------------------------------------------------------ synthetic binary builders


def _rec(rid: int, payload: bytes | None = None) -> bytes:
    return tlv.build_record(rid, payload).to_bytes()


def _u32(val: int) -> bytes:
    return struct.pack('<I', val)


def _i32(val: int) -> bytes:
    return struct.pack('<i', val)


def _cp1252(text: str) -> bytes:
    return text.encode('cp1252') + b'\x00'


def _colorref(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)


def _logfont_bytes(face: str = 'Arial', height: int = -14) -> bytes:
    face_b = face.encode('cp1252')[:31].ljust(32, b'\x00')
    return struct.pack('<lllllBBBBBBBB', height, 0, 0, 0, 400, 0, 0, 0, 0, 0, 0, 0, 34) + face_b


def _wizard_prop(name: str, prop_type: int = 3, data_len: int = 0, inline_val: int = 0) -> bytes:
    buf = bytearray(56)
    name_b = name.encode('cp1252')[:31]
    buf[8:8 + len(name_b)] = name_b
    buf[41] = prop_type
    struct.pack_into('<II', buf, 44, data_len, inline_val)
    return _rec(wo.RID_WIZARD_PROP, bytes(buf))


def _wizard_hdr(kind: str) -> bytes:
    buf = bytearray(172)
    kb = kind.encode('cp1252')[:31]
    buf[0:len(kb)] = kb
    return _rec(wo.RID_WIZARD_HEADER, bytes(buf))


def _guid_le_bytes(d1: int, d2: int, d3: int, tail_hex: str) -> bytes:
    return struct.pack('<IHH', d1, d2, d3) + bytes.fromhex(tail_hex)


def _build_activex_ocxgot_obj(
    bbox: tuple[int, int, int, int] = (100, 50, 700, 350),
    *,
    rect16: tuple[int, int, int, int] | None = None,
    instance_name: str = 'AlarmViewerCtrl1',
    base_class: str = 'AlarmViewerCtrl',
    clsid_str: str = '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}',
    clsid_bytes: bytes | None = None,
    ole2_tail: bytes = b'\xAA\xBB\xCC\xDD' * 16,
) -> bytes:
    l, t, r, b = bbox
    rl, rt, rr, rb = rect16 if rect16 is not None else bbox
    if clsid_bytes is None:
        clsid_bytes = _guid_le_bytes(0x2F19F8AD, 0x75E6, 0x4828, 'B1C12857E4FAF9CE')

    got_payload = bytearray(0x109)
    struct.pack_into('<6I', got_payload, 0, 1, 0, 0x00FFFFFF, 0, 0, 2)
    struct.pack_into('<4h', got_payload, wo.GOT_RECT16_OFFSET, rl, rt, rr, rb)
    iname_b = instance_name.encode('ascii') + b'\x00'
    got_payload[wo.GOT_NAME_OFFSET:wo.GOT_NAME_OFFSET + len(iname_b)] = iname_b
    got_payload[0xE5:0xE5 + len(wo.GOT_OCX_ITEM_MARKER)] = wo.GOT_OCX_ITEM_MARKER
    got_payload[wo.GOT_CLSID_OFFSET:wo.GOT_CLSID_OFFSET + 16] = clsid_bytes
    got_payload += wo.OLE2_MAGIC + ole2_tail
    got_blob = struct.pack('<II', wo.GOT_MAGIC, len(got_payload)) + bytes(got_payload)

    child = (
        _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_OBJ_FLAGS, b'\x00')
        + _rec(wo.RID_OBJ_TYPE, _u32(21))
        + _rec(wo.RID_BBOX, struct.pack('<4i', l, t, r, b))
        + _rec(wo.RID_CONTROL_START)
        + _rec(wo.RID_CONTROL_META, _u32(3))
        + _rec(wo.RID_CONTROL_KIND, _cp1252('ocxgot'))
        + got_blob
        + _rec(wo.RID_OBJ_END)
    )
    parent_body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(20)),
        _rec(wo.RID_WIZARD_BBOX, struct.pack('<4i', l, t, r, b)),
        _wizard_hdr('OCXGOT'),
        _wizard_prop('wcCLSID', 3, len(clsid_str) + 1),
        _rec(wo.RID_WIZARD_PROP_DATA, _cp1252(clsid_str)),
        _wizard_prop('wcBaseClassName', 3, len(base_class) + 1),
        _rec(wo.RID_WIZARD_PROP_DATA, _cp1252(base_class)),
        _wizard_prop('wcName', 3, len(instance_name) + 1),
        _rec(wo.RID_WIZARD_PROP_DATA, _cp1252(instance_name)),
        _wizard_prop('ww_font', 5, 60),
        _rec(wo.RID_WIZARD_PROP_DATA, _logfont_bytes('Times New Roman', -11)),
        _rec(wo.RID_WIZARD_PROPS_END),
        child,
    ])
    return _rec(wo.RID_SYMBOL_START) + parent_body + _rec(wo.RID_SYMBOL_END)


def _build_wincontrol_wc_obj(
    bbox: tuple[int, int, int, int] = (200, 100, 220, 120),
    *,
    rect16: tuple[int, int, int, int] | None = None,
    name: str = 'CheckBox_1',
    tagname: str = 'Pump_Run',
) -> bytes:
    l, t, r, b = bbox
    rl, rt, rr, rb = rect16 if rect16 is not None else bbox
    got_payload = bytearray(252)
    struct.pack_into('<I', got_payload, 0, 3)
    struct.pack_into('<4h', got_payload, wo.GOT_RECT16_OFFSET, rl, rt, rr, rb)
    nb = name.encode('ascii') + b'\x00'
    got_payload[wo.GOT_NAME_OFFSET:wo.GOT_NAME_OFFSET + len(nb)] = nb
    got_blob = struct.pack('<II', wo.GOT_MAGIC, len(got_payload)) + bytes(got_payload)

    child = (
        _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_OBJ_FLAGS, b'\x00')
        + _rec(wo.RID_OBJ_TYPE, _u32(18))
        + _rec(wo.RID_BBOX, struct.pack('<4i', l, t, r, b))
        + _rec(wo.RID_CONTROL_START)
        + _rec(wo.RID_CONTROL_META, _u32(3))
        + _rec(wo.RID_CONTROL_KIND, _cp1252('wc'))
        + got_blob
        + _rec(wo.RID_OBJ_END)
    )
    parent_body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(19)),
        _rec(wo.RID_WIZARD_BBOX, struct.pack('<4i', l, t, r, b)),
        _wizard_hdr('wc'),
        _wizard_prop('wcName', 3, len(name) + 1),
        _rec(wo.RID_WIZARD_PROP_DATA, _cp1252(name)),
        _wizard_prop('wcTagname', 6, 0),
        _rec(wo.RID_WIZARD_PROP_EXPR, _u32(1)),
        _rec(wo.RID_LINK_EXPR, _cp1252(tagname)),
        _rec(wo.RID_WIZARD_PROPS_END),
        child,
    ])
    return _rec(wo.RID_SYMBOL_START) + parent_body + _rec(wo.RID_SYMBOL_END)


def _build_wztrend_obj(
    bbox: tuple[int, int, int, int] = (50, 40, 850, 540),
    *,
    pens: list[str] = ('Tag1', 'Tag2', '', '', 'Tag5', '', '', ''),
    hist_trend: str = 'HistTrend',
    pen_scale: str = 'HistTrendPenScale',
) -> bytes:
    l, t, r, b = bbox
    all_pens_buf = bytearray(wo.WZTREND_ALLPENS_SIZE)
    for idx, pname in enumerate(pens[:8]):
        enc = pname.encode('cp1252')[:wo.WZTREND_ALLPENS_SLOT_SIZE - 1]
        off = idx * wo.WZTREND_ALLPENS_SLOT_SIZE
        all_pens_buf[off:off + len(enc)] = enc

    ht_child = (
        _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(16))
        + _rec(wo.RID_BBOX, struct.pack('<4i', l + 20, t + 20, r - 20, b - 20))
        + _rec(wo.RID_TREND_BG_COLOR, _u32(_colorref(255, 255, 255)))
        + _rec(wo.RID_TREND_BORDER_COLOR, _u32(_colorref(0, 0, 0)))
        + _rec(wo.RID_LINK_TAG, _cp1252(hist_trend))
        + _rec(wo.RID_DIRECT_TAG_ID, _u32(1061))
        + _rec(wo.RID_OBJ_END)
    )
    parent_body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(19)),
        _rec(wo.RID_WIZARD_BBOX, struct.pack('<4i', l, t, r, b)),
        _wizard_hdr('wztrend'),
        _wizard_prop('allPens', 4, len(all_pens_buf)),
        _rec(wo.RID_WIZARD_PROP_DATA, bytes(all_pens_buf)),
        _wizard_prop('penScale', 6, 0),
        _rec(wo.RID_WIZARD_PROP_EXPR, _u32(1)),
        _rec(wo.RID_LINK_EXPR, _cp1252(pen_scale)),
        _wizard_prop('histTrend', 6, 0),
        _rec(wo.RID_WIZARD_PROP_EXPR, _u32(1)),
        _rec(wo.RID_LINK_EXPR, _cp1252(hist_trend)),
        _rec(wo.RID_WIZARD_PROPS_END),
        ht_child,
    ])
    return _rec(wo.RID_SYMBOL_START) + parent_body + _rec(wo.RID_SYMBOL_END)


def _sample_tags() -> dict[str, dict]:
    return {
        'temp_sp': {'name': 'Temp_SP', 'id': 301, 'type': 'MemoryReal'},
        'speed_pv': {'name': 'Speed_PV', 'id': 302, 'type': 'IOReal'},
        'current_m1': {'name': 'Current_M1', 'id': 303, 'type': 'IOReal'},
        'pressure_pv': {'name': 'Pressure_PV', 'id': 304, 'type': 'IOReal'},
        'pump_run': {'name': 'Pump_Run', 'id': 101, 'type': 'MemoryDisc'},
    }


def _build_realtimetrend_obj(
    bbox: tuple[int, int, int, int] = (100, 120, 700, 420),
    *,
    pen_exprs: tuple[str | None, str | None, str | None, str | None] = ('Temp_SP / 10', 'Speed_PV', None, None),
    tags: dict[str, dict] | None = None,
) -> bytes:
    l, t, r, b = bbox
    tags = tags or _sample_tags()
    pen_colors = (_colorref(0, 186, 0), _colorref(0, 0, 186), _colorref(255, 0, 0), _colorref(255, 128, 0))
    parts: list[bytes] = [
        _rec(wo.RID_OBJ_FLAGS, b'\x00'),
        _rec(wo.RID_OBJ_TYPE, _u32(14)),
        _rec(wo.RID_BBOX, struct.pack('<4i', l, t, r, b)),
        _rec(0x003B),
        _rec(wo.RID_RT_TREND_BG_COLOR, _u32(_colorref(255, 255, 255))),
        _rec(wo.RID_RT_TREND_BORDER_COLOR, _u32(_colorref(0, 0, 0))),
        *(_rec(rid, _u32(_colorref(186, 186, 0))) for rid in wo.RID_RT_TREND_GRID_COLORS),
        _rec(wo.RID_RT_TREND_H_DIVS, _u32(4)),
        _rec(wo.RID_RT_TREND_V_DIVS, _u32(4)),
        _rec(wo.RID_RT_TREND_MIN_RANGE, struct.pack('<d', 0.0)),
        _rec(wo.RID_RT_TREND_MAX_RANGE, struct.pack('<d', 150.0)),
    ]
    for idx, expr in enumerate(pen_exprs):
        if expr:
            comp = qscript.compile_expression(expr, tags, expected_type='real')
            parts.append(_rec(wo.RID_RT_TREND_PEN_ENABLED, _u32(1)))
            parts.append(_rec(wo.RID_LINK_EXPR, _cp1252(expr)))
            parts.extend(rec.to_bytes() for rec in comp.to_tlv_records())
        else:
            parts.append(_rec(wo.RID_RT_TREND_PEN_ENABLED, _u32(0)))
        parts.append(_rec(wo.RID_RT_TREND_PEN_WIDTH, _u32(2)))
        parts.append(_rec(wo.RID_RT_TREND_PEN_COLOR, _u32(pen_colors[idx])))
    parts.append(_rec(wo.RID_RT_TREND_FONT, _logfont_bytes('Arial', -18)))
    parts.append(_rec(0x0041))
    return _rec(wo.RID_OBJ_START) + b''.join(parts) + _rec(wo.RID_OBJ_END)


def _rect_obj(l: int, t: int, r: int, b: int) -> bytes:
    return (
        _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(9))
        + _rec(wo.RID_BBOX, struct.pack('<4i', l, t, r, b))
        + _rec(wo.RID_OBJ_END)
    )


def _build_win(title: str, objects: list[bytes]) -> bytes:
    hdr = b''.join([
        _rec(wo.RID_FORMAT_VERSION, _u32(2160)),
        _rec(wo.RID_TITLE, _cp1252(title)),
        _rec(wo.RID_WIN_WIDTH, _i32(1920)),
        _rec(wo.RID_WIN_HEIGHT, _i32(1080)),
        _rec(wo.RID_SCREEN_WIDTH, _i32(1920)),
        _rec(wo.RID_SCREEN_HEIGHT, _i32(1080)),
    ])
    return hdr + b''.join(objects) + _rec(wo.RID_OBJECTS_END) + _rec(wo.RID_EOF)


# ------------------------------------------------------------------ 1. Wizard & ActiveX metadata


def test_wizard_and_activex_metadata_decoding_and_minimal_guard():
    # Minimal SmartSymbol without 0x0111/0x0112 must yield wizard=None
    minimal_ss = (
        _rec(wo.RID_SYMBOL_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(19))
        + _rect_obj(0, 0, 50, 50)
        + _rec(wo.RID_SYMBOL_END)
    )
    # Short synthetic ActiveX without COcxItem / OLE2 must not fabricate a CLSID
    short_got = struct.pack('<II', wo.GOT_MAGIC, 16) + (b'\xDE\xAD\xBE\xEF' * 4)
    minimal_ax = (
        _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(21))
        + _rec(wo.RID_BBOX, struct.pack('<4i', 10, 10, 100, 100))
        + _rec(wo.RID_CONTROL_KIND, _cp1252('ocxgot'))
        + short_got
        + _rec(wo.RID_OBJ_END)
    )
    raw = _build_win('MetaWin', [
        _build_activex_ocxgot_obj((100, 50, 700, 350)),
        _build_wincontrol_wc_obj((200, 100, 220, 120), name='CheckBox_4', tagname='Pump_Run'),
        _build_wztrend_obj((50, 40, 850, 540)),
        minimal_ss,
        minimal_ax,
    ])
    doc = wo.parse_win(raw)
    assert wo.serialize_win(doc) == raw

    # 0: OCXGOT parent + ActiveX child
    ocx_parent = doc.objects[0]
    assert ocx_parent.wizard is not None
    assert ocx_parent.wizard['kind'] == 'OCXGOT'
    assert ocx_parent.wizard['clsid'] == '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'
    assert ocx_parent.wizard['base_class'] == 'AlarmViewerCtrl'
    assert ocx_parent.wizard['control_name'] == 'AlarmViewerCtrl1'
    assert ocx_parent.wizard['bbox'] == [100, 50, 700, 350]
    d0 = ocx_parent.to_dict(index=0)
    assert d0['wizard']['clsid'] == '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'
    assert d0['properties']['Wizard Kind'] == 'OCXGOT'
    assert d0['properties']['Object Name'] == 'AlarmViewerCtrl1'

    ax_child = ocx_parent.children[0]
    assert ax_child.activex is not None
    assert ax_child.activex['control_kind'] == 'ocxgot'
    assert ax_child.activex['rect16'] == [100, 50, 700, 350]
    assert ax_child.activex['instance_name'] == 'AlarmViewerCtrl1'
    assert ax_child.activex['has_ocx_item'] is True
    assert ax_child.activex['clsid'] == '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'
    assert ax_child.activex['has_ole2_storage'] is True
    assert ax_child.activex['ole2_offset'] == 0x109
    assert d0['children'][0]['activex'] == ax_child.activex

    # 1: wc WinControl parent
    wc_parent = doc.objects[1]
    assert wc_parent.wizard is not None
    assert wc_parent.wizard['kind'] == 'wc'
    assert wc_parent.wizard['control_name'] == 'CheckBox_4'
    assert wc_parent.wizard['tagname'] == 'Pump_Run'

    # 2: wztrend parent
    wz = doc.objects[2]
    assert wz.wizard is not None
    assert wz.wizard['kind'] == 'wztrend'
    assert wz.wizard['hist_trend'] == 'HistTrend'
    assert wz.wizard['pen_scale'] == 'HistTrendPenScale'
    assert wz.wizard['all_pens'] == ['Tag1', 'Tag2', '', '', 'Tag5', '', '', '']

    # 3: minimal SmartSymbol -> wizard is None
    assert doc.objects[3].wizard is None
    assert 'wizard' not in doc.objects[3].to_dict(index=3)

    # 4: minimal ActiveX -> safe metadata without bogus CLSID
    ax_min = doc.objects[4].activex
    assert ax_min is not None
    assert ax_min['has_ocx_item'] is False
    assert ax_min['has_ole2_storage'] is False
    assert 'clsid' not in ax_min


# ------------------------------------------------------------------ 2. RealTimeTrend decoding & styling


def test_realtimetrend_decode_and_style_object():
    raw = _build_win('RTWin', [_build_realtimetrend_obj()])
    doc = wo.parse_win(raw)
    assert wo.serialize_win(doc) == raw

    rt = doc.objects[0]
    tr = rt.trend
    assert tr is not None
    assert tr['kind'] == 'RealTimeTrend'
    assert tr['bg_color'] == '#FFFFFF'
    assert tr['border_color'] == '#000000'
    assert tr['grid_colors'] == ['#BABA00'] * 4
    assert tr['h_divisions'] == 4
    assert tr['v_divisions'] == 4
    assert tr['min_range'] == 0.0
    assert tr['max_range'] == 150.0
    assert tr['font']['face_name'] == 'Arial'
    assert len(tr['pens']) == 4
    assert tr['pens'][0] == {'pen': 1, 'enabled': True, 'expression': 'Temp_SP / 10', 'width': 2, 'color': '#00BA00'}
    assert tr['pens'][1] == {'pen': 2, 'enabled': True, 'expression': 'Speed_PV', 'width': 2, 'color': '#0000BA'}
    assert tr['pens'][2] == {'pen': 3, 'enabled': False, 'expression': None, 'width': 2, 'color': '#FF0000'}
    assert rt.to_dict(index=0)['trend'] == tr

    # Style bg, border, grid, pen colors & widths
    styled, res = wo.apply_object_ops_bytes(
        raw,
        [{
            'op': 'style_object',
            'object_index': 0,
            'trend_bg_color': '#0F172A',
            'trend_border_color': '#334155',
            'trend_grid_color': '#475569',
            'pen_colors': {1: '#22C55E', 4: '#38BDF8'},
            'pen_widths': {1: 3, 2: 4},
        }],
    )
    assert res['changed'] is True
    sdoc = wo.parse_win(styled)
    str_tr = sdoc.objects[0].trend
    assert str_tr is not None
    assert str_tr['bg_color'] == '#0F172A'
    assert str_tr['border_color'] == '#334155'
    assert str_tr['grid_colors'] == ['#475569'] * 4
    assert str_tr['pens'][0]['color'] == '#22C55E'
    assert str_tr['pens'][0]['width'] == 3
    assert str_tr['pens'][1]['width'] == 4
    assert str_tr['pens'][3]['color'] == '#38BDF8'
    # Expressions untouched!
    assert str_tr['pens'][0]['expression'] == 'Temp_SP / 10'
    assert str_tr['pens'][1]['expression'] == 'Speed_PV'

    # Pen 5 rejected on RealTimeTrend (max 4 pens)
    with pytest.raises(ValueError, match=r'1\.\.4'):
        wo.apply_object_ops_bytes(raw, [{'op': 'style_object', 'object_index': 0, 'pen_colors': {5: '#FF0000'}}])
    with pytest.raises(ValueError, match=r'1\.\.4'):
        wo.apply_object_ops_bytes(raw, [{'op': 'style_object', 'object_index': 0, 'pen_widths': {5: 2}}])


# ------------------------------------------------------------------ 3. Geometry bug fix (0x0115 + GOT RECT16)


def test_geometry_updates_0x0115_and_matching_got_rect16_only():
    ole2_tail = bytes(range(64))
    raw = _build_win('GeomControls', [
        _build_activex_ocxgot_obj((100, 50, 700, 350), ole2_tail=ole2_tail),
        _build_wincontrol_wc_obj((200, 100, 220, 120), rect16=(200, 100, 220, 120)),
        _build_wincontrol_wc_obj((300, 100, 320, 120), rect16=(295, 95, 315, 115)),  # mismatched RECT16
    ])
    orig_doc = wo.parse_win(raw)
    orig_ax_got = orig_doc.objects[0].children[0].blobs[0].raw
    orig_wc_mismatch_got = orig_doc.objects[2].children[0].blobs[0].raw

    moved, _ = wo.apply_object_ops_bytes(
        raw,
        [
            {'op': 'move_resize_object', 'object_index': 0, 'x': 120, 'y': 80, 'width': 800, 'height': 400},
            {'op': 'move_resize_object', 'object_index': 1, 'dx': 15, 'dy': 25},
            {'op': 'move_resize_object', 'object_index': 2, 'dx': 10, 'dy': 20},
        ],
    )
    doc = wo.parse_win(moved)

    # 0: ActiveX OCXGOT resized -> 0x0115, child 0x0037, and GOT RECT16 all updated; all other GOT/OLE2 bytes identical!
    ax_p = doc.objects[0]
    ax_c = ax_p.children[0]
    assert ax_p.wizard['bbox'] == [120, 80, 920, 480]
    assert ax_c.raw_bbox == (120, 80, 920, 480)
    assert ax_c.activex['rect16'] == [120, 80, 920, 480]
    new_ax_got = ax_c.blobs[0].raw
    r_off = 8 + wo.GOT_RECT16_OFFSET
    assert new_ax_got[:r_off] == orig_ax_got[:r_off]
    assert new_ax_got[r_off + 8:] == orig_ax_got[r_off + 8:]

    # 1: wc with matching RECT16 -> updated in lockstep
    wc1_p = doc.objects[1]
    wc1_c = wc1_p.children[0]
    assert wc1_p.wizard['bbox'] == [215, 125, 235, 145]
    assert wc1_c.raw_bbox == (215, 125, 235, 145)
    assert struct.unpack_from('<4h', wc1_c.blobs[0].raw, r_off) == (215, 125, 235, 145)

    # 2: wc with mismatched RECT16 -> 0x0115 and 0x0037 updated, GOT blob 100% untouched byte-for-byte!
    wc2_p = doc.objects[2]
    wc2_c = wc2_p.children[0]
    assert wc2_p.wizard['bbox'] == [310, 120, 330, 140]
    assert wc2_c.raw_bbox == (310, 120, 330, 140)
    assert wc2_c.blobs[0].raw == orig_wc_mismatch_got

    # Out-of-int16 range for matching RECT16 rejected cleanly
    with pytest.raises(ValueError, match='16-bit'):
        wo.apply_object_ops_bytes(raw, [{'op': 'move_resize_object', 'object_index': 0, 'x': 40000}])


# ------------------------------------------------------------------ 4. ActiveX copy safety guard


def test_activex_duplicate_and_copy_refused_while_other_controls_allowed():
    ax_in_group = (
        _rec(wo.RID_GROUP_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(4))
        + _build_activex_ocxgot_obj((10, 10, 200, 100))
        + _rec(wo.RID_GROUP_END)
    )
    src_raw = _build_win('Source', [
        _build_activex_ocxgot_obj((100, 50, 700, 350)),  # 0: OCXGOT (20 -> 21)
        ax_in_group,                                      # 1: Group containing ActiveX
        _build_wincontrol_wc_obj((200, 100, 220, 120)),   # 2: wc WinControl (allowed)
        _build_realtimetrend_obj((10, 200, 400, 400)),    # 3: RealTimeTrend (allowed)
    ])
    dst_raw = _build_win('Target', [_rect_obj(0, 0, 50, 50)])
    src_doc = wo.parse_win(src_raw)
    source_docs = {'source': src_doc}

    # duplicate_object refuses OCXGOT and nested ActiveX in Group
    for idx in (0, 1):
        with pytest.raises(ValueError, match='ActiveX'):
            wo.apply_object_ops_bytes(src_raw, [{'op': 'duplicate_object', 'object_index': idx, 'dx': 10}])

    # copy_object refuses OCXGOT and nested ActiveX in Group
    for idx in (0, 1):
        with pytest.raises(ValueError, match='ActiveX'):
            wo.apply_object_ops_bytes(
                dst_raw,
                [{'op': 'copy_object', 'source_window': 'Source', 'source_index': idx, 'dx': 10}],
                source_docs=source_docs,
            )

    # Non-ActiveX WinControl (wc) and RealTimeTrend copy & duplicate cleanly
    copied, res = wo.apply_object_ops_bytes(
        dst_raw,
        [
            {'op': 'copy_object', 'source_window': 'Source', 'source_index': 2, 'dx': 20, 'dy': 30},
            {'op': 'copy_object', 'source_window': 'Source', 'source_index': 3, 'x': 50, 'y': 50},
        ],
        source_docs=source_docs,
    )
    assert res['object_count_after'] == 3
    cdoc = wo.parse_win(copied)
    assert cdoc.objects[1].wizard['kind'] == 'wc'
    assert cdoc.objects[1].wizard['bbox'] == [220, 130, 240, 150]
    assert cdoc.objects[2].object_type == 'RealTimeTrend'
    assert cdoc.objects[2].location == {'x': 50, 'y': 50, 'width': 390, 'height': 200}


# ------------------------------------------------------------------ 5. Offline set_trend_pens


def test_set_trend_pens_realtimetrend_and_guards():
    tags = _sample_tags()
    raw = _build_win('PensWin', [
        _build_realtimetrend_obj((100, 120, 700, 420), tags=tags),
        _build_wztrend_obj((50, 40, 850, 540)),
        _rect_obj(0, 0, 50, 50),
    ])

    # Edit pen 1, disable pen 2 (via ''), enable pen 4, and verify bytecode & tag collection
    updated, summary = wo.apply_object_ops_bytes(
        raw,
        [{
            'op': 'set_trend_pens',
            'bbox': [100, 120, 600, 300],
            'pens': {
                1: 'Current_M1 / 10',
                2: '',
                '4': 'Pressure_PV * 2.5',
            },
        }],
        tag_by_name=tags,
        compile_expression=qscript.compile_expression,
    )
    assert summary['changed'] is True
    op_res = summary['results'][0]
    assert op_res['op'] == 'set_trend_pens'
    assert op_res['object_type'] == 'RealTimeTrend'
    assert op_res['before'] == {1: 'Temp_SP / 10', 2: 'Speed_PV', 4: None}
    assert op_res['after'] == {1: 'Current_M1 / 10', 2: None, 4: 'Pressure_PV * 2.5'}
    assert op_res['bytecode_records'] == 12  # 2 enabled pens x 6 TLV bytecode records

    doc = wo.parse_win(updated)
    rt = doc.objects[0]
    tr = rt.trend
    assert tr is not None
    assert tr['pens'][0] == {'pen': 1, 'enabled': True, 'expression': 'Current_M1 / 10', 'width': 2, 'color': '#00BA00'}
    assert tr['pens'][1] == {'pen': 2, 'enabled': False, 'expression': None, 'width': 2, 'color': '#0000BA'}
    assert tr['pens'][2] == {'pen': 3, 'enabled': False, 'expression': None, 'width': 2, 'color': '#FF0000'}
    assert tr['pens'][3] == {'pen': 4, 'enabled': True, 'expression': 'Pressure_PV * 2.5', 'width': 2, 'color': '#FF8000'}
    assert rt.collect_tags() == {'Current_M1', 'Pressure_PV'}

    # Verify every emitted 0x802B stream parses cleanly under bytecode verifier
    bc_payloads = [r.payload for r in rt._all_records(wo.RID_BYTECODE_B)]
    assert len(bc_payloads) == 4  # 2 pens x (S1 + S2)
    for i in range(0, len(bc_payloads), 2):
        assert bytecode.inspect_bytecode_tag_refs(0x802B, bc_payloads[i], stream_kind='tokenized')['supported']
        assert bytecode.inspect_bytecode_tag_refs(0x802B, bc_payloads[i + 1], stream_kind='pcode')['supported']

    # Disabling via None also works
    disabled, _ = wo.apply_object_ops_bytes(
        updated,
        [{'op': 'set_trend_pens', 'object_index': 0, 'pens': {1: None}}],
        tag_by_name=tags,
        compile_expression=qscript.compile_expression,
    )
    assert wo.parse_win(disabled).objects[0].trend['pens'][0]['enabled'] is False

    # Guard: HistTrend / wztrend refused because runtime pens live in tagname.x & retentiv.h
    with pytest.raises(ValueError, match=r'tagname\.x.*retentiv\.h'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_trend_pens', 'object_index': 1, 'pens': {1: 'Temp_SP'}}],
            tag_by_name=tags,
            compile_expression=qscript.compile_expression,
        )

    # Guard: non-trend object refused
    with pytest.raises(ValueError, match='RealTimeTrend'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_trend_pens', 'object_index': 2, 'pens': {1: 'Temp_SP'}}],
            tag_by_name=tags,
            compile_expression=qscript.compile_expression,
        )

    # Guard: invalid pen numbers & duplicate string/int keys refused
    for bad_pens in ({}, {0: 'Temp_SP'}, {5: 'Temp_SP'}, {1: 'Temp_SP', '1': 'Speed_PV'}, {True: 'Temp_SP'}):
        with pytest.raises(ValueError):
            wo.apply_object_ops_bytes(
                raw,
                [{'op': 'set_trend_pens', 'object_index': 0, 'pens': bad_pens}],
                tag_by_name=tags,
                compile_expression=qscript.compile_expression,
            )
