"""Synthetic unit tests for windowsmaker_mcp.winobjects (2012 & 2017 .win engine)."""
from __future__ import annotations

import json
from pathlib import Path
import struct
import xml.etree.ElementTree as ET

import pytest

from windowsmaker_mcp import bytecode
from windowsmaker_mcp import qscript
from windowsmaker_mcp import tlv
from windowsmaker_mcp import windows as wnd
from windowsmaker_mcp import winobjects as wo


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


def _pen_rec(style: int = 0, width: int = 1, height: int = 1, color: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    return _rec(wo.RID_PEN, struct.pack('<IIII', style, width, height, _colorref(*color)))


def _brush_rec(style: int = 0, color: tuple[int, int, int] = (255, 255, 255), hatch: int = 0) -> bytes:
    return _rec(wo.RID_BRUSH, struct.pack('<III', style, _colorref(*color), hatch))


def _bbox_rec(left: int, top: int, right: int, bottom: int) -> bytes:
    return _rec(wo.RID_BBOX, struct.pack('<4i', left, top, right, bottom))


def _pt_rec(rid: int, x: int, y: int) -> bytes:
    return _rec(rid, struct.pack('<2i', x, y))


def _logfont_bytes(
    face: str = 'Arial',
    height: int = 14,
    width: int = 7,
    weight: int = 400,
    italic: bool = False,
) -> bytes:
    face_enc = face.encode('cp1252')
    assert len(face_enc) <= 31
    face_buf = face_enc + b'\x00' * (32 - len(face_enc))
    return struct.pack(
        '<lllllBBBBBBBB',
        height,
        width,
        0,
        0,
        weight,
        1 if italic else 0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    ) + face_buf


def _win_header(
    *,
    title: str = 'MainScreen',
    comment: str = 'Synthetic window',
    width: int = 800,
    height: int = 600,
    screen_width: int = 1920,
    screen_height: int = 1080,
    bg: tuple[int, int, int] = (200, 210, 220),
    format_version: int = 2020,
    on_show: str = '',
    while_showing: str = '',
    on_hide: str = '',
    while_showing_ms: int | None = None,
    extra_2017: bool = False,
) -> bytes:
    parts = [
        _rec(0x32),
        _rec(wo.RID_FORMAT_VERSION, _u32(format_version)),
        _rec(wo.RID_TITLE, _cp1252(title)),
        _rec(wo.RID_COMMENT, _cp1252(comment)),
        _rec(wo.RID_BG_COLOR, _u32(_colorref(*bg))),
        _rec(wo.RID_WIN_WIDTH, _i32(width)),
        _rec(wo.RID_WIN_HEIGHT, _i32(height)),
        _rec(wo.RID_SCREEN_WIDTH, _i32(screen_width)),
        _rec(wo.RID_SCREEN_HEIGHT, _i32(screen_height)),
    ]
    for script in (on_show, while_showing, on_hide):
        if script:
            parts.append(_rec(wo.RID_SCRIPT_FLAG, _i32(1)))
            parts.append(_rec(wo.RID_LINK_EXPR, _cp1252(script)))
            for _ in range(2):
                parts.append(_rec(wo.RID_BYTECODE_C, _u32(4)))
                parts.append(_rec(wo.RID_BYTECODE_B, b'\x01\x02\x03\x04'))
                parts.append(_rec(wo.RID_BYTECODE_D, bytes(38)))
        else:
            parts.append(_rec(wo.RID_SCRIPT_FLAG, _i32(0)))
    if while_showing_ms is not None:
        parts.append(_rec(wo.RID_WHILE_SHOWING_MS, _i32(while_showing_ms)))
    if extra_2017:
        parts.append(_rec(0x0145, _u32(0)))
        parts.append(_rec(0x0146, _u32(0)))
    return b''.join(parts)


def _obj_frame(body: bytes, *, frame: str = 'obj', links: bytes = b'') -> bytes:
    open_rid, close_rid = {
        'obj': (wo.RID_OBJ_START, wo.RID_OBJ_END),
        'group': (wo.RID_GROUP_START, wo.RID_GROUP_END),
        'symbol': (wo.RID_SYMBOL_START, wo.RID_SYMBOL_END),
    }[frame]
    return _rec(open_rid) + body + _rec(close_rid) + links


def _links_block(link_entries: list[bytes]) -> bytes:
    return (
        _rec(wo.RID_LINKS_START)
        + b''.join(_rec(wo.RID_LINK_START) + entry + _rec(wo.RID_LINK_END) for entry in link_entries)
        + _rec(wo.RID_LINKS_END)
    )


def _rect_obj(
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    fill: tuple[int, int, int] = (240, 240, 240),
    line: tuple[int, int, int] = (0, 0, 0),
    line_width: int = 2,
    links: bytes = b'',
) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_FLAGS, b'\x00'),
        _rec(wo.RID_OBJ_TYPE, _u32(9)),
        _pen_rec(0, line_width, line_width, line),
        _brush_rec(0, fill, 0),
        _bbox_rec(left, top, right, bottom),
    ])
    return _obj_frame(body, links=links)


def _roundrect_obj(left: int, top: int, right: int, bottom: int, rx: int = 16, ry: int = 12) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(10)),
        _pen_rec(0, 1, 1, (10, 20, 30)),
        _brush_rec(0, (250, 250, 210), 0),
        _bbox_rec(left, top, right, bottom),
        _rec(wo.RID_ROUND_RX, _i32(rx)),
        _rec(wo.RID_ROUND_RY, _i32(ry)),
    ])
    return _obj_frame(body)


def _ellipse_obj(left: int, top: int, right: int, bottom: int) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(3)),
        _pen_rec(0, 1, 1, (0, 128, 0)),
        _brush_rec(0, (144, 238, 144), 0),
        _bbox_rec(left, top, right, bottom),
    ])
    return _obj_frame(body)


def _line_obj(x1: int, y1: int, x2: int, y2: int, *, hv: bool = False) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(6 if hv else 5)),
        _pen_rec(1, 2, 2, (255, 0, 0)),
        _pt_rec(wo.RID_POINT_A, x1, y1),
        _pt_rec(wo.RID_POINT_B, x2, y2),
    ])
    return _obj_frame(body)


def _poly_obj(points: list[tuple[int, int]], *, closed: bool = True) -> bytes:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    parts = [
        _rec(wo.RID_OBJ_TYPE, _u32(7 if closed else 8)),
        _pen_rec(0, 1, 1, (0, 0, 128)),
        _brush_rec(0, (173, 216, 230), 0),
        _bbox_rec(min(xs), min(ys), max(xs), max(ys)),
        _rec(wo.RID_POINT_COUNT, _u32(len(points))),
        *(_pt_rec(wo.RID_POINT, px, py) for px, py in points),
    ]
    return _obj_frame(b''.join(parts))


def _text_obj(
    left: int,
    top: int,
    right: int,
    bottom: int,
    caption: str,
    *,
    face: str = 'Tahoma',
    font_height: int = 16,
    align: int = 0,
    obj_id: int = 0x11223344,
    tooltip_131: str | None = None,
    links: bytes = b'',
) -> bytes:
    parts = [
        _rec(wo.RID_OBJ_TYPE, _u32(13)),
        _pen_rec(0, 1, 0, (16, 32, 48)),
        _brush_rec(0, (192, 192, 192), 4),
        _bbox_rec(left, top, right, bottom),
        _pt_rec(wo.RID_POINT_A, left, (top + bottom) // 2),
        _pt_rec(wo.RID_POINT_B, left - 5, top - 2),
        _rec(wo.RID_FONT, _logfont_bytes(face=face, height=font_height)),
        _rec(wo.RID_TEXT_ALIGN, _u32(align)),
        _rec(wo.RID_CAPTION, _cp1252(caption)),
        _rec(wo.RID_OBJ_ID_A, _u32(obj_id)),
    ]
    if tooltip_131 is not None:
        enc = tooltip_131.encode('cp1252')
        parts.append(_rec(wo.RID_TOOLTIP, enc + b'\x00' * (131 - len(enc))))
    return _obj_frame(b''.join(parts), links=links)


def _button_obj(
    left: int,
    top: int,
    right: int,
    bottom: int,
    caption: str,
    *,
    face: str = 'Tahoma',
    font_height: int = 13,
    links: bytes = b'',
) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(17)),
        _pen_rec(0, 1, 1, (0, 0, 0)),
        _bbox_rec(left, top, right, bottom),
        _rec(wo.RID_CAPTION, _cp1252(caption)),
        _rec(wo.RID_BUTTON_FONT, _logfont_bytes(face=face, height=font_height, weight=700)),
        _rec(wo.RID_OBJ_ID_B, _u32(0xAABBCCDD)),
    ])
    return _obj_frame(body, links=links)


def _bitmap_obj(left: int, top: int, right: int, bottom: int, dib_bytes: bytes) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(2)),
        _bbox_rec(left, top, right, bottom),
        _rec(wo.RID_DIB_LEN, _u32(len(dib_bytes))),
        dib_bytes,
    ])
    return _obj_frame(body)


def _activex_obj(
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    kind: str = 'ocxgot',
    obj_type: int = 21,
    got_payload: bytes = b'\xDE\xAD\xBE\xEF' * 8,
) -> bytes:
    got_blob = struct.pack('<II', wo.GOT_MAGIC, len(got_payload)) + got_payload
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(obj_type)),
        _bbox_rec(left, top, right, bottom),
        _rec(wo.RID_CONTROL_START),
        _rec(wo.RID_CONTROL_KIND, _cp1252(kind)),
        got_blob,
        _rec(wo.RID_CONTROL_META, _u32(3)),
    ])
    return _obj_frame(body)


def _trend_obj(left: int, top: int, right: int, bottom: int, *, historical: bool = False) -> bytes:
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(16 if historical else 14)),
        _bbox_rec(left, top, right, bottom),
    ])
    return _obj_frame(body)


def _archestra_obj(
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    symbol_name: str = 'PumpIndicator',
    tags: list[str] = ('Pump1_Run', 'Pump1_Speed.PV'),
    native_size: tuple[int, int] = (400, 200),
) -> bytes:
    sym_utf16 = f'Symbol:{symbol_name}\x00'.encode('utf-16-le')
    refs_blob = b'\x00'.join(f'InTouch:{t}'.encode('ascii') for t in tags) + b'\x00'
    payload_1a2 = struct.pack('<II', 0x012D, len(sym_utf16)) + sym_utf16 + b'\x00\x01\x02\x03' + refs_blob
    body = b''.join([
        _rec(wo.RID_OBJ_TYPE, _u32(24)),
        _bbox_rec(left, top, right, bottom),
        _pt_rec(wo.RID_POINT_A, *native_size),
        _pt_rec(wo.RID_POINT_B, *native_size),
        _rec(wo.RID_ARCHESTRA_MARKER),
        _rec(wo.RID_ARCHESTRA_LEN, _u32(len(payload_1a2))),
        _rec(wo.RID_ARCHESTRA_DATA, payload_1a2),
    ])
    return _obj_frame(body)


def _build_win(header: bytes, objects: list[bytes], *, trailing_extra: bytes = b'') -> bytes:
    return header + b''.join(objects) + _rec(wo.RID_OBJECTS_END) + _rec(wo.RID_EOF) + trailing_extra


# ------------------------------------------------------------------ 1. Parser & serializer tests


def test_empty_window_roundtrip():
    raw = _build_win(_win_header(title='EmptyWin'), [])
    doc = wo.parse_win(raw)
    assert doc.objects == []
    assert doc.title == 'EmptyWin'
    assert doc.width == 800
    assert doc.height == 600
    assert doc.bg_color == '#C8D2DC'
    assert wo.serialize_win(doc) == raw


def test_all_object_types_and_inline_escapes_roundtrip_2012_and_2017():
    # Synthetic BITMAPINFOHEADER (40 bytes) + fake pixel data
    dib_data = struct.pack('<IIIHHIIIIII', 40, 8, 8, 1, 24, 0, 192, 0, 0, 0, 0) + bytes(range(64))
    action_link = _links_block([
        b''.join([
            _rec(wo.RID_LINK_TYPE, _u32(402)),
            _rec(wo.RID_LINK_SCRIPT, _cp1252('Motor_Cmd = 1;\r\nHideSelf;')),
            _rec(wo.RID_BYTECODE_B, b'\xAA\xBB\xCC\xDD'),
            _rec(wo.RID_BYTECODE_C, b'\x11\x22'),
            _rec(wo.RID_BYTECODE_D, b'\x33\x44\x55\x66'),
        ]),
        b''.join([
            _rec(wo.RID_LINK_TYPE, _u32(581)),
            _rec(wo.RID_LINK_EXPR, _cp1252('Motor_Visible == 1')),
            _rec(wo.RID_TOOLTIP, b'Start motor' + b'\x00' * (131 - len(b'Start motor'))),
        ]),
    ])
    show_win_link = _links_block([
        b''.join([
            _rec(wo.RID_LINK_TYPE, _u32(403)),
            _rec(wo.RID_SHOW_GRAPHIC_START),
            _rec(wo.RID_SHOW_GRAPHIC_COUNT, _u32(1)),
            _rec(wo.RID_SHOW_GRAPHIC_WIN, _u32(2)),
        ]),
    ])
    user_input_link = _links_block([
        b''.join([
            _rec(wo.RID_LINK_TYPE, _u32(609)),
            _rec(wo.RID_LINK_TAG, _cp1252('Operator_Note')),
        ]),
    ])

    # Nested group (0x2B..0x2E) inside SmartSymbol (0x2C..0x30) with cell link
    inner_cell = _obj_frame(
        _rec(wo.RID_OBJ_TYPE, _u32(12))
        + _bbox_rec(300, 300, 420, 360)
        + _rect_obj(300, 300, 420, 360)
        + _text_obj(310, 315, 410, 345, 'Cell Label'),
        frame='group',
        links=user_input_link,
    )
    smart_sym = _obj_frame(
        _rec(wo.RID_OBJ_TYPE, _u32(19)) + inner_cell,
        frame='symbol',
    )

    objects = [
        _rect_obj(10, 10, 110, 60),
        _roundrect_obj(120, 10, 220, 60, rx=20, ry=14),
        _ellipse_obj(230, 10, 300, 70),
        _line_obj(10, 80, 100, 120, hv=False),
        _line_obj(110, 80, 200, 80, hv=True),
        _poly_obj([(10, 140), (60, 140), (35, 190)], closed=True),
        _poly_obj([(80, 140), (120, 160), (160, 140)], closed=False),
        _text_obj(10, 200, 240, 230, 'Temp °C <Main & "A">', align=1),
        _button_obj(10, 240, 130, 280, 'Start', links=action_link),
        _bitmap_obj(150, 240, 230, 290, dib_data),
        _trend_obj(250, 200, 400, 290, historical=False),
        _trend_obj(410, 200, 560, 290, historical=True),
        _activex_obj(10, 300, 140, 360, kind='wc', obj_type=18),
        _activex_obj(150, 300, 280, 360, kind='ocxgot', obj_type=21),
        smart_sym,
        _archestra_obj(450, 10, 650, 140, symbol_name='ValveStatus', tags=['Valve_01_Open', 'Valve_01_Fault.01']),
        _button_obj(450, 150, 580, 185, 'Details', links=show_win_link),
    ]

    raw = _build_win(
        _win_header(
            title='ProcessOverview',
            format_version=2160,
            on_show='Init_Flag = 1;',
            while_showing='Heartbeat = Heartbeat + 1;',
            while_showing_ms=500,
            extra_2017=True,
        ),
        objects,
        trailing_extra=b'\x00\x00',
    )

    doc = wo.parse_win(raw)
    assert wo.serialize_win(doc) == raw
    assert len(doc.objects) == len(objects)

    expected_types = [
        'Rectangle', 'RoundRect', 'Ellipse', 'Line', 'HVLine',
        'Polygon', 'Polyline', 'Text', 'Button', 'Bitmap',
        'RealTimeTrend', 'HistTrend', 'WinControl', 'ActiveX',
        'SmartSymbol', 'ArchestrASymbol', 'Button',
    ]
    assert [o.object_type for o in doc.objects] == expected_types

    # Verify decoded geometry, styles, fonts, ArchestrA, links
    assert doc.objects[0].location == {'x': 10, 'y': 10, 'width': 100, 'height': 50}
    assert doc.objects[1].corner_radius == (20, 14)
    assert doc.objects[3].point_a == (10, 80)
    assert doc.objects[3].point_b == (100, 120)
    assert doc.objects[5].points == [(10, 140), (60, 140), (35, 190)]
    assert doc.objects[7].caption == 'Temp °C <Main & "A">'
    assert doc.objects[7].font['face_name'] == 'Tahoma'
    assert doc.objects[7].font['height'] == 16
    assert doc.objects[7].object_id == 0x11223344

    btn = doc.objects[8]
    assert btn.font['weight'] == 700
    assert btn.tooltip == 'Start motor'
    assert len(btn.links) == 2
    assert btn.links[0]['type'] == 'Push Button - Action Script'
    assert 'Motor_Cmd = 1;' in btn.links[0]['statement']
    assert btn.links[1]['type'] == 'Visibility - Discrete Expression'
    assert btn.links[1]['expression'] == 'Motor_Visible == 1'

    # Nested SmartSymbol -> Cell -> [Rect, Text]
    ss = doc.objects[14]
    assert len(ss.children) == 1
    assert ss.children[0].object_type == 'Cell'
    assert len(ss.children[0].children) == 2
    assert ss.children[0].links[0]['tagname'] == 'Operator_Note'

    # 2017 ArchestrA Embedded Symbol
    arch = doc.objects[15].archestra
    assert arch is not None
    assert arch['symbol_name'] == 'ValveStatus'
    assert arch['raw_name'] == 'Symbol:ValveStatus'
    assert arch['tags'] == ['Valve_01_Open', 'Valve_01_Fault']

    # 2017 Show Graphic / Show Window link
    show_btn = doc.objects[16]
    assert show_btn.links[0]['type_id'] == 403
    assert show_btn.links[0]['window_numbers'] == [2]
    assert show_btn.links[0]['show_graphic']['count'] == 1


def test_parse_win_error_handling():
    with pytest.raises(ValueError, match='shorter than 12'):
        wo.parse_win(b'\x00' * 4)

    # Truncated DIB after 0x00D0
    bad_dib = _win_header() + _rec(wo.RID_OBJ_START) + _rec(wo.RID_DIB_LEN, _u32(500)) + b'\x00' * 10
    with pytest.raises(ValueError, match='inline DIB'):
        wo.parse_win(bad_dib)

    # Truncated GOT after 0x00E2
    bad_got = (
        _win_header()
        + _rec(wo.RID_OBJ_START)
        + _rec(wo.RID_CONTROL_KIND, _cp1252('ocxgot'))
        + struct.pack('<II', wo.GOT_MAGIC, 9999)
        + b'\x00' * 8
    )
    with pytest.raises(ValueError, match='inline GOT'):
        wo.parse_win(bad_got)

    # Mismatched closing marker (0x2A closed by 0x2E)
    mismatched = _win_header() + _rec(wo.RID_OBJ_START) + _rec(wo.RID_GROUP_END) + _rec(wo.RID_EOF)
    with pytest.raises(ValueError, match='Mismatched'):
        wo.parse_win(mismatched)

    # Unterminated 0x31 link block
    unterm_links = _win_header() + _rect_obj(0, 0, 10, 10) + _rec(wo.RID_LINKS_START) + _rec(wo.RID_EOF)
    with pytest.raises(ValueError, match='Unterminated 0x31'):
        wo.parse_win(unterm_links)


# ------------------------------------------------------------------ 2. Offline window report tests


def test_parse_window_file_and_build_offline_report(tmp_path: Path):
    app = tmp_path / 'app'
    app.mkdir()

    show_link = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(403))
        + _rec(wo.RID_SHOW_GRAPHIC_START)
        + _rec(wo.RID_SHOW_GRAPHIC_COUNT, _u32(1))
        + _rec(wo.RID_SHOW_GRAPHIC_WIN, _u32(2))
    ])
    w1_bytes = _build_win(
        _win_header(title='Overview', comment='Plant overview', on_show='Startup_Tag = 1;'),
        [
            _text_obj(20, 20, 200, 45, 'Overview Screen'),
            _button_obj(20, 60, 140, 95, 'Open Detail', links=show_link),
            _archestra_obj(200, 60, 360, 180, symbol_name='TankGauge', tags=['Tank_Level']),
        ],
    )
    w2_bytes = _build_win(
        _win_header(title='Detail', comment='Detail popup', width=400, height=300),
        [
            _rect_obj(10, 10, 390, 290),
            _text_obj(30, 30, 180, 55, 'Detail Info'),
        ],
    )
    (app / 'win00001.win').write_bytes(w1_bytes)
    (app / 'win00002.win').write_bytes(w2_bytes)
    (app / 'ww_wdws.ndx').write_bytes(b'    1 Overview\r\n    2 Detail\r\n')

    # Single file parse
    rep1 = wo.parse_window_file(app / 'win00001.win')
    assert rep1['title'] == 'Overview'
    assert rep1['file'] == 'win00001.win'
    assert rep1['width'] == 800
    assert rep1['height'] == 600
    assert rep1['screen_width'] == 1920
    assert rep1['screen_height'] == 1080
    assert rep1['bg_color'] == '#C8D2DC'
    assert rep1['comment'] == 'Plant overview'
    assert rep1['scripts']['on_show'] == 'Startup_Tag = 1;'
    assert rep1['object_count'] == 3
    assert set(rep1['tags_referenced']) == {'Startup_Tag', 'Tank_Level'}
    assert rep1['archestra_symbols'] == ['TankGauge']

    # Full offline report with out_dir (SVGs + HTML + appinfo.txt + report.json)
    out_dir = tmp_path / 'offline_report'
    full_rep = wo.build_offline_report(app, out_dir=out_dir)
    assert full_rep['mode'] == 'offline'
    assert full_rep['window_count'] == 2
    # The abbreviated, opaque symbol above is readable for inventory only.
    assert len(full_rep['errors']) == 1
    assert 'unsupported or incomplete ArchestrA' in full_rep['errors'][0]['error']
    assert full_rep['archestra_symbols'] == ['TankGauge']
    assert set(full_rep['tags_referenced']) == {'Startup_Tag', 'Tank_Level'}

    # Show Window link resolved target window number 2 -> 'Detail'
    btn_dict = full_rep['windows_by_title']['Overview']['objects'][1]
    assert btn_dict['links'][0]['windows'] == ['Detail']

    # Verify generated appinfo.txt & HTML integrate cleanly with windows.report_windows / parse_report!
    appinfo_map = wnd.report_windows((out_dir / 'appinfo.txt').read_bytes())
    assert appinfo_map == {'Overview': 'win00001.html', 'Detail': 'win00002.html'}
    parsed_overview = wnd.parse_report((out_dir / 'win00001.html').read_bytes())
    assert len(parsed_overview['objects']) == 3
    assert parsed_overview['window_scripts']['on_show'] == 'Startup_Tag = 1;'
    assert set(parsed_overview['tags']) == {'Startup_Tag', 'Tank_Level'}

    # Verify SVG & report.json exist and are valid
    for w in full_rep['windows']:
        svg_text = Path(w['svg_path']).read_text(encoding='utf-8')
        ET.fromstring(svg_text)
    loaded_json = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
    assert loaded_json['window_count'] == 2

    # Filtered window_titles (case-insensitive) & unknown error
    filtered = wo.build_offline_report(app, window_titles=['detail'])
    assert filtered['window_count'] == 1
    assert filtered['windows'][0]['title'] == 'Detail'

    with pytest.raises(ValueError, match='not found'):
        wo.build_offline_report(app, window_titles=['NonExistent'])


# ------------------------------------------------------------------ 3. SVG renderer tests


def test_render_window_svg_all_shapes_and_xml_escaping(tmp_path: Path):
    dib_data = b'\x28\x00\x00\x00' + b'\x00' * 40
    raw = _build_win(
        _win_header(title='SVG <Test> & "Quotes"', width=640, height=480, bg=(30, 40, 50)),
        [
            _rect_obj(10, 10, 100, 60),
            _roundrect_obj(110, 10, 200, 60, rx=14, ry=10),
            _ellipse_obj(210, 10, 280, 70),
            _line_obj(10, 80, 120, 110),
            _line_obj(130, 80, 230, 80, hv=True),
            _poly_obj([(10, 130), (50, 130), (30, 170)], closed=True),
            _poly_obj([(70, 130), (110, 150), (150, 130)], closed=False),
            _text_obj(10, 180, 260, 220, 'Line1 <A&B>\r\nLine2 "C"\x07', align=2),
            _button_obj(10, 230, 130, 265, 'Run & <Save>'),
            _bitmap_obj(150, 230, 230, 280, dib_data),
            _trend_obj(250, 230, 380, 290, historical=False),
            _trend_obj(390, 230, 520, 290, historical=True),
            _activex_obj(10, 300, 140, 350, kind='ocxgot', obj_type=21),
            _archestra_obj(160, 300, 320, 380, symbol_name='Motor<1>&A'),
        ],
    )

    svg_from_bytes = wo.render_window_svg(raw)
    svg_from_doc = wo.render_window_svg(wo.parse_win(raw))
    p = tmp_path / 'sample.win'
    p.write_bytes(raw)
    svg_from_path = wo.render_window_svg(p)
    assert svg_from_bytes == svg_from_doc == svg_from_path

    root = ET.fromstring(svg_from_bytes)
    assert root.tag.endswith('svg')
    assert root.attrib['width'] == '640'
    assert root.attrib['height'] == '480'
    assert '#1E2832' in svg_from_bytes
    assert '&lt;A&amp;B&gt;' in svg_from_bytes
    assert 'Run &amp; &lt;Save&gt;' in svg_from_bytes
    assert 'ArchestrA: Motor&lt;1&gt;&amp;A' in svg_from_bytes
    assert '\x07' not in svg_from_bytes


# ------------------------------------------------------------------ 4. Lossless offline object editor tests


def test_delete_object_by_index_and_bbox_and_ambiguity_rejection():
    dib_bytes = b'\x28\x00\x00\x00' + b'\x55' * 44
    got_payload = b'ActiveX_Secret_State_1234'
    raw = _build_win(
        _win_header(title='DeleteTest'),
        [
            _rect_obj(10, 10, 110, 60),
            _bitmap_obj(120, 10, 220, 80, dib_bytes),
            _activex_obj(230, 10, 330, 80, got_payload=got_payload),
            _rect_obj(400, 10, 450, 50),
            _rect_obj(400, 10, 450, 50),  # duplicate bbox
        ],
    )
    orig_doc = wo.parse_win(raw)

    # Delete index 0 -> DIB and ActiveX objects must remain 100% byte-for-byte identical!
    updated, info = wo.apply_object_ops_bytes(raw, [{'op': 'delete_object', 'object_index': 0}])
    assert info['object_count_before'] == 5
    assert info['object_count_after'] == 4
    new_doc = wo.parse_win(updated)
    assert new_doc.objects[0].to_bytes() == orig_doc.objects[1].to_bytes()
    assert new_doc.objects[1].to_bytes() == orig_doc.objects[2].to_bytes()

    # Delete by exact unique bbox [120, 10, 100, 70]
    updated2, info2 = wo.apply_object_ops_bytes(raw, [{'op': 'delete_object', 'bbox': [120, 10, 100, 70]}])
    assert info2['results'][0]['deleted_index'] == 1
    assert len(wo.parse_win(updated2).objects) == 4

    # Ambiguous bbox [400, 10, 50, 40] MUST be rejected
    with pytest.raises(ValueError, match='ambiguous bbox'):
        wo.apply_object_ops_bytes(raw, [{'op': 'delete_object', 'bbox': [400, 10, 50, 40]}])

    # Non-existent bbox MUST be rejected
    with pytest.raises(ValueError, match='no object found'):
        wo.apply_object_ops_bytes(raw, [{'op': 'delete_object', 'bbox': [999, 999, 10, 10]}])


def test_move_resize_object_across_rect_line_polygon_text_group_and_archestra():
    group = _obj_frame(
        _rec(wo.RID_OBJ_TYPE, _u32(4))
        + _bbox_rec(100, 100, 200, 150)
        + _rect_obj(100, 100, 150, 150)
        + _text_obj(155, 110, 195, 140, 'InGroup'),
        frame='group',
    )
    raw = _build_win(
        _win_header(title='MoveResize'),
        [
            _rect_obj(10, 20, 110, 70),                              # 0: Rect (100x50)
            _line_obj(10, 10, 50, 30),                               # 1: Line (40x20)
            _poly_obj([(0, 0), (100, 0), (50, 50)], closed=True),    # 2: Polygon (100x50)
            _text_obj(20, 30, 120, 50, 'Hello'),                     # 3: Text
            group,                                                   # 4: Group
            _archestra_obj(300, 200, 450, 300, native_size=(800, 400)),  # 5: ArchestrA
        ],
    )

    updated, info = wo.apply_object_ops_bytes(
        raw,
        [
            {'op': 'move_resize_object', 'object_index': 0, 'x': 50, 'y': 60, 'width': 200, 'height': 80},
            {'op': 'move_resize_object', 'object_index': 1, 'dx': 15, 'dy': -5},
            {'op': 'move_resize_object', 'object_index': 2, 'x': 10, 'y': 20, 'width': 200, 'height': 100},
            {'op': 'move_resize_object', 'object_index': 3, 'dx': 30, 'dy': 40},
            {'op': 'move_resize_object', 'object_index': 4, 'dx': 25, 'dy': -10},
            {'op': 'move_resize_object', 'object_index': 5, 'dx': 50, 'dy': 25},
        ],
    )
    assert info['changed'] is True
    doc = wo.parse_win(updated)

    # 0: Rect resized & moved
    assert doc.objects[0].location == {'x': 50, 'y': 60, 'width': 200, 'height': 80}
    # 1: Line endpoints shifted
    assert doc.objects[1].point_a == (25, 5)
    assert doc.objects[1].point_b == (65, 25)
    # 2: Polygon scaled 2x and moved to (10, 20)
    assert doc.objects[2].location == {'x': 10, 'y': 20, 'width': 200, 'height': 100}
    assert doc.objects[2].points == [(10, 20), (210, 20), (110, 120)]
    # 3: Text bbox and 0x38/0x39 shifted
    assert doc.objects[3].location == {'x': 50, 'y': 70, 'width': 100, 'height': 20}
    assert doc.objects[3].point_a == (50, 80)
    assert doc.objects[3].point_b == (45, 68)
    # 4: Group and children shifted coherently
    assert doc.objects[4].location == {'x': 125, 'y': 90, 'width': 100, 'height': 50}
    assert doc.objects[4].children[0].location == {'x': 125, 'y': 90, 'width': 50, 'height': 50}
    assert doc.objects[4].children[1].location == {'x': 180, 'y': 100, 'width': 40, 'height': 30}
    # 5: ArchestrA bbox moved, native design size 0x38/0x39 preserved!
    assert doc.objects[5].location == {'x': 350, 'y': 225, 'width': 150, 'height': 100}
    assert doc.objects[5].point_a == (800, 400)
    assert doc.objects[5].point_b == (800, 400)


def test_substitute_strings_captions_and_tooltips_and_cp1252_validation():
    link_with_tooltip = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(402))
        + _rec(wo.RID_LINK_SCRIPT, _cp1252('Motor_A = 1;'))  # MUST NOT be modified!
        + _rec(wo.RID_BYTECODE_B, b'\x01\x02\x03\x04')
        + _rec(wo.RID_TOOLTIP, b'Motor_A tooltip' + b'\x00' * (131 - len(b'Motor_A tooltip')))
    ])
    raw = _build_win(
        _win_header(title='Strings'),
        [
            _text_obj(10, 10, 120, 30, 'Motor_A Status', tooltip_131='Motor_A tip'),
            _button_obj(10, 40, 120, 75, 'Motor_A', links=link_with_tooltip),
        ],
    )

    # Scoped exact replacement on object 1 only
    updated, info = wo.apply_object_ops_bytes(
        raw,
        [{'op': 'substitute_strings', 'object_index': 1, 'replacements': {'Motor_A': 'Motor_B'}, 'exact': True}],
    )
    doc = wo.parse_win(updated)
    assert info['results'][0]['changed_records'] == 1
    assert doc.objects[0].caption == 'Motor_A Status'  # untouched
    assert doc.objects[1].caption == 'Motor_B'
    assert doc.objects[1].links[0]['statement'] == 'Motor_A = 1;'  # script untouched!
    assert doc.objects[1].tooltip == 'Motor_A tooltip'  # exact=True didn't match substring

    # Whole-window substring replacement updates both captions AND 131B tooltips (preserving 131B len)
    updated_all, info_all = wo.apply_object_ops_bytes(
        raw,
        [{'op': 'substitute_strings', 'replacements': {'Motor_A': 'Pump_1 °C'}}],
    )
    doc_all = wo.parse_win(updated_all)
    assert info_all['results'][0]['changed_records'] == 4  # 2 captions + 2 tooltips
    assert doc_all.objects[0].caption == 'Pump_1 °C Status'
    assert doc_all.objects[0].tooltip == 'Pump_1 °C tip'
    assert doc_all.objects[1].caption == 'Pump_1 °C'
    assert doc_all.objects[1].tooltip == 'Pump_1 °C tooltip'
    # Verify 131-byte fixed tooltip payload length preserved!
    tt_rec = next(r for r in doc_all.objects[1].link_records if isinstance(r, tlv.TlvRecord) and r.rid == wo.RID_TOOLTIP)
    assert len(tt_rec.payload) == 131
    assert doc_all.objects[1].links[0]['statement'] == 'Motor_A = 1;'  # script still untouched!

    # Reject non-CP1252 characters
    with pytest.raises(ValueError, match='CP1252'):
        wo.apply_object_ops_bytes(raw, [{'op': 'substitute_strings', 'replacements': {'Motor_A': '🚀'}}])


def test_style_object_colors_widths_and_fonts():
    raw = _build_win(
        _win_header(title='Styles'),
        [
            _rect_obj(10, 10, 100, 60, fill=(255, 255, 255), line=(0, 0, 0), line_width=1),
            _text_obj(10, 70, 160, 100, 'Styled Text', face='Arial', font_height=12),
            _button_obj(10, 110, 120, 145, 'Styled Btn', face='Tahoma', font_height=13),
        ],
    )

    updated, info = wo.apply_object_ops_bytes(
        raw,
        [
            {
                'op': 'style_object',
                'object_index': 0,
                'fill_color': '#112233',
                'line_color': (255, 128, 0),
                'line_width': 4,
                'line_style': 1,
            },
            {
                'op': 'style_object',
                'object_index': 1,
                'font_height': 20,
                'font_name': 'Consolas',
                'font_weight': 700,
                'font_italic': True,
            },
            {
                'op': 'style_object',
                'object_index': 2,
                'font_height': 16,
                'font_name': 'Segoe UI',
            },
        ],
    )
    assert info['changed'] is True
    doc = wo.parse_win(updated)

    assert doc.objects[0].brush['color_hex'] == '#112233'
    assert doc.objects[0].pen['color_hex'] == '#FF8000'
    assert doc.objects[0].pen['width'] == 4
    assert doc.objects[0].pen['style'] == 1

    assert doc.objects[1].font['face_name'] == 'Consolas'
    assert doc.objects[1].font['height'] == 20
    assert doc.objects[1].font['weight'] == 700
    assert doc.objects[1].font['italic'] is True

    assert doc.objects[2].font['face_name'] == 'Segoe UI'
    assert doc.objects[2].font['height'] == 16

    # Reject font styling on a Rectangle (no LOGFONTA)
    with pytest.raises(ValueError, match='LOGFONTA'):
        wo.apply_object_ops_bytes(raw, [{'op': 'style_object', 'object_index': 0, 'font_name': 'Arial'}])

    # Reject font_name > 31 bytes
    with pytest.raises(ValueError, match='31 CP1252 bytes'):
        wo.apply_object_ops_bytes(raw, [{'op': 'style_object', 'object_index': 1, 'font_name': 'A' * 32}])


def test_duplicate_object_preserves_links_and_compiled_bytecode_and_file_atomic_write(tmp_path: Path):
    bytecode_b = b'\xDE\xAD\xBE\xEF\x01\x02\x03\x04'
    action_link = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(402))
        + _rec(wo.RID_LINK_SCRIPT, _cp1252('Valve_Cmd = 1;'))
        + _rec(wo.RID_BYTECODE_B, bytecode_b)
    ])
    raw = _build_win(
        _win_header(title='DupTest'),
        [
            _button_obj(20, 30, 140, 70, 'Open', links=action_link),
        ],
    )

    win_file = tmp_path / 'win00001.win'
    win_file.write_bytes(raw)

    summary = wo.apply_object_ops_file(
        win_file,
        [{'op': 'duplicate_object', 'object_index': 0, 'dx': 150, 'dy': 25}],
    )
    assert summary['changed'] is True
    assert summary['object_count_before'] == 1
    assert summary['object_count_after'] == 2
    assert summary['results'][0]['new_index'] == 1

    reloaded = wo.parse_win(win_file.read_bytes())
    orig_btn, dup_btn = reloaded.objects[0], reloaded.objects[1]
    assert orig_btn.location == {'x': 20, 'y': 30, 'width': 120, 'height': 40}
    assert dup_btn.location == {'x': 170, 'y': 55, 'width': 120, 'height': 40}
    # Links + compiled bytecode MUST be byte-for-byte identical to source!
    assert b''.join(r.to_bytes() for r in dup_btn.link_records) == b''.join(r.to_bytes() for r in orig_btn.link_records)
    assert bytecode_b in dup_btn.to_bytes()

    # Re-applying empty ops list is a lossless no-op
    noop = wo.apply_object_ops_file(win_file, [])
    assert noop['changed'] is False


# ------------------------------------------------------------------ 5. Wave 6 offline link & action-script tests


def _synth_tags() -> dict[str, dict]:
    return {
        'Motor_Run': {'id': 2, 'name': 'Motor_Run', 'type': 'MemoryDisc'},
        'Enable_Perm': {'id': 3, 'name': 'Enable_Perm', 'type': 'IODisc'},
        'Batch_Count': {'id': 4, 'name': 'Batch_Count', 'type': 'MemoryInt'},
        'Alarm_Word': {'id': 5, 'name': 'Alarm_Word', 'type': 'IOInt'},
        'Tank_Temp': {'id': 6, 'name': 'Tank_Temp', 'type': 'MemoryReal'},
        'Status_Text': {'id': 7, 'name': 'Status_Text', 'type': 'MemoryMsg'},
        'Operator_Msg': {'id': 8, 'name': 'Operator_Msg', 'type': 'MemoryMsg'},
    }


def _compiled_tlv_bytes(compiled: qscript.CompiledBytecode) -> bytes:
    return b''.join(r.to_bytes() for r in compiled.to_tlv_records())


def _full_402_link(script: str, tags: dict[str, dict], *, slot: int = 0) -> bytes:
    parts = [
        _rec(wo.RID_LINK_TYPE, _u32(402)),
        _rec(0x8003, b'\x00'),
        _rec(0x8028, _u32(0)),
        _rec(0x8029, _u32(0)),
    ]
    for s_idx in range(13):
        if s_idx == slot:
            parts.append(_rec(wo.RID_ACTION_SLOT_FLAG, _u32(1)))
            parts.append(_rec(wo.RID_LINK_SCRIPT, _cp1252(script)))
            parts.append(_compiled_tlv_bytes(qscript.compile_script(script, tags)))
        else:
            parts.append(_rec(wo.RID_ACTION_SLOT_FLAG, _u32(0)))
    parts.extend([
        _rec(0x803B, _u32(0)),
        _rec(0x8048, _u32(0)),
        _rec(0x8049, _u32(0)),
        _rec(0x803F, _u32(0)),
    ])
    return b''.join(parts)


def _assert_all_bytecode_valid(raw_win: bytes) -> list[dict]:
    recs = tlv.parse(raw_win, stop_at_sentinel=False, strict=False)
    assert tlv.serialize(recs) == raw_win
    inspected = []
    for idx, rec in enumerate(recs):
        if rec.rid in (0x802B, 0x802C, 0x802D):
            info = bytecode.inspect_bytecode_tag_refs(rec.rid, rec.payload)
            assert info['supported'], f'Bytecode 0x{rec.rid:X} failed validation: {info}'
            if rec.rid == 0x802C:
                assert recs[idx + 1].rid == 0x802B
                assert len(recs[idx + 1].payload) == info['declared_length']
            inspected.append(info)
    return inspected


@pytest.mark.parametrize('fmt_ver', [2020, 2160])
def test_set_link_expression_discrete_analog_comparison_dotfield_and_string(fmt_ver: int):
    tags = _synth_tags()
    vis_bc = _compiled_tlv_bytes(qscript.compile_expression('Motor_Run', tags, expected_type='discrete'))
    dis_bc = _compiled_tlv_bytes(qscript.compile_expression('Enable_Perm', tags, expected_type='discrete'))
    ana_bc = _compiled_tlv_bytes(qscript.compile_expression('Tank_Temp', tags, expected_type='real'))
    str_bc = _compiled_tlv_bytes(qscript.compile_expression('Status_Text', tags, expected_type='message'))
    fill_bc = _compiled_tlv_bytes(qscript.compile_expression('Motor_Run', tags, expected_type='discrete'))

    btn_links = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(581)) + _rec(0x8003, b'\x00') + _rec(wo.RID_LINK_EXPR, _cp1252('Motor_Run')) + vis_bc + _rec(0x8007, _u32(1)),
        _rec(wo.RID_LINK_TYPE, _u32(585)) + _rec(0x8003, b'\x00') + _rec(wo.RID_LINK_EXPR, _cp1252('Enable_Perm')) + dis_bc + _rec(0x8039, _u32(1)),
    ])
    val_links = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(611)) + _rec(0x8003, b'\x00') + _rec(wo.RID_LINK_EXPR, _cp1252('Tank_Temp')) + ana_bc + _rec(0x8010, _u32(0)),
    ])
    str_links = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(612)) + _rec(0x8003, b'\x00') + _rec(wo.RID_LINK_EXPR, _cp1252('Status_Text')) + str_bc + _rec(0x8010, _u32(0)),
    ])
    rect_links = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(301)) + _rec(0x8003, b'\x00') + _rec(wo.RID_LINK_EXPR, _cp1252('Motor_Run')) + fill_bc + _rec(0x8005, _u32(0x00FF00)) + _rec(0x8006, _u32(0x0000FF)),
    ])

    raw = _build_win(
        _win_header(title='LinkExprTest', format_version=fmt_ver),
        [
            _button_obj(10, 10, 130, 50, 'Run', links=btn_links),
            _text_obj(150, 10, 270, 40, '###', links=val_links),
            _text_obj(150, 60, 320, 90, 'Msg', links=str_links),
            _rect_obj(10, 70, 110, 120, links=rect_links),
        ],
    )

    updated, summary = wo.apply_object_ops_bytes(
        raw,
        [
            {'op': 'set_link_expression', 'object_index': 0, 'link': 'visibility', 'expression': 'Motor_Run == 1 AND Alarm_Word.03'},
            {'op': 'set_link_expression', 'bbox': [10, 10, 120, 40], 'link_kind': 'disable', 'expression': 'NOT Enable_Perm'},
            {'op': 'set_link_expression', 'object_index': 1, 'link_type': 611, 'expression': 'Batch_Count + 10'},
            {'op': 'set_link_expression', 'object_index': 2, 'link_kind': 'value_display_string', 'expression': 'Status_Text + " OK"'},
            {'op': 'set_link_expression', 'object_index': 3, 'link_index': 0, 'expression': 'Alarm_Word >= 5'},
        ],
        tag_by_name=tags,
        compile_expression=qscript.compile_expression,
    )
    assert summary['changed'] is True
    assert summary['ops_applied'] == 5
    assert summary['results'][2]['expected_type'] == 'real'

    doc = wo.parse_win(updated)
    assert doc.objects[0].links[0]['expression'] == 'Motor_Run == 1 AND Alarm_Word.03'
    assert doc.objects[0].links[1]['expression'] == 'NOT Enable_Perm'
    assert doc.objects[1].links[0]['expression'] == 'Batch_Count + 10'
    assert doc.objects[2].links[0]['expression'] == 'Status_Text + " OK"'
    assert doc.objects[3].links[0]['expression'] == 'Alarm_Word >= 5'

    # Verify auxiliary records (0x8005, 0x8006, 0x8007, 0x8039) survived intact!
    btn_rids = [r.rid for r in doc.objects[0].link_records if isinstance(r, tlv.TlvRecord)]
    assert 0x8007 in btn_rids and 0x8039 in btn_rids
    rect_rids = [r.rid for r in doc.objects[3].link_records if isinstance(r, tlv.TlvRecord)]
    assert 0x8005 in rect_rids and 0x8006 in rect_rids

    # Verify Value Display Analog (611) emitted the 0x12 INT->REAL cast in Stream 2!
    val_b_recs = [r.payload for r in doc.objects[1].link_records if isinstance(r, tlv.TlvRecord) and r.rid == 0x802B]
    assert len(val_b_recs) == 2
    assert val_b_recs[1][0] == 0x12  # INT -> REAL coercion at P-code root

    # Verify EVERY bytecode record parses cleanly and contains expected tag/dotfield IDs!
    _assert_all_bytecode_valid(updated)
    vis_b_recs = [r.payload for r in doc.objects[0].link_records if isinstance(r, tlv.TlvRecord) and r.rid == 0x802B]
    s2_vis = bytecode.inspect_bytecode_tag_refs(0x802B, vis_b_recs[1], stream_kind='pcode')
    assert s2_vis['unique_tag_ids'] == [2, 5]  # Motor_Run (2) and Alarm_Word (5)
    assert any(ref['dotfield'] == 0x0026 + 3 for ref in s2_vis['tag_refs'])  # .03 bitfield


def test_set_link_expression_direct_tag_0x8009_0x802a():
    tags = _synth_tags()
    direct_links = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(609))
        + _rec(0x8003, b'\x00')
        + _rec(wo.RID_LINK_TAG, _cp1252('Status_Text'))
        + _rec(wo.RID_DIRECT_TAG_ID, _u32(7))
        + _rec(0x8015, _u32(1)),
        _rec(wo.RID_LINK_TYPE, _u32(401))
        + _rec(0x8003, b'\x00')
        + _rec(wo.RID_LINK_TAG, _cp1252('Motor_Run')),  # no 0x802A yet -> inserted!
    ])
    raw = _build_win(_win_header(title='DirectTagWin'), [_button_obj(20, 20, 140, 60, 'Edit', links=direct_links)])

    updated, summary = wo.apply_object_ops_bytes(
        raw,
        [
            {'op': 'set_link_expression', 'object_index': 0, 'link_type': 609, 'expression': 'Operator_Msg'},
            {'op': 'set_link_expression', 'object_index': 0, 'link_kind': 'discrete_value', 'expression': 'Enable_Perm'},
        ],
        tag_by_name=tags,
    )
    assert summary['changed'] is True
    assert summary['results'][0]['kind'] == 'direct_tag'
    assert summary['results'][0]['tag_id'] == 8
    assert summary['results'][1]['tag_id'] == 3

    doc = wo.parse_win(updated)
    assert doc.objects[0].links[0]['tagname'] == 'Operator_Msg'
    assert doc.objects[0].links[1]['tagname'] == 'Enable_Perm'
    id_vals = [
        tlv.decode_u32(r.payload)
        for r in doc.objects[0].link_records
        if isinstance(r, tlv.TlvRecord) and r.rid == wo.RID_DIRECT_TAG_ID
    ]
    assert id_vals == [8, 3]

    with pytest.raises(ValueError, match='does not exist in tag_by_name'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_link_expression', 'object_index': 0, 'link_type': 609, 'expression': 'GhostTag'}],
            tag_by_name=tags,
        )


def test_set_action_script_assignment_if_else_show_hideself_and_triggers():
    tags = _synth_tags()
    btn1_links = _links_block([_full_402_link('Motor_Run = 1;', tags, slot=0)])
    # Simplified synthetic 402 without 0x803C table
    btn2_links = _links_block([
        _rec(wo.RID_LINK_TYPE, _u32(402))
        + _rec(wo.RID_LINK_SCRIPT, _cp1252('HideSelf;'))
        + _compiled_tlv_bytes(qscript.compile_script('HideSelf;', tags))
    ])
    raw = _build_win(
        _win_header(title='ActionWin', format_version=2160),
        [
            _button_obj(10, 10, 130, 50, 'Primary', links=btn1_links),
            _button_obj(150, 10, 270, 50, 'Close', links=btn2_links),
        ],
    )

    new_script_1 = 'IF Motor_Run == 1 THEN\r\n    Batch_Count = Batch_Count + 1;\r\n    Show "Detail";\r\nELSE\r\n    HideSelf;\r\nENDIF;'
    new_script_while = 'Motor_Run = 1;'
    updated, summary = wo.apply_object_ops_bytes(
        raw,
        [
            {'op': 'set_action_script', 'object_index': 0, 'script': new_script_1},
            {'op': 'set_action_script', 'bbox': [10, 10, 120, 40], 'trigger': 'while_left_down', 'script': new_script_while},
            {'op': 'set_action_script', 'object_index': 1, 'script': 'Enable_Perm = 0;\r\nHideSelf;'},
        ],
        tag_by_name=tags,
        compile_script=qscript.compile_script,
    )
    assert summary['changed'] is True
    assert summary['results'][0]['trigger'] == 'on_left_click'
    assert summary['results'][1]['trigger'] == 'while_left_down'

    doc = wo.parse_win(updated)
    assert doc.objects[0].links[0]['statement'] == new_script_1
    assert doc.objects[0].links[0]['trigger_scripts'] == {
        'on_left_click': new_script_1,
        'while_left_down': new_script_while,
    }
    assert doc.objects[1].links[0]['statement'] == 'Enable_Perm = 0;\r\nHideSelf;'
    _assert_all_bytecode_valid(updated)

    # Now button 0 has two active triggers -> omitting trigger must ask to disambiguate!
    with pytest.raises(ValueError, match='multiple active action script triggers'):
        wo.apply_object_ops_bytes(
            updated,
            [{'op': 'set_action_script', 'object_index': 0, 'script': 'HideSelf;'}],
            tag_by_name=tags,
            compile_script=qscript.compile_script,
        )


def test_set_link_and_action_preserves_dib_activex_and_archestra_byte_for_byte():
    tags = _synth_tags()
    dib_data = struct.pack('<IIIHHIIIIII', 40, 4, 4, 1, 24, 0, 48, 0, 0, 0, 0) + bytes(range(48))
    got_payload = b'\xCA\xFE\xBA\xBE' * 12
    vis_bc = _compiled_tlv_bytes(qscript.compile_expression('Motor_Run', tags, expected_type='discrete'))
    btn_links = _links_block([
        _full_402_link('Motor_Run = 1;', tags, slot=0),
        _rec(wo.RID_LINK_TYPE, _u32(581)) + _rec(wo.RID_LINK_EXPR, _cp1252('Motor_Run')) + vis_bc + _rec(0x8007, _u32(1)),
    ])
    raw = _build_win(
        _win_header(title='PreservationWin', format_version=2160, extra_2017=True),
        [
            _bitmap_obj(10, 10, 90, 90, dib_data),
            _activex_obj(100, 10, 220, 90, got_payload=got_payload),
            _archestra_obj(230, 10, 400, 120, symbol_name='MixerGraphic', tags=['Motor_Run', 'Tank_Temp']),
            _button_obj(10, 110, 150, 150, 'Control', links=btn_links),
        ],
    )
    orig_doc = wo.parse_win(raw)

    updated, _ = wo.apply_object_ops_bytes(
        raw,
        [
            {'op': 'set_link_expression', 'object_index': 3, 'link': 'visibility', 'expression': 'Motor_Run AND Enable_Perm'},
            {'op': 'set_action_script', 'object_index': 3, 'script': 'Motor_Run = 0;\r\nHideSelf;'},
        ],
        tag_by_name=tags,
        compile_expression=qscript.compile_expression,
        compile_script=qscript.compile_script,
    )
    new_doc = wo.parse_win(updated)
    # Bitmap (DIB), ActiveX (GOT), and ArchestrA (0x01A2) MUST remain 100% byte-for-byte identical!
    for untouched_idx in (0, 1, 2):
        assert new_doc.objects[untouched_idx].to_bytes() == orig_doc.objects[untouched_idx].to_bytes()
    assert new_doc.objects[3].links[0]['statement'] == 'Motor_Run = 0;\r\nHideSelf;'
    assert new_doc.objects[3].links[1]['expression'] == 'Motor_Run AND Enable_Perm'
    _assert_all_bytecode_valid(updated)


def test_set_link_and_action_precompiled_records_and_error_handling():
    tags = _synth_tags()
    btn_links = _links_block([
        _full_402_link('Motor_Run = 1;', tags, slot=0),
        _rec(wo.RID_LINK_TYPE, _u32(581)) + _rec(wo.RID_LINK_EXPR, _cp1252('Motor_Run')),
    ])
    raw = _build_win(_win_header(title='ErrWin'), [_button_obj(10, 10, 130, 50, 'Go', links=btn_links)])

    # Pre-compiled bytecode_records work without passing compile_expression / tag_by_name!
    pre = qscript.compile_expression('Enable_Perm', tags, expected_type='discrete').to_tlv_records()
    updated, _ = wo.apply_object_ops_bytes(
        raw,
        [{'op': 'set_link_expression', 'object_index': 0, 'link': 'visibility', 'expression': 'Enable_Perm', 'bytecode_records': pre}],
    )
    assert wo.parse_win(updated).objects[0].links[1]['expression'] == 'Enable_Perm'
    _assert_all_bytecode_valid(updated)

    # UnsupportedQuickScriptError propagates cleanly on unknown tag or unsupported construct
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='Unknown tag'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_link_expression', 'object_index': 0, 'link': 'visibility', 'expression': 'NoSuchTag == 1'}],
            tag_by_name=tags,
            compile_expression=qscript.compile_expression,
        )
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='#ThisControl'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_action_script', 'object_index': 0, 'script': '#ThisControl.Refresh();'}],
            tag_by_name=tags,
            compile_script=qscript.compile_script,
        )
    # Missing compiler/tag_by_name rejected cleanly
    with pytest.raises(ValueError, match='requires tag_by_name and compile_expression'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_link_expression', 'object_index': 0, 'link': 'visibility', 'expression': 'Enable_Perm'}],
        )
    # Targeting 402 with set_link_expression rejected
    with pytest.raises(ValueError, match='use set_action_script'):
        wo.apply_object_ops_bytes(
            raw,
            [{'op': 'set_link_expression', 'object_index': 0, 'link_type': 402, 'expression': 'Enable_Perm'}],
            tag_by_name=tags,
            compile_expression=qscript.compile_expression,
        )


def test_style_object_recursive_group_and_cell():
    child_rect = _rect_obj(10, 10, 110, 50, fill=(191, 191, 255), line=(255, 255, 255))
    child_text = _text_obj(20, 20, 90, 40, 'Label', face='MS Sans Serif', font_height=14)
    group_obj = _obj_frame(
        b''.join([
            _rec(wo.RID_OBJ_TYPE, _u32(11)),
            _bbox_rec(10, 10, 110, 50),
            child_rect,
            child_text,
        ]),
        frame='group',
    )
    raw = _build_win(_win_header(title='RecStyle'), [group_obj])

    # Non-recursive font styling on Group fails because Group itself has no LOGFONTA
    with pytest.raises(ValueError, match='no LOGFONTA'):
        wo.apply_object_ops_bytes(raw, [{'op': 'style_object', 'object_index': 0, 'font_name': 'Tahoma'}])

    # Recursive styling updates child Rectangle brush/pen AND child Text font cleanly
    updated, summary = wo.apply_object_ops_bytes(
        raw,
        [{
            'op': 'style_object',
            'object_index': 0,
            'fill_color': '#FFFFFF',
            'line_color': '#808080',
            'font_name': 'Tahoma',
            'recursive': True,
        }],
    )
    assert summary['changed'] is True
    assert summary['results'][0]['recursive'] is True
    assert summary['results'][0]['styled_objects'] == 2
    doc = wo.parse_win(updated)
    r_child, t_child = doc.objects[0].children
    assert r_child.to_dict()['brush']['color_hex'] == '#FFFFFF'
    assert r_child.to_dict()['pen']['color_hex'] == '#808080'
    assert t_child.to_dict()['font']['face_name'] == 'Tahoma'


def test_set_tooltip_add_update_and_clear_offline():
    """Verify set_tooltip adds Link 483, updates in place preserving 0x804A ID, and removes cleanly."""
    rect = _rect_obj(10, 20, 160, 80, fill=(255, 255, 255), line=(148, 163, 184))
    raw = _build_win(_win_header(title='TooltipWin'), [rect])

    # 1. Add tooltip to object with no existing links
    raw1, s1 = wo.apply_object_ops_bytes(
        raw, [{'op': 'set_tooltip', 'object_index': 0, 'tooltip': 'First description – A'}]
    )
    assert s1['changed'] is True
    assert s1['results'][0]['before'] is None
    assert s1['results'][0]['after'] == 'First description – A'
    d1 = wo.parse_win(raw1)
    assert d1.objects[0].tooltip == 'First description – A'
    assert d1.objects[0].links[0]['type'] == 'Tooltip'
    uid1 = next(r.payload for r in d1.objects[0].link_records if r.rid == 0x804A)

    # 2. Update tooltip in place (preserves original 0x804A ID)
    raw2, s2 = wo.apply_object_ops_bytes(
        raw1, [{'op': 'set_tooltip', 'object_index': 0, 'tooltip': 'Updated description – B'}]
    )
    assert s2['results'][0]['before'] == 'First description – A'
    assert s2['results'][0]['after'] == 'Updated description – B'
    d2 = wo.parse_win(raw2)
    assert d2.objects[0].tooltip == 'Updated description – B'
    uid2 = next(r.payload for r in d2.objects[0].link_records if r.rid == 0x804A)
    assert uid2 == uid1

    # 3. Clear tooltip -> Link 483 and empty 0x31..0x800F wrapper removed cleanly
    raw3, s3 = wo.apply_object_ops_bytes(
        raw2, [{'op': 'set_tooltip', 'object_index': 0, 'tooltip': ''}]
    )
    assert s3['results'][0]['removed'] == 1
    d3 = wo.parse_win(raw3)
    assert d3.objects[0].tooltip is None
    assert d3.objects[0].link_records == []
    assert wo.serialize_win(d3) == raw3
