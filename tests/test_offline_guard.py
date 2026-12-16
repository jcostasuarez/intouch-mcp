"""Offline guard tests: verify repo config and all offline MCP tools across InTouch 10.5, 10.6 and 17.3."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import windowsmaker_mcp.engineering as engineering_module
import windowsmaker_mcp.native as native
import windowsmaker_mcp.resolution as resolution_module
from windowsmaker_mcp import server
from windowsmaker_mcp.workspace import Workspace
import windowsmaker_mcp.workspace as workspace_module

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASES = ('10.5', '10.6', '17.3')


def _run(coro):
    return asyncio.run(coro)


def _snapshot_tree(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob('*'))
        if p.is_file()
    }


def test_mcp_example_json_is_valid():
    raw = (REPO_ROOT / '.mcp.example.json').read_text(encoding='utf-8')
    data = json.loads(raw)
    cfg = data['mcpServers']['intouch-mcp']
    assert cfg['type'] == 'stdio'
    assert cfg['command'].endswith('intouch-mcp.exe')
    for flag in ('--offline-only', '--workspace', '--project', '--wm-exe'):
        assert flag in cfg['args']


def test_no_windowmaker_guard_blocks_native_calls(no_windowmaker):
    for fn, args in (
        (native.launch, ('wm.exe', '', '.')),
        (native.launch_driver, ('job.json', '.')),
        (native.pin_application, ('C:\\app',)),
        (native.restore_application, ({'pinned': 'C:\\app', 'previous': None, 'restored': False},)),
        (native.read_app_directory, ()),
        (native.write_app_directory, ('C:\\app',)),
        (engineering_module.launch, ('wm.exe', '', '.')),
        (engineering_module.launch_driver, ('job.json', '.')),
        (workspace_module.launch, ('wm.exe', '', '.')),
    ):
        with pytest.raises(AssertionError, match='WindowMaker / native process must not be invoked in offline flow'):
            fn(*args)


def test_synthetic_2017_repository_flag(no_windowmaker, make_intouch_project, monkeypatch):
    monkeypatch.setattr(native, 'intouch_release', lambda executable: '17.3')
    project = make_intouch_project('17.3', repository=True)
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        ws = Workspace(Path(tmp) / 'ws', [project], None)
        info = ws.inspect(str(project))
        assert info['application']['repository'] == 'DemoGalaxyA'
        assert info['application']['ide_managed'] == 3
        assert info['repository_warning'] == workspace_module.REPOSITORY_WARNING
        assert info['project_release']['release'] == '17.3'
        assert info['project_release']['family'] == '2017'
        assert info['project_release']['is_modern_app'] is True
        assert info['project_release']['warnings']


@pytest.mark.parametrize(('release', 'expected_family', 'expected_res'), [
    ('10.5', '2012', [1024, 768]),
    ('10.6', '2012', [1280, 1024]),
    ('17.3', '2017', [1920, 1080]),
])
def test_inspect_project_reports_offline_project_release_without_wm(
    release, expected_family, expected_res, no_windowmaker, make_intouch_project, monkeypatch
):
    """inspect_project detects 10.5/10.6/17.3 release & family purely offline with wm_exe=None."""
    def _forbid_release(*args, **kwargs):
        raise AssertionError('native.intouch_release must not be called by inspect_project')

    def _forbid_popen(*args, **kwargs):
        raise AssertionError('subprocess.Popen must not be called by inspect_project')

    monkeypatch.setattr(native, 'intouch_release', _forbid_release)
    monkeypatch.setattr(subprocess, 'Popen', _forbid_popen)

    project = make_intouch_project(release)
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        ws = Workspace(Path(tmp) / 'ws', [project], None)
        mcp = server.create_server(ws)
        res = _run(mcp.call_tool('inspect_project', {'project_path': str(project)}))
        assert not res.is_error, f'inspect_project failed for {release}: {res.content}'
        inspected = res.structured_content
        meta = inspected['project_release']
        assert meta['release'] == release
        assert meta['family'] == expected_family
        assert meta['resolution'] == expected_res
        assert meta['is_modern_app'] is False
        assert 'vers_res.inf' in meta['sources']
        assert 'app.ver' in meta['sources']
        assert 'INTOUCH.INI' in meta['sources']
        assert '.win' in meta['sources']


def test_native_engineering_tools_reject_wm_exe_none_cleanly(no_windowmaker, make_intouch_project, monkeypatch):
    """When wm_exe=None (offline mode), native-only engineering tools fail with ToolError and create no task dirs."""
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])

    project = make_intouch_project('17.3', include_tagname_x=False)
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        ws_root = Path(tmp) / 'ws'
        ws = Workspace(ws_root, [project], None)
        mcp = server.create_server(ws)
        copy = _run(mcp.call_tool('create_working_copy', {'source_project': str(project)})).structured_content
        copy_id = copy['copy_id']

        # export_tag_dictionary falls back to dbdump.exe when tagname.x is absent
        with pytest.raises(ToolError, match='Configured WindowMaker executable not found'):
            _run(mcp.call_tool('export_tag_dictionary', {'copy_id': copy_id}))

        # apply_script_changes always requires WindowMaker
        script_patch = _run(mcp.call_tool('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [{'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 9;'}],
        })).structured_content
        with pytest.raises(ToolError, match='Configured WindowMaker executable not found'):
            _run(mcp.call_tool('apply_script_changes', {'copy_id': copy_id, 'patch_id': script_patch['patch_id']}))

        tasks_dir = ws_root / 'tasks'
        assert not tasks_dir.exists() or list(tasks_dir.iterdir()) == []


@pytest.mark.parametrize('release', RELEASES)
def test_make_intouch_project_creates_expected_files(release, make_intouch_project):
    project = make_intouch_project(release)
    for expected in (
        'INTOUCH.INI',
        'ww_wdws.ndx',
        'win00001.win',
        'win00002.win',
        'vers_res.inf',
        'app.ver',
        '00000101.csc',
        '00000201.dch',
        '00000301.nmd',
        'applogic.lgc',
    ):
        assert (project / expected).is_file(), f'{expected} missing for {release}'
    assert release in (project / 'vers_res.inf').read_text(encoding='ascii')
    assert release in (project / 'app.ver').read_text(encoding='ascii')


@pytest.mark.parametrize('release', RELEASES)
def test_all_offline_tools_succeed_without_windowmaker(release, no_windowmaker, make_intouch_project, monkeypatch):
    """Prove every offline MCP tool works across 10.5, 10.6 and 17.3 with zero wm.exe / native / win.ini calls."""
    monkeypatch.setattr(native, 'intouch_release', lambda executable: release)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(resolution_module, 'screen_size', lambda: [1024, 768])

    def _forbid_popen(*args, **kwargs):
        raise AssertionError('subprocess.Popen must not be invoked in offline flow')

    monkeypatch.setattr(subprocess, 'Popen', _forbid_popen)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], tmp_root / 'nonexistent_wm.exe')
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        # 1. inspect_project
        inspected = call('inspect_project', {'project_path': str(project)})
        assert [w['title'] for w in inspected['windows']] == ['Main', 'Detail']
        assert inspected['application']['name'] == f'App_{release.replace(".", "_")}'
        assert inspected['scripts']
        assert inspected['project_release']['release'] == release
        assert inspected['project_release']['family'] == ('2017' if release.startswith('17.') else '2012')

        # 2. create_working_copy
        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        assert Path(copy['project_path']).is_dir()
        preflight = call('preflight_window_report', {'copy_id': copy_id})
        assert preflight['scanned_windows'] == 2 and preflight['scan_complete']
        assert not preflight['native_print_risk_windows'] and not preflight['galaxy_queried']

        # 3. list_working_copies
        listed = call('list_working_copies')
        assert [c['copy_id'] for c in listed['copies']] == [copy_id]

        # 4. read_configuration & 5. update_configuration
        cfg_before = call('read_configuration', {'copy_id': copy_id})
        assert cfg_before['settings']['GridInterval'] == '10'
        assert cfg_before['settings']['ViewNoClose'] == '0'

        cfg_updated = call('update_configuration', {'copy_id': copy_id, 'changes': {'GridInterval': 8, 'ViewNoClose': 1}})
        assert cfg_updated['changes']['GridInterval'] == {'before': '10', 'after': '8'}
        assert cfg_updated['changes']['ViewNoClose'] == {'before': '0', 'after': '1'}

        cfg_after = call('read_configuration', {'copy_id': copy_id})
        assert cfg_after['settings']['GridInterval'] == '8'
        assert cfg_after['settings']['ViewNoClose'] == '1'

        # 6. compare_working_copy
        diff = call('compare_working_copy', {'copy_id': copy_id})
        assert not diff['identical']
        assert diff['configuration']['GridInterval'] == {'before': '10', 'after': '8'}
        assert diff['configuration']['ViewNoClose'] == {'before': '0', 'after': '1'}
        assert diff['script_read_errors'] == []

        # 7. read_scripts
        scripts = call('read_scripts', {'project_path': copy['project_path'], 'limit': 50})
        assert scripts['errors'] == []
        assert scripts['counts']['condition'] == 1
        assert scripts['counts']['data_change'] == 1
        assert scripts['counts']['quickfunction'] == 1
        assert scripts['counts']['application'] == 1
        assert scripts['counts']['window'] == 2

        # 8. read_window_resolutions
        resolutions = call('read_window_resolutions', {'copy_id': copy_id})
        assert resolutions['screen'] == [1024, 768]
        assert all('error' not in w for w in resolutions['windows'])
        assert 'Detail' in resolutions['not_at_screen_resolution']

        # 9. create_screen
        created = call('create_screen', {'screen': {
            'title': 'OfflinePanel',
            'objects': [
                {'id': 'hdr', 'kind': 'text', 'x': 20, 'y': 20, 'width': 200, 'height': 30, 'text': 'Status'},
                {'id': 'btn', 'kind': 'button', 'x': 20, 'y': 60, 'width': 120, 'height': 36,
                 'text': 'Open', 'show_window': 'Main'},
            ],
        }})
        screen_id = created['screen_id']
        assert created['objects'] == 2

        # 10. update_objects
        updated = call('update_objects', {
            'screen_id': screen_id,
            'objects': [
                {'id': 'hdr', 'kind': 'text', 'x': 20, 'y': 20, 'width': 240, 'height': 30, 'text': 'Updated Status'},
                {'id': 'lamp', 'kind': 'ellipse', 'x': 280, 'y': 20, 'width': 24, 'height': 24,
                 'fill_when': {'expression': 'TagA == 1'}},
            ],
        })
        assert updated['objects'] == 3

        # 11. repeat_object_grid
        gridded = call('repeat_object_grid', {
            'screen_id': updated['screen_id'],
            'prototype': {'id': 'cell', 'kind': 'text', 'x': 20, 'y': 120, 'width': 80, 'height': 24, 'text': 'Item {n}'},
            'rows': 2,
            'columns': 2,
        })
        assert gridded['objects'] == 7

        # 12. update_window_scripts
        with_scripts = call('update_window_scripts', {
            'screen_id': gridded['screen_id'],
            'on_show': 'TagB = 2;',
            'on_hide': 'TagB = 0;',
            'while_showing': 'Heartbeat = Heartbeat + 1;',
            'frequency_ms': 500,
        })

        # 13. get_screen
        loaded = call('get_screen', {'screen_id': with_scripts['screen_id']})
        assert loaded['title'] == 'OfflinePanel'
        assert len(loaded['objects']) == 7
        assert loaded['on_show'] == 'TagB = 2;'
        assert loaded['while_showing'] == 'Heartbeat = Heartbeat + 1;'
        assert loaded['script_frequency_ms'] == 500

        # 14. prepare_window_changes
        win_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [
                {'action': 'create', 'screen_id': with_scripts['screen_id']},
                {'action': 'rename', 'window': 'Detail', 'new_name': 'DetailNew'},
            ],
        })
        assert win_patch['kind'] == 'windows'
        assert win_patch['expected'] == ['DetailNew', 'Main', 'OfflinePanel']

        # 15. prepare_script_changes
        script_patch = call('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [
                {'kind': 'condition', 'name': 'TagA == 1', 'slot': 'on_true', 'script': 'TagB = 99;'},
                {'kind': 'data_change', 'name': 'TagA', 'script': 'TagLog = TagA + 1;'},
                {'kind': 'quickfunction', 'name': 'CalcScale', 'script': 'RETURN RawVal * 3;'},
                {'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 2;'},
            ],
        })
        assert script_patch['kind'] == 'scripts'
        assert len(script_patch['review']) == 4

        # 16. prepare_resolution_changes
        res_patch = call('prepare_resolution_changes', {'copy_id': copy_id, 'windows': ['Detail']})
        assert res_patch['kind'] == 'resolution'
        assert [r['window'] for r in res_patch['review']] == ['Detail']
        assert res_patch['review'][0]['saved_at'] == [800, 600]
        assert res_patch['review'][0]['converted_to'] == [1024, 768]

        # 17. discard_working_copy
        discarded = call('discard_working_copy', {'copy_id': copy_id})
        assert discarded['copy_id'] == copy_id
        assert discarded['original_project_modified'] is False
        assert call('list_working_copies')['copies'] == []

        # Original source project must remain untouched byte-for-byte
        assert _snapshot_tree(project) == before_source


@pytest.mark.parametrize('release', RELEASES)
def test_offline_window_changes_end_to_end_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """End-to-end prepare_window_changes -> apply_window_changes for delete/rename/duplicate/update_properties
    (and chained batch) runs 100% offline with wm_exe=None across 10.5, 10.6 and 17.3."""
    from windowsmaker_mcp import binscripts

    def _forbid_release(*args, **kwargs):
        raise AssertionError('native release check must not run for offline window ops')

    def _forbid_popen(*args, **kwargs):
        raise AssertionError('subprocess.Popen must not run for offline window ops')

    monkeypatch.setattr(native, 'intouch_release', _forbid_release)
    monkeypatch.setattr(native, 'check_release', _forbid_release)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid_release)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid_popen)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        caps = call('get_capabilities')
        assert caps['wm_exe_present'] is False
        assert {'delete', 'rename', 'duplicate', 'update_properties'} <= set(
            caps['offline_operations']['window_changes']
        )

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        # Seed stale derived caches to prove offline ops clean them up cleanly.
        (app / 'win00001.wvw').write_bytes(b'stale-wvw')
        (app / 'win00002.bmp').write_bytes(b'stale-bmp')
        (app / 'windowcache.inf').write_bytes(b'stale-cache')

        # 1. Single offline duplicate with property overrides
        dup_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{
                'action': 'duplicate',
                'window': 'Main',
                'new_name': 'MainCopy',
                'properties': {
                    'comment': 'Cloned overview',
                    'bg_color': '#112233',
                    'width': 900,
                    'height': 600,
                    'while_showing_ms': 250,
                },
            }],
        })
        assert dup_patch['execution_mode'] == 'offline'
        assert dup_patch['commands'] == []
        assert dup_patch['expected'] == ['Detail', 'Main', 'MainCopy']
        assert dup_patch['warnings'] == []

        dup_task = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': dup_patch['patch_id']})
        assert dup_task['status'] == 'verified'
        assert dup_task['execution_mode'] == 'offline'
        assert dup_task['rolled_back'] is False
        assert dup_task['verification']['verified'] is True

        dup_status = call('get_engineering_status', {'task_id': dup_task['task_id']})
        assert dup_status['status'] == 'verified'
        assert dup_status['execution_mode'] == 'offline'

        # Verify binary header of duplicated window directly
        copy_meta = binscripts.read_win_metadata(app / 'win00003.win')
        assert copy_meta['title'] == 'MainCopy'
        assert copy_meta['comment'] == 'Cloned overview'
        assert copy_meta['bg_color'] == '#112233'
        assert copy_meta['width'] == 900
        assert copy_meta['height'] == 600
        assert copy_meta['scripts']['while_showing_ms'] == 250

        # 2. Chained batch combining duplicate -> update_properties -> rename -> delete
        chain_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [
                {'action': 'duplicate', 'window': 'Detail', 'new_name': 'DetailTmp'},
                {'action': 'update_properties', 'window': 'DetailTmp', 'properties': {
                    'comment': 'Updated temp', 'bg_color': '#445566', 'width': 800, 'height': 500,
                }},
                {'action': 'rename', 'window': 'DetailTmp', 'new_name': 'DetailV2'},
                {'action': 'delete', 'window': 'Detail'},
                {'action': 'update_properties', 'window': 'Main', 'properties': {'comment': 'Main updated'}},
            ],
        })
        assert chain_patch['execution_mode'] == 'offline'
        assert chain_patch['expected'] == ['DetailV2', 'Main', 'MainCopy']

        chain_task = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': chain_patch['patch_id']})
        assert chain_task['status'] == 'verified'
        assert chain_task['execution_mode'] == 'offline'
        assert chain_task['verification']['verified'] is True
        assert len(chain_task['applied']) == 5
        assert not (app / 'win00002.win').exists()
        assert not (app / 'win00002.bmp').exists()
        assert not (app / 'win00001.wvw').exists()
        assert not (app / 'windowcache.inf').exists()

        # Polling get_engineering_status on the completed offline task returns verified without launching anything
        chain_status = call('get_engineering_status', {'task_id': chain_task['task_id']})
        assert chain_status['status'] == 'verified'
        assert chain_status['execution_mode'] == 'offline'
        assert chain_status['verification']['verified'] is True

        # compare_working_copy reflects deleted, added, modified windows and verified history
        diff = call('compare_working_copy', {'copy_id': copy_id})
        assert not diff['identical']
        by_window = {w['window']: w['change'] for w in diff['windows']}
        assert by_window == {
            'Main': 'modified',
            'Detail': 'deleted',
            'MainCopy': 'added',
            'DetailV2': 'added',
        }
        assert diff['other_files'] == []
        assert [h['operation'] for h in diff['history']] == ['window_changes', 'window_changes']
        assert all(h['status'] == 'verified' for h in diff['history'])

        # Original source project remains byte-for-byte untouched
        assert _snapshot_tree(project) == before_source


def test_windowmaker_create_and_replace_reject_wm_exe_none(no_windowmaker, make_intouch_project, monkeypatch):
    """Screens using unverified UserInput links or unsupported QuickScript still route to WindowMaker
    (execution_mode='windowmaker') with offline_create_reasons and reject wm_exe=None cleanly."""
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project('17.3', dest=tmp_root / 'src')
        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed: {res.content}'
            return res.structured_content

        copy_id = call('create_working_copy', {'source_project': str(project)})['copy_id']
        screen_id = call('create_screen', {'screen': {
            'title': 'GeneratedWin',
            'objects': [
                {'id': 'inp', 'kind': 'text', 'x': 10, 'y': 10, 'width': 120, 'height': 24,
                 'text': '0', 'tag': 'TagB', 'value_type': 'analog',
                 'input': {'message': 'Enter count', 'min': 0, 'max': 100}},
            ],
        }})['screen_id']

        for changes in (
            [{'action': 'create', 'screen_id': screen_id}],
            [{'action': 'replace', 'window': 'Detail', 'screen_id': screen_id}],
        ):
            patch = call('prepare_window_changes', {'copy_id': copy_id, 'changes': changes})
            assert patch['execution_mode'] == 'windowmaker'
            assert patch['commands']
            assert screen_id in patch['offline_create_reasons']
            assert patch['warnings']
            with pytest.raises(ToolError, match='Configured WindowMaker executable not found'):
                _run(mcp.call_tool('apply_window_changes', {'copy_id': copy_id, 'patch_id': patch['patch_id']}))

        tasks_dir = tmp_root / 'ws' / 'tasks'
        assert not tasks_dir.exists() or list(tasks_dir.iterdir()) == []


@pytest.mark.parametrize('release', RELEASES)
def test_wave4_all_offline_capabilities_end_to_end_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """End-to-end Wave 4 proof: export_window_report + read_window_report, prepare/apply_resolution_changes,
    offline prepare/apply_object_changes (all 5 lossless actions), and export/read/prepare/test_tag_changes
    ALL succeed with wm_exe=None and no_windowmaker across InTouch 10.5, 10.6, and 17.3."""
    import xml.etree.ElementTree as ET
    from windowsmaker_mcp import winobjects

    def _forbid(*args, **kwargs):
        raise AssertionError('Native / WindowMaker / GetSystemMetrics must not be invoked in Wave 4 offline flow')

    monkeypatch.setattr(native, 'intouch_release', _forbid)
    monkeypatch.setattr(native, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid)
    monkeypatch.setattr(resolution_module, 'screen_size', _forbid)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        # 0. Capabilities advertise all Wave 4 offline operations
        caps = call('get_capabilities')
        assert caps['wm_exe_present'] is False
        assert caps['offline_operations']['window_report'] is True
        assert caps['offline_operations']['resolution_changes'] is True
        assert {
            'delete_object', 'substitute_strings', 'move_resize_object',
            'style_object', 'duplicate_object', 'substitute_tags',
        } <= set(caps['offline_operations']['object_changes'])
        assert caps['offline_operations']['tag_dictionary']

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        # 1. export_window_report + read_window_report (100% offline)
        rep_task = call('export_window_report', {'copy_id': copy_id})
        assert rep_task['status'] == 'verified'
        assert rep_task['execution_mode'] == 'offline'
        assert set(rep_task['windows']) == {'Main', 'Detail'}
        assert set(rep_task['svg_files']) == {'Main', 'Detail'}
        for svg_path in rep_task['svg_files'].values():
            svg_file = Path(svg_path)
            assert svg_file.is_file()
            root = ET.fromstring(svg_file.read_text(encoding='utf-8'))
            assert root.tag.endswith('svg')
        assert Path(rep_task['report_json']).is_file()

        listing = call('read_window_report', {'task_id': rep_task['task_id']})
        assert listing['execution_mode'] == 'offline'
        assert {w['title'] for w in listing['windows']} == {'Main', 'Detail'}
        assert all(Path(w['svg_path']).is_file() for w in listing['windows'])
        assert all(w['png_path'] is None for w in listing['windows'])

        main_detail = call('read_window_report', {'task_id': rep_task['task_id'], 'window': 'Main'})
        assert main_detail['object_count'] == 3
        assert [o['type'] for o in main_detail['objects']] == ['Rectangle', 'Text', 'Button']
        assert main_detail['objects'][1]['properties']['Caption'] == 'Main Heading'
        assert main_detail['objects'][2]['properties']['Caption'] == 'Start Pump'
        assert Path(main_detail['svg_path']).is_file()

        # 2. prepare_object_changes + apply_object_changes (all offline actions!)
        # Wave 6: mixing move_resize_object + set_link_expression with tagname.x succeeds 100% offline!
        mixed_ok_patch = call('prepare_object_changes', {
            'copy_id': copy_id,
            'report_task_id': rep_task['task_id'],
            'changes': [
                {'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 5},
                {'window': 'Main', 'action': 'set_link_expression', 'index': 2, 'link': 'visibility', 'expression': 'TagB == 1'},
            ],
        })
        assert mixed_ok_patch['execution_mode'] == 'offline'
        assert len(mixed_ok_patch['review']) == 2

        # Mixing an offline-only op with an unsupported QuickScript expression still cleanly rejects!
        with pytest.raises(ToolError, match='Cannot compile QuickScript offline'):
            _run(mcp.call_tool('prepare_object_changes', {
                'copy_id': copy_id,
                'report_task_id': rep_task['task_id'],
                'changes': [
                    {'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 5},
                    {'window': 'Main', 'action': 'set_link_expression', 'index': 2, 'link': 'visibility', 'expression': 'UnknownTagXYZ == 1'},
                ],
            }))

        # Seed stale caches for Main so we verify invalidation
        (app / 'win00001.wvw').write_bytes(b'stale-wvw')
        (app / 'windowcache.inf').write_bytes(b'stale-cache')

        obj_patch = call('prepare_object_changes', {
            'copy_id': copy_id,
            'report_task_id': rep_task['task_id'],
            'changes': [
                {'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 15, 'dy': 10, 'width': 250, 'height': 100},
                {'window': 'Main', 'action': 'style_object', 'index': 1, 'font_height': -18, 'font_name': 'Tahoma', 'font_weight': 700},
                {'window': 'Main', 'action': 'style_object', 'index': 0, 'fill_color': '#224466', 'line_color': '#112233', 'line_width': 2},
                {'window': 'Main', 'action': 'substitute_strings', 'strings': {'Start Pump': 'Run Motor'}},
                {'window': 'Main', 'action': 'duplicate_object', 'index': 2, 'dx': 0, 'dy': 60},
                {'window': 'Detail', 'action': 'delete_object', 'index': 0},
                {'window': 'Detail', 'action': 'delete_object', 'bbox': [20, 20, 160, 24]},
            ],
        })
        assert obj_patch['execution_mode'] == 'offline'
        assert len(obj_patch['review']) == 7

        obj_task = call('apply_object_changes', {'copy_id': copy_id, 'patch_id': obj_patch['patch_id']})
        assert obj_task['status'] == 'verified'
        assert obj_task['execution_mode'] == 'offline'
        assert obj_task['rolled_back'] is False
        assert not (app / 'win00001.wvw').exists()
        assert not (app / 'windowcache.inf').exists()

        # Verify persisted binary objects directly via winobjects.parse_win
        main_doc = winobjects.parse_win((app / 'win00001.win').read_bytes())
        assert len(main_doc.objects) == 4  # 3 original + 1 duplicate
        assert main_doc.objects[0].location == {'x': 25, 'y': 20, 'width': 250, 'height': 100}
        assert main_doc.objects[0].brush['color_hex'] == '#224466'
        assert main_doc.objects[0].pen['color_hex'] == '#112233'
        assert main_doc.objects[0].pen['width'] == 2
        assert main_doc.objects[1].font['face_name'] == 'Tahoma'
        assert main_doc.objects[1].font['height'] == -18
        assert main_doc.objects[1].font['weight'] == 700
        assert main_doc.objects[2].caption == 'Run Motor'
        assert main_doc.objects[3].caption == 'Run Motor'
        assert main_doc.objects[3].location == {'x': 20, 'y': 170, 'width': 120, 'height': 36}

        detail_doc = winobjects.parse_win((app / 'win00002.win').read_bytes())
        assert len(detail_doc.objects) == 1  # 2 deleted (index 0 + bbox of index 1)
        assert detail_doc.objects[0].object_type == 'Button'

        # read_window_report works directly on the verified offline object_changes task
        post_obj_report = call('read_window_report', {'task_id': obj_task['task_id'], 'window': 'Main'})
        assert post_obj_report['object_count'] == 4
        assert post_obj_report['objects'][2]['properties']['Caption'] == 'Run Motor'

        # 3. prepare_resolution_changes(target_width=1920, target_height=1080) + apply_resolution_changes (100% offline)
        with pytest.raises(ToolError, match='Specify both target_width and target_height'):
            _run(mcp.call_tool('prepare_resolution_changes', {'copy_id': copy_id, 'target_width': 1920}))

        (app / 'win00002.bmp').write_bytes(b'stale-bmp')
        (app / 'windowcache.inf').write_bytes(b'stale-cache')

        res_patch = call('prepare_resolution_changes', {
            'copy_id': copy_id,
            'target_width': 1920,
            'target_height': 1080,
        })
        assert res_patch['execution_mode'] == 'offline'
        assert res_patch['target'] == [1920, 1080]
        assert 'Detail' in [r['window'] for r in res_patch['review']]

        res_task = call('apply_resolution_changes', {'copy_id': copy_id, 'patch_id': res_patch['patch_id']})
        assert res_task['status'] == 'verified'
        assert res_task['execution_mode'] == 'offline'
        assert res_task['rolled_back'] is False
        assert not (app / 'win00002.bmp').exists()
        assert not (app / 'windowcache.inf').exists()
        assert resolution_module.window_info(app / 'win00002.win')['screen'] == [1920, 1080]
        assert resolution_module.window_info(app / 'win00001.win')['screen'] == [1920, 1080]

        # 4. export_tag_dictionary + read_tag_dictionary + prepare_tag_changes + test_tag_changes (100% offline)
        tag_exp = call('export_tag_dictionary', {'copy_id': copy_id})
        assert tag_exp['status'] == 'verified'
        assert tag_exp['execution_mode'] == 'offline'
        assert tag_exp['source'] == 'tagname.x'
        assert tag_exp['count'] == 4

        tag_page = call('read_tag_dictionary', {'export_task_id': tag_exp['task_id']})
        assert tag_page['total'] == 4
        names = {r['Name'] for r in tag_page['records']}
        assert names == {'TagA', 'TagB', 'RawVal', 'StatusMsg'}

        valid_tag_patch = call('prepare_tag_changes', {
            'export_task_id': tag_exp['task_id'],
            'changes': [
                {'section': 'MemoryInt', 'name': 'TagB', 'fields': {'MaxValue': '250', 'Comment': 'Updated batch'}},
                {'section': 'MemoryInt', 'name': 'NewCounter', 'fields': {'Group': '$System', 'InitialValue': '5', 'MinValue': '0', 'MaxValue': '50'}},
            ],
        })
        valid_test = call('test_tag_changes', {'copy_id': copy_id, 'patch_id': valid_tag_patch['patch_id']})
        assert valid_test['status'] == 'verified'
        assert valid_test['execution_mode'] == 'offline'
        assert valid_test['valid'] is True
        assert valid_test['errors'] == []

        invalid_tag_patch = call('prepare_tag_changes', {
            'export_task_id': tag_exp['task_id'],
            'changes': [
                {'section': 'MemoryInt', 'name': 'TagB', 'fields': {'MinValue': '200', 'MaxValue': '100'}},
            ],
        })
        invalid_test = call('test_tag_changes', {'copy_id': copy_id, 'patch_id': invalid_tag_patch['patch_id']})
        assert invalid_test['status'] == 'failed'
        assert invalid_test['execution_mode'] == 'offline'
        assert invalid_test['valid'] is False
        assert any('MinValue' in e for e in invalid_test['errors'])

        # 5. compare_working_copy & restore_backup work cleanly on offline tasks
        diff = call('compare_working_copy', {'copy_id': copy_id})
        assert not diff['identical']
        assert [h['operation'] for h in diff['history']] == ['object_changes', 'resolution_changes']

        restored = call('restore_backup', {'task_id': res_task['task_id']})
        assert restored['status'] == 'restored'
        assert resolution_module.window_info(app / 'win00002.win')['screen'] == [800, 600]

        # Original source project remains byte-for-byte untouched
        assert _snapshot_tree(project) == before_source


# ------------------------------------------------------------------ Wave 5 end-to-end offline tests


def _build_wave5_tagname_x(*, xdb_signature: bool = False) -> bytes:
    """Build a binary tagname.x with pairs of type-compatible tags for offline substitute_tags tests."""
    import struct

    def _slot(name: str, comment: str, raw_type: int, *, scope: int = 0x00, group_id: int = 1) -> bytearray:
        buf = bytearray(512)
        nb = name.encode('cp1252')[:32]
        buf[0:len(nb)] = nb
        cb = comment.encode('cp1252')[:50]
        buf[33:33 + len(cb)] = cb
        buf[84] = raw_type
        buf[86] = scope
        struct.pack_into('<H', buf, 88, group_id)
        return buf

    slots = [
        _slot('$System', 'Root', 0xD9, scope=0xFF, group_id=0),  # id=1
        _slot('TagA', 'Pump 1 run', 0xD1),                       # id=2 MemoryDisc
        _slot('TagA2', 'Pump 2 run', 0xD1),                      # id=3 MemoryDisc
        _slot('TagB', 'Batch 1 count', 0xD3),                    # id=4 MemoryInt
        _slot('TagB2', 'Batch 2 count', 0xD3),                   # id=5 MemoryInt
        _slot('RawVal', 'Analog 1', 0xD5),                       # id=6 MemoryReal
        _slot('RawVal2', 'Analog 2', 0xD5),                      # id=7 MemoryReal
    ]
    hdr = bytearray(512)
    struct.pack_into('<II', hdr, 0, 0xABCD1234, 8)
    struct.pack_into('<HH', hdr, 0x0C, len(slots), 0)
    if xdb_signature:
        hdr[44:48] = b'XDB_'
    else:
        struct.pack_into('<I', hdr, 44, 1)
    return bytes(hdr) + b''.join(bytes(s) for s in slots)


def _pad8(data: bytes) -> bytes:
    rem = len(data) % 8
    return data + (b'\x00' * ((8 - rem) % 8))


def _bc_pair_expr_tag(tag_id: int) -> bytes:
    """Build valid InTouch paired (0x802C, 0x802B, 0x802D) blocks for single-tag expression ``Tag``."""
    import struct
    from windowsmaker_mcp import tlv

    s1 = _pad8(struct.pack('<BHB', 0x06, tag_id, 0x08))
    s2 = _pad8(struct.pack('<BHHB', 0x06, tag_id, 0, 0x08))
    empty_802d = b'\x00' * 38
    return b''.join([
        tlv.build_record(0x802C, tlv.encode_u32(len(s1))).to_bytes(),
        tlv.build_record(0x802B, s1).to_bytes(),
        tlv.build_record(0x802D, empty_802d).to_bytes(),
        tlv.build_record(0x802C, tlv.encode_u32(len(s2))).to_bytes(),
        tlv.build_record(0x802B, s2).to_bytes(),
        tlv.build_record(0x802D, empty_802d).to_bytes(),
    ])


def _bc_pair_assign(lhs_id: int, rhs_id: int) -> bytes:
    """Build valid InTouch paired (0x802C, 0x802B, 0x802D) blocks for ``LHS = RHS;``."""
    import struct
    from windowsmaker_mcp import tlv

    s1 = _pad8(
        struct.pack('<BH', 0x06, lhs_id)
        + b'\x07 \x00\x05\x07 \x00'
        + struct.pack('<BH', 0x06, rhs_id)
        + b'\x09\x08'
    )
    s2 = _pad8(
        b'\x05'
        + struct.pack('<BBH', 0x06, 1, lhs_id)
        + struct.pack('<BHH', 0x06, rhs_id, 0)
        + b'\x08\x5A'
    )
    empty_802d = b'\x00' * 38
    return b''.join([
        tlv.build_record(0x802C, tlv.encode_u32(len(s1))).to_bytes(),
        tlv.build_record(0x802B, s1).to_bytes(),
        tlv.build_record(0x802D, empty_802d).to_bytes(),
        tlv.build_record(0x802C, tlv.encode_u32(len(s2))).to_bytes(),
        tlv.build_record(0x802B, s2).to_bytes(),
        tlv.build_record(0x802D, empty_802d).to_bytes(),
    ])


def _seed_bytecode_in_project(app: Path, release: str) -> None:
    """Seed authentic tagname.x + compiled 0x802B/0x802C/0x802D bytecode in win00001.win and scripts."""
    import struct
    from windowsmaker_mcp import tlv

    win_version = 2160 if release.startswith('17.') else 2020
    (app / 'tagname.x').write_bytes(_build_wave5_tagname_x(xdb_signature=release.startswith('17.')))

    # Rewrite win00001.win with a compiled visibility link on Button (obj 2: TagA==1, id=2) + direct 0x8009/0x802A
    enc = lambda s: tlv.encode_tlv_text(s, encoding='cp1252', nul_terminated=True)
    logfont = struct.pack('<5i8B', -13, 0, 0, 0, 400, 0, 0, 0, 0, 0, 0, 0, 34) + b'Arial'.ljust(32, b'\x00')
    win_parts = [
        tlv.build_record(0x32).to_bytes(),
        tlv.build_record(0x3C, tlv.encode_i32(win_version)).to_bytes(),
        tlv.build_record(61, tlv.encode_i32(1024)).to_bytes(),
        tlv.build_record(62, tlv.encode_i32(768)).to_bytes(),
        tlv.build_record(0x13, enc('Main')).to_bytes(),
        tlv.build_record(0x14, enc('Main overview')).to_bytes(),
        tlv.build_record(0x17, b'\xdc\xe2\xeb\x00').to_bytes(),
        tlv.build_record(0x1F, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0x20, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0x21, tlv.encode_i32(1024)).to_bytes(),
        tlv.build_record(0x22, tlv.encode_i32(678)).to_bytes(),
        tlv.build_record(0xFA, tlv.encode_i32(0)).to_bytes(),
        # Object 0: Rectangle
        tlv.build_record(0x2A).to_bytes(),
        tlv.build_record(0x2D, tlv.encode_u32(9)).to_bytes(),
        tlv.build_record(0x37, struct.pack('<4i', 10, 10, 210, 90)).to_bytes(),
        tlv.build_record(0x35, struct.pack('<IIII', 0, 1, 1, 0)).to_bytes(),
        tlv.build_record(0x36, struct.pack('<III', 0, 0x00CCCCCC, 0)).to_bytes(),
        tlv.build_record(0x2F).to_bytes(),
        # Object 1: Text with direct tag link 0x8009/0x802A referencing TagB (id=4)
        tlv.build_record(0x2A).to_bytes(),
        tlv.build_record(0x2D, tlv.encode_u32(13)).to_bytes(),
        tlv.build_record(0x37, struct.pack('<4i', 20, 20, 180, 44)).to_bytes(),
        tlv.build_record(0x38, struct.pack('<2i', 20, 20)).to_bytes(),
        tlv.build_record(0x35, struct.pack('<IIII', 0, 1, 1, 0)).to_bytes(),
        tlv.build_record(0x23, logfont).to_bytes(),
        tlv.build_record(0x24, tlv.encode_u32(0)).to_bytes(),
        tlv.build_record(0x25, enc('Value')).to_bytes(),
        tlv.build_record(0x2F).to_bytes(),
        tlv.build_record(0x31).to_bytes(),
        tlv.build_record(0x8001).to_bytes(),
        tlv.build_record(0x8002, tlv.encode_i32(611)).to_bytes(),
        tlv.build_record(0x8009, enc('TagB')).to_bytes(),
        tlv.build_record(0x802A, tlv.encode_u32(4)).to_bytes(),
        tlv.build_record(0x800E).to_bytes(),
        tlv.build_record(0x800F).to_bytes(),
        # Object 2: Button with compiled Visibility link referencing TagA (id=2)
        tlv.build_record(0x2A).to_bytes(),
        tlv.build_record(0x2D, tlv.encode_u32(17)).to_bytes(),
        tlv.build_record(0x37, struct.pack('<4i', 20, 110, 140, 146)).to_bytes(),
        tlv.build_record(0x35, struct.pack('<IIII', 0, 1, 1, 0)).to_bytes(),
        tlv.build_record(0x13C, logfont).to_bytes(),
        tlv.build_record(0x25, enc('Start Pump')).to_bytes(),
        tlv.build_record(0x2F).to_bytes(),
        tlv.build_record(0x31).to_bytes(),
        tlv.build_record(0x8001).to_bytes(),
        tlv.build_record(0x8002, tlv.encode_i32(581)).to_bytes(),
        tlv.build_record(0x8004, enc('TagA')).to_bytes(),
        _bc_pair_expr_tag(2),
        tlv.build_record(0x800E).to_bytes(),
        tlv.build_record(0x800F).to_bytes(),
        tlv.build_record(0x33).to_bytes(),
        tlv.build_record(0).to_bytes(),
    ]
    (app / 'win00001.win').write_bytes(b''.join(win_parts))

    # Rewrite 00000101.csc with compiled bytecode for condition TagA==1 (id=2) & body TagB = TagB; (id=4)
    csc_parts = [
        tlv.build_record(0xE7).to_bytes(),
        tlv.build_record(0x3C, tlv.encode_i32(win_version)).to_bytes(),
        tlv.build_record(0xE9, tlv.encode_i32(101)).to_bytes(),
        tlv.build_record(0xEA, enc('Condition comment')).to_bytes(),
        tlv.build_record(0xEB, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0xEC, enc('TagA')).to_bytes(),
        _bc_pair_expr_tag(2),
        tlv.build_record(0xEB, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0xEB, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0xEB, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0xEF, enc('TagB = TagB;')).to_bytes(),
        _bc_pair_assign(4, 4),
        tlv.build_record(0xEB, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0xF1, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0xF2, tlv.encode_i32(500)).to_bytes(),
        tlv.build_record(0xE8).to_bytes(),
        tlv.build_record(0).to_bytes(),
    ]
    (app / '00000101.csc').write_bytes(b''.join(csc_parts))

    # Rewrite 00000201.dch with trigger TagA (0x00F8=2 + 0x0116='TagA') & compiled body TagB = TagB;
    dch_parts = [
        tlv.build_record(0xF3).to_bytes(),
        tlv.build_record(0x3C, tlv.encode_i32(win_version)).to_bytes(),
        tlv.build_record(0xF4, tlv.encode_i32(201)).to_bytes(),
        tlv.build_record(0xF8, tlv.encode_u32(2)).to_bytes(),
        tlv.build_record(0x116, enc('TagA')).to_bytes(),
        tlv.build_record(0xF5, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0xF6, enc('TagB = TagB;')).to_bytes(),
        _bc_pair_assign(4, 4),
        tlv.build_record(0xF7).to_bytes(),
        tlv.build_record(0).to_bytes(),
    ]
    (app / '00000201.dch').write_bytes(b''.join(dch_parts))

    # Rewrite 00000301.nmd (QuickFunction) with internal ID 0x0119 and compiled body
    nmd_parts = [
        tlv.build_record(0x118).to_bytes(),
        tlv.build_record(0x3C, tlv.encode_i32(win_version)).to_bytes(),
        tlv.build_record(0x119, tlv.encode_i32(301)).to_bytes(),
        tlv.build_record(0x11F, enc('CalcScale')).to_bytes(),
        tlv.build_record(0x11A, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0x11B, enc('RawVal = RawVal;')).to_bytes(),
        _bc_pair_assign(6, 6),
        tlv.build_record(0x11C).to_bytes(),
        tlv.build_record(0).to_bytes(),
    ]
    (app / '00000301.nmd').write_bytes(b''.join(nmd_parts))

    # Rewrite applogic.lgc with compiled body referencing TagB (id=4)
    lgc_parts = [
        tlv.build_record(0x100).to_bytes(),
        tlv.build_record(0xEB, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0x102, enc('TagB = TagB;')).to_bytes(),
        _bc_pair_assign(4, 4),
        tlv.build_record(0xEB, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0xEB, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0x105, tlv.encode_i32(1000)).to_bytes(),
        tlv.build_record(0x101).to_bytes(),
        tlv.build_record(0).to_bytes(),
    ]
    (app / 'applogic.lgc').write_bytes(b''.join(lgc_parts))


@pytest.mark.parametrize('release', RELEASES)
def test_wave5_offline_graphic_create_replace_and_cp1252_titles_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """Wave 5 end-to-end: pure-graphic create_screen -> prepare_window_changes -> apply_window_changes
    (create & replace, including Spanish CP1252 titles Navegación / Clasificación) runs 100% offline
    with wm_exe=None across 10.5, 10.6, and 17.3, while scripted/linked screens route to windowmaker."""
    from windowsmaker_mcp import binscripts, winobjects

    def _forbid(*args, **kwargs):
        raise AssertionError('Native / WindowMaker must not be invoked in Wave 5 offline flow')

    monkeypatch.setattr(native, 'intouch_release', _forbid)
    monkeypatch.setattr(native, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        caps = call('get_capabilities')
        assert caps['offline_operations']['cp1252_window_titles'] is True
        assert caps['offline_operations']['qscript_offline_compiler'] is True
        assert 'create (graphic, linked, scripted)' in caps['offline_operations']['window_changes']
        assert 'replace (graphic, linked, scripted)' in caps['offline_operations']['window_changes']
        assert {'substitute_tags', 'set_link_expression', 'set_action_script'} <= set(
            caps['offline_operations']['object_changes']
        )
        assert set(caps['offline_operations']['script_changes']) == {
            'set_body', 'create', 'update_metadata', 'delete', 'duplicate', 'substitute_tags'
        }

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        # 1. Pure graphic screen with Spanish CP1252 title 'Navegación' -> 100% offline create!
        nav_screen = call('create_screen', {'screen': {
            'title': 'Navegación',
            'comment': 'Menú principal',
            'width': 800,
            'height': 600,
            'background': '#102030',
            'objects': [
                {'id': 'bg', 'kind': 'rectangle', 'x': 10, 'y': 10, 'width': 780, 'height': 60, 'fill': '#17263D'},
                {'id': 'hdr', 'kind': 'text', 'x': 24, 'y': 20, 'width': 300, 'height': 32, 'text': 'Clasificación', 'bold': True},
                {'id': 'btn', 'kind': 'button', 'x': 24, 'y': 90, 'width': 140, 'height': 36, 'text': 'Aceptar'},
            ],
        }})
        create_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{'action': 'create', 'screen_id': nav_screen['screen_id']}],
        })
        assert create_patch['execution_mode'] == 'offline'
        assert create_patch['commands'] == []
        assert create_patch['offline_create_reasons'] == {}
        assert 'Navegación' in create_patch['expected']

        create_task = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': create_patch['patch_id']})
        assert create_task['status'] == 'verified'
        assert create_task['execution_mode'] == 'offline'
        assert create_task['rolled_back'] is False
        assert create_task['verification']['verified'] is True

        created_file = app / create_task['applied'][0]['file']
        meta = binscripts.read_win_metadata(created_file)
        assert meta['title'] == 'Navegación'
        assert meta['comment'] == 'Menú principal'
        assert meta['bg_color'] == '#102030'
        assert (meta['width'], meta['height']) == (800, 600)
        doc = winobjects.parse_win(created_file.read_bytes())
        assert len(doc.objects) == 3

        # 2. Offline replace (same title + different title) + Spanish rename/duplicate/update_properties
        nav_v2 = call('create_screen', {'screen': {
            'title': 'Navegación',
            'comment': 'Versión 2',
            'width': 900,
            'height': 640,
            'background': '#223344',
            'objects': [
                {'id': 'lbl', 'kind': 'text', 'x': 20, 'y': 20, 'width': 200, 'height': 30, 'text': 'Actualizado'},
            ],
        }})
        clasif_screen = call('create_screen', {'screen': {
            'title': 'Clasificación',
            'comment': 'Reemplazo de Detail',
            'width': 640,
            'height': 480,
            'background': '#334455',
            'objects': [
                {'id': 'box', 'kind': 'ellipse', 'x': 10, 'y': 10, 'width': 50, 'height': 50, 'fill': '#00AA00'},
            ],
        }})
        batch_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [
                {'action': 'replace', 'window': 'Navegación', 'screen_id': nav_v2['screen_id']},
                {'action': 'replace', 'window': 'Detail', 'screen_id': clasif_screen['screen_id']},
                {'action': 'duplicate', 'window': 'Clasificación', 'new_name': 'Producción'},
                {'action': 'update_properties', 'window': 'Producción', 'properties': {'comment': 'Copia española'}},
            ],
        })
        assert batch_patch['execution_mode'] == 'offline'
        assert set(batch_patch['expected']) == {'Main', 'Navegación', 'Clasificación', 'Producción'}

        batch_task = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': batch_patch['patch_id']})
        assert batch_task['status'] == 'verified'
        assert batch_task['execution_mode'] == 'offline'
        assert batch_task['verification']['verified'] is True

        # Offline report reads all Spanish-titled newly created/replaced windows cleanly!
        rep = call('export_window_report', {'copy_id': copy_id})
        assert rep['status'] == 'verified'
        assert {'Main', 'Navegación', 'Clasificación', 'Producción'} == set(rep['windows'])

        # 3. Screen using unverified UserInput link still routes cleanly to 'windowmaker' with offline_create_reasons!
        unverified_screen = call('create_screen', {'screen': {
            'title': 'DynamicPanel',
            'objects': [
                {'id': 'inp', 'kind': 'text', 'x': 10, 'y': 10, 'width': 120, 'height': 24,
                 'text': '0', 'tag': 'TagB', 'value_type': 'analog',
                 'input': {'message': 'Enter setpoint', 'min': 0, 'max': 100}},
            ],
        }})
        wm_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{'action': 'create', 'screen_id': unverified_screen['screen_id']}],
        })
        assert wm_patch['execution_mode'] == 'windowmaker'
        assert wm_patch['commands']
        assert unverified_screen['screen_id'] in wm_patch['offline_create_reasons']
        assert any('requires WindowMaker' in w for w in wm_patch['warnings'])
        with pytest.raises(ToolError, match='Configured WindowMaker executable not found'):
            _run(mcp.call_tool('apply_window_changes', {'copy_id': copy_id, 'patch_id': wm_patch['patch_id']}))

        assert _snapshot_tree(project) == before_source


@pytest.mark.parametrize('release', RELEASES)
def test_wave5_offline_substitute_tags_and_script_ops_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """Wave 5 end-to-end: offline substitute_tags (objects & scripts, verifying lockstep text + 0x802B
    bytecode + 0x8009/0x802A + .dch 0x00F8/0x0116) and offline script update_metadata, duplicate, delete
    ALL run 100% offline with wm_exe=None across 10.5, 10.6, and 17.3."""
    from windowsmaker_mcp import binscripts, bytecode, tlv

    def _forbid(*args, **kwargs):
        raise AssertionError('Native / WindowMaker must not be invoked in Wave 5 offline flow')

    monkeypatch.setattr(native, 'intouch_release', _forbid)
    monkeypatch.setattr(native, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        _seed_bytecode_in_project(project, release)
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        # 1. Offline object substitute_tags via prepare_object_changes + apply_object_changes
        rep = call('export_window_report', {'copy_id': copy_id})
        assert rep['status'] == 'verified' and rep['execution_mode'] == 'offline'

        (app / 'win00001.wvw').write_bytes(b'stale-wvw')
        (app / 'windowcache.inf').write_bytes(b'stale-cache')

        obj_patch = call('prepare_object_changes', {
            'copy_id': copy_id,
            'report_task_id': rep['task_id'],
            'changes': [
                {'window': 'Main', 'action': 'substitute_tags', 'index': 2, 'tags': {'TagA': 'TagA2'}},
                {'window': 'Main', 'action': 'substitute_tags', 'tags': {'TagB': 'TagB2'}},
            ],
        })
        assert obj_patch['execution_mode'] == 'offline'
        assert len(obj_patch['review']) == 2
        assert obj_patch['review'][0]['bytecode_replacements'] >= 2

        obj_task = call('apply_object_changes', {'copy_id': copy_id, 'patch_id': obj_patch['patch_id']})
        assert obj_task['status'] == 'verified'
        assert obj_task['execution_mode'] == 'offline'
        assert obj_task['rolled_back'] is False
        assert not (app / 'win00001.wvw').exists()
        assert not (app / 'windowcache.inf').exists()

        # Verify both source text AND binary 0x802B / 0x802A tag IDs updated in lockstep!
        win1_bytes = (app / 'win00001.win').read_bytes()
        win1_recs = list(tlv.parse(win1_bytes, stop_at_sentinel=False, strict=False))
        bc_ids = [
            ref['tag_id']
            for r in win1_recs if r.rid == 0x802B
            for ref in bytecode.inspect_bytecode_tag_refs(0x802B, r.payload)['tag_refs']
        ]
        assert 3 in bc_ids and 2 not in bc_ids  # TagA (2) -> TagA2 (3)
        direct_ids = [tlv.decode_u32(r.payload) for r in win1_recs if r.rid == 0x802A]
        assert direct_ids == [5]  # TagB (4) -> TagB2 (5)

        # 2. Offline script substitute_tags via prepare_script_changes + apply_script_changes
        # Mixed offline + unsupported QuickScript body edit must still be rejected cleanly
        with pytest.raises(ToolError, match='Cannot mix offline script actions'):
            _run(mcp.call_tool('prepare_script_changes', {
                'copy_id': copy_id,
                'edits': [
                    {'action': 'substitute_tags', 'tags': {'TagA': 'TagA2'}},
                    {'kind': 'application', 'slot': 'on_startup', 'script': 'FOR i = 1 TO 5\r\nNEXT;'},
                ],
            }))

        tagsub_script_patch = call('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [
                {'action': 'substitute_tags', 'tags': {'TagA': 'TagA2', 'TagB': 'TagB2'}},
                {'action': 'substitute_tags', 'kind': 'quickfunction', 'name': 'CalcScale', 'tags': {'RawVal': 'RawVal2'}},
            ],
        })
        assert tagsub_script_patch['execution_mode'] == 'offline'
        assert len(tagsub_script_patch['review']) == 2

        tagsub_script_task = call('apply_script_changes', {
            'copy_id': copy_id, 'patch_id': tagsub_script_patch['patch_id'],
        })
        assert tagsub_script_task['status'] == 'verified'
        assert tagsub_script_task['execution_mode'] == 'offline'
        assert tagsub_script_task['rolled_back'] is False

        scripts_after = binscripts.read_all(app)
        assert scripts_after['errors'] == []
        assert scripts_after['condition'][0]['condition'] == 'TagA2'
        assert scripts_after['condition'][0]['on_true'] == 'TagB2 = TagB2;'
        assert scripts_after['data_change'][0]['tag'] == 'TagA2'
        assert scripts_after['data_change'][0]['script'] == 'TagB2 = TagB2;'
        assert scripts_after['quickfunction'][0]['script'] == 'RawVal2 = RawVal2;'
        assert scripts_after['application']['on_startup'] == 'TagB2 = TagB2;'
        # Verify .dch 0x00F8 trigger tag ID was also updated in lockstep to 3 (TagA2)!
        dch_recs = list(tlv.parse((app / '00000201.dch').read_bytes(), stop_at_sentinel=False, strict=False))
        trig_ids = [tlv.decode_u32(r.payload) for r in dch_recs if r.rid == 0x00F8]
        assert trig_ids == [3]

        # 3. Offline script update_metadata, duplicate (QF rename), and delete via prepare/apply_script_changes
        (app / '00000201.dbk').write_bytes(b'stale-backup-sidecar')
        meta_ops_patch = call('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [
                {'action': 'update_metadata', 'kind': 'condition', 'name': 'TagA2',
                 'comment': 'Condición actualizada', 'while_true_ms': 250},
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 750},
                {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'CalcScaleV2'},
                {'action': 'delete', 'kind': 'data_change', 'name': 'TagA2'},
            ],
        })
        assert meta_ops_patch['execution_mode'] == 'offline'
        assert len(meta_ops_patch['review']) == 4

        meta_ops_task = call('apply_script_changes', {
            'copy_id': copy_id, 'patch_id': meta_ops_patch['patch_id'],
        })
        assert meta_ops_task['status'] == 'verified'
        assert meta_ops_task['execution_mode'] == 'offline'
        assert meta_ops_task['rolled_back'] is False
        assert not (app / '00000201.dch').exists()
        assert not (app / '00000201.dbk').exists()

        final_scripts = binscripts.read_all(app)
        assert final_scripts['errors'] == []
        assert final_scripts['condition'][0]['comment'] == 'Condición actualizada'
        assert final_scripts['condition'][0]['while_true_ms'] == 250
        assert final_scripts['application']['while_running_ms'] == 750
        assert sorted(q['name'] for q in final_scripts['quickfunction']) == ['CalcScale', 'CalcScaleV2']
        assert final_scripts['data_change'] == []

        # Original source project remains byte-for-byte untouched
        assert _snapshot_tree(project) == before_source


def test_mcp_offline_tools_succeed_in_long_path_while_intouch_running(
    no_windowmaker, make_intouch_project, monkeypatch, tmp_path
):
    """Offline MCP tools succeed in a >114-char workspace path even when running_intouch() reports wm.exe running."""
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 777}])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 777}])

    deep_root = tmp_path / ('long_dir_alpha_' + 'x' * 35) / ('long_dir_beta_' + 'y' * 35) / 'ws'
    project = make_intouch_project('17.3', dest=tmp_path / 'src_long')
    ws = Workspace(deep_root, [project], None)
    mcp = server.create_server(ws)

    def call(name: str, args: dict | None = None) -> dict:
        res = _run(mcp.call_tool(name, args or {}))
        assert not res.is_error, f'{name} failed: {res.content}'
        return res.structured_content

    caps = call('get_capabilities')
    assert caps['offline_ready'] is True
    assert caps['wm_exe_present'] is False
    assert caps['native_processes'] == []

    copy = call('create_working_copy', {'source_project': str(project)})
    copy_id = copy['copy_id']
    assert len(copy['project_path']) > 114

    rep = call('export_window_report', {'copy_id': copy_id})
    assert rep['status'] == 'verified'
    listing = call('read_window_report', {'task_id': rep['task_id']})
    assert all(w['png_path'] is None for w in listing['windows'])

    patch = call('prepare_window_changes', {
        'copy_id': copy_id,
        'changes': [{'action': 'update_properties', 'window': 'Main', 'properties': {'comment': 'Long path ok'}}],
    })
    applied = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': patch['patch_id']})
    assert applied['status'] == 'verified'

    restored = call('restore_backup', {'task_id': applied['task_id']})
    assert restored['status'] == 'restored'

    discarded = call('discard_working_copy', {'copy_id': copy_id})
    assert discarded['copy_id'] == copy_id


# ------------------------------------------------------------------ Wave 6 end-to-end offline tests


def _seed_key_script(app: Path, release: str) -> None:
    """Write a valid synthetic key script (00000001.ksc) into ``app`` for Wave 6 key-script body tests."""
    from windowsmaker_mcp import tlv

    win_version = 2160 if release.startswith('17.') else 2020
    enc = lambda s: tlv.encode_tlv_text(s, encoding='cp1252', nul_terminated=True)
    ksc_parts = [
        tlv.build_record(0x106).to_bytes(),
        tlv.build_record(0x3C, tlv.encode_i32(win_version)).to_bytes(),
        tlv.build_record(0x108, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0x10A, tlv.encode_i32(112)).to_bytes(),  # F1
        tlv.build_record(0x109, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0x10D, enc('TagB = 1;')).to_bytes(),
        tlv.build_record(0x109, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0x109, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0x110, tlv.encode_i32(250)).to_bytes(),
        tlv.build_record(0x107).to_bytes(),
        tlv.build_record(0).to_bytes(),
    ]
    (app / '00000001.ksc').write_bytes(b''.join(ksc_parts))


@pytest.mark.parametrize('release', RELEASES)
def test_wave6_offline_linked_scripted_windows_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """Wave 6 Track 1 end-to-end: linked & scripted create_screen -> prepare_window_changes ->
    apply_window_changes (create & replace) runs 100% offline with wm_exe=None across 10.5/10.6/17.3,
    plus tagname_x_sha256 drift rejection and UserInput fallback to windowmaker."""
    from windowsmaker_mcp import binscripts, bytecode, tlv, winobjects

    def _forbid(*args, **kwargs):
        raise AssertionError('Native / WindowMaker must not be invoked in Wave 6 offline flow')

    monkeypatch.setattr(native, 'intouch_release', _forbid)
    monkeypatch.setattr(native, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        # 1. Linked + scripted screen -> 100% offline create!
        linked_screen = call('create_screen', {'screen': {
            'title': 'BombaCtrl',
            'comment': 'Control de bomba',
            'width': 900,
            'height': 600,
            'background': '#101820',
            'on_show': 'TagB = 1;',
            'while_showing': 'IF TagA == 1 THEN\r\n  TagB = TagB + 1;\r\nENDIF;',
            'on_hide': 'TagB = 0;',
            'script_frequency_ms': 500,
            'objects': [
                {'id': 'lamp', 'kind': 'ellipse', 'x': 20, 'y': 20, 'width': 32, 'height': 32,
                 'fill_when': {'expression': 'TagA == 1', 'on_color': '#00CC00', 'off_color': '#666666'},
                 'visible_when': 'TagB > 0'},
                {'id': 'val_analog', 'kind': 'text', 'x': 70, 'y': 20, 'width': 120, 'height': 24,
                 'text': '0.0', 'tag': 'RawVal', 'value_type': 'analog',
                 'text_color_when': {'expression': 'TagA == 1', 'on_color': '#00FF00', 'off_color': '#FFFFFF'}},
                {'id': 'val_msg', 'kind': 'text', 'x': 200, 'y': 20, 'width': 160, 'height': 24,
                 'text': 'Ready', 'tag': 'StatusMsg', 'value_type': 'string'},
                {'id': 'val_disc', 'kind': 'text', 'x': 370, 'y': 20, 'width': 100, 'height': 24,
                 'text': 'Off', 'tag': 'TagA', 'value_type': 'discrete'},
                {'id': 'btn_act', 'kind': 'button', 'x': 20, 'y': 80, 'width': 140, 'height': 36,
                 'text': 'Arrancar', 'on_left_up': 'TagA = 1;\r\nTagB = 10;', 'disabled_when': 'TagA == 1'},
                {'id': 'btn_nav', 'kind': 'button', 'x': 180, 'y': 80, 'width': 140, 'height': 36,
                 'text': 'Volver', 'show_window': 'Main'},
            ],
        }})

        create_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{'action': 'create', 'screen_id': linked_screen['screen_id']}],
        })
        assert create_patch['execution_mode'] == 'offline'
        assert create_patch['commands'] == []
        assert create_patch['offline_create_reasons'] == {}
        assert 'tagname_x_sha256' not in create_patch
        pjson = engineering_module.read_json(ws.folder('patches', create_patch['patch_id']) / 'patch.json')
        assert isinstance(pjson.get('tagname_x_sha256'), str) and len(pjson['tagname_x_sha256']) == 64

        create_task = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': create_patch['patch_id']})
        assert create_task['status'] == 'verified'
        assert create_task['execution_mode'] == 'offline'
        assert create_task['rolled_back'] is False
        assert create_task['verification']['verified'] is True

        created_file = app / create_task['applied'][0]['file']
        doc = winobjects.parse_win(created_file.read_bytes())
        assert len(doc.objects) == 6
        assert any(l.get('type_id') == 301 for l in doc.objects[0].links)
        assert any(l.get('type_id') == 581 for l in doc.objects[0].links)
        assert any(l.get('type_id') == 611 for l in doc.objects[1].links)
        assert any(l.get('type_id') == 801 for l in doc.objects[1].links)
        assert any(l.get('type_id') == 612 for l in doc.objects[2].links)
        assert any(l.get('type_id') == 613 for l in doc.objects[3].links)
        assert any(l.get('type_id') == 402 for l in doc.objects[4].links)
        assert any(l.get('type_id') == 585 for l in doc.objects[4].links)
        assert any(l.get('type_id') == 403 for l in doc.objects[5].links)

        # Verify compiled bytecode inspects cleanly with zero unknown opcodes
        recs = list(tlv.parse(created_file.read_bytes(), stop_at_sentinel=False, strict=True))
        bc_recs = [r for r in recs if r.rid == 0x802B]
        assert len(bc_recs) >= 16
        for r in bc_recs:
            info = bytecode.inspect_bytecode_tag_refs(0x802B, r.payload)
            assert info['supported'] is True

        # Verify window header scripts round-trip through binscripts.read_all
        scripts = binscripts.read_all(app)
        assert scripts['errors'] == []
        win_entry = next(w for w in scripts['window'] if w['window'] == 'BombaCtrl')
        assert win_entry['on_show'] == 'TagB = 1;'
        assert 'TagB = TagB + 1;' in win_entry['while_showing']
        assert win_entry['on_hide'] == 'TagB = 0;'

        # 2. Offline replace of existing window with linked/scripted screen
        replaced_screen = call('create_screen', {'screen': {
            'title': 'Detail',
            'on_show': 'TagB = 2;',
            'objects': [
                {'id': 'b1', 'kind': 'button', 'x': 10, 'y': 10, 'width': 120, 'height': 32,
                 'text': 'Stop', 'on_left_up': 'TagA = 0;'},
            ],
        }})
        rep_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{'action': 'replace', 'window': 'Detail', 'screen_id': replaced_screen['screen_id']}],
        })
        assert rep_patch['execution_mode'] == 'offline'
        rep_task = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': rep_patch['patch_id']})
        assert rep_task['status'] == 'verified'
        assert rep_task['execution_mode'] == 'offline'
        assert rep_task['verification']['verified'] is True

        # 3. tagname.x drift between prepare_window_changes and apply_window_changes is rejected cleanly!
        drift_screen = call('create_screen', {'screen': {
            'title': 'DriftCheck',
            'on_show': 'TagB = 3;',
        }})
        drift_patch = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{'action': 'create', 'screen_id': drift_screen['screen_id']}],
        })
        assert drift_patch['execution_mode'] == 'offline'
        raw_tdb = bytearray((app / 'tagname.x').read_bytes())
        raw_tdb[512 + 33] ^= 0x01
        (app / 'tagname.x').write_bytes(bytes(raw_tdb))
        with pytest.raises(ToolError, match='tagname.x changed since preparation'):
            _run(mcp.call_tool('apply_window_changes', {'copy_id': copy_id, 'patch_id': drift_patch['patch_id']}))

        assert _snapshot_tree(project) == before_source


@pytest.mark.parametrize('release', RELEASES)
def test_wave6_offline_object_links_and_action_scripts_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """Wave 6 Track 2 end-to-end: offline set_link_expression + set_action_script (mixed with
    move_resize_object) -> status='verified', execution_mode='offline' across 10.5/10.6/17.3,
    plus tagname_x_sha256 drift rejection and rollback on error."""
    from windowsmaker_mcp import bytecode, tlv, winobjects

    def _forbid(*args, **kwargs):
        raise AssertionError('Native / WindowMaker must not be invoked in Wave 6 offline flow')

    monkeypatch.setattr(native, 'intouch_release', _forbid)
    monkeypatch.setattr(native, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        # First create a linked/action-scripted window offline so we have both 581 + 402 links!
        sc = call('create_screen', {'screen': {
            'title': 'PanelObj',
            'objects': [
                {'id': 'bg', 'kind': 'rectangle', 'x': 10, 'y': 10, 'width': 200, 'height': 60, 'fill': '#223344'},
                {'id': 'btn', 'kind': 'button', 'x': 20, 'y': 90, 'width': 140, 'height': 36,
                 'text': 'Toggle', 'visible_when': 'TagA == 1', 'on_left_up': 'TagB = 1;'},
            ],
        }})
        win_p = call('prepare_window_changes', {
            'copy_id': copy_id,
            'changes': [{'action': 'create', 'screen_id': sc['screen_id']}],
        })
        win_t = call('apply_window_changes', {'copy_id': copy_id, 'patch_id': win_p['patch_id']})
        assert win_t['status'] == 'verified'
        panel_file = app / win_t['applied'][0]['file']

        rep = call('export_window_report', {'copy_id': copy_id})
        assert rep['status'] == 'verified' and rep['execution_mode'] == 'offline'

        # 1. Mixed move_resize_object + set_link_expression + set_action_script -> 100% offline!
        obj_patch = call('prepare_object_changes', {
            'copy_id': copy_id,
            'report_task_id': rep['task_id'],
            'changes': [
                {'window': 'PanelObj', 'action': 'move_resize_object', 'index': 0, 'dx': 15, 'dy': 5},
                {'window': 'PanelObj', 'action': 'set_link_expression', 'index': 1,
                 'link': 'visibility', 'expression': 'TagA == 1 AND TagB > 0'},
                {'window': 'PanelObj', 'action': 'set_action_script', 'index': 1,
                 'script': 'IF TagA == 1 THEN\r\n  TagB = TagB + 1;\r\nELSE\r\n  TagB = 0;\r\nENDIF;'},
            ],
        })
        assert obj_patch['execution_mode'] == 'offline'
        assert len(obj_patch['review']) == 3
        assert 'tagname_x_sha256' not in obj_patch
        obj_pjson = engineering_module.read_json(ws.folder('patches', obj_patch['patch_id']) / 'patch.json')
        assert isinstance(obj_pjson.get('tagname_x_sha256'), str) and len(obj_pjson['tagname_x_sha256']) == 64

        obj_task = call('apply_object_changes', {'copy_id': copy_id, 'patch_id': obj_patch['patch_id']})
        assert obj_task['status'] == 'verified'
        assert obj_task['execution_mode'] == 'offline'
        assert obj_task['rolled_back'] is False

        doc = winobjects.parse_win(panel_file.read_bytes())
        assert doc.objects[0].location == {'x': 25, 'y': 15, 'width': 200, 'height': 60}
        vis_link = next(l for l in doc.objects[1].links if l.get('type_id') == 581)
        act_link = next(l for l in doc.objects[1].links if l.get('type_id') == 402)
        assert vis_link['expression'] == 'TagA == 1 AND TagB > 0'
        assert 'TagB = TagB + 1;' in act_link['statement']
        for r in tlv.parse(panel_file.read_bytes(), stop_at_sentinel=False, strict=True):
            if r.rid == 0x802B:
                assert bytecode.inspect_bytecode_tag_refs(0x802B, r.payload)['supported'] is True

        # 2. Drift check on tagname.x rejects apply_object_changes cleanly before mutation
        rep2 = call('export_window_report', {'copy_id': copy_id})
        drift_patch = call('prepare_object_changes', {
            'copy_id': copy_id,
            'report_task_id': rep2['task_id'],
            'changes': [
                {'window': 'PanelObj', 'action': 'set_link_expression', 'index': 1,
                 'link': 'visibility', 'expression': 'TagB == 5'},
            ],
        })
        assert drift_patch['execution_mode'] == 'offline'
        orig_tdb = (app / 'tagname.x').read_bytes()
        mut_tdb = bytearray(orig_tdb)
        mut_tdb[512 + 33] ^= 0x02
        (app / 'tagname.x').write_bytes(bytes(mut_tdb))
        with pytest.raises(ToolError, match='tagname.x changed since preparation'):
            _run(mcp.call_tool('apply_object_changes', {'copy_id': copy_id, 'patch_id': drift_patch['patch_id']}))
        (app / 'tagname.x').write_bytes(orig_tdb)

        # 3. Pure dual batch with unsupported QuickScript falls back cleanly to 'windowmaker'
        wm_fallback = call('prepare_object_changes', {
            'copy_id': copy_id,
            'report_task_id': rep2['task_id'],
            'changes': [
                {'window': 'PanelObj', 'action': 'set_link_expression', 'index': 1,
                 'link': 'visibility', 'expression': 'UnknownTagABC == 1'},
            ],
        })
        assert wm_fallback['execution_mode'] == 'windowmaker'
        with pytest.raises(ToolError, match='Configured WindowMaker executable not found'):
            _run(mcp.call_tool('apply_object_changes', {'copy_id': copy_id, 'patch_id': wm_fallback['patch_id']}))

        assert _snapshot_tree(project) == before_source


@pytest.mark.parametrize('release', RELEASES)
def test_wave6_offline_full_body_scripts_and_create_across_releases(
    release, no_windowmaker, make_intouch_project, monkeypatch
):
    """Wave 6 Track 3 end-to-end: offline full-body script editing (application, condition,
    data_change, key, window) + new .csc/.dch create + mixed set_body/update_metadata runs
    100% offline with wm_exe=None across 10.5/10.6/17.3, plus tagname_x_sha256 drift rejection
    and WindowMaker fallback on unsupported QuickScript."""
    from windowsmaker_mcp import binscripts, bytecode, tlv

    def _forbid(*args, **kwargs):
        raise AssertionError('Native / WindowMaker must not be invoked in Wave 6 offline flow')

    monkeypatch.setattr(native, 'intouch_release', _forbid)
    monkeypatch.setattr(native, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'check_release', _forbid)
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server, 'running_intouch', lambda: [])
    monkeypatch.setattr(subprocess, 'Popen', _forbid)

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        tmp_root = Path(tmp)
        project = make_intouch_project(release, dest=tmp_root / 'src')
        _seed_key_script(project, release)
        before_source = _snapshot_tree(project)

        ws = Workspace(tmp_root / 'ws', [project], None)
        mcp = server.create_server(ws)

        def call(name: str, args: dict | None = None) -> dict:
            res = _run(mcp.call_tool(name, args or {}))
            assert not res.is_error, f'{name} failed for {release}: {res.content}'
            return res.structured_content

        copy = call('create_working_copy', {'source_project': str(project)})
        copy_id = copy['copy_id']
        app = Path(copy['project_path'])

        (app / 'win00001.wvw').write_bytes(b'stale-wvw')

        # 1. Full-body edits (application, condition, data_change, key, window) + create .csc & .dch + update_metadata!
        patch = call('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [
                {'kind': 'application', 'slot': 'on_startup', 'script': 'TagB = 1;\r\nTagA = 1;'},
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 250},
                {'kind': 'condition', 'name': 'TagA == 1', 'slot': 'on_true',
                 'script': 'IF TagB < 10 THEN\r\n  TagB = TagB + 1;\r\nENDIF;'},
                {'kind': 'data_change', 'name': 'TagA', 'script': 'TagB = 42;'},
                {'action': 'set_body', 'kind': 'key', 'name': '112', 'slot': 'on_key_down', 'script': 'TagB = 7;'},
                {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_show', 'script': 'TagB = 99;'},
                {'action': 'create', 'kind': 'condition', 'condition': 'TagB >= 50',
                 'on_true': 'TagA = 0;', 'comment': 'Auto stop', 'while_true_ms': 500},
                {'action': 'create', 'kind': 'data_change', 'tag': 'TagB', 'script': 'RawVal = TagB;'},
            ],
        })
        assert patch['execution_mode'] == 'offline'
        assert len(patch['review']) == 8
        assert 'tagname_x_sha256' not in patch
        pjson = engineering_module.read_json(ws.folder('patches', patch['patch_id']) / 'patch.json')
        assert isinstance(pjson.get('tagname_x_sha256'), str) and len(pjson['tagname_x_sha256']) == 64

        task = call('apply_script_changes', {'copy_id': copy_id, 'patch_id': patch['patch_id']})
        assert task['status'] == 'verified'
        assert task['execution_mode'] == 'offline'
        assert task['rolled_back'] is False
        assert len(task['created_files']) == 2
        assert not (app / 'win00001.wvw').exists()

        after = binscripts.read_all(app)
        assert after['errors'] == []
        assert after['application']['on_startup'] == 'TagB = 1;\r\nTagA = 1;'
        assert after['application']['while_running_ms'] == 250
        cond_existing = next(c for c in after['condition'] if c['condition'] == 'TagA == 1')
        assert 'TagB = TagB + 1;' in cond_existing['on_true']
        cond_new = next(c for c in after['condition'] if c['condition'] == 'TagB >= 50')
        assert cond_new['on_true'] == 'TagA = 0;'
        assert cond_new['comment'] == 'Auto stop'
        dch_existing = next(d for d in after['data_change'] if d['tag'] == 'TagA')
        assert dch_existing['script'] == 'TagB = 42;'
        dch_new = next(d for d in after['data_change'] if d['tag'] == 'TagB')
        assert dch_new['script'] == 'RawVal = TagB;'
        assert after['key'][0]['on_key_down'] == 'TagB = 7;'
        win_main = next(w for w in after['window'] if w['window'] == 'Main')
        assert win_main['on_show'] == 'TagB = 99;'

        # Verify every compiled bytecode block in created files inspects cleanly
        for fname in task['created_files']:
            for r in tlv.parse((app / fname).read_bytes(), stop_at_sentinel=False, strict=True):
                if r.rid == 0x802B:
                    assert bytecode.inspect_bytecode_tag_refs(0x802B, r.payload)['supported'] is True

        # 2. tagname.x drift rejected before mutation
        drift_patch = call('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [{'kind': 'application', 'slot': 'on_shutdown', 'script': 'TagB = 0;'}],
        })
        assert drift_patch['execution_mode'] == 'offline'
        orig_tdb = (app / 'tagname.x').read_bytes()
        mut_tdb = bytearray(orig_tdb)
        mut_tdb[512 + 33] ^= 0x04
        (app / 'tagname.x').write_bytes(bytes(mut_tdb))
        with pytest.raises(ToolError, match='tagname.x changed since preparation'):
            _run(mcp.call_tool('apply_script_changes', {'copy_id': copy_id, 'patch_id': drift_patch['patch_id']}))
        (app / 'tagname.x').write_bytes(orig_tdb)

        # 3. Legacy body edit with unsupported QuickScript falls back cleanly to 'windowmaker'
        wm_patch = call('prepare_script_changes', {
            'copy_id': copy_id,
            'edits': [{'kind': 'application', 'slot': 'on_shutdown', 'script': 'FOR i = 1 TO 5\r\nNEXT;'}],
        })
        assert wm_patch['execution_mode'] == 'windowmaker'
        assert wm_patch.get('offline_fallback_reason')
        with pytest.raises(ToolError, match='Configured WindowMaker executable not found'):
            _run(mcp.call_tool('apply_script_changes', {'copy_id': copy_id, 'patch_id': wm_patch['patch_id']}))

        assert _snapshot_tree(project) == before_source
