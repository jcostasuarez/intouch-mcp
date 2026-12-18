import inspect
import json
import subprocess
import sys
from types import SimpleNamespace

from intouch_mcp import uidriver
from intouch_mcp.uidriver import Driver, SELECTION_FIELDS


def _bare_driver(gui, children_map, text_map):
    drv = object.__new__(Driver)
    drv.main = 1
    drv.gui = gui
    drv.children = lambda h: list(children_map.get(h, ()))
    drv.text = lambda h: text_map.get(h, '')
    return drv


def test_script_selector_is_not_shadowed_by_object_select():
    # Driver.select (objects) once shadowed the script selector of the same name,
    # so every script edit failed with "select() takes 3 positional arguments".
    assert list(inspect.signature(Driver.select_script).parameters) == ['self', 'dialog', 'field', 'name']
    assert list(inspect.signature(Driver.select).parameters) == ['self', 'window', 'target']
    assert 'select_script(' in inspect.getsource(Driver.apply)


def test_selection_maps_controls_by_id_regardless_of_enum_order():
    # EnumChildWindows order is shuffled relative to SELECTION_FIELDS (3456, 3457, 3458, 3459).
    bar = 10
    # hwnd -> (ctrl_id, text)
    controls = {
        101: (3459, ' 40 '),   # H
        102: (3457, '20'),     # Y
        103: (9999, 'noise'),
        104: (3456, '10'),     # X
        105: (3458, '30'),     # W
    }
    gui = SimpleNamespace(
        GetClassName=lambda h: 'msctls_statusbar32' if h == bar else 'Edit',
        GetDlgCtrlID=lambda h: controls[h][0],
    )
    drv = _bare_driver(gui, {1: [bar], bar: list(controls)}, {h: v[1] for h, v in controls.items()})
    assert drv.statusbar() == bar
    assert drv.selection() == (10, 20, 30, 40)
    assert SELECTION_FIELDS == (3456, 3457, 3458, 3459)


def test_statusbar_missing_returns_none_without_stopiteration():
    gui = SimpleNamespace(GetClassName=lambda h: 'ToolbarWindow32', GetDlgCtrlID=lambda h: 0)
    drv = _bare_driver(gui, {1: [20, 21]}, {})
    assert drv.statusbar() is None
    assert drv.selection() is None


def test_describe_tolerates_vanished_child_controls():
    def get_class(h):
        if h == 2:
            raise OSError('invalid window handle')
        return 'Static' if h == 3 else 'Button'

    gui = SimpleNamespace(GetClassName=get_class, GetDlgCtrlID=lambda h: 7)
    drv = _bare_driver(gui, {1: [2, 3, 4]}, {1: 'Confirm', 3: 'Save changes?'})
    assert drv.describe(1) == {'title': 'Confirm', 'message': 'Save changes?', 'buttons': {7}}


def test_driver_init_uses_legacy_path(monkeypatch):
    launched = []
    monkeypatch.setitem(sys.modules, 'win32con', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'win32process', SimpleNamespace())
    monkeypatch.setattr(uidriver, 'legacy_path', lambda p: 'C:\\SHORT~1\\app')
    monkeypatch.setattr(uidriver.subprocess, 'Popen', lambda args: launched.append(args) or SimpleNamespace(pid=1))
    Driver('wm.exe', 'C:\\With Spaces\\app', lambda m: None)
    assert launched == [['wm.exe', 'C:\\SHORT~1\\app']]


def test_run_report_terminates_process_on_timeout(monkeypatch):
    events = []

    class HangingProcess:
        def wait(self, timeout=None):
            events.append(('wait', timeout))
            if len(events) == 1:
                raise subprocess.TimeoutExpired(cmd='wm.exe', timeout=timeout)
            return 0

        def terminate(self):
            events.append(('terminate', None))

        def kill(self):
            events.append(('kill', None))

    monkeypatch.setattr(uidriver.subprocess, 'Popen', lambda *a, **k: HangingProcess())
    output = {}
    logs = []
    uidriver.run_report({'app': 'C:\\app', 'report': {'command_line': 'wm.exe', 'timeout': 5}}, output, logs.append)
    assert output['report_exit'] is None
    assert ('terminate', None) in events
    assert any('timed out' in line for line in logs)


def test_main_appends_log_and_writes_result_atomically_once(tmp_path, monkeypatch, driver_profile):
    job_file = tmp_path / 'driver_job.json'
    job_file.write_text(json.dumps({'app': str(tmp_path), 'wm_exe': 'wm.exe', 'windows': [{}]}), encoding='utf-8')
    writes = []
    real_write_json = uidriver.write_json

    def spy_write_json(path, data):
        writes.append((path, dict(data)))
        return real_write_json(path, data)

    def fake_run_once(job, log):
        log('line one')
        log('line two')
        return {'edits': [], 'objects': [], 'error': None, 'exit_code': 0, 'still_running': False}, True, None

    def fake_run_report(job, output, log):
        log('report done')
        output['report_exit'] = 0

    monkeypatch.setattr(uidriver, 'write_json', spy_write_json)
    monkeypatch.setattr(uidriver, 'run_once', fake_run_once)
    monkeypatch.setattr(uidriver, 'run_report', fake_run_report)

    assert uidriver.main(str(job_file)) == 0
    assert len(writes) == 1
    assert writes[0][0] == tmp_path / 'driver_result.json'
    assert writes[0][1]['report_exit'] == 0
    log_lines = (tmp_path / 'driver.log').read_text(encoding='utf-8').splitlines()
    assert len(log_lines) == 3
    assert log_lines[0].endswith('line one')
    assert log_lines[1].endswith('line two')
    assert log_lines[2].endswith('report done')
