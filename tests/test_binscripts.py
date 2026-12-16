import struct

import pytest
from windowsmaker_mcp import binscripts


def rec(rid, data=None):
    if data is None:
        return struct.pack('<III', 12, rid, 0)
    if isinstance(data, int):
        data = struct.pack('<i', data)
    elif isinstance(data, str):
        data = data.encode('cp1252') + b'\x00'
    return struct.pack('<IIIII', 20 + len(data), rid, 1, len(data), rid) + data


COMPILED = (rec(0x802C, 4) + rec(0x802B, b'\x06\x89\x00\x08') + rec(0x802D, bytes(38))) * 2


def write(path, *parts):
    path.write_bytes(b''.join(parts) + rec(0))


def test_condition_slots_and_compiled_records_ignored(tmp_path):
    write(tmp_path / '00000104.csc', rec(0xE7), rec(0x3C, 2020), rec(0xE9, 104), rec(0xEA, ''),
          rec(0xEB, 1), rec(0xEC, 'A <> B'), COMPILED,
          rec(0xEB, 1), rec(0xED, 'X = 0;'), COMPILED, rec(0xEB, 0), rec(0xEB, 1), rec(0xEF, 'X = 1;'), COMPILED,
          rec(0xEB, 1), rec(0xF0, 'Y = Y + 1;'), COMPILED, rec(0xF1, 0), rec(0xF2, 250), rec(0xE8))
    (item,) = binscripts.read_all(tmp_path)['condition']
    assert item == {'file': '00000104.csc', 'condition': 'A <> B', 'comment': '', 'on_true': 'X = 1;',
                    'while_true': 'Y = Y + 1;', 'on_false': 'X = 0;', 'while_false': '',
                    'while_true_ms': 250, 'while_false_ms': 0}


def test_quickfunction_arguments_and_application(tmp_path):
    write(tmp_path / '00000101.nmd', rec(0x118), rec(0x11F, 'DemoList'), rec(0x120, 'Action'), rec(0x121, 4),
          rec(0x120, 'N'), rec(0x121, 2), rec(0x122, 0), rec(0x11A, 1), rec(0x11B, 'RETURN 1;'), COMPILED, rec(0x11C))
    write(tmp_path / 'applogic.lgc', rec(0x100), rec(0xEB, 1), rec(0x102, 'Init();'), COMPILED,
          rec(0xEB, 1), rec(0x103, 'Tick();'), rec(0xEB, 0), rec(0x105, 500), rec(0x101))
    data = binscripts.read_all(tmp_path)
    assert data['quickfunction'][0]['arguments'] == [{'name': 'Action', 'type': 'Message'},
                                                     {'name': 'N', 'type': 'Integer'}]
    assert data['application'] == {'on_startup': 'Init();', 'while_running': 'Tick();',
                                   'on_shutdown': '', 'while_running_ms': 500}


def test_window_header_stops_before_object_links(tmp_path):
    (tmp_path / 'ww_wdws.ndx').write_bytes(b'    7 DemoCatalog\r\n')
    write(tmp_path / 'win00007.win', rec(0x32), rec(0x13, 'DemoCatalog'), rec(0x17, b'\xbf\xbf\xff\x00'),
          rec(0x21, 876), rec(0x22, 800), rec(0xFA, 1), rec(0xFB, 1), rec(0x8004, 'CALL Load();'), COMPILED,
          rec(0xFB, 0), rec(0xFB, 0), rec(0x2C), rec(0x117, 1), rec(0x8004, 'DemoSelected'), rec(0x2A))
    header = binscripts.window_header(tmp_path / 'win00007.win')
    assert header['background'] == '#BFBFFF' and header['width'] == 876
    assert (header['on_show'], header['while_showing'], header['on_hide']) == ('CALL Load();', '', '')
    assert binscripts.search(tmp_path, 'window')['scripts'][0]['window'] == 'DemoCatalog'


def test_malformed_file_is_reported_not_guessed(tmp_path):
    (tmp_path / '00000001.csc').write_bytes(struct.pack('<III', 500, 0xE7, 0))
    data = binscripts.read_all(tmp_path)
    assert data['condition'] == [] and data['errors'][0]['file'] == '00000001.csc'


def test_search_filters_and_paginates(tmp_path):
    for n in range(3):
        write(tmp_path / f'0000000{n}.dch', rec(0xF3), rec(0x116, f'Tag{n}'), rec(0xF5, 1), rec(0xF6, f'X = {n};'))
    result = binscripts.search(tmp_path, 'data_change', 'tag1')
    assert result['total'] == 1 and result['scripts'][0]['tag'] == 'Tag1'
    page = binscripts.search(tmp_path, limit=2)
    assert page['next_offset'] == 2 and page['counts']['data_change'] == 3
    with pytest.raises(ValueError):
        binscripts.search(tmp_path, 'bogus')


def test_key_and_activex_scripts(tmp_path):
    write(tmp_path / '00000001.ksc', rec(0x108), rec(0x10A, 112), rec(0x10B, 1), rec(0x10C, 0),
          rec(0x10D, 'Show "Help";'), COMPILED, rec(0x10E, 'Tick = Tick + 1;'),
          rec(0x10F, 'Done = 1;'), rec(0x110, 200))
    write(tmp_path / '00000001.oes', rec(0x127), rec(0x129, 'TrendCtrl1'), rec(0x12F, 3),
          rec(0x12D, 'CALL OnClick();'), COMPILED)

    data = binscripts.read_all(tmp_path)
    assert data['errors'] == []
    assert data['key'] == [{
        'file': '00000001.ksc',
        'key_code': 112,
        'modifier_records': [1, 0],
        'on_key_down': 'Show "Help";',
        'while_down': 'Tick = Tick + 1;',
        'on_key_up': 'Done = 1;',
        'while_down_ms': 200,
    }]
    assert data['activex_event'] == [{
        'file': '00000001.oes',
        'control': 'TrendCtrl1',
        'event_index': 3,
        'script': 'CALL OnClick();',
    }]
    assert binscripts.search(tmp_path, 'key', 'Help')['total'] == 1
    assert binscripts.search(tmp_path, 'activex_event', 'TrendCtrl1')['total'] == 1


def test_corrupt_applogic_is_reported_not_raised(tmp_path):
    write(tmp_path / '00000001.dch', rec(0xF3), rec(0x116, 'PumpRun'), rec(0xF6, 'A = 1;'))
    (tmp_path / 'applogic.lgc').write_bytes(struct.pack('<III', 9999, 0x100, 0))

    data = binscripts.read_all(tmp_path)
    assert data['application'] is None
    assert len(data['data_change']) == 1
    assert any(err['file'] == 'applogic.lgc' for err in data['errors'])
    searched = binscripts.search(tmp_path)
    assert searched['counts']['application'] == 0
    assert any(err['file'] == 'applogic.lgc' for err in searched['errors'])


def test_utf16le_text_records_decoded_without_truncation(tmp_path):
    utf16_script = 'CaféSignal = 1;'.encode('utf-16-le') + b'\x00\x00'
    utf16_tag = b'\xff\xfe' + 'CaféValve_01'.encode('utf-16-le') + b'\x00\x00'
    write(tmp_path / '00000001.dch', rec(0xF3), rec(0x116, utf16_tag), rec(0xF6, utf16_script))

    data = binscripts.read_all(tmp_path)
    assert data['data_change'][0]['tag'] == 'CaféValve_01'
    assert data['data_change'][0]['script'] == 'CaféSignal = 1;'


def test_window_header_multi_slot_while_showing_ms_and_metadata(tmp_path):
    header_parts = [
        rec(0x32),
        rec(0x3C, 2020),
        rec(0x3D, 1920),
        rec(0x3E, 1080),
        rec(0x13, 'Dashboard'),
        rec(0x14, 'Main screen comment'),
        rec(0x17, b'\x10\x20\x30\x00'),
        rec(0x21, 1200),
        rec(0x22, 900),
        rec(0xFA, 1),
        rec(0xFB, 1), rec(0x8004, 'CALL OnOpen();'), COMPILED,
        rec(0xFB, 1), rec(0x8004, 'Tick = Tick + 1;'), COMPILED,
        rec(0xFB, 1), rec(0x8004, 'CALL OnClose();'), COMPILED,
        rec(0xFC, 500),
        # Object section starts at 0x2C with an unparseable/huge fake body that streaming must never read.
        struct.pack('<III', 99_000_000, 0x2C, 1) + b'\xFF' * 64,
    ]
    path = tmp_path / 'win00001.win'
    path.write_bytes(b''.join(header_parts))

    header = binscripts.window_header(path)
    assert header['title'] == 'Dashboard'
    assert header['comment'] == 'Main screen comment'
    assert header['width'] == 1200 and header['height'] == 900
    assert header['background'] == '#102030'
    assert header['on_show'] == 'CALL OnOpen();'
    assert header['while_showing'] == 'Tick = Tick + 1;'
    assert header['on_hide'] == 'CALL OnClose();'
    assert header['while_showing_ms'] == 500

    meta = binscripts.read_win_metadata(path)
    assert meta == {
        'title': 'Dashboard',
        'comment': 'Main screen comment',
        'bg_color': '#102030',
        'width': 1200,
        'height': 900,
        'screen_width': 1920,
        'screen_height': 1080,
        'scripts': {
            'on_show': 'CALL OnOpen();',
            'while_showing': 'Tick = Tick + 1;',
            'on_hide': 'CALL OnClose();',
            'while_showing_ms': 500,
        },
    }


def test_quickfunction_mismatched_argument_lengths_not_truncated(tmp_path):
    # More names than types
    write(tmp_path / '00000001.nmd', rec(0x118), rec(0x11F, 'MoreNames'),
          rec(0x120, 'A'), rec(0x121, 2), rec(0x120, 'B'), rec(0x11B, 'RETURN 0;'))
    # More types than names
    write(tmp_path / '00000002.nmd', rec(0x118), rec(0x11F, 'MoreTypes'),
          rec(0x120, 'X'), rec(0x121, 1), rec(0x121, 3), rec(0x11B, 'RETURN 1;'))

    qfs = {q['name']: q['arguments'] for q in binscripts.read_all(tmp_path)['quickfunction']}
    assert qfs['MoreNames'] == [
        {'name': 'A', 'type': 'Integer'},
        {'name': 'B', 'type': 'unknown'},
    ]
    assert qfs['MoreTypes'] == [
        {'name': 'X', 'type': 'Discrete'},
        {'name': 'arg_1', 'type': 'Real'},
    ]


def test_malformed_inner_records_and_max_file_limit(tmp_path, monkeypatch):
    # total < 20 when count == 1
    with pytest.raises(ValueError):
        list(binscripts.records(struct.pack('<III', 16, 0xEC, 1) + b'\x00' * 4))
    # inner != rid
    with pytest.raises(ValueError):
        list(binscripts.records(struct.pack('<IIIII', 24, 0xEC, 1, 4, 0xFF) + b'abcd'))
    # 20 + length > total
    with pytest.raises(ValueError):
        list(binscripts.records(struct.pack('<IIIII', 24, 0xEC, 1, 100, 0xEC) + b'abcd'))

    monkeypatch.setattr(binscripts, 'MAX_FILE', 16)
    big = tmp_path / '00000001.csc'
    big.write_bytes(b'\x00' * 32)
    with pytest.raises(ValueError, match='too large'):
        binscripts.load(big)
