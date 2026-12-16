"""Crash, isolation and integrity tests using only temporary projects and fake native tools."""
import os
from pathlib import Path

import pytest

from windowsmaker_mcp import engineering, native, winfiles
from windowsmaker_mcp.common import read_json, tree_digest, write_json
from windowsmaker_mcp.design import Screen
from windowsmaker_mcp.engineering import Engineering
from windowsmaker_mcp.workspace import Workspace
from test_engineering import engineering as short_engineering, fake_launch, _patch  # noqa: F401
from test_workspace import workspace  # noqa: F401


@pytest.fixture
def project(tmp_path, make_intouch_project, no_windowmaker):
    source = make_intouch_project('17.3')
    before = tree_digest(source)
    eng = Engineering(Workspace(tmp_path / 'ws', [source]))
    copy_id = eng.copy_project(str(source))['copy_id']
    yield eng, copy_id, eng.copy(copy_id)
    assert tree_digest(source) == before


def prepare(eng, copy_id):
    return eng.prepare_window_patch(copy_id, [{'action': 'delete', 'window': 'Detail'}])['patch_id']


def apply(eng, copy_id):
    return eng.start(copy_id, 'window_changes', patch_id=prepare(eng, copy_id))


def test_workspace_must_be_separate_before_any_mkdir(tmp_path):
    src = tmp_path / 'source'
    src.mkdir()
    for root, source in [(src, src), (src / 'nested', src), (tmp_path, src)]:
        with pytest.raises(ValueError, match='overlap'):
            Workspace(root, [source])
    assert not (src / 'nested').exists()


def test_recheck_links_and_copy_identity_before_writing_or_discarding(project):
    eng, copy_id, app = project
    other = app.parent / 'copy.json'
    marker = read_json(other)
    write_json(other, {**marker, 'project_path': str(eng.ws.projects[0])})
    with pytest.raises(ValueError, match='identity'):
        eng.settings(copy_id, {'GridInterval': 15})
    write_json(other, marker)
    (app / 'shared.ini').hardlink_to(eng.ws.projects[0] / 'INTOUCH.INI')
    with pytest.raises(ValueError, match='links'):
        eng.discard_copy(copy_id)
    assert app.is_dir()
    (app / 'shared.ini').unlink()


def test_simultaneous_servers_refuse_writes(project):
    eng, copy_id, app = project
    peer = Engineering(Workspace(eng.ws.root, eng.ws.projects))
    before = tree_digest(app)
    with eng.ws.exclusive(), pytest.raises(ValueError, match='busy'):
        peer.settings(copy_id, {'GridInterval': 15})
    assert tree_digest(app) == before
    peer.settings(copy_id, {'GridInterval': 15})


def test_stale_delete_blocked_even_if_index_unchanged(project):
    eng, copy_id, app = project
    patch_id = prepare(eng, copy_id)
    winfiles.edit_win_header(app / 'win00002.win', {'comment': 'Newer work'})
    before = tree_digest(app)
    with pytest.raises(ValueError, match='changed since preparation'):
        eng.start(copy_id, 'window_changes', patch_id=patch_id)
    assert tree_digest(app) == before
    assert not eng._tasks(copy_id)


def test_missing_plan_integrity_fails_closed(project):
    eng, copy_id, app = project
    patch_id = prepare(eng, copy_id)
    path = eng.ws.folder('patches', patch_id) / 'patch.json'
    plan = read_json(path)
    del plan['integrity_sha256']
    write_json(path, plan)
    with pytest.raises(ValueError, match='integrity'):
        eng.start(copy_id, 'window_changes', patch_id=patch_id)
    assert (app / 'win00002.win').exists()


def test_damaged_backup_never_replaces_good_copy(project):
    eng, copy_id, app = project
    task = apply(eng, copy_id)
    before = tree_digest(app)
    backup = eng.ws.folder('tasks', task['task_id']) / 'backup'
    (backup / 'win00002.win').write_bytes(b'')
    with pytest.raises(ValueError, match='integrity'):
        eng.restore_backup(task['task_id'])
    assert tree_digest(app) == before
    assert eng.status(task['task_id'])['status'] == 'verified'


def test_interrupted_edit_keeps_app_and_journal(project, monkeypatch):
    eng, copy_id, app = project
    before = tree_digest(app)

    def stop(candidate, changes):
        assert candidate != app
        (candidate / 'win00002.win').unlink()
        raise SystemExit('simulated interruption')

    monkeypatch.setattr(winfiles, 'apply_offline_window_ops', stop)
    with pytest.raises(SystemExit):
        apply(eng, copy_id)
    assert tree_digest(app) == before
    restarted = Engineering(eng.ws)
    task = restarted._tasks(copy_id)[0]
    assert task['status'] == 'staging'
    with pytest.raises(ValueError, match='Pending task'):
        restarted.discard_copy(copy_id)
    recovered = restarted.status(task['task_id'])
    assert recovered['status'] == 'failed' and recovered['rolled_back']
    assert tree_digest(app) == before


@pytest.mark.parametrize('after_switch', [False, True])
def test_restart_during_publication(project, monkeypatch, after_switch):
    eng, copy_id, app = project
    before = tree_digest(app)
    rename = Path.rename

    def interrupt(path, dest):
        if path.name == 'candidate' and dest == app:
            if after_switch:
                rename(path, dest)
            raise SystemExit('simulated interruption')
        return rename(path, dest)

    with monkeypatch.context() as m:
        m.setattr(Path, 'rename', interrupt)
        with pytest.raises(SystemExit):
            apply(eng, copy_id)
    restarted = Engineering(eng.ws)
    task = restarted._tasks(copy_id)[0]
    assert task['status'] == 'publishing'
    result = restarted.status(task['task_id'])
    assert result['recovered_after_restart']
    if after_switch:
        assert result['status'] == 'verified'
        assert not (app / 'win00002.win').exists()
        restarted.restore_backup(task['task_id'])
    else:
        assert result['status'] == 'failed'
    assert tree_digest(app) == before


def test_concurrent_external_edit_is_preserved(project, monkeypatch):
    eng, copy_id, app = project
    real = winfiles.apply_offline_window_ops

    def concurrent(candidate, changes):
        result = real(candidate, changes)
        (app / 'new-data.txt').write_bytes(b'Other work')
        return result

    monkeypatch.setattr(winfiles, 'apply_offline_window_ops', concurrent)
    result = apply(eng, copy_id)
    assert result['status'] == 'failed'
    assert (app / 'new-data.txt').read_bytes() == b'Other work'
    assert (app / 'win00002.win').is_file()


@pytest.mark.parametrize('key', ['RepositoryName=Shared', 'IDEManagedApp=3'])
def test_native_refuses_galaxy_including_legacy(short_engineering, monkeypatch, key):
    eng, copy_id = short_engineering
    app = eng.copy(copy_id)
    (app / 'INTOUCH.INI').write_text('[InTouch]\n' + key + '\n')
    previous = native.read_app_directory()
    monkeypatch.setattr(engineering, 'launch', lambda *a: pytest.fail('unexpected launch'))
    with pytest.raises(ValueError, match='Galaxy'):
        eng.start(copy_id, 'export_tags')
    screen = eng.ws.save(Screen(title='New'))
    job = eng.ws.prepare(screen['screen_id'], str(app))
    with pytest.raises(ValueError, match='Galaxy'):
        eng.ws.execute(job['job_id'])
    assert native.read_app_directory() == previous


@pytest.mark.parametrize('failure', ['missing', 'ignored'])
def test_no_native_launch_unless_pin_verified(short_engineering, monkeypatch, failure):
    eng, copy_id = short_engineering
    if failure == 'missing':
        native.wonderware_ini().unlink()
    else:
        monkeypatch.setattr(native, 'write_app_directory', lambda value: True)
    monkeypatch.setattr(engineering, 'launch', lambda *a: pytest.fail('unexpected launch'))
    with pytest.raises(ValueError, match='win.ini'):
        eng.start(copy_id, 'export_tags')


def test_stale_tag_export_cannot_be_loaded(short_engineering, monkeypatch):
    eng, copy_id = short_engineering
    monkeypatch.setattr(engineering, 'launch', fake_launch(1))
    task = eng.start(copy_id, 'export_tags')
    eng.status(task['task_id'])
    changes = [{'section': 'MemoryInt', 'name': 'Existing', 'fields': {'MaxValue': '99'}}]
    patch = eng.prepare_patch(task['task_id'], changes)
    (eng.copy(copy_id) / 'tagname.x').write_bytes(b'updated externally')
    monkeypatch.setattr(engineering, 'launch', lambda *a: pytest.fail('unexpected launch'))
    with pytest.raises(ValueError, match='export again'):
        eng.prepare_patch(task['task_id'], changes)
    with pytest.raises(ValueError, match='changed since preparation'):
        eng.start(copy_id, 'load_tags', patch_id=patch['patch_id'])


def test_unrelated_changes_fail_verification(project, monkeypatch):
    eng, copy_id, app = project
    before = tree_digest(app)
    real = winfiles.apply_offline_window_ops

    def faulty(candidate, changes):
        result = real(candidate, changes)
        (candidate / 'tagname.x').write_bytes(b'damage')
        return result

    monkeypatch.setattr(winfiles, 'apply_offline_window_ops', faulty)
    result = apply(eng, copy_id)
    assert result['status'] == 'verification_mismatch'
    assert result['unexpected_files'] == ['tagname.x']
    assert tree_digest(app) == before


def test_offline_only_blocks_native_even_if_configured(short_engineering, monkeypatch):
    eng, copy_id = short_engineering
    ws = Workspace(eng.ws.root, eng.ws.projects, eng.ws.wm_exe, offline_only=True)
    monkeypatch.setattr(engineering, 'launch', lambda *a: pytest.fail('unexpected launch'))
    previous = native.read_app_directory()
    with pytest.raises(ValueError, match='offline-only'):
        Engineering(ws).start(copy_id, 'export_tags', allow_elevation=True)
    screen = ws.save(Screen(title='Offline'))
    job = ws.prepare(screen['screen_id'], None)
    with pytest.raises(ValueError, match='offline-only'):
        ws.execute(job['job_id'], allow_elevation=True)
    assert native.read_app_directory() == previous


def test_interruption_inside_restore_preserves_current_copy_and_backup(project, monkeypatch):
    eng, copy_id, app = project
    original = tree_digest(app)
    task = apply(eng, copy_id)
    after = tree_digest(app)
    rename = Path.rename

    def interrupt(path, dest):
        if path.name.startswith('restore-') and dest == app:
            raise SystemExit('simulated interruption')
        return rename(path, dest)

    with monkeypatch.context() as m:
        m.setattr(Path, 'rename', interrupt)
        with pytest.raises(SystemExit):
            eng.restore_backup(task['task_id'])
    restarted = Engineering(eng.ws)
    assert restarted.status(task['task_id'])['restore_interrupted']
    assert tree_digest(app) == after
    restarted.restore_backup(task['task_id'])
    assert tree_digest(app) == original


def test_resume_interrupted_native_rollback(short_engineering, monkeypatch):
    eng, copy_id = short_engineering
    app = eng.copy(copy_id)
    before = tree_digest(app)
    previous = native.read_app_directory()
    patch = _patch(eng, copy_id, monkeypatch)
    monkeypatch.setattr(engineering, 'launch', fake_launch(0))
    task = eng.start(copy_id, 'load_tags', patch_id=patch)
    (app / 'tagname.x').write_bytes(b'partial DBLoad')
    rename = Path.rename

    def interrupt(path, dest):
        if path.name.startswith('restoring-') and dest == app:
            raise SystemExit('simulated interruption')
        return rename(path, dest)

    with monkeypatch.context() as m:
        m.setattr(Path, 'rename', interrupt)
        with pytest.raises(SystemExit):
            eng.status(task['task_id'])
    restarted = Engineering(eng.ws)
    result = restarted.status(task['task_id'])
    assert result['status'] == 'rolled_back' and result['recovered_after_restart']
    assert tree_digest(app) == before
    assert native.read_app_directory() == previous


def test_redirected_copy_cannot_edit_its_source(project):
    eng, copy_id, app = project
    source = eng.ws.projects[0]
    app.rename(app.with_name('saved_app'))
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(source), str(app))
    else:
        app.symlink_to(source, target_is_directory=True)
    with pytest.raises(ValueError, match='Unsafe workspace path|filesystem link'):
        eng.settings(copy_id, {'GridInterval': 15})
    with pytest.raises(ValueError, match='Unsafe workspace path|filesystem link'):
        eng.discard_copy(copy_id)
    assert (app.parent / 'saved_app').is_dir()
