"""Synthetic reproductions of InTouch 2017 Update 3 lab observations."""
import configparser
import sys

import pytest

from intouch_mcp import design, engineering, native, winbuilder, winobjects
from intouch_mcp.common import read_json, tree_digest, write_json
from intouch_mcp.workspace import Workspace, check_native_project


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'profile'))
    path = native.wonderware_ini()
    path.parent.mkdir(parents=True)
    record = tmp_path / 'task.json'
    app = tmp_path / 'application'
    app.mkdir()
    return path, record, app


@pytest.mark.parametrize('baseline', [True, False])
def test_database_paths_survive_restart_and_preserve_other_edits(profile, baseline):
    path, record, app = profile
    initial = (
        b'[InTouch]\r\nApplicationDirectory=previous\r\n'
        b'[Database Dump]\r\nApplicationDirectory=old_app\r\nCsvFile=old_export.csv\r\n'
        b'[Database Load]\r\nCSVFile = old_import.csv\r\nApplicationDirectory=old_load\r\n'
        b'[Other]\r\nCsvFile=\x81\r\n'
    )
    path.write_bytes(initial)
    native.pin_application(app, record, {'operation': 'load_tags'})
    info = read_json(record)['app_directory']
    assert 'old_export' not in str(info) and 'old_import' not in str(info)
    dump = record.parent / 'baseline' if baseline else record.parent
    data = path.read_bytes().replace(b'old_app', str(app).encode('cp1252'))
    data = data.replace(b'old_load', str(app).encode('cp1252'))
    data = data.replace(b'old_export.csv', str(dump / 'tags.csv').encode('cp1252'))
    data = data.replace(b'CSVFile = old_import.csv', f'CsvFile={record.parent / "changes.csv"}'.encode('cp1252'))
    path.write_bytes(data + b'Keep=other edit\r\n')
    assert native.restore_application(info)['restored']
    assert path.read_bytes() == initial + b'Keep=other edit\r\n'
    assert not native._profile_paths()[2].exists()
    # Also cover a restart after journal removal but before task persistence.
    assert native.restore_application(read_json(record)['app_directory'])['restored']


@pytest.mark.parametrize('operation,section,filename', [
    ('test_tags', 'Database Load', 'changes.csv'),
    ('export_tags', 'Database Dump', 'tags.csv'),
])
def test_database_removes_only_new_owned_paths(profile, operation, section, filename):
    path, record, app = profile
    original = b'[InTouch]\r\nApplicationDirectory=previous\r\n'
    path.write_bytes(original)
    info = native.pin_application(app, record, {'operation': operation})
    path.write_bytes(path.read_bytes() + (
        f'[{section}]\r\nApplicationDirectory={app}\r\nCsvFile={record.parent / filename}\r\n'
    ).encode('cp1252'))
    native.restore_application(info)
    assert path.read_bytes() == original


def test_database_preserves_user_selection_and_does_not_restore_unrelated_csv(profile):
    path, record, app = profile
    path.write_bytes(b'[InTouch]\r\nApplicationDirectory=before\r\n[Database Load]\r\nCsvFile=old.csv\r\n')
    info = native.pin_application(app, record, {'operation': 'load_tags'})
    native.write_app_directory('other')
    new = path.read_bytes().replace(b'old.csv', b'user.csv') + b'[Database Dump]\r\nMessageBox=0\r\n'
    path.write_bytes(new + f'ApplicationDirectory={app}\r\n'.encode('cp1252'))
    assert native.restore_application(info)['left_alone'] == 'other'
    assert path.read_bytes() == new


def test_damaged_database_recovery_stays_pending(profile):
    path, record, app = profile
    path.write_bytes(b'[InTouch]\r\nApplicationDirectory=old\r\n')
    info = native.pin_application(app, record, {'operation': 'load_tags'})
    journal = native._profile_paths()[2]
    saved = read_json(journal)
    saved['database_paths']['[database load]'] = {'csvfile': '00'}
    write_json(journal, saved)
    with pytest.raises(ValueError, match='Damaged database'):
        native.restore_application(info)
    assert journal.is_file()
    with pytest.raises(ValueError, match='Pending'):
        native.pin_application(app, record, {'operation': 'export_tags'})


@pytest.mark.parametrize('duplicate', [
    b'[database DUMP]\r\n', b'CSVFILE = duplicate.csv\r\n', b'ApplicationDirectory=other\r\n',
])
def test_ambiguous_database_profile_stops_before_redirection(profile, duplicate):
    path, record, app = profile
    initial = (b'[InTouch]\r\nApplicationDirectory=previous\r\n'
               b'[Database Dump]\r\nApplicationDirectory=old\r\nCsvFile=old.csv\r\n' + duplicate)
    path.write_bytes(initial)
    with pytest.raises(ValueError, match='Duplicate database'):
        native.pin_application(app, record, {'operation': 'load_tags'})
    assert path.read_bytes() == initial
    assert not record.exists() and not native._profile_paths()[2].exists()


def test_database_recovery_retries_after_interrupted_write(profile, monkeypatch):
    path, record, app = profile
    original = b'[InTouch]\r\nApplicationDirectory=old\r\n'
    path.write_bytes(original)
    info = native.pin_application(app, record, {'operation': 'export_tags'})
    suffix = f'[Database Dump]\r\nCsvFile={record.parent / "tags.csv"}\r\n'.encode('cp1252')
    path.write_bytes(path.read_bytes() + suffix)
    write = native.atomic_write_bytes

    def fail_second_write(target, data):
        if data == original:
            raise OSError('interrupted CSV path restoration')
        write(target, data)

    with monkeypatch.context() as context:
        context.setattr(native, 'atomic_write_bytes', fail_second_write)
        with pytest.raises(OSError, match='interrupted'):
            native.restore_application(info)
    assert path.read_bytes() == original + suffix
    assert native._profile_paths()[2].is_file()
    assert native.restore_application(read_json(record)['app_directory'])['restored']
    assert path.read_bytes() == original and not native._profile_paths()[2].exists()


def test_viewer_geometry_comparison_is_read_only(tmp_path, make_intouch_project, no_windowmaker):
    """Replay the 17.3 display delta without starting a viewer or editing the source during comparison."""
    src = make_intouch_project('17.3')
    ini = src / 'INTOUCH.INI'
    before = b'WinFullScreen=1\r\nWinLeft=-8\r\nWinTop=-8\r\nWinWidth=2570\r\nWinHeight=1244\r\n'
    after = b'WinFullScreen=0\r\nWinLeft=78\r\nWinTop=78\r\nWinWidth=1916\r\nWinHeight=900\r\n'
    original = ini.read_bytes().replace(b'WinWidth=1920\r\nWinHeight=1080\r\n', before)
    assert original.count(before) == 1
    ini.write_bytes(original)
    baseline = tree_digest(src)
    eng = engineering.Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    copy_id = eng.copy_project(str(src))['copy_id']
    app = eng.copy(copy_id)
    assert tree_digest(app) == baseline and eng.compare_copy(copy_id)['identical']

    # Inject the observed change outside the server, exactly as an external writer could.
    target = app / 'INTOUCH.INI'
    target.write_bytes(original.replace(before, after))
    changed = tree_digest(app)
    result = eng.compare_copy(copy_id)
    assert not result['identical'] and changed != baseline
    assert result['configuration'] == {
        'WinFullScreen': {'before': '1', 'after': '0'},
        'WinLeft': {'before': '-8', 'after': '78'},
        'WinTop': {'before': '-8', 'after': '78'},
        'WinWidth': {'before': '2570', 'after': '1916'},
        'WinHeight': {'before': '1244', 'after': '900'},
    }
    assert result['windows'] == result['scripts'] == result['history'] == []
    assert not result['tag_dictionary']['changed']
    assert tree_digest(src) == baseline and tree_digest(app) == changed
    target.write_bytes(original)
    assert eng.compare_copy(copy_id)['identical']
    assert tree_digest(src) == tree_digest(app) == baseline


def test_description_fragments_survive_configuration_and_undo(tmp_path, make_intouch_project):
    src = make_intouch_project('17.3', repository=True)
    path = src / 'INTOUCH.INI'
    fragment = b'AppDesc1=\r\nextra words here.\r\nextra words here. \r\nAppDesc2=\r\n'
    original = path.read_bytes().replace(b'[InTouch]\r\n', b'[InTouch]\r\n' + fragment)
    path.write_bytes(original)
    before = tree_digest(src)
    eng = engineering.Engineering(Workspace(tmp_path / 'ws', [src]))
    copy = eng.copy_project(str(src))
    assert copy['native_blocked']
    app = eng.copy(copy['copy_id'])
    with pytest.raises(ValueError, match='Galaxy'):
        check_native_project(app)
    result = eng.settings(copy['copy_id'], {'GridInterval': 9})
    assert result['status'] == 'verified'
    assert (app / 'INTOUCH.INI').read_bytes() == original.replace(b'GridInterval=10', b'GridInterval=9')
    assert eng.restore_backup(result['task_id'])['status'] == 'restored'
    assert tree_digest(src) == tree_digest(app) == before


@pytest.mark.parametrize('bad', ['broken line', 'AppDesc1=\ninvalid data', 'AppDesc1=\nRepositoryName\nAppDesc2='])
def test_other_invalid_settings_are_still_rejected(bad):
    with pytest.raises(configparser.Error):
        engineering._intouch_settings(f'[InTouch]\n{bad}\nGridInterval=10\n'.encode())


@pytest.mark.skipif(sys.platform != 'win32', reason='Uses installed Windows font metrics')
@pytest.mark.parametrize('size,bold,expected', [(14, False, 22), (20, True, 32)])
def test_2017_label_height_comes_from_font_not_layout_box(size, bold, expected):
    screen = design.Screen(title='Test', objects=[
        design.Graphic(id=f't{i}', kind='text', text='Label', x=20, y=i*80, width=400,
                       height=height, font='Arial', font_size=size, bold=bold)
        for i, height in enumerate((32, 40, 52))
    ])
    raw = winbuilder.build_win_bytes(screen, format_version=2160)
    doc = winobjects.parse_win(raw, strict=True)
    assert not winbuilder.screen_mismatches(screen, doc, tag_by_name=None, window_numbers={})
    assert [obj.bbox[3] - obj.bbox[1] for obj in doc.objects] == [expected] * 3
