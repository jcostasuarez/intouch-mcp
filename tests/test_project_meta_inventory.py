"""Synthetic tests for offline project graphics & controls inventory."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import project_meta as pm
from windowsmaker_mcp.workspace import Workspace


def _encode_7bit_uint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _encode_7bit_str(text: str) -> bytes:
    raw = text.encode('utf-8')
    return _encode_7bit_uint(len(raw)) + raw


def _build_mapping_table(
    map_id: str,
    windows: list[tuple[int, list[int]]],
    symbols: list[str],
    *,
    version: int = 1,
) -> bytes:
    out = bytearray()
    out += struct.pack('<I', version)
    out += _encode_7bit_str(map_id)
    out += struct.pack('<I', len(windows))
    for win_num, idxs in windows:
        out += struct.pack('<II', win_num, len(idxs))
        if idxs:
            out += struct.pack(f'<{len(idxs)}I', *idxs)
    out += struct.pack('<I', len(symbols))
    for sym in symbols:
        out += _encode_7bit_str(sym)
    return bytes(out)


def _encode_mfc_string(text: str, *, unicode: bool = False) -> bytes:
    if unicode:
        raw = text.encode('utf-16-le')
        n = len(text)
        prefix = b'\xff\xfe\xff'
        if n < 0xFF:
            return prefix + bytes([n]) + raw
        return prefix + b'\xff' + struct.pack('<H', n) + raw
    raw = text.encode('cp1252')
    n = len(raw)
    if n < 0xFF:
        return bytes([n]) + raw
    return b'\xff' + struct.pack('<H', n) + raw


def _build_mfc_map(pairs: list[tuple[str, str]], *, unicode: bool = False, trailing: bytes = b'') -> bytes:
    out = bytearray(struct.pack('<H', len(pairs)))
    for k, v in pairs:
        out += _encode_mfc_string(k, unicode=unicode)
        out += _encode_mfc_string(v, unicode=unicode)
    out += trailing
    return bytes(out)


# ------------------------------------------------------------------ galaxy_repository


def test_parse_galaxy_repository_absent_and_classic(tmp_path):
    assert pm.parse_galaxy_repository(tmp_path) is None

    (tmp_path / 'INTOUCH.INI').write_text(
        '[InTouch]\r\nAppName0=ClassicApp\r\nWinWidth=1024\r\nWinHeight=768\r\n',
        encoding='cp1252',
    )
    assert pm.parse_galaxy_repository(tmp_path) is None


@pytest.mark.parametrize('encoding', ['cp1252', 'utf-16-le', 'utf-8-sig'])
def test_parse_galaxy_repository_modern_fields(tmp_path, encoding):
    ini = (
        '[InTouch]\r\n'
        'AppMode=2\r\n'
        'RepositoryName=DemoGalaxyC\r\n'
        'IdeManagedApp=3\r\n'
        'SAOConverted=1\r\n'
        'CacheArchestrAGraphics=1\r\n'
        '[Galaxy]\r\n'
        'GalaxyFlag=0\r\n'
    )
    (tmp_path / 'INTOUCH.INI').write_bytes(pm.encode_text_with_encoding(ini, encoding))
    repo = pm.parse_galaxy_repository(tmp_path)
    assert repo == {
        'repository_name': 'DemoGalaxyC',
        'app_mode': 2,
        'ide_managed_app': 3,
        'sao_converted': 1,
        'cache_archestra_graphics': 1,
    }


def test_parse_galaxy_repository_partial_keys_and_empty_values(tmp_path):
    (tmp_path / 'INTOUCH.INI').write_text(
        '[InTouch]\r\nRepositoryName=\r\nAppMode=2\r\nCacheArchestrAGraphics=0\r\n',
        encoding='cp1252',
    )
    assert pm.parse_galaxy_repository(tmp_path) == {
        'repository_name': None,
        'app_mode': 2,
        'ide_managed_app': None,
        'sao_converted': None,
        'cache_archestra_graphics': 0,
    }


# ------------------------------------------------------------------ MappingTable.aaMap


def test_parse_mapping_table_bytes_and_symbols(tmp_path):
    assert pm.parse_mapping_table(tmp_path) is None
    assert pm.parse_mapping_table_symbols(tmp_path) == []

    long_sym = 'Symbol:' + ('LongTrendWidget_' * 10)  # > 127 bytes tests 2-byte 7-bit length
    raw = _build_mapping_table(
        '0123456789AB',
        [(166, [0, 1]), (49, [1, 2])],
        ['Symbol:TankVertFill', 'Symbol:Digital4Digit', long_sym, 'CustomNoPrefix'],
    )
    (tmp_path / pm.MAPPING_TABLE_FILE).write_bytes(raw)

    parsed = pm.parse_mapping_table(tmp_path)
    assert parsed is not None
    assert parsed['version'] == 1
    assert parsed['map_id'] == '0123456789AB'
    assert parsed['windows'] == {166: [0, 1], 49: [1, 2]}
    assert parsed['symbols'] == ['TankVertFill', 'Digital4Digit', long_sym[7:], 'CustomNoPrefix']

    assert pm.parse_mapping_table_symbols(tmp_path) == sorted(
        ['TankVertFill', 'Digital4Digit', long_sym[7:], 'CustomNoPrefix']
    )


def test_parse_mapping_table_rejects_malformed_bytes():
    with pytest.raises(ValueError, match='shorter than 12'):
        pm.parse_mapping_table_bytes(b'\x01\x00\x00\x00')
    valid = _build_mapping_table('ABC', [(1, [0])], ['Symbol:One'])
    with pytest.raises(ValueError, match='trailing bytes'):
        pm.parse_mapping_table_bytes(valid + b'\x00')
    with pytest.raises(ValueError, match='Truncated'):
        pm.parse_mapping_table_bytes(valid[:-3])


# ------------------------------------------------------------------ Web/DisplayFiles/*.aaDisp


def test_scan_available_galaxy_graphics_absent_and_bounded(tmp_path):
    assert pm.scan_available_galaxy_graphics(tmp_path) == {
        'total_count': 0,
        'trend_symbols': [],
        'symbols_sample': [],
        'truncated': False,
    }

    disp = tmp_path / 'Web' / 'DisplayFiles'
    disp.mkdir(parents=True)
    for name in (
        'SA_Trend_SinglePen.aaDisp',
        'SA_Trend_MultiPen.aaDisp',
        'SA_HistorianConnector.AADISP',
        'ValveBasic.aaDisp',
        'ButtonGreen.aaDisp',
        'ignored.txt',
    ):
        (disp / name).write_bytes(b'stub')

    full = pm.scan_available_galaxy_graphics(tmp_path, sample_limit=10)
    assert full['total_count'] == 5
    assert full['trend_symbols'] == ['SA_HistorianConnector', 'SA_Trend_MultiPen', 'SA_Trend_SinglePen']
    assert full['symbols_sample'] == [
        'ButtonGreen',
        'SA_HistorianConnector',
        'SA_Trend_MultiPen',
        'SA_Trend_SinglePen',
        'ValveBasic',
    ]
    assert full['truncated'] is False

    bounded = pm.scan_available_galaxy_graphics(tmp_path, sample_limit=2)
    assert bounded['total_count'] == 5
    assert bounded['symbols_sample'] == ['ButtonGreen', 'SA_HistorianConnector']
    assert bounded['truncated'] is True
    assert bounded['trend_symbols'] == ['SA_HistorianConnector', 'SA_Trend_MultiPen', 'SA_Trend_SinglePen']


# ------------------------------------------------------------------ Vendors/*/*.dll


def test_scan_vendor_client_controls(tmp_path):
    assert pm.scan_vendor_client_controls(tmp_path) == []

    vendors = tmp_path / 'Vendors'
    rt_dir = vendors / 'Invensys_Systems__Inc__RealtimeTrend.dll'
    rt_de = rt_dir / 'de'
    eac_dir = vendors / 'Invensys_Systems__Inc__eac.dll'
    rt_de.mkdir(parents=True)
    eac_dir.mkdir(parents=True)

    (vendors / 'INTOUCH2017.msi').write_bytes(b'msi')
    (vendors / 'root_ignored.dll').write_bytes(b'root')
    (rt_dir / 'RealtimeTrend.dll').write_bytes(b'dll')
    (rt_dir / 'aaHistClientUI.DLL').write_bytes(b'dll')
    (rt_dir / 'ITHistoryFileSvc.exe').write_bytes(b'exe')
    (rt_de / 'RealTimeTrend.resources.dll').write_bytes(b'localized')
    (eac_dir / 'eac.dll').write_bytes(b'dll')

    found = pm.scan_vendor_client_controls(tmp_path)
    assert found == [
        'Vendors/Invensys_Systems__Inc__RealtimeTrend.dll/RealtimeTrend.dll',
        'Vendors/Invensys_Systems__Inc__RealtimeTrend.dll/aaHistClientUI.DLL',
        'Vendors/Invensys_Systems__Inc__eac.dll/eac.dll',
    ]


# ------------------------------------------------------------------ itocx.cfg & itguid.cfg


def test_parse_mfc_string_map_and_registered_activex(tmp_path):
    assert pm.parse_registered_activex(tmp_path) == {
        'controls': [],
        'instances': [],
        'clsids': [],
        'sources': [],
    }

    ocx_raw = _build_mfc_map([('ProgCtrl', '2'), ('AlarmViewerCtrl', '6')])
    # Include stale trailing bytes past count=2, matching real WindowMaker itguid.cfg writes.
    stale_tail = b'mViewerCtrl1&{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'
    guid_raw = _build_mfc_map(
        [
            ('AlarmViewerCtrl1', '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'),
            ('AlarmViewerCtrl3', '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'),
        ],
        trailing=stale_tail,
    )
    (tmp_path / pm.ITOCX_FILE).write_bytes(ocx_raw)
    (tmp_path / pm.ITGUID_FILE).write_bytes(guid_raw)

    reg = pm.parse_registered_activex(tmp_path)
    assert reg == {
        'controls': [
            {'name': 'ProgCtrl', 'next_index': 2},
            {'name': 'AlarmViewerCtrl', 'next_index': 6},
        ],
        'instances': [
            {'name': 'AlarmViewerCtrl1', 'clsid': '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'},
            {'name': 'AlarmViewerCtrl3', 'clsid': '{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'},
        ],
        'clsids': ['{2F19F8AD-75E6-4828-B1C1-2857E4FAF9CE}'],
        'sources': ['itocx.cfg', 'itguid.cfg'],
    }

    # Unicode MFC CString encoding & long >255 ANSI string support
    uni_raw = _build_mfc_map([('TrendCtrl1', '{E08609F1-58CC-11D3-B1CF-00105AA45077}')], unicode=True)
    assert pm.parse_mfc_string_map_bytes(uni_raw) == [
        ('TrendCtrl1', '{E08609F1-58CC-11D3-B1CF-00105AA45077}')
    ]
    long_val = 'X' * 300
    assert pm.parse_mfc_string_map_bytes(_build_mfc_map([('LongKey', long_val)])) == [('LongKey', long_val)]

    with pytest.raises(ValueError, match='shorter than 2'):
        pm.parse_mfc_string_map_bytes(b'\x01')
    with pytest.raises(ValueError, match='Truncated'):
        pm.parse_mfc_string_map_bytes(ocx_raw[:-4])


# ------------------------------------------------------------------ Workspace.inspect integration


def test_workspace_inspect_exposes_inventory_and_handles_corrupt_files(tmp_path):
    project = tmp_path / 'proj'
    project.mkdir()
    (project / 'INTOUCH.INI').write_text(
        '[InTouch]\r\nAppName0=TestPlant\r\nAppMode=2\r\nRepositoryName=Galaxy01\r\n'
        'IdeManagedApp=3\r\nSAOConverted=1\r\nCacheArchestrAGraphics=1\r\n',
        encoding='cp1252',
    )
    (project / 'ww_wdws.ndx').write_text('  1 Main\r\n', encoding='cp1252')
    (project / pm.MAPPING_TABLE_FILE).write_bytes(
        _build_mapping_table('ID1', [(1, [0])], ['Symbol:SA_Trend_MultiPen'])
    )
    disp = project / 'Web' / 'DisplayFiles'
    disp.mkdir(parents=True)
    (disp / 'SA_Trend_MultiPen.aaDisp').write_bytes(b'x')
    vend = project / 'Vendors' / 'Invensys_Systems__Inc__RealtimeTrend.dll'
    vend.mkdir(parents=True)
    (vend / 'RealtimeTrend.dll').write_bytes(b'dll')
    (project / pm.ITOCX_FILE).write_bytes(_build_mfc_map([('AlarmViewerCtrl', '2')]))

    ws = Workspace(tmp_path / 'ws', [project], None)
    info = ws.inspect(str(project))
    assert info['application']['name'] == 'TestPlant'
    assert info['galaxy_repository'] == {
        'repository_name': 'Galaxy01',
        'app_mode': 2,
        'ide_managed_app': 3,
        'sao_converted': 1,
        'cache_archestra_graphics': 1,
    }
    assert info['embedded_archestra_symbols'] == ['SA_Trend_MultiPen']
    assert info['available_galaxy_graphics'] == {
        'total_count': 1,
        'trend_symbols': ['SA_Trend_MultiPen'],
        'symbols_sample': ['SA_Trend_MultiPen'],
        'truncated': False,
    }
    assert info['vendor_client_controls'] == [
        'Vendors/Invensys_Systems__Inc__RealtimeTrend.dll/RealtimeTrend.dll'
    ]
    assert info['registered_activex'] == {
        'controls': [{'name': 'AlarmViewerCtrl', 'next_index': 2}],
        'instances': [],
        'clsids': [],
        'sources': ['itocx.cfg'],
    }
    assert 'inventory_warnings' not in info
    # Must remain cleanly JSON-serializable for MCP responses.
    json.dumps(info)

    # Corrupted binary metadata must degrade gracefully instead of crashing inspect_project.
    (project / pm.MAPPING_TABLE_FILE).write_bytes(b'bad')
    (project / pm.ITGUID_FILE).write_bytes(b'\x05\x00\x10short')
    degraded = ws.inspect(str(project))
    assert degraded['embedded_archestra_symbols'] == []
    assert degraded['registered_activex'] == {
        'controls': [],
        'instances': [],
        'clsids': [],
        'sources': [],
    }
    assert len(degraded['inventory_warnings']) == 2
    json.dumps(degraded)


def test_project_meta_dag_clean_and_zero_lazy_imports():
    src_file = Path(__file__).resolve().parents[1] / 'src' / 'windowsmaker_mcp' / 'project_meta.py'
    tree = ast.parse(src_file.read_text(encoding='utf-8'))

    # Only allowed local package imports: .common and .tlv
    local_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level >= 1:
            if node.module:
                local_imports.add(node.module)
            else:
                for alias in node.names:
                    local_imports.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith('windowsmaker_mcp.'):
                    local_imports.add(alias.name.split('.', 1)[1])
    assert local_imports <= {'common', 'tlv'}, f'Disallowed local imports in project_meta.py: {local_imports}'

    # Zero lazy in-function imports
    lazy = [
        child.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for child in ast.walk(node)
        if isinstance(child, (ast.Import, ast.ImportFrom))
    ]
    assert lazy == [], f'Found lazy imports in project_meta.py at lines {lazy}'
