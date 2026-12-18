from __future__ import annotations

from pathlib import Path
import struct
import subprocess

import pytest

import intouch_mcp.engineering as engineering_module
import intouch_mcp.native as native
import intouch_mcp.server as server_module
import intouch_mcp.workspace as workspace_module

OFFLINE_ERROR = 'WindowMaker / native process must not be invoked in offline flow'
SUBPROCESS_OFFLINE_ERROR = 'No external process must be spawned in offline flow'

_NATIVE_GUARDED_ATTRS = (
    'launch',
    'launch_driver',
    'pin_application',
    'restore_application',
    'read_app_directory',
    'write_app_directory',
    'intouch_release',
    'check_release',
)

_RELEASE_DEFAULTS = {
    '10.5': {
        'product_version': '10.5.000',
        'win_version': 2020,
        'screen': (1024, 768),
        'save_counter': 1050,
        'app_desc': 'InTouch 2012 (10.5) Synthetic Project',
    },
    '10.6': {
        'product_version': '10.6.000',
        'win_version': 2020,
        'screen': (1280, 1024),
        'save_counter': 1060,
        'app_desc': 'InTouch 2012 R2 (10.6) Synthetic Project',
    },
    '17.3': {
        'product_version': '17.3.000',
        'win_version': 2160,
        'screen': (1920, 1080),
        'save_counter': 1730,
        'app_desc': 'InTouch 2017 Update 3 (17.3) Synthetic Project',
    },
}


def _bin_record(rid: int, data=None) -> bytes:
    """Pack a single classic InTouch binary record compatible with binscripts and resolution."""
    if data is None:
        return struct.pack('<III', 12, rid, 0)
    if isinstance(data, int):
        data = struct.pack('<i', data)
    elif isinstance(data, str):
        data = data.encode('cp1252') + b'\x00'
    return struct.pack('<IIIII', 20 + len(data), rid, 1, len(data), rid) + data


def _write_records(path: Path, *parts: bytes) -> None:
    path.write_bytes(b''.join(parts) + _bin_record(0))


def _logfont_bytes(height: int = -13, face: str = 'Arial', weight: int = 400, italic: int = 0) -> bytes:
    """Pack a 60-byte Win32 LOGFONTA payload."""
    face_b = face.encode('cp1252')[:31].ljust(32, b'\x00')
    return struct.pack('<5i8B', height, 0, 0, 0, weight, italic, 0, 0, 0, 0, 0, 0, 34) + face_b


def _build_win_bytes(
    *,
    title: str,
    win_version: int,
    screen: tuple[int, int],
    size: tuple[int, int],
    comment: str = '',
    on_show: str = '',
    while_showing: str = '',
    on_hide: str = '',
) -> bytes:
    """Build a valid synthetic .win binary with header, window scripts, and properly framed sample objects."""
    parts = [
        _bin_record(0x32),                       # FIRST_RECORD = (12, 50)
        _bin_record(0x3C, win_version),          # format version marker
        _bin_record(61, screen[0]),              # SCREEN_WIDTH
        _bin_record(62, screen[1]),              # SCREEN_HEIGHT
        _bin_record(0x13, title),                # window title
        _bin_record(0x14, comment),              # window comment
        _bin_record(0x17, b'\xdc\xe2\xeb\x00'),  # background colour
        _bin_record(0x1F, 0),                    # WINDOW_X
        _bin_record(0x20, 0),                    # WINDOW_Y
        _bin_record(33, size[0]),                # WIDTH (0x21)
        _bin_record(34, size[1]),                # HEIGHT (0x22)
        _bin_record(0xFA, 1),                    # window script section
    ]
    for script in (on_show, while_showing, on_hide):
        if script:
            parts.append(_bin_record(0xFB, 1))
            parts.append(_bin_record(0x8004, script))
        else:
            parts.append(_bin_record(0xFB, 0))

    # Object 0: Rectangle (type 9)
    parts.extend([
        _bin_record(0x2A),
        _bin_record(0x2D, 9),
        _bin_record(0x37, struct.pack('<4i', 10, 10, 210, 90)),
        _bin_record(0x35, struct.pack('<IIII', 0, 1, 1, 0x00000000)),
        _bin_record(0x36, struct.pack('<III', 0, 0x00CCCCCC, 0)),
        _bin_record(0x2F),
    ])
    # Object 1: Text (type 13) with LOGFONTA font and caption
    parts.extend([
        _bin_record(0x2A),
        _bin_record(0x2D, 13),
        _bin_record(0x37, struct.pack('<4i', 20, 20, 180, 44)),
        _bin_record(0x38, struct.pack('<2i', 20, 20)),
        _bin_record(0x35, struct.pack('<IIII', 0, 1, 1, 0x00000000)),
        _bin_record(0x23, _logfont_bytes(-14, 'Arial')),
        _bin_record(0x24, struct.pack('<I', 0)),
        _bin_record(0x25, f'{title} Heading'),
        _bin_record(0x2F),
    ])
    # Object 2: Button (type 17) with LOGFONTA, caption, and Visibility link referencing TagA
    parts.extend([
        _bin_record(0x2A),
        _bin_record(0x2D, 17),
        _bin_record(0x37, struct.pack('<4i', 20, 110, 140, 146)),
        _bin_record(0x35, struct.pack('<IIII', 0, 1, 1, 0x00000000)),
        _bin_record(0x13C, _logfont_bytes(-13, 'Tahoma')),
        _bin_record(0x25, 'Start Pump'),
        _bin_record(0x2F),
        _bin_record(0x31),
        _bin_record(0x8001),
        _bin_record(0x8002, 581),
        _bin_record(0x8004, 'TagA == 1'),
        _bin_record(0x800E),
        _bin_record(0x800F),
    ])
    parts.extend([_bin_record(0x33), _bin_record(0)])
    return b''.join(parts)


def _build_synthetic_tagname_x(*, xdb_signature: bool = False) -> bytes:
    """Build a small valid binary tagname.x (512B header + 5 tag slots) readable by tagdb."""
    def _slot(name: str, comment: str, raw_type: int, *, scope: int = 0x00, group_id: int = 1,
              flags: int = 0) -> bytearray:
        buf = bytearray(512)
        name_b = name.encode('cp1252')[:32]
        buf[0:len(name_b)] = name_b
        comm_b = comment.encode('cp1252')[:50]
        buf[33:33 + len(comm_b)] = comm_b
        buf[84] = raw_type
        buf[86] = scope
        struct.pack_into('<H', buf, 88, group_id)
        struct.pack_into('<I', buf, 328, flags)
        return buf

    # Slot 0 (id=1): $System AlarmGroup
    s0 = _slot('$System', 'Root alarm group', 0xD9, scope=0xFF, group_id=0)
    # Slot 1 (id=2): TagA MemoryDisc
    s1 = _slot('TagA', 'Pump run command', 0xD1, flags=0x01)
    s1[104] = 0
    s1[105] = 0x7A
    s1[106:108] = b'On'
    s1[122:125] = b'Off'
    # Slot 2 (id=3): TagB MemoryInt (init=10, min=0, max=100)
    s2 = _slot('TagB', 'Batch counter', 0xD3, flags=0x10)
    s2[130:133] = b'pcs'
    struct.pack_into('<iii', s2, 164, 10, 0, 100)
    # Slot 3 (id=4): RawVal MemoryReal (init=25.5, min=0.0, max=500.0)
    s3 = _slot('RawVal', 'Analog reading', 0xD5)
    s3[130:134] = b'degC'
    struct.pack_into('<fff', s3, 164, 25.5, 0.0, 500.0)
    # Slot 4 (id=5): StatusMsg MemoryMsg (max_len=80, init='Ready')
    s4 = _slot('StatusMsg', 'Operator status', 0xD7)
    s4[104] = 80
    s4[105:110] = b'Ready'

    slots = [s0, s1, s2, s3, s4]
    hdr = bytearray(512)
    struct.pack_into('<II', hdr, 0, 0xABCD1234, 8)
    struct.pack_into('<HH', hdr, 0x0C, len(slots), 0)
    if xdb_signature:
        hdr[44:48] = b'XDB_'
    else:
        struct.pack_into('<I', hdr, 44, 1)
    return bytes(hdr) + b''.join(bytes(s) for s in slots)


@pytest.fixture(autouse=True)
def intouch_10_5(monkeypatch):
    """Test WindowMaker executables are dummy files: present them as the release the UI driver was mapped on.

    Tests about other releases override native.intouch_release themselves.
    """
    monkeypatch.setattr(native, 'intouch_release', lambda executable: '10.5')


@pytest.fixture(autouse=True)
def isolate_profile(monkeypatch):
    """Never fall back to a real Windows profile if a test omits its temporary win.ini."""
    monkeypatch.delenv('LOCALAPPDATA', raising=False)


@pytest.fixture
def driver_profile(tmp_path, monkeypatch):
    """Exercise the actual driver lease against a disposable application and profile."""
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'profile'))
    ini = native.wonderware_ini()
    ini.parent.mkdir(parents=True)
    ini.write_bytes(b'[InTouch]\r\n')
    record = tmp_path / 'task.json'
    task = {}
    pinned = native.pin_application(tmp_path, record, task)
    native.write_json(record, {**task, 'status': 'running'})
    yield
    native.restore_application(pinned)


@pytest.fixture(autouse=True)
def no_real_tasklist(monkeypatch, request):
    """Avoid spawning real Windows tasklist.exe during tests unless testing running_intouch() itself."""
    monkeypatch.setattr(server_module, 'running_intouch', lambda: workspace_module.running_intouch())
    if 'running_intouch' not in request.node.name:
        monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
        monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])


@pytest.fixture
def no_windowmaker(monkeypatch):
    """Forbid invoking WindowMaker, native helpers, external processes, or per-user win.ini in offline tests."""
    def _forbid(*args, **kwargs):
        raise AssertionError(OFFLINE_ERROR)

    def _forbid_popen(*args, **kwargs):
        raise AssertionError(SUBPROCESS_OFFLINE_ERROR)

    for attr in _NATIVE_GUARDED_ATTRS:
        monkeypatch.setattr(native, attr, _forbid)

    for mod in (engineering_module, workspace_module, server_module):
        for attr in _NATIVE_GUARDED_ATTRS:
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, _forbid)

    monkeypatch.setattr(subprocess, 'Popen', _forbid_popen)
    monkeypatch.setattr(workspace_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(engineering_module, 'running_intouch', lambda: [])
    monkeypatch.setattr(server_module, 'running_intouch', lambda: [])


@pytest.fixture
def make_intouch_project(tmp_path):
    """Factory fixture producing realistic synthetic InTouch 2012 (10.5/10.6) and 2017 (17.3) project folders."""
    counter = 0

    def factory(
        release: str = '10.5',
        *,
        name: str | None = None,
        repository: str | bool | None = None,
        screen: tuple[int, int] | None = None,
        windows: list[dict] | None = None,
        dest: Path | None = None,
        include_tagname_x: bool = True,
    ) -> Path:
        nonlocal counter
        if release not in _RELEASE_DEFAULTS:
            raise ValueError(f'Unsupported synthetic release {release!r}; expected one of {tuple(_RELEASE_DEFAULTS)}')
        spec = _RELEASE_DEFAULTS[release]
        counter += 1
        app_name = name or f'App_{release.replace(".", "_")}'
        scr = screen or spec['screen']
        win_version = spec['win_version']

        project = dest if dest is not None else tmp_path / f'p_{release.replace(".", "_")}_{counter}'
        project.mkdir(parents=True, exist_ok=True)

        ini_lines = [
            '[InTouch]',
            'AppMode=2',
            f'AppName0={app_name}',
            f'AppDesc0={spec["app_desc"]}',
            f'ApplicationVersionNo={spec["save_counter"]}',
            f'WinWidth={scr[0]}',
            f'WinHeight={scr[1]}',
            'GridVisible=1',
            'GridInterval=10',
            'ViewNoClose=0',
        ]
        if repository is True:
            ini_lines.append('RepositoryName=DemoGalaxyA')
            ini_lines.append('IdeManagedApp=3')
        elif isinstance(repository, str) and repository:
            ini_lines.append(f'RepositoryName={repository}')
            ini_lines.append('IdeManagedApp=3')
        (project / 'INTOUCH.INI').write_bytes(('\r\n'.join(ini_lines) + '\r\n').encode('cp1252'))

        (project / 'vers_res.inf').write_bytes(
            f'{spec["product_version"]}\r\n{scr[0]}\r\n{scr[1]}\r\n'.encode('ascii')
        )
        (project / 'app.ver').write_bytes(f'{spec["product_version"]}\r\n'.encode('ascii'))

        if windows is None:
            windows = [
                {
                    'number': 1,
                    'title': 'Main',
                    'screen': scr,
                    'size': (scr[0], scr[1] - 90),
                    'comment': 'Main overview',
                    'on_show': 'MainLoaded = 1;',
                    'while_showing': '',
                    'on_hide': 'MainLoaded = 0;',
                },
                {
                    'number': 2,
                    'title': 'Detail',
                    'screen': (800, 600),
                    'size': (640, 480),
                    'comment': 'Legacy resolution popup',
                    'on_show': 'DetailOpen = 1;',
                    'while_showing': '',
                    'on_hide': '',
                },
            ]

        index_lines = [f'{w["number"]:>4} {w["title"]}' for w in windows]
        (project / 'ww_wdws.ndx').write_bytes(('\r\n'.join(index_lines) + '\r\n').encode('cp1252'))

        for w in windows:
            win_path = project / f'win{w["number"]:05d}.win'
            win_path.write_bytes(
                _build_win_bytes(
                    title=w['title'],
                    win_version=win_version,
                    screen=tuple(w.get('screen', scr)),
                    size=tuple(w.get('size', (scr[0], scr[1] - 90))),
                    comment=w.get('comment', ''),
                    on_show=w.get('on_show', ''),
                    while_showing=w.get('while_showing', ''),
                    on_hide=w.get('on_hide', ''),
                )
            )

        # Sample binary scripts: condition (.csc), data change (.dch), quickfunction (.nmd), application (.lgc)
        _write_records(
            project / '00000101.csc',
            _bin_record(0xE7),
            _bin_record(0x3C, win_version),
            _bin_record(0xE9, 101),
            _bin_record(0xEA, 'Condition comment'),
            _bin_record(0xEB, 1),
            _bin_record(0xEC, 'TagA == 1'),
            _bin_record(0xEB, 0),
            _bin_record(0xEB, 0),
            _bin_record(0xEB, 1),
            _bin_record(0xEF, 'TagB = 1;'),
            _bin_record(0xEB, 0),
            _bin_record(0xF1, 0),
            _bin_record(0xF2, 500),
            _bin_record(0xE8),
        )
        _write_records(
            project / '00000201.dch',
            _bin_record(0xF3),
            _bin_record(0x3C, win_version),
            _bin_record(0x116, 'TagA'),
            _bin_record(0xF5, 1),
            _bin_record(0xF6, 'TagLog = TagA;'),
        )
        _write_records(
            project / '00000301.nmd',
            _bin_record(0x118),
            _bin_record(0x3C, win_version),
            _bin_record(0x11F, 'CalcScale'),
            _bin_record(0x120, 'RawVal'),
            _bin_record(0x121, 2),
            _bin_record(0x122, 0),
            _bin_record(0x11A, 1),
            _bin_record(0x11B, 'RETURN RawVal * 2;'),
            _bin_record(0x11C),
        )
        _write_records(
            project / 'applogic.lgc',
            _bin_record(0x100),
            _bin_record(0xEB, 1),
            _bin_record(0x102, 'AppReady = 1;'),
            _bin_record(0xEB, 1),
            _bin_record(0x103, 'Heartbeat = Heartbeat + 1;'),
            _bin_record(0xEB, 0),
            _bin_record(0x105, 1000),
            _bin_record(0x101),
        )
        (project / 'OrgHeir.xml').write_text(
            '<Application><Script Name="Startup" Type="Application"/></Application>',
            encoding='utf-8',
        )
        if include_tagname_x:
            (project / 'tagname.x').write_bytes(
                _build_synthetic_tagname_x(xdb_signature=release.startswith('17.'))
            )

        return project

    return factory
