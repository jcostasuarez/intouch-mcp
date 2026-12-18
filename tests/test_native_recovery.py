"""Crash containment on fake 17.3 processes, temporary trees and private profiles."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from intouch_mcp import engineering as mod, native, recovery, server, workspace as ws_module
from intouch_mcp.common import exclusive_file, read_json, tree_digest, write_json
from intouch_mcp.design import Screen
from intouch_mcp.engineering import Engineering
from intouch_mcp.workspace import Workspace
from test_engineering import Finished, _patch, _window_patch, engineering, fake_launch, fake_windowmaker  # noqa: F401
from test_workspace import workspace  # noqa: F401


@pytest.fixture(autouse=True)
def release_2017(monkeypatch):
    monkeypatch.setattr(native, 'intouch_release', lambda exe: '17.3')


def capabilities(ws):
    return asyncio.run(server.create_server(ws).call_tool('get_capabilities', {})).structured_content['native_safety']


def cycle(incident_id):
    return {'incident_id': incident_id,
            'history': [dict(alarm_id='one', event=event) for event in ('ALM', 'ACK', 'RTN')],
            'samples': [[0, 0, 1, 0], [1, 1, 0, 1], [1, 1, 1, 0], [0, 0, 1, 0]]}


@pytest.mark.parametrize('code', [2, 0xFFFFFFFF, -1, 0xC000041D, -1073741819, 0xC0000005])
def test_complete_dump_from_abnormal_exit_is_never_trusted(engineering, monkeypatch, code):
    eng, cid = engineering
    before = native.wonderware_ini().read_bytes()
    monkeypatch.setattr(mod, 'launch', fake_launch(code))
    tid = eng.start(cid, 'export_tags')['task_id']
    result = eng.status(tid)
    assert result['status'] == 'failed' and 'tags_sha256' not in result
    assert native.wonderware_ini().read_bytes() == before
    incident = result['native_incident']
    assert incident['exit_hex'] == f'0x{code & 0xffffffff:08X}'
    assert incident['program'] == 'dbdump.exe' and incident['task_id'] == tid
    assert str(eng.ws.root.parent) not in native._incident_path().read_text()
    assert Engineering(eng.ws).status(tid)['native_incident'] == incident
    with pytest.raises(ValueError, match='exported'):
        eng.tag_records(tid)
    assert capabilities(eng.ws)['incident'] == incident
    other = Workspace(eng.ws.root.parent / 'other', eng.ws.projects, eng.ws.wm_exe, offline_only=False)
    new = Engineering(other)
    fresh = new.copy_project(str(other.projects[0]))['copy_id']
    monkeypatch.setattr(mod, 'launch', lambda *a: pytest.fail('unexpected native restart'))
    with pytest.raises(ValueError, match='incident'):
        new.start(fresh, 'export_tags')
    with pytest.raises(ValueError, match='incident'):
        native.pin_application(new.copy(fresh), other.root / 'job.json', {})
    jid = other.prepare(other.save(Screen(title='Another'))['screen_id'], None)['job_id']
    with pytest.raises(ValueError, match='incident'):
        other.execute(jid)
    assert not (other.folder('jobs', jid) / 'app').exists()
    assert not (other.root / 'tasks').exists()
    assert native.wonderware_ini().read_bytes() == before
    monkeypatch.setattr(ws_module, 'running_intouch', lambda **k: [])
    recovery.recover(eng.ws, incident['incident_id'], confirmed=True)
    with pytest.raises(ValueError, match='fresh copy'):
        eng.start(cid, 'export_tags')
    monkeypatch.setattr(mod, 'launch', fake_launch(1))
    assert new.status(new.start(fresh, 'export_tags')['task_id'])['status'] == 'exported'


@pytest.mark.parametrize('failure', ['update', 'verify', 'lost_handle'])
def test_failed_update_requires_verified_restore_and_operator_review(engineering, monkeypatch, failure):
    eng, cid = engineering
    patch = _patch(eng, cid, monkeypatch)
    app = eng.copy(cid)
    before = tree_digest(app)
    calls = []

    def launch(exe, *args):
        calls.append(exe.name)
        if exe.name == 'dbload.exe':
            (app / 'partial.dat').write_bytes(b'unverified')
            return Finished(-1 if failure == 'update' else 1)
        return fake_launch(0xC0000005)(exe, *args)

    monkeypatch.setattr(mod, 'launch', launch)
    monkeypatch.setattr(ws_module, 'running_intouch', lambda **k: [])
    tid = eng.start(cid, 'load_tags', patch_id=patch)['task_id']
    if failure == 'verify':
        assert eng.status(tid)['status'] == 'verifying'
    if failure == 'lost_handle':
        eng = Engineering(eng.ws)
    result = eng.status(tid)
    incident = result['native_incident']
    iid = incident['incident_id']
    assert calls == (['dbload.exe', 'dbdump.exe'] if failure == 'verify' else ['dbload.exe'])
    assert result['app_directory']['restored']
    if failure == 'lost_handle':
        assert result['status'] == 'unknown_after_server_restart'
        with pytest.raises(ValueError, match='restore'):
            recovery.recover(eng.ws, iid, confirmed=True)
        preview = eng.restore_backup(tid)
        assert preview['status'] == 'confirmation_required'
        assert eng.restore_backup(tid, preview['expected_current_sha256'])['status'] == 'restored'
    else:
        assert result['status'] == 'rolled_back'
        assert (Path(result['failed_copy']) / 'partial.dat').is_file()
    assert tree_digest(app) == before
    with pytest.raises(ValueError, match='incident'):
        eng.discard_copy(cid)
    for target in (app, eng.ws.folder('tasks', tid) / 'backup'):
        (target / 'drift').write_bytes(b'changed')
        with pytest.raises(ValueError, match='fingerprints'):
            recovery.recover(eng.ws, iid, confirmed=True)
        (target / 'drift').unlink()
    assert recovery.recover(eng.ws, iid, confirmed=True)['status'] == 'cleared'
    assert tree_digest(app) == before
    assert eng.status(tid)['backup_reviewed']
    assert not native.native_safety()['blocked']


def test_marker_write_failure_keeps_profile_reserved(engineering, monkeypatch):
    eng, cid = engineering
    monkeypatch.setattr(mod, 'launch', fake_windowmaker(exit_code=0xC000041D))
    tid = eng.start(cid, 'window_report')['task_id']
    with monkeypatch.context() as m:
        def fail(*a):
            raise OSError('disk full')
        m.setattr(native, 'write_json', fail)
        with pytest.raises(OSError, match='disk full'):
            eng.status(tid)
    assert native.native_safety()['profile_reserved']
    assert native.read_app_directory() == str(eng.copy(cid))
    with pytest.raises(ValueError, match='Pending native operation'):
        native.pin_application(eng.copy(cid), eng.ws.root / 'another.json', {})
    result = Engineering(eng.ws).status(tid)
    assert result['status'] == 'unknown_after_server_restart'
    assert native.native_safety()['incident']['reason'] == 'lost_process_handle'
    assert result['app_directory']['restored']


def test_crash_after_complete_baseline_never_starts_dbload(engineering, make_intouch_project, monkeypatch):
    eng, cid = engineering
    app = eng.copy(cid)
    (app / 'tagname.x').write_bytes((make_intouch_project('17.3') / 'tagname.x').read_bytes())
    initial = tree_digest(app)
    export = eng.start(cid, 'export_tags')
    plan = eng.prepare_patch(export['task_id'], [
        dict(section='MemoryInt', name='TagB', fields={'Comment': 'Edited'})])
    assert eng.start(cid, 'test_tags', patch_id=plan['patch_id'])['status'] == 'verified'
    calls = []

    def launch(exe, parameters, *args):
        calls.append(exe.name)
        Path(parameters.split(',')[1]).write_bytes(Path(export['csv_path']).read_bytes())
        return Finished(0xC0000005)

    monkeypatch.setattr(mod, 'launch', launch)
    task = eng.start(cid, 'load_tags', patch_id=plan['patch_id'])
    assert task['reading_baseline']
    out = eng.status(task['task_id'])
    assert out['status'] == 'rolled_back' and out['native_incident']['program'] == 'dbdump.exe'
    assert calls == ['dbdump.exe'] and tree_digest(app) == initial


def test_edit_lock_after_clean_exit_prevents_switch_or_retry(engineering, monkeypatch):
    eng, cid = engineering
    app = eng.copy(cid)
    before = tree_digest(app)
    patch = _window_patch(eng, cid)
    monkeypatch.setattr(mod, 'launch', fake_windowmaker(' 1 Existing\n 2 New\n'))
    tid = eng.start(cid, 'window_changes', patch_id=patch['patch_id'])['task_id']
    lock = app / 'appedit.lok'
    lock.write_bytes(b'simulated lock')
    result = eng.status(tid)
    assert result['status'] == 'running' and 'ownership' in result['next_step']
    assert native.native_safety()['profile_reserved'] and result['native_incident']['reason'] == 'edit_lock_after_exit'
    assert lock.read_bytes() == b'simulated lock'
    assert tree_digest(eng.ws.folder('tasks', tid) / 'backup') == before
    # The simulated owner releases its own lock.
    lock.unlink()
    assert eng.status(tid)['status'] == 'rolled_back'
    assert tree_digest(app) == before and native.native_safety()['blocked']


def test_legacy_exit_rejects_matching_index(workspace, monkeypatch):
    def crash(exe, params, cwd, elevated):
        (cwd / 'ww_wdws.ndx').write_text(' 1 Extra\n')
        return Finished(0xC000041D)
    monkeypatch.setattr(ws_module, 'launch', crash)
    jid = workspace.prepare(workspace.save(Screen(title='Extra'))['screen_id'], None)['job_id']
    workspace.execute(jid)
    result = workspace.status(jid)
    assert result['status'] == 'import_failed' and result['app_directory']['restored']
    assert result['native_incident']['job_id'] == jid
    assert native.native_safety()['blocked']


def test_interrupted_import_status_resumes_after_journal_release(workspace, monkeypatch):
    monkeypatch.setattr(ws_module, 'launch', lambda *a: Finished(-1))
    jid = workspace.prepare(workspace.save(Screen(title='New'))['screen_id'], None)['job_id']
    before = native.wonderware_ini().read_bytes()
    workspace.execute(jid)

    def interrupt(info):
        native.restore_application(info)
        raise SystemExit('after release')

    with monkeypatch.context() as m:
        m.setattr(ws_module, 'restore_application', interrupt)
        with pytest.raises(SystemExit):
            workspace.status(jid)
    original = native.read_incident()
    restarted = Workspace(workspace.root, [], workspace.wm_exe, offline_only=False)
    result = restarted.status(jid)
    assert result['status'] == 'import_failed' and result['app_directory']['restored']
    assert native.read_incident() == original and native.wonderware_ini().read_bytes() == before


@pytest.mark.parametrize('code', [0, 2, -1, 0xC000041D, 0xC0000005])
def test_polled_viewer_uses_the_lab_exit_codes(workspace, monkeypatch, code):
    proc = Finished(None)
    monkeypatch.setattr(native, '_launch', lambda *a: proc)
    view = native.launch(Path('VIEW.EXE'), '', workspace.root)
    assert view.poll() is None and native.read_incident() is None
    proc.code = code
    assert view.poll() == code and view.returncode == code
    if code:
        incident = native.read_incident()
        assert incident['alarm_check_required'] and incident['program'] == 'view.exe'
        assert view.poll() == code and native.read_incident() == incident
        with pytest.raises(ValueError, match='incident'):
            native.launch(Path('view.exe'), '', workspace.root)
    else:
        assert native.read_incident() is None


@pytest.mark.parametrize('fault', ['frozen', 'missing', 'order', 'mixed', 'wrong_id', 'boolean', 'extra', 'missing_ack'])
def test_live_alarm_recovery_rejects_false_health(workspace, monkeypatch, fault):
    monkeypatch.setattr(ws_module, 'running_intouch', lambda **k: [])
    iid = recovery.report_viewer_failure('frozen')['incident_id']
    proof = cycle(iid)
    if fault == 'frozen':
        proof['samples'] = [[bit, 1, 0, 1] for bit in (0, 1, 1, 0)]
    elif fault == 'missing':
        proof['history'] = []
    elif fault == 'order':
        proof['history'].reverse()
    elif fault == 'mixed':
        proof['history'][1]['alarm_id'] = 'another'
    elif fault == 'wrong_id':
        proof['incident_id'] = '0' * 12
    elif fault == 'boolean':
        proof['samples'][0][1] = False
    elif fault == 'extra':
        proof['samples'].append([0, 0, 1, 0])
    else:
        proof['samples'][2] = proof['samples'][1]
    path = workspace.root / 'proof.json'
    write_json(path, proof)
    with pytest.raises(ValueError):
        recovery.recover(workspace, iid, confirmed=True, alarm_proof=path)
    assert native.read_incident()['incident_id'] == iid


def test_only_current_incident_with_clean_profile_and_no_clients_can_clear(workspace, monkeypatch):
    active = []

    def clients(*, include_logger):
        assert include_logger
        return active

    monkeypatch.setattr(ws_module, 'running_intouch', clients)
    old = recovery.report_viewer_failure('0xC000041D')['incident_id']
    iid = recovery.report_viewer_failure('frozen')['incident_id']
    proof = workspace.root / 'check.json'
    write_json(proof, cycle(iid))
    assert old != iid
    with pytest.raises(ValueError, match='matching'):
        recovery.recover(workspace, old, confirmed=True, alarm_proof=proof)
    with pytest.raises(ValueError, match='confirm'):
        recovery.recover(workspace, iid, confirmed=False, alarm_proof=proof)
    with pytest.raises(ValueError, match='proof'):
        recovery.recover(workspace, iid, confirmed=True)
    for process in ('wm.exe', 'view.exe', 'wwalmlogger.exe', 'almlogwiz.exe'):
        active[:] = [{'name': process, 'pid': 5}]
        with pytest.raises(ValueError, match='Close'):
            recovery.recover(workspace, iid, confirmed=True, alarm_proof=proof)
    active.clear()
    path, lock, journal = native._profile_paths()
    with exclusive_file(lock, 'other workspace'), pytest.raises(ValueError, match='busy'):
        recovery.recover(workspace, iid, confirmed=True, alarm_proof=proof)
    write_json(journal, {})
    with pytest.raises(ValueError, match='Pending'):
        recovery.recover(workspace, iid, confirmed=True, alarm_proof=proof)
    journal.unlink()
    before = path.read_bytes()
    native.write_app_directory('changed')
    with pytest.raises(ValueError, match='ApplicationDirectory'):
        recovery.recover(workspace, iid, confirmed=True, alarm_proof=proof)
    path.write_bytes(before)
    assert native.native_safety()['blocked']
    assert recovery.recover(workspace, iid, confirmed=True, alarm_proof=proof)['status'] == 'cleared'
    with pytest.raises(ValueError, match='matching'):
        recovery.recover(workspace, iid, confirmed=True, alarm_proof=proof)
    assert path.read_bytes() == before


@pytest.mark.parametrize('damage', ['empty', 'bad_json', 'altered', 'linked', 'oversize'])
def test_invalid_incident_fails_closed_but_offline_mode_is_independent(engineering, monkeypatch, damage):
    eng, cid = engineering
    iid = recovery.report_viewer_failure('-1')['incident_id']
    path = native._incident_path()
    if damage == 'linked':
        os.link(path, eng.ws.root / 'linked')
    elif damage == 'altered':
        write_json(path, {**read_json(path), 'alarm_check_required': False})
    else:
        path.write_bytes({'empty': b'', 'bad_json': b'{', 'oversize': b' ' * 9000}[damage])
    initial = path.read_bytes()
    assert capabilities(eng.ws)['blocked']
    with pytest.raises(ValueError):
        recovery.recover(eng.ws, iid, confirmed=True)
    with pytest.raises(ValueError):
        eng.start(cid, 'export_tags')
    assert path.read_bytes() == initial
    monkeypatch.setattr(native, 'wonderware_ini', lambda: pytest.fail('offline access to the profile'))
    offline = Workspace(eng.ws.root, eng.ws.projects, eng.ws.wm_exe)
    assert capabilities(offline)['profile_checked'] is False
    assert Engineering(offline).settings(cid, {'GridInterval': 12})['status'] == 'verified'


def test_interrupted_rollback_retains_incident_and_recovers(engineering, monkeypatch):
    eng, cid = engineering
    patch = _window_patch(eng, cid)
    app = eng.copy(cid)
    before = tree_digest(app)
    monkeypatch.setattr(mod, 'launch', fake_windowmaker(' 1 Existing\n 2 New\n', exit_code=-1))
    tid = eng.start(cid, 'window_changes', patch_id=patch['patch_id'])['task_id']
    rename = Path.rename

    def interrupt(path, dest):
        result = rename(path, dest)
        if path == app:
            raise SystemExit('interrupted')
        return result

    with monkeypatch.context() as m:
        m.setattr(Path, 'rename', interrupt)
        with pytest.raises(SystemExit):
            eng.status(tid)
    safety = native.native_safety()
    assert safety['blocked'] and safety['profile_reserved']
    result = Engineering(eng.ws).status(tid)
    assert result['status'] == 'rolled_back' and result['app_directory']['restored']
    assert tree_digest(app) == before
    assert result['native_incident'] == safety['incident'] == native.native_safety()['incident']


def test_running_intouch_logger_check_fails_closed(monkeypatch):
    monkeypatch.setattr(ws_module.os, 'name', 'nt')
    for data in (b'', b'unreadable', b'"view.exe","?"'):
        monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=data))
        with pytest.raises(ValueError, match='tasklist'):
            ws_module.running_intouch(include_logger=True)
    data = b'"WWAlmLogger.exe","4"\r\n"AlmLogWiz.exe","5"\r\n"AlarmMgr.exe","6"\r\n'
    assert ws_module.running_intouch() == []
    assert [p['pid'] for p in ws_module.running_intouch(include_logger=True)] == [4, 5]


def test_process_death_leaves_durable_incident_and_cli_rejects_offline(workspace, monkeypatch):
    env = dict(os.environ, PYTHONPATH=str(Path(mod.__file__).resolve().parents[1]))
    script = ('from intouch_mcp import recovery\nimport os\n'
              'recovery.report_viewer_failure("0xc0000005")\nos._exit(77)')
    command = [sys.executable, '-B']
    assert subprocess.run(command + ['-c', script], env=env, timeout=30).returncode == 77
    incident = capabilities(workspace)['incident']
    assert incident['program'] == 'view.exe' and incident['exit_hex'] == '0xC0000005'
    args = ['intouch-mcp', '--workspace', str(workspace.root), '--recover-native', incident['incident_id']]
    proof = workspace.root / 'proof.json'
    write_json(proof, cycle(incident['incident_id']))
    args.extend(['--confirm-lab-checks', '--alarm-proof', str(proof)])
    monkeypatch.setattr(sys, 'argv', args)
    with pytest.raises(SystemExit) as refused:
        server.main()
    assert refused.value.code == 2 and native.native_safety()['blocked']
    monkeypatch.setattr(ws_module, 'running_intouch', lambda **k: [])
    args.append('--allow-native')
    server.main()
    assert not native.native_safety()['blocked']
