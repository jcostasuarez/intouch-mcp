"""Regression checks for the reliability review. All project and profile paths are temporary."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from windowsmaker_mcp import common, engineering as mod, native, winbuilder
from windowsmaker_mcp.common import read_json, tree_digest, write_json
from windowsmaker_mcp.design import Screen
from windowsmaker_mcp.engineering import Engineering
from windowsmaker_mcp.workspace import Workspace
from test_engineering import engineering as short_engineering, fake_launch  # noqa: F401
from test_workspace import workspace  # noqa: F401


@pytest.fixture(params=['10.5', '10.6', '17.3'])
def offline(request, tmp_path, make_intouch_project, no_windowmaker):
    src = make_intouch_project(request.param)
    original = tree_digest(src)
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    yield eng, cid, eng.copy(cid)
    assert tree_digest(src) == original


def change(eng, cid, **spec):
    plan = eng.prepare_window_patch(cid, [spec])
    return eng.start(cid, 'window_changes', patch_id=plan['patch_id'])


@pytest.mark.parametrize('row', [b'   1 Alias', b'   3 main', b'BAD-ROW 3 Other'])
def test_invalid_index_blocks_rewrite(offline, row):
    eng, cid, app = offline
    ndx = app / 'ww_wdws.ndx'
    ndx.write_bytes(ndx.read_bytes() + row + b'\r\n')
    before = tree_digest(app)
    report = eng.start(cid, 'window_report')
    assert report['status'] == 'partial' and report['errors']
    with pytest.raises(ValueError, match='ww_wdws.ndx'):
        change(eng, cid, action='delete', window='Alias' if b'Alias' in row else 'Detail')
    assert tree_digest(app) == before


@pytest.mark.parametrize('damage', ['missing', 'truncated', 'missing_eof'])
def test_partial_diagnostic_cannot_authorize_writes(offline, damage):
    eng, cid, app = offline
    path = app / 'win00001.win'
    if damage == 'missing':
        path.unlink()
        assert {'window': 'Main', 'file': path.name, 'change': 'file_missing'} in eng.compare_copy(cid)['windows']
    else:
        path.write_bytes(path.read_bytes()[:12 if damage == 'truncated' else -12])
    before = tree_digest(app)
    report = eng.start(cid, 'window_report')
    assert report['status'] == 'partial' and report['errors'][0]['file'] == path.name
    assert eng.window_report(report['task_id'], window='Detail')['status'] == 'partial'
    with pytest.raises(ValueError, match='report'):
        eng.prepare_object_patch(cid, report['task_id'], [dict(window='Detail', action='delete_object', index=0)])
    with pytest.raises(ValueError):
        change(eng, cid, action='delete', window='Detail')
    assert tree_digest(app) == before


@pytest.mark.parametrize('fault', ['omit', 'move', 'color'])
def test_bad_generated_object_never_published(offline, monkeypatch, fault):
    eng, cid, app = offline
    before = tree_digest(app)
    sid = eng.ws.save(Screen(title='Extra', objects=[
        dict(id='box', kind='rectangle', x=20, y=30, width=40, height=50)]))['screen_id']
    real = winbuilder.create_window_offline

    def defective(path, spec, **kwargs):
        update = {'x': 123} if fault == 'move' else {'fill': '#ABCDEF'}
        objects = [] if fault == 'omit' else [spec.objects[0].model_copy(update=update)]
        return real(path, spec.model_copy(update={'objects': objects}), **kwargs)

    monkeypatch.setattr(winbuilder, 'create_window_offline', defective)
    task = change(eng, cid, action='create', screen_id=sid)
    assert task['status'] == 'verification_mismatch' and task['rolled_back']
    assert tree_digest(app) == before


def test_late_write_reverts_publish_and_preserves_evidence(offline, monkeypatch):
    eng, cid, app = offline
    original = tree_digest(app)
    switch = eng._switch_app

    def corrupt(target, candidate, previous, expected):
        (candidate / 'win00002.win').write_bytes(b'')
        switch(target, candidate, previous, expected)

    monkeypatch.setattr(eng, '_switch_app', corrupt)
    task = change(eng, cid, action='update_properties', window='Main', properties={'comment': 'changed'})
    assert task['status'] == 'failed' and task['rolled_back']
    assert Path(task['failed_copy'], 'win00002.win').stat().st_size == 0
    assert tree_digest(app) == original


def test_mixed_versions_rejected(offline):
    eng, cid, app = offline
    version = b'10.5.000' if (app / 'app.ver').read_bytes().startswith(b'17') else b'17.3.000'
    (app / 'app.ver').write_bytes(version + b'\r\n')
    (app / 'vers_res.inf').write_bytes(version + b'\r\n1024\r\n768\r\n')
    before = tree_digest(app)
    sid = eng.ws.save(Screen(title='Extra'))['screen_id']
    with pytest.raises(ValueError, match='Conflicting'):
        change(eng, cid, action='create', screen_id=sid)
    assert tree_digest(app) == before


def test_ambiguous_tags_not_resolved(offline):
    eng, cid, app = offline
    path = app / 'tagname.x'
    data = bytearray(path.read_bytes())
    data[1536:1540] = b'TagA'
    path.write_bytes(data)
    report = eng.start(cid, 'export_tags')
    assert report['status'] == 'failed' and 'Ambiguous' in report['error']
    assert not mod._field_matches('Comment', 'Pump', 'pump')


def test_cold_index_never_skips_unreadable_tasks(offline):
    eng, cid, app = offline
    for i in range(40):
        folder = eng.ws.folder('tasks', f'{i:012x}')
        folder.mkdir(parents=True)
        task = {'task_id': folder.name, 'sequence': i, 'status': 'verified',
                'operation': 'window_report', 'copy_id': 'f' * 12}
        eng._register_task(folder, task)
        write_json(folder / 'task.json', task)
    (folder / 'owner.json').write_bytes(b'{')
    fresh = Engineering(eng.ws)
    before = tree_digest(app)
    with pytest.raises(ValueError, match='Cannot verify task'):
        fresh.settings(cid, {'GridInterval': 12})
    assert tree_digest(app) == before
    errors = fresh.list_copies()['task_errors']
    assert len(errors) == 1 and errors[0]['task_id'] == folder.name


def test_bad_task_isolated_after_restart(offline):
    eng, cid, app = offline
    other = eng.copy_project(str(eng.ws.projects[0]))['copy_id']
    task = eng.start(other, 'window_report')
    (eng.ws.folder('tasks', task['task_id']) / 'task.json').write_bytes(b'{')
    fresh = Engineering(eng.ws)
    assert fresh.list_copies()['task_errors'][0]['copy_id'] == other
    with pytest.raises(ValueError, match='Cannot verify task'):
        fresh.settings(other, {'GridInterval': 15})
    fresh.settings(cid, {'GridInterval': 15})
    assert fresh.start(cid, 'window_report')['status'] == 'verified'


@pytest.mark.parametrize('name', ['owner.json', 'task.json'])
def test_history_scan_refuses_shared_records(offline, name):
    eng, cid, app = offline
    task = eng.start(cid, 'window_report')
    folder = eng.ws.folder('tasks', task['task_id'])
    before = tree_digest(app)
    link = eng.ws.root / 'other.json'
    link.hardlink_to(folder / name)
    try:
        for server in (eng, Engineering(eng.ws)):
            with pytest.raises(ValueError, match='filesystem link'):
                server.settings(cid, {'GridInterval': 12})
            with pytest.raises(ValueError, match='filesystem link'):
                server.status(task['task_id'])
        assert tree_digest(app) == before
    finally:
        link.unlink()


def test_undo_requires_immutable_binding(offline):
    eng, cid, app = offline
    task = change(eng, cid, action='rename', window='Detail', new_name='Detail2')
    other = eng.copy_project(str(eng.ws.projects[0]))['copy_id']
    other_app = eng.copy(other)
    (other_app / 'extra.dat').write_bytes(b'other work')
    before = tree_digest(other_app), tree_digest(app)
    record = eng.ws.folder('tasks', task['task_id']) / 'task.json'
    write_json(record, {**read_json(record), 'copy_id': other})
    with pytest.raises(ValueError, match='binding'):
        Engineering(eng.ws).restore_backup(task['task_id'])
    assert before == (tree_digest(other_app), tree_digest(app))


def test_undo_preview_expires_and_preserves_displaced_files(offline):
    eng, cid, app = offline
    original = tree_digest(app)
    task = change(eng, cid, action='delete', window='Detail')['task_id']
    extra = app / 'later.dat'
    extra.write_bytes(b'v1')
    preview = eng.restore_backup(task)
    assert preview['status'] == 'confirmation_required' and extra.name in preview['files_affected']
    extra.write_bytes(b'v2')
    with pytest.raises(ValueError, match='preview'):
        eng.restore_backup(task, preview['expected_current_sha256'])
    preview = eng.restore_backup(task)
    undo = eng.restore_backup(task, preview['expected_current_sha256'])
    assert tree_digest(app) == original
    assert (Path(undo['replaced_copy']) / extra.name).read_bytes() == b'v2'


def test_incomplete_copy_visible_and_space_checked(offline, monkeypatch):
    eng, cid, app = offline
    src = eng.ws.projects[0]

    def fail(source, dest, **kwargs):
        dest.mkdir()
        (dest / 'partial.dat').write_bytes(b'partial')
        raise OSError('disk full')

    monkeypatch.setattr(common.shutil, 'copytree', fail)
    with pytest.raises(OSError, match='disk full'):
        eng.copy_project(str(src))
    listing = eng.list_copies()
    assert len(listing['copies']) == len(listing['incomplete_copies']) == 1
    monkeypatch.setattr(common.shutil, 'disk_usage', lambda path: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match='Insufficient space'):
        eng.copy_project(str(src))


def test_report_reads_one_detail_after_publish(offline, monkeypatch):
    eng, cid, app = offline
    initial = eng.start(cid, 'window_report')
    plan = eng.prepare_object_patch(cid, initial['task_id'], [
        dict(window='Main', action='move_resize_object', index=0, dx=10)])
    task = eng.start(cid, 'object_changes', patch_id=plan['patch_id'])
    assert task['status'] == 'verified'
    report = eng.ws.folder('tasks', task['task_id']) / 'report'
    index = read_json(report / 'report.json')
    assert index['app'] == str(app) and index['window_digest'] == mod.objs.window_digest(app)
    assert index['schema_version'] == 2 and 'objects' not in index['windows'][0]
    detail = report / index['windows_by_title']['Main']
    assert read_json(detail)['objects']
    opened = []

    def tracked(path):
        opened.append(path)
        return read_json(path)

    monkeypatch.setattr(mod, 'read_json', tracked)
    assert len(eng.window_report(task['task_id'], 'Main', limit=1)['objects']) == 1
    assert detail in opened and report / 'report.json' not in opened


def test_invalid_tags_cannot_launch_update(short_engineering, make_intouch_project, monkeypatch):
    eng, cid = short_engineering
    path = eng.copy(cid) / 'tagname.x'
    path.write_bytes((make_intouch_project('17.3') / 'tagname.x').read_bytes())
    monkeypatch.setattr(mod, 'launch', lambda *a: pytest.fail('unexpected native launch'))
    exp = eng.start(cid, 'export_tags')
    pid = eng.prepare_patch(exp['task_id'], [
        dict(name='TagB', section='MemoryInt', fields={'MinValue': '200', 'MaxValue': '100'})])['patch_id']
    check = eng.start(cid, 'test_tags', patch_id=pid)
    assert check['status'] == 'failed'
    with pytest.raises(ValueError, match='test_tag_changes'):
        eng.start(cid, 'load_tags', patch_id=pid)


def test_reads_never_advance_native_jobs(short_engineering, monkeypatch):
    eng, cid = short_engineering
    monkeypatch.setattr(mod, 'launch', fake_launch(1))
    export = eng.start(cid, 'export_tags')
    eng.status(export['task_id'])
    pid = eng.prepare_patch(export['task_id'], [
        dict(name='Existing', section='MemoryInt', fields={'MaxValue': '100'})])['patch_id']
    with pytest.raises(ValueError, match='test_tag_changes'):
        eng.start(cid, 'load_tags', patch_id=pid)
    test = eng.start(cid, 'test_tags', patch_id=pid)
    eng.status(test['task_id'])
    task = eng.start(cid, 'load_tags', patch_id=pid)
    monkeypatch.setattr(mod, 'launch', lambda *a: pytest.fail('read started DBDump'))
    for fn in (eng.tag_records, eng.window_report):
        with pytest.raises(ValueError):
            fn(task['task_id'])
    assert eng._task_snapshot(task['task_id'])['status'] == 'running'
    monkeypatch.setattr(mod, 'launch', fake_launch(1))
    assert eng.status(task['task_id'])['status'] == 'verifying'
    assert eng.status(task['task_id'])['status'] == 'verified'


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('crash', [False, True])
def test_redirect_recovery_shortly_after_write(short_engineering, monkeypatch, legacy, crash):
    eng, cid = short_engineering
    before = native.read_app_directory()
    journal = native.wonderware_ini().with_name('.windowmaker-mcp.json')

    def fail(*_args):
        assert journal.is_file()
        if crash:
            raise SystemExit('interrupted')
        raise OSError('read failed')

    monkeypatch.setattr(native, 'require_pinned_application', fail)
    monkeypatch.setattr(mod, 'launch', lambda *a: pytest.fail('unexpected launch'))
    if legacy:
        sid = eng.ws.save(Screen(title='Extra'))['screen_id']
        jid = eng.ws.prepare(sid, None)['job_id']
    with pytest.raises(SystemExit if crash else OSError):
        if legacy:
            eng.ws.execute(jid)
        else:
            eng.start(cid, 'export_tags')
    if crash:
        assert journal.is_file()
        if legacy:
            recovered = eng.ws.status(jid)
        else:
            task, = eng._tasks(cid)
            recovered = Engineering(eng.ws).status(task['task_id'])
        assert recovered['recovered_after_restart'] and recovered['status'] == 'launch_failed'
    assert native.read_app_directory() == before
    assert not journal.exists()


def test_shared_profile_serializes_two_workspaces(short_engineering, monkeypatch):
    eng, cid = short_engineering
    other = Engineering(Workspace(eng.ws.root.parent / 'other', eng.ws.projects, eng.ws.wm_exe))
    other_id = other.copy_project(str(eng.ws.projects[0]))['copy_id']
    before = native.read_app_directory()
    monkeypatch.setattr(mod, 'launch', fake_launch(1))
    first = eng.start(cid, 'export_tags')
    with pytest.raises(ValueError, match='Pending native operation'):
        other.start(other_id, 'export_tags')
    assert native.read_app_directory() == str(eng.copy(cid))
    eng.status(first['task_id'])
    second = other.start(other_id, 'export_tags')
    other.status(second['task_id'])
    assert native.read_app_directory() == before
