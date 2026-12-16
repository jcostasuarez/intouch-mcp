import asyncio
import importlib.metadata
import subprocess
import xml.etree.ElementTree as ET

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from intouch_mcp import native, server, workspace as ws_module
from intouch_mcp.workspace import Workspace
from test_workspace import workspace  # noqa: F401  (fixture)

EXPECTED = {
    'get_capabilities', 'inspect_project', 'create_screen', 'create_pile_dashboard', 'get_screen',
    'update_objects', 'repeat_object_grid', 'update_window_scripts', 'prepare_import', 'execute_import',
    'get_import_status', 'create_working_copy', 'list_working_copies', 'compare_working_copy',
    'discard_working_copy', 'restore_backup', 'export_tag_dictionary', 'get_engineering_status',
    'read_tag_dictionary', 'prepare_tag_changes', 'test_tag_changes', 'apply_tag_changes',
    'read_configuration', 'update_configuration', 'read_scripts', 'preflight_window_report', 'export_window_report',
    'read_window_report', 'prepare_window_changes', 'apply_window_changes', 'prepare_script_changes',
    'apply_script_changes', 'prepare_object_changes', 'apply_object_changes', 'read_window_resolutions',
    'prepare_resolution_changes', 'apply_resolution_changes'}


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def mcp(workspace):  # noqa: F811
    return server.create_server(workspace)


def test_tools_and_annotations(mcp):
    tools = {t.name: t for t in run(mcp.list_tools())}
    assert set(tools) == EXPECTED
    for name in ('discard_working_copy', 'restore_backup', 'apply_tag_changes', 'apply_script_changes',
                 'apply_window_changes', 'apply_object_changes', 'apply_resolution_changes'):
        assert tools[name].annotations.destructive_hint is True
        assert tools[name].annotations.read_only_hint is False
    for name in ('get_engineering_status', 'get_import_status'):
        assert tools[name].annotations.read_only_hint is False
        assert tools[name].annotations.destructive_hint is False
    for name in ('compare_working_copy', 'list_working_copies', 'read_scripts', 'preflight_window_report'):
        assert tools[name].annotations.read_only_hint is True
    assert tools['prepare_import'].description.startswith('Deprecated')


def test_version_has_a_single_source(mcp):
    assert server.VERSION == importlib.metadata.version('intouch-mcp') == mcp.version


def test_installed_command_loads_server():
    dist = importlib.metadata.distribution('intouch-mcp')
    commands = {ep.name: ep for ep in dist.entry_points if ep.group == 'console_scripts'}
    assert set(commands) == {'intouch-mcp'}
    assert commands['intouch-mcp'].load() is server.main


def test_design_schema_resource(mcp):
    assert 'intouch://design-schema' in {str(resource.uri) for resource in run(mcp.list_resources())}


def test_expected_errors_become_tool_errors():
    errors = [
        ValueError('boom'),
        OSError('boom'),
        RuntimeError('boom'),
        ET.ParseError('boom'),
        subprocess.TimeoutExpired(cmd='tasklist.exe', timeout=15),
        subprocess.CalledProcessError(returncode=1, cmd='tasklist.exe'),
    ]
    try:
        import pywintypes
        errors.append(pywintypes.error(1223, 'ShellExecuteEx', 'boom'))
    except ImportError:
        pass
    for exc in errors:
        @server.expected_errors
        def fail(err=exc):
            raise err
        with pytest.raises(ToolError):
            fail()


def test_capabilities_offline_with_missing_wm_exe(tmp_path, monkeypatch):
    missing_wm = tmp_path / 'does-not-exist' / 'wm.exe'

    def _forbid(*args, **kwargs):
        raise AssertionError('Native helpers must not be called when wm_exe is absent')

    monkeypatch.setattr(ws_module, 'running_intouch', _forbid)
    monkeypatch.setattr(native, 'intouch_release', _forbid)
    ws = Workspace(tmp_path / 'ws', [], missing_wm)
    mcp = server.create_server(ws)
    caps = run(mcp.call_tool('get_capabilities', {})).structured_content
    assert caps['offline_ready'] is True
    assert caps['wm_exe_present'] is False
    assert caps['windowmaker_installed'] is False
    assert caps['intouch_release'] is None
    assert caps['command_files_supported'] is False
    assert caps['ui_driver_supported'] is False
    assert caps['native_processes'] == []


def test_capabilities_reports_command_files_for_10_6_and_17_4(workspace, monkeypatch):  # noqa: F811
    mcp = server.create_server(workspace)
    monkeypatch.setattr(ws_module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 42}])
    for release in ('10.6', '17.4'):
        monkeypatch.setattr(native, 'intouch_release', lambda executable, r=release: r)
        caps = run(mcp.call_tool('get_capabilities', {})).structured_content
        assert caps['offline_ready'] is True
        assert caps['wm_exe_present'] is True
        assert caps['intouch_release'] == release
        assert caps['command_files_supported'] is True
        assert caps['ui_driver_supported'] is False
        assert caps['native_processes'] == [{'name': 'wm.exe', 'pid': 42}]


def test_screen_tools_end_to_end(mcp):
    def call(name, args):
        result = run(mcp.call_tool(name, args))
        return result.structured_content
    saved = call('create_screen', {'screen': {'title': 'Pump', 'objects': [
        {'id': 'lamp', 'kind': 'ellipse', 'x': 10, 'y': 10, 'width': 20, 'height': 20,
         'fill_when': {'expression': 'Pump_Run'}}]}})
    assert saved['expressions'] == [{'object': 'lamp', 'link': 'discrete fill colour', 'expression': 'Pump_Run'}]
    grid = call('repeat_object_grid', {'screen_id': saved['screen_id'], 'rows': 1, 'columns': 2, 'prototype': {
        'id': 'cell', 'kind': 'text', 'x': 0, 'y': 100, 'width': 40, 'height': 20, 'text': 'P{n}'}})
    assert grid['objects'] == 3
    with pytest.raises(ToolError, match='Invalid artifact id'):
        run(mcp.call_tool('get_screen', {'screen_id': '../invalid'}))
