"""Fault injection with temporary project trees, simulated native processes and isolated profiles."""
import errno
from pathlib import Path
import subprocess
import sys

import pytest

from intouch_mcp import engineering as mod, native, server, winfiles
from intouch_mcp.common import read_json, tree_digest, write_json
from intouch_mcp.design import Screen
from intouch_mcp.engineering import Engineering
from intouch_mcp.workspace import Workspace
from test_engineering import (DUMP, Finished, edit, engineering, fake_driver, fake_launch,  # noqa: F401
                              fake_windowmaker, scripted, _test_before_update)
from test_reliability import offline  # noqa: F401
from test_workspace import workspace  # noqa: F401


def test_offline_is_default_even_with_executable(tmp_path, monkeypatch):
    wm = tmp_path / 'wm.exe'
    wm.touch()
    root = tmp_path / 'ws'
    assert Workspace(root, [], wm).offline_only
    seen = []

    class Server:
        def run(self, transport):
            assert transport == 'stdio'

    def create(ws):
        seen.append((ws.offline_only, ws.wm_exe))
        return Server()

    monkeypatch.setattr(server, 'create_server', create)
    args = ['intouch-mcp', '--workspace', str(root), '--wm-exe', str(wm)]
    for flags in ([], ['--offline-only'], ['--allow-native']):
        monkeypatch.setattr(sys, 'argv', args + flags)
        server.main()
    assert seen == [(True, None), (True, None), (False, wm)]
    for flags in (['--offline-only', '--allow-native'], ['--allow-n']):
        monkeypatch.setattr(sys, 'argv', args + flags)
        with pytest.raises(SystemExit):
            server.main()


def test_batch_rechecks_already_edited_window(offline, monkeypatch):
    eng, cid, app = offline
    before = tree_digest(app)
    patch = eng.prepare_window_patch(cid, [
        dict(action='update_properties', window=title, properties={'comment': 'Reviewed'})
        for title in ('Main', 'Detail')
    ])
    apply = winfiles.apply_offline_window_ops

    def damage_earlier_file(candidate, changes):
        result = apply(candidate, changes)
        if changes[0]['window'] == 'Detail':
            earlier = candidate / 'win00001.win'
            raw = earlier.read_bytes()
            assert b'Start Pump' in raw
            earlier.write_bytes(raw.replace(b'Start Pump', b'Fault Text'))
        return result

    monkeypatch.setattr(winfiles, 'apply_offline_window_ops', damage_earlier_file)
    task = eng.start(cid, 'window_changes', patch_id=patch['patch_id'])
    assert task['status'] == 'verification_mismatch'
    assert task['mismatched_files'] == ['win00001.win']
    assert tree_digest(app) == before


@pytest.mark.parametrize('fault', ['space', 'truncated', 'late_change', 'concurrent'])
def test_config_failure_never_installs_candidate(offline, monkeypatch, fault):
    eng, cid, app = offline
    before = tree_digest(app)
    write, check = mod.atomic_write_bytes, eng._checked_windows

    def inject(path, data):
        if path.name == 'INTOUCH.INI':
            assert path.parent.name == 'candidate'
            if fault == 'space':
                raise OSError(errno.ENOSPC, 'simulated disk full')
            if fault == 'truncated':
                data = data[:12]
            if fault == 'concurrent':
                (app / 'other.dat').write_bytes(b'external edit')
        write(path, data)

    def after_readback(path):
        result = check(path)
        if fault == 'late_change' and path.name == 'candidate':
            (path / 'INTOUCH.INI').write_bytes(b'[InTouch]\r\nGridInterval=99\r\n')
        return result

    monkeypatch.setattr(mod, 'atomic_write_bytes', inject)
    monkeypatch.setattr(eng, '_checked_windows', after_readback)
    job = eng.settings(cid, {'GridInterval': 21})
    assert job['status'] in ('failed', 'verification_mismatch')
    if fault == 'concurrent':
        assert (app / 'other.dat').read_bytes() == b'external edit'
        (app / 'other.dat').unlink()
    assert tree_digest(app) == before


@pytest.mark.parametrize('phase', ['staging', 'publishing', 'restoring'])
def test_recovery_never_accepts_corrupt_active_tree(offline, monkeypatch, phase):
    eng, cid, app = offline
    save = mod.write_json

    def crash(path, record):
        save(path, record)
        if path.name == 'task.json' and record['status'] == phase:
            raise SystemExit('power loss')

    with monkeypatch.context() as mp:
        mp.setattr(mod, 'write_json', crash)
        with pytest.raises(SystemExit):
            job = eng.settings(cid, {'GridInterval': 22})
            eng.restore_backup(job['task_id'])
    restarted = Engineering(eng.ws)
    task, = restarted._tasks(cid)
    (app / 'win00001.win').write_bytes(b'')
    damaged = tree_digest(app)
    with pytest.raises(ValueError, match='integrity'):
        restarted.status(task['task_id'])
    assert restarted._read_task(task['folder'])['status'] == phase
    with pytest.raises(ValueError, match='Pending'):
        restarted.settings(cid, {'GridInterval': 23})
    with pytest.raises(ValueError, match='Pending'):
        restarted.discard_copy(cid)
    assert tree_digest(app) == damaged


@pytest.mark.parametrize('restore', [False, True])
@pytest.mark.parametrize('step', ['before_first', 'after_first', 'before_second', 'after_second'])
def test_process_exit_during_switch(tmp_path, make_intouch_project, restore, step):
    """Terminate a separate offline Python process without unwinding its file locks or handlers."""
    src = make_intouch_project('17.3')
    before = tree_digest(src)
    ws = Workspace(tmp_path / 'ws', [src])
    eng = Engineering(ws)
    cid = eng.copy_project(str(src))['copy_id']
    app = eng.copy(cid)
    tid = ''
    if restore:
        tid = eng.settings(cid, {'GridInterval': 24})['task_id']
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from intouch_mcp.workspace import Workspace
from intouch_mcp.engineering import Engineering
root, src, cid, tid, step = sys.argv[2:]
eng = Engineering(Workspace(Path(root), [Path(src)]))
rename = Path.rename
def interrupt(path, dest):
    action = 'first' if path.name == 'app' else 'second'
    if step == 'before_' + action:
        os._exit(71)
    result = rename(path, dest)
    if step == 'after_' + action:
        os._exit(71)
    return result
Path.rename = interrupt
if tid:
    eng.restore_backup(tid)
else:
    eng.settings(cid, {'GridInterval': 24})
"""
    run = subprocess.run([sys.executable, '-B', '-c', code, str(Path(mod.__file__).parents[1]),
                          str(ws.root), str(src), cid, tid, step], timeout=90)
    assert run.returncode == 71
    restart = Engineering(Workspace(ws.root, [src]))
    task, = restart._tasks(cid)
    result = restart.status(task['task_id'])
    committed = step == 'after_second'
    expected = ('restored' if committed else 'verified') if restore else ('verified' if committed else 'failed')
    assert result['status'] == expected
    assert restart.status(task['task_id'])['status'] == expected
    if expected == 'verified':
        assert tree_digest(app) == result['result_sha256']
        assert restart.restore_backup(task['task_id'])['status'] == 'restored'
    assert tree_digest(app) == before == tree_digest(src)


@pytest.mark.parametrize('operation', ['script_changes', 'object_changes'])
def test_outliving_windowmaker_keeps_profile_reserved(scripted, monkeypatch, operation):
    eng, cid = scripted
    app = eng.copy(cid)
    original = tree_digest(app)
    previous = native.read_app_directory()
    plan = eng.prepare_script_patch(cid, edit())
    monkeypatch.setattr(mod, 'launch_driver', fake_driver())
    task = eng.start(cid, 'script_changes', patch_id=plan['patch_id'])
    tid = task['task_id']
    folder = eng.ws.folder('tasks', tid)
    if operation == 'object_changes':
        # The same driver completion protocol applies to both native operations.
        task['operation'] = operation
        eng._register_task(folder, task)
        write_json(folder / 'task.json', task)
    write_json(folder / 'driver_result.json', {'exit_code': None, 'still_running': True})
    journal = native.wonderware_ini().with_name('.windowmaker-mcp.json')
    assert eng.status(tid)['status'] == 'running'
    monkeypatch.setattr(mod, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 7}])
    assert eng.status(tid)['status'] == 'running'
    restarted = Engineering(eng.ws)
    assert restarted.status(tid)['status'] == 'unknown_after_server_restart'
    assert native.read_app_directory() == str(app) and journal.is_file()
    with pytest.raises(ValueError, match='Pending'):
        restarted.settings(cid, {'GridInterval': 12})
    monkeypatch.setattr(mod, 'running_intouch', lambda: [])
    assert restarted.status(tid)['status'] == 'rolled_back'
    assert native.read_app_directory() == previous and not journal.exists()
    assert tree_digest(app) == original


@pytest.mark.parametrize('fault', ['exit', 'no_op', 'missing_script', 'lost_handle'])
def test_native_window_false_success_is_rejected(engineering, monkeypatch, fault):
    eng, cid = engineering
    app = eng.copy(cid)
    original = tree_digest(app)
    sid = eng.ws.save(Screen(title='Existing', on_show='A = 1;'))['screen_id']
    patch = eng.prepare_window_patch(cid, [dict(action='replace', window='Existing', screen_id=sid)])
    launch = fake_windowmaker('  2 Existing\n', exit_code=3 if fault == 'exit' else 0)
    if fault == 'no_op':
        launch = lambda *args: Finished(0)
    monkeypatch.setattr(mod, 'launch', launch)
    task = eng.start(cid, 'window_changes', patch_id=patch['patch_id'])
    if fault == 'missing_script':
        (app / 'win00002.win').write_bytes(mod.winbuilder.build_win_bytes(Screen(title='Existing', comment='lost')))
    if fault == 'lost_handle':
        restarted = Engineering(eng.ws)
        assert restarted.status(task['task_id'])['status'] == 'unknown_after_server_restart'
        with pytest.raises(ValueError, match='Unverified'):
            restarted.discard_copy(cid)
    else:
        assert eng.status(task['task_id'])['status'] == 'rolled_back'
        assert tree_digest(app) == original


def test_native_import_detects_unrelated_window_change(engineering, monkeypatch):
    eng, cid = engineering
    app = eng.copy(cid)
    original = tree_digest(app)
    sid = eng.ws.save(Screen(title='New', on_show='A = 1;'))['screen_id']
    patch = eng.prepare_window_patch(cid, [dict(action='create', screen_id=sid)])
    monkeypatch.setattr(mod, 'launch', fake_windowmaker('  1 Existing\n  2 New\n'))
    task = eng.start(cid, 'window_changes', patch_id=patch['patch_id'])
    winfiles.edit_win_header(app / 'win00001.win', {'comment': 'Unexpected change'})
    result = eng.status(task['task_id'])
    assert result['status'] == 'rolled_back' and 'Unrelated window' in result['verification_error']
    assert tree_digest(app) == original


@pytest.mark.parametrize('fault', ['lost_tag', 'extra_tag', 'other_field', 'other_row', 'damaged_baseline',
                                  'wrong_type', 'truncated', 'valid'])
def test_dbload_compares_whole_dictionary(engineering, monkeypatch, fault):
    eng, cid = engineering
    original = tree_digest(eng.copy(cid))
    other = '"Other","$System","Keep",0,0,100\r\n'
    monkeypatch.setattr(mod, 'launch', fake_launch(1, DUMP + other))
    export = eng.start(cid, 'export_tags')
    eng.status(export['task_id'])
    plan = eng.prepare_patch(export['task_id'], [
        dict(section='MemoryInt', name='Existing', fields={'MaxValue': '120'})])
    _test_before_update(eng, cid, plan['patch_id'])
    updated = DUMP.replace(',100\r\n', ',120\r\n') + other
    if fault == 'lost_tag':
        updated = updated.replace(other, '')
    elif fault == 'extra_tag':
        updated += other.replace('Other', 'New')
    elif fault == 'other_field':
        updated = updated.replace(',0,0,120', ',5,0,120')
    elif fault == 'other_row':
        updated = updated.replace('Keep', 'Lost')
    elif fault == 'wrong_type':
        updated = updated.replace(other, ':MemoryReal,Comment\r\n"Other","Keep"\r\n')
    elif fault == 'truncated':
        updated += '"Partial'
    monkeypatch.setattr(mod, 'launch', fake_launch(1, updated))
    tid = eng.start(cid, 'load_tags', patch_id=plan['patch_id'])['task_id']
    assert eng.status(tid)['status'] == 'verifying'
    if fault == 'damaged_baseline':
        (eng.ws.folder('tasks', export['task_id']) / 'tags.csv').write_bytes(b'')
    result = eng.status(tid)
    if fault == 'valid':
        assert result['status'] == 'verified'
    else:
        assert result['status'] == 'rolled_back'
        assert tree_digest(eng.copy(cid)) == original


@pytest.mark.parametrize('field,value', [
    ('HiAlarmState', 'Off'), ('HiAlarmValue', '100'), ('HiAlarmPri', '350'),
    ('AlarmAckModel', '2'), ('HiAlarmDisable', '1'), ('AlarmValueDeadband', '5'),
    ('AlarmState', 'Off'), ('AlarmPri', '451'), ('DSCAlarmDisable', '1'),
    ('AlarmComment', 'Changed'), (None, None),
])
def test_2017_alarm_update_keeps_ack_model_and_independent_alarm(engineering, monkeypatch, field, value):
    eng, cid = engineering
    app = eng.copy(cid)
    original = tree_digest(app)
    analog = dict(HiAlarmState='On', HiAlarmValue='100', HiAlarmPri='350', AlarmAckModel='0',
                  HiAlarmDisable='0', AlarmValueDeadband='0')
    discrete = dict(AlarmState='On', AlarmPri='450', DSCAlarmDisable='0', AlarmComment='Control')

    def dump():
        return (':mode=ask\r\n'
                f':MemoryInt,{",".join(analog)}\r\nLevel,{",".join(analog.values())}\r\n'
                f':MemoryDisc,{",".join(discrete)}\r\nSwitch,{",".join(discrete.values())}\r\n')

    monkeypatch.setattr(mod, 'launch', fake_launch(1, dump()))
    export = eng.start(cid, 'export_tags')
    eng.status(export['task_id'])
    edits = dict(HiAlarmValue='120', HiAlarmPri='325')
    plan = eng.prepare_patch(export['task_id'], [dict(section='MemoryInt', name='Level', fields=edits)])
    _test_before_update(eng, cid, plan['patch_id'])
    analog.update(edits)
    if field is not None:
        row = analog if field in analog else discrete
        assert row[field] != value
        row[field] = value
    monkeypatch.setattr(mod, 'launch', fake_launch(1, dump()))
    tid = eng.start(cid, 'load_tags', patch_id=plan['patch_id'])['task_id']
    # Leave an observable change in the disposable tree, just as a real load would.
    (app / 'simulated-load.dat').write_bytes(b'changed')
    assert eng.status(tid)['status'] == 'verifying'
    result = eng.status(tid)
    if field is None:
        assert result['status'] == 'verified'
        assert eng.restore_backup(tid)['status'] == 'restored'
    else:
        assert result['status'] == 'rolled_back'
        assert any(item.get('field') == field for item in result['differences'])
    assert tree_digest(app) == original


@pytest.mark.parametrize('fault', ['none', 'partial', 'missing_baseline', 'missing_row', 'value_drift', 'payload_drift'])
def test_offline_export_requires_native_baseline_before_update(engineering, make_intouch_project, monkeypatch, fault):
    eng, cid = engineering
    app = eng.copy(cid)
    (app / 'tagname.x').write_bytes((make_intouch_project('17.3') / 'tagname.x').read_bytes())
    original = tree_digest(app)
    export = eng.start(cid, 'export_tags')
    assert export['execution_mode'] == 'offline'
    plan = eng.prepare_patch(export['task_id'], [
        dict(section='MemoryInt', name='TagB', fields={'Comment': 'Edited'})])
    assert eng.start(cid, 'test_tags', patch_id=plan['patch_id'])['status'] == 'verified'
    seen = []
    raw = Path(export['csv_path']).read_bytes()
    other = b':MemoryInt,Comment,InitialValue\r\nOther,Keep,1\r\n'
    assert b'Batch counter' in raw and b'TagA' in raw

    def launch(exe, parameters, cwd, allow_elevation):
        seen.append(exe.name)
        if exe.name == 'dbdump.exe':
            path = Path(parameters.split(',')[1])
            if len(seen) == 1:
                if fault != 'missing_baseline':
                    initial = raw + other
                    if fault == 'missing_row':
                        initial = initial.replace(b'TagA', b'Different')
                    if fault == 'value_drift':
                        initial = initial.replace(b'Batch counter', b'Different')
                    path.write_bytes(initial)
            else:
                rows = raw.replace(b'Batch counter', b'Edited')
                path.write_bytes(rows if fault == 'partial' else rows + other)
        return Finished(1)

    monkeypatch.setattr(mod, 'launch', launch)
    tid = eng.start(cid, 'load_tags', patch_id=plan['patch_id'])['task_id']
    if fault == 'payload_drift':
        (eng.ws.folder('tasks', tid) / 'changes.csv').write_bytes(b'changed')
    result = eng.status(tid)
    if fault in ('missing_baseline', 'missing_row', 'value_drift', 'payload_drift'):
        assert seen == ['dbdump.exe']
        assert result['status'] == 'rolled_back'
    else:
        assert result['status'] == 'running'
        assert eng.status(tid)['status'] == 'verifying'
        assert eng.status(tid)['status'] == ('verified' if fault == 'none' else 'rolled_back')
        assert seen == ['dbdump.exe', 'dbload.exe', 'dbdump.exe']
    assert tree_digest(app) == original
