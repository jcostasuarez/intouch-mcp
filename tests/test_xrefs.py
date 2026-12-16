from __future__ import annotations

import struct

import pytest

from windowsmaker_mcp import tlv, xrefs


def _rec(rid: int, data=None) -> bytes:
    if data is None:
        return struct.pack('<III', 12, rid, 0)
    if isinstance(data, int):
        data = struct.pack('<i', data)
    elif isinstance(data, str):
        data = data.encode('cp1252') + b'\x00'
    return struct.pack('<IIIII', 20 + len(data), rid, 1, len(data), rid) + data


def _write_records(path, *parts: bytes) -> None:
    path.write_bytes(b''.join(parts) + _rec(0))


def _build_win(
    title: str,
    *,
    on_show: str = '',
    while_showing: str = '',
    on_hide: str = '',
    body_records: tuple[bytes, ...] = (),
) -> bytes:
    parts = [
        _rec(0x32),
        _rec(0x3C, 2020),
        _rec(61, 1024),
        _rec(62, 768),
        _rec(0x13, title),
        _rec(0x14, f'Comment for {title}'),
        _rec(0x17, b'\xdc\xe2\xeb\x00'),
        _rec(0x21, 800),
        _rec(0x22, 600),
        _rec(0xFA, 1),
    ]
    for script in (on_show, while_showing, on_hide):
        if script:
            parts.append(_rec(0xFB, 1))
            parts.append(_rec(0x8004, script))
        else:
            parts.append(_rec(0xFB, 0))
    parts.append(_rec(0x2C))
    parts.extend(body_records)
    parts.append(_rec(0x2A))
    parts.append(_rec(0))
    return b''.join(parts)


def test_detects_references_across_all_script_kinds(tmp_path, no_windowmaker):
    (tmp_path / 'ww_wdws.ndx').write_bytes(b'   1 Main\r\n   2 TargetWin\r\n')
    (tmp_path / 'win00001.win').write_bytes(
        _build_win(
            'Main',
            on_show='Show "TargetWin";',
            while_showing='IF WindowState("TargetWin") == 0 THEN\r\n  Flag = 1;\r\nENDIF;',
            on_hide='Hide "TargetWin";',
        )
    )
    (tmp_path / 'win00002.win').write_bytes(_build_win('TargetWin'))

    # applogic.lgc (application script)
    _write_records(
        tmp_path / 'applogic.lgc',
        _rec(0x100),
        _rec(0xEB, 1),
        _rec(0x102, 'ShowAt("TargetWin", 10, 20);'),
        _rec(0xEB, 1),
        _rec(0x103, 'LastWin = "TargetWin";'),
        _rec(0xEB, 1),
        _rec(0x104, 'CloseWindow "TargetWin";'),
        _rec(0x105, 500),
        _rec(0x101),
    )

    # *.csc (condition script: condition expression + on_true + while_false)
    _write_records(
        tmp_path / '00000101.csc',
        _rec(0xE7),
        _rec(0xEC, 'WindowState("TargetWin") == 1'),
        _rec(0xEA, 'Condition comment'),
        _rec(0xEF, 'OpenWindow("TargetWin");'),
        _rec(0xEE, 'PrintWindow("TargetWin", 0, 0, 800, 600, 0);'),
        _rec(0xE8),
    )

    # *.dch (data change script)
    _write_records(
        tmp_path / '00000201.dch',
        _rec(0xF3),
        _rec(0x116, 'AlarmTrigger'),
        _rec(0xF6, 'ShowTopLeftAt("TargetWin", 0, 0);'),
    )

    # *.nmd (quickfunction)
    _write_records(
        tmp_path / '00000301.nmd',
        _rec(0x118),
        _rec(0x11F, 'NavHelper'),
        _rec(0x11B, 'Show "TargetWin";\r\nRETURN 1;'),
        _rec(0x11C),
    )

    # *.ksc (key script)
    _write_records(
        tmp_path / '00000401.ksc',
        _rec(0x108),
        _rec(0x10A, 112),
        _rec(0x10D, 'ShowHome("TargetWin");'),
        _rec(0x10F, 'Hide("TargetWin");'),
    )

    # *.oes (ActiveX event script)
    _write_records(
        tmp_path / '00000501.oes',
        _rec(0x127),
        _rec(0x129, 'NavGrid1'),
        _rec(0x12F, 2),
        _rec(0x12D, 'CALL OpenByName("TargetWin");'),
    )

    refs = xrefs.find_window_references(tmp_path, ['TargetWin'])['TargetWin']
    kinds = {r['source_kind'] for r in refs}
    assert kinds == {
        'application',
        'condition',
        'data_change',
        'quickfunction',
        'key',
        'activex_event',
        'window_script',
    }

    # Verify all 3 window script slots are discovered.
    win_slots = {r['source_name'] for r in refs if r['source_kind'] == 'window_script'}
    assert win_slots == {'Main:on_show', 'Main:while_showing', 'Main:on_hide'}

    # Verify navigation vs string_literal classification.
    by_source = {(r['source_kind'], r['source_name']): r for r in refs}
    assert by_source[('application', 'on_startup')]['match_kind'] == 'navigation'
    assert by_source[('application', 'while_running')]['match_kind'] == 'string_literal'
    assert by_source[('application', 'on_shutdown')]['match_kind'] == 'navigation'
    assert by_source[('condition', 'WindowState("TargetWin") == 1:condition')]['match_kind'] == 'navigation'
    assert by_source[('condition', 'WindowState("TargetWin") == 1:on_true')]['match_kind'] == 'navigation'
    assert by_source[('condition', 'WindowState("TargetWin") == 1:while_false')]['match_kind'] == 'navigation'
    assert by_source[('data_change', 'AlarmTrigger')]['match_kind'] == 'navigation'
    assert by_source[('quickfunction', 'NavHelper')]['match_kind'] == 'navigation'
    assert by_source[('key', 'key_112:on_key_down')]['match_kind'] == 'navigation'
    assert by_source[('key', 'key_112:on_key_up')]['match_kind'] == 'navigation'
    assert by_source[('activex_event', 'NavGrid1:2')]['match_kind'] == 'string_literal'

    # Check exact schema on every reference entry.
    expected_keys = {'source_kind', 'source_name', 'file', 'line', 'match_kind', 'snippet'}
    for ref in refs:
        assert set(ref) == expected_keys
        assert isinstance(ref['line'], int) and ref['line'] >= 1
        assert len(ref['snippet']) <= xrefs.MAX_SNIPPET


def test_win_body_tlv_scanning_ignores_own_title_and_compiled_bytecode(tmp_path, no_windowmaker):
    (tmp_path / 'ww_wdws.ndx').write_bytes(b'   1 Main\r\n   2 Detail\r\n   3 A\r\n')

    # Window 1 ("Main"):
    # - header 0x13 has "Main" (MUST be ignored!)
    # - body has compiled bytecode 0x802B/0x802C/0x802D containing literal text 'Show "Detail";' (MUST be ignored!)
    # - body has 0x8004 action script calling Show "Detail"; (MUST be caught!)
    # - body has 0x8004 bare Touch Pushbutton Show Window link 'Detail' (MUST be caught!)
    # - body has nested TLV container holding another 0x8004 'Hide "Main";' (MUST be caught!)
    # - body has 4-byte integer 65 (b'A\x00\x00\x00') (MUST NOT match 1-char window "A"!)
    nested = tlv.build_record(
        0x2D,
        children=[
            tlv.build_record(0x8004, tlv.encode_tlv_text('Hide "Main";')),
            tlv.build_record(0x802B, b'Show "A";\x00'),
        ],
    ).to_bytes()

    (tmp_path / 'win00001.win').write_bytes(
        _build_win(
            'Main',
            body_records=(
                _rec(0x802B, 'Show "Detail";'),
                _rec(0x802C, 'Show "Main";'),
                _rec(0x802D, 'Show "Detail";'),
                _rec(0x117, 65),  # b'A\x00\x00\x00' integer
                _rec(0x8004, 'Show "Detail";'),
                _rec(0x8004, 'Detail'),
                nested,
            ),
        )
    )
    # Window 2 ("Detail") has ONLY its own header 0x13 title and no scripts referencing itself.
    (tmp_path / 'win00002.win').write_bytes(_build_win('Detail'))
    # Window 3 ("A") has an own on_show script referencing itself (DO report self-reference in own script).
    (tmp_path / 'win00003.win').write_bytes(_build_win('A', on_show='Show "A";'))

    found = xrefs.find_window_references(tmp_path, ['Main', 'Detail', 'A'])

    # Detail: only the two real body records in win00001.win (not compiled 0x802B/C/D, not own 0x13).
    detail_refs = found['Detail']
    assert len(detail_refs) == 2
    assert all(r['file'] == 'win00001.win' and r['source_kind'] == 'window_object' for r in detail_refs)
    assert {r['match_kind'] for r in detail_refs} == {'navigation', 'window_link'}

    # Main: only the nested body Hide "Main"; in win00001.win (NOT own header 0x13, NOT 0x802C).
    main_refs = found['Main']
    assert len(main_refs) == 1
    assert main_refs[0]['source_kind'] == 'window_object'
    assert main_refs[0]['match_kind'] == 'navigation'
    assert 'Hide "Main"' in main_refs[0]['snippet']

    # A: only its own on_show script (NOT 0x13, NOT integer 65, NOT nested 0x802B).
    a_refs = found['A']
    assert len(a_refs) == 1
    assert a_refs[0]['source_kind'] == 'window_script'
    assert a_refs[0]['source_name'] == 'A:on_show'
    assert a_refs[0]['match_kind'] == 'navigation'


    # Body non-0x8004 printable text TLV records (CP1252 & UTF-16LE) and unindexed .win fallback.
    utf16_link = tlv.build_record(0x91, tlv.encode_tlv_text('V\xe1lvula_01', encoding='utf-16-le')).to_bytes()
    cp1252_link = _rec(0x92, 'Show "V\xe1lvula_01";')
    unindexed_dir = tmp_path / 'unindexed'
    unindexed_dir.mkdir()
    (unindexed_dir / 'win00010.win').write_bytes(
        _build_win(
            'V\xe1lvula_01',
            on_show='OpenWindow "V\xe1lvula_01";',
            body_records=(utf16_link, cp1252_link),
        )
    )
    unindexed_refs = xrefs.find_window_references(unindexed_dir, ['V\xe1lvula_01'])['V\xe1lvula_01']
    assert len(unindexed_refs) == 3
    assert {(r['source_kind'], r['match_kind']) for r in unindexed_refs} == {
        ('window_script', 'navigation'),
        ('window_object', 'window_link'),
        ('window_object', 'navigation'),
    }


@pytest.mark.parametrize(
    'encoding,bom',
    [
        ('cp1252', b''),
        ('utf-16-le', b'\xff\xfe'),
        ('utf-16-be', b'\xfe\xff'),
        ('utf-8', b'\xef\xbb\xbf'),
    ],
)
def test_intouch_ini_startup_windows_encodings(tmp_path, no_windowmaker, encoding, bom):
    ini_text = (
        '[OtherSection]\r\n'
        'StartUpWindows=IgnoredWin\r\n'
        '[InTouch]\r\n'
        '; StartUpWindows=CommentedWin\r\n'
        'AppName0=Planta\r\n'
        'StartUpWindows=Men\xfa, V\xe1lvula_01\r\n'
        'HomeWindows="Header"; Configuraci\xf3n\r\n'
    )
    (tmp_path / 'INTOUCH.INI').write_bytes(bom + ini_text.encode(encoding))

    found = xrefs.find_window_references(
        tmp_path,
        ['Men\xfa', 'V\xe1lvula_01', 'Header', 'Configuraci\xf3n', 'IgnoredWin', 'CommentedWin'],
    )

    assert len(found['Men\xfa']) == 1
    assert found['Men\xfa'][0]['source_kind'] == 'intouch_ini'
    assert found['Men\xfa'][0]['source_name'] == 'StartUpWindows'
    assert found['Men\xfa'][0]['match_kind'] == 'startup_window'
    assert found['Men\xfa'][0]['line'] == 6

    assert len(found['V\xe1lvula_01']) == 1
    assert found['V\xe1lvula_01'][0]['line'] == 6

    assert len(found['Header']) == 1
    assert found['Header'][0]['source_name'] == 'HomeWindows'
    assert found['Header'][0]['line'] == 7

    assert len(found['Configuraci\xf3n']) == 1
    assert found['Configuraci\xf3n'][0]['source_name'] == 'HomeWindows'
    assert found['Configuraci\xf3n'][0]['line'] == 7

    assert found['IgnoredWin'] == []
    assert found['CommentedWin'] == []


def test_block_comments_excluded_and_case_insensitive_accented_matching(tmp_path, no_windowmaker):
    script = (
        '{ Show "Ignored"; }\r\n'
        '{ Multi-line comment\r\n'
        '  Show "Ignored";\r\n'
        '  Hide "CONFIGURACI\xd3N";\r\n'
        '}\r\n'
        'Msg = "{ not a comment }";\r\n'
        'show "configuraci\xf3n"; { Hide "Ignored"; }\r\n'
        'TagVal = "CONFIGURACI\xd3N";\r\n'
        'MyShow "Configuraci\xf3n";\r\n'
        'Show "Configuraci\xf3n_Extra";\r\n'
    )
    _write_records(
        tmp_path / '00000101.dch',
        _rec(0xF3),
        _rec(0x116, 'NavTag'),
        _rec(0xF6, script),
    )

    found = xrefs.find_window_references(tmp_path, ['Ignored', 'Configuraci\xf3n'])
    assert found['Ignored'] == []

    refs = found['Configuraci\xf3n']
    assert len(refs) == 3
    assert [(r['line'], r['match_kind']) for r in refs] == [
        (7, 'navigation'),
        (8, 'string_literal'),
        (9, 'string_literal'),
    ]


def test_org_heir_xml_matching_and_xxe_guard(tmp_path, no_windowmaker):
    (tmp_path / 'OrgHeir.xml').write_text(
        '<Application>'
        '<Windows>'
        '<Folder Name="Planta">'
        '<Window Name="Main" Number="1"/>'
        '<Window>Detail</Window>'
        '</Folder>'
        '</Windows>'
        '<Script Name="Main" Type="Application"/>'
        '</Application>',
        encoding='utf-8',
    )

    found = xrefs.find_window_references(tmp_path, ['Main', 'Detail', 'Unused'])
    assert len(found['Main']) == 1
    assert found['Main'][0]['source_kind'] == 'org_heir'
    assert found['Main'][0]['file'] == 'OrgHeir.xml'
    assert found['Main'][0]['line'] is None
    assert found['Main'][0]['match_kind'] == 'hierarchy'

    assert len(found['Detail']) == 1
    assert found['Detail'][0]['source_kind'] == 'org_heir'
    assert found['Detail'][0]['match_kind'] == 'hierarchy'
    assert found['Unused'] == []

    # Malformed XML must be handled resiliently without crashing.
    (tmp_path / 'OrgHeir.xml').write_bytes(b'<Application><Broken')
    assert xrefs.find_window_references(tmp_path, ['Main'])['Main'] == []

    # XXE payloads must be rejected across UTF-8 and UTF-16 encodings, just like workspace.py.
    xxe_xml = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Root/>'
    for encoding in ('utf-8', 'utf-16', 'utf-16-le', 'utf-16-be'):
        (tmp_path / 'OrgHeir.xml').write_bytes(xxe_xml.encode(encoding))
        with pytest.raises(ValueError, match='External entities'):
            xrefs.find_window_references(tmp_path, ['Main'])


def test_check_window_impact_warnings_and_clean_zero_references(tmp_path, no_windowmaker):
    (tmp_path / 'ww_wdws.ndx').write_bytes(b'   1 Main\r\n   2 OldPopup\r\n   3 UnusedWin\r\n')
    (tmp_path / 'win00001.win').write_bytes(
        _build_win('Main', on_show='Show "OldPopup";', body_records=(_rec(0x8004, 'Show "OldPopup";'),))
    )
    (tmp_path / 'win00002.win').write_bytes(_build_win('OldPopup'))
    (tmp_path / 'win00003.win').write_bytes(_build_win('UnusedWin'))
    (tmp_path / 'INTOUCH.INI').write_bytes(b'[InTouch]\r\nStartUpWindows=Main\r\n')

    impact = xrefs.check_window_impact(
        tmp_path,
        delete_titles=['OldPopup', 'UnusedWin'],
        rename_map={'Main': 'Overview', 'UnusedWin': 'StillUnused'},
    )
    assert impact['affected_windows'] == 2
    assert impact['total_references'] == 3
    assert len(impact['references']['OldPopup']) == 2
    assert len(impact['references']['Main']) == 1
    assert impact['references']['UnusedWin'] == []
    assert len(impact['warnings']) == 2
    assert any("Deleting window 'OldPopup'" in w and 'win00001.win' in w for w in impact['warnings'])
    assert any("Renaming window 'Main' to 'Overview'" in w and 'INTOUCH.INI' in w for w in impact['warnings'])

    clean = xrefs.check_window_impact(
        tmp_path,
        delete_titles=['UnusedWin'],
        rename_map={'UnusedWin': 'RenamedUnused'},
    )
    assert clean == {
        'references': {'UnusedWin': []},
        'warnings': [],
        'affected_windows': 0,
        'total_references': 0,
    }


def test_snippet_bounding_resilience_and_deterministic_order(tmp_path, no_windowmaker):
    long_prefix = 'X = "' + ('A' * 220) + '"; '
    long_line = long_prefix + 'Show "Target"; ' + ('Y = 1; ' * 40)
    _write_records(
        tmp_path / '00000002.dch',
        _rec(0xF3),
        _rec(0x116, 'TagLong'),
        _rec(0xF6, long_line),
    )
    # Corrupt script & corrupt .win should never crash scanning of valid files.
    (tmp_path / '00000001.csc').write_bytes(struct.pack('<III', 99999, 0xE7, 0))
    (tmp_path / 'win00099.win').write_bytes(b'\xff\xff\xff\xff\x01\x02')

    first = xrefs.find_window_references(tmp_path, ['Target'])
    second = xrefs.find_window_references(tmp_path, ['Target'])
    assert first == second
    assert len(first['Target']) == 1
    snippet = first['Target'][0]['snippet']
    assert len(snippet) <= xrefs.MAX_SNIPPET
    assert 'Show "Target"' in snippet

    # Non-existent project path and empty titles return cleanly.
    assert xrefs.find_window_references(tmp_path / 'does_not_exist', ['Target']) == {'Target': []}
    assert xrefs.find_window_references(tmp_path, []) == {}


@pytest.mark.parametrize('release', ['10.5', '10.6', '17.3'])
def test_make_intouch_project_offline_across_releases(make_intouch_project, no_windowmaker, release):
    project = make_intouch_project(
        release,
        windows=[
            {
                'number': 1,
                'title': 'Main',
                'on_show': 'Show "Detail";\r\n{ Show "Orphan"; }',
                'while_showing': '',
                'on_hide': '',
            },
            {
                'number': 2,
                'title': 'Detail',
                'on_show': 'DetailOpen = 1;',
                'while_showing': '',
                'on_hide': '',
            },
            {
                'number': 3,
                'title': 'Orphan',
                'on_show': '',
                'while_showing': '',
                'on_hide': '',
            },
        ],
    )

    # Append StartUpWindows to INTOUCH.INI
    ini_path = project / 'INTOUCH.INI'
    ini_path.write_bytes(ini_path.read_bytes() + b'StartUpWindows=Main\r\n')

    impact = xrefs.check_window_impact(
        project,
        delete_titles=['Detail', 'Orphan'],
        rename_map={'Main': 'HomeScreen'},
    )
    assert impact['affected_windows'] == 2
    assert impact['total_references'] == 2
    assert impact['references']['Orphan'] == []
    assert impact['references']['Detail'][0]['source_kind'] == 'window_script'
    assert impact['references']['Detail'][0]['match_kind'] == 'navigation'
    assert impact['references']['Main'][0]['source_kind'] == 'intouch_ini'
    assert impact['references']['Main'][0]['match_kind'] == 'startup_window'
    assert len(impact['warnings']) == 2
