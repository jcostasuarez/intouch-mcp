"""End-to-end checks of the default stdio mode and the native driver lease."""
import asyncio
from pathlib import Path
import sys

from mcp import Client, StdioServerParameters
import pytest

from intouch_mcp import engineering as mod, native
from intouch_mcp.common import read_json, tree_digest, write_json
from intouch_mcp.engineering import Engineering
from test_engineering import edit, engineering, fake_driver, scripted  # noqa: F401
from test_reliability import offline  # noqa: F401
from test_workspace import workspace  # noqa: F401


def test_stdio_offline_update_restart_and_undo(tmp_path, make_intouch_project):
    src = make_intouch_project('17.3')
    before = tree_digest(src)
    root = tmp_path / 'ws'
    wm = tmp_path / 'wm.exe'
    wm.write_bytes(b'test only')
    params = StdioServerParameters(
        command=sys.executable,
        args=['-B', '-m', 'intouch_mcp.server', '--workspace', str(root), '--project', str(src), '--wm-exe', str(wm)],
        env={'PYTHONPATH': str(Path(mod.__file__).resolve().parents[1])},
    )

    async def check():
        async with Client(params, read_timeout_seconds=90) as client:
            tools = (await client.list_tools()).tools
            assert len(tools) == 37
            caps = (await client.call_tool('get_capabilities')).structured_content
            assert caps['offline_only'] and not caps['wm_exe_present']
            record = (await client.call_tool('create_working_copy', {'source_project': str(src)})).structured_content
            app = Path(record['project_path'])
            assert tree_digest(app) == before
            args = {'copy_id': record['copy_id'], 'changes': {'GridInterval': 23}}
            task = (await client.call_tool('update_configuration', args)).structured_content
            assert task['status'] == 'verified'
            assert task['changed_files'] == ['INTOUCH.INI']
            assert Path(task['backup']).read_bytes() == (src / 'INTOUCH.INI').read_bytes()
            assert tree_digest(app) == task['result_sha256'] != before
        async with Client(params, read_timeout_seconds=90) as client:
            undo = (await client.call_tool('restore_backup', {'task_id': task['task_id']})).structured_content
            assert undo['status'] == 'restored'
            assert tree_digest(Path(undo['replaced_copy'])) == task['result_sha256']
            assert tree_digest(app) == tree_digest(src) == before

    asyncio.run(check())


def test_driver_blocks_profile_release_between_launches(scripted, monkeypatch):
    eng, cid = scripted
    app = eng.copy(cid)
    before = native.read_app_directory()
    monkeypatch.setattr(mod, 'launch_driver', fake_driver())
    patch = eng.prepare_script_patch(cid, edit())
    task = eng.start(cid, 'script_changes', patch_id=patch['patch_id'])
    record = eng.ws.folder('tasks', task['task_id']) / 'task.json'
    with native.driver_profile(app, record):
        with pytest.raises(ValueError, match='busy'):
            native.restore_application(task['app_directory'])
        assert native.read_app_directory() == str(app)
    with pytest.raises(ValueError, match='no longer owns'):
        with native.driver_profile(eng.ws.projects[0], record):
            pytest.fail('driver accepted the source')
    assert eng.status(task['task_id'])['status'] == 'verified'
    assert native.read_app_directory() == before
    with pytest.raises(FileNotFoundError):
        with native.driver_profile(app, record):
            pytest.fail('expired driver profile accepted')


def test_invalid_task_state_blocks_mutations_after_restart(offline):
    eng, cid, app = offline
    before = tree_digest(app)
    task = eng.start(cid, 'window_report')
    record = eng.ws.folder('tasks', task['task_id']) / 'task.json'
    write_json(record, {**read_json(record), 'status': 'publis_ing'})
    restarted = Engineering(eng.ws)
    with pytest.raises(ValueError, match='Pending'):
        restarted.settings(cid, {'GridInterval': 4})
    with pytest.raises(ValueError, match='Pending'):
        restarted.discard_copy(cid)
    assert tree_digest(app) == before
