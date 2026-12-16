"""InTouch release gate: command files on 10.5/10.6 and 17.x, the UI driver only on 10.5."""
import sys
from types import SimpleNamespace

import pytest

import windowsmaker_mcp.native as native
from windowsmaker_mcp.native import intouch_release as real_intouch_release  # bound before the autouse fixture
from windowsmaker_mcp.workspace import application_info
import windowsmaker_mcp.workspace as ws_module
from test_engineering import edit, engineering, fake_driver, scripted, module  # noqa: F401  (fixtures)
from test_workspace import workspace  # noqa: F401  (fixture)


@pytest.mark.parametrize('product, release', [('10.5', '10.5'), ('10.6.100', '10.6'), ('17.0', '17.0'),
                                              ('17.3.000', '17.3'), ('17.4.12', '17.4'), (' 10.05.1 ', '10.5'),
                                              (None, None), ('', None), ('build 7', None)])
def test_release_from_product_version(monkeypatch, product, release):
    monkeypatch.setattr(native, 'product_version', lambda executable: product)
    assert real_intouch_release('wm.exe') == release


@pytest.mark.parametrize('release, command_ok, driver_ok', [
    ('10.5', True, True),
    ('10.6', True, False),
    ('17.0', True, False),
    ('17.3', True, False),
    ('17.4', True, False),
    ('17.12', True, False),
    ('10.4', False, False),
    ('20.1', False, False),
    (None, False, False),
])
def test_check_release(monkeypatch, release, command_ok, driver_ok):
    monkeypatch.setattr(native, 'intouch_release', lambda executable: release)
    assert native.is_supported_command_file_release(release) is command_ok
    for ui_driver, ok in ((False, command_ok), (True, driver_ok)):
        if ok:
            assert native.check_release('wm.exe', ui_driver) == release
        else:
            with pytest.raises(ValueError, match='only support InTouch') as exc_info:
                native.check_release('wm.exe', ui_driver)
            if ui_driver:
                assert 'Map the dialogs' in str(exc_info.value)
            else:
                assert 'Map the dialogs' not in str(exc_info.value)


def test_product_version_falls_back_to_fixed_file_info(monkeypatch):
    def fake_get_file_version_info(path, subblock):
        if subblock == r'\VarFileInfo\Translation':
            raise OSError('no translation table')
        if subblock == '\\':
            return {'ProductVersionMS': (17 << 16) | 4, 'ProductVersionLS': (100 << 16) | 2}
        raise AssertionError(f'unexpected subblock {subblock}')

    monkeypatch.setitem(sys.modules, 'win32api', SimpleNamespace(GetFileVersionInfo=fake_get_file_version_info))
    assert native.product_version('wm.exe') == '17.4.100.2'
    assert real_intouch_release('wm.exe') == '17.4'


def test_write_app_directory_preserves_invalid_cp1252_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    ini = tmp_path / 'Wonderware' / 'win.ini'
    ini.parent.mkdir(parents=True)
    # 0x81, 0x8d, 0x90 are undefined in cp1252 and previously crashed decode(replace)->encode(cp1252).
    ini.write_bytes(
        b'[Other]\r\nRaw=\x81\x8d\x90\r\n'
        b'[InTouch]\r\nApplicationDirectory=C:\\Old\r\nOtherKey=\x81keep\r\n'
    )
    assert native.write_app_directory(r'C:\NewApp') is True
    updated = ini.read_bytes()
    assert b'Raw=\x81\x8d\x90\r\n' in updated
    assert b'OtherKey=\x81keep\r\n' in updated
    assert b'ApplicationDirectory=C:\\NewApp\r\n' in updated
    assert b'C:\\Old' not in updated

    with pytest.raises(ValueError, match='cp1252'):
        native.write_app_directory('C:\\bad\u2265path')


def test_elevated_process_wait_failed_and_close(monkeypatch):
    closed = []

    class FakeHandle:
        def Close(self):
            closed.append(True)

    fake_win32process = SimpleNamespace(GetProcessId=lambda h: 4242, GetExitCodeProcess=lambda h: 0)
    fake_win32event = SimpleNamespace(WaitForSingleObject=lambda h, ms: native.WAIT_FAILED)
    monkeypatch.setitem(sys.modules, 'win32process', fake_win32process)
    monkeypatch.setitem(sys.modules, 'win32event', fake_win32event)

    proc = native.ElevatedProcess(FakeHandle())
    assert proc.pid == 4242
    assert proc.poll() == -1
    assert proc.returncode == -1
    assert proc.handle is None
    assert len(closed) == 1
    # Calling close() and poll() again is safe and idempotent.
    proc.close()
    assert proc.poll() == -1
    assert len(closed) == 1


def test_driver_task_refused_on_2017_before_anything_runs(scripted, monkeypatch):  # noqa: F811
    eng, copy_id = scripted
    patch = eng.prepare_script_patch(copy_id, edit())
    launched = []
    monkeypatch.setattr(module, 'launch_driver', lambda *a, **k: launched.append(a))
    monkeypatch.setattr(native, 'intouch_release', lambda executable: '17.3')
    with pytest.raises(ValueError, match='UI driver only support InTouch 10.5'):
        eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])
    tasks = eng.ws.root / 'tasks'
    assert launched == [] and not (tasks.is_dir() and any(tasks.iterdir()))
    # The same patch still applies once the release is supported.
    monkeypatch.setattr(native, 'intouch_release', lambda executable: '10.5')
    monkeypatch.setattr(module, 'launch_driver', fake_driver())
    assert eng.status(eng.start(copy_id, 'script_changes', patch_id=patch['patch_id'])['task_id'])['status'] == 'verified'


def test_application_info_reports_repository(tmp_path):
    (tmp_path / 'INTOUCH.INI').write_bytes(
        b'[InTouch]\r\nAppMode=2\r\nAppName0=DemoApp\r\nAppDesc0=Demo application\r\n'
        b'RepositoryName=DemoGalaxyA\r\nIdeManagedApp=3\r\nApplicationVersionNo=123\r\n'
        b'WinWidth=1920\r\nWinHeight=1080\r\n[Other]\r\nAppName0=ignored\r\n')
    assert application_info(tmp_path) == {
        'name': 'DemoApp', 'description': 'Demo application', 'repository': 'DemoGalaxyA',
        'ide_managed': 3, 'save_counter': 123, 'viewer_width': 1920, 'viewer_height': 1080}
    assert application_info(tmp_path / 'missing') == {}


def test_inspect_warns_about_the_repository(workspace):  # noqa: F811
    project = workspace.projects[0]
    assert 'repository_warning' not in workspace.inspect(str(project))
    with open(project / 'INTOUCH.INI', 'ab') as ini:
        ini.write(b'\r\n[InTouch]\r\nRepositoryName=DemoGalaxyB\r\n')
    result = workspace.inspect(str(project))
    assert result['application']['repository'] == 'DemoGalaxyB'
    assert result['repository_warning'] == ws_module.REPOSITORY_WARNING
