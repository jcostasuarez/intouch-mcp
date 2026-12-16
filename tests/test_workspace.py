from pathlib import Path
from types import SimpleNamespace

import pytest
from windowsmaker_mcp import native
from windowsmaker_mcp.common import read_json
from windowsmaker_mcp.design import Screen
from windowsmaker_mcp.workspace import Workspace, application_info
import windowsmaker_mcp.workspace as module


@pytest.fixture
def workspace(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp('w').resolve()
    project = root / 'source'
    project.mkdir()
    (project / 'INTOUCH.INI').write_text('[InTouch]\nAppMode=2\n')
    (project / 'ww_wdws.ndx').write_text('  1 Existing\n')
    wm = root / 'wm.exe'
    wm.write_bytes(b'test-only')
    monkeypatch.setattr(module, 'running_intouch', lambda: [])
    # Never touch the real per-user win.ini; this one points at the source like Application Manager does.
    monkeypatch.setenv('LOCALAPPDATA', str(root / 'localappdata'))
    (root / 'localappdata' / 'Wonderware').mkdir(parents=True)
    (root / 'localappdata' / 'Wonderware' / 'win.ini').write_bytes(
        f'[InTouch]\r\nApplicationDirectory={project}\r\nApplicationDirectory.IView=\r\n[Other]\r\nX=1\r\n'.encode())
    return Workspace(root / 'a', [project], wm)


def test_workspace_fixture_never_uses_repo_work_dir(workspace):
    repo_work = Path(__file__).resolve().parents[1] / 'work'
    assert not workspace.root.is_relative_to(repo_work)


def test_immutable_drafts_and_path_traversal(workspace):
    one = workspace.save(Screen(title='One'))
    two = workspace.save(Screen(title='Two'))
    assert one['screen_id'] != two['screen_id']
    assert workspace.load(one['screen_id']).title == 'One'
    with pytest.raises(ValueError):
        workspace.load('../../source')
    with pytest.raises(ValueError):
        workspace.project(str(workspace.root.parent))


def test_preparation_never_copies_or_modifies_source(workspace):
    screen = workspace.save(Screen(title='New'))
    source = workspace.projects[0]
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    job = workspace.prepare(screen['screen_id'], str(source))
    assert not Path(job['target_project']).exists()
    assert before == {p.name: p.read_bytes() for p in source.iterdir()}
    command = (workspace.folder('jobs', job['job_id']) / 'import.txt').read_bytes()
    assert command.startswith(b'.WINDOWMAKERCOMMANDFILE\r\n.VERSION=1\r\n')
    assert b'.WINDOWCREATE\r\n' in command
    assert b'.WINDOWDELETE' not in command


def test_existing_window_rejected(workspace):
    screen = workspace.save(Screen(title='existing'))
    with pytest.raises(ValueError, match='already exists'):
        workspace.prepare(screen['screen_id'], str(workspace.projects[0]))


def test_running_editor_blocks_before_copy(workspace, monkeypatch):
    screen = workspace.save(Screen(title='New'))
    job = workspace.prepare(screen['screen_id'], None)
    monkeypatch.setattr(module, 'running_intouch', lambda: [{'name': 'wm.exe', 'pid': 100}])
    assert workspace.execute(job['job_id'])['status'] == 'blocked'
    assert not Path(job['target_project']).exists()


def test_stale_source_lock_is_not_removed(workspace):
    screen = workspace.save(Screen(title='New'))
    source = workspace.projects[0]
    (source / 'appedit.lok').write_text('WindowMaker')
    job = workspace.prepare(screen['screen_id'], str(source))
    assert workspace.execute(job['job_id'])['status'] == 'blocked'
    assert (source / 'appedit.lok').read_text() == 'WindowMaker'


def test_changed_command_rejected_before_launch(workspace):
    screen = workspace.save(Screen(title='New'))
    job = workspace.prepare(screen['screen_id'], None)
    (workspace.folder('jobs', job['job_id']) / 'import.txt').write_text('.WINDOWDELETE')
    with pytest.raises(ValueError, match='changed'):
        workspace.execute(job['job_id'])
    assert not Path(job['target_project']).exists()


def test_native_result_requires_saved_window(workspace, monkeypatch):
    class Finished:
        pid = 123
        returncode = 0
        def poll(self):
            return 0
    monkeypatch.setattr(module, 'launch', lambda *a, **k: Finished())
    screen = workspace.save(Screen(title='New'))
    job = workspace.prepare(screen['screen_id'], str(workspace.projects[0]))
    workspace.execute(job['job_id'])
    assert workspace.status(job['job_id'])['status'] == 'import_failed'
    assert 'New' not in (workspace.projects[0] / 'ww_wdws.ndx').read_text()


def test_success_is_only_in_disposable_copy(workspace, monkeypatch):
    class Finished:
        pid = 123
        returncode = 0
        def poll(self):
            return 0
    def launch(executable, parameters, cwd, allow_elevation):
        (Path(cwd) / 'ww_wdws.ndx').write_text(' 1 Existing\n 2 New\n')
        return Finished()
    monkeypatch.setattr(module, 'launch', launch)
    screen = workspace.save(Screen(title='New'))
    job = workspace.prepare(screen['screen_id'], str(workspace.projects[0]))
    workspace.execute(job['job_id'])
    assert workspace.status(job['job_id'])['status'] == 'imported'
    assert 'New' not in (workspace.projects[0] / 'ww_wdws.ndx').read_text()


def test_hide_window_targets_are_required_and_resolved(workspace):
    from windowsmaker_mcp.design import Graphic, popup_window
    close_other = Graphic(id='back', kind='button', x=10, y=10, width=80, height=30, text='Volver', hide_window='Existing')
    saved = workspace.save(popup_window('Detalle', 300, 150, [close_other]))
    assert saved['required_windows'] == ['Existing']
    assert saved['window'] == {'type': 'Popup', 'left': 490, 'top': 309, 'width': 300, 'height': 150}
    assert workspace.prepare(saved['screen_id'], str(workspace.projects[0]))['title'] == 'Detalle'
    with pytest.raises(ValueError, match='blank application'):
        workspace.prepare(saved['screen_id'], None)
    missing = workspace.save(popup_window('Detalle', 300, 150, [close_other.model_copy(update={'hide_window': 'Gone'})]))
    with pytest.raises(ValueError, match='Gone'):
        workspace.prepare(missing['screen_id'], str(workspace.projects[0]))


def test_application_info_keeps_all_digit_name_and_description_as_str(tmp_path):
    (tmp_path / 'INTOUCH.INI').write_bytes(
        b'[InTouch]\r\nAppName0=00123\r\nAppDesc0=2026\r\nApplicationVersionNo=42\r\nWinWidth=1280\r\nWinHeight=768\r\n'
    )
    info = application_info(tmp_path)
    assert info == {
        'name': '00123',
        'description': '2026',
        'save_counter': 42,
        'viewer_width': 1280,
        'viewer_height': 768,
    }
    assert isinstance(info['name'], str)
    assert isinstance(info['description'], str)


@pytest.mark.parametrize('encoding', ['utf-16', 'utf-16-le', 'utf-16-be', 'utf-8'])
def test_inspect_rejects_utf16_and_utf8_xxe(workspace, encoding):
    project = workspace.projects[0]
    xml = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Root/>'
    (project / 'OrgHeir.xml').write_bytes(xml.encode(encoding))
    with pytest.raises(ValueError, match='External entities'):
        workspace.inspect(str(project))


def test_inspect_accepts_valid_utf16_orgheir(workspace):
    project = workspace.projects[0]
    xml = '<?xml version="1.0" encoding="utf-16"?><Root><Script Name="S1"/></Root>'
    (project / 'OrgHeir.xml').write_bytes(xml.encode('utf-16'))
    info = workspace.inspect(str(project))
    assert info['scripts'] == [{'Name': 'S1'}]


def test_running_intouch_detects_aaide_and_safe_off_windows(monkeypatch):
    csv_output = (
        '"explorer.exe","100","Console","1","10 K"\r\n'
        '"aaIDE.exe","202","Console","1","50 K"\r\n'
        '"wm.exe","303","Console","1","40 K"\r\n'
    ).encode('utf-8')
    monkeypatch.setattr(module.os, 'name', 'nt')
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=csv_output))
    assert module.running_intouch() == [{'name': 'aaIDE.exe', 'pid': 202}, {'name': 'wm.exe', 'pid': 303}]

    monkeypatch.setattr(module.os, 'name', 'posix')
    assert module.running_intouch() == []


def test_unknown_after_server_restart_restores_win_ini_and_persists(workspace, monkeypatch):
    class StillRunning:
        pid = 555
        returncode = None
        def poll(self):
            return None

    source = workspace.projects[0]
    monkeypatch.setattr(module, 'launch', lambda *a, **k: StillRunning())
    screen = workspace.save(Screen(title='Restarted'))
    job = workspace.prepare(screen['screen_id'], str(source))
    workspace.execute(job['job_id'])
    assert native.read_app_directory() == job['target_project']

    # Simulate server restart: in-memory process map is empty.
    workspace.processes.clear()
    status = workspace.status(job['job_id'])
    assert status['status'] == 'unknown_after_server_restart'
    assert status['app_directory']['restored'] is True
    assert native.read_app_directory() == str(source)
    persisted = read_json(workspace.folder('jobs', job['job_id']) / 'job.json')
    assert persisted['status'] == 'unknown_after_server_restart'
    assert persisted['app_directory']['restored'] is True


def test_execute_cleans_up_orphaned_copy_on_launch_failure(workspace, monkeypatch):
    source = workspace.projects[0]
    screen = workspace.save(Screen(title='FailedLaunch'))
    job = workspace.prepare(screen['screen_id'], str(source))

    def fail_elevation(*a, **k):
        exc = OSError('requires elevation')
        exc.winerror = 740
        raise exc

    monkeypatch.setattr(module, 'launch', fail_elevation)
    result = workspace.execute(job['job_id'])
    assert result['status'] == 'requires_elevation'
    assert not Path(job['target_project']).exists()
    assert native.read_app_directory() == str(source)

    # Also cleans up on unexpected launch errors.
    job2 = workspace.prepare(screen['screen_id'], str(source))
    monkeypatch.setattr(module, 'launch', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    with pytest.raises(RuntimeError, match='boom'):
        workspace.execute(job2['job_id'])
    assert not Path(job2['target_project']).exists()
    assert native.read_app_directory() == str(source)
