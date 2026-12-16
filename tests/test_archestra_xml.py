"""Tests for documented <ArchestrASymbol> XML support in design.py and offline guard in winbuilder.py.

XML layout and bounds verified against InTouch 2017 XMLImportUserGuide.pdf (12/2018) pp. 48-51
and ReadefFromXML.dll (CreateXMLArchestrASymbol / FillArchestrASymbolFromXML).
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest
from pydantic import ValidationError

from windowsmaker_mcp import design
from windowsmaker_mcp import winbuilder as wb
from windowsmaker_mcp.design import (
    CustomPropertyOverride,
    Graphic,
    Screen,
    preview_svg,
    repeat_grid,
    upsert_objects,
    window_xml,
)


# ------------------------------------------------------------------ XML emission (guide pp. 48-51)


def test_archestra_symbol_minimal_xml_omits_optional_elements():
    sym = Graphic(
        id='trend_main',
        kind='archestra_symbol',
        symbol_reference='SA_Trend_MultiPen',
        x=20,
        y=80,
    )
    screen = Screen(title='TrendTest', width=1280, height=768, objects=[sym])
    root = ET.fromstring(window_xml(screen))

    node = root.find('ObjectList/ArchestrASymbol')
    assert node is not None
    assert node.findtext('Title') == 'trend_main'
    assert node.findtext('Dimension/Left') == '20'
    assert node.findtext('Dimension/Top') == '80'
    assert node.find('Dimension/Width') is None
    assert node.find('Dimension/Height') is None
    assert node.findtext('SymbolReference') == 'SA_Trend_MultiPen'
    assert node.find('Flip') is None
    assert node.find('Rotation') is None
    assert node.find('AnimationLinks') is None
    assert node.find('StringReplace') is None
    assert node.find('CustomPropertyOverride') is None
    # ArchestrASymbol must not emit classic shape/text elements
    assert node.find('FillColor') is None
    assert node.find('Pen') is None
    assert node.find('TextString') is None
    assert node.find('TextInfo') is None


def test_archestra_symbol_single_dimension_width_or_height_only():
    w_only = Graphic(id='sym_w', kind='archestra_symbol', symbol_reference='SA_Trend_SinglePen', x=10, y=20, width=400)
    h_only = Graphic(id='sym_h', kind='archestra_symbol', symbol_reference='SA_HistorianConnector', x=10, y=100, height=200)
    root = ET.fromstring(window_xml(Screen(title='Aspect', objects=[w_only, h_only])))

    nodes = root.findall('ObjectList/ArchestrASymbol')
    assert len(nodes) == 2
    assert nodes[0].findtext('Dimension/Width') == '400'
    assert nodes[0].find('Dimension/Height') is None
    assert nodes[1].find('Dimension/Width') is None
    assert nodes[1].findtext('Dimension/Height') == '200'


def test_archestra_symbol_full_xml_matches_vendor_schema_and_order():
    sym = Graphic(
        id='trend_1',
        kind='archestra_symbol',
        symbol_reference='SA_Trend_MultiPen',
        title='EmbedTrend1',
        x=40,
        y=90,
        width=960,
        height=540,
        flip='horizontal',
        rotation=90,
        visible_when='TrendVisible == 1',
        disabled_when='TrendLocked == 1',
        on_left_up='SelectedPen = 1;',
        string_replaces={
            'LABEL': 'POTENCIA & TEMP <1>',
            'UNITS': 'kW',
        },
        custom_property_overrides=[
            CustomPropertyOverride(name='Pen1', value='InTouch:TotalPowerDemo', is_constant=False),
            CustomPropertyOverride(name='Pen2', value='Temperatura', is_constant=False),
            CustomPropertyOverride(name='ChartTitle', value='Demo Mixer <A&B>', is_constant=True),
        ],
    )
    screen = Screen(title='DemoHistory_SA', width=1280, height=768, objects=[sym])
    xml_bytes = window_xml(screen)
    root = ET.fromstring(xml_bytes)

    node = root.find("ObjectList/ArchestrASymbol[Title='EmbedTrend1']")
    assert node is not None
    child_tags = [child.tag for child in node]
    assert child_tags == [
        'Title',
        'Dimension',
        'Flip',
        'Rotation',
        'SymbolReference',
        'AnimationLinks',
        'StringReplace',
        'StringReplace',
        'CustomPropertyOverride',
        'CustomPropertyOverride',
        'CustomPropertyOverride',
    ]
    assert [node.findtext(f'Dimension/{k}') for k in ('Left', 'Top', 'Width', 'Height')] == ['40', '90', '960', '540']
    assert node.findtext('Flip') == 'Horizontal'
    assert node.findtext('Rotation') == '90'
    assert node.findtext('SymbolReference') == 'SA_Trend_MultiPen'

    links = node.find('AnimationLinks')
    assert links is not None
    assert (links.findtext('Visibility/Expression'), links.findtext('Visibility/State')) == ('TrendVisible == 1', 'On')
    assert (links.findtext('Disable/Expression'), links.findtext('Disable/State')) == ('TrendLocked == 1', 'On')
    assert links.findtext('ButtonActionScripts/OnLeftUp') == 'SelectedPen = 1;'

    replaces = [(sr.findtext('Find'), sr.findtext('Replace')) for sr in node.findall('StringReplace')]
    assert replaces == [('LABEL', 'POTENCIA & TEMP <1>'), ('UNITS', 'kW')]

    overrides = [
        (cpo.findtext('CustomPropertyName'), cpo.findtext('OverrideValue'), cpo.findtext('IsConstant'))
        for cpo in node.findall('CustomPropertyOverride')
    ]
    assert overrides == [
        ('Pen1', 'InTouch:TotalPowerDemo', 'false'),
        ('Pen2', 'Temperatura', 'false'),
        ('ChartTitle', 'Demo Mixer <A&B>', 'true'),
    ]


def test_archestra_symbol_accepts_dict_shorthand_for_custom_property_overrides():
    sym = Graphic(
        id='trend_dict',
        kind='archestra_symbol',
        symbol_reference='TrendClient',
        x=0,
        y=0,
        width=800,
        height=400,
        custom_property_overrides={
            'Pen1': 'DemoEnergy',
            'Title': {'value': 'Curva de ejemplo', 'is_constant': True},
        },
    )
    assert len(sym.custom_property_overrides) == 2
    assert sym.custom_property_overrides[0] == CustomPropertyOverride(
        name='Pen1', value='DemoEnergy', is_constant=False
    )
    assert sym.custom_property_overrides[1] == CustomPropertyOverride(
        name='Title', value='Curva de ejemplo', is_constant=True
    )
    # Must round-trip cleanly through model_dump -> model_validate
    screen = Screen(title='DictCP', objects=[sym])
    reloaded = Screen.model_validate(screen.model_dump())
    assert reloaded == screen
    # CustomPropertyOverride alone must NOT emit an empty <AnimationLinks>
    root = ET.fromstring(window_xml(screen))
    assert root.find('ObjectList/ArchestrASymbol/AnimationLinks') is None


def test_archestra_symbol_navigation_links_and_instance_reference():
    sym = Graphic(
        id='nav_sym',
        kind='archestra_symbol',
        symbol_reference='Mixer01.SA_Trend_SinglePen',
        x=10,
        y=10,
        width=300,
        height=200,
        show_window='DemoHistory',
        hide_window='Principal',
    )
    screen = Screen(title='Overview', objects=[sym])
    root = ET.fromstring(window_xml(screen))
    links = root.find('ObjectList/ArchestrASymbol/AnimationLinks')
    assert links is not None
    assert links.findtext('ButtonShowWindow/WindowName') == 'DemoHistory'
    assert links.findtext('ButtonHideWindow/WindowName') == 'Principal'
    assert screen.target_windows() == ['DemoHistory', 'Principal']


@pytest.mark.parametrize('raw_flip, expected', [
    ('none', 'None'),
    ('None', 'None'),
    ('HORIZONTAL', 'Horizontal'),
    ('Horizontal', 'Horizontal'),
    ('vertical', 'Vertical'),
    ('Vertical', 'Vertical'),
])
def test_archestra_flip_normalizes_documented_values(raw_flip: str, expected: str):
    sym = Graphic(id='s1', kind='archestra_symbol', symbol_reference='SA_Trend_SinglePen', x=0, y=0, flip=raw_flip)
    assert sym.flip == expected
    root = ET.fromstring(window_xml(Screen(title='FlipTest', objects=[sym])))
    assert root.findtext('ObjectList/ArchestrASymbol/Flip') == expected


@pytest.mark.parametrize('rot', [0, 90, 180, 270])
def test_archestra_rotation_accepts_verified_angles(rot: int):
    sym = Graphic(id='s1', kind='archestra_symbol', symbol_reference='SA_Trend_SinglePen', x=0, y=0, rotation=rot)
    assert sym.rotation == rot
    root = ET.fromstring(window_xml(Screen(title='RotTest', objects=[sym])))
    assert root.findtext('ObjectList/ArchestrASymbol/Rotation') == str(rot)


# ------------------------------------------------------------------ validation & error guards


@pytest.mark.parametrize('patch, match', [
    ({'symbol_reference': None}, 'requires symbol_reference'),
    ({'symbol_reference': '$AnalogDevice.Trend'}, 'Template symbols'),
    ({'symbol_reference': '  SA_Trend  '}, 'edge spaces'),
    ({'symbol_reference': 'SA_Trend\nBad'}, 'single line'),
    ({'flip': 'both'}, 'only supports'),
    ({'flip': 'Both'}, 'only supports'),
    ({'rotation': 45}, 'Input should be 0, 90, 180 or 270'),
    ({'rotation': 360}, 'Input should be 0, 90, 180 or 270'),
    ({'tooltip': 'Hover'}, 'tooltip is not permitted'),
    ({'tag': 'Temperatura'}, 'requires a text object'),
    ({'fill_when': {'expression': 'X'}}, 'fill_when requires'),
    ({'line_when': {'expression': 'X'}}, 'line_when requires'),
    ({'text_color_when': {'expression': 'X'}}, 'text_color_when requires'),
    ({'points': [(0, 0), (10, 10)]}, 'points is only valid'),
    ({'string_replaces': {'LABEL': 'LABEL'}}, 'cannot be identical'),
    ({'string_replaces': {'': 'New'}}, 'non-empty'),
    ({'string_replaces': {'A' * 132: 'New'}}, 'at most 131'),
    ({'string_replaces': {'Old': 'B' * 132}}, 'at most 131'),
    ({'custom_property_overrides': [
        {'name': 'Pen1', 'value': 'TagA'},
        {'name': 'pen1', 'value': 'TagB'},
    ]}, 'Duplicate custom_property_overrides'),
    ({'custom_property_overrides': [{'name': 'P', 'value': 'X' * 1024}]}, 'at most 1023'),
    ({'custom_property_overrides': {'Pen1': {'name': 'Other', 'value': 'TagA'}}}, 'conflicts'),
    ({'on_left_up': 'X = 1;', 'show_window': 'WinB'}, 'not both'),
])
def test_invalid_archestra_symbol_rejected(patch: dict, match: str):
    base = {'id': 'sym1', 'kind': 'archestra_symbol', 'symbol_reference': 'SA_Trend_MultiPen', 'x': 10, 'y': 10}
    base.update(patch)
    with pytest.raises(ValidationError, match=match):
        Graphic(**base)


@pytest.mark.parametrize('field_name, field_value', [
    ('symbol_reference', 'SA_Trend_MultiPen'),
    ('title', 'CustomTitle'),
    ('flip', 'Horizontal'),
    ('rotation', 90),
    ('string_replaces', {'A': 'B'}),
    ('custom_property_overrides', [{'name': 'PV', 'value': 'Tag1'}]),
])
def test_archestra_only_fields_rejected_on_classic_primitives(field_name: str, field_value):
    with pytest.raises(ValidationError, match='only valid for archestra_symbol'):
        Graphic(id='r1', kind='rectangle', x=0, y=0, width=100, height=50, **{field_name: field_value})


def test_classic_primitives_still_require_width_and_height():
    with pytest.raises(ValidationError, match='require both width and height'):
        Graphic(id='r1', kind='rectangle', x=0, y=0, width=100)
    with pytest.raises(ValidationError, match='require both width and height'):
        Graphic(id='t1', kind='text', x=0, y=0, height=24, text='Hola')


def test_screen_rejects_offscreen_and_duplicate_xml_title_archestra_symbols():
    # Omitted width/height still enforces x < screen.width and y < screen.height
    with pytest.raises(ValidationError, match='Object outside the screen'):
        Screen(
            title='Out',
            width=800,
            height=600,
            objects=[Graphic(id='s1', kind='archestra_symbol', symbol_reference='SA_Trend_MultiPen', x=800, y=10)],
        )
    # Duplicate effective XML <Title> across objects is rejected
    with pytest.raises(ValidationError, match='Duplicate XML object title'):
        Screen(
            title='DupTitle',
            objects=[
                Graphic(id='panel', kind='rectangle', x=0, y=0, width=100, height=100),
                Graphic(id='sym1', kind='archestra_symbol', symbol_reference='SA_Trend_MultiPen', title='PANEL', x=10, y=10),
            ],
        )


# ------------------------------------------------------------------ ref tracking & SVG preview


def test_required_tags_expressions_and_collect_refs_track_non_constant_overrides():
    screen = Screen(
        title='TrendRefs',
        objects=[
            Graphic(id='disp', kind='text', x=10, y=10, width=100, height=24, text='####', tag='Presion_PV'),
            Graphic(
                id='trend',
                kind='archestra_symbol',
                symbol_reference='SA_Trend_MultiPen',
                x=10,
                y=50,
                width=600,
                height=350,
                visible_when='ShowTrend',
                show_window='DemoHistory',
                custom_property_overrides=[
                    CustomPropertyOverride(name='Pen1', value='InTouch:TotalPowerDemo', is_constant=False),
                    CustomPropertyOverride(name='Pen2', value='Temperatura.Value', is_constant=False),
                    CustomPropertyOverride(name='Pen3', value='DemoEnergy + 1', is_constant=False),
                    CustomPropertyOverride(name='Pen4', value='100', is_constant=False),
                    CustomPropertyOverride(name='LabelText', value='Presion_Const', is_constant=True),
                ],
            ),
        ],
    )
    assert screen.has_dependencies() is True
    assert screen.archestra_symbols() == ['SA_Trend_MultiPen']
    # Non-constant single tag refs (with or without InTouch: prefix) are included;
    # constant strings, numeric literals, and compound arithmetic expressions are excluded from tag list.
    assert screen.required_tags() == ['Presion_PV', 'Temperatura.Value', 'TotalPowerDemo']

    exprs = screen.expressions()
    cp_exprs = [e for e in exprs if e['link'].startswith('custom property')]
    assert cp_exprs == [
        {'object': 'trend', 'link': 'custom property (Pen1)', 'expression': 'InTouch:TotalPowerDemo'},
        {'object': 'trend', 'link': 'custom property (Pen2)', 'expression': 'Temperatura.Value'},
        {'object': 'trend', 'link': 'custom property (Pen3)', 'expression': 'DemoEnergy + 1'},
        {'object': 'trend', 'link': 'custom property (Pen4)', 'expression': '100'},
    ]
    refs = screen.collect_refs()
    assert refs['required_tags'] == ['Presion_PV', 'Temperatura.Value', 'TotalPowerDemo']
    assert refs['required_windows'] == ['DemoHistory']
    assert refs['archestra_symbols'] == ['SA_Trend_MultiPen']
    assert len(refs['expressions']) == len(exprs)


def test_bare_archestra_symbol_counts_as_dependency():
    screen = Screen(
        title='BareSym',
        objects=[Graphic(id='t1', kind='archestra_symbol', symbol_reference='SA_Trend_SinglePen', x=20, y=20)],
    )
    assert screen.has_dependencies() is True
    assert screen.required_tags() == []
    assert screen.archestra_symbols() == ['SA_Trend_SinglePen']


def test_preview_svg_renders_green_placeholder_for_archestra_symbol():
    screen = Screen(
        title='SvgTrend',
        width=800,
        height=600,
        objects=[
            Graphic(
                id='trend_box',
                kind='archestra_symbol',
                symbol_reference='SA_Trend_MultiPen',
                x=40,
                y=60,
                width=500,
                height=300,
                string_replaces={'LABEL': 'Mezclador'},
                custom_property_overrides=[
                    CustomPropertyOverride(name='Pen1', value='InTouch:Temperatura', is_constant=False)
                ],
            ),
            Graphic(
                id='trend_auto',
                kind='archestra_symbol',
                symbol_reference='SA_HistorianConnector',
                x=600,
                y=60,
            ),
        ],
    )
    svg_text = preview_svg(screen)
    root = ET.fromstring(svg_text)
    ns = '{http://www.w3.org/2000/svg}'
    groups = root.findall(f".//{ns}g[@data-type='ArchestrASymbol']")
    assert len(groups) == 2

    rect0 = groups[0].find(f'{ns}rect')
    assert rect0 is not None
    assert (rect0.get('fill'), rect0.get('stroke')) == ('#ECFDF5', '#059669')
    assert (rect0.get('width'), rect0.get('height')) == ('500', '300')
    text0 = groups[0].find(f'{ns}text')
    assert text0 is not None and text0.text == 'ArchestrA: SA_Trend_MultiPen (Mezclador)'
    title0 = groups[0].find(f'{ns}title')
    assert title0 is not None and 'custom property (Pen1): InTouch:Temperatura' in title0.text

    rect1 = groups[1].find(f'{ns}rect')
    assert rect1 is not None and int(rect1.get('width')) > 0 and int(rect1.get('height')) > 0
    text1 = groups[1].find(f'{ns}text')
    assert text1 is not None and text1.text == 'ArchestrA: SA_HistorianConnector'


def test_repeat_grid_and_upsert_work_with_archestra_symbols():
    proto = Graphic(
        id='cell',
        kind='archestra_symbol',
        symbol_reference='SA_Trend_SinglePen',
        title='SymCell',
        x=10,
        y=10,
        width=120,
        height=80,
    )
    screen = repeat_grid(Screen(title='Grid', width=800, height=600), proto, rows=1, columns=2, gap_x=10)
    assert [(o.id, o.title, o.x) for o in screen.objects] == [
        ('cell_1', 'SymCell_1', 10),
        ('cell_2', 'SymCell_2', 140),
    ]
    updated = upsert_objects(screen, [], remove_ids=['cell_1'])
    assert [o.id for o in updated.objects] == ['cell_2']

    no_size = Graphic(id='auto', kind='archestra_symbol', symbol_reference='SA_Trend_SinglePen', x=10, y=10)
    with pytest.raises(ValueError, match='explicit width and height'):
        repeat_grid(Screen(title='GridErr'), no_size, rows=1, columns=2)


def test_screen_json_schema_remains_valid_json():
    schema = Screen.model_json_schema()
    encoded = json.dumps(schema)
    assert 'archestra_symbol' in encoded
    assert 'CustomPropertyOverride' in encoded


# ------------------------------------------------------------------ winbuilder offline refusal


def test_winbuilder_refuses_archestra_symbol_offline_even_with_tagdb_and_windows(tmp_path: Path):
    screen = Screen(
        title='TrendWin',
        width=1280,
        height=768,
        objects=[
            Graphic(id='hdr', kind='rectangle', x=0, y=0, width=1280, height=48),
            Graphic(
                id='trend_1',
                kind='archestra_symbol',
                symbol_reference='SA_Trend_MultiPen',
                x=20,
                y=60,
                width=900,
                height=500,
                custom_property_overrides=[
                    CustomPropertyOverride(name='Pen1', value='InTouch:Temperatura', is_constant=False),
                ],
            ),
        ],
    )
    tag_by_name = {'Temperatura': {'id': 10, 'name': 'Temperatura', 'type': 'IOReal'}}
    win_nums = {'DemoHistory': 3}

    # Without tag_by_name
    ok0, reasons0 = wb.can_build_screen_offline(screen)
    assert ok0 is False
    assert len(reasons0) == 1
    assert 'ArchestrASymbol' in reasons0[0]
    assert 'SA_Trend_MultiPen' in reasons0[0]
    assert '0x01A2' in reasons0[0]

    # Even WITH full tag_by_name + window_numbers, offline synthesis is strictly refused
    ok1, reasons1 = wb.can_build_screen_offline(screen, tag_by_name=tag_by_name, window_numbers=win_nums)
    assert ok1 is False
    assert len(reasons1) == 1
    assert 'ArchestrASymbol' in reasons1[0]
    assert 'copy_object' in reasons1[0]

    with pytest.raises(ValueError, match='ArchestrASymbol'):
        wb.build_win_bytes(screen, format_version=2160, tag_by_name=tag_by_name, window_numbers=win_nums)

    # create_window_offline must refuse before touching disk
    (tmp_path / 'ww_wdws.ndx').write_text('00003 DemoHistory\r\n', encoding='cp1252')
    with pytest.raises(ValueError, match='ArchestrASymbol'):
        wb.create_window_offline(tmp_path, screen, tag_by_name=tag_by_name)
    assert list(tmp_path.glob('win*.win')) == []


def test_design_and_winbuilder_have_zero_lazy_internal_imports():
    for mod in (design, wb):
        src_path = Path(mod.__file__)
        tree = ast.parse(src_path.read_text(encoding='utf-8'))
        lazy = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level > 0 and node not in tree.body
        ]
        assert lazy == [], f'{src_path.name} has lazy internal imports: {lazy}'
