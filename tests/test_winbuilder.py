"""Tests for 100% offline .win binary creator (intouch_mcp.winbuilder)."""
from __future__ import annotations

from pathlib import Path
import struct
import xml.etree.ElementTree as ET

import pytest

from intouch_mcp import binscripts
from intouch_mcp import bytecode
from intouch_mcp import design
from intouch_mcp import resolution
from intouch_mcp import tagdb
from intouch_mcp import tlv
from intouch_mcp import winbuilder as wb
from intouch_mcp import winfiles
from intouch_mcp import winobjects


# ------------------------------------------------------------------ test screen builders


def _full_static_screen(
    *,
    title: str = 'Café Menu',
    comment: str = 'Pressure control – overview',
    window_type: str = 'Replace',
    width: int = 1280,
    height: int = 768,
    left: int = 0,
    top: int = 0,
    frame_style: str = 'None',
    title_bar: bool = False,
    close_button: bool = False,
    size_controls: bool = False,
    background: str = '#1E2A38',
) -> design.Screen:
    objects = [
        design.Graphic(
            id='bg_panel',
            kind='rectangle',
            x=16,
            y=16,
            width=360,
            height=180,
            fill='#F0F4F8',
            stroke='#334155',
        ),
        design.Graphic(
            id='status_lamp',
            kind='ellipse',
            x=400,
            y=32,
            width=64,
            height=64,
            fill='#22C55E',
            stroke='#14532D',
        ),
        design.Graphic(
            id='hdr_title',
            kind='text',
            x=28,
            y=28,
            width=320,
            height=36,
            text='Pressure – Line 1',
            text_color='#0F172A',
            font='Arial',
            font_size=18,
            bold=True,
            align='Center',
        ),
        design.Graphic(
            id='lbl_right',
            kind='text',
            x=28,
            y=76,
            width=300,
            height=24,
            text='Quick view – A',
            text_color='#475569',
            font='Tahoma',
            font_size=11,
            bold=False,
            align='Right',
        ),
        design.Graphic(
            id='btn_nav',
            kind='button',
            x=28,
            y=120,
            width=160,
            height=44,
            text='Café Menu',
            text_color='#1E3A8A',
            font='Tahoma',
            font_size=12,
            bold=True,
            align='Center',
        ),
        design.Graphic(
            id='btn_confirm',
            kind='button',
            x=204,
            y=120,
            width=150,
            height=44,
            text='Confirm',
            text_color='#111827',
            font='Arial',
            font_size=10,
            bold=False,
            align='Left',
        ),
    ]
    return design.Screen(
        title=title,
        comment=comment,
        width=width,
        height=height,
        window_type=window_type,
        left=left,
        top=top,
        frame_style=frame_style,
        title_bar=title_bar,
        close_button=close_button,
        size_controls=size_controls,
        background=background,
        objects=objects,
    )


# ------------------------------------------------------------------ can_build_screen_offline


def test_can_build_screen_offline_accepts_pure_graphic_screens():
    screen = _full_static_screen()
    ok, reasons = wb.can_build_screen_offline(screen)
    assert ok is True
    assert reasons == []

    empty = design.Screen(title='EmptyScreen', width=640, height=480, objects=[])
    assert wb.can_build_screen_offline(empty) == (True, [])

    dashboard = design.pile_dashboard(title='Pile Dashboard', count=5)
    assert wb.can_build_screen_offline(dashboard) == (True, [])

    popup = design.popup_window('Alert', width=360, height=200)
    assert wb.can_build_screen_offline(popup) == (True, [])


@pytest.mark.parametrize(
    ('screen', 'expected_substring'),
    [
        (
            design.Screen(title='WithOnShow', on_show='Flag = 1;'),
            'on_show',
        ),
        (
            design.Screen(title='WithWhileShowing', while_showing='Tick = Tick + 1;'),
            'while_showing',
        ),
        (
            design.Screen(title='WithOnHide', on_hide='Flag = 0;'),
            'on_hide',
        ),
        (
            design.Screen(
                title='WithValueDisplay',
                objects=[
                    design.Graphic(
                        id='val1', kind='text', x=10, y=10, width=100, height=24, text='#', tag='Pressure_PV'
                    )
                ],
            ),
            'value display',
        ),
        (
            design.Screen(
                title='WithUserInput',
                objects=[
                    design.Graphic(
                        id='inp1',
                        kind='text',
                        x=10,
                        y=10,
                        width=100,
                        height=24,
                        text='#',
                        tag='Setpoint_SP',
                        value_type='analog',
                        input=design.UserInput(message='Enter SP', min=0.0, max=100.0),
                    )
                ],
            ),
            'user input',
        ),
        (
            design.Screen(
                title='WithVisibility',
                objects=[
                    design.Graphic(
                        id='rect_vis',
                        kind='rectangle',
                        x=10,
                        y=10,
                        width=80,
                        height=40,
                        visible_when='PumpRun == 1',
                    )
                ],
            ),
            'visible_when',
        ),
        (
            design.Screen(
                title='WithFillWhen',
                objects=[
                    design.Graphic(
                        id='lamp_fill',
                        kind='ellipse',
                        x=10,
                        y=10,
                        width=40,
                        height=40,
                        fill_when=design.FillWhen(expression='MotorOn == 1'),
                    )
                ],
            ),
            'fill_when',
        ),
        (
            design.Screen(
                title='WithTextColorWhen',
                objects=[
                    design.Graphic(
                        id='txt_col',
                        kind='text',
                        x=10,
                        y=10,
                        width=120,
                        height=24,
                        text='Alarm',
                        text_color_when=design.TextColorWhen(expression='AlarmActive == 1'),
                    )
                ],
            ),
            'text_color_when',
        ),
        (
            design.Screen(
                title='WithDisabledWhen',
                objects=[
                    design.Graphic(
                        id='btn_dis',
                        kind='button',
                        x=10,
                        y=10,
                        width=120,
                        height=36,
                        text='Start',
                        disabled_when='Interlock == 1',
                    )
                ],
            ),
            'disabled_when',
        ),
        (
            design.Screen(
                title='WithShowWindow',
                objects=[
                    design.Graphic(
                        id='btn_show',
                        kind='button',
                        x=10,
                        y=10,
                        width=120,
                        height=36,
                        text='Open',
                        show_window='Detail',
                    )
                ],
            ),
            'show_window',
        ),
        (
            design.Screen(
                title='WithHideWindow',
                objects=[
                    design.Graphic(
                        id='btn_hide',
                        kind='button',
                        x=10,
                        y=10,
                        width=120,
                        height=36,
                        text='Close',
                        hide_window='OtherWin',
                    )
                ],
            ),
            'hide_window',
        ),
        (
            design.Screen(
                title='WithActionScript',
                objects=[
                    design.Graphic(
                        id='btn_act',
                        kind='button',
                        x=10,
                        y=10,
                        width=120,
                        height=36,
                        text='Run',
                        on_left_up='StartCmd = 1;',
                    )
                ],
            ),
            'on_left_up',
        ),
    ],
)
def test_can_build_screen_offline_rejects_dynamic_features(screen: design.Screen, expected_substring: str):
    ok, reasons = wb.can_build_screen_offline(screen)
    assert ok is False
    assert reasons
    assert any(expected_substring in reason for reason in reasons)

    with pytest.raises(ValueError, match=expected_substring):
        wb.build_win_bytes(screen)


# ------------------------------------------------------------------ build_win_bytes round-trip


@pytest.mark.parametrize('format_version', [2020, 2160])
@pytest.mark.parametrize('window_type', ['Replace', 'Overlay', 'Popup'])
def test_build_win_bytes_full_roundtrip_all_parsers(tmp_path: Path, format_version: int, window_type: str):
    is_popup = window_type == 'Popup'
    screen = _full_static_screen(
        title='Café Menu',
        comment='Pressure – overview',
        window_type=window_type,
        width=600 if is_popup else 1280,
        height=400 if is_popup else 768,
        left=120 if is_popup else 0,
        top=80 if is_popup else 0,
        frame_style='Single' if is_popup else 'None',
        title_bar=is_popup,
        close_button=is_popup,
        size_controls=False,
    )
    screen_res = (1920, 1080) if format_version == 2160 else (1280, 768)

    data = wb.build_win_bytes(
        screen,
        format_version=format_version,
        screen_resolution=screen_res,
    )

    # Determinism check
    assert data == wb.build_win_bytes(screen, format_version=format_version, screen_resolution=screen_res)

    # 1. tlv.parse() & tlv.serialize() exact round-trip
    recs = tlv.parse(data)
    assert tlv.serialize(recs) == data
    assert recs[0].rid == wb.RID_FILE_START
    assert recs[-2].rid == wb.RID_OBJECTS_END
    assert recs[-1].rid == wb.RID_EOF and recs[-1].count == 0

    header_rids = [r.rid for r in recs if r.rid != wb.RID_OBJ_START]
    if format_version == 2160:
        assert wb.RID_2017_EXT_A in header_rids
        assert wb.RID_2017_EXT_B in header_rids
    else:
        assert wb.RID_2017_EXT_A not in header_rids
        assert wb.RID_2017_EXT_B not in header_rids

    # Verify exact window_type (0x1E), frame_style (0x16), title_bar (0x15), close_button (0x1A), WS_* (0x3A)
    win_type_rec = tlv.find_record(recs, wb.RID_WINDOW_TYPE)
    assert win_type_rec is not None
    assert tlv.decode_i32(win_type_rec.payload) == {'Overlay': 40, 'Replace': 41, 'Popup': 42}[window_type]

    style_rec = tlv.find_record(recs, wb.RID_WIN32_STYLE)
    assert style_rec is not None
    expected_style = 0x54C80000 if is_popup else 0x54000000
    assert tlv.decode_u32(style_rec.payload) == expected_style

    # 2. binscripts.read_win_metadata()
    win_file = tmp_path / f'win_{format_version}_{window_type}.win'
    win_file.write_bytes(data)
    meta = binscripts.read_win_metadata(win_file)
    assert meta['window_type'] == window_type
    assert meta['title'] == 'Café Menu'
    assert meta['comment'] == 'Pressure – overview'
    assert meta['bg_color'] == '#1E2A38'
    assert meta['width'] == screen.width
    assert meta['height'] == screen.height
    assert meta['screen_width'] == screen_res[0]
    assert meta['screen_height'] == screen_res[1]
    assert meta['scripts'] == {
        'on_show': '',
        'while_showing': '',
        'on_hide': '',
        'while_showing_ms': None,
    }

    # 3. resolution.header()
    hdr = resolution.header(data)
    assert hdr[resolution.RID_FORMAT_VERSION] == format_version
    assert hdr[resolution.SCREEN_WIDTH] == screen_res[0]
    assert hdr[resolution.SCREEN_HEIGHT] == screen_res[1]
    assert hdr[resolution.WINDOW_X] == screen.left
    assert hdr[resolution.WINDOW_Y] == screen.top
    assert hdr[resolution.WIDTH] == screen.width
    assert hdr[resolution.HEIGHT] == screen.height

    # 4. winobjects.parse_win(), serialize_win(), report, & render_window_svg()
    doc = winobjects.parse_win(data)
    assert winobjects.serialize_win(doc) == data
    doc_hdr = doc.header_metadata()
    assert doc_hdr['title'] == 'Café Menu'
    assert doc_hdr['comment'] == 'Pressure – overview'
    assert doc_hdr['format_version'] == format_version
    assert doc_hdr['bg_color'] == '#1E2A38'
    assert len(doc.objects) == len(screen.objects)

    # Verify all 4 primitives and their properties
    rect_obj, ellipse_obj, text_center, text_right, btn_nav, btn_confirm = doc.objects

    assert rect_obj.object_type == 'Rectangle'
    assert rect_obj.object_type_id == 9
    assert rect_obj.bbox == (16, 16, 376, 196)
    assert rect_obj.brush['color_hex'] == '#F0F4F8'
    assert rect_obj.pen['color_hex'] == '#334155'

    assert ellipse_obj.object_type == 'Ellipse'
    assert ellipse_obj.object_type_id == 3
    assert ellipse_obj.bbox == (400, 32, 464, 96)
    assert ellipse_obj.brush['color_hex'] == '#22C55E'
    assert ellipse_obj.pen['color_hex'] == '#14532D'

    assert text_center.object_type == 'Text'
    assert text_center.object_type_id == 13
    assert text_center.caption == 'Pressure – Line 1'
    assert text_center.align == 1  # Center
    assert text_center.pen['color_hex'] == '#0F172A'
    assert text_center._first_record(winobjects.RID_FONT) is not None
    assert len(text_center._first_record(winobjects.RID_FONT).payload) == 60
    assert text_center.font['face_name'] == 'Arial'
    assert text_center.font['weight'] == 700
    assert text_center.font['height'] > 0
    assert text_center._first_record(winobjects.RID_OBJ_ID_A) is not None

    assert text_right.object_type == 'Text'
    assert text_right.caption == 'Quick view – A'
    assert text_right.align == 2  # Right
    assert text_right.font['face_name'] == 'Tahoma'
    assert text_right.font['weight'] == 400
    assert text_right.object_id != text_center.object_id

    assert btn_nav.object_type == 'Button'
    assert btn_nav.object_type_id == 17
    assert btn_nav.caption == 'Café Menu'
    assert btn_nav.pen['color_hex'] == '#1E3A8A'
    assert btn_nav._first_record(winobjects.RID_BUTTON_FONT) is not None
    assert len(btn_nav._first_record(winobjects.RID_BUTTON_FONT).payload) == 60
    assert btn_nav.font['face_name'] == 'Tahoma'
    assert btn_nav.font['weight'] == 700
    assert btn_nav._first_record(winobjects.RID_OBJ_ID_B) is not None

    assert btn_confirm.object_type == 'Button'
    assert btn_confirm.caption == 'Confirm'
    assert btn_confirm.object_id != btn_nav.object_id
    # All Text & Button IDs across the screen are unique and non-zero
    obj_ids = [o.object_id for o in (text_center, text_right, btn_nav, btn_confirm)]
    assert all(oid is not None and oid > 0 for oid in obj_ids)
    assert len(set(obj_ids)) == 4

    # Render SVG and validate well-formed XML containing all 4 primitives and accented captions
    svg = winobjects.render_window_svg(doc)
    svg_root = ET.fromstring(svg)
    assert svg_root.tag.endswith('svg')
    assert 'Pressure – Line 1' in svg
    assert 'Café Menu' in svg
    assert 'data-type="Rectangle"' in svg
    assert 'data-type="Ellipse"' in svg
    assert 'data-type="Text"' in svg
    assert 'data-type="Button"' in svg

    # 5. resolution.rescale_win_bytes() round-trip
    target_w, target_h = (1024, 768) if format_version == 2160 else (1920, 1080)
    rescaled_bytes, info = resolution.rescale_win_bytes(data, target_w, target_h)
    assert info['changed'] is True
    assert info['source_screen'] == list(screen_res)
    assert info['target_screen'] == [target_w, target_h]
    assert info['scaled_counts']['bbox'] == len(screen.objects)
    assert info['scaled_counts']['fonts'] == 4  # 2 Text + 2 Button LOGFONTA records

    # Re-parse rescaled bytes through all parsers
    assert tlv.serialize(tlv.parse(rescaled_bytes)) == rescaled_bytes
    rescaled_hdr = resolution.header(rescaled_bytes)
    assert rescaled_hdr[resolution.SCREEN_WIDTH] == target_w
    assert rescaled_hdr[resolution.SCREEN_HEIGHT] == target_h
    rescaled_doc = winobjects.parse_win(rescaled_bytes)
    assert len(rescaled_doc.objects) == len(screen.objects)
    assert rescaled_doc.title == 'Café Menu'
    assert ET.fromstring(winobjects.render_window_svg(rescaled_doc)).tag.endswith('svg')


def test_build_win_bytes_empty_screen_and_frame_styles(tmp_path: Path):
    screen = design.Screen(
        title='DoubleFramed',
        comment='',
        width=480,
        height=320,
        window_type='Popup',
        left=50,
        top=60,
        frame_style='Double',
        title_bar=True,
        close_button=True,
        size_controls=True,
        objects=[],
    )
    data = wb.build_win_bytes(screen, format_version=2020)
    assert tlv.serialize(tlv.parse(data)) == data

    p = tmp_path / 'empty.win'
    p.write_bytes(data)
    meta = binscripts.read_win_metadata(p)
    assert meta['title'] == 'DoubleFramed'
    assert meta['comment'] == ''
    assert meta['width'] == 480
    assert meta['height'] == 320

    hdr = resolution.header(data)
    assert hdr[resolution.SCREEN_WIDTH] == 480
    assert hdr[resolution.SCREEN_HEIGHT] == 320
    assert hdr[wb.RID_FRAME_STYLE] == 23

    recs = tlv.parse(data)
    style_rec = tlv.find_record(recs, wb.RID_WIN32_STYLE)
    assert style_rec is not None
    assert tlv.decode_u32(style_rec.payload) == (
        wb.WS_BASE_WINDOW | wb.WS_BORDER | wb.WS_DLGFRAME | wb.WS_SYSMENU | wb.WS_THICKFRAME
    )

    doc = winobjects.parse_win(data)
    assert doc.objects == []
    assert ET.fromstring(winobjects.render_window_svg(doc)).tag.endswith('svg')


def test_build_win_bytes_validation_errors():
    screen = _full_static_screen()
    with pytest.raises(ValueError, match='format_version'):
        wb.build_win_bytes(screen, format_version=2018)
    with pytest.raises(ValueError, match='format_version'):
        wb.build_win_bytes(screen, format_version=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='screen_resolution'):
        wb.build_win_bytes(screen, screen_resolution=(0, 768))
    with pytest.raises(ValueError, match='screen_resolution'):
        wb.build_win_bytes(screen, screen_resolution=(1024,))  # type: ignore[arg-type]


# ------------------------------------------------------------------ create_window_offline


@pytest.mark.parametrize(
    ('release', 'expected_format', 'expected_res'),
    [
        ('10.5', 2020, (1024, 768)),
        ('10.6', 2020, (1280, 1024)),
        ('17.3', 2160, (1920, 1080)),
    ],
)
def test_create_and_replace_window_offline_across_releases(
    make_intouch_project,
    no_windowmaker,
    release: str,
    expected_format: int,
    expected_res: tuple[int, int],
):
    app = make_intouch_project(release=release)
    screen = _full_static_screen(title='Café Pressure', width=800, height=600)

    # 1. Create new window offline
    created = wb.create_window_offline(app, screen)
    assert created['action'] == 'create'
    assert created['title'] == 'Café Pressure'
    assert created['number'] == 3  # fixture ships windows 1 and 2
    assert created['file'] == 'win00003.win'
    assert created['format_version'] == expected_format
    assert created['object_count'] == len(screen.objects)
    assert created['removed_caches'] == []

    win_path = app / created['file']
    assert win_path.is_file()

    # Verify index updated cleanly
    entries, _, _ = winfiles.read_index_file(app)
    assert (3, 'Café Pressure') in entries

    # Verify written .win parses cleanly through all 4 parsers with auto-detected release/resolution
    raw = win_path.read_bytes()
    assert tlv.serialize(tlv.parse(raw)) == raw
    meta = binscripts.read_win_metadata(win_path)
    assert meta['title'] == 'Café Pressure'
    assert meta['screen_width'] == expected_res[0]
    assert meta['screen_height'] == expected_res[1]
    hdr = resolution.header(raw)
    assert hdr[resolution.RID_FORMAT_VERSION] == expected_format
    doc = winobjects.parse_win(raw)
    assert len(doc.objects) == len(screen.objects)
    assert ET.fromstring(winobjects.render_window_svg(doc)).tag.endswith('svg')

    # 2. Duplicate create without replace=True fails cleanly
    with pytest.raises(ValueError, match='already exists'):
        wb.create_window_offline(app, screen, replace=False)

    # 3. Replace in-place keeps the SAME window number and clears derived caches
    (app / 'win00003.wvw').write_bytes(b'stale-wvw')
    (app / 'win00003.bmp').write_bytes(b'stale-bmp')
    (app / 'win00003.wbk').write_bytes(b'stale-wbk')
    (app / 'win00003.hed').write_bytes(b'stale-hed')
    (app / 'windowcache.inf').write_bytes(b'stale-cache')

    updated_screen = design.Screen(
        title=screen.title.lower(),  # case-insensitive match
        comment='Updated offline',
        width=900,
        height=500,
        background='#FFFFFF',
        objects=[
            design.Graphic(
                id='banner', kind='rectangle', x=0, y=0, width=900, height=60, fill='#1D4ED8', stroke='#1E3A8A'
            ),
            design.Graphic(
                id='caption', kind='text', x=20, y=15, width=400, height=30, text='Updated', text_color='#FFFFFF'
            ),
        ],
    )
    replaced = wb.create_window_offline(app, updated_screen, replace=True)
    assert replaced['action'] == 'replace'
    assert replaced['number'] == 3  # preserved same window number!
    assert replaced['file'] == 'win00003.win'
    assert replaced['format_version'] == expected_format
    assert replaced['object_count'] == 2
    assert set(replaced['removed_caches']) == {
        'win00003.bmp',
        'win00003.hed',
        'win00003.wbk',
        'win00003.wvw',
        'windowcache.inf',
    }

    entries_after, _, _ = winfiles.read_index_file(app)
    matching = [e for e in entries_after if e[0] == 3]
    assert matching == [(3, 'café pressure')]
    assert len(entries_after) == 3  # no duplicate entry added

    meta_after = binscripts.read_win_metadata(win_path)
    assert meta_after['title'] == 'café pressure'
    assert meta_after['comment'] == 'Updated offline'
    assert meta_after['width'] == 900
    assert meta_after['height'] == 500
    assert len(winobjects.parse_win(win_path.read_bytes()).objects) == 2


def test_create_window_offline_resolution_fallbacks_and_encoding_preservation(
    tmp_path: Path,
    no_windowmaker,
):
    # Project without vers_res.inf or existing .win files -> falls back to (screen.width, screen.height)
    app_empty = tmp_path / 'empty_app'
    app_empty.mkdir()
    # Pre-seed UTF-8-SIG ww_wdws.ndx with LF newlines to verify preservation
    (app_empty / 'ww_wdws.ndx').write_bytes(b'\xef\xbb\xbf    1 Existing\n')

    screen = _full_static_screen(title='FallbackWin', width=800, height=480)
    with pytest.raises(ValueError, match='Unknown project version'):
        wb.create_window_offline(app_empty, screen)
    res = wb.create_window_offline(app_empty, screen, format_version=2020)
    assert res['action'] == 'create'
    assert res['number'] == 2
    assert res['format_version'] == 2020

    meta = binscripts.read_win_metadata(app_empty / 'win00002.win')
    assert (meta['screen_width'], meta['screen_height']) == (800, 480)

    # Verify UTF-8-SIG BOM and LF newlines preserved on ww_wdws.ndx
    ndx_raw = (app_empty / 'ww_wdws.ndx').read_bytes()
    assert ndx_raw.startswith(b'\xef\xbb\xbf')
    assert b'\r\n' not in ndx_raw

    # Now create a second window in a project with an existing .win (no vers_res.inf) -> reads .win header res
    app_win_only = tmp_path / 'win_only_app'
    app_win_only.mkdir()
    seed_screen = design.Screen(title='Seed', width=1024, height=768)
    (app_win_only / 'win00001.win').write_bytes(
        wb.build_win_bytes(seed_screen, format_version=2160, screen_resolution=(1600, 900))
    )
    winfiles.write_index_file(app_win_only, [(1, 'Seed')])

    second = wb.create_window_offline(app_win_only, _full_static_screen(title='SecondWin', width=640, height=480))
    assert second['format_version'] == 2160
    second_meta = binscripts.read_win_metadata(app_win_only / second['file'])
    assert (second_meta['screen_width'], second_meta['screen_height']) == (1600, 900)


def test_create_window_offline_rejects_dynamic_screen_without_touching_disk(
    make_intouch_project,
    no_windowmaker,
):
    app = make_intouch_project(release='17.3')
    before_ndx = (app / 'ww_wdws.ndx').read_bytes()
    before_wins = sorted(p.name for p in app.glob('win*.win'))

    dynamic_screen = design.Screen(
        title='DynamicScreen',
        on_show='InitDone = 1;',
    )
    with pytest.raises(ValueError, match='on_show'):
        wb.create_window_offline(app, dynamic_screen)

    assert (app / 'ww_wdws.ndx').read_bytes() == before_ndx
    assert sorted(p.name for p in app.glob('win*.win')) == before_wins


# ------------------------------------------------------------------ Wave 6: linked & scripted screens


def _synthetic_tags() -> dict[str, dict]:
    """Clean synthetic tag_by_name mapping matching tagdb.read_tagname_x()['by_name']."""
    return {
        '$system': {'id': 1, 'name': '$System', 'type': 'AlarmGroup'},
        '$accesslevel': {'id': 10, 'name': '$AccessLevel', 'type': 'MemoryInt'},
        'pumprun': {
            'id': 20,
            'name': 'PumpRun',
            'type': 'MemoryDisc',
            'on_msg': 'Running',
            'off_msg': 'Stopped',
        },
        'interlock': {'id': 21, 'name': 'Interlock', 'type': 'IODisc', 'on_msg': '', 'off_msg': ''},
        'alarmactive': {'id': 22, 'name': 'AlarmActive', 'type': 'MemoryDisc'},
        'batchcount': {'id': 30, 'name': 'BatchCount', 'type': 'MemoryInt'},
        'statusword': {'id': 31, 'name': 'StatusWord', 'type': 'IOInt'},
        'pressure_pv': {'id': 40, 'name': 'Pressure_PV', 'type': 'IOReal'},
        'pressure_alt': {'id': 41, 'name': 'Pressure_Alt', 'type': 'IOReal'},
        'alarmmsg': {'id': 50, 'name': 'AlarmMsg', 'type': 'MemoryMsg'},
    }


def _full_linked_screen(*, include_nav: bool = True) -> design.Screen:
    objects = [
        design.Graphic(
            id='pump_card',
            kind='rectangle',
            x=16,
            y=16,
            width=220,
            height=90,
            fill='#E2E8F0',
            stroke='#1E293B',
            fill_when=design.FillWhen(
                expression='PumpRun == 1',
                on_color='#22C55E',
                off_color='#EF4444',
            ),
            visible_when='StatusWord.03 == 1',
        ),
        design.Graphic(
            id='alarm_lamp',
            kind='ellipse',
            x=250,
            y=24,
            width=48,
            height=48,
            fill='#94A3B8',
            stroke='#0F172A',
            fill_when=design.FillWhen(
                expression='AlarmActive',
                on_color='#FF0000',
                off_color='#00FF00',
            ),
        ),
        design.Graphic(
            id='val_pressure',
            kind='text',
            x=20,
            y=120,
            width=160,
            height=28,
            text='###.##',
            tag='Pressure_PV',
            value_type='analog',
            text_color_when=design.TextColorWhen(
                expression='Pressure_PV > 80.5',
                on_color='#DC2626',
                off_color='#111827',
            ),
        ),
        design.Graphic(
            id='val_batch_int',
            kind='text',
            x=20,
            y=156,
            width=140,
            height=28,
            text='####',
            tag='BatchCount',
            value_type='analog',
        ),
        design.Graphic(
            id='val_msg',
            kind='text',
            x=20,
            y=192,
            width=260,
            height=28,
            text='########',
            tag='AlarmMsg',
            value_type='string',
        ),
        design.Graphic(
            id='val_pump_state',
            kind='text',
            x=20,
            y=228,
            width=160,
            height=28,
            text='Status',
            tag='PumpRun',
            value_type='discrete',
        ),
        design.Graphic(
            id='val_interlock_state',
            kind='text',
            x=200,
            y=228,
            width=140,
            height=28,
            text='Interlock',
            tag='Interlock',
            value_type='discrete',
        ),
        design.Graphic(
            id='btn_start',
            kind='button',
            x=20,
            y=280,
            width=150,
            height=42,
            text='Start Pump',
            disabled_when='Interlock == 1 OR $AccessLevel < 5000',
            on_left_up='IF Interlock == 0 THEN\n    PumpRun = 1;\n    BatchCount = BatchCount + 1;\nENDIF;',
        ),
    ]
    if include_nav:
        objects.append(
            design.Graphic(
                id='btn_nav_detail',
                kind='button',
                x=190,
                y=280,
                width=160,
                height=42,
                text='Detail',
                show_window='DetailScreen',
                hide_window='OverviewScreen',
            )
        )
    return design.Screen(
        title='Control_Panel',
        comment='Linked & Scripted Offline Test',
        width=800,
        height=480,
        window_type='Replace',
        on_show='PumpRun = 0;\nAlarmMsg = "Ready";',
        while_showing='BatchCount = BatchCount + 1;',
        on_hide='PumpRun = 0;',
        script_frequency_ms=500,
        objects=objects,
    )


def _assert_all_bytecode_records_valid(records: list[tlv.TlvRecord]) -> list[dict]:
    """Verify every (0x802C, 0x802B, 0x802D) pair with bytecode.inspect_bytecode_tag_refs."""
    inspected: list[dict] = []
    i = 0
    n = len(records)
    while i < n:
        rec = records[i]
        if rec.rid == bytecode.RID_BYTECODE_LEN:
            # Expect 2 consecutive (0x802C, 0x802B, 0x802D) blocks: Stream 1 (tokenized) then Stream 2 (pcode).
            for expected_kind in ('tokenized', 'pcode'):
                len_rec = records[i]
                data_rec = records[i + 1]
                ph_rec = records[i + 2]
                assert len_rec.rid == bytecode.RID_BYTECODE_LEN
                assert data_rec.rid == bytecode.RID_BYTECODE_DATA
                assert ph_rec.rid == bytecode.RID_BYTECODE_PLACEHOLDER

                len_info = bytecode.inspect_bytecode_tag_refs(len_rec.rid, len_rec.payload)
                assert len_info['supported'] is True
                assert len_info['declared_length'] == len(data_rec.payload)
                assert len(data_rec.payload) % 8 == 0

                data_info = bytecode.inspect_bytecode_tag_refs(
                    data_rec.rid, data_rec.payload, stream_kind=expected_kind
                )
                assert data_info['supported'] is True, f'{expected_kind} failed: {data_info}'
                assert data_info['stream_kind'] == expected_kind

                ph_info = bytecode.inspect_bytecode_tag_refs(ph_rec.rid, ph_rec.payload)
                assert ph_info['supported'] is True
                assert ph_info['stream_kind'] == 'placeholder_terminator'

                inspected.append(data_info)
                i += 3
        else:
            i += 1
    assert inspected, 'Expected at least one compiled bytecode pair'
    return inspected


@pytest.mark.parametrize('format_version', [2020, 2160])
def test_build_win_bytes_linked_and_scripted_full_roundtrip(tmp_path: Path, format_version: int):
    tags = _synthetic_tags()
    win_nums = {'DetailScreen': 12, 'OverviewScreen': 3}
    screen = _full_linked_screen(include_nav=True)

    ok, reasons = wb.can_build_screen_offline(screen, tag_by_name=tags, window_numbers=win_nums)
    assert (ok, reasons) == (True, [])

    screen_res = (1920, 1080) if format_version == 2160 else (1280, 768)
    data = wb.build_win_bytes(
        screen,
        format_version=format_version,
        screen_resolution=screen_res,
        tag_by_name=tags,
        window_numbers=win_nums,
    )

    # Determinism check
    assert data == wb.build_win_bytes(
        screen,
        format_version=format_version,
        screen_resolution=screen_res,
        tag_by_name=tags,
        window_numbers=win_nums,
    )

    # 1. tlv.parse() & tlv.serialize() exact round-trip
    recs = tlv.parse(data)
    assert tlv.serialize(recs) == data

    # 2. binscripts.read_win_metadata() round-trip for all 3 window scripts + frequency
    win_file = tmp_path / f'linked_{format_version}.win'
    win_file.write_bytes(data)
    meta = binscripts.read_win_metadata(win_file)
    assert meta['title'] == 'Control_Panel'
    assert meta['width'] == 800
    assert meta['height'] == 480
    assert meta['screen_width'] == screen_res[0]
    assert meta['screen_height'] == screen_res[1]
    assert meta['scripts'] == {
        'on_show': 'PumpRun = 0;\r\nAlarmMsg = "Ready";',
        'while_showing': 'BatchCount = BatchCount + 1;',
        'on_hide': 'PumpRun = 0;',
        'while_showing_ms': 500,
    }

    # 3. resolution.header() & rescale_win_bytes()
    hdr = resolution.header(data)
    assert hdr[resolution.RID_FORMAT_VERSION] == format_version
    assert hdr[resolution.SCREEN_WIDTH] == screen_res[0]
    assert hdr[resolution.SCREEN_HEIGHT] == screen_res[1]
    target_res = (1024, 768) if format_version == 2160 else (1920, 1080)
    rescaled, rescale_info = resolution.rescale_win_bytes(data, target_res[0], target_res[1])
    assert rescale_info['changed'] is True
    assert tlv.serialize(tlv.parse(rescaled)) == rescaled
    assert len(winobjects.parse_win(rescaled).objects) == len(screen.objects)

    # 4. winobjects.parse_win(), serialize_win(), header_metadata(), links, & render_window_svg()
    doc = winobjects.parse_win(data)
    assert winobjects.serialize_win(doc) == data
    doc_hdr = doc.header_metadata()
    assert doc_hdr['on_show'] == 'PumpRun = 0;\r\nAlarmMsg = "Ready";'
    assert doc_hdr['while_showing'] == 'BatchCount = BatchCount + 1;'
    assert doc_hdr['on_hide'] == 'PumpRun = 0;'
    assert doc_hdr['while_showing_ms'] == 500
    assert len(doc.objects) == 9

    svg = winobjects.render_window_svg(doc)
    assert ET.fromstring(svg).tag.endswith('svg')

    # Verify exact decoded animation links & verified auxiliary TLV records on every object
    obj_pump, obj_lamp, obj_pv, obj_batch, obj_msg, obj_pstate, obj_bstate, obj_btn, obj_nav = doc.objects

    # Rectangle: FillColorDiscrete (301) + Visibility (581)
    assert [l['type_id'] for l in obj_pump.links] == [301, 581]
    assert obj_pump.links[0]['expression'] == 'PumpRun == 1'
    assert obj_pump.links[1]['expression'] == 'StatusWord.03 == 1'
    pump_lrecs = [r for r in obj_pump.link_records if isinstance(r, tlv.TlvRecord)]
    assert pump_lrecs[0].rid == wb.RID_LINKS_START
    assert pump_lrecs[-1].rid == wb.RID_LINKS_END
    # Verify 0x8005 = off_color (#EF4444) and 0x8006 = on_color (#22C55E), 0x8007 = 1870 (Visible On)
    assert tlv.decode_u32(tlv.find_record(pump_lrecs, wb.RID_LINK_COLOR_OFF).payload) == wb._hex_to_colorref('#EF4444')
    assert tlv.decode_u32(tlv.find_record(pump_lrecs, wb.RID_LINK_COLOR_ON).payload) == wb._hex_to_colorref('#22C55E')
    assert tlv.decode_u32(tlv.find_record(pump_lrecs, wb.RID_LINK_VISIBILITY_STATE).payload) == 1870

    # Ellipse: FillColorDiscrete (301)
    assert [l['type_id'] for l in obj_lamp.links] == [301]
    assert obj_lamp.links[0]['expression'] == 'AlarmActive'

    # Text analog PV + TextColorDiscrete (801)
    assert [l['type_id'] for l in obj_pv.links] == [611, 801]
    assert obj_pv.links[0]['expression'] == 'Pressure_PV'
    assert obj_pv.links[1]['expression'] == 'Pressure_PV > 80.5'
    pv_lrecs = [r for r in obj_pv.link_records if isinstance(r, tlv.TlvRecord)]
    assert tlv.decode_u32(tlv.find_record(pv_lrecs, wb.RID_LINK_COLOR_OFF).payload) == wb._hex_to_colorref('#111827')
    assert tlv.decode_u32(tlv.find_record(pv_lrecs, wb.RID_LINK_COLOR_ON).payload) == wb._hex_to_colorref('#DC2626')

    # Text analog Int tag (611) -> Stream 2 must insert 0x12 (INT->REAL) cast
    assert [l['type_id'] for l in obj_batch.links] == [611]
    batch_802b = [r.payload for r in obj_batch.link_records if isinstance(r, tlv.TlvRecord) and r.rid == 0x802B]
    assert len(batch_802b) == 2
    assert batch_802b[1][0] == 0x12  # INT -> REAL coercion verified against InTouch 2017 binaries

    # Text string (612)
    assert [l['type_id'] for l in obj_msg.links] == [612]
    assert obj_msg.links[0]['expression'] == 'AlarmMsg'

    # Text discrete (613) with custom on_msg/off_msg from tag_by_name
    assert [l['type_id'] for l in obj_pstate.links] == [613]
    pstate_lrecs = [r for r in obj_pstate.link_records if isinstance(r, tlv.TlvRecord)]
    assert tlv.decode_tlv_text(tlv.find_record(pstate_lrecs, wb.RID_LINK_ON_MSG).payload) == 'Running'
    assert tlv.decode_tlv_text(tlv.find_record(pstate_lrecs, wb.RID_LINK_OFF_MSG).payload) == 'Stopped'

    # Text discrete (613) with empty on_msg/off_msg -> defaults to 'On' / 'Off'
    assert [l['type_id'] for l in obj_bstate.links] == [613]
    bstate_lrecs = [r for r in obj_bstate.link_records if isinstance(r, tlv.TlvRecord)]
    assert tlv.decode_tlv_text(tlv.find_record(bstate_lrecs, wb.RID_LINK_ON_MSG).payload) == 'On'
    assert tlv.decode_tlv_text(tlv.find_record(bstate_lrecs, wb.RID_LINK_OFF_MSG).payload) == 'Off'

    # Button: ActionScript (402) + Disable (585)
    assert [l['type_id'] for l in obj_btn.links] == [402, 585]
    assert 'PumpRun = 1;' in obj_btn.links[0]['statement']
    assert obj_btn.links[1]['expression'] == 'Interlock == 1 OR $AccessLevel < 5000'
    btn_lrecs = [r for r in obj_btn.link_records if isinstance(r, tlv.TlvRecord)]
    action_slots = [tlv.decode_u32(r.payload) for r in btn_lrecs if r.rid == wb.RID_LINK_ACTION_SLOT]
    assert action_slots == [1] + [0] * 12
    assert tlv.decode_u32(tlv.find_record(btn_lrecs, wb.RID_LINK_DISABLE_STATE).payload) == 1

    # Navigation Button: Show Window (403) + Hide Window (404)
    assert [l['type_id'] for l in obj_nav.links] == [403, 404]
    assert obj_nav.links[0]['window_numbers'] == [12]
    assert obj_nav.links[1]['window_numbers'] == [3]

    # 5. bytecode.inspect_bytecode_tag_refs() on EVERY compiled bytecode record in the .win file
    inspected = _assert_all_bytecode_records_valid(recs)
    all_tag_ids = {tid for info in inspected for tid in info['unique_tag_ids']}
    # Every referenced tag ID from _synthetic_tags() appears in compiled bytecode
    assert all_tag_ids == {10, 20, 21, 22, 30, 31, 40, 50}

    # Bonus: bytecode.substitute_tags_in_win_bytes() cleanly substitutes Pressure_PV -> Pressure_Alt in lockstep!
    rewritten, sub_summary = bytecode.substitute_tags_in_win_bytes(
        data, {'Pressure_PV': 'Pressure_Alt'}, tags
    )
    assert sub_summary['text_replacements'] == 2
    assert sub_summary['bytecode_replacements'] == 4  # 2 links * (Stream 1 + Stream 2)
    doc_sub = winobjects.parse_win(rewritten)
    assert doc_sub.objects[2].links[0]['expression'] == 'Pressure_Alt'
    assert doc_sub.objects[2].links[1]['expression'] == 'Pressure_Alt > 80.5'
    _assert_all_bytecode_records_valid(tlv.parse(rewritten))


@pytest.mark.parametrize(
    ('on_show', 'while_showing', 'on_hide', 'freq', 'expected_ms'),
    [
        ('PumpRun = 1;', '', '', 1000, None),
        ('', 'BatchCount = BatchCount + 1;', '', 250, 250),
        ('', '', 'PumpRun = 0;', 1000, None),
        ('PumpRun = 1;', '', 'PumpRun = 0;', 1000, None),
    ],
)
def test_window_header_script_slot_combinations(
    tmp_path: Path,
    on_show: str,
    while_showing: str,
    on_hide: str,
    freq: int,
    expected_ms: int | None,
):
    tags = _synthetic_tags()
    screen = design.Screen(
        title='ScriptSlots',
        on_show=on_show,
        while_showing=while_showing,
        on_hide=on_hide,
        script_frequency_ms=freq,
    )
    data = wb.build_win_bytes(screen, format_version=2020, tag_by_name=tags)
    recs = tlv.parse(data)
    _assert_all_bytecode_records_valid(recs)

    p = tmp_path / 'slots.win'
    p.write_bytes(data)
    meta = binscripts.read_win_metadata(p)
    assert meta['scripts'] == {
        'on_show': on_show,
        'while_showing': while_showing,
        'on_hide': on_hide,
        'while_showing_ms': expected_ms,
    }
    doc_hdr = winobjects.parse_win(data).header_metadata()
    assert doc_hdr['on_show'] == on_show
    assert doc_hdr['while_showing'] == while_showing
    assert doc_hdr['on_hide'] == on_hide
    assert doc_hdr['while_showing_ms'] == expected_ms


@pytest.mark.parametrize(
    ('screen', 'expected_substring'),
    [
        (
            design.Screen(title='UnknownHeaderTag', on_show='MissingTag = 1;'),
            'MissingTag',
        ),
        (
            design.Screen(title='UnsupportedLoop', while_showing='FOR BatchCount = 1 TO 10 STEP 2 NEXT;'),
            'STEP',
        ),
        (
            design.Screen(
                title='UnknownExprTag',
                objects=[
                    design.Graphic(
                        id='r1', kind='rectangle', x=10, y=10, width=80, height=40, visible_when='NoSuchTag == 1'
                    )
                ],
            ),
            'NoSuchTag',
        ),
        (
            design.Screen(
                title='UnsupportedFunc',
                objects=[
                    design.Graphic(
                        id='b1', kind='button', x=10, y=10, width=100, height=36, text='Run',
                        on_left_up='UnknownBuiltin(1);',
                    )
                ],
            ),
            'UnknownBuiltin',
        ),
        (
            design.Screen(
                title='BadValueDisplayType',
                objects=[
                    design.Graphic(
                        id='t1', kind='text', x=10, y=10, width=100, height=24, text='#',
                        tag='AlarmMsg', value_type='analog',
                    )
                ],
            ),
            'value display',
        ),
        (
            design.Screen(
                title='UnverifiedUserInput',
                objects=[
                    design.Graphic(
                        id='inp1', kind='text', x=10, y=10, width=100, height=24, text='#',
                        tag='Pressure_PV', value_type='analog',
                        input=design.UserInput(message='Enter pressure', min=0.0, max=100.0),
                    )
                ],
            ),
            'user input',
        ),
        (
            design.Screen(
                title='ShowWindowWithoutMap',
                objects=[
                    design.Graphic(
                        id='b_nav', kind='button', x=10, y=10, width=100, height=36, text='Go',
                        show_window='DetailScreen',
                    )
                ],
            ),
            'show_window',
        ),
        (
            design.Screen(
                title='PlaceholderTag',
                objects=[
                    design.Graphic(
                        id='r_ph', kind='rectangle', x=10, y=10, width=80, height=40, visible_when='?i:PumpRun == 1'
                    )
                ],
            ),
            'placeholder',
        ),
    ],
)
def test_can_build_screen_offline_rejects_unknown_tags_and_unsupported_qscript(
    screen: design.Screen,
    expected_substring: str,
):
    tags = _synthetic_tags()
    ok, reasons = wb.can_build_screen_offline(screen, tag_by_name=tags)
    assert ok is False
    assert reasons
    assert any(expected_substring.casefold() in r.casefold() for r in reasons), reasons

    with pytest.raises(ValueError, match=f'(?i){expected_substring}'):
        wb.build_win_bytes(screen, tag_by_name=tags)


def test_show_hide_window_rejects_missing_target_window():
    tags = _synthetic_tags()
    screen = design.Screen(
        title='MissingNavTarget',
        objects=[
            design.Graphic(
                id='b1', kind='button', x=10, y=10, width=100, height=36, text='Go',
                show_window='DoesNotExist',
            )
        ],
    )
    ok, reasons = wb.can_build_screen_offline(
        screen, tag_by_name=tags, window_numbers={'Main': 1}
    )
    assert ok is False
    assert any('DoesNotExist' in r for r in reasons)


@pytest.mark.parametrize(('release', 'expected_format'), [('10.5', 2020), ('17.3', 2160)])
def test_create_window_offline_autoloads_tagname_x_and_builds_linked_screen(
    make_intouch_project,
    no_windowmaker,
    release: str,
    expected_format: int,
):
    # make_intouch_project includes tagname.x with TagA (Disc id=2), TagB (Int id=3),
    # RawVal (Real id=4), StatusMsg (Msg id=5) and windows Main (1) & Detail (2).
    app = make_intouch_project(release=release)
    screen = design.Screen(
        title='LinkedAuto',
        width=800,
        height=480,
        on_show='TagA = 1;\nTagB = 0;',
        while_showing='TagB = TagB + 1;',
        on_hide='TagA = 0;',
        script_frequency_ms=250,
        objects=[
            design.Graphic(
                id='status_box',
                kind='rectangle',
                x=20,
                y=20,
                width=120,
                height=60,
                fill_when=design.FillWhen(expression='TagA == 1', on_color='#00AA00', off_color='#AA0000'),
                visible_when='TagB > 0',
            ),
            design.Graphic(
                id='pv_readout',
                kind='text',
                x=20,
                y=100,
                width=140,
                height=28,
                text='###.#',
                tag='RawVal',
                value_type='analog',
            ),
            design.Graphic(
                id='msg_readout',
                kind='text',
                x=20,
                y=140,
                width=200,
                height=28,
                text='####',
                tag='StatusMsg',
                value_type='string',
            ),
            design.Graphic(
                id='btn_act',
                kind='button',
                x=20,
                y=190,
                width=140,
                height=38,
                text='Reset',
                disabled_when='TagA == 0',
                on_left_up='TagB = 0;',
            ),
            design.Graphic(
                id='btn_detail',
                kind='button',
                x=180,
                y=190,
                width=140,
                height=38,
                text='Detail',
                show_window='Detail',
            ),
        ],
    )

    # Auto-loads app/tagname.x and ww_wdws.ndx with tag_by_name=None
    result = wb.create_window_offline(app, screen)
    assert result['action'] == 'create'
    assert result['format_version'] == expected_format
    assert result['object_count'] == 5

    win_path = app / result['file']
    raw = win_path.read_bytes()
    recs = tlv.parse(raw)
    assert tlv.serialize(recs) == raw

    meta = binscripts.read_win_metadata(win_path)
    assert meta['scripts'] == {
        'on_show': 'TagA = 1;\r\nTagB = 0;',
        'while_showing': 'TagB = TagB + 1;',
        'on_hide': 'TagA = 0;',
        'while_showing_ms': 250,
    }

    doc = winobjects.parse_win(raw)
    assert len(doc.objects) == 5
    assert [l['type_id'] for l in doc.objects[0].links] == [301, 581]
    assert [l['type_id'] for l in doc.objects[1].links] == [611]
    assert [l['type_id'] for l in doc.objects[2].links] == [612]
    assert [l['type_id'] for l in doc.objects[3].links] == [402, 585]
    assert [l['type_id'] for l in doc.objects[4].links] == [403]
    assert doc.objects[4].links[0]['window_numbers'] == [2]

    inspected = _assert_all_bytecode_records_valid(recs)
    all_ids = {tid for info in inspected for tid in info['unique_tag_ids']}
    expected_ids = {
        tagdb.read_tagname_x(app / 'tagname.x')['by_name'][name]['id']
        for name in ('taga', 'tagb', 'rawval', 'statusmsg')
    }
    assert all_ids == expected_ids
    assert ET.fromstring(winobjects.render_window_svg(doc)).tag.endswith('svg')


def test_create_window_offline_explicit_tag_by_name_without_tagname_x(
    tmp_path: Path,
    no_windowmaker,
):
    app = tmp_path / 'no_tagdb_app'
    app.mkdir()
    winfiles.write_index_file(app, [(1, 'Home')])
    tags = _synthetic_tags()

    screen = design.Screen(
        title='ExplicitTagsWin',
        on_show='PumpRun = 1;',
        objects=[
            design.Graphic(
                id='pv', kind='text', x=10, y=10, width=100, height=28, text='###',
                tag='Pressure_PV', value_type='analog',
            )
        ],
    )
    res = wb.create_window_offline(app, screen, tag_by_name=tags, format_version=2020)
    assert res['action'] == 'create'
    recs = tlv.parse((app / res['file']).read_bytes())
    _assert_all_bytecode_records_valid(recs)


def test_build_win_bytes_sample_sql_and_stringfromintg_roundtrip(tmp_path: Path):
    """Offline compilation of a synthetic 2017 screen with SQL + StringFromIntg."""
    tags = {
        **_synthetic_tags(),
        'connid': {'id': 60, 'name': 'ConnId', 'type': 'MemoryInt'},
        'sqlrc': {'id': 61, 'name': 'SqlRC', 'type': 'MemoryInt'},
        '$operator': {'id': 2, 'name': '$Operator', 'type': 'IOMsg'},
    }
    win_nums = {'ConfirmPopup': 5}
    screen = design.Screen(
        title='Demo_Test',
        width=1920,
        height=880,
        window_type='Replace',
        on_show='BatchCount = 1;\nAlarmMsg = "";',
        on_hide='Hide "ConfirmPopup";',
        while_showing=(
            'DIM cmd AS INTEGER;\n'
            'DIM sqlfin AS INTEGER;\n'
            'IF BatchCount <> 0 THEN\n'
            '  cmd = BatchCount;\n'
            '  SqlRC = SQLSetStatement(ConnId, "EXEC dbo.sp_Run @cmd = " + StringFromIntg(cmd, 10));\n'
            '  SqlRC = SQLAppendStatement(ConnId, ", @flag = " + StringFromIntg(PumpRun, 10) + ", @u = \'" + $Operator + "\';");\n'
            '  SqlRC = SQLExecute(ConnId, "Bind_Main", 0);\n'
            '  IF SqlRC == 0 THEN\n'
            '    SqlRC = SQLFirst(ConnId);\n'
            '  ENDIF;\n'
            '  IF SqlRC == 0 THEN\n'
            '    SqlRC = SQLNext(ConnId);\n'
            '  ELSE\n'
            '    AlarmMsg = "Err: " + StringMid(SQLErrorMsg(SqlRC), 1, 80);\n'
            '  ENDIF;\n'
            '  sqlfin = SQLEnd(ConnId);\n'
            'ENDIF;'
        ),
        script_frequency_ms=200,
        objects=[
            design.Graphic(
                id='btn_start_order',
                kind='button',
                x=40,
                y=40,
                width=200,
                height=44,
                text='Start Order',
                visible_when='BatchCount <> 0',
                disabled_when='NOT (BatchCount > 0)',
                on_left_up=(
                    'AlarmMsg = "Order pos " + StringFromIntg(BatchCount, 10);\n'
                    'IF BatchCount <> 0 THEN\n'
                    '  Show "ConfirmPopup";\n'
                    'ENDIF;'
                ),
            ),
            design.Graphic(
                id='lbl_msg',
                kind='text',
                x=40,
                y=100,
                width=400,
                height=28,
                text='Status',
                tag='AlarmMsg',
                value_type='string',
            ),
        ],
    )

    assert wb.can_build_screen_offline(screen, tag_by_name=tags, window_numbers=win_nums) == (True, [])
    data = wb.build_win_bytes(
        screen,
        format_version=2160,
        screen_resolution=(1920, 1080),
        tag_by_name=tags,
        window_numbers=win_nums,
    )
    recs = tlv.parse(data)
    assert tlv.serialize(recs) == data
    _assert_all_bytecode_records_valid(recs)

    win_file = tmp_path / 'demo_test.win'
    win_file.write_bytes(data)
    meta = binscripts.read_win_metadata(win_file)
    assert meta['title'] == 'Demo_Test'
    assert meta['scripts']['while_showing_ms'] == 200
    assert 'SQLSetStatement' in meta['scripts']['while_showing']
    assert 'SQLEnd' in meta['scripts']['while_showing']

    doc = winobjects.parse_win(data)
    assert winobjects.serialize_win(doc) == data
    assert len(doc.objects) == 2
    assert 'StringFromIntg' in doc.objects[0].links[0]['statement']


@pytest.mark.parametrize(
    'screen',
    [
        design.Screen(
            title='BadVisInt',
            objects=[
                design.Graphic(
                    id='r1', kind='rectangle', x=10, y=10, width=80, height=40, visible_when='BatchCount'
                )
            ],
        ),
        design.Screen(
            title='BadNotInt',
            objects=[
                design.Graphic(
                    id='b1', kind='button', x=10, y=10, width=100, height=36, text='Go', disabled_when='NOT BatchCount'
                )
            ],
        ),
        design.Screen(
            title='BadIfInt',
            on_show='IF BatchCount THEN PumpRun = 1; ENDIF;',
        ),
    ],
)
def test_can_build_screen_offline_rejects_integer_in_discrete_links(screen: design.Screen):
    tags = _synthetic_tags()
    ok, reasons = wb.can_build_screen_offline(screen, tag_by_name=tags)
    assert ok is False
    assert any('Discrete' in r for r in reasons), reasons


def test_build_win_bytes_v17_0xff_timer_tooltip_line_color_and_vector_shapes(tmp_path: Path):
    """Verify InTouch 17.3 0x00FF timer placement, Link 483 tooltips, Link 201 line_when, and vector shapes."""
    tags = _synthetic_tags()
    screen = design.Screen(
        title='VectorAndTooltip',
        width=640,
        height=400,
        on_show='PumpRun = 1;',
        while_showing='BatchCount = BatchCount + 1;',
        on_hide='PumpRun = 0;',
        script_frequency_ms=250,
        objects=[
            design.Graphic(
                id='btn_rect',
                kind='rectangle',
                x=20, y=20, width=180, height=60,
                fill='#166534', stroke='#14532D', stroke_width=2,
                fill_when=design.FillWhen(expression='PumpRun == 1', on_color='#CBD5E1', off_color='#166534'),
                line_when=design.LineColorWhen(expression='PumpRun == 1', on_color='#94A3B8', off_color='#14532D'),
                on_left_up='PumpRun = 1;',
                tooltip='Starts the MES sequence without starting the equipment.',
            ),
            design.Graphic(
                id='icon_play',
                kind='polygon',
                points=[(40, 38), (40, 62), (62, 50)],
                fill='#FFFFFF', stroke='#FFFFFF',
                line_when=design.LineColorWhen(expression='PumpRun == 1', on_color='#64748B', off_color='#FFFFFF'),
                fill_when=design.FillWhen(expression='PumpRun == 1', on_color='#64748B', off_color='#FFFFFF'),
            ),
            design.Graphic(
                id='icon_bar',
                kind='line',
                points=[(80, 40), (110, 40)],
                stroke='#0F172A', stroke_width=3,
            ),
            design.Graphic(
                id='icon_arc',
                kind='polyline',
                points=[(120, 40), (130, 50), (120, 60)],
                stroke='#1E3A8A', stroke_width=3,
                tooltip='Vector arrow',
            ),
        ],
    )

    assert wb.can_build_screen_offline(screen, tag_by_name=tags) == (True, [])
    data = wb.build_win_bytes(screen, format_version=2160, tag_by_name=tags)

    # 1. InTouch 17.3 puts 0x00FF between while_showing (slot 1) and on_hide (slot 2)
    hdr_recs, _ = winfiles.split_win_header(data)
    markers = [(r.rid, tlv.decode_i32(r.payload)) for r in hdr_recs if r.rid in (0x00FA, 0x00FB, 0x00FC, 0x00FF)]
    assert markers == [(0x00FA, 1), (0x00FB, 1), (0x00FB, 1), (0x00FF, 250), (0x00FB, 1)]

    # 2. Lossless round-trip via winobjects & SVG preview
    doc = winobjects.parse_win(data)
    assert winobjects.serialize_win(doc) == data
    assert doc.header_metadata()['while_showing_ms'] == 250
    assert [o.object_type for o in doc.objects] == ['Rectangle', 'Polygon', 'Line', 'Polyline']
    assert doc.objects[0].tooltip == 'Starts the MES sequence without starting the equipment.'
    assert [l['type_id'] for l in doc.objects[0].links] == [201, 301, 402, 483]
    assert [l['type_id'] for l in doc.objects[1].links] == [201, 301]
    assert doc.objects[3].tooltip == 'Vector arrow'
    assert ET.fromstring(design.preview_svg(screen)).tag.endswith('svg')
    assert ET.fromstring(design.window_xml(screen)).tag == 'InTouchWindow'
