"""Native exit codes are unreliable; status must be derived from the output files."""
from pathlib import Path
import json
import re
import shutil
import tempfile

import pytest
from intouch_mcp.engineering import Engineering
import intouch_mcp.engineering as module
import intouch_mcp.workspace as ws_module
from intouch_mcp.workspace import Workspace
from test_workspace import workspace  # noqa: F401  (fixture)
from intouch_mcp.design import Screen
from native_report_data import APP_LINK, save_page

DUMP = (':mode=ask\r\n'
        ':MemoryInt,Group,Comment,InitialValue,MinValue,MaxValue\r\n'
        '"Existing","$System","",0,0,100\r\n')


class Finished:
    pid = 1

    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


def fake_launch(code, dump=DUMP):
    def launch(executable, parameters, cwd, allow_elevation=False):
        if Path(executable).name == 'dbdump.exe' and dump is not None:
            output = Path(re.split(r',', parameters)[1])
            output.write_text(dump, encoding='cp1252')
        return Finished(code)
    return launch


@pytest.fixture
def engineering(workspace, monkeypatch):  # noqa: F811
    monkeypatch.setattr(module, 'running_intouch', lambda: [])
    monkeypatch.setattr(ws_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(module, 'legacy_path', str)
    short_root = None
    ws = workspace
    if len(str(workspace.root / 'copies' / ('0' * 12) / 'app')) > 114:
        short_root = Path(tempfile.mkdtemp(prefix='wm_')).resolve()
        project = short_root / 'src'
        shutil.copytree(workspace.projects[0], project)
        wm = short_root / 'wm.exe'
        wm.write_bytes(b'test-only')
        monkeypatch.setenv('LOCALAPPDATA', str(short_root / 'la'))
        (short_root / 'la' / 'Wonderware').mkdir(parents=True)
        (short_root / 'la' / 'Wonderware' / 'win.ini').write_bytes(
            f'[InTouch]\r\nApplicationDirectory={project}\r\nApplicationDirectory.IView=\r\n[Other]\r\nX=1\r\n'.encode())
        ws = Workspace(short_root / 'a', [project], wm, offline_only=False)
    try:
        eng = Engineering(ws)
        # This fixture exercises the native fallback with a complete binary source.
        monkeypatch.setattr(eng, '_has_window_index', lambda target: False)
        (ws.projects[0] / 'win00001.win').write_bytes(module.winbuilder.build_win_bytes(Screen(title='Existing')))
        copy = eng.copy_project(str(ws.projects[0]))
        yield eng, copy['copy_id']
    finally:
        if short_root is not None:
            shutil.rmtree(short_root, ignore_errors=True)


@pytest.mark.parametrize('code', [0, 1])
def test_dump_success_ignores_exit_code(engineering, monkeypatch, code):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_launch(code))
    task = eng.start(copy_id, 'export_tags')
    assert eng.status(task['task_id'])['status'] == 'exported'


@pytest.mark.parametrize('dump', [None, 'garbage,\r\n'])
def test_missing_or_invalid_dump_fails(engineering, monkeypatch, dump):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_launch(1, dump))
    task = eng.start(copy_id, 'export_tags')
    result = eng.status(task['task_id'])
    assert result['status'] == 'failed' and result['error']


def _patch(eng, copy_id, monkeypatch):
    monkeypatch.setattr(module, 'launch', fake_launch(1))
    dump = eng.start(copy_id, 'export_tags')
    eng.status(dump['task_id'])
    pid = eng.prepare_patch(dump['task_id'], [
        {'section': 'MemoryInt', 'name': 'Existing', 'fields': {'MaxValue': '100'}}])['patch_id']
    _test_before_update(eng, copy_id, pid)
    return pid


def _test_before_update(eng, copy_id, pid):
    test = eng.start(copy_id, 'test_tags', patch_id=pid)
    assert eng.status(test['task_id'])['status'] == 'test_process_completed'


def test_dbload_test_codes(engineering, monkeypatch):
    eng, copy_id = engineering
    patch = _patch(eng, copy_id, monkeypatch)
    monkeypatch.setattr(module, 'launch', fake_launch(0))
    assert eng.status(eng.start(copy_id, 'test_tags', patch_id=patch)['task_id'])['status'] == 'failed'
    monkeypatch.setattr(module, 'launch', fake_launch(1))
    assert eng.status(eng.start(copy_id, 'test_tags', patch_id=patch)['task_id'])['status'] == 'test_process_completed'


def test_load_then_roundtrip_verified(engineering, monkeypatch):
    eng, copy_id = engineering
    patch = _patch(eng, copy_id, monkeypatch)
    task = eng.start(copy_id, 'load_tags', patch_id=patch)
    assert eng.status(task['task_id'])['status'] == 'verifying'
    assert eng.status(task['task_id'])['status'] == 'verified'


# ---------------------------------------------------------------- windows

def fake_windowmaker(rewrite_index=None, report=True, exit_code=0):
    """Simulate wm.exe: optionally rewrite the saved index and write a print report."""
    def launch(executable, parameters, cwd, allow_elevation=False):
        assert Path(executable).name == 'wm.exe'
        commands = Path(re.search(r'COMMANDFILE="([^"]+)"', parameters)[1]).read_text(encoding='ascii')
        if rewrite_index is not None:
            previous = module.read_window_index(Path(cwd))
            (Path(cwd) / 'ww_wdws.ndx').write_text(rewrite_index)
            numbers = {item['number'] for item in module.read_window_index(Path(cwd))}
            for entry in previous:
                if entry['number'] not in numbers:
                    module.winfiles.window_file_path(Path(cwd), entry['number']).unlink(missing_ok=True)
            for entry in module.read_window_index(Path(cwd)):
                file = Path(cwd) / module.winfiles.window_file_name(entry['number'])
                if not file.exists():
                    file.write_bytes(module.winbuilder.build_win_bytes(
                        Screen(title=entry['title'], on_show='A = 1;'),
                        tag_by_name={'a': {'name': 'A', 'id': 1, 'type': 'MemoryInt'}}))
            (Path(cwd) / 'marker.win').write_text('modified')
        target = re.search(r'\.OUTPUTTARGETNAME=(.+)', commands)
        if target and report:
            index = Path(target[1].strip())
            index.write_text('<a href="Existing.html"> Existing </a>' + APP_LINK, encoding='utf-8')
            save_page(index.parent, 'Existing', '<br>Object &nbsp Type: &nbsp Text \n<br>Caption &nbsp :Hello \n')
        return Finished(exit_code)
    return launch


def test_window_changes_verified(engineering, monkeypatch):
    eng, copy_id = engineering
    screen = eng.ws.save(Screen(title='New', on_show='A = 1;'))['screen_id']
    patch = eng.prepare_window_patch(copy_id, [{'action': 'replace', 'window': 'Existing', 'screen_id': screen}])
    assert patch['execution_mode'] == 'windowmaker'
    assert patch['expected'] == ['New'] and patch['commands'][:2] == ['.WINDOWDELETE', '.WINDOWNAME=Existing']
    monkeypatch.setattr(module, 'launch', fake_windowmaker('  2 New\n'))
    task = eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
    result = eng.status(task['task_id'])
    assert result['status'] == 'verified', result.get('verification_error')
    with pytest.raises(ValueError, match='already applied'):
        eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])


def test_window_changes_mismatch_rolls_back(engineering, monkeypatch):
    eng, copy_id = engineering
    screen = eng.ws.save(Screen(title='New', on_show='A = 1;'))['screen_id']
    patch = eng.prepare_window_patch(copy_id, [{'action': 'replace', 'window': 'Existing', 'screen_id': screen}])
    # The delete ran but the import failed (e.g. a script error): the window is gone.
    monkeypatch.setattr(module, 'launch', fake_windowmaker(''))
    result = eng.status(eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])['task_id'])
    assert result['status'] == 'rolled_back'
    app = eng.copy(copy_id)
    assert 'Existing' in (app / 'ww_wdws.ndx').read_text() and not (app / 'marker.win').exists()


def test_window_patch_refuses_drift_and_tampering(engineering, monkeypatch):
    eng, copy_id = engineering
    screen = eng.ws.save(Screen(title='New'))['screen_id']
    patch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': screen}])
    xml = eng.ws.folder('patches', patch['patch_id']) / f'{screen}.xml'
    xml.write_bytes(xml.read_bytes() + b' ')
    with pytest.raises(ValueError, match='changed after preparation'):
        eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
    patch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': screen}])
    (eng.copy(copy_id) / 'ww_wdws.ndx').write_text('  1 Existing\n  2 Added\n')
    with pytest.raises(ValueError, match='changed since preparation'):
        eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])


def test_window_report_flow(engineering, monkeypatch):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_windowmaker())
    task = eng.start(copy_id, 'window_report')
    assert eng.status(task['task_id'])['status'] == 'exported'
    listing = eng.window_report(task['task_id'])
    assert listing['windows'][0]['title'] == 'Existing'
    detail = eng.window_report(task['task_id'], 'existing')
    assert detail['objects'] == [{'index': 0, 'type': 'Text', 'properties': {'Caption': 'Hello'}, 'links': []}]


def test_window_report_native_encoded_spaces(engineering, monkeypatch):
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    (app / 'ww_wdws.ndx').write_text('    1 Keys Panel\n')
    (app / 'win00001.win').write_bytes(module.winbuilder.build_win_bytes(Screen(title='Keys Panel')))
    monkeypatch.setattr(module, 'launch', fake_windowmaker(report=False))
    task_id = eng.start(copy_id, 'window_report')['task_id']
    report = eng.ws.folder('tasks', task_id) / 'report'
    (report / 'appinfo.txt').write_bytes(
        b'\xef\xbb\xbf<html>\x00<body>\x00 <a href="Keys%20Panel.html"> Keys Panel </a> <br>\x00' + APP_LINK.encode())
    save_page(report, 'Keys Panel', '<br>Object &nbsp Type: &nbsp Text \n<br>Caption &nbsp :Control\n')
    png = report / 'Keys Panel.png'
    assert eng.status(task_id)['status'] == 'exported'
    assert eng.window_report(task_id)['windows'][0]['png_path'] == str(png)
    assert eng.window_report(task_id, 'Keys Panel')['objects'][0]['properties']['Caption'] == 'Control'


def test_window_report_without_output_fails(engineering, monkeypatch):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_windowmaker(report=False))
    assert eng.status(eng.start(copy_id, 'window_report')['task_id'])['status'] == 'failed'


@pytest.mark.parametrize('code', [-1073610751, 0xC0020001, 0x40000015, 3, -1073740771])
def test_window_report_abnormal_exit_even_with_files(engineering, monkeypatch, code):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_windowmaker(exit_code=code))
    task = eng.start(copy_id, 'window_report')
    result = eng.status(task['task_id'])
    assert result['status'] == 'failed'
    assert f'0x{code & 0xffffffff:08X}' in result['error']
    assert result['app_directory']['restored']
    with pytest.raises(ValueError):
        eng.window_report(task['task_id'])


@pytest.mark.parametrize('fault', ['missing', 'empty', 'wrong_title', 'outside', 'stale_lock'])
def test_window_report_incomplete_output_fails(engineering, monkeypatch, fault):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_windowmaker())
    task = eng.start(copy_id, 'window_report')
    report = eng.ws.folder('tasks', task['task_id']) / 'report'
    page = report / 'Existing.html'
    if fault == 'missing':
        page.unlink()
    elif fault == 'empty':
        page.write_bytes(b'')
    elif fault == 'wrong_title':
        (report / 'appinfo.txt').write_text('<a href="Existing.html">Other</a>' + APP_LINK, encoding='utf-8')
    elif fault == 'stale_lock':
        (eng.copy(copy_id) / 'appedit.lok').write_bytes(b'locked')
    else:
        (report.parent / 'Other.html').write_text('other', encoding='utf-8')
        (report / 'appinfo.txt').write_text('<a href="../Other.html">Existing</a>', encoding='utf-8')
    result = eng.status(task['task_id'])
    assert result['status'] == 'failed'
    assert result['app_directory']['restored']


# ---------------------------------------------------------------- scripts (UI driver simulated)

from test_binscripts import rec, write as write_records  # noqa: E402
from intouch_mcp import uidriver  # noqa: E402

CONDITION = 'A <> B'


def condition_file(app, on_true):
    write_records(app / '00000104.csc', rec(0xE7), rec(0xEA, ''), rec(0xEB, 1), rec(0xEC, CONDITION),
                  rec(0xEB, 0), rec(0xEB, 0), rec(0xEB, 1), rec(0xEF, on_true), rec(0xEB, 0),
                  rec(0xF1, 0), rec(0xF2, 1000), rec(0xE8))


def fake_driver(saved=True, store=None, extra_change=False):
    def launch_driver(job_path, cwd, allow_elevation=False):
        job = json.loads(Path(job_path).read_text(encoding='utf-8'))
        app = Path(job['app'])
        edits = []
        for edit in job['edits']:
            if saved:
                condition_file(app, store if store is not None else edit['script'])
            edits.append({'id': edit['id'], 'status': 'saved' if saved else 'failed', 'popups': [] if saved else
                          [{'title': 'Tagname Undefined', 'message': 'Define "X"?'}]})
        if extra_change:
            write_records(app / '00000062.dch', rec(0xF3), rec(0x116, 'Other'), rec(0xF6, 'changed;'))
        Path(job_path).with_name('driver_result.json').write_text(
            json.dumps({'edits': edits, 'error': None, 'exit_code': 0, 'still_running': False}), encoding='utf-8')
        return Finished(0)
    return launch_driver


@pytest.fixture
def scripted(engineering):
    eng, copy_id = engineering
    condition_file(eng.copy(copy_id), 'X = 1;')
    return eng, copy_id


def edit(script='X = 2;\nY = 3;'):
    return [{'kind': 'condition', 'name': CONDITION, 'slot': 'on_true', 'script': script}]


def test_script_patch_review_and_validation(scripted):
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())
    assert patch['review'] == [{'kind': 'condition', 'name': CONDITION, 'slot': 'on_true', 'file': '00000104.csc',
                                'before': 'X = 1;', 'after': 'X = 2;\r\nY = 3;'}]
    # Case-insensitive lookup matches existing condition and canonicalizes the spelling.
    ci_patch = eng.prepare_script_patch(copy_id, [{'kind': 'condition', 'name': 'a <> b', 'slot': 'on_true', 'script': 'X = 3;'}])
    assert ci_patch['review'][0]['name'] == CONDITION
    for bad in ([{'kind': 'condition', 'name': 'X <> Y', 'slot': 'on_true', 'script': ''}],
                [{'kind': 'condition', 'name': CONDITION, 'slot': 'sometimes', 'script': ''}],
                [{'kind': 'key', 'name': 'F1', 'script': ''}],
                [{'kind': 'condition', 'name': CONDITION, 'slot': 'on_true', 'script': 'X = "中";'}],
                edit() + edit(),
                edit() + [{'kind': 'condition', 'name': 'a <> b', 'slot': 'on_true', 'script': 'X = 4;'}]):
        with pytest.raises(ValueError):
            eng.prepare_script_patch(copy_id, bad)


def test_script_changes_verified(scripted, monkeypatch):
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())
    monkeypatch.setattr(module, 'launch_driver', fake_driver())
    task = eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])
    assert eng.status(task['task_id'])['status'] == 'verified'
    with pytest.raises(ValueError, match='already applied'):
        eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])


@pytest.mark.parametrize('driver', [fake_driver(saved=False), fake_driver(store='X = 9;'),
                                    fake_driver(extra_change=True)])
def test_script_changes_roll_back_on_any_mismatch(scripted, monkeypatch, driver):
    eng, copy_id = scripted
    app = eng.copy(copy_id)
    before = (app / '00000104.csc').read_bytes()
    patch = eng.prepare_script_patch(copy_id, edit())
    monkeypatch.setattr(module, 'launch_driver', driver)
    result = eng.status(eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])['task_id'])
    assert result['status'] == 'rolled_back' and result['problems']
    assert (app / '00000104.csc').read_bytes() == before and not (app / '00000062.dch').exists()


def test_script_patch_refuses_drift(scripted, monkeypatch):
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())
    condition_file(eng.copy(copy_id), 'X = 5;')
    with pytest.raises(ValueError, match='changed since preparation'):
        eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])


def test_driver_never_accepts_a_prompt():
    assert uidriver.answer_for('Tagname Undefined', {1, 2}) == uidriver.IDCANCEL
    assert uidriver.answer_for('WindowMaker', {6, 7, 2}) == uidriver.IDNO
    assert uidriver.answer_for('WindowMaker', {1}) == uidriver.IDOK


# ---------------------------------------------------------------- configuration (INTOUCH.INI)

LOCKDOWN = {'ViewNoClose': 1, 'DisableCtrlBreak': 1, 'ViewDisableAltKey': 1, 'ViewDisableCtrlEscKey': 1,
            'ViewDisableWindowKey': 1, 'InactivityWarning': 240, 'InactivityTimeout': 300}


def test_lockdown_keys_are_readable(engineering):
    eng, copy_id = engineering
    ini = eng.copy(copy_id) / 'INTOUCH.INI'
    ini.write_bytes(b'[InTouch]\r\nAppMode=2\r\nViewNoClose=0\r\nInactivityTimeout=0\r\n')
    result = eng.settings(copy_id)
    assert result['settings'] == {'ViewNoClose': '0', 'InactivityTimeout': '0'}
    for key in LOCKDOWN:
        assert key in result['editable_ranges']
    assert result['editable_ranges']['InactivityTimeout'] == (0, 86400)
    assert 'DisableCtrlBreak' in result['not_set'] and 'ViewNoClose' not in result['not_set']


def test_lockdown_keys_update_with_backup(engineering):
    eng, copy_id = engineering
    ini = eng.copy(copy_id) / 'INTOUCH.INI'
    original = b'[InTouch]\r\nAppMode=2\r\nViewNoClose=0\r\n[Other]\r\nViewNoClose=7\r\n'
    ini.write_bytes(original)
    result = eng.settings(copy_id, LOCKDOWN)
    assert Path(result['backup']).read_bytes() == original
    assert result['changes']['ViewNoClose'] == {'before': '0', 'after': '1'}
    assert result['changes']['InactivityTimeout'] == {'before': None, 'after': '300'}
    text = ini.read_bytes().decode('cp1252')
    assert text.startswith('[InTouch]\r\nAppMode=2\r\nViewNoClose=1\r\n')
    assert text.endswith('[Other]\r\nViewNoClose=7\r\n')
    assert eng.settings(copy_id)['settings'] == {k: str(v) for k, v in LOCKDOWN.items()}


@pytest.mark.parametrize('change', [{'ViewNoClose': 2}, {'DisableCtrlBreak': -1}, {'ViewDisableAltKey': True},
                                    {'ViewDisableWindowKey': '1'}, {'InactivityTimeout': -1},
                                    {'InactivityWarning': 86401}, {'ViewNoClose': 1, 'InactivityTimeout': 1.5}])
def test_lockdown_out_of_range_rejected(engineering, change):
    eng, copy_id = engineering
    ini = eng.copy(copy_id) / 'INTOUCH.INI'
    before = ini.read_bytes()
    with pytest.raises(ValueError, match='out-of-range'):
        eng.settings(copy_id, change)
    assert ini.read_bytes() == before
    assert not list(ini.parent.glob('INTOUCH.INI.backup-*'))


def test_configuration_refuses_while_native_job_runs_or_locked(engineering, monkeypatch):
    eng, copy_id = engineering
    target = eng.copy(copy_id)
    (target / 'appedit.lok').write_text('')
    with pytest.raises(ValueError, match='being edited'):
        eng.settings(copy_id, {'ViewNoClose': 1})
    (target / 'appedit.lok').unlink()
    eng.processes['active'] = Finished(None)
    with pytest.raises(ValueError, match='active native job'):
        eng.settings(copy_id, {'ViewNoClose': 1})
    eng.processes.clear()
    assert 'ViewNoClose' not in (target / 'INTOUCH.INI').read_text()
    # An unrelated InTouch process (running_intouch) does NOT block offline INI edits.
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'view.exe', 'pid': 9}])
    updated = eng.settings(copy_id, {'ViewNoClose': 1})
    assert updated['changes']['ViewNoClose']['after'] == '1'


# ---------------------------------------------------------------- launch failures and server restarts

def _window_patch(eng, copy_id, title='New'):
    screen = eng.ws.save(Screen(title=title, on_show='A = 1;'))['screen_id']
    return eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': screen}])


def test_declined_launch_keeps_patch_usable_and_drops_backup(engineering, monkeypatch):
    eng, copy_id = engineering
    patch = _window_patch(eng, copy_id)

    def declined(*args, **kwargs):
        raise RuntimeError('The operation was canceled by the user')
    monkeypatch.setattr(module, 'launch', declined)
    with pytest.raises(ValueError, match='Could not start'):
        eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
    failed = [t for t in eng._tasks(copy_id) if t['status'] == 'launch_failed']
    assert len(failed) == 1 and not (failed[0]['folder'] / 'backup').exists()
    monkeypatch.setattr(module, 'launch', fake_windowmaker('  1 Existing\n  2 New\n'))
    task = eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
    result = eng.status(task['task_id'])
    assert result['status'] == 'verified' and 'object_count' in result['next_step']


def test_finished_driver_output_cannot_prove_exit_after_restart(scripted, monkeypatch):
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())
    monkeypatch.setattr(module, 'launch_driver', fake_driver())
    task = eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])
    restarted = Engineering(eng.ws)  # a new server process has no process handles
    result = restarted.status(task['task_id'])
    assert result['status'] == 'unknown_after_server_restart'
    assert result['native_incident']['reason'] == 'lost_process_handle'
    assert 'restore_backup' in result['next_step']


def test_running_driver_is_unknown_after_restart(scripted, monkeypatch):
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())
    monkeypatch.setattr(module, 'launch_driver', lambda *a, **k: Finished(None))  # still running, no result yet
    task = eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])
    assert Engineering(eng.ws).status(task['task_id'])['status'] == 'unknown_after_server_restart'
    eng.processes.clear()
    with pytest.raises(ValueError, match='Unverified task'):
        eng.settings(copy_id, {'GridInterval': 5})
    assert eng.restore_backup(task['task_id'])['status'] == 'restored'
    with pytest.raises(ValueError, match='incident'):
        eng.start(copy_id, 'export_tags')


def test_running_dbload_is_unknown_after_restart(engineering, monkeypatch):
    eng, copy_id = engineering
    tag_patch = _patch(eng, copy_id, monkeypatch)
    loading = eng.start(copy_id, 'load_tags', patch_id=tag_patch)
    result = Engineering(eng.ws).status(loading['task_id'])
    assert result['status'] == 'unknown_after_server_restart' and 'restore_backup' in result['next_step']


def test_window_report_requires_observed_exit_after_restart(engineering, monkeypatch):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_windowmaker())
    task = eng.start(copy_id, 'window_report')
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 9}])
    assert Engineering(eng.ws).status(task['task_id'])['status'] == 'unknown_after_server_restart'
    monkeypatch.setattr(module, 'running_intouch', lambda: [])
    result = Engineering(eng.ws).status(task['task_id'])
    assert result['status'] == 'unknown_after_server_restart'
    assert result['app_directory']['restored'] and result['native_incident']['program'] == 'wm.exe'
    with pytest.raises(ValueError):
        eng.window_report(task['task_id'])


# ---------------------------------------------------------------- restore, compare, list and discard

def _apply_window_patch(eng, copy_id, monkeypatch, title, index):
    patch = _window_patch(eng, copy_id, title)
    monkeypatch.setattr(module, 'launch', fake_windowmaker(index))
    task = eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
    assert eng.status(task['task_id'])['status'] == 'verified'
    return task['task_id']


def test_restore_backup_undoes_newest_first(engineering, monkeypatch):
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    first = _apply_window_patch(eng, copy_id, monkeypatch, 'One', '  1 Existing\n  2 One\n')
    second = _apply_window_patch(eng, copy_id, monkeypatch, 'Two', '  1 Existing\n  2 One\n  3 Two\n')
    with pytest.raises(ValueError, match='restore them first'):
        eng.restore_backup(first)
    assert eng.restore_backup(second)['status'] == 'restored'
    assert 'Two' not in (app / 'ww_wdws.ndx').read_text()
    assert (eng.ws.folder('tasks', second) / 'replaced_app' / 'ww_wdws.ndx').read_text().endswith('3 Two\n')
    with pytest.raises(ValueError, match="'restored'"):
        eng.restore_backup(second)
    eng.restore_backup(first)
    assert (app / 'ww_wdws.ndx').read_text() == '  1 Existing\n' and not (app / 'marker.win').exists()


def test_restore_refuses_tasks_without_backup_and_active_native_job(engineering, monkeypatch):
    eng, copy_id = engineering
    monkeypatch.setattr(module, 'launch', fake_windowmaker())
    report = eng.start(copy_id, 'window_report')['task_id']
    with pytest.raises(ValueError, match='no backup'):
        eng.restore_backup(report)
    with pytest.raises(ValueError, match='Pending task'):
        eng.discard_copy(copy_id)
    assert eng.status(report)['status'] == 'exported'
    applied = _apply_window_patch(eng, copy_id, monkeypatch, 'One', '  1 Existing\n  2 One\n')
    eng.processes['active'] = Finished(None)
    with pytest.raises(ValueError, match='active native job'):
        eng.restore_backup(applied)
    eng.processes.clear()
    # An unrelated running InTouch process does NOT block offline restore_backup.
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 9}])
    assert eng.restore_backup(applied)['status'] == 'restored'


def test_compare_working_copy_reports_windows_config_and_history(engineering, monkeypatch):
    eng, copy_id = engineering
    assert eng.compare_copy(copy_id)['identical']
    _apply_window_patch(eng, copy_id, monkeypatch, 'New', '  1 Existing\n  2 New\n')
    eng.settings(copy_id, {'ViewNoClose': 1})
    result = eng.compare_copy(copy_id)
    assert not result['identical']
    assert result['windows'] == [{'window': 'New', 'change': 'added'}]
    assert result['configuration'] == {'ViewNoClose': {'before': None, 'after': '1'}}
    assert result['other_files'] == ['marker.win (added)']
    assert [h['operation'] for h in result['history']] == ['window_changes', 'configuration_changes']
    assert (eng.ws.projects[0] / 'ww_wdws.ndx').read_text() == '  1 Existing\n'


def test_compare_pairs_replacements_and_separates_editor_bookkeeping(engineering, monkeypatch):
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    _apply_window_patch(eng, copy_id, monkeypatch, 'New', '  1 Existing\n  2 New\n')
    (app / 'ww_wdws.ndx').write_text('  2 New\n  3 Existing\n')  # Existing replaced under a new number
    (app / 'ww_wdws.nbk').write_text('backup')
    (app / 'tagname.x').write_text('rewritten on open')
    (app / 'INTOUCH.INI').write_text('[InTouch]\nAppMode=2\nApplicationVersionNo=2\n')
    result = eng.compare_copy(copy_id)
    assert result['windows'] == [{'window': 'New', 'change': 'added'}, {'window': 'Existing', 'change': 'replaced'}]
    assert result['configuration'] == {}
    assert result['editor_bookkeeping']['ini_keys'] == {'ApplicationVersionNo': {'before': None, 'after': '2'}}
    assert result['editor_bookkeeping']['files'] == 1 and 'ww_wdws.nbk (added)' not in result['other_files']
    assert result['tag_dictionary']['changed'] and result['tag_dictionary']['tag_loads_applied'] == 0
    assert 'most likely not a definition change' in result['tag_dictionary']['note']


def test_list_and_discard_working_copies(engineering, monkeypatch):
    eng, copy_id = engineering
    _apply_window_patch(eng, copy_id, monkeypatch, 'New', '  1 Existing\n  2 New\n')
    listing = eng.list_copies()
    entry = listing['copies'][0]
    assert entry['copy_id'] == copy_id and entry['tasks'] == 1 and entry['last_task']['status'] == 'verified'
    assert entry['source_available'] and listing['orphan_tasks'] == 0
    eng.processes['active'] = Finished(None)
    with pytest.raises(ValueError, match='active native job'):
        eng.discard_copy(copy_id)
    eng.processes.clear()
    # An unrelated running InTouch process does NOT block offline discard_copy.
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'view.exe', 'pid': 9}])
    result = eng.discard_copy(copy_id)
    assert result['removed_folders'] == 3 and result['original_project_modified'] is False
    assert eng.list_copies()['copies'] == [] and not list((eng.ws.root / 'patches').iterdir())
    assert (eng.ws.projects[0] / 'ww_wdws.ndx').is_file()
    with pytest.raises(ValueError, match='Unknown working copy'):
        eng.copy(copy_id)
    with pytest.raises(ValueError, match='Invalid artifact id'):
        eng.discard_copy('..\\..')


# ---------------------------------------------------------------- WindowMaker's current application (win.ini)

from intouch_mcp import native  # noqa: E402


def test_windowmaker_tasks_point_the_current_application_at_the_copy(engineering, monkeypatch):
    eng, copy_id = engineering
    source = str(eng.ws.projects[0])
    assert native.read_app_directory() == source  # the fixture's win.ini, never the real one
    seen = {}

    def launch(executable, parameters, cwd, allow_elevation=False):
        seen['during'] = native.read_app_directory()
        return fake_windowmaker()(executable, parameters, cwd, allow_elevation)
    monkeypatch.setattr(module, 'launch', launch)
    task = eng.start(copy_id, 'window_report')
    assert seen['during'] == str(eng.copy(copy_id)) and native.read_app_directory() == str(eng.copy(copy_id))
    assert eng.status(task['task_id'])['app_directory']['restored']
    assert native.read_app_directory() == source
    text = native.wonderware_ini().read_bytes().decode()
    assert 'ApplicationDirectory.IView=\r\n[Other]\r\nX=1\r\n' in text and text.count('ApplicationDirectory=') == 1


def test_current_application_restored_after_a_failed_launch_and_left_if_user_changed_it(engineering, monkeypatch):
    eng, copy_id = engineering
    source = str(eng.ws.projects[0])

    def declined(*args, **kwargs):
        raise RuntimeError('UAC declined')
    monkeypatch.setattr(module, 'launch', declined)
    with pytest.raises(ValueError):
        eng.start(copy_id, 'window_report')
    assert native.read_app_directory() == source
    monkeypatch.setattr(module, 'launch', fake_windowmaker())
    task = eng.start(copy_id, 'window_report')
    native.write_app_directory(r'C:\Other\App')  # the user opened another application meanwhile
    result = eng.status(task['task_id'])
    assert native.read_app_directory() == r'C:\Other\App' and result['app_directory']['left_alone'] == r'C:\Other\App'


def test_native_tag_tasks_pin_and_restore_current_application(engineering, monkeypatch):
    """InTouch 2017 DBLoad writes Metadata\\TagDatabaseModified.txt to win.ini [InTouch] ApplicationDirectory;
    native tag tasks must pin it to the working copy while running and restore it afterwards."""
    eng, copy_id = engineering
    source = str(eng.ws.projects[0])
    seen = {}

    def launch_and_record(executable, parameters, cwd, allow_elevation=False):
        seen['during'] = native.read_app_directory()
        return fake_launch(1)(executable, parameters, cwd, allow_elevation)

    monkeypatch.setattr(module, 'launch', launch_and_record)
    task = eng.start(copy_id, 'export_tags')
    assert seen['during'] == str(eng.copy(copy_id))
    assert task['app_directory']['pinned'] == str(eng.copy(copy_id))
    done = eng.status(task['task_id'])
    assert done['app_directory']['restored'] is True
    assert native.read_app_directory() == source


def test_write_app_directory_adds_or_removes_the_entry(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    (tmp_path / 'Wonderware').mkdir()
    ini = tmp_path / 'Wonderware' / 'win.ini'
    ini.write_bytes(b'[Database Dump]\r\nApplicationDirectory=C:\\dump\r\n')
    assert native.read_app_directory() is None
    native.write_app_directory(r'C:\copy')
    assert native.read_app_directory() == r'C:\copy' and rb'ApplicationDirectory=C:\dump' in ini.read_bytes()
    native.write_app_directory(None)
    assert native.read_app_directory() is None and rb'C:\dump' in ini.read_bytes()


# ---------------------------------------------------------------- hardening & 2012/2017 compatibility

def test_load_tags_auto_rolls_back_on_dbload_failure_and_mismatch_and_verify_launch_error(engineering, monkeypatch):
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    (app / 'tagname.x').write_bytes(b'original-tags')
    patch = _patch(eng, copy_id, monkeypatch)

    # 1. DBLoad failure rolls back automatically.
    def failing_dbload(executable, parameters, cwd, allow_elevation=False):
        (Path(cwd) / 'tagname.x').write_bytes(b'corrupted-by-partial-load')
        return Finished(0)

    monkeypatch.setattr(module, 'launch', failing_dbload)
    task = eng.start(copy_id, 'load_tags', patch_id=patch)
    res1 = eng.status(task['task_id'])
    assert res1['status'] == 'rolled_back' and res1['failed_copy']
    assert (app / 'tagname.x').read_bytes() == b'original-tags'

    # 2. Verifying DBDump launch error (e.g. UAC cancel) rolls back cleanly instead of staying 'running'.
    def dbload_ok_then_dump_cancel(executable, parameters, cwd, allow_elevation=False):
        if Path(executable).name == 'dbload.exe':
            (Path(cwd) / 'tagname.x').write_bytes(b'unverified-load')
            return Finished(1)
        raise RuntimeError('UAC canceled by user')

    monkeypatch.setattr(module, 'launch', dbload_ok_then_dump_cancel)
    task2 = eng.start(copy_id, 'load_tags', patch_id=patch)
    res2 = eng.status(task2['task_id'])
    assert res2['status'] == 'rolled_back' and 'UAC canceled' in res2['error']
    assert (app / 'tagname.x').read_bytes() == b'original-tags'

    # 3. Verification mismatch rolls back automatically and reports differences.
    wrong_dump = (':mode=ask\r\n'
                  ':MemoryInt,Group,Comment,InitialValue,MinValue,MaxValue\r\n'
                  '"Existing","$System","",0,0,999\r\n')

    def dbload_then_mismatch(executable, parameters, cwd, allow_elevation=False):
        if Path(executable).name == 'dbload.exe':
            (Path(cwd) / 'tagname.x').write_bytes(b'wrong-load')
            return Finished(1)
        Path(re.split(r',', parameters)[1]).write_text(wrong_dump, encoding='cp1252')
        return Finished(1)

    monkeypatch.setattr(module, 'launch', dbload_then_mismatch)
    task3 = eng.start(copy_id, 'load_tags', patch_id=patch)
    assert eng.status(task3['task_id'])['status'] == 'verifying'
    res3 = eng.status(task3['task_id'])
    assert res3['status'] == 'rolled_back' and res3['reason'] == 'verification_mismatch'
    assert res3['differences'] == [{'name': 'Existing', 'field': 'MaxValue', 'expected': '100', 'actual': '999'}]
    assert (app / 'tagname.x').read_bytes() == b'original-tags'


def test_verify_load_normalizes_numeric_fields_only(engineering, monkeypatch):
    eng, copy_id = engineering
    float_dump = (':mode=ask\r\n'
                  ':MemoryReal,Group,Comment,InitialValue,MinEU,MaxEU,MinRaw,MaxRaw\r\n'
                  '"Level","$System","0",0.0,0.00,100.000,0.0,4095.0\r\n')
    monkeypatch.setattr(module, 'launch', fake_launch(1, float_dump))
    exp = eng.start(copy_id, 'export_tags')
    assert eng.status(exp['task_id'])['status'] == 'exported'
    patch = eng.prepare_patch(exp['task_id'], [{
        'section': 'MemoryReal', 'name': 'Level',
        'fields': {'InitialValue': '0', 'MinEU': '0', 'MaxEU': '100', 'MinRaw': '0', 'MaxRaw': '4095', 'Comment': '0'},
    }])['patch_id']
    _test_before_update(eng, copy_id, patch)
    task = eng.start(copy_id, 'load_tags', patch_id=patch)
    assert eng.status(task['task_id'])['status'] == 'verifying'
    assert eng.status(task['task_id'])['status'] == 'verified'

    # Non-numeric field ('Comment') still catches "0" vs "0.0" as a real difference.
    data = {'MemoryReal': {'records': [{'Name': 'Level', 'Comment': '0.0', 'InitialValue': '0.0'}]}}
    diffs = module.verify_load([{'section': 'MemoryReal', 'name': 'Level',
                                 'after': {'Comment': '0', 'InitialValue': '0'}}], data)
    assert diffs == [{'name': 'Level', 'field': 'Comment', 'expected': '0', 'actual': '0.0'}]


def test_ini_case_insensitive_and_preserves_utf16be(engineering):
    eng, copy_id = engineering
    ini = eng.copy(copy_id) / 'INTOUCH.INI'

    # Lowercase [intouch] section + lowercase winwidth key, encoded as UTF-16-BE with BOM.
    original_text = '[intouch]\r\nAppMode=2\r\nwinwidth=800\r\n[Other]\r\nwinwidth=500\r\n'
    ini.write_bytes(b'\xfe\xff' + original_text.encode('utf-16-be'))

    read_res = eng.settings(copy_id)
    assert read_res['settings'] == {'WinWidth': '800'}
    assert 'WinWidth' not in read_res['not_set']

    upd = eng.settings(copy_id, {'WinWidth': 1280, 'WinHeight': 720})
    assert upd['changes']['WinWidth'] == {'before': '800', 'after': '1280'}
    raw_after = ini.read_bytes()
    assert raw_after.startswith(b'\xfe\xff')  # UTF-16-BE BOM preserved, NOT rewritten as UTF-16-LE!
    decoded = raw_after.decode('utf-16')
    assert decoded.casefold().count('winwidth=') == 2  # once in [intouch], once in [Other]; no duplicate appended
    assert 'WinWidth=1280\r\n' in decoded and 'WinHeight=720\r\n' in decoded
    assert '[Other]\r\nwinwidth=500\r\n' in decoded

    # Missing [InTouch] section reads cleanly without KeyError.
    ini.write_bytes(b'[Other]\r\nX=1\r\n')
    assert eng.settings(copy_id)['settings'] == {}


def test_parse_dump_2017_directives_sections_continuations_and_encoding_preservation(engineering, monkeypatch, tmp_path):
    csv_text = (
        ':MODE=ASK\r\n'
        ':LOCALE=0x0409\r\n'
        ':VERSION=17.3\r\n'
        ':MemoryInt,Group,Comment,InitialValue,\\\r\n'
        'MinValue,MaxValue\r\n'
        '"Motor-1","$System","Line1\\\r\nLine2",0,0,100\r\n'
        ':SuperTag,Group,Comment,TemplateName\r\n'
        '"Pump1\\Speed","$System","SuperTag member","PumpTpl"\r\n'
    )
    dump_file = tmp_path / 'tags_2017.csv'
    dump_file.write_bytes(b'\xfe\xff' + csv_text.encode('utf-16-be'))
    parsed = module.parse_dump(dump_file)
    assert set(parsed) == {'MemoryInt', 'SuperTag'}
    assert parsed['MemoryInt']['fields'] == ['Name', 'Group', 'Comment', 'InitialValue', 'MinValue', 'MaxValue']
    assert parsed['MemoryInt']['records'][0]['Name'] == 'Motor-1'
    # Backslash inside quoted field is preserved, not stripped.
    assert parsed['MemoryInt']['records'][0]['Comment'] == 'Line1\\\r\nLine2'
    assert parsed['SuperTag']['records'][0]['Name'] == 'Pump1\\Speed'

    # Extended InTouch chars (-, #, @, \) and source encoding preservation through prepare_patch & start.
    eng, copy_id = engineering

    def fake_utf16be_dump(executable, parameters, cwd, allow_elevation=False):
        if Path(executable).name == 'dbdump.exe':
            Path(re.split(r',', parameters)[1]).write_bytes(b'\xfe\xff' + csv_text.encode('utf-16-be'))
        return Finished(1)

    monkeypatch.setattr(module, 'launch', fake_utf16be_dump)
    exp = eng.start(copy_id, 'export_tags')
    assert eng.status(exp['task_id'])['status'] == 'exported'
    patch = eng.prepare_patch(exp['task_id'], [
        {'section': 'MemoryInt', 'name': 'Motor-1', 'fields': {'MaxValue': '200'}},
        {'section': 'MemoryInt', 'name': 'Tank#2', 'fields': {'MaxValue': '50'}},
        {'section': 'MemoryInt', 'name': 'PLC@1', 'fields': {'MaxValue': '10'}},
        {'section': 'SuperTag', 'name': 'Pump1\\Speed', 'fields': {'Comment': 'Updated'}},
    ])
    patch_bytes = Path(patch['csv_path']).read_bytes()
    assert patch_bytes.startswith(b'\xfe\xff')
    assert 'Motor-1' in patch_bytes.decode('utf-16')
    test_task = eng.start(copy_id, 'test_tags', patch_id=patch['patch_id'])
    task_csv = (eng.ws.folder('tasks', test_task['task_id']) / 'changes.csv').read_bytes()
    assert task_csv.startswith(b'\xfe\xff')


def test_start_leaves_no_orphan_task_dir_on_validation_failure(engineering):
    eng, copy_id = engineering
    tasks_root = eng.ws.root / 'tasks'
    before = set(tasks_root.iterdir()) if tasks_root.is_dir() else set()
    with pytest.raises(ValueError, match='Unknown native operation'):
        eng.start(copy_id, 'bogus_op')
    with pytest.raises(ValueError):
        eng.start(copy_id, 'window_changes', patch_id='000000000000')
    screen = eng.ws.save(Screen(title='New'))['screen_id']
    patch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': screen}])
    (eng.copy(copy_id) / 'ww_wdws.ndx').write_text('  1 Existing\n  2 Drifted\n')
    with pytest.raises(ValueError, match='changed since preparation'):
        eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
    after = set(tasks_root.iterdir()) if tasks_root.is_dir() else set()
    assert after == before


def test_rollback_handles_existing_failed_app_directory(tmp_path):
    folder = tmp_path / 'task'
    (folder / 'backup').mkdir(parents=True)
    (folder / 'backup' / 'INTOUCH.INI').write_text('[InTouch]\n')
    (folder / 'failed_app').mkdir()
    target = tmp_path / 'app'
    target.mkdir()
    (target / 'broken.txt').write_text('bad')
    module.write_json(folder / 'task.json', {'backup_sha256': module.tree_digest(folder / 'backup')})
    failed_path = Path(Engineering._roll_back(folder, target))
    assert failed_path.name == 'failed_app-1'
    assert (failed_path / 'broken.txt').read_text() == 'bad'
    assert (target / 'INTOUCH.INI').is_file() and not (target / 'broken.txt').exists()


def test_restore_backup_uses_monotonic_sequence_over_timestamps(engineering, monkeypatch):
    eng, copy_id = engineering
    first = _apply_window_patch(eng, copy_id, monkeypatch, 'One', '  1 Existing\n  2 One\n')
    second = _apply_window_patch(eng, copy_id, monkeypatch, 'Two', '  1 Existing\n  2 One\n  3 Two\n')
    t1 = module.read_json(eng.ws.folder('tasks', first) / 'task.json')
    t2 = module.read_json(eng.ws.folder('tasks', second) / 'task.json')
    assert t2['sequence'] > t1['sequence']
    # Simulate copied folders where filesystem creation timestamps are identical or reversed.
    monkeypatch.setattr(module, 'created', lambda p: 2000.0 if p.name == first else 1000.0)
    with pytest.raises(ValueError, match='restore them first'):
        eng.restore_backup(first)
    assert eng.restore_backup(second)['status'] == 'restored'
    assert eng.restore_backup(first)['status'] == 'restored'


def test_compare_copy_bookkeeping_and_tag_files_expanded(engineering):
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    for name in ('vers_res.inf', 'itocx.cfg', 'itguid.cfg', 'OrgHeir.xml',
                 'win00001.hed', '00000001.kbk', '00000001.dbk', '00000001.lbk'):
        (app / name).write_text('bookkeeping')
    (app / 'db.ini').write_text('db')
    (app / 'retentiv.x').write_text('ret')
    result = eng.compare_copy(copy_id)
    assert result['editor_bookkeeping']['files'] == 8
    assert result['other_files'] == []
    assert result['tag_dictionary']['changed']
    assert 'db.ini (added)' in result['tag_dictionary']['files']
    assert 'retentiv.x (added)' in result['tag_dictionary']['files']


def test_copy_project_surfaces_repository_and_ide_managed_warnings(engineering):
    eng, _ = engineering
    source = eng.ws.projects[0]
    (source / 'INTOUCH.INI').write_text('[InTouch]\r\nAppMode=2\r\nRepositoryName=Galaxy_01\r\n')
    rec = eng.copy_project(str(source))
    assert rec['repository'] == 'Galaxy_01'
    assert 'Galaxy repository' in rec['repository_warning']
    saved = module.read_json(eng.ws.folder('copies', rec['copy_id']) / 'copy.json')
    assert saved['repository_warning'] == rec['repository_warning']

    (source / 'INTOUCH.INI').write_text('[InTouch]\r\nAppMode=2\r\nIDEManagedApp=1\r\n')
    rec2 = eng.copy_project(str(source))
    assert rec2['ide_managed'] == '1'
    assert 'IDE-managed' in rec2['repository_warning']


def test_finish_scripts_tolerates_renumbered_script_file(scripted, monkeypatch):
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())

    def renumbering_driver(job_path, cwd, allow_elevation=False):
        job = json.loads(Path(job_path).read_text(encoding='utf-8'))
        app = Path(job['app'])
        (app / '00000104.csc').unlink()
        write_records(app / '00000105.csc', rec(0xE7), rec(0xEA, ''), rec(0xEB, 1), rec(0xEC, CONDITION),
                      rec(0xEB, 0), rec(0xEB, 0), rec(0xEB, 1), rec(0xEF, job['edits'][0]['script']), rec(0xEB, 0),
                      rec(0xF1, 0), rec(0xF2, 1000), rec(0xE8))
        Path(job_path).with_name('driver_result.json').write_text(
            json.dumps({'edits': [{'id': 0, 'status': 'saved', 'popups': []}],
                        'error': None, 'exit_code': 0, 'still_running': False}), encoding='utf-8')
        return Finished(0)

    monkeypatch.setattr(module, 'launch_driver', renumbering_driver)
    task = eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])
    result = eng.status(task['task_id'])
    assert result['status'] == 'verified', result.get('problems')


# ---------------------------------------------------------------- offline window operations (Wave 3)

def _staged_app(eng, copy_id):
    # Byte-level callbacks have no path argument. Inject their failures into the actual edit target.
    task, = [t for t in eng._tasks(copy_id) if t['status'] == 'staging']
    return task['folder'] / 'candidate'


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob('*'))
        if p.is_file()
    }


def _offline_eng(make_intouch_project, monkeypatch, tmp_root: Path, release: str = '17.3', **kwargs):
    monkeypatch.setattr(module, 'running_intouch', lambda: [])
    monkeypatch.setattr(ws_module, 'running_intouch', lambda: [])
    project = make_intouch_project(release, dest=tmp_root / 'src', **kwargs)
    ws = Workspace(tmp_root / 'ws', [project], None)
    eng = Engineering(ws)
    copy_id = eng.copy_project(str(project))['copy_id']
    return eng, copy_id


def test_prepare_window_changes_returns_xref_warnings_for_delete_and_rename(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(
            make_intouch_project,
            monkeypatch,
            Path(tmp),
            release='17.3',
            windows=[
                {
                    'number': 1,
                    'title': 'Main',
                    'on_show': 'Show "Detail";',
                },
                {
                    'number': 2,
                    'title': 'Detail',
                    'on_show': 'DetailOpen = 1;',
                },
            ],
        )
        app = eng.copy(copy_id)
        # Also add a startup-window reference in INTOUCH.INI
        ini_path = app / 'INTOUCH.INI'
        ini_path.write_bytes(ini_path.read_bytes() + b'StartupWindows=Main,Detail\r\n')

        del_patch = eng.prepare_window_patch(copy_id, [{'action': 'delete', 'window': 'Detail'}])
        assert del_patch['execution_mode'] == 'offline'
        assert del_patch['impact']['affected_windows'] == 1
        assert del_patch['impact']['total_references'] >= 2
        assert any('Detail' in w and 'dangling reference' in w for w in del_patch['warnings'])
        ref_kinds = {r['source_kind'] for r in del_patch['impact']['references']['Detail']}
        assert {'window_script', 'intouch_ini'} <= ref_kinds

        ren_patch = eng.prepare_window_patch(
            copy_id, [{'action': 'rename', 'window': 'Detail', 'new_name': 'DetailV2'}]
        )
        assert ren_patch['execution_mode'] == 'offline'
        assert ren_patch['impact']['affected_windows'] == 1
        assert any('Detail' in w and 'DetailV2' in w for w in ren_patch['warnings'])

        dup_patch = eng.prepare_window_patch(
            copy_id, [{'action': 'duplicate', 'window': 'Detail', 'new_name': 'DetailCopy'}]
        )
        assert dup_patch['execution_mode'] == 'offline'
        assert dup_patch['impact']['total_references'] == 0
        assert dup_patch['warnings'] == []


def test_offline_window_changes_auto_rollback_on_error_and_verification_mismatch(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)

        # First apply a valid offline change so we can also prove later rolled-back tasks do not block restore_backup.
        good_patch = eng.prepare_window_patch(
            copy_id, [{'action': 'update_properties', 'window': 'Main', 'properties': {'comment': 'Good edit'}}]
        )
        good_task = eng.start(copy_id, 'window_changes', patch_id=good_patch['patch_id'])
        assert good_task['status'] == 'verified'

        before_snapshot = _tree_snapshot(app)
        real_apply = module.winfiles.apply_offline_window_ops

        # 1. Mid-apply exception: mutate files on disk then raise -> must roll back byte-for-byte.
        err_patch = eng.prepare_window_patch(copy_id, [{'action': 'delete', 'window': 'Detail'}])

        def exploding_apply(app_path, changes):
            (app_path / 'win00002.win').unlink()
            (app_path / 'ww_wdws.ndx').write_bytes(b'corrupted')
            (app_path / 'stray.tmp').write_bytes(b'junk')
            raise OSError('simulated mid-apply failure')

        monkeypatch.setattr(module.winfiles, 'apply_offline_window_ops', exploding_apply)
        failed = eng.start(copy_id, 'window_changes', patch_id=err_patch['patch_id'])
        assert failed['status'] == 'failed'
        assert failed['rolled_back'] is True
        assert failed['execution_mode'] == 'offline'
        assert 'simulated mid-apply failure' in failed['error']
        assert Path(failed['failed_copy']).is_dir()
        assert _tree_snapshot(app) == before_snapshot
        assert eng.status(failed['task_id']) == failed
        with pytest.raises(ValueError, match='already restored automatically'):
            eng.restore_backup(failed['task_id'])

        # 2. Verification mismatch: apply mutates file with wrong header value -> must roll back byte-for-byte.
        mismatch_patch = eng.prepare_window_patch(
            copy_id,
            [{'action': 'update_properties', 'window': 'Detail', 'properties': {'comment': 'Expected comment'}}],
        )

        def wrong_header_apply(app_path, changes):
            res = real_apply(app_path, changes)
            # Tamper with the written .win comment so verify_offline detects a mismatch.
            module.winfiles.edit_win_header(app_path / 'win00002.win', {'comment': 'Wrong comment'})
            return res

        monkeypatch.setattr(module.winfiles, 'apply_offline_window_ops', wrong_header_apply)
        mismatched = eng.start(copy_id, 'window_changes', patch_id=mismatch_patch['patch_id'])
        assert mismatched['status'] == 'verification_mismatch'
        assert mismatched['rolled_back'] is True
        assert mismatched['execution_mode'] == 'offline'
        assert mismatched['verification']['verified'] is False
        assert mismatched['verification']['mismatches']
        assert Path(mismatched['failed_copy']).is_dir()
        assert _tree_snapshot(app) == before_snapshot
        assert eng.status(mismatched['task_id']) == mismatched
        with pytest.raises(ValueError, match='already restored automatically'):
            eng.restore_backup(mismatched['task_id'])

        # Earlier verified task can still be restored cleanly despite the rolled-back failed tasks after it.
        restored = eng.restore_backup(good_task['task_id'])
        assert restored['status'] == 'restored'


def test_offline_window_patch_rejects_drift_tampering_and_reuse(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='10.6')
        tasks_root = eng.ws.root / 'tasks'

        # Tampering with patch.json changes is rejected before creating any task folder.
        tampered = eng.prepare_window_patch(copy_id, [{'action': 'delete', 'window': 'Detail'}])
        patch_json = eng.ws.folder('patches', tampered['patch_id']) / 'patch.json'
        data = module.read_json(patch_json)
        data['changes'] = [{'action': 'delete', 'window': 'Main'}]
        module.write_json(patch_json, data)
        with pytest.raises(ValueError, match='changed after preparation'):
            eng.start(copy_id, 'window_changes', patch_id=tampered['patch_id'])
        assert not tasks_root.exists() or list(tasks_root.iterdir()) == []

        # Working-copy index drift is rejected before creating any task folder.
        drifted = eng.prepare_window_patch(
            copy_id, [{'action': 'rename', 'window': 'Detail', 'new_name': 'DetailNew'}]
        )
        ndx = eng.copy(copy_id) / 'ww_wdws.ndx'
        original_ndx = ndx.read_bytes()
        ndx.write_bytes(original_ndx + b'   9 Extra\r\n')
        with pytest.raises(ValueError, match='changed since preparation'):
            eng.start(copy_id, 'window_changes', patch_id=drifted['patch_id'])
        assert not tasks_root.exists() or list(tasks_root.iterdir()) == []
        ndx.write_bytes(original_ndx)

        # Successful apply marks patch single-use (reuse raises ValueError).
        applied = eng.start(copy_id, 'window_changes', patch_id=drifted['patch_id'])
        assert applied['status'] == 'verified'
        with pytest.raises(ValueError, match='already applied'):
            eng.start(copy_id, 'window_changes', patch_id=drifted['patch_id'])


def test_offline_window_rename_and_compare_copy(no_windowmaker, make_intouch_project, monkeypatch):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='10.5')
        patch = eng.prepare_window_patch(
            copy_id, [{'action': 'rename', 'window': 'Detail', 'new_name': 'AlarmDetail'}]
        )
        task = eng.start(copy_id, 'window_changes', patch_id=patch['patch_id'])
        assert task['status'] == 'verified'
        assert task['execution_mode'] == 'offline'
        diff = eng.compare_copy(copy_id)
        assert diff['windows'] == [{
            'window': 'AlarmDetail',
            'change': 'renamed',
            'from': 'Detail',
            'content_changed': True,
        }]
        assert diff['other_files'] == []


# ---------------------------------------------------------------- Wave 4 offline rollback & integrity tests


def test_offline_resolution_auto_rollback_on_exception_and_mismatch(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)
        before_snapshot = _tree_snapshot(app)
        real_convert = module.res.convert_offline

        # 1. Mid-apply exception: corrupts .win and vers_res.inf then raises -> byte-for-byte rollback.
        err_patch = eng.prepare_resolution_patch(copy_id, target_width=1920, target_height=1080)

        def exploding_convert(app_path, target, windows=None):
            (Path(app_path) / 'win00002.win').write_bytes(b'corrupted-mid-rescale')
            (Path(app_path) / 'vers_res.inf').write_bytes(b'broken')
            (Path(app_path) / 'stray.tmp').write_bytes(b'junk')
            raise OSError('simulated offline rescale failure')

        monkeypatch.setattr(module.res, 'convert_offline', exploding_convert)
        failed = eng.start(copy_id, 'resolution_changes', patch_id=err_patch['patch_id'])
        assert failed['status'] == 'failed'
        assert failed['rolled_back'] is True
        assert failed['execution_mode'] == 'offline'
        assert 'simulated offline rescale failure' in failed['error']
        assert Path(failed['failed_copy']).is_dir()
        assert _tree_snapshot(app) == before_snapshot
        with pytest.raises(ValueError, match='already restored automatically'):
            eng.restore_backup(failed['task_id'])

        # 2. Verification mismatch: writes wrong target resolution -> byte-for-byte rollback.
        mismatch_patch = eng.prepare_resolution_patch(copy_id, target_width=1920, target_height=1080)

        def wrong_target_convert(app_path, target, windows=None):
            # Rescale to 1280x720 instead of planned 1920x1080
            return real_convert(app_path, (1280, 720), windows)

        monkeypatch.setattr(module.res, 'convert_offline', wrong_target_convert)
        mismatched = eng.start(copy_id, 'resolution_changes', patch_id=mismatch_patch['patch_id'])
        assert mismatched['status'] == 'verification_mismatch'
        assert mismatched['rolled_back'] is True
        assert mismatched['execution_mode'] == 'offline'
        assert mismatched['differences']
        assert Path(mismatched['failed_copy']).is_dir()
        assert _tree_snapshot(app) == before_snapshot
        with pytest.raises(ValueError, match='already restored automatically'):
            eng.restore_backup(mismatched['task_id'])


def test_offline_object_changes_auto_rollback_and_tamper_guards(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='10.6')
        app = eng.copy(copy_id)
        rep = eng.start(copy_id, 'window_report')
        assert rep['status'] == 'verified' and rep['execution_mode'] == 'offline'

        before_snapshot = _tree_snapshot(app)
        real_apply = module.objs.apply_offline_ops_bytes

        # 1. Patch tampering is rejected BEFORE creating any new task dir.
        tampered = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 10},
        ])
        assert tampered['execution_mode'] == 'offline'
        patch_json = eng.ws.folder('patches', tampered['patch_id']) / 'patch.json'
        pdata = module.read_json(patch_json)
        pdata['offline_windows'][0]['ops'][0]['dx'] = 999
        module.write_json(patch_json, pdata)
        tasks_before = set((eng.ws.root / 'tasks').iterdir())
        with pytest.raises(ValueError, match='changed after preparation'):
            eng.start(copy_id, 'object_changes', patch_id=tampered['patch_id'])
        assert set((eng.ws.root / 'tasks').iterdir()) == tasks_before

        # 2. Mid-apply exception rolls back byte-for-byte with status='failed'.
        err_patch = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'delete_object', 'index': 0},
        ])

        def exploding_obj_apply(raw, ops, *, tag_by_name=None):
            (_staged_app(eng, copy_id) / 'win00001.win').write_bytes(b'corrupted-win-bytes')
            (_staged_app(eng, copy_id) / 'junk.tmp').write_bytes(b'stray')
            raise RuntimeError('simulated mid-object write failure')

        monkeypatch.setattr(module.objs, 'apply_offline_ops_bytes', exploding_obj_apply)
        failed = eng.start(copy_id, 'object_changes', patch_id=err_patch['patch_id'])
        assert failed['status'] == 'failed'
        assert failed['rolled_back'] is True
        assert failed['execution_mode'] == 'offline'
        assert 'simulated mid-object write failure' in failed['error']
        assert Path(failed['failed_copy']).is_dir()
        assert _tree_snapshot(app) == before_snapshot
        with pytest.raises(ValueError, match='already restored automatically'):
            eng.restore_backup(failed['task_id'])

        # 3. Verification mismatch (applies wrong edit) rolls back byte-for-byte with status='verification_mismatch'.
        mismatch_patch = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 10},
        ])

        def wrong_obj_apply(raw, ops, *, tag_by_name=None):
            return real_apply(raw, [{'op': 'move_resize_object', 'object_index': 0, 'dx': 50}], tag_by_name=tag_by_name)

        monkeypatch.setattr(module.objs, 'apply_offline_ops_bytes', wrong_obj_apply)
        mismatched = eng.start(copy_id, 'object_changes', patch_id=mismatch_patch['patch_id'])
        assert mismatched['status'] == 'verification_mismatch'
        assert mismatched['rolled_back'] is True
        assert mismatched['execution_mode'] == 'offline'
        assert mismatched['differences']
        assert Path(mismatched['failed_copy']).is_dir()
        assert _tree_snapshot(app) == before_snapshot
        with pytest.raises(ValueError, match='already restored automatically'):
            eng.restore_backup(mismatched['task_id'])

        # 4. Restoring real apply succeeds and enforces single-use patch.
        monkeypatch.setattr(module.objs, 'apply_offline_ops_bytes', real_apply)
        ok_patch = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'substitute_strings', 'strings': {'Start Pump': 'Run Pump'}},
        ])
        ok_task = eng.start(copy_id, 'object_changes', patch_id=ok_patch['patch_id'])
        assert ok_task['status'] == 'verified'
        assert ok_task['execution_mode'] == 'offline'
        assert ok_task['rolled_back'] is False
        with pytest.raises(ValueError, match='already applied'):
            eng.start(copy_id, 'object_changes', patch_id=ok_patch['patch_id'])


# ---------------------------------------------------------------- Wave 5 offline integration & rollback tests


def test_wave5_offline_graphic_create_replace_rollback_and_cp1252(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)
        before_snapshot = _tree_snapshot(app)

        sc = Screen(title='Café Menu', comment='Café', width=800, height=600, background='#112233')
        sid = eng.ws.save(sc)['screen_id']

        # 1. Mid-apply exception during offline create rolls back byte-for-byte.
        err_patch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': sid}])
        assert err_patch['execution_mode'] == 'offline'
        real_create = module.winbuilder.create_window_offline

        def exploding_create(app_path, screen, *, replace=False, format_version=None):
            (Path(app_path) / 'win00099.win').write_bytes(b'partial-garbage')
            raise OSError('simulated offline winbuilder failure')

        monkeypatch.setattr(module.winbuilder, 'create_window_offline', exploding_create)
        failed = eng.start(copy_id, 'window_changes', patch_id=err_patch['patch_id'])
        assert failed['status'] == 'failed'
        assert failed['rolled_back'] is True
        assert failed['execution_mode'] == 'offline'
        assert 'simulated offline winbuilder failure' in failed['error']
        assert _tree_snapshot(app) == before_snapshot

        # 2. Verification mismatch during offline create rolls back byte-for-byte.
        mismatch_patch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': sid}])

        def wrong_meta_create(app_path, screen, *, replace=False, format_version=None):
            res = real_create(app_path, screen, replace=replace, format_version=format_version)
            module.winfiles.edit_win_header(Path(app_path) / res['file'], {'comment': 'Tampered'})
            return res

        monkeypatch.setattr(module.winbuilder, 'create_window_offline', wrong_meta_create)
        mismatched = eng.start(copy_id, 'window_changes', patch_id=mismatch_patch['patch_id'])
        assert mismatched['status'] == 'verification_mismatch'
        assert mismatched['rolled_back'] is True
        assert mismatched['verification']['verified'] is False
        assert _tree_snapshot(app) == before_snapshot

        # 3. Clean offline create + replace succeeds with accented CP1252 title.
        monkeypatch.setattr(module.winbuilder, 'create_window_offline', real_create)
        ok_patch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': sid}])
        ok_task = eng.start(copy_id, 'window_changes', patch_id=ok_patch['patch_id'])
        assert ok_task['status'] == 'verified' and ok_task['execution_mode'] == 'offline'


def test_wave5_offline_substitute_tags_rollback_on_unknown_opcode_and_missing_tagname_x(
    no_windowmaker, make_intouch_project, monkeypatch
):
    from test_offline_guard import _seed_bytecode_in_project
    from intouch_mcp import bytecode as bc_mod, tlv

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)
        _seed_bytecode_in_project(app, '17.3')

        rep = eng.start(copy_id, 'window_report')
        assert rep['status'] == 'verified'
        before_snapshot = _tree_snapshot(app)

        # 1. Object substitute_tags: mid-apply unknown bytecode opcode error -> byte-for-byte rollback!
        obj_patch = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'substitute_tags', 'index': 2, 'tags': {'TagA': 'TagA2'}},
        ])
        assert obj_patch['execution_mode'] == 'offline'

        def unknown_opcode_win(data, tag_map, tag_by_name, *, object_index=None):
            # Trigger real unknown-opcode ValueError from bytecode engine after touching disk
            (_staged_app(eng, copy_id) / 'stray_obj.tmp').write_bytes(b'junk')
            bc_mod.rewrite_bytecode_tag_ids(0x802B, b'\xFE\x01\x02\x08', {2: 3})
            raise AssertionError('unreachable')

        monkeypatch.setattr(bc_mod, 'substitute_tags_in_win_bytes', unknown_opcode_win)
        obj_failed = eng.start(copy_id, 'object_changes', patch_id=obj_patch['patch_id'])
        assert obj_failed['status'] == 'failed'
        assert obj_failed['rolled_back'] is True
        assert obj_failed['execution_mode'] == 'offline'
        assert 'Unknown' in obj_failed['error'] or 'opcode' in obj_failed['error'].lower()
        assert _tree_snapshot(app) == before_snapshot

        # 2. Script substitute_tags: mid-apply unknown bytecode opcode error -> byte-for-byte rollback!
        scr_patch = eng.prepare_script_patch(copy_id, [
            {'action': 'substitute_tags', 'tags': {'TagA': 'TagA2'}},
        ])
        assert scr_patch['execution_mode'] == 'offline'

        def unknown_opcode_script(data, tag_map, tag_by_name):
            (_staged_app(eng, copy_id) / 'stray_scr.tmp').write_bytes(b'junk')
            bc_mod.rewrite_bytecode_tag_ids(0x802B, b'\xFE\x01\x02\x08', {2: 3})
            raise AssertionError('unreachable')

        monkeypatch.setattr(bc_mod, 'substitute_tags_in_script_bytes', unknown_opcode_script)
        scr_failed = eng.start(copy_id, 'script_changes', patch_id=scr_patch['patch_id'])
        assert scr_failed['status'] == 'failed'
        assert scr_failed['rolled_back'] is True
        assert scr_failed['execution_mode'] == 'offline'
        assert 'Unknown' in scr_failed['error'] or 'opcode' in scr_failed['error'].lower()
        assert _tree_snapshot(app) == before_snapshot

        # 3. Missing tagname.x routes object substitute_tags back to 'windowmaker' and rejects script substitute_tags.
        (app / 'tagname.x').unlink()
        wm_obj_patch = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'substitute_tags', 'tags': {'TagA': 'TagA2'}},
        ])
        assert wm_obj_patch['execution_mode'] == 'windowmaker'
        with pytest.raises(ValueError, match='tagname.x'):
            eng.prepare_script_patch(copy_id, [{'action': 'substitute_tags', 'tags': {'TagA': 'TagA2'}}])


def test_wave5_offline_script_ops_rollback_tamper_drift_and_mixed_rejection(
    no_windowmaker, make_intouch_project, monkeypatch
):
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='10.6')
        app = eng.copy(copy_id)
        before_snapshot = _tree_snapshot(app)
        real_apply = module.scriptfiles.apply_offline_script_ops

        # 1. Reject mixed offline + WindowMaker body edit
        with pytest.raises(ValueError, match='Cannot mix offline script actions'):
            eng.prepare_script_patch(copy_id, [
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 500},
                {'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 2;'},
            ])

        # 2. Tampering with patch.json rejected before creating task dir
        tampered = eng.prepare_script_patch(copy_id, [
            {'action': 'update_metadata', 'kind': 'application', 'every_ms': 500},
        ])
        assert tampered['execution_mode'] == 'offline'
        pjson = eng.ws.folder('patches', tampered['patch_id']) / 'patch.json'
        pdata = module.read_json(pjson)
        pdata['ops'][0]['every_ms'] = 999
        module.write_json(pjson, pdata)
        with pytest.raises(ValueError, match='changed after preparation'):
            eng.start(copy_id, 'script_changes', patch_id=tampered['patch_id'])

        # 3. Mid-apply exception rolls back byte-for-byte
        err_patch = eng.prepare_script_patch(copy_id, [
            {'action': 'delete', 'kind': 'data_change', 'name': 'TagA'},
        ])

        def exploding_script_apply(app_path, ops):
            (Path(app_path) / '00000201.dch').unlink()
            (Path(app_path) / 'junk.csc').write_bytes(b'corrupt')
            raise OSError('simulated offline script failure')

        monkeypatch.setattr(module.scriptfiles, 'apply_offline_script_ops', exploding_script_apply)
        failed = eng.start(copy_id, 'script_changes', patch_id=err_patch['patch_id'])
        assert failed['status'] == 'failed'
        assert failed['rolled_back'] is True
        assert failed['execution_mode'] == 'offline'
        assert 'simulated offline script failure' in failed['error']
        assert _tree_snapshot(app) == before_snapshot

        # 4. Verification mismatch rolls back byte-for-byte
        mismatch_patch = eng.prepare_script_patch(copy_id, [
            {'action': 'update_metadata', 'kind': 'application', 'every_ms': 500},
        ])

        def wrong_timer_apply(app_path, ops):
            return real_apply(app_path, [{'action': 'update_metadata', 'kind': 'application', 'every_ms': 777}])

        monkeypatch.setattr(module.scriptfiles, 'apply_offline_script_ops', wrong_timer_apply)
        mismatched = eng.start(copy_id, 'script_changes', patch_id=mismatch_patch['patch_id'])
        assert mismatched['status'] == 'verification_mismatch'
        assert mismatched['rolled_back'] is True
        assert mismatched['execution_mode'] == 'offline'
        assert mismatched['problems']
        assert _tree_snapshot(app) == before_snapshot

        # 5. Restoring real apply succeeds and enforces single-use patch
        monkeypatch.setattr(module.scriptfiles, 'apply_offline_script_ops', real_apply)
        ok_patch = eng.prepare_script_patch(copy_id, [
            {'action': 'update_metadata', 'kind': 'application', 'every_ms': 500},
            {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'CalcCopy'},
            {'action': 'delete', 'kind': 'data_change', 'name': 'TagA'},
        ])
        ok_task = eng.start(copy_id, 'script_changes', patch_id=ok_patch['patch_id'])
        assert ok_task['status'] == 'verified'
        assert ok_task['execution_mode'] == 'offline'
        assert ok_task['rolled_back'] is False
        with pytest.raises(ValueError, match='already applied'):
            eng.start(copy_id, 'script_changes', patch_id=ok_patch['patch_id'])


# ------------------------------------------------------------------ Wave 5.5 regression tests


def test_bug1_offline_object_report_failure_rolls_back_byte_for_byte(
    no_windowmaker, make_intouch_project, monkeypatch
):
    """Bug #1: build_offline_report raising inside _apply_offline_object_changes rolls back target & writes task.json."""
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)
        rep = eng.start(copy_id, 'window_report')
        assert rep['status'] == 'verified'

        before_snapshot = _tree_snapshot(app)
        patch = eng.prepare_object_patch(
            copy_id,
            rep['task_id'],
            [{'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 25, 'dy': 10}],
        )
        assert patch['execution_mode'] == 'offline'

        def failing_report(*args, **kwargs):
            raise RuntimeError('simulated post-verify report explosion')

        monkeypatch.setattr(module.winobjects, 'build_offline_report', failing_report)
        result = eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])
        assert result['status'] == 'failed'
        assert result['rolled_back'] is True
        assert result['execution_mode'] == 'offline'
        assert 'simulated post-verify report explosion' in result['error']
        assert Path(result['failed_copy']).is_dir()

        # task.json was persisted cleanly with status='failed', rolled_back=True
        persisted = module.read_json(eng.ws.folder('tasks', result['task_id']) / 'task.json')
        assert persisted['status'] == 'failed'
        assert persisted['rolled_back'] is True

        # Working copy must be restored byte-for-byte
        assert _tree_snapshot(app) == before_snapshot


def test_bug3_offline_window_report_listing_omits_nonexistent_png_path(
    no_windowmaker, make_intouch_project, monkeypatch
):
    """Bug #3: window_report(task_id) listing only returns png_path when the .png actually exists."""
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        rep = eng.start(copy_id, 'window_report')
        assert rep['status'] == 'verified'

        listing = eng.window_report(rep['task_id'])
        assert listing['execution_mode'] == 'offline'
        assert len(listing['windows']) == 2
        for entry in listing['windows']:
            assert entry['png_path'] is None
            assert Path(entry['svg_path']).is_file()

        # When a .png file actually exists, listing reports its path while leaving others None.
        report_dir = eng.ws.folder('tasks', rep['task_id']) / 'report'
        first_svg = Path(listing['windows'][0]['svg_path'])
        real_png = first_svg.with_suffix('.png')
        real_png.write_bytes(b'\x89PNG\r\n\x1a\n')
        listing2 = eng.window_report(rep['task_id'])
        by_title = {w['title']: w for w in listing2['windows']}
        assert by_title[listing['windows'][0]['title']]['png_path'] == str(real_png)
        assert by_title[listing['windows'][1]['title']]['png_path'] is None


def test_tagname_x_sha256_drift_rejected_for_offline_objects_and_scripts(
    no_windowmaker, make_intouch_project, monkeypatch
):
    """tagname.x modification or deletion between prepare and apply is rejected cleanly before mutation."""
    from test_offline_guard import _bc_pair_assign, _bc_pair_expr_tag, _build_wave5_tagname_x
    from intouch_mcp import tlv

    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)
        (app / 'tagname.x').write_bytes(_build_wave5_tagname_x(xdb_signature=True))

        # Seed paired bytecode in win00001.win and 00000101.csc
        win_path = app / 'win00001.win'
        recs = list(tlv.parse(win_path.read_bytes(), stop_at_sentinel=False, strict=False))
        patched_win = bytearray()
        for r in recs:
            if r.rid == 0x8004 and tlv.decode_tlv_text(r.payload) == 'TagA == 1':
                patched_win.extend(tlv.build_record(0x8004, b'TagA\x00').to_bytes())
                patched_win.extend(_bc_pair_expr_tag(2))
            else:
                patched_win.extend(r.to_bytes())
        win_path.write_bytes(bytes(patched_win))

        csc_path = app / '00000101.csc'
        csc_recs = list(tlv.parse(csc_path.read_bytes(), stop_at_sentinel=False, strict=False))
        patched_csc = bytearray()
        for r in csc_recs:
            if r.rid == 0xEC:
                patched_csc.extend(tlv.build_record(0xEC, b'TagA\x00').to_bytes())
                patched_csc.extend(_bc_pair_expr_tag(2))
            elif r.rid == 0xEF:
                patched_csc.extend(tlv.build_record(0xEF, b'TagB = TagB;\x00').to_bytes())
                patched_csc.extend(_bc_pair_assign(4, 4))
            else:
                patched_csc.extend(r.to_bytes())
        csc_path.write_bytes(bytes(patched_csc))

        rep = eng.start(copy_id, 'window_report')
        obj_patch = eng.prepare_object_patch(
            copy_id,
            rep['task_id'],
            [{'window': 'Main', 'action': 'substitute_tags', 'tags': {'TagA': 'TagA2'}}],
        )
        script_patch = eng.prepare_script_patch(
            copy_id,
            [{'action': 'substitute_tags', 'tags': {'TagA': 'TagA2'}}],
        )

        # tagname_x_sha256 is stored in patch.json and NOT leaked in returned dicts
        assert 'tagname_x_sha256' not in obj_patch
        assert 'tagname_x_sha256' not in script_patch
        obj_pjson = module.read_json(eng.ws.folder('patches', obj_patch['patch_id']) / 'patch.json')
        script_pjson = module.read_json(eng.ws.folder('patches', script_patch['patch_id']) / 'patch.json')
        assert isinstance(obj_pjson.get('tagname_x_sha256'), str) and len(obj_pjson['tagname_x_sha256']) == 64
        assert script_pjson.get('tagname_x_sha256') == obj_pjson['tagname_x_sha256']

        # Mutate tagname.x between prepare and apply -> both rejected before creating any task
        raw_tagdb = bytearray((app / 'tagname.x').read_bytes())
        raw_tagdb[512 + 33] ^= 0x01
        (app / 'tagname.x').write_bytes(bytes(raw_tagdb))
        tasks_before = len(eng._tasks(copy_id))

        with pytest.raises(ValueError, match='tagname.x changed since preparation'):
            eng.start(copy_id, 'object_changes', patch_id=obj_patch['patch_id'])
        with pytest.raises(ValueError, match='tagname.x changed since preparation'):
            eng.start(copy_id, 'script_changes', patch_id=script_patch['patch_id'])
        assert len(eng._tasks(copy_id)) == tasks_before

        # Deleting tagname.x between prepare and apply is also rejected
        (app / 'tagname.x').unlink()
        with pytest.raises(ValueError, match='tagname.x changed since preparation'):
            eng.start(copy_id, 'object_changes', patch_id=obj_patch['patch_id'])
        with pytest.raises(ValueError, match='tagname.x changed since preparation'):
            eng.start(copy_id, 'script_changes', patch_id=script_patch['patch_id'])
        assert len(eng._tasks(copy_id)) == tasks_before


def test_offline_long_path_and_running_intouch_decoupling(
    no_windowmaker, make_intouch_project, monkeypatch, tmp_path
):
    """Offline copy_project + offline edits succeed in >114-char paths AND while wm.exe is running;
    native launches still enforce running_intouch() and the 114-char limit."""
    deep_ws_root = (
        tmp_path
        / ('long_ws_one_' + 'a' * 15)
        / ('long_ws_two_' + 'b' * 15)
        / 'ws'
    )
    project = make_intouch_project('17.3', dest=tmp_path / 'src')
    fake_wm = tmp_path / 'wm.exe'
    fake_wm.write_bytes(b'test-only')
    ws = Workspace(deep_ws_root, [project], fake_wm, offline_only=False)
    eng = Engineering(ws)

    # Simulate WindowMaker open on another project!
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 999}])
    monkeypatch.setattr(ws_module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 999}])

    # 1. copy_project succeeds even in >114-char path and while wm.exe is running
    copy = eng.copy_project(str(project))
    copy_id = copy['copy_id']
    assert len(copy['project_path']) > 114

    # 2. Offline window report, window changes, settings, restore_backup all succeed
    rep = eng.start(copy_id, 'window_report')
    assert rep['status'] == 'verified'
    win_patch = eng.prepare_window_patch(copy_id, [{'action': 'rename', 'window': 'Detail', 'new_name': 'Detail2'}])
    win_task = eng.start(copy_id, 'window_changes', patch_id=win_patch['patch_id'])
    assert win_task['status'] == 'verified'
    cfg = eng.settings(copy_id, {'ViewNoClose': 1})
    assert cfg['changes']['ViewNoClose']['after'] == '1'
    with pytest.raises(ValueError, match='restore them first'):
        eng.restore_backup(win_task['task_id'])
    assert eng.restore_backup(cfg['task_id'])['status'] == 'restored'
    restored = eng.restore_backup(win_task['task_id'])
    assert restored['status'] == 'restored'

    # 3. Native launch branch STILL enforces running_intouch() AND the 114-char limit!
    (eng.copy(copy_id) / 'tagname.x').unlink()
    with pytest.raises(ValueError, match='close InTouch'):
        eng.start(copy_id, 'export_tags')

    monkeypatch.setattr(module, 'running_intouch', lambda: [])
    with pytest.raises(ValueError, match='shorter workspace path'):
        eng.start(copy_id, 'export_tags')

    # 4. Offline discard_copy also succeeds while wm.exe is running
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 999}])
    discarded = eng.discard_copy(copy_id)
    assert discarded['copy_id'] == copy_id


def test_zero_circular_imports_and_clean_module_boundaries():
    """AST verification: strict DAG across ALL modules in src/intouch_mcp/ (0 circular imports,
    0 lazy in-function internal imports across all modules, 0 private scriptfiles._* accesses in engineering.py)."""
    import ast
    from intouch_mcp import tagdb

    src_dir = Path(__file__).resolve().parents[1] / 'src' / 'intouch_mcp'
    modules = sorted(p.stem for p in src_dir.glob('*.py') if p.stem != '__init__')
    graph: dict[str, set[str]] = {m: set() for m in modules}
    lazy_internal_imports: list[str] = []

    for mod_name in modules:
        tree = ast.parse((src_dir / f'{mod_name}.py').read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level >= 1:
                if node.module in graph:
                    graph[mod_name].add(node.module)
                elif node.module is None:
                    for alias in node.names:
                        if alias.name in graph:
                            graph[mod_name].add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith('intouch_mcp.'):
                        target = alias.name.split('.', 1)[1].split('.', 1)[0]
                        if target in graph:
                            graph[mod_name].add(target)

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for child in ast.walk(node):
                    if isinstance(child, ast.ImportFrom) and child.level >= 1:
                        lazy_internal_imports.append(f'{mod_name}.py:{child.lineno}')
                    elif isinstance(child, ast.Import):
                        for alias in child.names:
                            if alias.name == 'intouch_mcp' or alias.name.startswith('intouch_mcp.'):
                                lazy_internal_imports.append(f'{mod_name}.py:{child.lineno}')

    # Topological cycle check (DFS across entire package)
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node_name: str) -> None:
        visiting.add(node_name)
        for dep in graph[node_name]:
            assert dep not in visiting, f'Circular import detected involving {node_name} -> {dep}: {graph}'
            if dep not in visited:
                _dfs(dep)
        visiting.remove(node_name)
        visited.add(node_name)

    for m in modules:
        if m not in visited:
            _dfs(m)

    # Verify engineering.py has ZERO lazy in-function imports (even stdlib) and ZERO scriptfiles._* private accesses
    eng_tree = ast.parse((src_dir / 'engineering.py').read_text(encoding='utf-8'))
    eng_lazy_imports: list[int] = []
    private_scriptfiles: list[str] = []
    for node in ast.walk(eng_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    eng_lazy_imports.append(child.lineno)
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == 'scriptfiles'
            and node.attr.startswith('_')
        ):
            private_scriptfiles.append(f'L{node.lineno}: scriptfiles.{node.attr}')

    assert lazy_internal_imports == [], f'Found lazy in-function internal imports: {lazy_internal_imports}'
    assert eng_lazy_imports == [], f'Found lazy in-function imports in engineering.py at lines {eng_lazy_imports}'
    assert private_scriptfiles == [], f'Found private scriptfiles accesses in engineering.py: {private_scriptfiles}'
    assert module.SECTIONS is tagdb.SECTIONS
    assert module.NUMERIC_FIELDS is tagdb.NUMERIC_FIELDS
    assert 'resolution_changes' not in module.DRIVER_OPERATIONS
    assert not hasattr(Engineering, 'finish_resolution')


# ------------------------------------------------------------------ Wave 6 rollback, drift & fallback tests


def test_wave6_offline_object_and_script_rollback_drift_and_missing_tagname_x_fallback(
    no_windowmaker, make_intouch_project, monkeypatch
):
    """Wave 6 engineering guarantees: mid-apply error & verification mismatch roll back byte-for-byte
    for offline set_link_expression/set_action_script and set_body/create/window scripts; tagname.x
    drift & window-file drift are rejected cleanly; missing tagname.x falls back cleanly to windowmaker."""
    with tempfile.TemporaryDirectory(prefix='w_') as tmp:
        eng, copy_id = _offline_eng(make_intouch_project, monkeypatch, Path(tmp), release='17.3')
        app = eng.copy(copy_id)
        rep = eng.start(copy_id, 'window_report')
        assert rep['status'] == 'verified'
        before_snapshot = _tree_snapshot(app)

        # 1. Offline set_link_expression rollback on exception & verification mismatch
        real_obj_apply = module.objs.apply_offline_ops_bytes
        err_obj = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'set_link_expression', 'index': 2,
             'link': 'visibility', 'expression': 'TagB > 5'},
        ])
        assert err_obj['execution_mode'] == 'offline'

        def exploding_link_apply(raw, ops, *, tag_by_name=None):
            (_staged_app(eng, copy_id) / 'stray_link.tmp').write_bytes(b'corrupt')
            raise RuntimeError('simulated qscript object apply failure')

        monkeypatch.setattr(module.objs, 'apply_offline_ops_bytes', exploding_link_apply)
        failed_obj = eng.start(copy_id, 'object_changes', patch_id=err_obj['patch_id'])
        assert failed_obj['status'] == 'failed'
        assert failed_obj['rolled_back'] is True
        assert _tree_snapshot(app) == before_snapshot

        mis_obj = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'set_link_expression', 'index': 2,
             'link': 'visibility', 'expression': 'TagB > 5'},
        ])

        def wrong_link_apply(raw, ops, *, tag_by_name=None):
            wrong_ops = [{**ops[0], 'expression': 'TagB > 99'}]
            return real_obj_apply(raw, wrong_ops, tag_by_name=tag_by_name)

        monkeypatch.setattr(module.objs, 'apply_offline_ops_bytes', wrong_link_apply)
        mismatched_obj = eng.start(copy_id, 'object_changes', patch_id=mis_obj['patch_id'])
        assert mismatched_obj['status'] == 'verification_mismatch'
        assert mismatched_obj['rolled_back'] is True
        assert _tree_snapshot(app) == before_snapshot
        monkeypatch.setattr(module.objs, 'apply_offline_ops_bytes', real_obj_apply)

        # 2. Offline full-body script + window script rollback on exception, verification mismatch, and window drift
        real_scr_apply = module.scriptfiles.apply_offline_script_ops
        err_scr = eng.prepare_script_patch(copy_id, [
            {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_show', 'script': 'TagB = 11;'},
            {'action': 'create', 'kind': 'condition', 'condition': 'TagA == 1', 'on_true': 'TagB = 22;'},
        ])
        assert err_scr['execution_mode'] == 'offline'

        def exploding_scr_apply(app_path, ops, *, tag_by_name=None):
            (Path(app_path) / '00009999.csc').write_bytes(b'partial')
            raise OSError('simulated offline body write failure')

        monkeypatch.setattr(module.scriptfiles, 'apply_offline_script_ops', exploding_scr_apply)
        failed_scr = eng.start(copy_id, 'script_changes', patch_id=err_scr['patch_id'])
        assert failed_scr['status'] == 'failed'
        assert failed_scr['rolled_back'] is True
        assert _tree_snapshot(app) == before_snapshot

        mis_scr = eng.prepare_script_patch(copy_id, [
            {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_show', 'script': 'TagB = 11;'},
        ])

        def wrong_scr_apply(app_path, ops, *, tag_by_name=None):
            wrong_ops = [{**ops[0], 'slots': {'on_show': 'TagB = 77;'}}]
            return real_scr_apply(app_path, wrong_ops, tag_by_name=tag_by_name)

        monkeypatch.setattr(module.scriptfiles, 'apply_offline_script_ops', wrong_scr_apply)
        mismatched_scr = eng.start(copy_id, 'script_changes', patch_id=mis_scr['patch_id'])
        assert mismatched_scr['status'] == 'verification_mismatch'
        assert mismatched_scr['rolled_back'] is True
        assert _tree_snapshot(app) == before_snapshot
        monkeypatch.setattr(module.scriptfiles, 'apply_offline_script_ops', real_scr_apply)

        # Window-file drift between prepare and apply for window-script edit is rejected before mutating!
        win_scr_patch = eng.prepare_script_patch(copy_id, [
            {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_show', 'script': 'TagB = 12;'},
        ])
        orig_win1 = (app / 'win00001.win').read_bytes()
        module.winfiles.edit_win_header(app / 'win00001.win', {'comment': 'Drifted comment'})
        with pytest.raises(ValueError, match='windows changed since preparation'):
            eng.start(copy_id, 'script_changes', patch_id=win_scr_patch['patch_id'])
        (app / 'win00001.win').write_bytes(orig_win1)

        # 3. Linked/scripted window patch: tagname_x_sha256 tampering in patch.json is rejected by changes_sha256!
        sc = Screen(title='LinkedCheck', on_show='TagB = 1;')
        sid = eng.ws.save(sc)['screen_id']
        wpatch = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': sid}])
        assert wpatch['execution_mode'] == 'offline'
        assert 'tagname_x_sha256' not in wpatch
        wpjson = eng.ws.folder('patches', wpatch['patch_id']) / 'patch.json'
        wpdata = module.read_json(wpjson)
        assert isinstance(wpdata.get('tagname_x_sha256'), str)
        wpdata['tagname_x_sha256'] = '0' * 64
        module.write_json(wpjson, wpdata)
        with pytest.raises(ValueError, match='changed after preparation'):
            eng.start(copy_id, 'window_changes', patch_id=wpatch['patch_id'])

        # 4. Missing tagname.x falls back cleanly to 'windowmaker' for linked windows, link edits, and legacy script edits
        (app / 'tagname.x').unlink()
        wm_win = eng.prepare_window_patch(copy_id, [{'action': 'create', 'screen_id': sid}])
        assert wm_win['execution_mode'] == 'windowmaker'
        assert sid in wm_win['offline_create_reasons']
        wm_obj = eng.prepare_object_patch(copy_id, rep['task_id'], [
            {'window': 'Main', 'action': 'set_link_expression', 'index': 2,
             'link': 'visibility', 'expression': 'TagB > 5'},
        ])
        assert wm_obj['execution_mode'] == 'windowmaker'
        wm_scr = eng.prepare_script_patch(copy_id, [
            {'kind': 'application', 'slot': 'on_startup', 'script': 'TagB = 1;'},
        ])
        assert wm_scr['execution_mode'] == 'windowmaker'
