import xml.etree.ElementTree as ET

import pytest
from pydantic import ValidationError
from windowsmaker_mcp.design import (Graphic, Screen, pile_dashboard, popup_window, preview_svg, repeat_grid,
                                     upsert_objects, window_xml, with_window_scripts)


def test_xml_preserves_accents_and_escapes_markup():
    screen = Screen(title='Café Grades & Piles', objects=[Graphic(
        id='label', kind='text', x=10, y=10, width=200, height=40,
        text='A < B & C <script>alert(1)</script>')])
    root = ET.fromstring(window_xml(screen))
    assert root.findtext('Title') == screen.title
    assert root.findtext('ObjectList/Text/TextString') == screen.objects[0].text
    assert '<script>' not in preview_svg(screen)


@pytest.mark.parametrize('patch', [
    {'width': 10000}, {'id': '../outside'}, {'tag': 'X;StartApp("cmd");'},
    {'kind': 'button', 'tag': 'Count'}, {'kind': 'rectangle', 'show_window': 'Other'},
    {'text': '\x00'}, {'fill': 'url(http://example.com)'},
])
def test_invalid_graphics_rejected(patch):
    values = dict(id='value', kind='text', x=10, y=10, width=100, height=30, text='#')
    values.update(patch)
    with pytest.raises(ValidationError):
        Screen(title='Test', objects=[Graphic(**values)])


def test_duplicate_ids_and_offscreen_rejected():
    obj = Graphic(id='one', kind='rectangle', x=1000, y=10, width=30, height=30)
    with pytest.raises(ValidationError):
        Screen(title='Test', objects=[obj])
    obj = obj.model_copy(update={'x': 10})
    with pytest.raises(ValidationError):
        Screen(title='Test', objects=[obj, obj.model_copy(update={'id': 'ONE'})])


def test_template_has_50_piles_and_no_runtime_links():
    screen = pile_dashboard()
    labels = {item.id: item.text for item in screen.objects}
    assert screen.title == 'MCP Pile Status'
    assert labels['heading'] == 'Pile status'
    assert labels['label_1'] == 'PILE 01'
    assert labels['state_1'] == 'Unlinked'
    root = ET.fromstring(window_xml(screen))
    assert len([o for o in screen.objects if o.id.startswith('pile_')]) == 50
    assert root.find('.//AnimationLinks') is None
    assert root.find('.//ScriptOnShow') is None


def test_read_only_tag_and_navigation_mapping():
    screen = Screen(title='Test', objects=[
        Graphic(id='number', kind='text', x=10, y=10, width=100, height=30, text='####', tag='Active_Count_01'),
        Graphic(id='nav', kind='button', x=10, y=50, width=100, height=30, text='Home', show_window='Overview Diagram')])
    root = ET.fromstring(window_xml(screen))
    assert root.findtext('.//ValueDisplayAnalog/Expression') == 'Active_Count_01'
    assert root.findtext('.//ButtonShowWindow/WindowName') == 'Overview Diagram'
    assert root.find('.//ButtonActionScripts') is None


def test_click_script_on_rectangle_keeps_fill_and_action():
    row = Graphic(id='row_1', kind='rectangle', x=10, y=10, width=300, height=28, fill='#1E2A3A', stroke='#1E2A3A',
                  on_left_up='SelectedPile = 1;')
    root = ET.fromstring(window_xml(Screen(title='DemoList', objects=[row])))
    node = root.find("ObjectList/Rectangle[Title='row_1']")
    assert node.findtext('AnimationLinks/ButtonActionScripts/OnLeftUp') == 'SelectedPile = 1;'
    assert [node.findtext(f'FillColor/{c}') for c in 'RGB'] == ['30', '42', '58']


@pytest.mark.parametrize('kind', ['text', 'ellipse'])
def test_click_script_rejected_on_other_kinds(kind):
    with pytest.raises(ValidationError, match='button or a rectangle'):
        Graphic(id='x', kind=kind, x=0, y=0, width=10, height=10, text='A', on_left_up='X = 1;')


def test_default_screen_keeps_replace_window_properties():
    root = ET.fromstring(window_xml(Screen(title='Main')))
    assert [root.findtext(k) for k in ('WindowStyle', 'FrameStyle', 'TitleBar', 'CloseButton', 'SizeControls')] == \
        ['Replace', 'None', 'false', 'false', 'false']
    assert [root.findtext(f'Dimension/{k}') for k in ('Left', 'Top', 'Width', 'Height')] == ['0', '0', '1024', '768']


def test_popup_window_properties_and_position_in_xml():
    screen = Screen(title='Pile Details', width=300, height=180, window_type='Popup', left=490, top=294,
                    frame_style='Double', title_bar=True, close_button=True, size_controls=True)
    root = ET.fromstring(window_xml(screen))
    assert root.findtext('WindowStyle') == 'Popup'
    assert root.findtext('FrameStyle') == 'Double'
    assert [root.findtext(k) for k in ('TitleBar', 'CloseButton', 'SizeControls')] == ['true', 'true', 'true']
    assert [root.findtext(f'Dimension/{k}') for k in ('Left', 'Top', 'Width', 'Height')] == ['490', '294', '300', '180']


@pytest.mark.parametrize('patch', [
    {'close_button': True},                                          # close button without title bar
    {'frame_style': 'None', 'title_bar': True},                      # title bar without frame
    {'frame_style': 'None', 'size_controls': True},                  # size controls without frame
    {'window_type': 'Replace'},                                      # Replace windows keep the 320x240 minimum
    {'left': 7600},                                                  # beyond the largest supported screen
    {'top': -1}, {'window_type': 'Modal'}, {'frame_style': '3D'},
    {'width': 39},
])
def test_invalid_popup_window_rejected(patch):
    values = dict(title='Popup', width=200, height=100, window_type='Popup', frame_style='Single')
    values.update(patch)
    with pytest.raises(ValidationError):
        Screen(**values)


def test_small_overlay_allowed():
    assert Screen(title='DemoPad', width=120, height=80, window_type='Overlay').width == 120


def test_hide_window_link_and_target_windows():
    screen = Screen(title='Main', objects=[
        Graphic(id='open', kind='button', x=10, y=10, width=100, height=30, text='Details', show_window='Pile Details'),
        Graphic(id='swap', kind='button', x=10, y=50, width=100, height=30, text='Change',
                show_window='Shifts', hide_window='pile details')])
    root = ET.fromstring(window_xml(screen))
    swap = root.find("ObjectList/Button[Title='swap']/AnimationLinks")
    assert swap.findtext('ButtonShowWindow/WindowName') == 'Shifts'
    assert swap.findtext('ButtonHideWindow/WindowName') == 'pile details'
    assert root.find("ObjectList/Button[Title='open']//ButtonHideWindow") is None
    assert screen.target_windows() == ['Pile Details', 'Shifts']


@pytest.mark.parametrize('patch', [
    {'kind': 'text'},                                                # hide link only on buttons
    {'on_left_up': 'X = 1;'},                                        # link and click script are exclusive
    {'show_window': 'Details'},                                      # show and hide the same window
])
def test_invalid_hide_window_rejected(patch):
    values = dict(id='close', kind='button', x=10, y=10, width=100, height=30, text='Close', hide_window='Details')
    values.update(patch)
    with pytest.raises(ValidationError):
        Graphic(**values)


def test_window_cannot_hide_itself_through_a_link():
    close = Graphic(id='close', kind='button', x=10, y=10, width=80, height=30, text='Close', hide_window='DETAILS')
    with pytest.raises(ValidationError, match='cannot hide itself'):
        Screen(title='Details', width=200, height=100, window_type='Popup', objects=[close])


def test_popup_window_helper_centres_framed_popup():
    label = Graphic(id='msg', kind='text', x=10, y=10, width=200, height=30, text='Pile 01')
    screen = popup_window('Pile Details', 400, 240, [label])
    assert (screen.window_type, screen.left, screen.top) == ('Popup', 440, 264)
    assert (screen.frame_style, screen.title_bar, screen.close_button, screen.size_controls) == ('Single', True, True, False)
    assert screen.objects == [label]
    assert popup_window('X', 200, 100, parent_width=1024, parent_height=768, resizable=True).size_controls
    with pytest.raises(ValueError):
        popup_window('Too big', 1300, 200)


def test_preview_draws_chrome_and_offsets_client_area():
    plain = ET.fromstring(preview_svg(Screen(title='Main')))
    assert (plain.get('width'), plain.get('height')) == ('1024', '768')
    assert plain.find("{*}g[@id='window_title_bar']") is None
    popup = popup_window('<Pile> Details', 300, 150)
    svg = preview_svg(popup)
    root = ET.fromstring(svg)
    # Single frame (1 px each side) plus a 22 px title bar.
    assert (root.get('width'), root.get('height')) == ('302', '174')
    assert root.find("{*}g[@id='window_client']").get('transform') == 'translate(1 23)'
    assert [t.text for t in root.iter('{http://www.w3.org/2000/svg}text')] == ['<Pile> Details', '×']
    assert '<Pile>' not in svg


# ---------------------------------------------------------------- dynamic links (guide pp. 73-77, 84-85, 106-107)

def links_of(obj, screen_kwargs=None):
    root = ET.fromstring(window_xml(Screen(title='Links', objects=[obj], **(screen_kwargs or {}))))
    return root.find(f"ObjectList/{obj.kind.title()}[Title='{obj.id}']/AnimationLinks")


def test_visibility_and_fill_colour_links():
    lamp = Graphic(id='lamp', kind='ellipse', x=10, y=10, width=30, height=30, visible_when='Pump_Enabled',
                   fill_when={'expression': 'Pump_Run AND NOT Pump_Fault', 'on_color': '#00FF00',
                              'off_color': '#808080'})
    links = links_of(lamp)
    assert links.findtext('Visibility/Expression') == 'Pump_Enabled'
    assert links.findtext('Visibility/State') == 'On'
    fill = links.find('FillColorDiscrete')
    assert fill.findtext('Expression') == 'Pump_Run AND NOT Pump_Fault'
    assert [fill.findtext(f'OnColor/{c}') for c in 'RGB'] == ['0', '255', '0']
    assert [fill.findtext(f'OffColor/{c}') for c in 'RGB'] == ['128', '128', '128']
    assert lamp.expressions() == [
        {'object': 'lamp', 'link': 'visibility', 'expression': 'Pump_Enabled'},
        {'object': 'lamp', 'link': 'discrete fill colour', 'expression': 'Pump_Run AND NOT Pump_Fault'}]


@pytest.mark.parametrize('value_type, extra, element', [
    ('analog', {'min': 0, 'max': 1500}, 'UserInputAnalog'),
    ('string', {}, 'UserInputString'),
    ('discrete', {}, 'UserInputDiscrete')])
def test_user_input_links(value_type, extra, element):
    field = Graphic(id='setpoint', kind='text', x=10, y=10, width=80, height=24, text='####', tag='SP_Speed',
                    value_type=value_type, input={'message': 'Speed (rpm)', **extra})
    links = links_of(field)
    assert links.findtext(f'ValueDisplay{value_type.title()}/Expression') == 'SP_Speed'
    link = links.find(element)
    assert link.findtext('Message') == 'Speed (rpm)' and link.findtext('Expression') == 'SP_Speed'
    if value_type == 'analog':
        assert (link.findtext('MinAnalogValue'), link.findtext('MaxAnalogValue')) == ('0.0', '1500.0')
    if value_type == 'string':
        assert link.findtext('EchoCharacters') == 'true'


@pytest.mark.parametrize('patch, message', [
    ({'kind': 'text', 'text': 'A', 'fill_when': {'expression': 'X'}}, 'fill_when requires'),
    ({'kind': 'text', 'text': 'A', 'input': {'message': 'M', 'min': 0, 'max': 1}}, 'input requires'),
    ({'kind': 'button', 'text': 'A', 'tag': None, 'input': {'message': 'M'}}, 'input requires'),
    ({'kind': 'text', 'text': '#', 'tag': 'T', 'input': {'message': 'M'}}, 'min < max'),
    ({'kind': 'text', 'text': '#', 'tag': 'T', 'input': {'message': 'M', 'min': 5, 'max': 5}}, 'min < max'),
    ({'kind': 'text', 'text': '#', 'tag': 'T', 'value_type': 'string', 'input': {'message': 'M', 'max': 5}},
     'only apply to analog'),
    ({'kind': 'rectangle', 'visible_when': ' X'}, 'single line'),
    ({'kind': 'rectangle', 'visible_when': 'A\nB'}, 'single line'),
    ({'kind': 'rectangle', 'visible_when': 'x' * 1024}, 'at most 1023'),
    ({'kind': 'rectangle', 'fill_when': {'expression': 'X', 'on_color': 'green'}}, 'pattern'),
])
def test_invalid_dynamic_links_rejected(patch, message):
    base = {'id': 'x', 'kind': 'rectangle', 'x': 0, 'y': 0, 'width': 10, 'height': 10}
    with pytest.raises(ValidationError, match=message):
        Graphic(**{**base, **patch})


def test_font_family_goes_into_text_info():
    label = Graphic(id='label', kind='text', x=0, y=0, width=120, height=20, text='Demo', font='Tahoma')
    root = ET.fromstring(window_xml(Screen(title='Fonts', objects=[label])))
    assert root.findtext("ObjectList/Text[Title='label']/TextInfo/Font") == 'Tahoma'
    assert 'font-family="Tahoma, Arial, sans-serif"' in preview_svg(Screen(title='Fonts', objects=[label]))
    default = Graphic(id='other', kind='text', x=0, y=0, width=120, height=20, text='A')
    assert ET.fromstring(window_xml(Screen(title='F', objects=[default]))).findtext(
        "ObjectList/Text/TextInfo/Font") == 'Arial'


def test_text_colour_and_disable_links():
    start = Graphic(id='start', kind='button', x=0, y=0, width=120, height=40, text='Start',
                    on_left_up='Demo_Start = 1;', disabled_when='NOT Demo_CanStart',
                    text_color_when={'expression': 'Demo_Row1_Selected', 'on_color': '#FFFFFF', 'off_color': '#000000'})
    links = links_of(start)
    colour = links.find('TextColorDiscrete')
    assert colour.findtext('Expression') == 'Demo_Row1_Selected'
    assert [colour.findtext(f'OnColor/{c}') for c in 'RGB'] == ['255', '255', '255']
    assert [colour.findtext(f'OffColor/{c}') for c in 'RGB'] == ['0', '0', '0']
    assert (links.findtext('Disable/Expression'), links.findtext('Disable/State')) == ('NOT Demo_CanStart', 'On')
    assert {e['link'] for e in start.expressions()} >= {'discrete text colour', 'disable'}
    # A clickable rectangle can be disabled too.
    row = Graphic(id='row', kind='rectangle', x=0, y=0, width=10, height=10, on_left_up='Sel = 1;',
                  disabled_when='Demo_Locked')
    assert links_of(row).findtext('Disable/Expression') == 'Demo_Locked'


@pytest.mark.parametrize('patch, message', [
    ({'kind': 'text', 'text': 'A', 'disabled_when': 'X'}, 'disabled_when requires'),
    ({'kind': 'rectangle', 'disabled_when': 'X'}, 'disabled_when requires'),
    ({'kind': 'rectangle', 'text_color_when': {'expression': 'X'}}, 'text_color_when requires'),
    ({'kind': 'text', 'text': 'A', 'font': 'Arial;Bold'}, 'pattern'),
    ({'kind': 'text', 'text': 'A', 'font': ' Tahoma'}, 'pattern'),
    ({'kind': 'text', 'text': 'A', 'font': 'x' * 40}, 'pattern'),
])
def test_invalid_font_and_new_links_rejected(patch, message):
    base = {'id': 'x', 'kind': 'rectangle', 'x': 0, 'y': 0, 'width': 10, 'height': 10}
    with pytest.raises(ValidationError, match=message):
        Graphic(**{**base, **patch})


def test_dynamic_links_are_dependencies():
    plain = Screen(title='Plain', objects=[Graphic(id='box', kind='rectangle', x=0, y=0, width=10, height=10)])
    assert not plain.has_dependencies() and links_of(plain.objects[0]) is None
    linked = plain.model_copy(update={'objects': [plain.objects[0].model_copy(update={'visible_when': 'Show'})]})
    assert linked.has_dependencies() and linked.expressions()[0]['expression'] == 'Show'
    assert 'visibility: Show' in preview_svg(linked)


# ---------------------------------------------------------------- revisions

def test_upsert_grid_and_window_scripts_return_new_screens():
    screen = Screen(title='Main', objects=[Graphic(id='a', kind='rectangle', x=0, y=0, width=10, height=10)])
    moved = upsert_objects(screen, [Graphic(id='a', kind='rectangle', x=5, y=5, width=10, height=10),
                                    Graphic(id='b', kind='text', x=0, y=50, width=40, height=20, text='B')])
    assert [(o.id, o.x) for o in moved.objects] == [('a', 5), ('b', 0)] and screen.objects[0].x == 0
    assert [o.id for o in upsert_objects(moved, [], ['a']).objects] == ['b']
    with pytest.raises(ValueError, match='not found'):
        upsert_objects(screen, [], ['zz'])
    with pytest.raises(ValueError, match='Duplicate'):
        upsert_objects(screen, [moved.objects[1], moved.objects[1]])
    cell = Graphic(id='cell', kind='text', x=0, y=100, width=40, height=20, text='P{n}')
    grid = repeat_grid(screen, cell, 2, 3, gap_x=5, gap_y=5)
    assert [o.id for o in grid.objects[1:]] == [f'cell_{i}' for i in range(1, 7)]
    assert (grid.objects[-1].x, grid.objects[-1].y, grid.objects[-1].text) == (90, 125, 'P6')
    with pytest.raises(ValueError, match='Invalid grid'):
        repeat_grid(screen, cell, 0, 3)
    scripted = with_window_scripts(screen, on_show='A = 1;', frequency_ms=500)
    assert (scripted.on_show, scripted.script_frequency_ms, screen.on_show) == ('A = 1;', 500, '')


def test_upsert_objects_and_remove_ids_are_case_insensitive():
    screen = Screen(title='Main', objects=[
        Graphic(id='header', kind='rectangle', x=0, y=0, width=100, height=20),
        Graphic(id='footer', kind='rectangle', x=0, y=50, width=100, height=20),
    ])
    updated = upsert_objects(screen, [Graphic(id='Header', kind='rectangle', x=10, y=5, width=100, height=20)])
    assert [(o.id, o.x) for o in updated.objects] == [('Header', 10), ('footer', 0)]
    removed = upsert_objects(updated, [], remove_ids=['HEADER'])
    assert [o.id for o in removed.objects] == ['footer']
    with pytest.raises(ValueError, match='Duplicate'):
        upsert_objects(screen, [
            Graphic(id='dup', kind='rectangle', x=0, y=0, width=10, height=10),
            Graphic(id='DUP', kind='rectangle', x=20, y=0, width=10, height=10),
        ])


@pytest.mark.parametrize('tag', ['Motor-1', 'Tank#2', 'PLC@1', 'Tag.HiLimit', 'Motor-1.Value', 'Pump1\\Speed.EU'])
def test_graphic_tag_accepts_intouch_chars_and_dotfields(tag):
    obj = Graphic(id='v', kind='text', x=0, y=0, width=80, height=20, text='#', tag=tag)
    assert obj.tag == tag


@pytest.mark.parametrize('bad_tag', ['-Motor', 'Tag.', '.Value', 'Tag..Value', 'a' * 33, 'X;Cmd()'])
def test_graphic_tag_rejects_invalid_tags(bad_tag):
    with pytest.raises(ValidationError):
        Graphic(id='v', kind='text', x=0, y=0, width=80, height=20, text='#', tag=bad_tag)


def test_font_pattern_allows_underscores():
    obj = Graphic(id='lbl', kind='text', x=0, y=0, width=80, height=20, text='Hi', font='MS_Sans_Serif')
    assert obj.font == 'MS_Sans_Serif'


def test_custom_comment_and_crlf_scripts_in_xml():
    default_root = ET.fromstring(window_xml(Screen(title='Default')))
    assert default_root.findtext('Comment') == 'Generated by windowsmaker-mcp'
    screen = Screen(
        title='Custom',
        comment='Diagnostics – overview',
        on_show='A = 1;\nB = 2;',
        on_hide='C = 0;\nD = 0;',
        while_showing='T = T + 1;\nU = T;',
        objects=[Graphic(id='btn', kind='button', x=10, y=10, width=80, height=30,
                         text='Ok', on_left_up='X = 1;\nY = 2;')],
    )
    raw = window_xml(screen)
    assert b'<Comment>Diagnostics' in raw
    assert ET.fromstring(raw).findtext('Comment') == 'Diagnostics – overview'
    assert b'A = 1;\r\nB = 2;' in raw
    assert b'C = 0;\r\nD = 0;' in raw
    assert b'T = T + 1;\r\nU = T;' in raw
    assert b'X = 1;\r\nY = 2;' in raw


def test_cp1252_validation_allows_accents_and_rejects_unrepresentable():
    ok = Screen(
        title='Design áéíóúñ',
        comment='Pressure 25°C ¿OK? ¡Yes! €10',
        on_show='Msg = "CAFÉ";',
        objects=[Graphic(id='lbl', kind='text', x=0, y=0, width=200, height=30, text='ÁÉÍÓÚ üÜ')],
    )
    assert ok.title == 'Design áéíóúñ'
    with pytest.raises(ValidationError, match='cp1252'):
        Screen(title='Temp ≥ 50')
    with pytest.raises(ValidationError, match='cp1252'):
        Screen(title='Ok', comment='Emoji 🚀')
    with pytest.raises(ValidationError, match='cp1252'):
        Screen(title='Ok', on_show='X = "中";')
    with pytest.raises(ValidationError, match='cp1252'):
        Graphic(id='lbl', kind='text', x=0, y=0, width=80, height=20, text='A ≥ B')
