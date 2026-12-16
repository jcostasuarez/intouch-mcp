"""Window resolution: header parsing and the prepare/apply/verify flow (UI driver simulated)."""
from pathlib import Path
import json
import shutil
import struct
import tempfile

import pytest

from windowsmaker_mcp import resolution as res
from windowsmaker_mcp import tlv
import windowsmaker_mcp.engineering as module
from windowsmaker_mcp.workspace import Workspace
import windowsmaker_mcp.workspace as ws_module
from test_engineering import Finished, engineering  # noqa: F401  (fixture)


@pytest.fixture
def workspace(monkeypatch):
    """Short-path workspace fixture (stays under InTouch's 114-char limit even inside deep worktrees)."""
    root = Path(tempfile.mkdtemp(prefix='wm_')).resolve()
    try:
        project = root / 'source'
        project.mkdir()
        (project / 'INTOUCH.INI').write_text('[InTouch]\nAppMode=2\n')
        (project / 'ww_wdws.ndx').write_text('  1 Existing\n')
        wm = root / 'wm.exe'
        wm.write_bytes(b'test-only')
        monkeypatch.setattr(ws_module, 'running_intouch', lambda: [])
        monkeypatch.setenv('LOCALAPPDATA', str(root / 'localappdata'))
        (root / 'localappdata' / 'Wonderware').mkdir(parents=True)
        (root / 'localappdata' / 'Wonderware' / 'win.ini').write_bytes(
            f'[InTouch]\r\nApplicationDirectory={project}\r\nApplicationDirectory.IView=\r\n[Other]\r\nX=1\r\n'.encode())
        yield Workspace(root / 'a', [project], wm)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def record(ident: int, value: int) -> bytes:
    return struct.pack('<6i', 24, ident, 1, 4, ident, value)


def window_bytes(screen, size, body=None, title='Existing') -> bytes:
    """Header laid out like a WindowMaker 10.5 .win file (record ids and order observed in real files)."""
    tail = struct.pack('<6i', 12, 0x33, 0, 12, 0, 0) if body is None else body
    return (struct.pack('<3i', 12, 50, 0) + record(60, 2020) + struct.pack('<3i', 12, 17, 0)
            + record(61, screen[0]) + record(62, screen[1]) + record(18, 619)
            + tlv.build_record(19, title.encode('cp1252') + b'\0').to_bytes()
            + record(33, size[0]) + record(34, size[1]) + record(58, 1417674752) + tail)


def test_header_reads_screen_and_size():
    values = res.header(window_bytes([1920, 1200], [1920, 1055]))
    assert (values[61], values[62], values[33], values[34]) == (1920, 1200, 1920, 1055)
    with pytest.raises(ValueError, match='Not a WindowMaker'):
        res.header(b'\0' * 64)
    with pytest.raises(ValueError, match='lacks records'):
        res.header(struct.pack('<3i', 12, 50, 0) + record(61, 1024))


def test_size_check_allows_an_unscaled_title_bar_only():
    # "DemoPad" 1191x482 at 1920x1200 is 635x315 at 1024x768 (pure ratio: 635x308).
    assert res.size_matches([635, 315], [635, 308]) and res.size_matches([1024, 675], [1024, 675])
    assert not res.size_matches([640, 308], [635, 308])      # width is never padded
    assert not res.size_matches([635, 330], [635, 308])      # far more than a title bar
    assert not res.size_matches([635, 300], [635, 308])      # smaller than planned


def test_plan_scales_only_windows_at_another_resolution():
    windows = [{'window': 'Big', 'file': 'win00001.win', 'screen': [1920, 1200], 'size': [1920, 1055]},
               {'window': 'Fine', 'file': 'win00002.win', 'screen': [1024, 768], 'size': [1024, 675]}]
    review = res.plan(windows, [1024, 768])
    assert [r['window'] for r in review] == ['Big'] and review[0]['size_expected'] == [1024, 675]
    assert res.plan(windows, [1024, 768], ['fine']) == []
    for bad in (['Missing'], ['Big', 'big'], [], 'Big'):
        with pytest.raises(ValueError):
            res.plan(windows, [1024, 768], bad)


@pytest.fixture
def mixed(engineering, monkeypatch):  # noqa: F811
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    (app / 'ww_wdws.ndx').write_text('  1 Existing\n  2 Fine\n')
    (app / 'win00001.win').write_bytes(window_bytes([1920, 1200], [1920, 1055]))
    (app / 'win00002.win').write_bytes(window_bytes([1024, 768], [1024, 675], title='Fine'))
    monkeypatch.setattr(res, 'screen_size', lambda: [1024, 768])
    return eng, copy_id, app


def fake_driver(convert=True, touch_other=False, error=None):
    def launch_driver(job_path, cwd, allow_elevation=False):
        job = json.loads(Path(job_path).read_text(encoding='utf-8'))
        app = Path(job['app'])
        assert all(group['ops'] == [] for group in job['windows'])
        if convert:
            (app / 'win00001.win').write_bytes(window_bytes([1024, 768], [1024, 675]))
        if touch_other:
            (app / 'win00002.win').write_bytes(window_bytes([1024, 768], [1024, 600], title='Fine'))
        result = {'edits': [], 'objects': [], 'error': error, 'exit_code': 0, 'still_running': False,
                  'save_popups': []}
        Path(job_path).with_name('driver_result.json').write_text(json.dumps(result), encoding='utf-8')
        return Finished(0)
    return launch_driver


def test_resolution_conversion_verified(mixed, no_windowmaker):
    eng, copy_id, app = mixed
    listing = eng.window_resolutions(copy_id)
    assert listing['not_at_screen_resolution'] == ['Existing']
    patch = eng.prepare_resolution_patch(copy_id)
    assert patch['execution_mode'] == 'offline'
    assert [r['window'] for r in patch['review']] == ['Existing']
    task = eng.start(copy_id, 'resolution_changes', patch_id=patch['patch_id'])
    result = eng.status(task['task_id'])
    assert result['status'] == 'verified', result
    assert result['execution_mode'] == 'offline'
    assert result['rolled_back'] is False
    assert result['windows'] == [{'window': 'Existing', 'screen': [1024, 768], 'size': [1024, 675]}]
    with pytest.raises(ValueError, match='already applied'):
        eng.start(copy_id, 'resolution_changes', patch_id=patch['patch_id'])


def test_resolution_conversion_rolls_back(mixed, no_windowmaker, monkeypatch):
    eng, copy_id, app = mixed
    before = {name: (app / name).read_bytes() for name in ('win00001.win', 'win00002.win')}

    # 1. Verification mismatch: target window not converted to planned resolution
    patch1 = eng.prepare_resolution_patch(copy_id)
    monkeypatch.setattr(res, 'convert_offline', lambda a, target, windows=None: {'converted': [], 'skipped': [], 'removed_caches': [], 'vers_res_updated': False})
    res1 = eng.start(copy_id, 'resolution_changes', patch_id=patch1['patch_id'])
    assert res1['status'] == 'verification_mismatch' and res1['rolled_back'] is True
    assert any('not at the planned resolution' in p for p in res1['problems'])
    assert {name: (app / name).read_bytes() for name in before} == before

    # 2. Verification mismatch: untouched window modified unexpectedly
    patch2 = eng.prepare_resolution_patch(copy_id)
    real_convert = module.res.convert_offline

    def touch_other(a, target, windows=None):
        (Path(a) / 'win00001.win').write_bytes(window_bytes([1024, 768], [1024, 675]))
        (Path(a) / 'win00002.win').write_bytes(window_bytes([1024, 768], [1024, 600], title='Fine'))
        return {'converted': [], 'skipped': [], 'removed_caches': [], 'vers_res_updated': False}

    monkeypatch.setattr(res, 'convert_offline', touch_other)
    res2 = eng.start(copy_id, 'resolution_changes', patch_id=patch2['patch_id'])
    assert res2['status'] == 'verification_mismatch' and res2['rolled_back'] is True
    assert any('Windows outside the plan changed' in p for p in res2['problems'])
    assert {name: (app / name).read_bytes() for name in before} == before

    # 3. Mid-apply exception rolls back byte-for-byte with status='failed'
    patch3 = eng.prepare_resolution_patch(copy_id)

    def explode(a, target, windows=None):
        (Path(a) / 'win00001.win').write_bytes(b'corrupted')
        raise OSError('simulated disk failure')

    monkeypatch.setattr(res, 'convert_offline', explode)
    res3 = eng.start(copy_id, 'resolution_changes', patch_id=patch3['patch_id'])
    assert res3['status'] == 'failed' and res3['rolled_back'] is True
    assert 'simulated disk failure' in res3['error']
    assert {name: (app / name).read_bytes() for name in before} == before


def test_resolution_patch_refuses_drift_and_no_work(mixed, no_windowmaker, monkeypatch):
    eng, copy_id, app = mixed
    patch = eng.prepare_resolution_patch(copy_id)
    (app / 'win00001.win').write_bytes(window_bytes([1920, 1200], [1900, 1055]))
    with pytest.raises(ValueError, match='changed since preparation'):
        eng.start(copy_id, 'resolution_changes', patch_id=patch['patch_id'])

    # Patch tampering rejected before creating any task
    patch2 = eng.prepare_resolution_patch(copy_id, target_width=1920, target_height=1080)
    patch_json = eng.ws.folder('patches', patch2['patch_id']) / 'patch.json'
    data = json.loads(patch_json.read_text(encoding='utf-8'))
    data['screen'] = [1280, 720]
    patch_json.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(ValueError, match='changed after preparation'):
        eng.start(copy_id, 'resolution_changes', patch_id=patch2['patch_id'])

    # Partial target_width/target_height rejected
    with pytest.raises(ValueError, match='Specify both target_width and target_height'):
        eng.prepare_resolution_patch(copy_id, target_width=1920)
    with pytest.raises(ValueError, match='Specify both target_width and target_height'):
        eng.prepare_resolution_patch(copy_id, target_height=1080)

    # No-work rejected cleanly
    (app / 'win00001.win').write_bytes(window_bytes([1024, 768], [1024, 675]))
    with pytest.raises(ValueError, match='already saved at this screen resolution'):
        eng.prepare_resolution_patch(copy_id)


def test_upscaling_titled_popup_verification():
    # Reverse of the plant file examples: 1024x768 -> 1920x1200.
    # "DemoPad" 635x315 at 1024x768 -> pure ratio 1191x492, actual with fixed 19px title bar: 1191x482 (-10px).
    # "DemoCatalog" 467x519 at 1024x768 -> pure ratio 876x811, actual with fixed 19px title bar: 876x800 (-11px).
    before = [
        {'window': 'DemoPad', 'file': 'win00001.win', 'screen': [1024, 768], 'size': [635, 315]},
        {'window': 'DemoCatalog', 'file': 'win00002.win', 'screen': [1024, 768], 'size': [467, 519]},
    ]
    review = res.plan(before, [1920, 1200])
    assert review[0]['size_expected'] == [1191, 492]
    assert review[1]['size_expected'] == [876, 811]

    after_ok = [
        {'window': 'DemoPad', 'file': 'win00001.win', 'screen': [1920, 1200], 'size': [1191, 482]},
        {'window': 'DemoCatalog', 'file': 'win00002.win', 'screen': [1920, 1200], 'size': [876, 800]},
    ]
    assert res.verify(review, after_ok) == []

    # Direct size_matches upscaling checks
    assert res.size_matches([1191, 482], [1191, 492], upscaling=True)
    assert not res.size_matches([1191, 505], [1191, 492], upscaling=True)   # grew taller than pure ratio
    assert not res.size_matches([1191, 460], [1191, 492], upscaling=True)   # far shorter than title bar slack

    # Genuinely wrong height still fails verify()
    after_bad = [
        {'window': 'DemoPad', 'file': 'win00001.win', 'screen': [1920, 1200], 'size': [1191, 440]},
        {'window': 'DemoCatalog', 'file': 'win00002.win', 'screen': [1920, 1200], 'size': [876, 800]},
    ]
    diffs = res.verify(review, after_bad)
    assert len(diffs) == 1 and diffs[0]['window'] == 'DemoPad'


@pytest.mark.parametrize('source, target', [
    ([0, 768], [1024, 768]),
    ([1024, 0], [1024, 768]),
    ([-1024, 768], [1024, 768]),
    ([1024, 768], [0, 768]),
    ([1024, 768], [1024, -1]),
])
def test_scaled_guards_non_positive_resolutions(source, target):
    with pytest.raises(ValueError, match='Invalid'):
        res.scaled([800, 600], source, target)


def test_header_handles_over_64_records_and_2017_layout_and_stops_at_objects(tmp_path):
    # 2017-style header: non-(12, 50) first record + 80 extra metadata records before 61/62/33/34.
    parts = [tlv.build_record(0x33, tlv.encode_i32(1703)).to_bytes()]
    for i in range(80):
        parts.append(tlv.build_record(0x400 + i, tlv.encode_i32(i)).to_bytes())
    parts.extend([
        record(61, 1920),
        record(62, 1080),
        record(33, 1920),
        record(34, 1000),
        # Object section starts at 0x2C with fake huge size + garbage tail; streaming must stop here.
        struct.pack('<III', 99_000_000, 0x2C, 1) + b'\xFF' * 64,
    ])
    blob = b''.join(parts)
    values = res.header(blob)
    assert (values[61], values[62], values[33], values[34]) == (1920, 1080, 1920, 1000)

    win_path = tmp_path / 'win00001.win'
    win_path.write_bytes(blob)
    assert res.window_info(win_path) == {'screen': [1920, 1080], 'size': [1920, 1000]}

    # Must stop at object section (0x2A/0x2C) and NOT read object records as header dimensions.
    missing_before_obj = b''.join([
        record(61, 1920),
        record(62, 1080),
        tlv.build_record(0x2C).to_bytes(),
        record(33, 500),
        record(34, 400),
    ])
    with pytest.raises(ValueError, match='lacks records'):
        res.header(missing_before_obj)


def test_scan_surfaces_vers_res_metadata_when_present(tmp_path):
    (tmp_path / 'ww_wdws.ndx').write_text('  1 Main\n  2 Missing\n', encoding='cp1252')
    (tmp_path / 'win00001.win').write_bytes(window_bytes([1920, 1080], [1920, 1000]))

    # Without vers_res.inf: existing keys only, no vers_res key added.
    plain = res.scan(tmp_path)
    assert plain[0] == {'window': 'Main', 'file': 'win00001.win', 'screen': [1920, 1080], 'size': [1920, 1000]}
    assert 'vers_res' not in plain[0]
    assert plain[1]['error'] == 'window file missing'

    # With vers_res.inf: non-breaking vers_res metadata surfaced.
    (tmp_path / 'vers_res.inf').write_text('17.3.000\r\n1920\r\n1080\r\n', encoding='cp1252')
    with_meta = res.scan(tmp_path)
    assert with_meta[0]['screen'] == [1920, 1080]
    assert with_meta[0]['size'] == [1920, 1000]
    assert with_meta[0]['vers_res'] == {
        'version': '17.3.000',
        'release': '17.3',
        'resolution': [1920, 1080],
    }


# ------------------------------------------------------------------ offline rescaler helpers & tests


def _tlv_rec(rid: int, payload: bytes | None = None, *, pad: bytes = b'') -> bytes:
    if payload is None:
        return struct.pack('<III', 12, rid, 0)
    total = 20 + len(payload) + len(pad)
    return struct.pack('<IIIII', total, rid, 1, len(payload), rid) + payload + pad


def _logfont_payload(lf_height: int, face: bytes = b'Arial') -> bytes:
    """Build a synthetic 60-byte Win32 LOGFONTA payload with recognizable trailing 56 bytes."""
    tail = struct.pack('<4i8B', 7, 0, 0, 400, 0, 0, 0, 0, 0, 0, 0, 34) + face.ljust(32, b'\x00')[:32]
    assert len(tail) == 56
    return struct.pack('<i', lf_height) + tail


def _rich_synthetic_win(
    screen: tuple[int, int] = (1024, 768),
    pos: tuple[int, int] = (100, 50),
    size: tuple[int, int] = (800, 600),
    fmt_ver: int = 2020,
    *,
    dib_bytes: bytes | None = None,
    got_payload: bytes | None = None,
    archestra_payload: bytes | None = None,
    bytecode_blob: bytes | None = None,
    link_expr: bytes = b'Pump_Running == 1\x00',
) -> bytes:
    """Build a complete valid synthetic .win binary covering header, geometry, fonts, and inline blobs."""
    parts = [
        _tlv_rec(0x32),
        _tlv_rec(res.RID_FORMAT_VERSION, struct.pack('<i', fmt_ver)),
        _tlv_rec(0x11),
        _tlv_rec(res.RID_SCREEN_WIDTH, struct.pack('<i', screen[0])),
        _tlv_rec(res.RID_SCREEN_HEIGHT, struct.pack('<i', screen[1])),
        _tlv_rec(0x13, b'SyntheticWin\x00'),
        _tlv_rec(res.RID_WINDOW_X, struct.pack('<i', pos[0])),
        _tlv_rec(res.RID_WINDOW_Y, struct.pack('<i', pos[1])),
        _tlv_rec(res.RID_WINDOW_WIDTH, struct.pack('<i', size[0])),
        _tlv_rec(res.RID_WINDOW_HEIGHT, struct.pack('<i', size[1])),
    ]
    if fmt_ver >= 2160:
        parts.append(_tlv_rec(0x0145, struct.pack('<i', 0)))
        parts.append(_tlv_rec(0x0146, struct.pack('<i', 0)))
    if bytecode_blob is not None:
        parts.append(_tlv_rec(0x802C, struct.pack('<i', len(bytecode_blob))))
        parts.append(_tlv_rec(0x802B, bytecode_blob))
        parts.append(_tlv_rec(0x802D, b'\x01\x02\x03\x04' * 10))

    # Object 1: RoundRect with bbox, anchor, endpoint, polygon points, and corner radii
    parts.extend([
        _tlv_rec(0x2A),
        _tlv_rec(0x2D, struct.pack('<I', 10)),
        _tlv_rec(res.RID_BBOX, struct.pack('<4i', 10, -20, 210, 180)),
        _tlv_rec(res.RID_ANCHOR, struct.pack('<2i', 10, -20)),
        _tlv_rec(res.RID_ENDPOINT, struct.pack('<2i', 200, 160)),
        _tlv_rec(0x26, struct.pack('<I', 2)),
        _tlv_rec(res.RID_POLY_POINT, struct.pack('<2i', 16, 32)),
        _tlv_rec(res.RID_POLY_POINT, struct.pack('<2i', 128, 256)),
        _tlv_rec(res.RID_ROUNDRECT_RX, struct.pack('<i', 20)),
        _tlv_rec(res.RID_ROUNDRECT_RY, struct.pack('<i', 15)),
        _tlv_rec(0x2F),
    ])

    # Object 2: Text + Button fonts (negative, positive, and zero lfHeight) + animation link
    parts.extend([
        _tlv_rec(0x2A),
        _tlv_rec(0x2D, struct.pack('<I', 13)),
        _tlv_rec(res.RID_LOGFONT, _logfont_payload(-13, b'Tahoma')),
        _tlv_rec(res.RID_BUTTON_LOGFONT, _logfont_payload(16, b'Segoe UI')),
        _tlv_rec(res.RID_LOGFONT, _logfont_payload(0, b'Default')),
        _tlv_rec(0x31),
        _tlv_rec(0x8004, link_expr),
        _tlv_rec(0x800F),
        _tlv_rec(0x2F),
    ])

    # Object 3: Inline DIB bitmap (0x00D0 + raw DIB bytes)
    if dib_bytes is not None:
        parts.extend([
            _tlv_rec(0x2A),
            _tlv_rec(0x2D, struct.pack('<I', 2)),
            _tlv_rec(res.RID_BBOX, struct.pack('<4i', 0, 0, 64, 64)),
            _tlv_rec(res.RID_INLINE_DIB_LEN, struct.pack('<I', len(dib_bytes))),
            dib_bytes,
            _tlv_rec(0x2F),
        ])

    # Object 4: ActiveX / Wizard GOT control (0x00E2 + 0xABCD1235 inline blob)
    if got_payload is not None:
        parts.extend([
            _tlv_rec(0x2A),
            _tlv_rec(0x2D, struct.pack('<I', 21)),
            _tlv_rec(res.RID_BBOX, struct.pack('<4i', 50, 50, 250, 150)),
            _tlv_rec(res.RID_GOT_TYPE, b'ocxgot\x00', pad=b'\x00'),
            struct.pack('<II', res.GOT_BLOB_MAGIC, len(got_payload)) + got_payload,
            _tlv_rec(0x2F),
        ])

    # Object 5: 2017 ArchestrA Industrial Graphics embedded symbol (0x01A2 with 2B alignment padding)
    if archestra_payload is not None:
        parts.extend([
            _tlv_rec(0x2A),
            _tlv_rec(0x2D, struct.pack('<I', 24)),
            _tlv_rec(res.RID_BBOX, struct.pack('<4i', 100, 100, 300, 260)),
            _tlv_rec(0x01A0),
            _tlv_rec(0x01A1, struct.pack('<I', len(archestra_payload))),
            _tlv_rec(0x01A2, archestra_payload, pad=b'\x00\x00'),
            _tlv_rec(0x2F),
        ])

    parts.extend([_tlv_rec(0x33), _tlv_rec(0x00)])
    return b''.join(parts)


def test_rescale_synchronizes_only_mirrored_control_rect16():
    raw = bytearray(range(96))
    struct.pack_into('<4h', raw, 0x4A, 50, 50, 250, 150)
    src = _rich_synthetic_win(got_payload=bytes(raw))
    converted, _ = res.rescale_win_bytes(src, 2048, 1536)
    struct.pack_into('<4h', raw, 0x4A, 100, 100, 500, 300)
    assert bytes(raw) in converted
    with pytest.raises(ValueError, match='RECT16'):
        res.rescale_win_bytes(src, 150000, 1536)


def test_rescale_win_bytes_noop_returns_exact_bytes():
    raw = _rich_synthetic_win(screen=(1920, 1080), pos=(10, 20), size=(1920, 1000))
    out, info = res.rescale_win_bytes(raw, 1920, 1080)
    assert out == raw
    assert info['changed'] is False
    assert info['records_scaled'] == 0
    assert info['source_screen'] == [1920, 1080]
    assert info['target_screen'] == [1920, 1080]


def test_rescale_win_bytes_upscaling_geometry_fonts_and_blob_preservation():
    # Synthetic DIB starting with BITMAPINFOHEADER biSize=40 + arbitrary pixel payload
    dib = struct.pack('<I', 40) + bytes(range(256)) + b'\xDE\xAD\xBE\xEF' * 32
    got = b'CLSID:{12345678-1234-1234-1234-1234567890AB}\x00' + bytes(range(64))
    archestra = struct.pack('<II', 0x012D, 24) + 'Symbol:Pump1\x00'.encode('utf-16-le') + b'\xAB\xCD' * 16
    bytecode = b'\xAA\xBB\xCC\xDD' * 12
    link_expr = b'Reactor_Temp > 75.5\x00'

    raw = _rich_synthetic_win(
        screen=(1024, 768),
        pos=(-20, 96),
        size=(1024, 672),
        fmt_ver=2160,
        dib_bytes=dib,
        got_payload=got,
        archestra_payload=archestra,
        bytecode_blob=bytecode,
        link_expr=link_expr,
    )

    # Scale 1024x768 -> 2048x1536 (exact 2.0x in both axes for crisp assertions)
    out, info = res.rescale_win_bytes(raw, 2048, 1536)
    assert info['changed'] is True
    assert len(out) == len(raw)
    assert info['scale_x'] == 2.0 and info['scale_y'] == 2.0
    assert info['size_after'] == [2048, 1344]
    assert info['position_after'] == [-40, 192]
    assert info['inline_dibs'] == 1 and info['inline_gots'] == 1

    hdr = res.header(out)
    assert (hdr[61], hdr[62], hdr[31], hdr[32], hdr[33], hdr[34]) == (2048, 1536, -40, 192, 2048, 1344)

    chunks = res._parse_win_stream(out)
    # Verify geometry scaling inside object section
    bboxes = [
        struct.unpack_from('<4i', c.raw, 20)
        for c in chunks if isinstance(c, res._TlvChunk) and c.rid == res.RID_BBOX
    ]
    assert bboxes[0] == (20, -40, 420, 360)
    assert bboxes[1] == (0, 0, 128, 128)
    assert bboxes[2] == (100, 100, 500, 300)
    assert bboxes[3] == (200, 200, 600, 520)

    anchors = [
        struct.unpack_from('<2i', c.raw, 20)
        for c in chunks if isinstance(c, res._TlvChunk) and c.rid == res.RID_ANCHOR
    ]
    endpoints = [
        struct.unpack_from('<2i', c.raw, 20)
        for c in chunks if isinstance(c, res._TlvChunk) and c.rid == res.RID_ENDPOINT
    ]
    poly_pts = [
        struct.unpack_from('<2i', c.raw, 20)
        for c in chunks if isinstance(c, res._TlvChunk) and c.rid == res.RID_POLY_POINT
    ]
    rx_vals = [
        struct.unpack_from('<i', c.raw, 20)[0]
        for c in chunks if isinstance(c, res._TlvChunk) and c.rid == res.RID_ROUNDRECT_RX
    ]
    ry_vals = [
        struct.unpack_from('<i', c.raw, 20)[0]
        for c in chunks if isinstance(c, res._TlvChunk) and c.rid == res.RID_ROUNDRECT_RY
    ]
    assert anchors == [(20, -40)]
    assert endpoints == [(400, 320)]
    assert poly_pts == [(32, 64), (256, 512)]
    assert rx_vals == [40]
    assert ry_vals == [30]

    # Verify LOGFONTA height & non-zero width scaling (sign-preserving) + 52 trailing bytes untouched
    orig_chunks = res._parse_win_stream(raw)
    orig_fonts = [c.raw[20:80] for c in orig_chunks if isinstance(c, res._TlvChunk) and c.rid in (0x23, 0x13C)]
    new_fonts = [c.raw[20:80] for c in chunks if isinstance(c, res._TlvChunk) and c.rid in (0x23, 0x13C)]
    assert [struct.unpack_from('<i', f, 0)[0] for f in new_fonts] == [-26, 32, 0]
    for orig_f, new_f in zip(orig_fonts, new_fonts):
        orig_w = struct.unpack_from('<i', orig_f, 4)[0]
        new_w = struct.unpack_from('<i', new_f, 4)[0]
        assert new_w == (orig_w * 2 if orig_w != 0 else 0)
        assert new_f[8:] == orig_f[8:]

    # Verify DIB, ActiveX GOT, ArchestrA 0x01A2, bytecode 0x802B, and link 0x8004 are byte-for-byte identical
    blobs = [(c.kind, c.raw) for c in chunks if isinstance(c, res._RawBlobChunk)]
    assert blobs == [
        ('dib', dib),
        ('got', struct.pack('<II', res.GOT_BLOB_MAGIC, len(got)) + got),
    ]
    orig_arch = [c.raw for c in orig_chunks if isinstance(c, res._TlvChunk) and c.rid == 0x01A2]
    new_arch = [c.raw for c in chunks if isinstance(c, res._TlvChunk) and c.rid == 0x01A2]
    assert new_arch == orig_arch and len(new_arch) == 1
    orig_bc = [c.raw for c in orig_chunks if isinstance(c, res._TlvChunk) and c.rid in (0x802B, 0x802C, 0x802D, 0x8004)]
    new_bc = [c.raw for c in chunks if isinstance(c, res._TlvChunk) and c.rid in (0x802B, 0x802C, 0x802D, 0x8004)]
    assert new_bc == orig_bc


def test_rescale_win_bytes_downscaling_and_clamping():
    raw = _rich_synthetic_win(screen=(1920, 1200), pos=(100, 100), size=(2, 2))
    # Extreme downscale 1920x1200 -> 100x50: window size clamps to >= 1, non-zero fonts clamp to |h| >= 1
    out, info = res.rescale_win_bytes(raw, 100, 50)
    assert info['size_after'] == [1, 1]
    hdr = res.header(out)
    assert (hdr[33], hdr[34]) == (1, 1)

    chunks = res._parse_win_stream(out)
    fonts = [c.raw[20:80] for c in chunks if isinstance(c, res._TlvChunk) and c.rid in (0x23, 0x13C)]
    assert [struct.unpack_from('<i', f, 0)[0] for f in fonts] == [-1, 1, 0]


@pytest.mark.parametrize('tw, th', [(0, 768), (1024, 0), (-1024, 768), (1024, -1), (True, 768)])
def test_rescale_win_bytes_guards_invalid_target(tw, th):
    raw = _rich_synthetic_win()
    with pytest.raises(ValueError, match='Invalid'):
        res.rescale_win_bytes(raw, tw, th)


@pytest.mark.parametrize('src_screen', [(0, 768), (1024, 0), (-1024, 768)])
def test_rescale_win_bytes_guards_non_positive_source_screen(src_screen):
    raw = _rich_synthetic_win(screen=src_screen)
    with pytest.raises(ValueError, match='Invalid source screen resolution'):
        res.rescale_win_bytes(raw, 1920, 1080)


def test_rescale_win_bytes_rejects_truncated_inline_blobs():
    # Truncated DIB
    bad_dib = b''.join([
        _tlv_rec(res.RID_SCREEN_WIDTH, struct.pack('<i', 1024)),
        _tlv_rec(res.RID_SCREEN_HEIGHT, struct.pack('<i', 768)),
        _tlv_rec(res.RID_WINDOW_WIDTH, struct.pack('<i', 500)),
        _tlv_rec(res.RID_WINDOW_HEIGHT, struct.pack('<i', 400)),
        _tlv_rec(0x2A),
        _tlv_rec(res.RID_INLINE_DIB_LEN, struct.pack('<I', 100)),
        b'\x00' * 10,
    ])
    with pytest.raises(ValueError, match='Truncated inline DIB'):
        res.rescale_win_bytes(bad_dib, 1920, 1080)

    # Truncated GOT blob
    bad_got = b''.join([
        _tlv_rec(res.RID_SCREEN_WIDTH, struct.pack('<i', 1024)),
        _tlv_rec(res.RID_SCREEN_HEIGHT, struct.pack('<i', 768)),
        _tlv_rec(res.RID_WINDOW_WIDTH, struct.pack('<i', 500)),
        _tlv_rec(res.RID_WINDOW_HEIGHT, struct.pack('<i', 400)),
        _tlv_rec(0x2A),
        _tlv_rec(res.RID_GOT_TYPE, b'ocxgot\x00'),
        struct.pack('<II', res.GOT_BLOB_MAGIC, 200) + b'\x00' * 12,
    ])
    with pytest.raises(ValueError, match='Truncated inline GOT'):
        res.rescale_win_bytes(bad_got, 1920, 1080)


def test_update_vers_res_file_binary_22b_preserves_format_and_os_bytes(tmp_path):
    # Missing file returns False
    assert res.update_vers_res_file(tmp_path, 1920, 1080) is False

    # 22-byte binary <HHIHIII (InTouch 2012 format 2020 & 2017 format 2160)
    for fmt_ver, os_maj, os_min in ((2020, 5, 1), (2160, 6, 2)):
        orig = res.VERS_RES_BINARY_STRUCT.pack(1366, 768, fmt_ver, 25, 3, os_maj, os_min)
        assert len(orig) == 22
        vr_path = tmp_path / 'vers_res.inf'
        vr_path.write_bytes(orig)

        # Already at target -> False, untouched
        assert res.update_vers_res_file(tmp_path, 1366, 768) is False
        assert vr_path.read_bytes() == orig

        # Update to 1920x1080 -> True, bytes[4:22] preserved byte-for-byte
        assert res.update_vers_res_file(tmp_path, 1920, 1080) is True
        updated = vr_path.read_bytes()
        assert len(updated) == 22
        assert struct.unpack_from('<HH', updated, 0) == (1920, 1080)
        assert updated[4:] == orig[4:]
        assert res.VERS_RES_BINARY_STRUCT.unpack(updated) == (1920, 1080, fmt_ver, 25, 3, os_maj, os_min)

    # Reject uint16 overflow for binary vers_res.inf
    with pytest.raises(ValueError, match='uint16'):
        res.update_vers_res_file(tmp_path, 70000, 1080)


@pytest.mark.parametrize('raw_bytes, expected_res', [
    (b'17.3.000\r\n1024\r\n768\r\n', [1920, 1080]),
    (b'10.60\r\n1280 1024\r\n', [1920, 1080]),
    (b'17.3.000\r\n1024x768\r\n', [1920, 1080]),
    (b'Version=17.0.100\r\nWidth=1024\r\nHeight=768\r\n', [1920, 1080]),
    (b'\xff\xfe' + '17.3\r\n1024\r\n768\r\n'.encode('utf-16-le'), [1920, 1080]),
])
def test_update_vers_res_file_text_variants(tmp_path, raw_bytes, expected_res):
    vr_path = tmp_path / 'vers_res.inf'
    vr_path.write_bytes(raw_bytes)
    assert res.update_vers_res_file(tmp_path, expected_res[0], expected_res[1]) is True
    if raw_bytes.startswith(b'\xff\xfe'):
        assert vr_path.read_bytes().startswith(b'\xff\xfe')
    meta = res.project_resolution(tmp_path)
    assert meta is not None and meta['resolution'] == expected_res
    # Second call at same target is a no-op
    assert res.update_vers_res_file(tmp_path, expected_res[0], expected_res[1]) is False


def test_plan_arbitrary_target_offline_and_backwards_compat(tmp_path, monkeypatch):
    (tmp_path / 'ww_wdws.ndx').write_text('  1 Main\r\n  2 Popup\r\n', encoding='cp1252')
    (tmp_path / 'win00001.win').write_bytes(_rich_synthetic_win(screen=(1024, 768), size=(1024, 675)))
    (tmp_path / 'win00002.win').write_bytes(_rich_synthetic_win(screen=(2560, 1440), size=(600, 400)))

    # Explicit target must NOT call screen_size / GetSystemMetrics!
    monkeypatch.setattr(res, 'screen_size', lambda: (_ for _ in ()).throw(AssertionError('must not query monitor')))

    plan_dict = res.plan(tmp_path, target=(2560, 1440))
    assert plan_dict['execution_mode'] == 'offline'
    assert plan_dict['target'] == [2560, 1440]
    assert [r['window'] for r in plan_dict['review']] == ['Main']
    assert plan_dict['review'][0]['execution_mode'] == 'offline'
    assert plan_dict['review'][0]['size_expected'] == [2560, 1266]

    # Targeted subset via plan(app, windows=..., target=...)
    sub_plan = res.plan(tmp_path, windows=['Popup'], target=(1920, 1080))
    assert sub_plan['execution_mode'] == 'offline'
    assert [r['window'] for r in sub_plan['review']] == ['Popup']

    # Invalid explicit target raises ValueError
    with pytest.raises(ValueError, match='Invalid'):
        res.plan(tmp_path, target=(0, 1080))

    # Backwards-compatible list[dict] signature includes execution_mode='offline'
    scanned = res.scan(tmp_path)
    list_plan = res.plan(scanned, (1920, 1080))
    assert isinstance(list_plan, list) and len(list_plan) == 2
    assert all(item['execution_mode'] == 'offline' for item in list_plan)

    # Omitted target falls back to screen_resolution()
    monkeypatch.setattr(res, 'screen_size', lambda: [2560, 1440])
    fallback_plan = res.plan(tmp_path)
    assert fallback_plan['target'] == [2560, 1440]
    assert [r['window'] for r in fallback_plan['review']] == ['Main']


def test_convert_offline_end_to_end_upscale_downscale_and_cache_invalidation(tmp_path, monkeypatch):
    # Ensure zero GetSystemMetrics dependency
    monkeypatch.setattr(res, 'screen_size', lambda: (_ for _ in ()).throw(AssertionError('must not query monitor')))

    (tmp_path / 'ww_wdws.ndx').write_text('  1 Main\r\n  2 AlreadyHD\r\n  3 Popup\r\n', encoding='cp1252')
    win1 = _rich_synthetic_win(screen=(1024, 768), pos=(0, 0), size=(1024, 675), dib_bytes=b'\x28\x00\x00\x00' + b'\x55' * 60)
    win2 = _rich_synthetic_win(screen=(1920, 1080), pos=(0, 0), size=(1920, 1000))
    win3 = _rich_synthetic_win(screen=(1366, 768), pos=(200, 100), size=(500, 300), got_payload=b'WIZARD-DATA')
    (tmp_path / 'win00001.win').write_bytes(win1)
    (tmp_path / 'win00002.win').write_bytes(win2)
    (tmp_path / 'win00003.win').write_bytes(win3)

    # Create stale caches for all 3 windows + windowcache.inf + 22B binary vers_res.inf
    for num in (1, 2, 3):
        for ext in ('.wvw', '.bmp', '.wbk'):
            (tmp_path / f'win{num:05d}{ext}').write_bytes(b'stale')
    (tmp_path / 'windowcache.inf').write_bytes(b'stale-cache')
    orig_vr = res.VERS_RES_BINARY_STRUCT.pack(1024, 768, 2020, 25, 3, 5, 1)
    (tmp_path / 'vers_res.inf').write_bytes(orig_vr)

    # Upscale everything to 1920x1080
    up_plan = res.plan(tmp_path, target=(1920, 1080))
    report = res.convert_offline(tmp_path, (1920, 1080))
    assert report['target'] == [1920, 1080]
    assert [c['window'] for c in report['converted']] == ['Main', 'Popup']
    assert [s['window'] for s in report['skipped']] == ['AlreadyHD']
    assert report['vers_res_updated'] is True

    # Stale caches removed for converted windows + windowcache.inf, preserved for skipped window
    assert not (tmp_path / 'windowcache.inf').exists()
    for ext in ('.wvw', '.bmp', '.wbk'):
        assert not (tmp_path / f'win00001{ext}').exists()
        assert not (tmp_path / f'win00003{ext}').exists()
        assert (tmp_path / f'win00002{ext}').exists()
    assert (tmp_path / 'win00002.win').read_bytes() == win2  # exact byte-for-byte untouched

    # Verify binary vers_res.inf updated with bytes 4..22 preserved
    new_vr = (tmp_path / 'vers_res.inf').read_bytes()
    assert struct.unpack_from('<HH', new_vr, 0) == (1920, 1080)
    assert new_vr[4:] == orig_vr[4:]

    # verify() passes cleanly for upscaling
    assert res.verify(up_plan, res.scan(tmp_path)) == []

    # Now selectively downscale only 'Main' to 1024x768
    (tmp_path / 'win00001.wvw').write_bytes(b'stale-again')
    (tmp_path / 'windowcache.inf').write_bytes(b'stale-again')
    down_plan = res.plan(tmp_path, windows=['Main'], target=(1024, 768))
    down_report = res.convert_offline(tmp_path, (1024, 768), windows=['Main'])
    assert [c['window'] for c in down_report['converted']] == ['Main']
    assert down_report['skipped'] == []
    assert 'win00001.wvw' in down_report['removed_caches']
    assert 'windowcache.inf' in down_report['removed_caches']
    assert down_report['vers_res_updated'] is True
    assert res.verify(down_plan, res.scan(tmp_path)) == []
    # Popup stays at 1920x1080 since only Main was targeted
    assert res.window_info(tmp_path / 'win00003.win')['screen'] == [1920, 1080]


def test_convert_offline_invalidates_hed_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(res, 'screen_size', lambda: (_ for _ in ()).throw(AssertionError('must not query monitor')))

    (tmp_path / 'ww_wdws.ndx').write_text('  1 Main\r\n  2 AlreadyHD\r\n', encoding='cp1252')
    (tmp_path / 'win00001.win').write_bytes(_rich_synthetic_win(screen=(1024, 768), size=(1024, 675)))
    (tmp_path / 'win00002.win').write_bytes(_rich_synthetic_win(screen=(1920, 1080), size=(1920, 1000)))

    for num in (1, 2):
        for ext in ('.wvw', '.bmp', '.wbk', '.hed'):
            (tmp_path / f'win{num:05d}{ext}').write_bytes(b'stale')
    (tmp_path / 'windowcache.inf').write_bytes(b'stale-cache')

    report = res.convert_offline(tmp_path, (1920, 1080))
    assert [c['window'] for c in report['converted']] == ['Main']
    assert [s['window'] for s in report['skipped']] == ['AlreadyHD']
    assert not (tmp_path / 'win00001.hed').exists()
    assert 'win00001.hed' in report['removed_caches']
    assert not (tmp_path / 'windowcache.inf').exists()
    # Skipped window keeps its .hed cache intact
    assert (tmp_path / 'win00002.hed').exists()


def test_rescale_preserves_archestra_type24_native_0x38_0x39():
    """ArchestrA Embedded Symbols (object_type 24) store native design size in 0x38/0x39; never scale them."""
    raw = b''.join([
        tlv.build_record(0x32, b'').to_bytes(),
        tlv.build_record(60, tlv.encode_i32(2160)).to_bytes(),
        tlv.build_record(61, tlv.encode_i32(1024)).to_bytes(),
        tlv.build_record(62, tlv.encode_i32(768)).to_bytes(),
        tlv.build_record(31, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(32, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(33, tlv.encode_i32(1024)).to_bytes(),
        tlv.build_record(34, tlv.encode_i32(768)).to_bytes(),
        tlv.build_record(0x2A, b'').to_bytes(),
        tlv.build_record(0x2D, tlv.encode_i32(24)).to_bytes(),
        tlv.build_record(0x37, struct.pack('<4i', 10, 20, 110, 120)).to_bytes(),
        tlv.build_record(0x38, struct.pack('<2i', 100, 100)).to_bytes(),
        tlv.build_record(0x39, struct.pack('<2i', 200, 200)).to_bytes(),
        tlv.build_record(0x2E, b'').to_bytes(),
        tlv.build_record(0, b'').to_bytes(),
    ])
    out, info = res.rescale_win_bytes(raw, 2048, 1536)
    assert info['changed'] is True
    recs = {r.rid: r.payload for r in tlv.parse(out) if r.rid in (0x37, 0x38, 0x39)}
    assert struct.unpack('<4i', recs[0x37]) == (20, 40, 220, 240)
    assert struct.unpack('<2i', recs[0x38]) == (100, 100)
    assert struct.unpack('<2i', recs[0x39]) == (200, 200)
