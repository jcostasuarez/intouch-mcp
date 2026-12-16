"""Tests for offline ArchestrA 0x01A2 parsing/editing, MappingTable.aaMap, and cross-window copy_object."""
from __future__ import annotations

import hashlib
from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import engineering as eng_module
from windowsmaker_mcp import tlv
from windowsmaker_mcp import winobjects as wo
from windowsmaker_mcp.workspace import Workspace


# ------------------------------------------------------------------ structured synthetic builders


def _rec(rid: int, payload: bytes | None = None) -> bytes:
    return tlv.build_record(rid, payload).to_bytes()


def _u32(val: int) -> bytes:
    return struct.pack('<I', val)


def _i32(val: int) -> bytes:
    return struct.pack('<i', val)


def _cp1252(text: str) -> bytes:
    return text.encode('cp1252') + b'\x00'


def _build_structured_archestra_blob(
    *,
    symbol_name: str = 'DigitalDisplay6Black',
    instance_name: str = 'DigitalDisplay6Black1',
    window_prefix: str = 'Window1000001',
    local_symbol_index: int = 0,
    sequence: int = 1,
    bbox: tuple[int, int, int, int] = (100, 150, 264, 111),
    value_ref: str = 'intouch:DemoMeter_ActivePower',
    decimal_pos: int = 1,
    max_val: float = 99999.9,
    display_color: str | None = None,
    compiled_expr: str | None = None,
    label_sub: str | None = 'DEMO POWER',
    inner_cap: int = 1024,
) -> bytes:
    """Build a realistic InTouch 2017 structured 0x01A2 payload matching observed binary layout."""
    raw_name = f'Symbol:{symbol_name}'
    raw_name_bytes = (raw_name + '\x00').encode('utf-16-le')

    x, y, w, h = bbox
    pre = bytearray(89)
    struct.pack_into('<II', pre, 0, local_symbol_index, inner_cap)
    struct.pack_into('<I', pre, 8, 0x21)
    struct.pack_into('<I', pre, 12, 1)
    struct.pack_into('<I', pre, 42, 5)
    struct.pack_into('<4f', pre, 52, float(x), float(y), float(w), float(h))
    struct.pack_into('<4f', pre, 69, float(x), float(y), float(w), float(h))
    pre[85:89] = b'\x00\x00\x01\x00'

    mid = bytearray(54)
    struct.pack_into('<5f', mid, 34, x + w / 2.0, y + h / 2.0, 1.0, 1.0, 0.0)

    end22 = bytearray(22)
    struct.pack_into('<4f', end22, 0, float(x), float(y), float(w), float(h))
    struct.pack_into('<BBI', end22, 16, 1, 1, sequence)

    guid1 = bytes(range(16))
    guid2 = bytes(range(16, 32))
    cps: list[dict] = [
        {
            'cp_lead': 0,
            'name': 'DecimalPosition',
            'g1': guid1,
            'g2': guid1,
            'b_flag': 1,
            'ver_str': '2',
            'b_zero': 0,
            'data_type': 5,
            'value': str(decimal_pos),
            'expr_mode': 4,
            'value_kind': 2,
            'f3': 4,
            'val_data': ('const', 5, 0, struct.pack('<i', decimal_pos), 0),
            'has_desc': 1,
            'desc': 'Decimal Position.',
            'cp_end': b'\x00\x00\x01\x00',
        },
        {
            'cp_lead': 0,
            'name': 'Max',
            'g1': guid2,
            'g2': guid2,
            'b_flag': 1,
            'ver_str': '2',
            'b_zero': 0,
            'data_type': 4,
            'value': str(max_val),
            'expr_mode': 4,
            'value_kind': 2,
            'f3': 4,
            'val_data': ('const', 4, 0, struct.pack('<d', max_val), 0),
            'has_desc': 1,
            'desc': 'Maximum Value.',
            'cp_end': b'\x00\x00\x01\x00',
        },
    ]

    if compiled_expr is not None:
        cps.append({
            'cp_lead': 0,
            'name': 'Value',
            'g1': guid1,
            'g2': guid1,
            'b_flag': 1,
            'ver_str': '2',
            'b_zero': 0,
            'data_type': 4,
            'value': compiled_expr,
            'expr_mode': 4,
            'value_kind': 4,
            'f3': 4,
            'val_data': ('expr', 1, 0, b'\x64\x00\x00\x00FAKE_DELEGATE', [(value_ref, 1, 0)], 0),
            'has_desc': 1,
            'desc': 'Value to be displayed.',
            'cp_end': b'\x00\x00\x01\x00',
        })
    else:
        cps.append({
            'cp_lead': 0,
            'name': 'Value',
            'g1': guid1,
            'g2': guid1,
            'b_flag': 1,
            'ver_str': '2',
            'b_zero': 0,
            'data_type': 4,
            'value': value_ref,
            'expr_mode': 4,
            'value_kind': 3,
            'f3': 4,
            'val_data': ('ref', [(value_ref, 1, 0)], 0),
            'has_desc': 1,
            'desc': 'Value to be displayed.',
            'cp_end': b'\x00\x00\x01\x00',
        })

    e0_entries: list[tuple] = []
    if display_color is not None:
        cps.append({
            'cp_lead': 0,
            'name': 'DisplayColor',
            'g1': guid2,
            'g2': guid2,
            'b_flag': 1,
            'ver_str': '32',
            'b_zero': 0,
            'data_type': 7,
            'value': display_color,
            'expr_mode': 1,
            'value_kind': 2,
            'f3': 4,
            'val_data': ('const', 7, 0, display_color, 0),
            'has_desc': 1,
            'desc': 'Display color.',
            'cp_end': b'\x00\x00\x01\x00',
        })
        e0_entries.append(('|00000000-1111-4222-8333-444444444444', 1, 'DisplayColor', display_color, b'\x01\x00'))

    tables: list[tuple[int, list[tuple]]] = []
    if label_sub is not None or e0_entries:
        tables.append((0x0E, e0_entries))
        d0_entries = []
        if label_sub is not None:
            d0_entries.append((
                '414100',
                1,
                'LABEL',
                label_sub,
                '41',
                struct.pack('<III', 41, 1033, 0),
                '0',
            ))
        tables.append((0x0D, d0_entries))

    parsed = {
        'magic': 0x012D,
        'raw_name_bytes': raw_name_bytes,
        'raw_name': raw_name,
        'local_symbol_index': local_symbol_index,
        'inner_cap': inner_cap,
        'pre_hdr': bytes(pre),
        'instance_name': instance_name,
        'mid_hdr': bytes(mid),
        'has_cp': 1,
        'list_lead': 0,
        'cps': cps,
        'post_cp_flag': 1,
        'elem_id': 5,
        'qual_name': f'{window_prefix}.{instance_name}',
        'post_qn': b'\x01\x01\x00\x00\x00\x09\x04\x00\x00\x09\x04\x00\x00',
        'tables': tables,
        'zero_pad_len': 0,
        'end22': bytes(end22),
        'sequence': sequence,
    }
    return wo.encode_archestra_blob(parsed)


def _archestra_win_obj(blob: bytes, bbox: tuple[int, int, int, int] = (100, 150, 264, 111)) -> bytes:
    x, y, w, h = bbox
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(24)),
        _rec(wo.RID_BBOX, struct.pack('<4i', x, y, x + w, y + h)),
        _rec(wo.RID_POINT_A, struct.pack('<2i', 400, 200)),
        _rec(wo.RID_POINT_B, struct.pack('<2i', 400, 200)),
        _rec(wo.RID_ARCHESTRA_MARKER),
        _rec(wo.RID_ARCHESTRA_LEN, _u32(len(blob))),
        _rec(wo.RID_ARCHESTRA_DATA, blob),
    ])
    return _rec(wo.RID_OBJ_START) + body + _rec(wo.RID_OBJ_END)


def _button_win_obj(x: int, y: int, w: int, h: int, caption: str, script: str | None = None) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(17)),
        _rec(wo.RID_BBOX, struct.pack('<4i', x, y, x + w, y + h)),
        _rec(wo.RID_CAPTION, _cp1252(caption)),
    ])
    links = b''
    if script is not None:
        links = (
            _rec(wo.RID_LINKS_START)
            + _rec(wo.RID_LINK_START)
            + _rec(wo.RID_LINK_TYPE, _u32(402))
            + _rec(wo.RID_LINK_SCRIPT, _cp1252(script))
            + (_rec(wo.RID_BYTECODE_C, _u32(4))
               + _rec(wo.RID_BYTECODE_B, b'\xDE\xAD\xBE\xEF')
               + _rec(wo.RID_BYTECODE_D, bytes(38))) * 2
            + _rec(wo.RID_LINK_END)
            + _rec(wo.RID_LINKS_END)
        )
    return _rec(wo.RID_OBJ_START) + body + _rec(wo.RID_OBJ_END) + links


def _smart_symbol_win_obj(x: int, y: int, w: int, h: int) -> bytes:
    inner_rect = (
        _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(9))
        + _rec(wo.RID_BBOX, struct.pack('<4i', x, y, x + w, y + h))
        + _rec(wo.RID_OBJ_END)
    )
    return (
        _rec(wo.RID_SYMBOL_START)
        + _rec(wo.RID_OBJ_TYPE, _u32(19))
        + _rec(wo.RID_BBOX, struct.pack('<4i', x, y, x + w, y + h))
        + inner_rect
        + _rec(wo.RID_SYMBOL_END)
    )


def _build_win_bytes(title: str, objects: list[bytes]) -> bytes:
    hdr = b''.join([
        _rec(0x32),
        _rec(wo.RID_FORMAT_VERSION, _u32(2160)),
        _rec(wo.RID_TITLE, _cp1252(title)),
        _rec(wo.RID_WIN_WIDTH, _i32(1920)),
        _rec(wo.RID_WIN_HEIGHT, _i32(880)),
        _rec(wo.RID_SCREEN_WIDTH, _i32(1920)),
        _rec(wo.RID_SCREEN_HEIGHT, _i32(1080)),
    ])
    return hdr + b''.join(objects) + _rec(wo.RID_OBJECTS_END) + _rec(wo.RID_EOF)


# ------------------------------------------------------------------ 1. Parsing & tag extraction


def test_case_insensitive_intouch_tags_and_structured_decode_roundtrip():
    blob = _build_structured_archestra_blob(
        symbol_name='DigitalDisplay6Black',
        instance_name='DigitalDisplay6Black11',
        value_ref='intouch:DemoMeter_ActivePower',
        decimal_pos=2,
        max_val=5000.5,
        display_color='Yellow',
        label_sub='DEMO POWER',
    )
    parsed = wo.parse_archestra_blob(blob)
    assert parsed is not None
    assert wo.encode_archestra_blob(parsed) == blob

    decoded = wo.decode_archestra_payload(blob)
    assert decoded['structured'] is True
    assert decoded['symbol_name'] == 'DigitalDisplay6Black'
    assert decoded['instance_name'] == 'DigitalDisplay6Black11'
    assert decoded['qualified_name'] == 'Window1000001.DigitalDisplay6Black11'
    assert decoded['tags'] == ['DemoMeter_ActivePower']
    assert decoded['substitute_strings'] == {'LABEL': 'DEMO POWER'}
    cp_map = {c['name']: c for c in decoded['custom_properties']}
    assert cp_map['Value']['value'] == 'intouch:DemoMeter_ActivePower'
    assert cp_map['Value']['mode'] == 'reference'
    assert cp_map['Value']['editable_offline'] is True
    assert cp_map['DecimalPosition']['value'] == '2'
    assert cp_map['DecimalPosition']['mode'] == 'constant'
    assert cp_map['DisplayColor']['value'] == 'Yellow'

    # Also verify UTF-16LE lowercase intouch: matching
    utf16_payload = struct.pack('<II', 0x012D, 24) + 'Symbol:Test1\x00'.encode('utf-16-le') + 'intouch:Lower_Utf16.PV'.encode('utf-16-le')
    dec16 = wo.decode_archestra_payload(utf16_payload)
    assert dec16['tags'] == ['Lower_Utf16']
    assert dec16['references'] == ['Lower_Utf16.PV']


# ------------------------------------------------------------------ 2. set_archestra_properties & geometry/dup


def test_set_archestra_properties_edits_refs_constants_subs_and_grows_buffer():
    blob = _build_structured_archestra_blob(
        symbol_name='DigitalDisplay6Black',
        instance_name='DigitalDisplay6Black1',
        value_ref='InTouch:OLD_TAG',
        decimal_pos=1,
        max_val=999.9,
        display_color='Yellow',
        label_sub='OLD LABEL',
        inner_cap=512,  # small enough that long edits force power-of-2 growth to 1024!
    )
    raw = _build_win_bytes('DemoMeter', [_archestra_win_obj(blob)])

    long_label = 'ETIQUETA_MUY_LARGA_' + ('X' * 220)
    updated, summary = wo.apply_object_ops_bytes(
        raw,
        [{
            'op': 'set_archestra_properties',
            'object_index': 0,
            'custom_properties': {
                'Value': 'InTouch:NEW_LONGER_POWERMETER_TAG_NAME',
                'DecimalPosition': 3,
                'Max': 12345.6,
                'DisplayColor': 'Green',
            },
            'substitute_strings': {'label': long_label},
            'instance_name': 'Display_Power_Main',
        }],
    )
    assert summary['changed'] is True
    doc = wo.parse_win(updated)
    obj = doc.objects[0]

    # Verify 0x01A1 length matches updated 0x01A2 payload length exactly!
    len_rec = obj._first_record(wo.RID_ARCHESTRA_LEN)
    data_rec = obj._first_record(wo.RID_ARCHESTRA_DATA)
    assert len_rec is not None and data_rec is not None
    assert struct.unpack('<I', len_rec.payload)[0] == len(data_rec.payload)

    # Verify inner buffer grew cleanly to next power of 2 and round-trips!
    parsed = wo.parse_archestra_blob(data_rec.payload)
    assert parsed is not None
    assert parsed['inner_cap'] >= 1024
    assert wo.encode_archestra_blob(parsed) == data_rec.payload
    # Verify 0x0E override table synced with DisplayColor!
    e0 = next(entries for tag, entries in parsed['tables'] if tag == 0x0E)
    assert e0[0][3] == 'Green'

    arch = obj.archestra
    assert arch is not None
    assert arch['instance_name'] == 'Display_Power_Main'
    assert arch['qualified_name'] == 'Window1000001.Display_Power_Main'
    assert arch['tags'] == ['NEW_LONGER_POWERMETER_TAG_NAME']
    assert arch['substitute_strings'] == {'LABEL': long_label}
    cp_map = {c['name']: c['value'] for c in arch['custom_properties']}
    assert cp_map['Value'] == 'InTouch:NEW_LONGER_POWERMETER_TAG_NAME'
    assert cp_map['DecimalPosition'] == '3'
    assert cp_map['Max'] == '12345.6'
    assert cp_map['DisplayColor'] == 'Green'


def test_set_archestra_properties_rejects_compiled_expressions_and_invalid_inputs():
    expr_blob = _build_structured_archestra_blob(
        compiled_expr='InTouch:DemoSensor_Temperature / 10',
        value_ref='InTouch:DemoSensor_Temperature',
    )
    ref_blob = _build_structured_archestra_blob(instance_name='DigitalDisplay6Black2', sequence=2)
    raw = _build_win_bytes('GuardWin', [
        _archestra_win_obj(expr_blob),
        _archestra_win_obj(ref_blob, bbox=(400, 150, 264, 111)),
        _button_win_obj(10, 10, 100, 30, 'Btn'),
    ])

    # Compiled QuickScript.NET expression refused
    with pytest.raises(ValueError, match='compiled QuickScript.NET expression'):
        wo.apply_object_ops_bytes(raw, [{
            'op': 'set_archestra_properties', 'object_index': 0,
            'custom_properties': {'Value': 'InTouch:OTHER'},
        }])
    # Expression-like syntax on direct reference refused
    with pytest.raises(ValueError, match='looks like an expression'):
        wo.apply_object_ops_bytes(raw, [{
            'op': 'set_archestra_properties', 'object_index': 1,
            'custom_properties': {'Value': 'InTouch:TAG_A + 10'},
        }])
    # Duplicate instance name refused
    with pytest.raises(ValueError, match='already exists'):
        wo.apply_object_ops_bytes(raw, [{
            'op': 'set_archestra_properties', 'object_index': 1,
            'instance_name': 'DigitalDisplay6Black1',
        }])
    # Unknown CP refused
    with pytest.raises(ValueError, match='no custom property'):
        wo.apply_object_ops_bytes(raw, [{
            'op': 'set_archestra_properties', 'object_index': 1,
            'custom_properties': {'NoSuchProp': '1'},
        }])
    # Unknown substitute string refused
    with pytest.raises(ValueError, match='no substitute string'):
        wo.apply_object_ops_bytes(raw, [{
            'op': 'set_archestra_properties', 'object_index': 1,
            'substitute_strings': {'NO_KEY': 'val'},
        }])
    # Non-ArchestrA object refused
    with pytest.raises(ValueError, match='not ArchestrASymbol'):
        wo.apply_object_ops_bytes(raw, [{
            'op': 'set_archestra_properties', 'object_index': 2,
            'instance_name': 'X',
        }])


def test_archestra_move_syncs_internal_floats_and_duplicate_deduplicates_name():
    blob = _build_structured_archestra_blob(
        symbol_name='DigitalDisplay1by10',
        instance_name='DigitalDisplay1by101',
        bbox=(100, 200, 400, 111),
        sequence=1,
    )
    raw = _build_win_bytes('GeomWin', [_archestra_win_obj(blob, bbox=(100, 200, 400, 111))])

    moved, _ = wo.apply_object_ops_bytes(raw, [
        {'op': 'move_resize_object', 'object_index': 0, 'dx': 50, 'dy': 30},
        {'op': 'duplicate_object', 'object_index': 0, 'dx': 0, 'dy': 120},
    ])
    doc = wo.parse_win(moved)
    assert len(doc.objects) == 2

    # Check moved object synced internal floats AND preserved native 0x38/0x39 size (400, 200)
    o0 = doc.objects[0]
    assert o0.location == {'x': 150, 'y': 230, 'width': 400, 'height': 111}
    assert o0.point_a == (400, 200)
    p0 = wo.parse_archestra_blob(o0._first_record(wo.RID_ARCHESTRA_DATA).payload)
    assert struct.unpack_from('<4f', p0['pre_hdr'], 52) == (150.0, 230.0, 400.0, 111.0)
    assert struct.unpack_from('<4f', p0['end22'], 0) == (150.0, 230.0, 400.0, 111.0)
    assert struct.unpack_from('<2f', p0['mid_hdr'], 34) == (350.0, 285.5)

    # Check duplicated object preserved symbol stem 'DigitalDisplay1by10' -> 'DigitalDisplay1by102' & seq=2
    o1 = doc.objects[1]
    assert o1.location == {'x': 150, 'y': 350, 'width': 400, 'height': 111}
    assert o1.archestra['instance_name'] == 'DigitalDisplay1by102'
    assert o1.archestra['sequence'] == 2


def test_archestra_asymmetric_origin_preserved_on_move_and_resize():
    """Situation Awareness symbols (e.g. SA_Trend_MultiPen) carry an asymmetric internal origin
    relative to their float bbox; moving or resizing must preserve that origin ratio so
    WindowMaker/WindowViewer do not shift the rendered graphic."""
    blob = _build_structured_archestra_blob(
        symbol_name='SA_Trend_MultiPen',
        instance_name='SA_Trend_MultiPen1',
        bbox=(76, 74, 270, 198),
        sequence=1,
    )
    parsed = wo.parse_archestra_blob(blob)
    pre = bytearray(parsed['pre_hdr'])
    mid = bytearray(parsed['mid_hdr'])
    # Match real SA_Trend_MultiPen geometry from InTouch 17.3: float bbox (76.5, 74, 268.5, 198),
    # internal origin at frac (~0.37873, ~0.38793) and non-unit initial scale.
    struct.pack_into('<4f', pre, len(pre) - 37, 76.5, 74.0, 268.5, 198.0)
    struct.pack_into('<4f', pre, len(pre) - 20, 76.5, 74.0, 268.5, 198.0)
    struct.pack_into('<5f', mid, 34, 178.1894, 150.8102, 1.0018657, 1.0006322, 0.0)
    parsed['pre_hdr'] = bytes(pre)
    parsed['mid_hdr'] = bytes(mid)
    asym_blob = wo.encode_archestra_blob(parsed)

    raw = _build_win_bytes('SATrendWin', [_archestra_win_obj(asym_blob, bbox=(76, 74, 270, 198))])
    rel_x_orig = (178.1894 - 76.5) / 268.5
    rel_y_orig = (150.8102 - 74.0) / 198.0

    # 1. Pure move preserves scale and internal offset from top-left
    moved, _ = wo.apply_object_ops_bytes(raw, [
        {'op': 'move_resize_object', 'object_index': 0, 'x': 120, 'y': 90},
    ])
    p_mov = wo.parse_archestra_blob(wo.parse_win(moved).objects[0]._first_record(wo.RID_ARCHESTRA_DATA).payload)
    px_m, py_m, pw_m, ph_m = struct.unpack_from('<4f', p_mov['pre_hdr'], len(p_mov['pre_hdr']) - 37)
    tx_m, ty_m, sx_m, sy_m, _ = struct.unpack_from('<5f', p_mov['mid_hdr'], 34)
    assert (px_m, py_m) == (120.0, 90.0)
    assert pw_m == pytest.approx(268.5, rel=1e-5)
    assert sx_m == pytest.approx(1.0018657, rel=1e-5)
    assert sy_m == pytest.approx(1.0006322, rel=1e-5)
    assert (tx_m - px_m) / pw_m == pytest.approx(rel_x_orig, rel=1e-5)
    assert (ty_m - py_m) / ph_m == pytest.approx(rel_y_orig, rel=1e-5)

    # 2. Move + resize scales by fw/old_pw and keeps exact origin ratio (rendered left == 36.0, top == 112.0)
    resized, _ = wo.apply_object_ops_bytes(moved, [
        {'op': 'move_resize_object', 'object_index': 0, 'x': 36, 'y': 112, 'width': 1120, 'height': 732},
    ])
    p_res = wo.parse_archestra_blob(wo.parse_win(resized).objects[0]._first_record(wo.RID_ARCHESTRA_DATA).payload)
    px_r, py_r, pw_r, ph_r = struct.unpack_from('<4f', p_res['pre_hdr'], len(p_res['pre_hdr']) - 37)
    tx_r, ty_r, sx_r, sy_r, _ = struct.unpack_from('<5f', p_res['mid_hdr'], 34)
    assert (px_r, py_r, pw_r, ph_r) == (36.0, 112.0, 1120.0, 732.0)
    assert sx_r == pytest.approx(1.0018657 * (1120.0 / 268.5), rel=1e-5)
    assert sy_r == pytest.approx(1.0006322 * (732.0 / 198.0), rel=1e-5)
    assert (tx_r - px_r) / pw_r == pytest.approx(rel_x_orig, rel=1e-5)
    assert (ty_r - py_r) / ph_r == pytest.approx(rel_y_orig, rel=1e-5)
    # Unscaled local origin offset (101.5, 76.76) * new_scale subtracted from (tx_r, ty_r) lands at (36.0, 112.0)
    unscaled_ox = (178.1894 - 76.5) / 1.0018657
    unscaled_oy = (150.8102 - 74.0) / 1.0006322
    assert tx_r - unscaled_ox * sx_r == pytest.approx(36.0, abs=1e-3)
    assert ty_r - unscaled_oy * sy_r == pytest.approx(112.0, abs=1e-3)


# ------------------------------------------------------------------ 3. End-to-end Engineering: copy_object + MappingTable.aaMap


def test_engineering_copy_object_and_set_archestra_properties_with_mapping_table(tmp_path: Path):
    src_app = tmp_path / 'src_app'
    src_app.mkdir()
    (src_app / 'INTOUCH.INI').write_text('[InTouch]\r\nAppMode=2\r\n', encoding='cp1252')
    (src_app / 'vers_res.inf').write_bytes(b'\x00' * 16)
    (src_app / 'ww_wdws.ndx').write_bytes(b'    1 SourceWin\r\n    2 TargetEmpty\r\n    3 TargetReversed\r\n')

    # SourceWin (win 1): has Button + SmartSymbol + DigitalDisplay6Black (u0=0) + DigitalDisplay1by10 (u0=1)
    blob_6b = _build_structured_archestra_blob(
        symbol_name='DigitalDisplay6Black',
        instance_name='DigitalDisplay6Black1',
        local_symbol_index=0,
        sequence=1,
        bbox=(100, 100, 264, 111),
        value_ref='InTouch:DemoRate',
        label_sub='DEMO RATE',
    )
    blob_10 = _build_structured_archestra_blob(
        symbol_name='DigitalDisplay1by10',
        instance_name='DigitalDisplay1by101',
        local_symbol_index=1,
        sequence=2,
        bbox=(400, 100, 400, 111),
        value_ref='intouch:DemoEnergy',
        label_sub='DEMO ENERGY',
    )
    w1 = _build_win_bytes('SourceWin', [
        _button_win_obj(10, 10, 120, 35, 'Switch', script='Show "TargetEmpty";'),
        _smart_symbol_win_obj(10, 60, 200, 120),
        _archestra_win_obj(blob_6b, bbox=(100, 100, 264, 111)),
        _archestra_win_obj(blob_10, bbox=(400, 100, 400, 111)),
    ])

    # TargetEmpty (win 2): no ArchestrA symbols yet (not in MappingTable.aaMap!)
    w2 = _build_win_bytes('TargetEmpty', [_button_win_obj(0, 0, 100, 30, 'Existing')])

    # TargetReversed (win 3): ALREADY has [1, 0] in MappingTable (DigitalDisplay1by10=0, DigitalDisplay6Black=1)
    blob_rev = _build_structured_archestra_blob(
        symbol_name='DigitalDisplay1by10',
        instance_name='DigitalDisplay1by101',
        window_prefix='Window999',
        local_symbol_index=0,
        sequence=1,
        bbox=(20, 20, 400, 111),
        value_ref='InTouch:TAG_OTHER',
        label_sub='OTRO',
    )
    w3 = _build_win_bytes('TargetReversed', [_archestra_win_obj(blob_rev, bbox=(20, 20, 400, 111))])

    (src_app / 'win00001.win').write_bytes(w1)
    (src_app / 'win00002.win').write_bytes(w2)
    (src_app / 'win00003.win').write_bytes(w3)

    init_mapping = {
        'version': 1,
        'map_id': 'AABBCCDDEEFF',
        'windows_order': [1, 3],
        'windows': {1: [0, 1], 3: [1, 0]},
        'symbols': ['Symbol:DigitalDisplay6Black', 'Symbol:DigitalDisplay1by10'],
    }
    wo.write_archestra_mapping(src_app, init_mapping)
    assert wo.read_archestra_mapping(src_app) == init_mapping

    ws = Workspace(tmp_path / 'ws', [src_app], tmp_path / 'missing' / 'wm.exe')
    eng = eng_module.Engineering(ws)
    copy_info = eng.copy_project(str(src_app))
    copy_id = copy_info['copy_id']
    copy_dir = eng.copy(copy_id)
    src_w1_hash_before = hashlib.sha256((copy_dir / 'win00001.win').read_bytes()).hexdigest()

    # 1. Offline report enriches read_window_report with ArchestrA metadata & renders SVG label!
    rep = eng.start(copy_id, 'window_report')
    assert rep['status'] == 'verified'
    win_rep = eng.window_report(rep['task_id'], 'SourceWin')
    assert win_rep['object_count'] == 4
    assert 'DemoEnergy' in win_rep['tags']  # lowercase intouch: captured!
    arch_obj_rep = win_rep['objects'][2]
    assert arch_obj_rep['archestra']['instance_name'] == 'DigitalDisplay6Black1'
    assert arch_obj_rep['archestra']['substitute_strings'] == {'LABEL': 'DEMO RATE'}
    svg_text = Path(win_rep['svg_path']).read_text(encoding='utf-8')
    assert 'ArchestrA: DigitalDisplay6Black (DEMO RATE)' in svg_text

    # 2. Prepare + apply cross-window copy_object (Button, SmartSymbol, ArchestrASymbol) + set_archestra_properties!
    patch = eng.prepare_object_patch(copy_id, rep['task_id'], [
        {'window': 'TargetEmpty', 'action': 'copy_object', 'source_window': 'SourceWin', 'source_index': 0, 'x': 200, 'y': 10},
        {'window': 'TargetEmpty', 'action': 'copy_object', 'source_window': 'SourceWin', 'source_index': 1, 'dy': 50},
        {'window': 'TargetEmpty', 'action': 'copy_object', 'source_window': 'SourceWin', 'source_index': 2, 'x': 50, 'y': 200},
        {'window': 'TargetEmpty', 'action': 'copy_object', 'source_window': 'SourceWin', 'source_index': 3, 'x': 350, 'y': 200},
        # Copy DigitalDisplay6Black (u0=0 in SourceWin) into TargetReversed where its local index MUST become 1!
        {'window': 'TargetReversed', 'action': 'copy_object', 'source_window': 'SourceWin', 'source_index': 2, 'x': 500, 'y': 20},
        # Edit ArchestrA properties directly on TargetReversed's existing object 0!
        {
            'window': 'TargetReversed',
            'action': 'set_archestra_properties',
            'index': 0,
            'custom_properties': {'Value': 'InTouch:TAG_UPDATED'},
            'substitute_strings': {'LABEL': 'ACTUALIZADO'},
        },
    ])
    assert patch['execution_mode'] == 'offline'
    assert patch['mapping_changed'] is True
    assert len(patch['review']) == 6

    applied = eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])
    assert applied['status'] == 'verified', applied

    # Verify SourceWin was NEVER modified byte-for-byte!
    assert hashlib.sha256((copy_dir / 'win00001.win').read_bytes()).hexdigest() == src_w1_hash_before

    # Verify MappingTable.aaMap registered TargetEmpty (window 2) with [0, 1]
    after_map = wo.read_archestra_mapping(copy_dir)
    assert after_map['windows'][2] == [0, 1]
    assert after_map['windows'][3] == [1, 0]

    # Verify TargetEmpty has all 5 objects with intact bytecode, SmartSymbol, and ArchestrA u0=[0, 1]
    doc_empty = wo.parse_win((copy_dir / 'win00002.win').read_bytes())
    assert len(doc_empty.objects) == 5
    assert doc_empty.objects[1].caption == 'Switch'
    assert doc_empty.objects[1].location == {'x': 200, 'y': 10, 'width': 120, 'height': 35}
    assert b'\xDE\xAD\xBE\xEF' in doc_empty.objects[1].to_bytes()
    assert doc_empty.objects[2].object_type == 'SmartSymbol'
    assert doc_empty.objects[2].location == {'x': 10, 'y': 110, 'width': 200, 'height': 120}
    assert doc_empty.objects[3].archestra['local_symbol_index'] == 0
    assert doc_empty.objects[3].archestra['sequence'] == 1
    assert doc_empty.objects[4].archestra['local_symbol_index'] == 1
    assert doc_empty.objects[4].archestra['sequence'] == 2

    # Verify TargetReversed remapped u0=1 for DigitalDisplay6Black and updated obj 0's CP + LABEL!
    doc_rev = wo.parse_win((copy_dir / 'win00003.win').read_bytes())
    assert len(doc_rev.objects) == 2
    assert doc_rev.objects[0].archestra['tags'] == ['TAG_UPDATED']
    assert doc_rev.objects[0].archestra['substitute_strings'] == {'LABEL': 'ACTUALIZADO'}
    assert doc_rev.objects[1].archestra['local_symbol_index'] == 1  # remapped from 0 -> 1!
    assert doc_rev.objects[1].archestra['qualified_name'] == 'Window999.DigitalDisplay6Black1'
    assert doc_rev.objects[1].archestra['sequence'] == 2

    # 3. Verify MappingTable.aaMap drift guard rejects apply if modified between prepare & apply
    p_drift = eng.prepare_object_patch(copy_id, applied['task_id'], [
        {'window': 'TargetEmpty', 'action': 'copy_object', 'source_window': 'SourceWin', 'source_index': 2, 'dx': 10},
    ])
    (copy_dir / 'MappingTable.aaMap').write_bytes(b'corrupted')
    with pytest.raises(ValueError, match='MappingTable.aaMap changed since preparation'):
        eng.start(copy_id, 'object_changes', patch_id=p_drift['patch_id'])
