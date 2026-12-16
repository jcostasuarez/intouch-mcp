"""End-to-end Wave 2 wiring tests for trends, controls, report hydration, Galaxy XML warnings, and capabilities."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import design
from windowsmaker_mcp import engineering as eng_module
from windowsmaker_mcp import objects as objs
from windowsmaker_mcp import server
from windowsmaker_mcp import tlv
from windowsmaker_mcp.workspace import Workspace


def _run(coro):
    return asyncio.run(coro)


def _rec(rid: int, payload: bytes | None = None) -> bytes:
    return tlv.build_record(rid, payload).to_bytes()


def _u32(val: int) -> bytes:
    return struct.pack('<I', val)


def _i32(val: int) -> bytes:
    return struct.pack('<i', val)


def _make_synthetic_rt_trend_win(title: str = 'LiveTrend') -> bytes:
    """Build a minimal valid RealTimeTrend (type 14) .win file with 4 pen slots."""
    header = b''.join([
        _rec(0x0032),
        _rec(0x003C, _i32(2160)),
        _rec(0x0011),
        _rec(0x003D, _i32(1920)),
        _rec(0x003E, _i32(1080)),
        _rec(0x0013, title.encode('cp1252') + b'\x00'),
        _rec(0x0021, _i32(1024)),
        _rec(0x0022, _i32(768)),
        _rec(0x0017, _u32(0x00C0C0C0)),
        _rec(0x0034),
        _rec(0x00FA, _i32(0)),
    ])
    pen_slots = b''.join([
        _rec(0x0098, _u32(0)) + _rec(0x005C, _u32(2)) + _rec(0x005D, _u32(col))
        for col in (0x0000FF00, 0x00FF0000, 0x000000FF, 0x0000FFFF)
    ])
    rt_obj = b''.join([
        _rec(0x002A),
        _rec(0x003F, b'\x00'),
        _rec(0x002D, _u32(14)),
        _rec(0x0037, struct.pack('<4i', 20, 40, 620, 340)),
        _rec(0x0043, _u32(0x00FFFFFF)),
        _rec(0x0044, _u32(0x00000000)),
        _rec(0x0051, _u32(0x00BABA00)),
        _rec(0x0055, _u32(4)),
        _rec(0x0058, _u32(4)),
        _rec(0x005E, struct.pack('<d', 0.0)),
        _rec(0x005F, struct.pack('<d', 100.0)),
        pen_slots,
        _rec(0x002F),
    ])
    return header + rt_obj + _rec(0x0033) + _rec(0x0000)


# ------------------------------------------------------------------ synthetic unit + wiring tests


def test_objects_classify_and_plan_set_trend_pens_offline(tmp_path: Path, make_intouch_project):
    proj = make_intouch_project('17.3', dest=tmp_path / 'src')
    (proj / 'ww_wdws.ndx').write_text('00001 LiveTrend\r\n', encoding='cp1252')
    (proj / 'win00001.win').write_bytes(_make_synthetic_rt_trend_win('LiveTrend'))

    tag_by_name = {
        'Speed_PV': {'id': 10, 'name': 'Speed_PV', 'type': 'IOReal'},
        'Current_PV': {'id': 11, 'name': 'Current_PV', 'type': 'MemoryReal'},
    }
    change = {
        'window': 'LiveTrend',
        'action': 'set_trend_pens',
        'index': 0,
        'pens': {1: 'Speed_PV / 10', 2: 'Current_PV', 4: ''},
    }

    assert objs.classify_execution_mode(
        [change], has_win_files=True, has_tagname_x=True, tag_by_name=tag_by_name
    ) == 'offline'

    # Unknown tag must fail cleanly rather than falling back to WindowMaker
    bad_change = {'window': 'LiveTrend', 'action': 'set_trend_pens', 'index': 0, 'pens': {1: 'NoSuchTag'}}
    with pytest.raises(ValueError, match='Cannot compile QuickScript offline'):
        objs.classify_execution_mode(
            [bad_change], has_win_files=True, has_tagname_x=True, tag_by_name=tag_by_name
        )

    # Out-of-range pen number fails validation in plan_offline
    bad_pen = {'window': 'LiveTrend', 'action': 'set_trend_pens', 'index': 0, 'pens': {5: 'Speed_PV'}}
    with pytest.raises(ValueError, match='1..4'):
        objs.plan_offline(proj, [bad_pen], tag_by_name=tag_by_name)

    planned = objs.plan_offline(proj, [change], tag_by_name=tag_by_name)
    assert planned['execution_mode'] == 'offline'
    assert planned['uses_tagdb'] is True
    assert planned['review'][0]['action'] == 'set_trend_pens'
    assert planned['review'][0]['property'] == 'trend pens'
    assert planned['review'][0]['after'] == {1: 'Speed_PV / 10', 2: 'Current_PV', 4: None}
    assert planned['review'][0]['bytecode_records'] > 0
    # Canonical string keys in op['pens'] guarantee JSON round-trip digest stability
    assert planned['windows'][0]['ops'][0]['pens'] == {'1': 'Speed_PV / 10', '2': 'Current_PV', '4': None}
    # _offline_object_summary includes updated RealTimeTrend pens
    summary_trend = planned['expected']['LiveTrend']['objects_summary'][0]['trend']
    assert summary_trend['kind'] == 'RealTimeTrend'
    assert [p['expression'] for p in summary_trend['pens']] == ['Speed_PV / 10', 'Current_PV', None, None]


def test_prepare_window_patch_emits_modern_galaxy_warning_for_archestra_symbol(tmp_path: Path, make_intouch_project):
    # Modern/Galaxy 2017 project with RepositoryName
    modern_proj = make_intouch_project(
        '17.3', dest=tmp_path / 'modern', repository='DemoGalaxyC'
    )
    # Classic project without RepositoryName
    classic_proj = make_intouch_project('17.3', dest=tmp_path / 'classic')

    ws = Workspace(tmp_path / 'ws', [modern_proj, classic_proj], wm_exe=None)
    eng = eng_module.Engineering(ws)

    screen = design.Screen(
        title='TrendStage',
        width=1280,
        height=768,
        objects=[
            design.Graphic(
                id='sa_trend',
                kind='archestra_symbol',
                symbol_reference='SA_Trend_MultiPen',
                x=20,
                y=60,
                width=900,
                height=520,
                custom_property_overrides={'Pen1': 'InTouch:Temperature'},
            ),
        ],
    )
    saved = ws.save(screen)

    modern_copy = eng.copy_project(str(modern_proj))['copy_id']
    modern_plan = eng.prepare_window_patch(modern_copy, [{'action': 'create', 'screen_id': saved['screen_id']}])
    assert modern_plan['execution_mode'] == 'windowmaker'
    assert saved['screen_id'] in modern_plan['offline_create_reasons']
    assert any('ArchestrASymbol' in r for r in modern_plan['offline_create_reasons'][saved['screen_id']])
    assert any(
        'Modern/Galaxy app warning' in w
        and 'SA_Trend_MultiPen' in w
        and 'DemoGalaxyC' in w
        and 'copy_object' in w
        for w in modern_plan['warnings']
    )

    classic_copy = eng.copy_project(str(classic_proj))['copy_id']
    classic_plan = eng.prepare_window_patch(classic_copy, [{'action': 'create', 'screen_id': saved['screen_id']}])
    assert classic_plan['execution_mode'] == 'windowmaker'
    assert saved['screen_id'] in classic_plan['offline_create_reasons']
    assert not any('Modern/Galaxy app warning' in w for w in classic_plan['warnings'])


def test_get_capabilities_and_tool_docs_synced_for_all_12_offline_actions(tmp_path: Path):
    ws = Workspace(tmp_path / 'ws', [], wm_exe=None)
    mcp = server.create_server(ws)
    caps = _run(mcp.call_tool('get_capabilities', {})).structured_content

    expected_12 = {
        'delete_object', 'substitute_strings', 'move_resize_object', 'style_object',
        'duplicate_object', 'set_tooltip', 'set_archestra_properties', 'copy_object',
        'set_trend_pens', 'substitute_tags', 'set_link_expression', 'set_action_script',
    }
    assert set(caps['offline_operations']['object_changes']) == expected_12
    assert len(caps['object_editing']) == 12
    assert 'set_trend_pens' in ' '.join(caps['object_editing'])
    assert 'archestra_symbol' in ' '.join(caps['objects'])
    assert set(caps['offline_operations']['project_inventory']) == {
        'galaxy_repository', 'embedded_archestra_symbols', 'available_galaxy_graphics',
        'vendor_client_controls', 'registered_activex',
    }
    assert {'archestra', 'wizard', 'activex', 'control_kind'} <= set(
        caps['offline_operations']['window_report_metadata']
    )

    tools = {t.name: t for t in _run(mcp.list_tools())}
    assert 'set_trend_pens' in tools['prepare_object_changes'].description
    assert 'set_trend_pens' in tools['apply_object_changes'].description
    assert 'archestra_symbol' in tools['create_screen'].description
    assert 'available_galaxy_graphics' in tools['inspect_project'].description
    assert 'Wizard/ActiveX' in tools['read_window_report'].description


def test_wave2_modules_preserve_strict_zero_lazy_imports():
    for mod in (objs, eng_module, server):
        src_path = Path(mod.__file__)
        tree = ast.parse(src_path.read_text(encoding='utf-8'))
        lazy = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level > 0 and node not in tree.body
        ]
        assert lazy == [], f'{src_path.name} has lazy internal imports: {lazy}'
