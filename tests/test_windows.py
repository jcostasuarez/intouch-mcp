from pathlib import Path

import pytest
from windowsmaker_mcp.design import Graphic, Screen
from windowsmaker_mcp import windows as wnd


def nb(text):
    """Encode like WindowMaker: every space becomes ' &nbsp '."""
    return text.replace(' ', ' &nbsp ')


REPORT = ('\ufeff<br> Demo <html> <body> <br> <img src="Demo.png"> \n'
          + ''.join(f'<br>{nb(line)} \n' for line in [
              'Window Report for "Demo"',
              'Window Scripts for "Demo":',
              '        Script on Show:',
              '',
              '                A = 1;',
              '                CALL Init( );',
              '',
              'Object Type: Button',
              '        Location: left: 20 top: 20 right: 180 bottom: 60',
              'Caption  :Go',
              '        Text Color  :RGB ( 23 32 51 )',
              '    Link:',
              'Type: Push Button - Action Script',
              'Condition Type: On Left/Key Up',
              'Statement:',
              '               IF A THEN',
              '                 B = 2;',
              '               ENDIF;',
              '',
              '    Link:',
              'Type: Visibility - Discrete Expression',
              'Expression  :A == 1',
              'Object Type: Wizard',
              '        Location: left: 0 top: 0 right: 10 bottom: 10',
              'Object Name:     Symbol Factory',
              '    Property:',
              '        Data Type:      STATEMENT',
              '        Name:           TPA_STMT',
              '        Value:          Hide "Demo";',
              'Database entries used in "Demo"',
              '    A    ',
              '    B'])).encode('utf-8')


def test_parse_report_objects_links_and_scripts():
    parsed = wnd.parse_report(REPORT)
    assert parsed['window_scripts'] == {'on_show': 'A = 1;\nCALL Init( );'}
    button, wizard = parsed['objects']
    assert button['location'] == {'x': 20, 'y': 20, 'width': 160, 'height': 40}
    assert button['properties']['Caption'] == 'Go' and button['properties']['Text Color'] == '#172033'
    action, visibility = button['links']
    assert action['statement'] == 'IF A THEN\n  B = 2;\nENDIF;'
    assert action['fields'] == {'Condition Type': 'On Left/Key Up'}
    assert visibility == {'type': 'Visibility - Discrete Expression', 'fields': {'Expression': 'A == 1'}}
    assert wizard['wizard_properties'] == [{'data_type': 'STATEMENT', 'name': 'TPA_STMT', 'value': 'Hide "Demo";'}]
    assert parsed['tags'] == ['A', 'B']


def test_report_index():
    index = b'\xef\xbb\xbf<a href="Hist\xc3\xb3ricos.html"> Hist\xc3\xb3ricos </a> <a href="application.html"> x </a>'
    assert wnd.report_windows(index) == {'Históricos': 'Históricos.html'}


@pytest.mark.parametrize('href', ['Panel%20N%C2%BA%201', 'Panel%20N%BA%201', 'Panel Nº 1'])
def test_report_decodes_filename_only(href):
    index = f'<a href="{href}%2B%2520.html"> Panel Nº 1+%20 </a>'.encode('utf-8')
    assert wnd.report_windows(index) == {'Panel Nº 1+%20': 'Panel Nº 1+%20.html'}


@pytest.mark.parametrize('href', ['..%2fOther', '..%5COther', 'C%3AOther', 'Panel%00Other'])
def test_report_rejects_encoded_path_characters(href):
    with pytest.raises(ValueError):
        wnd.report_windows(f'<a href="{href}.html"> Panel </a>'.encode())


def screens(*titles, nav=None):
    result = {}
    for n, title in enumerate(titles):
        objects = [Graphic(id='b', kind='button', x=0, y=0, width=10, height=10, show_window=nav)] if nav else []
        result[f's{n}'] = (Screen(title=title, objects=objects), Path(f'C:/w/s{n}.xml'))
    return result


def test_plan_sequences_commands_and_expected_index():
    body, final, review = wnd.plan(['Main', 'Old'], [
        {'action': 'replace', 'window': 'main', 'screen_id': 's0'},
        {'action': 'rename', 'window': 'Old', 'new_name': 'Older'},
        {'action': 'create', 'screen_id': 's1'},
        {'action': 'delete', 'window': 'Older'}], screens('Main', 'Extra', nav='Main'))
    assert body[:6] == ['.WINDOWDELETE', '.WINDOWNAME=Main', '.GO', '.WINDOWCREATE', '.XMLFILEPATH=C:\\w\\s0.xml', '.GO'] \
        or body[:6] == ['.WINDOWDELETE', '.WINDOWNAME=Main', '.GO', '.WINDOWCREATE', '.XMLFILEPATH=C:/w/s0.xml', '.GO']
    assert '.NEWWINDOWNAME=Older' in body and body[-3:] == ['.WINDOWDELETE', '.WINDOWNAME=Older', '.GO']
    assert final == ['Extra', 'Main'] and [r['action'] for r in review] == ['replace', 'rename', 'create', 'delete']


@pytest.mark.parametrize('changes', [
    [{'action': 'create', 'screen_id': 's0'}],                       # title exists: needs replace
    [{'action': 'delete', 'window': 'Missing'}],
    [{'action': 'rename', 'window': 'Main', 'new_name': 'Other'}],   # target exists
    [{'action': 'create', 'screen_id': 's1'}, {'action': 'rename', 'window': 'Main', 'new_name': 'Navegación'}],  # non-ASCII in WindowMaker command batch
    [{'action': 'delete', 'window': 'Main', 'extra': 1}],
    [{'action': 'replace', 'window': 'Other', 'screen_id': 's1'}],  # navigation to deleted window
    [{'action': 'delete', 'window': 'Other'}, {'action': 'create', 'screen_id': 's2'}],  # hides a deleted window
])
def test_plan_rejects_what_windowmaker_would_skip(changes):
    available = {**screens('Main'), 's1': (Screen(title='Nav', objects=[
        Graphic(id='b', kind='button', x=0, y=0, width=10, height=10, show_window='Other')]), Path('C:/w/s1.xml')),
                 's2': (Screen(title='Pop', width=100, height=60, window_type='Popup', objects=[
        Graphic(id='b', kind='button', x=0, y=0, width=10, height=10, hide_window='Other')]), Path('C:/w/s2.xml'))}
    with pytest.raises(ValueError):
        wnd.plan(['Main', 'Other'], changes, available)


def test_command_file_is_ascii_crlf():
    data = wnd.command_file(Path('C:/w/log.txt'), ['.WINDOWDELETE', '.WINDOWNAME=A', '.GO'])
    assert data.startswith(b'.WINDOWMAKERCOMMANDFILE\r\n.VERSION=1\r\n') and data.endswith(b'.GO\r\n')
    with pytest.raises(ValueError):
        wnd.command_file(Path('C:/w/log.txt'), ['.WINDOWNAME=Navegación'])


def test_parse_report_resets_prop_and_link_state():
    raw = ('<br><html><body>\n' + ''.join(f'<br>{nb(line)} \n' for line in [
        'Object Type: Wizard',
        '        Location: left: 0 top: 0 right: 50 bottom: 20',
        '    Property:',
        '        Data Type:      STATEMENT',
        '        Name:           TPA_STMT',
        '        Value:          Hide "A";',
        '                        Show "B";',
        '    Link:',
        'Type: Visibility - Discrete Expression',
        'Expression  :Tag_Vis',
        '    Property:',
        '        Data Type:      DWORD',
        '        Name:           flags',
        '        Value:          42',
    ])).encode('utf-8')
    (wizard,) = wnd.parse_report(raw)['objects']
    assert wizard['wizard_properties'] == [
        {'data_type': 'STATEMENT', 'name': 'TPA_STMT', 'value': 'Hide "A";\nShow "B";'},
        {'data_type': 'DWORD', 'name': 'flags', 'value': '42'},
    ]
    assert wizard['links'] == [{'type': 'Visibility - Discrete Expression', 'fields': {'Expression': 'Tag_Vis'}}]


@pytest.mark.parametrize('encoding, bom', [
    ('cp1252', b''),
    ('utf-8', b''),
    ('utf-8-sig', b''),
    ('utf-16-le', b'\xff\xfe'),
    ('utf-16-be', b'\xfe\xff'),
])
def test_report_decoding_preserves_spanish_accents(encoding, bom):
    index_text = '<A HREF="Navegación.html"> Navegación </A> <A HREF="APPLICATION.HTML"> App </A>'
    assert wnd.report_windows(bom + index_text.encode(encoding)) == {'Navegación': 'Navegación.html'}
    page_text = ('<br><html><body>\n'
                 + f'<br>{nb("Object Type: Text")}\n'
                 + f'<br>{nb("Caption  :Diseño: áéíóúñÑ")}\n')
    parsed = wnd.parse_report(bom + page_text.encode(encoding))
    assert parsed['objects'][0]['properties']['Caption'] == 'Diseño: áéíóúñÑ'


def test_rgb_only_converts_pure_color_values():
    assert wnd.rgb('RGB ( 23 32 51 )') == '#172033'
    assert wnd.rgb('Caption RGB ( 23 32 51 ) label') is None
    raw = ('<br><html><body>\n'
           + f'<br>{nb("Object Type: Text")}\n'
           + f'<br>{nb("Caption  :Color RGB ( 23 32 51 ) activo")}\n'
           + f'<br>{nb("Text Color  :RGB ( 23 32 51 )")}\n').encode('utf-8')
    props = wnd.parse_report(raw)['objects'][0]['properties']
    assert props['Caption'] == 'Color RGB ( 23 32 51 ) activo'
    assert props['Text Color'] == '#172033'


@pytest.mark.parametrize('changes, match', [
    ([{'action': 'create', 'screen_id': ''}], 'Unknown or missing screen_id'),
    ([{'action': 'create', 'screen_id': 'missing'}], 'Unknown or missing screen_id'),
    ([{'action': 'replace', 'window': 'Main', 'screen_id': None}], 'Unknown or missing screen_id'),
    ([{'action': 'create', 'screen_id': 'accent'}], 'printable ASCII'),
    ([{'action': 'replace', 'window': 'Main', 'screen_id': 'accent'}], 'printable ASCII'),
])
def test_plan_validates_screen_id_and_screen_title_consistently(changes, match):
    available = {
        **screens('Main'),
        'accent': (Screen(title='Navegación'), Path('C:/w/accent.xml')),
    }
    with pytest.raises(ValueError, match=match):
        wnd.plan(['Main'], changes, available)


# ----------------------------------------------------------------------------- offline window operations


def test_plan_duplicate_and_update_properties_canonical_and_aliases():
    plan_dict = wnd.plan_changes(['Main', 'Alarms'], [
        {'op': 'duplicate', 'source': 'main', 'title': 'Main_Copy',
         'properties': {'comment': 'Diseño bombas', 'bg_color': '#1a2b3c', 'width': 1280, 'height': 768}},
        {'op': 'update_properties', 'title': 'main_copy',
         'properties': {'while_showing_ms': 500, 'bg_color': '#0f172a'}},
    ])
    assert plan_dict['execution_mode'] == 'offline'
    assert plan_dict['commands'] == []
    assert plan_dict['expected'] == ['Alarms', 'Main', 'Main_Copy']
    assert plan_dict['changes'] == [
        {'action': 'duplicate', 'window': 'Main', 'new_name': 'Main_Copy',
         'properties': {'comment': 'Diseño bombas', 'bg_color': '#1A2B3C', 'width': 1280, 'height': 768}},
        {'action': 'update_properties', 'window': 'Main_Copy',
         'properties': {'while_showing_ms': 500, 'bg_color': '#0F172A'}},
    ]
    assert [r['action'] for r in plan_dict['review']] == ['duplicate', 'update_properties']
    assert plan_dict['review'][0]['result_title'] == 'Main_Copy'

    # Legacy 3-tuple plan() remains 100% compatible and accepts canonical form too.
    body, final, review = wnd.plan(['Main'], [
        {'action': 'duplicate', 'window': 'Main', 'new_name': 'CopyA'},
        {'action': 'update_properties', 'window': 'CopyA', 'properties': {'comment': '', 'width': 1, 'height': 10000, 'while_showing_ms': 0}},
    ])
    assert body == []
    assert final == ['CopyA', 'Main']
    assert review[1]['properties'] == {'comment': '', 'width': 1, 'height': 10000, 'while_showing_ms': 0}


@pytest.mark.parametrize('changes', [
    # duplicate errors
    [{'op': 'duplicate', 'source': 'Missing', 'title': 'NewWin'}],
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Other'}],            # collides with existing
    [{'op': 'duplicate', 'source': 'Main', 'title': 'main'}],             # collides case-insensitively with source
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main 😀'}],           # non-cp1252 window name
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main"1'}],           # forbidden quote
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main/1'}],           # forbidden slash
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main\\1'}],          # forbidden backslash
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main*1'}],           # forbidden wildcard
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main?1'}],           # forbidden wildcard
    [{'op': 'duplicate', 'source': 'Main', 'title': 'Main\x85'}],         # C1 control char
    [{'op': 'duplicate', 'source': 'Main', 'title': ' Leading'}],         # edge space
    [{'op': 'duplicate', 'source': 'Main', 'title': 'A' * 33}],           # >32 chars
    [{'action': 'duplicate', 'window': 'Main', 'source': 'Main', 'new_name': 'X'}],   # duplicate source keys
    [{'action': 'duplicate', 'window': 'Main', 'new_name': 'X', 'title': 'X'}],       # duplicate target keys
    [{'action': 'duplicate', 'op': 'duplicate', 'window': 'Main', 'new_name': 'X'}],  # both action and op
    [{'action': 'duplicate', 'window': 'Main', 'new_name': 'X', 'extra': 1}],
    [{'action': 'duplicate', 'window': 'Main', 'new_name': 'X', 'properties': 'bad'}],
    [{'action': 'duplicate', 'window': 'Main', 'new_name': 'X', 'properties': {'unknown': 1}}],
    # update_properties errors
    [{'op': 'update_properties', 'title': 'Missing', 'properties': {'width': 800}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {}}],                 # empty properties
    [{'op': 'update_properties', 'title': 'Main', 'properties': None}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'bogus': 1}}],       # unknown key
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'width': True}}],    # bool rejected as int
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'height': False}}],  # bool rejected as int
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'while_showing_ms': True}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'width': 0}}],       # out of range
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'width': 10001}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'height': -5}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'height': 10001}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'while_showing_ms': -1}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'while_showing_ms': 3600001}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'width': 800.5}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'bg_color': '#FFF'}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'bg_color': '112233'}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'bg_color': '#GGGGGG'}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'bg_color': 0x112233}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'comment': 'a' * 256}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'comment': 'line1\nline2'}}],
    [{'op': 'update_properties', 'title': 'Main', 'properties': {'comment': 'emoji 😀'}}],
    [{'action': 'update_properties', 'window': 'Main', 'title': 'Main', 'properties': {'width': 100}}],
    [{'action': 'update_properties', 'window': 'Main', 'properties': {'width': 100}, 'extra': 1}],
])
def test_plan_rejects_invalid_duplicate_and_update_properties(changes):
    with pytest.raises(ValueError):
        wnd.plan_changes(['Main', 'Other'], changes)


def test_chained_offline_batches():
    p1 = wnd.plan_changes(['Main', 'Old'], [
        {'action': 'duplicate', 'window': 'Main', 'new_name': 'Draft', 'properties': {'width': 800}},
        {'action': 'rename', 'window': 'Draft', 'new_name': 'Overview'},
        {'action': 'update_properties', 'window': 'Overview', 'properties': {'height': 600, 'bg_color': '#abcdef'}},
        {'action': 'rename', 'window': 'Old', 'new_name': 'TempOld'},
        {'action': 'delete', 'window': 'TempOld'},
    ])
    assert p1['execution_mode'] == 'offline'
    assert p1['commands'] == []
    assert p1['expected'] == ['Main', 'Overview']
    assert [c['action'] for c in p1['changes']] == ['duplicate', 'rename', 'update_properties', 'rename', 'delete']
    assert p1['changes'][2]['properties'] == {'height': 600, 'bg_color': '#ABCDEF'}


def test_execution_mode_is_offline_plan_and_mixed_batch_rejection():
    available = screens('NewWin', 'Main')
    offline_dr = wnd.plan_changes(['Main', 'Old'], [
        {'action': 'rename', 'window': 'Old', 'new_name': 'Older'},
        {'action': 'delete', 'window': 'Older'},
    ])
    assert offline_dr['execution_mode'] == 'offline'
    assert wnd.is_offline_plan(offline_dr) is True
    # Pure delete/rename still emits legacy WindowMaker command lines for backwards compatibility.
    assert '.WINDOWRENAME' in offline_dr['commands'] and '.WINDOWDELETE' in offline_dr['commands']

    wm_plan = wnd.plan_changes(['Main', 'Old'], [
        {'action': 'replace', 'window': 'Main', 'screen_id': 's1'},
        {'action': 'delete', 'window': 'Old'},
    ], available)
    assert wm_plan['execution_mode'] == 'windowmaker'
    assert wnd.is_offline_plan(wm_plan) is False

    # Fallback when execution_mode is omitted or a raw list of changes is passed.
    assert wnd.is_offline_plan({'changes': [{'op': 'duplicate', 'source': 'Main', 'title': 'Copy'}]}) is True
    assert wnd.is_offline_plan({'changes': [{'action': 'create', 'screen_id': 's0'}]}) is False
    assert wnd.is_offline_plan([{'action': 'update_properties', 'window': 'Main', 'properties': {'width': 640}}]) is True
    assert wnd.is_offline_plan([{'action': 'create', 'screen_id': 's0'}]) is False
    assert wnd.is_offline_plan({'changes': []}) is False
    assert wnd.is_offline_plan([]) is False

    with pytest.raises(ValueError, match='execution_mode'):
        wnd.is_offline_plan({'execution_mode': 'bogus'})

    # Mixed create/replace with offline-only duplicate/update_properties must be rejected.
    with pytest.raises(ValueError, match='Cannot mix WindowMaker'):
        wnd.plan_changes(['Main'], [
            {'action': 'create', 'screen_id': 's0'},
            {'action': 'duplicate', 'window': 'Main', 'new_name': 'Copy'},
        ], available)
    with pytest.raises(ValueError, match='Cannot mix WindowMaker'):
        wnd.plan_changes(['Main'], [
            {'action': 'replace', 'window': 'Main', 'screen_id': 's1'},
            {'action': 'update_properties', 'window': 'Main', 'properties': {'width': 800}},
        ], available)

    # command_file rejects empty body from offline-only plans and rejects plan dicts directly.
    offline_only = wnd.plan_changes(['Main'], [
        {'action': 'duplicate', 'window': 'Main', 'new_name': 'Copy'},
    ])
    assert offline_only['commands'] == []
    with pytest.raises(ValueError, match='offline'):
        wnd.command_file(Path('C:/w/log.txt'), offline_only['commands'])
    with pytest.raises(ValueError, match='offline'):
        wnd.command_file(Path('C:/w/log.txt'), offline_only)  # type: ignore[arg-type]


def test_verify_offline_passes_chained_ops_and_colorref_matching():
    before = {'Main': 1, 'Old': 2}
    plan_dict = wnd.plan_changes(list(before), [
        {'op': 'duplicate', 'source': 'Main', 'title': 'Draft',
         'properties': {'comment': 'Screen 1', 'bg_color': '#112233', 'width': 800, 'height': 600}},
        {'action': 'rename', 'window': 'Draft', 'new_name': 'Overview'},
        {'op': 'update_properties', 'title': 'Overview',
         'properties': {'width': 1024, 'while_showing_ms': 250}},
        {'action': 'rename', 'window': 'Old', 'new_name': 'OldTmp'},
        {'action': 'delete', 'window': 'OldTmp'},
    ])
    after = {'Main': 1, 'Overview': 3}
    # Win32 COLORREF for #112233 is r | (g << 8) | (b << 16) = 0x332211; also tests binscripts nested scripts dict.
    after_meta = {
        'Main': {'title': 'Main'},
        'Overview': {
            'title': 'Overview',
            'comment': 'Screen 1',
            'bg_color': 0x332211,
            'width': 1024,
            'height': 600,
            'scripts': {'on_show': '', 'while_showing': '', 'on_hide': '', 'while_showing_ms': 250},
        },
    }
    result = wnd.verify_offline(before, after, after_meta, plan_dict)
    assert result == {
        'verified': True,
        'mismatches': [],
        'expected_titles': ['Main', 'Overview'],
        'actual_titles': ['Main', 'Overview'],
    }


def test_verify_offline_catches_title_and_property_mismatches():
    before = {'Main': 1, 'Alarm': 2}
    plan_dict = wnd.plan_changes(list(before), [
        {'action': 'delete', 'window': 'Alarm'},
        {'action': 'duplicate', 'window': 'Main', 'new_name': 'Copy',
         'properties': {'comment': 'Expected', 'bg_color': '#102030', 'width': 640, 'height': 480, 'while_showing_ms': 1000}},
    ])

    # Missing expected window + unexpected extra window.
    bad_titles = wnd.verify_offline(before, {'Main': 1, 'Alarm': 2, 'Stray': 3}, {}, plan_dict)
    assert bad_titles['verified'] is False
    assert any("Missing expected window: 'Copy'" in m for m in bad_titles['mismatches'])
    assert any("Unexpected window present: 'Alarm'" in m for m in bad_titles['mismatches'])
    assert any("Unexpected window present: 'Stray'" in m for m in bad_titles['mismatches'])

    # Missing metadata entry for a window with property expectations.
    missing_meta = wnd.verify_offline(before, {'Main': 1, 'Copy': 3}, {}, plan_dict)
    assert missing_meta['verified'] is False
    assert any('missing metadata' in m for m in missing_meta['mismatches'])

    # Mismatched title, comment, bg_color, width, height, while_showing_ms (including bool as int).
    bad_meta = wnd.verify_offline(before, {'Main': 1, 'Copy': 3}, {
        'Copy': {
            'title': 'Main',
            'comment': 'Wrong',
            'bg_color': '#102031',
            'width': 800,
            'height': True,
            'while_showing_ms': 500,
        },
    }, plan_dict)
    assert bad_meta['verified'] is False
    assert len(bad_meta['mismatches']) == 6
    for field in ('title', 'comment', 'bg_color', 'width', 'height', 'while_showing_ms'):
        assert any(f"property '{field}'" in m for m in bad_meta['mismatches'])

    # WindowMaker plan rejected by verify_offline.
    wm_plan = wnd.plan_changes(['Main'], [{'action': 'create', 'screen_id': 's0'}], screens('Created'))
    with pytest.raises(ValueError, match='offline'):
        wnd.verify_offline({'Main': 1}, {'Main': 1, 'Created': 2}, {}, wm_plan)


def test_verify_offline_edge_cases_rename_inheritance_and_color_formats():
    # Rename-only without metadata passes if index matches, and catches stale .win header title when metadata is given.
    rename_plan = wnd.plan_changes(['Main'], [{'action': 'rename', 'window': 'Main', 'new_name': 'Home'}])
    assert wnd.verify_offline({'Main': 1}, {'Home': 1}, {}, rename_plan)['verified'] is True
    stale_title = wnd.verify_offline({'Main': 1}, {'Home': 1}, {'Home': {'title': 'Main'}}, rename_plan)
    assert stale_title['verified'] is False
    assert any("property 'title'" in m for m in stale_title['mismatches'])

    # update_properties -> duplicate inherits updated properties onto the duplicated window;
    # also supports 'background' key alias and (r, g, b) tuple color representation.
    chained = wnd.plan_changes(['Main'], [
        {'action': 'update_properties', 'window': 'Main', 'properties': {'bg_color': '#123456', 'width': 900}},
        {'action': 'duplicate', 'window': 'Main', 'new_name': 'Copy', 'properties': {'height': 500}},
    ])
    ok = wnd.verify_offline(
        {'Main': 1},
        {'Main': 1, 'Copy': 2},
        {
            'Main': {'title': 'Main', 'background': (0x12, 0x34, 0x56), 'width': 900},
            'Copy': {'title': 'Copy', 'bg_color': '#123456', 'width': 900, 'height': 500},
        },
        chained,
    )
    assert ok['verified'] is True and ok['mismatches'] == []

    # Catching inherited property mismatch on the duplicated window.
    bad = wnd.verify_offline(
        {'Main': 1},
        {'Main': 1, 'Copy': 2},
        {
            'Main': {'title': 'Main', 'bg_color': '#123456', 'width': 900},
            'Copy': {'title': 'Copy', 'bg_color': '#123456', 'width': 800, 'height': 500},
        },
        chained,
    )
    assert bad['verified'] is False
    assert any("Window 'Copy' property 'width'" in m for m in bad['mismatches'])


# ----------------------------------------------------------------------------- CP1252 offline names & offline create/replace


def test_check_window_name_ascii_default_vs_offline_cp1252():
    # Default offline=False stays strictly printable ASCII for WindowMaker command files.
    assert wnd.check_window_name('Main_01') == 'Main_01'
    with pytest.raises(ValueError, match='printable ASCII'):
        wnd.check_window_name('Navegación')
    with pytest.raises(ValueError, match='printable ASCII'):
        wnd.check_window_name('Main "1"')

    # offline=True accepts Spanish/European CP1252 accented titles.
    for valid in ('Navegación', 'Clasificación', 'Año 2026', 'Área 1', 'Configuración', '€100 – Panel'):
        assert wnd.check_window_name(valid, offline=True) == valid

    # offline=True still blocks empty, edge/only whitespace, >32 chars, control chars,
    # quotes, path separators, wildcards, non-cp1252, and non-strings.
    for invalid in (
        '',
        '   ',
        ' Navegación',
        'Navegación ',
        'á' * 33,
        'Line\nBreak',
        'Null\x00Byte',
        'Tab\tChar',
        'Del\x7fChar',
        'C1\x80Char',
        'C1\x9fChar',
        'Quote"Name',
        'Path/Sep',
        'Path\\Sep',
        'Wild*Card',
        'Wild?Card',
        'Emoji 😀',
        'Math ≥ 1',
        123,
    ):
        with pytest.raises(ValueError):
            wnd.check_window_name(invalid, offline=True)  # type: ignore[arg-type]


def test_plan_changes_offline_spanish_cp1252_titles_and_verify():
    before = {'Navegación': 1, 'Clasificación': 2, 'Área 1': 3}
    plan_dict = wnd.plan_changes(list(before), [
        {'action': 'rename', 'window': 'navegación', 'new_name': 'Configuración'},
        {'action': 'duplicate', 'window': 'Configuración', 'new_name': 'Año 2026',
         'properties': {'width': 1280, 'height': 720, 'comment': 'Diseño español'}},
        {'action': 'update_properties', 'window': 'clasificación',
         'properties': {'bg_color': '#102030', 'comment': 'Actualizado'}},
        {'action': 'delete', 'window': 'Área 1'},
    ])
    assert plan_dict['execution_mode'] == 'offline'
    assert plan_dict['commands'] == []
    assert plan_dict['expected'] == ['Año 2026', 'Clasificación', 'Configuración']
    assert wnd.is_offline_plan(plan_dict) is True

    verified = wnd.verify_offline(
        before,
        {'Configuración': 1, 'Clasificación': 2, 'Año 2026': 4},
        {
            'Configuración': {'title': 'Configuración'},
            'Año 2026': {'title': 'Año 2026', 'width': 1280, 'height': 720, 'comment': 'Diseño español'},
            'Clasificación': {'title': 'Clasificación', 'bg_color': '#102030', 'comment': 'Actualizado'},
        },
        plan_dict,
    )
    assert verified == {
        'verified': True,
        'mismatches': [],
        'expected_titles': ['Año 2026', 'Clasificación', 'Configuración'],
        'actual_titles': ['Año 2026', 'Clasificación', 'Configuración'],
    }

    # Pure rename/delete on Spanish titles also runs offline with empty WindowMaker commands.
    pure_rename = wnd.plan_changes(['Navegación'], [
        {'action': 'rename', 'window': 'Navegación', 'new_name': 'Configuración'},
    ])
    assert pure_rename['execution_mode'] == 'offline'
    assert pure_rename['commands'] == []
    assert pure_rename['expected'] == ['Configuración']

    # WindowMaker batches still enforce ASCII-only titles (no accented command-file names).
    available = screens('NewWin')
    with pytest.raises(ValueError, match='printable ASCII'):
        wnd.plan_changes(['Navegación'], [
            {'action': 'create', 'screen_id': 's0'},
            {'action': 'delete', 'window': 'Navegación'},
        ], available)


def test_plan_changes_offline_screens_create_replace_routing():
    s_graphic = Screen(title='Navegación', width=1280, height=768, background='#112233', comment='Panel gráfico')
    s_replace = Screen(title='Configuración', width=800, height=600, background='#445566', comment='Reemplazo')
    s_dynamic = Screen(
        title='DynamicWin',
        objects=[Graphic(id='lbl', kind='text', x=10, y=10, width=100, height=30, text='#', tag='Tag_A')],
    )
    available = {
        's1': (s_graphic, Path('C:/w/s1.xml')),
        's2': (s_replace, Path('C:/w/s2.xml')),
        's_wm': (s_dynamic, Path('C:/w/s_wm.xml')),
    }

    # Pure-graphic create/replace alone routes to offline when screen_ids are in offline_screens.
    solo = wnd.plan_changes(['Main'], [{'action': 'create', 'screen_id': 's1'}], available, offline_screens={'s1'})
    assert solo['execution_mode'] == 'offline'
    assert solo['commands'] == []
    assert solo['expected'] == ['Main', 'Navegación']
    assert wnd.is_offline_plan(solo) is True
    assert solo['changes'] == [{
        'action': 'create',
        'screen_id': 's1',
        'title': 'Navegación',
        'properties': {'width': 1280, 'height': 768, 'bg_color': '#112233', 'comment': 'Panel gráfico'},
    }]

    # Legacy 3-tuple plan() also forwards offline_screens.
    cmds, final, review = wnd.plan(['Main'], [{'action': 'create', 'screen_id': 's1'}], available, offline_screens=frozenset({'s1'}))
    assert cmds == []
    assert final == ['Main', 'Navegación']
    assert review[0]['result_title'] == 'Navegación'

    # Mixing offline-buildable create/replace with rename, duplicate, update_properties, delete succeeds offline.
    mixed_offline = wnd.plan_changes(
        ['Main', 'Old', 'Trash'],
        [
            {'action': 'create', 'screen_id': 's1'},
            {'action': 'replace', 'window': 'Old', 'screen_id': 's2'},
            {'action': 'duplicate', 'window': 'Navegación', 'new_name': 'Año 2026'},
            {'action': 'rename', 'window': 'Main', 'new_name': 'Área 1'},
            {'action': 'update_properties', 'window': 'Configuración', 'properties': {'width': 1024}},
            {'action': 'delete', 'window': 'Trash'},
        ],
        available,
        offline_screens={'s1', 's2'},
    )
    assert mixed_offline['execution_mode'] == 'offline'
    assert mixed_offline['commands'] == []
    assert mixed_offline['expected'] == ['Año 2026', 'Configuración', 'Navegación', 'Área 1']
    assert wnd.is_offline_plan(mixed_offline) is True
    assert wnd.is_offline_plan(mixed_offline['changes'], offline_screens={'s1', 's2'}) is True

    # Chained verify_offline verifies create + replace + duplicate (inherits created props!) + rename + update_properties + delete.
    chained_verify = wnd.verify_offline(
        {'Main': 1, 'Old': 2, 'Trash': 3},
        {'Área 1': 1, 'Configuración': 2, 'Navegación': 4, 'Año 2026': 5},
        {
            'Área 1': {'title': 'Área 1'},
            'Navegación': {'title': 'Navegación', 'width': 1280, 'height': 768, 'bg_color': '#112233', 'comment': 'Panel gráfico'},
            'Año 2026': {'title': 'Año 2026', 'width': 1280, 'height': 768, 'bg_color': '#112233', 'comment': 'Panel gráfico'},
            'Configuración': {'title': 'Configuración', 'width': 1024, 'height': 600, 'bg_color': '#445566', 'comment': 'Reemplazo'},
        },
        mixed_offline,
    )
    assert chained_verify['verified'] is True and chained_verify['mismatches'] == []

    # Non-offline screen still routes to 'windowmaker'.
    wm_only = wnd.plan_changes(['Main'], [{'action': 'create', 'screen_id': 's_wm'}], available, offline_screens={'s1'})
    assert wm_only['execution_mode'] == 'windowmaker'
    assert '.WINDOWCREATE' in wm_only['commands']
    assert wnd.is_offline_plan(wm_only) is False

    # Batch with BOTH an offline screen and a non-offline screen stays 'windowmaker' (and enforces ASCII).
    s_ascii_graphic = Screen(title='StaticAscii')
    available_ascii = {**available, 's_ascii': (s_ascii_graphic, Path('C:/w/s_ascii.xml'))}
    mixed_screens = wnd.plan_changes(
        ['Main'],
        [{'action': 'create', 'screen_id': 's_ascii'}, {'action': 'create', 'screen_id': 's_wm'}],
        available_ascii,
        offline_screens={'s_ascii'},
    )
    assert mixed_screens['execution_mode'] == 'windowmaker'
    assert wnd.is_offline_plan(mixed_screens) is False

    # Mixing a non-offline create with duplicate is still rejected.
    with pytest.raises(ValueError, match='Cannot mix WindowMaker'):
        wnd.plan_changes(
            ['Main'],
            [
                {'action': 'create', 'screen_id': 's_wm'},
                {'action': 'duplicate', 'window': 'Main', 'new_name': 'Copy'},
            ],
            available,
            offline_screens={'s1'},
        )


def test_verify_offline_create_and_replace_passes_and_catches_mismatches():
    s_new = Screen(title='Navegación', width=1280, height=768, background='#112233', comment='Nueva pantalla')
    s_rep = Screen(title='Main', width=800, height=600, background='#445566', comment='Reemplazada')
    available = {
        's_new': (s_new, Path('C:/w/s_new.xml')),
        's_rep': (s_rep, Path('C:/w/s_rep.xml')),
    }
    before = {'Main': 1, 'Old': 2}
    plan_dict = wnd.plan_changes(
        list(before),
        [
            {'action': 'create', 'screen_id': 's_new'},
            {'action': 'replace', 'window': 'Main', 'screen_id': 's_rep'},
            {'action': 'delete', 'window': 'Old'},
        ],
        available,
        offline_screens={'s_new', 's_rep'},
    )
    after_index = {'Main': 1, 'Navegación': 3}
    # Verify both bg_color hex and background COLORREF / tuple forms match.
    after_meta = {
        'Navegación': {
            'title': 'Navegación',
            'width': 1280,
            'height': 768,
            'bg_color': 0x332211,  # Win32 COLORREF for #112233
            'comment': 'Nueva pantalla',
        },
        'Main': {
            'title': 'Main',
            'width': 800,
            'height': 600,
            'background': '#445566',
            'comment': 'Reemplazada',
        },
    }

    # Passes without screens (reads expected properties from normalized plan changes).
    res_no_screens = wnd.verify_offline(before, after_index, after_meta, plan_dict)
    assert res_no_screens == {
        'verified': True,
        'mismatches': [],
        'expected_titles': ['Main', 'Navegación'],
        'actual_titles': ['Main', 'Navegación'],
    }

    # Passes with screens=(Screen, Path), bare Screen, and dict forms.
    assert wnd.verify_offline(before, after_index, after_meta, plan_dict, screens=available)['verified'] is True
    bare_screens = {'s_new': s_new, 's_rep': s_rep}
    minimal_plan = {
        'execution_mode': 'offline',
        'changes': [
            {'action': 'create', 'screen_id': 's_new'},
            {'action': 'replace', 'window': 'Main', 'screen_id': 's_rep'},
            {'action': 'delete', 'window': 'Old'},
        ],
    }
    assert wnd.verify_offline(before, after_index, after_meta, minimal_plan, screens=bare_screens)['verified'] is True

    # Catches missing created window.
    missing_win = wnd.verify_offline(before, {'Main': 1}, {'Main': after_meta['Main']}, plan_dict)
    assert missing_win['verified'] is False
    assert any("Missing expected window: 'Navegación'" in m for m in missing_win['mismatches'])

    # Catches missing metadata for created/replaced window.
    missing_meta = wnd.verify_offline(before, after_index, {'Main': after_meta['Main']}, plan_dict)
    assert missing_meta['verified'] is False
    assert any("Window 'Navegación': missing metadata" in m for m in missing_meta['mismatches'])

    # Catches width, height, bg_color, comment, and title mismatches on create & replace.
    bad_meta = {
        'Navegación': {
            'title': 'Navegación',
            'width': 1024,          # mismatch (expected 1280)
            'height': 700,          # mismatch (expected 768)
            'bg_color': '#000000',  # mismatch (expected #112233)
            'comment': 'Otro',      # mismatch
        },
        'Main': {
            'title': 'WrongTitle',  # mismatch
            'width': 800,
            'height': 601,          # mismatch (expected 600)
            'background': '#445566',
            'comment': 'Reemplazada',
        },
    }
    mismatch_res = wnd.verify_offline(before, after_index, bad_meta, plan_dict, screens=available)
    assert mismatch_res['verified'] is False
    assert any("Window 'Navegación' property 'width'" in m for m in mismatch_res['mismatches'])
    assert any("Window 'Navegación' property 'height'" in m for m in mismatch_res['mismatches'])
    assert any("Window 'Navegación' property 'bg_color'" in m for m in mismatch_res['mismatches'])
    assert any("Window 'Navegación' property 'comment'" in m for m in mismatch_res['mismatches'])
    assert any("Window 'Main' property 'title'" in m for m in mismatch_res['mismatches'])
    assert any("Window 'Main' property 'height'" in m for m in mismatch_res['mismatches'])

    # Replace changing window title (Old -> Configuración) drops old title and verifies new title.
    s_renamed = Screen(title='Configuración', width=640, height=480, background='#ABCDEF', comment='Cambiado')
    rename_rep_plan = wnd.plan_changes(
        ['Old'],
        [{'action': 'replace', 'window': 'Old', 'screen_id': 'sr'}],
        {'sr': (s_renamed, Path('C:/w/sr.xml'))},
        offline_screens={'sr'},
    )
    ok_rep = wnd.verify_offline(
        {'Old': 1},
        {'Configuración': 1},
        {'Configuración': {'title': 'Configuración', 'width': 640, 'height': 480, 'bg_color': '#ABCDEF', 'comment': 'Cambiado'}},
        rename_rep_plan,
    )
    assert ok_rep['verified'] is True

    # WindowMaker plan is still rejected even when screens is supplied.
    wm_plan = wnd.plan_changes(['Main'], [{'action': 'create', 'screen_id': 's_new'}], {'s_new': (Screen(title='AsciiWin'), Path('C:/w/s.xml'))})
    with pytest.raises(ValueError, match='offline'):
        wnd.verify_offline({'Main': 1}, {'Main': 1, 'AsciiWin': 2}, {}, wm_plan, screens={'s_new': Screen(title='AsciiWin')})
