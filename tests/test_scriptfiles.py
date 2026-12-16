from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import struct

import pytest

from windowsmaker_mcp import binscripts, bytecode, qscript, scriptfiles, tagdb, tlv, winfiles


def _rec(rid: int, data=None, *, pad: bytes = b'') -> bytes:
    """Pack a single synthetic InTouch TLV record with optional trailing padding bytes."""
    if data is None:
        return struct.pack('<III', 12, rid, 0)
    if isinstance(data, int):
        raw_payload = struct.pack('<i', data)
    elif isinstance(data, str):
        raw_payload = data.encode('cp1252') + b'\x00'
    else:
        raw_payload = bytes(data)
    total = 20 + len(raw_payload) + len(pad)
    return struct.pack('<IIIII', total, rid, 1, len(raw_payload), rid) + raw_payload + pad


# Synthetic paired streams with distinct payloads and 2-byte padding on 0x802D.
STREAM_A = (
    _rec(0x802C, 8)
    + _rec(0x802B, b'\x06\x89\x00\x08\x11\x22\x33\x44')
    + _rec(0x802D, bytes(range(38)), pad=b'\xAB\xCD')
)
STREAM_B = (
    _rec(0x802C, 12)
    + _rec(0x802B, b'\xDE\xAD\xBE\xEF\x01\x02\x03\x04\x05\x06\x07\x08')
    + _rec(0x802D, bytes(range(38, 76)), pad=b'\x00\x00')
)
COMPILED_A = STREAM_A + STREAM_B
COMPILED_B = STREAM_B + STREAM_A


def _write_script(path: Path, *parts: bytes) -> None:
    path.write_bytes(b''.join(parts) + _rec(0))


def _compiled_snapshot(path: Path) -> list[tuple[int, bytes, bytes]]:
    recs = tlv.parse(path.read_bytes(), stop_at_sentinel=False, strict=True)
    return [(r.rid, r.raw, r.payload) for r in recs if r.rid in binscripts.COMPILED]


def _make_full_synthetic_app(root: Path, *, win_version: int = 2020) -> Path:
    """Create a synthetic InTouch app directory with all 6 standalone binary script kinds + bytecode."""
    root.mkdir(parents=True, exist_ok=True)
    _write_script(
        root / 'applogic.lgc',
        _rec(0x0100),
        _rec(0x003C, win_version),
        _rec(0x00EB, 1),
        _rec(0x0102, 'AppReady = 1;'),
        COMPILED_A,
        _rec(0x00EB, 1),
        _rec(0x0103, 'Heartbeat = Heartbeat + 1;'),
        COMPILED_B,
        _rec(0x00EB, 0),
        _rec(0x0105, 500),
        _rec(0x0101),
    )
    _write_script(
        root / '00000101.csc',
        _rec(0x00E7),
        _rec(0x003C, win_version),
        _rec(0x00E9, 101),
        _rec(0x00EA, 'Initial condition comment'),
        _rec(0x00EB, 1),
        _rec(0x00EC, 'TagA == 1'),
        COMPILED_A,
        _rec(0x00EB, 0),
        _rec(0x00EB, 0),
        _rec(0x00EB, 1),
        _rec(0x00EF, 'TagB = 1;'),
        COMPILED_B,
        _rec(0x00EB, 0),
        _rec(0x00F1, 0),
        _rec(0x00F2, 250),
        _rec(0x00E8),
    )
    _write_script(
        root / '00000201.dch',
        _rec(0x00F3),
        _rec(0x003C, win_version),
        _rec(0x00F4, 201),
        _rec(0x00F8, 17),
        _rec(0x0116, 'TagA'),
        _rec(0x00F9, 0),
        _rec(0x00F5, 1),
        _rec(0x00F6, 'TagLog = TagA;'),
        COMPILED_A,
        _rec(0x00F7),
    )
    _write_script(
        root / '00000301.nmd',
        _rec(0x0118),
        _rec(0x003C, win_version),
        _rec(0x0119, 301),
        _rec(0x011D, 1),
        _rec(0x011E, 0),
        _rec(0x011F, 'CalcScale'),
        _rec(0x0120, 'RawVal'),
        _rec(0x0121, 2),
        _rec(0x0122, 0),
        _rec(0x011A, 1),
        _rec(0x011B, 'RETURN RawVal * 2;'),
        COMPILED_A,
        _rec(0x0123, 0),
        _rec(0x011C),
    )
    _write_script(
        root / '00000001.ksc',
        _rec(0x0106),
        _rec(0x003C, win_version),
        _rec(0x0108, 1),
        _rec(0x0109, 1),
        _rec(0x010D, 'Show "Help";'),
        COMPILED_A,
        _rec(0x0109, 1),
        _rec(0x010E, 'Tick = Tick + 1;'),
        COMPILED_B,
        _rec(0x0109, 0),
        _rec(0x0110, 100),
        _rec(0x010A, 112),
        _rec(0x010B, 1),
        _rec(0x010C, 0),
        _rec(0x0107),
    )
    _write_script(
        root / '00000007.oes',
        _rec(0x0126),
        _rec(0x003C, win_version),
        _rec(0x0127, 7),
        _rec(0x012F, 2),
        _rec(0x0129, 'TrendCtrl1'),
        _rec(0x0130, '{11111111-2222-3333-4444-555555555555}'),
        _rec(0x0131, 1),
        _rec(0x012C, 1),
        _rec(0x012D, 'CALL CalcScale(10);'),
        COMPILED_A,
        _rec(0x012E),
    )
    return root


# ------------------------------------------------------------------ metadata updates


def test_update_application_every_ms_preserves_bytecode(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    lgc = app / 'applogic.lgc'
    before_bc = _compiled_snapshot(lgc)
    assert len(before_bc) == 12  # two slots, two streams of three records each

    res = scriptfiles.update_script_metadata(app, 'application', 'applogic.lgc', every_ms=1500)
    assert res['action'] == 'update_metadata'
    assert res['kind'] == 'application'
    assert res['changed'] is True
    assert res['before'] == {'while_running_ms': 500}
    assert res['after'] == {'while_running_ms': 1500}
    assert res['bytecode_records_preserved'] == len(before_bc)
    assert _compiled_snapshot(lgc) == before_bc
    assert binscripts.read_all(app)['application']['while_running_ms'] == 1500

    # No-op update leaves exact bytes untouched
    bytes_before_noop = lgc.read_bytes()
    noop = scriptfiles.update_script_metadata(app, 'application', None, every_ms=1500)
    assert noop['changed'] is False
    assert lgc.read_bytes() == bytes_before_noop

    # Boundary values 0 and 3_600_000 succeed
    scriptfiles.update_script_metadata(app, 'application', '', every_ms=0)
    assert binscripts.read_all(app)['application']['while_running_ms'] == 0
    scriptfiles.update_script_metadata(app, 'application', 'APPLICATION', every_ms=3_600_000)
    assert binscripts.read_all(app)['application']['while_running_ms'] == 3_600_000
    assert _compiled_snapshot(lgc) == before_bc


def test_update_condition_comment_and_timers_preserves_bytecode(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    csc = app / '00000101.csc'
    before_bc = _compiled_snapshot(csc)
    assert len(before_bc) == 12  # condition and action

    # Case-insensitive condition lookup + CP1252 extended characters + both timers
    res = scriptfiles.update_script_metadata(
        app,
        'condition',
        'taga == 1',
        comment='Alarma de presi\xf3n \u20ac 100%',
        every_ms=750,
        while_false_ms=1200,
    )
    assert res['changed'] is True
    assert res['file'] == '00000101.csc'
    assert res['after'] == {
        'comment': 'Alarma de presi\xf3n \u20ac 100%',
        'while_true_ms': 750,
        'while_false_ms': 1200,
    }
    assert _compiled_snapshot(csc) == before_bc

    # Verify raw 0x00EA payload is CP1252 NUL-terminated
    recs = tlv.parse(csc.read_bytes(), strict=True)
    comment_rec = tlv.find_record(recs, scriptfiles.RID_COND_COMMENT)
    assert comment_rec is not None
    assert comment_rec.payload == 'Alarma de presi\xf3n \u20ac 100%'.encode('cp1252') + b'\x00'

    # Clearing comment writes NUL-terminated empty string b'\x00'
    res_clear = scriptfiles.update_script_metadata(app, 'condition', '00000101.csc', comment='')
    assert res_clear['after']['comment'] == ''
    recs_after = tlv.parse(csc.read_bytes(), strict=True)
    assert tlv.find_record(recs_after, scriptfiles.RID_COND_COMMENT).payload == b'\x00'
    assert binscripts.read_all(app)['condition'][0]['comment'] == ''
    assert _compiled_snapshot(csc) == before_bc


def test_update_key_every_ms_preserves_bytecode(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    ksc = app / '00000001.ksc'
    before_bc = _compiled_snapshot(ksc)

    res = scriptfiles.update_script_metadata(app, 'key', '112', every_ms=350)
    assert res['changed'] is True
    assert res['before'] == {'while_down_ms': 100}
    assert res['after'] == {'while_down_ms': 350}
    assert _compiled_snapshot(ksc) == before_bc
    assert binscripts.read_all(app)['key'][0]['while_down_ms'] == 350


def test_update_inserts_missing_comment_and_timer_records_before_sentinel(tmp_path, no_windowmaker):
    app = tmp_path / 'minimal'
    app.mkdir()
    # Condition script missing 0x00EA, 0x00F1, and 0x00F2 entirely
    _write_script(
        app / '00000005.csc',
        _rec(0x00E7),
        _rec(0x003C, 2020),
        _rec(0x00E9, 5),
        _rec(0x00EB, 1),
        _rec(0x00EC, 'MotorRun'),
        COMPILED_A,
        _rec(0x00E8),
    )
    # Application script missing 0x0105
    _write_script(
        app / 'applogic.lgc',
        _rec(0x0100),
        _rec(0x00EB, 1),
        _rec(0x0102, 'Init = 1;'),
        COMPILED_A,
        _rec(0x0101),
    )
    # Key script missing 0x0110
    _write_script(
        app / '00000002.ksc',
        _rec(0x0106),
        _rec(0x0108, 2),
        _rec(0x010D, 'A = 1;'),
        COMPILED_A,
        _rec(0x010A, 65),
        _rec(0x0107),
    )

    scriptfiles.update_script_metadata(app, 'condition', 'MotorRun', comment='Added', every_ms=400, while_false_ms=800)
    scriptfiles.update_script_metadata(app, 'application', every_ms=200)
    scriptfiles.update_script_metadata(app, 'key', '65', every_ms=150)

    data = binscripts.read_all(app)
    assert data['errors'] == []
    assert data['condition'][0]['comment'] == 'Added'
    assert data['condition'][0]['while_true_ms'] == 400
    assert data['condition'][0]['while_false_ms'] == 800
    assert data['application']['while_running_ms'] == 200
    assert data['key'][0]['while_down_ms'] == 150


def test_update_metadata_validation_rejections(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')

    # Bool, negative, over-max, float, string every_ms rejected
    for bad_ms in (True, False, -1, 3_600_001, 100.5, '100'):
        with pytest.raises(ValueError, match='every_ms'):
            scriptfiles.update_script_metadata(app, 'application', every_ms=bad_ms)  # type: ignore[arg-type]

    # every_ms rejected on kinds without a periodic timer
    for kind, name in (('data_change', 'TagA'), ('quickfunction', 'CalcScale'), ('activex_event', 'TrendCtrl1')):
        with pytest.raises(ValueError, match='periodic timer'):
            scriptfiles.update_script_metadata(app, kind, name, every_ms=500)

    # comment rejected on kinds without 0x00EA comment record
    for kind, name in (
        ('application', 'applogic.lgc'),
        ('data_change', 'TagA'),
        ('quickfunction', 'CalcScale'),
        ('key', '112'),
        ('activex_event', 'TrendCtrl1'),
    ):
        with pytest.raises(ValueError, match='comment'):
            scriptfiles.update_script_metadata(app, kind, name, comment='Not supported')

    # Non-CP1252, control chars, too-long comments rejected
    with pytest.raises(ValueError, match='cp1252'):
        scriptfiles.update_script_metadata(app, 'condition', 'TagA == 1', comment='Pump \u2713')
    with pytest.raises(ValueError, match='control'):
        scriptfiles.update_script_metadata(app, 'condition', 'TagA == 1', comment='Line1\nLine2')
    with pytest.raises(ValueError, match='255'):
        scriptfiles.update_script_metadata(app, 'condition', 'TagA == 1', comment='x' * 256)

    # while_false_ms rejected on non-condition
    with pytest.raises(ValueError, match='while_false_ms'):
        scriptfiles.update_script_metadata(app, 'application', while_false_ms=100)

    # Conflicting every_ms and while_true_ms
    with pytest.raises(ValueError, match='not both'):
        scriptfiles.update_script_metadata(app, 'condition', 'TagA == 1', every_ms=100, while_true_ms=200)

    # Empty metadata request rejected
    with pytest.raises(ValueError, match='At least one'):
        scriptfiles.update_script_metadata(app, 'condition', 'TagA == 1')

    # Window scripts refused
    with pytest.raises(ValueError, match='winfiles'):
        scriptfiles.update_script_metadata(app, 'window', 'Main', every_ms=500)


def test_update_condition_preserves_utf16le_comment_encoding(tmp_path, no_windowmaker):
    app = tmp_path / 'utf16_app'
    app.mkdir()
    utf16_comment = b'\xff\xfe' + 'Old'.encode('utf-16-le') + b'\x00\x00'
    _write_script(
        app / '00000001.csc',
        _rec(0x00E7),
        _rec(0x00E9, 1),
        _rec(0x00EA, utf16_comment),
        _rec(0x00EC, 'Flag == 1'),
        COMPILED_A,
        _rec(0x00E8),
    )

    scriptfiles.update_script_metadata(app, 'condition', 'Flag == 1', comment='Se\xf1al')
    recs = tlv.parse((app / '00000001.csc').read_bytes(), strict=True)
    payload = tlv.find_record(recs, 0x00EA).payload
    assert payload == b'\xff\xfe' + 'Se\xf1al'.encode('utf-16-le') + b'\x00\x00'
    assert binscripts.read_all(app)['condition'][0]['comment'] == 'Se\xf1al'


# ------------------------------------------------------------------ offline deletion


@pytest.mark.parametrize(
    ('kind', 'lookup', 'script_file', 'sidecar_file'),
    [
        ('condition', 'taga == 1', '00000101.csc', '00000101.cbk'),
        ('data_change', 'taga', '00000201.dch', '00000201.dbk'),
        ('quickfunction', 'calcscale', '00000301.nmd', '00000301.nbk'),
        ('key', '112', '00000001.ksc', '00000001.kbk'),
        ('activex_event', 'trendctrl1:2', '00000007.oes', '00000007.obk'),
    ],
)
def test_delete_script_removes_file_and_readonly_sidecar(
    tmp_path, no_windowmaker, kind, lookup, script_file, sidecar_file
):
    app = _make_full_synthetic_app(tmp_path / 'app')
    sidecar = app / sidecar_file
    sidecar.write_bytes(b'backup')
    os.chmod(sidecar, stat.S_IREAD)

    res = scriptfiles.delete_script(app, kind, lookup)
    assert res['action'] == 'delete'
    assert res['kind'] == kind
    assert res['file'] == script_file
    assert sorted(res['removed_files']) == sorted([script_file, sidecar_file])
    assert not (app / script_file).exists()
    assert not sidecar.exists()
    assert binscripts.read_all(app)[kind] == []


def test_delete_refuses_application_and_window(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    orig_lgc = (app / 'applogic.lgc').read_bytes()

    with pytest.raises(ValueError, match='application'):
        scriptfiles.delete_script(app, 'application', 'applogic.lgc')
    assert (app / 'applogic.lgc').read_bytes() == orig_lgc

    with pytest.raises(ValueError, match='window'):
        scriptfiles.delete_script(app, 'window', 'Main')


# ------------------------------------------------------------------ offline duplication


def test_duplicate_quickfunction_renames_and_preserves_bytecode(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    src = app / '00000301.nmd'
    src_bc = _compiled_snapshot(src)

    res = scriptfiles.duplicate_script(app, 'quickfunction', 'calcscale', new_name='CalcScale_V2')
    assert res['action'] == 'duplicate'
    assert res['kind'] == 'quickfunction'
    assert res['source_name'] == 'CalcScale'
    assert res['source_file'] == '00000301.nmd'
    assert res['name'] == 'CalcScale_V2'
    assert res['file'] == '00000302.nmd'
    assert res['number'] == 302
    assert res['created_files'] == ['00000302.nmd']
    assert res['bytecode_records_preserved'] == 6

    clone = app / '00000302.nmd'
    assert _compiled_snapshot(clone) == src_bc
    clone_recs = tlv.parse(clone.read_bytes(), strict=True)
    assert tlv.decode_i32(tlv.find_record(clone_recs, scriptfiles.RID_QF_ID).payload) == 302
    assert tlv.find_record(clone_recs, scriptfiles.RID_QF_NAME).payload == b'CalcScale_V2\x00'

    qfs = {q['name']: q for q in binscripts.read_all(app)['quickfunction']}
    assert set(qfs) == {'CalcScale', 'CalcScale_V2'}
    assert qfs['CalcScale_V2']['script'] == qfs['CalcScale']['script']
    assert qfs['CalcScale_V2']['arguments'] == qfs['CalcScale']['arguments']


def test_duplicate_quickfunction_validation_and_collision(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')

    # Missing new_name
    with pytest.raises(ValueError, match='new_name is required'):
        scriptfiles.duplicate_script(app, 'quickfunction', 'CalcScale')

    # Invalid QuickFunction identifiers
    for bad in ('', '123Bad', 'Has Space', '$SystemFn', 'Bad-Name', 'A' * 33):
        with pytest.raises(ValueError, match='QuickFunction name'):
            scriptfiles.duplicate_script(app, 'quickfunction', 'CalcScale', new_name=bad)

    # Case-insensitive collision
    with pytest.raises(ValueError, match='already exists'):
        scriptfiles.duplicate_script(app, 'quickfunction', 'CalcScale', new_name='calcscale')


def test_duplicate_condition_data_change_and_key_with_overrides(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    # Add a stale backup sidecar for 00000102.cbk to verify next_script_number skips it -> 00000103.csc
    (app / '00000102.cbk').write_bytes(b'old')

    csc_bc = _compiled_snapshot(app / '00000101.csc')
    dup_csc = scriptfiles.duplicate_script(
        app, 'condition', 'TagA == 1', comment='Cloned condition', every_ms=1000, while_false_ms=2000
    )
    assert dup_csc['file'] == '00000103.csc'
    assert dup_csc['number'] == 103
    assert _compiled_snapshot(app / '00000103.csc') == csc_bc
    recs_csc = tlv.parse((app / '00000103.csc').read_bytes(), strict=True)
    assert tlv.decode_i32(tlv.find_record(recs_csc, scriptfiles.RID_COND_ID).payload) == 103

    # Ambiguous lookup by shared condition expression raises ValueError; filename lookup works!
    with pytest.raises(ValueError, match='Ambiguous'):
        scriptfiles.update_script_metadata(app, 'condition', 'TagA == 1', comment='Which one?')
    upd = scriptfiles.update_script_metadata(app, 'condition', '00000103.csc', comment='Targeted clone')
    assert upd['file'] == '00000103.csc'
    assert upd['after']['comment'] == 'Targeted clone'

    # Data change duplicate
    dch_bc = _compiled_snapshot(app / '00000201.dch')
    dup_dch = scriptfiles.duplicate_script(app, 'data_change', 'TagA')
    assert dup_dch['file'] == '00000202.dch'
    assert _compiled_snapshot(app / '00000202.dch') == dch_bc
    recs_dch = tlv.parse((app / '00000202.dch').read_bytes(), strict=True)
    assert tlv.decode_i32(tlv.find_record(recs_dch, scriptfiles.RID_DCH_ID).payload) == 202

    # Key duplicate with every_ms override
    ksc_bc = _compiled_snapshot(app / '00000001.ksc')
    dup_ksc = scriptfiles.duplicate_script(app, 'key', '112', every_ms=500)
    assert dup_ksc['file'] == '00000002.ksc'
    assert _compiled_snapshot(app / '00000002.ksc') == ksc_bc
    by_file = {k['file']: k for k in binscripts.read_all(app)['key']}
    assert by_file['00000001.ksc']['while_down_ms'] == 100
    assert by_file['00000002.ksc']['while_down_ms'] == 500

    # Disallowed duplicate options / kinds
    with pytest.raises(ValueError, match='new_name is only supported'):
        scriptfiles.duplicate_script(app, 'condition', '00000101.csc', new_name='Other')
    for bad_kind in ('application', 'window', 'activex_event'):
        with pytest.raises(ValueError):
            scriptfiles.duplicate_script(app, bad_kind, 'any')


# ------------------------------------------------------------------ batch executor


def test_apply_offline_script_ops_executes_batch_cleanly(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    (app / '00000007.obk').write_bytes(b'bak')

    result = scriptfiles.apply_offline_script_ops(
        app,
        [
            {'action': 'update_metadata', 'kind': 'application', 'name': 'applogic.lgc', 'every_ms': 900},
            {'action': 'update_metadata', 'kind': 'condition', 'name': 'TagA == 1', 'comment': 'Batch updated', 'every_ms': 300},
            {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'CalcScale_B'},
            {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale_B', 'new_name': 'CalcScale_C'},
            {'action': 'duplicate', 'kind': 'condition', 'name': 'TagA == 1', 'comment': 'Clone note', 'every_ms': 600},
            {'action': 'update_metadata', 'kind': 'condition', 'name': '00000102.csc', 'while_false_ms': 1500},
            {'action': 'delete', 'kind': 'activex_event', 'name': 'TrendCtrl1:2'},
        ],
    )

    assert len(result['applied']) == 7
    assert result['created_files'] == ['00000302.nmd', '00000303.nmd', '00000102.csc']
    assert sorted(result['removed_files']) == ['00000007.obk', '00000007.oes']

    data = binscripts.read_all(app)
    assert data['errors'] == []
    assert data['application']['while_running_ms'] == 900
    assert {q['name'] for q in data['quickfunction']} == {'CalcScale', 'CalcScale_B', 'CalcScale_C'}
    cond_by_file = {c['file']: c for c in data['condition']}
    assert cond_by_file['00000101.csc']['comment'] == 'Batch updated'
    assert cond_by_file['00000101.csc']['while_true_ms'] == 300
    assert cond_by_file['00000102.csc']['comment'] == 'Clone note'
    assert cond_by_file['00000102.csc']['while_true_ms'] == 600
    assert cond_by_file['00000102.csc']['while_false_ms'] == 1500
    assert data['activex_event'] == []


def test_apply_offline_script_ops_prevalidates_atomically(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    before_files = {p.name: p.read_bytes() for p in app.iterdir()}

    # Batch where op 1 & 2 are valid, but op 3 fails (duplicate QF name collision within batch)
    with pytest.raises(ValueError, match='already exists'):
        scriptfiles.apply_offline_script_ops(
            app,
            [
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 1234},
                {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'DupFn'},
                {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'dupfn'},
            ],
        )
    assert {p.name: p.read_bytes() for p in app.iterdir()} == before_files

    # Batch where op 1 deletes a script and op 2 tries to update it -> fails before any disk write
    with pytest.raises(ValueError, match='not found'):
        scriptfiles.apply_offline_script_ops(
            app,
            [
                {'action': 'delete', 'kind': 'condition', 'name': 'TagA == 1'},
                {'action': 'update_metadata', 'kind': 'condition', 'name': 'TagA == 1', 'comment': 'Ghost'},
            ],
        )
    assert {p.name: p.read_bytes() for p in app.iterdir()} == before_files

    # Batch attempting to delete application script fails before op 1 writes
    with pytest.raises(ValueError, match='application'):
        scriptfiles.apply_offline_script_ops(
            app,
            [
                {'action': 'update_metadata', 'kind': 'key', 'name': '112', 'every_ms': 50},
                {'action': 'delete', 'kind': 'application', 'name': 'applogic.lgc'},
            ],
        )
    assert {p.name: p.read_bytes() for p in app.iterdir()} == before_files

    # Empty / malformed batch arguments rejected
    with pytest.raises(ValueError):
        scriptfiles.apply_offline_script_ops(app, [])
    with pytest.raises(ValueError):
        scriptfiles.apply_offline_script_ops(app, [{'action': 'unknown', 'kind': 'key', 'name': '112'}])
    with pytest.raises(ValueError):
        scriptfiles.apply_offline_script_ops(
            app, [{'action': 'delete', 'kind': 'key', 'name': '112', 'extra': 1}]
        )


def test_apply_offline_script_ops_delete_then_recreate_numbering(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'app')
    # Add a second condition script 00000102.csc
    scriptfiles.duplicate_script(app, 'condition', '00000101.csc', comment='Second')
    assert (app / '00000102.csc').is_file()

    # Delete 00000102.csc, then duplicate 00000101.csc (reuses 00000102.csc), then edit 00000102.csc
    res = scriptfiles.apply_offline_script_ops(
        app,
        [
            {'action': 'delete', 'kind': 'condition', 'name': '00000102.csc'},
            {'action': 'duplicate', 'kind': 'condition', 'name': '00000101.csc', 'comment': 'Reused'},
            {'action': 'update_metadata', 'kind': 'condition', 'name': '00000102.csc', 'every_ms': 444},
        ],
    )
    assert res['removed_files'] == ['00000102.csc']
    assert res['created_files'] == ['00000102.csc']
    conds = {c['file']: c for c in binscripts.read_all(app)['condition']}
    assert conds['00000102.csc']['comment'] == 'Reused'
    assert conds['00000102.csc']['while_true_ms'] == 444


# ------------------------------------------------------------------ cross-release matrix (10.5 / 10.6 / 17.3)


@pytest.mark.parametrize('release', ['10.5', '10.6', '17.3'])
def test_offline_script_lifecycle_across_releases(make_intouch_project, no_windowmaker, release):
    project = make_intouch_project(release)
    # Add synthetic key + activex scripts and compiled bytecode into the project
    _write_script(
        project / '00000001.ksc',
        _rec(0x0106),
        _rec(0x0108, 1),
        _rec(0x0109, 1),
        _rec(0x010D, 'Show "Main";'),
        COMPILED_A,
        _rec(0x0110, 100),
        _rec(0x010A, 113),
        _rec(0x0107),
    )
    _write_script(
        project / '00000001.oes',
        _rec(0x0126),
        _rec(0x0127, 1),
        _rec(0x012F, 1),
        _rec(0x0129, 'Grid1'),
        _rec(0x012D, 'TagA = 1;'),
        COMPILED_A,
        _rec(0x012E),
    )
    (project / '00000001.obk').write_bytes(b'sidecar')

    ksc_bc = _compiled_snapshot(project / '00000001.ksc')

    res = scriptfiles.apply_offline_script_ops(
        project,
        [
            {'action': 'update_metadata', 'kind': 'application', 'every_ms': 250},
            {'action': 'update_metadata', 'kind': 'condition', 'name': 'TagA == 1', 'comment': f'Rel {release}', 'every_ms': 750},
            {'action': 'update_metadata', 'kind': 'key', 'name': '113', 'every_ms': 300},
            {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'CalcScaleCopy'},
            {'action': 'duplicate', 'kind': 'data_change', 'name': 'TagA'},
            {'action': 'delete', 'kind': 'activex_event', 'name': 'Grid1:1'},
        ],
    )

    assert len(res['applied']) == 6
    assert sorted(res['removed_files']) == ['00000001.obk', '00000001.oes']
    assert res['created_files'] == ['00000302.nmd', '00000202.dch']
    assert _compiled_snapshot(project / '00000001.ksc') == ksc_bc

    data = binscripts.read_all(project)
    assert data['errors'] == []
    assert data['application']['while_running_ms'] == 250
    assert data['condition'][0]['comment'] == f'Rel {release}'
    assert data['condition'][0]['while_true_ms'] == 750
    assert data['key'][0]['while_down_ms'] == 300
    assert {q['name'] for q in data['quickfunction']} == {'CalcScale', 'CalcScaleCopy'}
    assert len(data['data_change']) == 2
    assert data['activex_event'] == []


def test_classify_script_edits_and_plan_offline_public_api(tmp_path, no_windowmaker):
    app = _make_full_synthetic_app(tmp_path / 'plan_app')
    assert scriptfiles.classify_script_edits([
        {'action': 'update_metadata', 'kind': 'application', 'every_ms': 250},
    ]) == 'offline'
    assert scriptfiles.classify_script_edits([
        {'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 2;'},
    ]) == 'windowmaker'
    with pytest.raises(ValueError, match='Cannot mix offline script actions'):
        scriptfiles.classify_script_edits([
            {'action': 'delete', 'kind': 'data_change', 'name': 'TagA'},
            {'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 2;'},
        ])

    before_bytes = {p.name: p.read_bytes() for p in app.iterdir() if p.is_file()}
    planned = scriptfiles.plan_offline(app, [
        {'action': 'update_metadata', 'kind': 'application', 'every_ms': 900},
        {'action': 'duplicate', 'kind': 'quickfunction', 'name': 'CalcScale', 'new_name': 'CalcPlan'},
        {'action': 'delete', 'kind': 'data_change', 'name': 'TagA'},
    ])
    # Planning must be 100% pure / read-only on disk
    assert {p.name: p.read_bytes() for p in app.iterdir() if p.is_file()} == before_bytes
    assert planned['uses_tagdb'] is False
    assert len(planned['review']) == 3
    assert planned['expected']['application']['while_running_ms'] == 900
    assert {q['name'] for q in planned['expected']['quickfunction']} == {'CalcScale', 'CalcPlan'}
    assert planned['expected']['data_change'] == []
    assert '00000302.nmd' in planned['expected_files']
    assert '00000201.dch' not in planned['expected_files']
    # Pruned dead RID_*_START constants stay removed
    for dead in ('RID_APP_START', 'RID_DCH_START', 'RID_KEY_START', 'RID_QF_START', 'RID_OES_START'):
        assert not hasattr(scriptfiles, dead)


# ------------------------------------------------------------------ Wave 6: offline full-body editing & script creation


def _synthetic_tag_by_name() -> dict[str, dict]:
    """Clean synthetic tag table covering Discrete, Integer, Real, and Message tags."""
    return {
        'TagA': {'id': 2, 'name': 'TagA', 'type': 'MemoryDisc'},
        'TagA2': {'id': 3, 'name': 'TagA2', 'type': 'MemoryDisc'},
        'TagB': {'id': 4, 'name': 'TagB', 'type': 'MemoryInt'},
        'TagB2': {'id': 5, 'name': 'TagB2', 'type': 'MemoryInt'},
        'RawVal': {'id': 6, 'name': 'RawVal', 'type': 'MemoryReal'},
        'StatusMsg': {'id': 7, 'name': 'StatusMsg', 'type': 'MemoryMsg'},
        'AppReady': {'id': 8, 'name': 'AppReady', 'type': 'MemoryDisc'},
        'Heartbeat': {'id': 9, 'name': 'Heartbeat', 'type': 'MemoryInt'},
        'TagLog': {'id': 10, 'name': 'TagLog', 'type': 'MemoryDisc'},
    }


def _build_synthetic_tagname_x_bytes(tags: dict[str, dict], *, xdb: bool = False) -> bytes:
    """Pack a clean synthetic tagname.x binary matching ``tags``."""
    type_codes = {
        'MemoryDisc': 0xD1,
        'MemoryInt': 0xD3,
        'MemoryReal': 0xD5,
        'MemoryMsg': 0xD7,
    }
    max_id = max(t['id'] for t in tags.values())
    slots: list[bytearray] = []
    # Slot 0 (id=1): $System AlarmGroup
    sys_slot = bytearray(512)
    sys_slot[0:7] = b'$System'
    sys_slot[84] = 0xD9
    sys_slot[86] = 0xFF
    slots.append(sys_slot)
    by_id = {t['id']: t for t in tags.values()}
    for tid in range(2, max_id + 1):
        buf = bytearray(512)
        t = by_id.get(tid)
        if t is not None:
            nb = t['name'].encode('cp1252')[:32]
            buf[0:len(nb)] = nb
            buf[84] = type_codes[t['type']]
            struct.pack_into('<H', buf, 88, 1)
        slots.append(buf)
    hdr = bytearray(512)
    struct.pack_into('<II', hdr, 0, 0xABCD1234, 8)
    struct.pack_into('<HH', hdr, 0x0C, len(slots), 0)
    if xdb:
        hdr[44:48] = b'XDB_'
    else:
        struct.pack_into('<I', hdr, 44, 1)
    return bytes(hdr) + b''.join(bytes(s) for s in slots)


def _assert_all_bytecode_valid(data: bytes, *, is_win: bool = False) -> list[dict]:
    """Inspect every (0x802C, 0x802B, 0x802D+) block via bytecode.inspect_bytecode_tag_refs."""
    recs = winfiles.split_win_header(data)[0] if is_win else tlv.parse(data, stop_at_sentinel=False, strict=True)
    inspected: list[dict] = []
    idx = 0
    block = 0
    while idx < len(recs):
        if recs[idx].rid == bytecode.RID_BYTECODE_LEN:
            decl = tlv.decode_u32(recs[idx].payload)
            data_rec = recs[idx + 1]
            assert data_rec.rid == bytecode.RID_BYTECODE_DATA
            assert decl == len(data_rec.payload)
            kind = 'tokenized' if (block % 2 == 0) else 'pcode'
            info = bytecode.inspect_bytecode_tag_refs(bytecode.RID_BYTECODE_DATA, data_rec.payload, stream_kind=kind)
            assert info['supported'] is True, f'Block {block} ({kind}) unsupported: {info["reason"]}'
            inspected.append(info)
            block += 1
            idx += 2
            while idx < len(recs) and recs[idx].rid == bytecode.RID_BYTECODE_PLACEHOLDER:
                ph = bytecode.inspect_bytecode_tag_refs(bytecode.RID_BYTECODE_PLACEHOLDER, recs[idx].payload)
                assert ph['supported'] is True
                idx += 1
        else:
            idx += 1
    return inspected


def _make_compilable_synthetic_app(root: Path, *, win_version: int = 2020) -> tuple[Path, dict[str, dict]]:
    """Build a synthetic InTouch app with tagname.x, all standalone scripts (incl. parameterless QF), and windows."""
    tags = _synthetic_tag_by_name()
    root.mkdir(parents=True, exist_ok=True)
    (root / 'tagname.x').write_bytes(_build_synthetic_tagname_x_bytes(tags, xdb=(win_version == 2160)))
    ver_str = '17.3.000' if win_version == 2160 else '10.6.000'
    (root / 'vers_res.inf').write_bytes(f'{ver_str}\r\n1280\r\n1024\r\n'.encode('ascii'))
    (root / 'INTOUCH.INI').write_bytes(b'[InTouch]\r\nAppName0=SynthApp\r\nWinWidth=1280\r\nWinHeight=1024\r\n')

    def _bc_script(src: str) -> bytes:
        return tlv.serialize(qscript.compile_script(src, tags).to_tlv_records())

    def _bc_expr(expr: str) -> bytes:
        return tlv.serialize(qscript.compile_expression(expr, tags, expected_type='discrete').to_tlv_records())

    # Application script (on_startup + while_running populated; on_shutdown empty)
    _write_script(
        root / 'applogic.lgc',
        _rec(0x0100),
        _rec(0x003C, win_version),
        _rec(0x00EB, 1),
        _rec(0x0102, 'AppReady = 1;'),
        _bc_script('AppReady = 1;'),
        _rec(0x00EB, 1),
        _rec(0x0103, 'Heartbeat = Heartbeat + 1;'),
        _bc_script('Heartbeat = Heartbeat + 1;'),
        _rec(0x00EB, 0),
        _rec(0x0105, 500),
        _rec(0x0101),
    )

    # Condition script (condition + on_true populated; on_false/while_false/while_true empty)
    _write_script(
        root / '00000101.csc',
        _rec(0x00E7),
        _rec(0x003C, win_version),
        _rec(0x00E9, 101),
        _rec(0x00EA, 'Initial condition'),
        _rec(0x00EB, 1),
        _rec(0x00EC, 'TagA == 1'),
        _bc_expr('TagA == 1'),
        _rec(0x00EB, 0),
        _rec(0x00EB, 0),
        _rec(0x00EB, 1),
        _rec(0x00EF, 'TagB = 1;'),
        _bc_script('TagB = 1;'),
        _rec(0x00EB, 0),
        _rec(0x00F1, 0),
        _rec(0x00F2, 250),
        _rec(0x00E8),
    )

    # Data Change script
    _write_script(
        root / '00000201.dch',
        _rec(0x00F3),
        _rec(0x003C, win_version),
        _rec(0x00F4, 201),
        _rec(0x00F8, tags['TagA']['id']),
        _rec(0x0116, 'TagA'),
        _rec(0x00F9, 0),
        _rec(0x00F5, 1),
        _rec(0x00F6, 'TagLog = TagA;'),
        _bc_script('TagLog = TagA;'),
        _rec(0x00F7),
    )

    # Key script (on_key_down populated; while_down/on_key_up empty)
    _write_script(
        root / '00000001.ksc',
        _rec(0x0106),
        _rec(0x003C, win_version),
        _rec(0x0108, 1),
        _rec(0x0109, 1),
        _rec(0x010D, 'Show "Help";'),
        _bc_script('Show "Help";'),
        _rec(0x0109, 0),
        _rec(0x0109, 0),
        _rec(0x0110, 100),
        _rec(0x010A, 112),
        _rec(0x010B, 0),
        _rec(0x010C, 0),
        _rec(0x0107),
    )

    # Parameterless QuickFunction (offline-editable)
    _write_script(
        root / '00000301.nmd',
        _rec(0x0118),
        _rec(0x003C, win_version),
        _rec(0x0119, 301),
        _rec(0x011D, 1),
        _rec(0x011E, 0),
        _rec(0x011F, 'ResetAlarms'),
        _rec(0x0122, 0),
        _rec(0x011A, 1),
        _rec(0x011B, 'TagA = 0;'),
        _bc_script('TagA = 0;'),
        _rec(0x0123, 0),
        _rec(0x011C),
    )

    # Parameterized QuickFunction (must raise UnsupportedQuickScriptError on body edit!)
    _write_script(
        root / '00000302.nmd',
        _rec(0x0118),
        _rec(0x003C, win_version),
        _rec(0x0119, 302),
        _rec(0x011D, 1),
        _rec(0x011E, 1),
        _rec(0x011F, 'CalcWithArg'),
        _rec(0x0120, 'InputVal'),
        _rec(0x0121, 2),
        _rec(0x0122, 0),
        _rec(0x011A, 1),
        _rec(0x011B, 'RETURN InputVal * 2;'),
        _bc_script('TagA = 0;'),
        _rec(0x0123, 0),
        _rec(0x011C),
    )

    # Two windows: win00001.win (has on_show script) and win00002.win (empty 0xFA(0) + trailing 0x2B group marker!)
    (root / 'ww_wdws.ndx').write_bytes(b'    1 Main\r\n    2 EmptyWin\r\n')
    win1_obj_tail = b''.join([
        _rec(0x002A),
        _rec(0x002D, 9),
        _rec(0x0037, struct.pack('<4i', 10, 10, 100, 50)),
        _rec(0x002F),
        _rec(0x0033),
        _rec(0),
    ])
    win1_bytes = b''.join([
        _rec(0x0032),
        _rec(0x003C, win_version),
        _rec(0x003D, 1280),
        _rec(0x003E, 1024),
        _rec(0x0013, 'Main'),
        _rec(0x0014, 'Main window'),
        _rec(0x0017, b'\xdc\xe2\xeb\x00'),
        _rec(0x0021, 1280),
        _rec(0x0022, 900),
        _rec(0x0034),
        _rec(0x00FA, 1),
        _rec(0x00FB, 1),
        _rec(0x8004, 'AppReady = 1;'),
        _bc_script('AppReady = 1;'),
        _rec(0x00FB, 0),
        _rec(0x00FB, 0),
    ]) + win1_obj_tail
    (root / 'win00001.win').write_bytes(win1_bytes)

    win2_bytes = b''.join([
        _rec(0x0032),
        _rec(0x003C, win_version),
        _rec(0x003D, 1280),
        _rec(0x003E, 1024),
        _rec(0x0013, 'EmptyWin'),
        _rec(0x0014, ''),
        _rec(0x0017, b'\xff\xff\xff\x00'),
        _rec(0x0021, 800),
        _rec(0x0022, 600),
        _rec(0x0034),
        _rec(0x00FA, 0),
        _rec(0x002B),  # Group start marker right after 0xFA(0), matching InTouch 2017
        _rec(0x002D, 12),
    ]) + win1_obj_tail
    (root / 'win00002.win').write_bytes(win2_bytes)

    return root, tags


def test_offline_body_edit_application_preserves_untouched_slots(tmp_path, no_windowmaker):
    app, tags = _make_compilable_synthetic_app(tmp_path / 'app_lgc')
    lgc = app / 'applogic.lgc'
    before_recs = tlv.parse(lgc.read_bytes(), strict=True)
    # Capture original on_startup bytecode records (between 0x0102 and 2nd 0x00EB)
    idx_102 = next(i for i, r in enumerate(before_recs) if r.rid == 0x0102)
    on_startup_bc_before = [(r.rid, r.raw) for r in before_recs[idx_102 + 1:idx_102 + 7]]

    # Edit while_running + populate previously empty on_shutdown + update while_running_ms
    res = scriptfiles.set_script_body(
        app,
        'application',
        slots={
            'while_running': 'IF TagA == 1 THEN\n    Heartbeat = Heartbeat + 2;\nENDIF;',
            'on_shutdown': 'AppReady = 0;',
        },
        while_running_ms=750,
    )
    assert res['action'] == 'set_body'
    assert res['kind'] == 'application'
    assert res['changed'] is True
    assert set(res['edited_slots']) == {'while_running', 'on_shutdown'}
    assert tags['TagA']['id'] in res['tag_ids']
    assert tags['Heartbeat']['id'] in res['tag_ids']

    after_bytes = lgc.read_bytes()
    blocks = _assert_all_bytecode_valid(after_bytes)
    assert len(blocks) == 6  # 3 slots * 2 streams

    # Untouched on_startup bytecode MUST remain 100% byte-for-byte identical
    after_recs = tlv.parse(after_bytes, strict=True)
    a_idx_102 = next(i for i, r in enumerate(after_recs) if r.rid == 0x0102)
    assert [(r.rid, r.raw) for r in after_recs[a_idx_102 + 1:a_idx_102 + 7]] == on_startup_bc_before

    snap = binscripts.read_all(app)['application']
    assert snap['on_startup'] == 'AppReady = 1;'
    assert snap['while_running'] == 'IF TagA == 1 THEN\r\n    Heartbeat = Heartbeat + 2;\r\nENDIF;'
    assert snap['on_shutdown'] == 'AppReady = 0;'
    assert snap['while_running_ms'] == 750

    # Clearing while_running to empty string removes 0x0103 + its bytecode, leaving 0x00EB(0)
    res_clear = scriptfiles.set_script_body(app, 'application', slot='while_running', script='')
    assert res_clear['after']['while_running'] == ''
    assert len(_assert_all_bytecode_valid(lgc.read_bytes())) == 4
    assert binscripts.read_all(app)['application']['while_running'] == ''


def test_offline_body_edit_condition_expression_slots_timers_comment(tmp_path, no_windowmaker):
    app, tags = _make_compilable_synthetic_app(tmp_path / 'app_csc')
    csc = app / '00000101.csc'

    # First edit only on_false + while_false + while_false_ms: condition & on_true bytecode stay untouched!
    before_recs = tlv.parse(csc.read_bytes(), strict=True)
    cond_idx = next(i for i, r in enumerate(before_recs) if r.rid == 0x00EC)
    cond_bc_before = [(r.rid, r.raw) for r in before_recs[cond_idx + 1:cond_idx + 7]]

    res1 = scriptfiles.set_script_body(
        app,
        'condition',
        'TagA == 1',
        slots={'on_false': 'TagB = 0;', 'while_false': 'TagB = TagB + 1;'},
        while_false_ms=1200,
        comment='Updated offline',
    )
    assert res1['changed'] is True
    assert len(_assert_all_bytecode_valid(csc.read_bytes())) == 8  # condition + on_false + while_false + on_true
    after_recs = tlv.parse(csc.read_bytes(), strict=True)
    a_cond_idx = next(i for i, r in enumerate(after_recs) if r.rid == 0x00EC)
    assert [(r.rid, r.raw) for r in after_recs[a_cond_idx + 1:a_cond_idx + 7]] == cond_bc_before

    # Now update condition expression itself (with integer->discrete coercion!) + while_true + while_true_ms
    res2 = scriptfiles.set_script_body(
        app,
        'condition',
        '00000101.csc',
        condition='TagB > 5 AND NOT TagA2',
        slot='while_true',
        script='StatusMsg = "Running";',
        while_true_ms=400,
    )
    assert res2['after']['condition'] == 'TagB > 5 AND NOT TagA2'
    assert res2['after']['while_true'] == 'StatusMsg = "Running";'
    assert res2['after']['while_true_ms'] == 400
    assert len(_assert_all_bytecode_valid(csc.read_bytes())) == 10  # all 5 slots populated!

    entry = binscripts.read_all(app)['condition'][0]
    assert entry['condition'] == 'TagB > 5 AND NOT TagA2'
    assert entry['on_true'] == 'TagB = 1;'
    assert entry['while_true'] == 'StatusMsg = "Running";'
    assert entry['on_false'] == 'TagB = 0;'
    assert entry['while_false'] == 'TagB = TagB + 1;'
    assert entry['while_true_ms'] == 400
    assert entry['while_false_ms'] == 1200
    assert entry['comment'] == 'Updated offline'


def test_offline_body_edit_data_change_key_and_quickfunction(tmp_path, no_windowmaker):
    app, tags = _make_compilable_synthetic_app(tmp_path / 'app_dkq')

    # 1. data_change: update body + trigger tag (0x00F8 + 0x0116 + 0x00F9)
    res_dch = scriptfiles.set_script_body(
        app, 'data_change', 'TagA',
        script='TagLog = TagA2;\nTagB = TagB + 1;',
        trigger='TagA2',
    )
    assert res_dch['changed'] is True
    assert res_dch['after']['tag'] == 'TagA2'
    dch_bytes = (app / '00000201.dch').read_bytes()
    assert len(_assert_all_bytecode_valid(dch_bytes)) == 2
    dch_recs = tlv.parse(dch_bytes, strict=True)
    assert tlv.decode_u32(tlv.find_record(dch_recs, 0x00F8).payload) == tags['TagA2']['id']
    assert tlv.decode_tlv_text(tlv.find_record(dch_recs, 0x0116).payload) == 'TagA2'
    assert tlv.decode_i32(tlv.find_record(dch_recs, 0x00F9).payload) == 0

    # Dotfield or unknown trigger raises UnsupportedQuickScriptError
    with pytest.raises(qscript.UnsupportedQuickScriptError):
        scriptfiles.set_script_body(app, 'data_change', 'TagA2', trigger='TagB.00')
    with pytest.raises(qscript.UnsupportedQuickScriptError):
        scriptfiles.set_script_body(app, 'data_change', 'TagA2', trigger='NoSuchTag')

    # 2. key: update while_down + on_key_up + while_down_ms; on_key_down preserved byte-for-byte
    ksc_before = tlv.parse((app / '00000001.ksc').read_bytes(), strict=True)
    k_idx = next(i for i, r in enumerate(ksc_before) if r.rid == 0x010D)
    k_bc_before = [(r.rid, r.raw) for r in ksc_before[k_idx + 1:k_idx + 7]]
    res_ksc = scriptfiles.set_script_body(
        app, 'key', '112',
        slots={'while_down': 'TagB = TagB + 1;', 'on_key_up': 'Hide "Help";'},
        while_down_ms=200,
    )
    assert res_ksc['after']['while_down_ms'] == 200
    ksc_after_bytes = (app / '00000001.ksc').read_bytes()
    assert len(_assert_all_bytecode_valid(ksc_after_bytes)) == 6
    ksc_after = tlv.parse(ksc_after_bytes, strict=True)
    ak_idx = next(i for i, r in enumerate(ksc_after) if r.rid == 0x010D)
    assert [(r.rid, r.raw) for r in ksc_after[ak_idx + 1:ak_idx + 7]] == k_bc_before

    # 3. quickfunction: parameterless QF succeeds; parameterized QF raises UnsupportedQuickScriptError
    res_qf = scriptfiles.set_script_body(
        app, 'quickfunction', 'ResetAlarms',
        script='TagA = 0;\nTagA2 = 0;\nStatusMsg = "Clear";',
    )
    assert res_qf['changed'] is True
    assert len(_assert_all_bytecode_valid((app / '00000301.nmd').read_bytes())) == 2
    assert binscripts.read_all(app)['quickfunction'][0]['script'] == 'TagA = 0;\r\nTagA2 = 0;\r\nStatusMsg = "Clear";'

    with pytest.raises(qscript.UnsupportedQuickScriptError, match='formal parameters'):
        scriptfiles.set_script_body(app, 'quickfunction', 'CalcWithArg', script='TagB = 1;')


def test_offline_body_edit_window_scripts_preserves_objects_and_invalidates_caches(tmp_path, no_windowmaker):
    app, tags = _make_compilable_synthetic_app(tmp_path / 'app_win')

    # Plant stale derived caches for win00001 & win00002 + windowcache.inf
    for fname in ('win00001.wvw', 'win00001.bmp', 'win00001.wbk', 'win00001.hed', 'windowcache.inf'):
        (app / fname).write_bytes(b'stale')

    win1_orig_tail = winfiles.split_win_header((app / 'win00001.win').read_bytes())[1]
    res1 = scriptfiles.set_script_body(
        app, 'window', 'Main',
        slots={'while_showing': 'Heartbeat = Heartbeat + 1;', 'on_hide': 'AppReady = 0;'},
        while_showing_ms=500,
    )
    assert res1['changed'] is True
    assert res1['file'] == 'win00001.win'
    assert sorted(res1['removed_caches']) == sorted([
        'win00001.wvw', 'win00001.bmp', 'win00001.wbk', 'win00001.hed', 'windowcache.inf',
    ])
    for fname in ('win00001.wvw', 'win00001.bmp', 'win00001.wbk', 'win00001.hed', 'windowcache.inf'):
        assert not (app / fname).exists()

    win1_bytes = (app / 'win00001.win').read_bytes()
    assert winfiles.split_win_header(win1_bytes)[1] == win1_orig_tail
    assert len(_assert_all_bytecode_valid(win1_bytes, is_win=True)) == 6
    meta1 = binscripts.read_win_metadata(app / 'win00001.win')['scripts']
    assert meta1 == {
        'on_show': 'AppReady = 1;',
        'while_showing': 'Heartbeat = Heartbeat + 1;',
        'on_hide': 'AppReady = 0;',
        'while_showing_ms': 500,
    }

    # Edit EmptyWin (originally 0xFA(0) followed by 0x2B group record!): verify 0x2B + tail preserved byte-for-byte
    _w2_orig_h, w2_orig_tail = winfiles.split_win_header((app / 'win00002.win').read_bytes())
    assert w2_orig_tail[:12][4:8] == b'\x2b\x00\x00\x00'

    res2 = scriptfiles.set_script_body(app, 'window', 'EmptyWin', slot='on_show', script='TagA = 1;')
    assert res2['changed'] is True
    _w2_new_h, w2_new_tail = winfiles.split_win_header((app / 'win00002.win').read_bytes())
    assert w2_new_tail == w2_orig_tail
    assert len(_assert_all_bytecode_valid((app / 'win00002.win').read_bytes(), is_win=True)) == 2
    assert binscripts.window_scripts(app / 'win00002.win')['on_show'] == 'TagA = 1;'

    # Clearing EmptyWin's only script collapses cleanly back to 0xFA(0) while preserving 0x2B + tail
    scriptfiles.set_script_body(app, 'window', 'EmptyWin', slot='on_show', script='')
    _w2_clr_h, w2_clr_tail = winfiles.split_win_header((app / 'win00002.win').read_bytes())
    assert w2_clr_tail == w2_orig_tail
    assert binscripts.window_scripts(app / 'win00002.win') == {'on_show': '', 'while_showing': '', 'on_hide': ''}


@pytest.mark.parametrize(('win_version', 'expected_fmt'), [(2020, 2020), (2160, 2160)])
def test_create_condition_and_data_change_scripts_offline(tmp_path, no_windowmaker, win_version, expected_fmt):
    app, tags = _make_compilable_synthetic_app(tmp_path / f'app_create_{win_version}', win_version=win_version)
    # Plant stale backup sidecar 00000102.cbk to verify next_script_number skips to 00000103.csc
    (app / '00000102.cbk').write_bytes(b'old')

    res_csc = scriptfiles.create_script(
        app,
        'condition',
        condition='TagA == 1 AND TagB >= 10',
        on_true='StatusMsg = "High";',
        while_true='Heartbeat = Heartbeat + 1;',
        on_false='StatusMsg = "Normal";',
        comment='Auto-created condition',
        while_true_ms=500,
        while_false_ms=1000,
    )
    assert res_csc['action'] == 'create'
    assert res_csc['file'] == '00000103.csc'
    assert res_csc['number'] == 103
    assert res_csc['format_version'] == expected_fmt
    assert res_csc['created_files'] == ['00000103.csc']

    csc_bytes = (app / '00000103.csc').read_bytes()
    assert len(_assert_all_bytecode_valid(csc_bytes)) == 8
    csc_recs = tlv.parse(csc_bytes, strict=True)
    assert tlv.decode_i32(tlv.find_record(csc_recs, 0x003C).payload) == expected_fmt
    assert tlv.decode_i32(tlv.find_record(csc_recs, scriptfiles.RID_COND_ID).payload) == 103

    res_dch = scriptfiles.create_script(
        app,
        'data_change',
        tag='TagB',
        script='IF TagB > 100 THEN\n    TagA = 1;\nENDIF;',
    )
    assert res_dch['action'] == 'create'
    assert res_dch['file'] == '00000202.dch'
    assert res_dch['number'] == 202
    assert res_dch['format_version'] == expected_fmt

    dch_bytes = (app / '00000202.dch').read_bytes()
    assert len(_assert_all_bytecode_valid(dch_bytes)) == 2

    # Created scripts are immediately compatible with bytecode.substitute_tags_in_script_bytes!
    sub_bytes, sub_info = bytecode.substitute_tags_in_script_bytes(dch_bytes, {'TagB': 'TagB2'}, tags)
    assert sub_info['trigger_replaced'] is True
    assert sub_info['text_replacements'] >= 2
    assert sub_info['bytecode_replacements'] >= 3
    assert len(_assert_all_bytecode_valid(sub_bytes)) == 2

    snap = binscripts.read_all(app)
    assert snap['errors'] == []
    assert any(c['file'] == '00000103.csc' and c['comment'] == 'Auto-created condition' for c in snap['condition'])
    assert any(d['file'] == '00000202.dch' and d['tag'] == 'TagB' for d in snap['data_change'])


def test_classify_script_edits_offline_routing_and_unsupported_fallback(tmp_path, no_windowmaker):
    app, tags = _make_compilable_synthetic_app(tmp_path / 'app_cls')
    snap = binscripts.read_all(app)

    # 1. Backwards compatibility when has_tagname_x=False
    assert scriptfiles.classify_script_edits(
        [{'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 1;'}],
        has_tagname_x=False,
    ) == 'windowmaker'
    with pytest.raises(ValueError, match='Cannot mix offline script actions'):
        scriptfiles.classify_script_edits(
            [
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 100},
                {'kind': 'application', 'slot': 'on_startup', 'script': 'AppReady = 1;'},
            ],
            has_tagname_x=False,
        )

    # 2. has_tagname_x=True: legacy body edits (including aliases) + explicit set_body/create + offline ops mix freely!
    mixed_ok = [
        {'kind': 'application', 'slot': 'on_startup', 'text': 'AppReady = 1;'},
        {'kind': 'data_change', 'name': 'TagA', 'body': 'TagLog = TagA;'},
        {'action': 'set_body', 'kind': 'condition', 'name': 'TagA == 1', 'scripts': {'on_true': 'TagB = 2;'}},
        {'action': 'create', 'kind': 'condition', 'condition': 'TagA2 == 1', 'on_true': 'TagB = 3;'},
        {'action': 'update_metadata', 'kind': 'application', 'every_ms': 300},
        {'action': 'substitute_tags', 'tags': {'TagB': 'TagB2'}},
    ]
    mode, reason = scriptfiles.classify_script_edits_with_reason(
        mixed_ok, has_tagname_x=True, tag_by_name=tags, snapshot=snap
    )
    assert mode == 'offline'
    assert reason is None
    assert scriptfiles.classify_script_edits(mixed_ok, has_tagname_x=True, tag_by_name=tags, snapshot=snap) == 'offline'

    # 3. UnsupportedQuickScriptError on all-legacy body edits -> cleanly classifies as 'windowmaker' with reason!
    for label, legacy_edit, expected_substr in [
        ('ActiveX #ThisControl', {'kind': 'activex_event', 'name': 'Ctrl:1', 'script': 'TagA = #ThisControl.Val;'}, '#ThisControl'),
        ('Parameterized QF via snapshot', {'kind': 'quickfunction', 'name': 'CalcWithArg', 'script': 'TagB = 1;'}, 'formal parameters'),
        ('RETURN keyword', {'kind': 'quickfunction', 'name': 'ResetAlarms', 'script': 'RETURN 1;'}, 'RETURN'),
        ('Unknown tag', {'kind': 'application', 'slot': 'on_startup', 'script': 'UnknownTag = 1;'}, 'Unknown tag'),
        ('FOR STEP loop', {'kind': 'application', 'slot': 'on_startup', 'script': 'DIM i AS INTEGER;\r\nFOR i = 1 TO 5 STEP 2\r\nNEXT;'}, 'STEP'),
    ]:
        m, r = scriptfiles.classify_script_edits_with_reason(
            [legacy_edit], has_tagname_x=True, tag_by_name=tags, snapshot=snap
        )
        assert m == 'windowmaker', f'{label}: expected windowmaker, got {m}'
        assert r is not None and expected_substr in r, f'{label}: unexpected reason {r!r}'

    # 4. UnsupportedQuickScriptError mixed with offline-only ops -> raises clear ValueError!
    with pytest.raises(ValueError, match='Cannot mix offline script actions'):
        scriptfiles.classify_script_edits(
            [
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 400},
                {'kind': 'activex_event', 'name': 'Ctrl:1', 'script': 'TagA = #ThisControl.Val;'},
            ],
            has_tagname_x=True,
            tag_by_name=tags,
            snapshot=snap,
        )


def test_plan_offline_and_apply_mixed_batch_body_create_metadata_sub_and_window(tmp_path, no_windowmaker):
    app, tags = _make_compilable_synthetic_app(tmp_path / 'app_mixed')
    before_bytes = {p.name: p.read_bytes() for p in app.iterdir() if p.is_file()}

    batch = [
        # Legacy body edit on application
        {'kind': 'application', 'slot': 'on_shutdown', 'script': 'AppReady = 0;'},
        # Create new condition script
        {
            'action': 'create',
            'kind': 'condition',
            'condition': 'TagA == 1',
            'on_true': 'TagB = 42;',
            'comment': 'Brand new',
            'every_ms': 300,
        },
        # Update metadata on the newly created script (00000102.csc)
        {'action': 'update_metadata', 'kind': 'condition', 'name': '00000102.csc', 'while_false_ms': 900},
        # Create new data change script
        {'action': 'create', 'kind': 'data_change', 'tag': 'TagB', 'script': 'TagB = TagB + 1;'},
        # Substitute TagB -> TagB2 across ALL scripts (including the newly created .csc & .dch!)
        {'action': 'substitute_tags', 'tags': {'TagB': 'TagB2'}},
        # Edit window header script
        {'action': 'set_body', 'kind': 'window', 'window': 'Main', 'slot': 'on_hide', 'script': 'TagA = 0;'},
    ]

    # Dry-run plan_offline MUST be 100% pure / read-only
    planned = scriptfiles.plan_offline(app, batch, tag_by_name=tags)
    assert {p.name: p.read_bytes() for p in app.iterdir() if p.is_file()} == before_bytes
    assert planned['uses_tagdb'] is True
    assert len(planned['review']) == len(batch)
    assert '00000102.csc' in planned['expected_files']
    assert '00000202.dch' in planned['expected_files']
    assert 'win00001.win' in planned['expected_window_files']

    # Execute batch
    res = scriptfiles.apply_offline_script_ops(app, batch, tag_by_name=tags)
    assert len(res['applied']) == len(batch)
    assert res['created_files'] == ['00000102.csc', '00000202.dch']

    # Exact SHA-256 parity between dry-run plan and applied files on disk!
    assert scriptfiles.standalone_script_hashes(app) == planned['expected_files']
    assert hashlib.sha256((app / 'win00001.win').read_bytes()).hexdigest() == planned['expected_window_files']['win00001.win']

    after = binscripts.read_all(app)
    assert after['errors'] == []
    assert after['application']['on_shutdown'] == 'AppReady = 0;'
    cond_new = next(c for c in after['condition'] if c['file'] == '00000102.csc')
    assert cond_new['on_true'] == 'TagB2 = 42;'
    assert cond_new['while_false_ms'] == 900
    dch_new = next(d for d in after['data_change'] if d['file'] == '00000202.dch')
    assert dch_new['tag'] == 'TagB2'
    assert dch_new['script'] == 'TagB2 = TagB2 + 1;'
    assert binscripts.window_scripts(app / 'win00001.win')['on_hide'] == 'TagA = 0;'

    # Atomic pre-validation: if later op fails (e.g. unknown tag), ZERO files change on disk
    mid_bytes = {p.name: p.read_bytes() for p in app.iterdir() if p.is_file()}
    with pytest.raises(qscript.UnsupportedQuickScriptError):
        scriptfiles.apply_offline_script_ops(
            app,
            [
                {'action': 'update_metadata', 'kind': 'application', 'every_ms': 999},
                {'action': 'set_body', 'kind': 'application', 'slot': 'on_startup', 'script': 'MissingTag = 1;'},
            ],
            tag_by_name=tags,
        )
    assert {p.name: p.read_bytes() for p in app.iterdir() if p.is_file()} == mid_bytes


@pytest.mark.parametrize('release', ['10.5', '10.6', '17.3'])
def test_offline_body_editing_and_creation_across_releases(make_intouch_project, no_windowmaker, release):
    project = make_intouch_project(release)
    expected_fmt = 2160 if release.startswith('17.') else 2020

    # Edit condition body, data_change body, application body, window script, and create new .csc & .dch — all offline!
    ops = [
        {'kind': 'application', 'slot': 'on_startup', 'script': 'TagA = 1;\nTagB = 5;'},
        {'action': 'set_body', 'kind': 'condition', 'name': 'TagA == 1', 'slot': 'on_false', 'script': 'TagB = 0;'},
        {'action': 'set_body', 'kind': 'data_change', 'name': 'TagA', 'script': 'StatusMsg = "Changed";'},
        {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_show', 'script': 'TagA = 1;'},
        {'action': 'create', 'kind': 'condition', 'condition': 'TagB > 0', 'on_true': 'StatusMsg = "Active";'},
        {'action': 'create', 'kind': 'data_change', 'tag': 'TagB', 'script': 'TagA = 1;'},
    ]
    tdb = tagdb.read_tagname_x(project)['by_name']
    assert scriptfiles.classify_script_edits(ops, has_tagname_x=True, tag_by_name=tdb) == 'offline'

    planned = scriptfiles.plan_offline(project, ops)
    res = scriptfiles.apply_offline_script_ops(project, ops)
    assert len(res['applied']) == len(ops)
    assert scriptfiles.standalone_script_hashes(project) == planned['expected_files']

    # Verify newly created files carry the release's exact format version (2020 for 10.5/10.6, 2160 for 17.3)
    for created_name in res['created_files']:
        raw = (project / created_name).read_bytes()
        assert len(_assert_all_bytecode_valid(raw)) >= 2
        recs = tlv.parse(raw, strict=True)
        assert tlv.decode_i32(tlv.find_record(recs, 0x003C).payload) == expected_fmt

    snap = binscripts.read_all(project)
    assert snap['errors'] == []
    assert snap['application']['on_startup'] == 'TagA = 1;\r\nTagB = 5;'
    assert len(snap['condition']) == 2
    assert len(snap['data_change']) == 2
    assert binscripts.window_scripts(project / 'win00001.win')['on_show'] == 'TagA = 1;'


def test_window_script_edit_preserves_v17_0xff_timer_between_while_showing_and_on_hide(
    make_intouch_project, no_windowmaker
):
    """Regression: InTouch 17.3 stores while_showing_ms as 0x00FF between slot 1 and slot 2.

    Editing while_showing must preserve exactly 3 0x00FB slots (never inserting a bogus 4th
    0x00FB before 0x00FF which causes InTouch 'Unknown key in LoadApplication: 251').
    """
    project = make_intouch_project('17.3')
    win_path = project / 'win00001.win'
    tdb = tagdb.read_tagname_x(project)['by_name']

    # Build a realistic InTouch 17.3 window header containing on_show, while_showing, 0x00FF (200ms), on_hide
    header_recs, tail_bytes = winfiles.split_win_header(win_path.read_bytes())
    fa_idx = next(i for i, r in enumerate(header_recs) if r.rid == 0x00FA)
    s0 = [tlv.build_record(0x00FB, tlv.encode_i32(1)), *scriptfiles._compile_slot_records(0x8004, 'TagA = 1;', tdb, is_expression=False, existing_payload=None, label='window.on_show')[0]]
    s1 = [tlv.build_record(0x00FB, tlv.encode_i32(1)), *scriptfiles._compile_slot_records(0x8004, 'TagB = 1;', tdb, is_expression=False, existing_payload=None, label='window.while_showing')[0]]
    s2 = [tlv.build_record(0x00FB, tlv.encode_i32(1)), *scriptfiles._compile_slot_records(0x8004, 'TagA = 0;', tdb, is_expression=False, existing_payload=None, label='window.on_hide')[0]]
    v17_ws = [
        tlv.build_record(0x00FA, tlv.encode_i32(1)),
        *s0,
        *s1,
        tlv.build_record(0x00FF, tlv.encode_i32(200)),
        *s2,
    ]
    win_path.write_bytes(tlv.serialize([*header_recs[:fa_idx], *v17_ws]) + tail_bytes)

    ops = [{'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'while_showing', 'script': 'TagB = 2;'}]
    scriptfiles.apply_offline_script_ops(project, ops)

    after_hdr, _ = winfiles.split_win_header(win_path.read_bytes())
    markers = [(r.rid, tlv.decode_i32(r.payload)) for r in after_hdr if r.rid in (0x00FA, 0x00FB, 0x00FC, 0x00FF)]
    assert markers == [(0x00FA, 1), (0x00FB, 1), (0x00FB, 1), (0x00FF, 200), (0x00FB, 1)]
    hdr_info = binscripts.window_header(win_path)
    assert hdr_info['on_show'] == 'TagA = 1;'
    assert hdr_info['while_showing'] == 'TagB = 2;'
    assert hdr_info['on_hide'] == 'TagA = 0;'
    assert hdr_info['while_showing_ms'] == 200

    # Clearing while_showing while on_show/on_hide remain active must drop 0x00FF
    # (leaving 0x00FF after 0x00FB=0 causes InTouch 'Unknown key in LoadApplication: 251').
    scriptfiles.apply_offline_script_ops(
        project,
        [{'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'while_showing', 'script': ''}],
    )
    mid_hdr, _ = winfiles.split_win_header(win_path.read_bytes())
    mid_markers = [(r.rid, tlv.decode_i32(r.payload)) for r in mid_hdr if r.rid in (0x00FA, 0x00FB, 0x00FC, 0x00FF)]
    assert mid_markers == [(0x00FA, 1), (0x00FB, 1), (0x00FB, 0), (0x00FB, 1)]

    # Clearing all remaining slots must collapse to a single (0x00FA, 0) with zero 0x00FB/0x00FF records.
    scriptfiles.apply_offline_script_ops(
        project,
        [
            {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_show', 'script': ''},
            {'action': 'set_body', 'kind': 'window', 'name': 'Main', 'slot': 'on_hide', 'script': ''},
        ],
    )
    empty_hdr, _ = winfiles.split_win_header(win_path.read_bytes())
    empty_markers = [(r.rid, tlv.decode_i32(r.payload)) for r in empty_hdr if r.rid in (0x00FA, 0x00FB, 0x00FC, 0x00FF)]
    assert empty_markers == [(0x00FA, 0)]


def test_quickfunction_offline_compile_uses_one_based_local_indices(tmp_path, no_windowmaker):
    """QuickFunction (.nmd) bodies reserve local slot 0, so DIM locals must start at index 1."""
    app, _tags = _make_compilable_synthetic_app(tmp_path / 'app_qf_locals')
    scriptfiles.apply_offline_script_ops(
        app,
        [
            {
                'action': 'set_body',
                'kind': 'quickfunction',
                'name': 'ResetAlarms',
                'script': 'DIM n AS INTEGER;\r\nn = 1;\r\nTagB = n;',
            },
            {
                'action': 'set_body',
                'kind': 'application',
                'slot': 'on_startup',
                'script': 'DIM n AS INTEGER;\r\nn = 1;\r\nTagB = n;',
            },
        ],
    )
    snap = binscripts.read_all(app)
    qf_file = next(q['file'] for q in snap['quickfunction'] if q['name'] == 'ResetAlarms')
    qf_bc = [r.payload for r in tlv.parse((app / qf_file).read_bytes(), stop_at_sentinel=False, strict=False) if r.rid == 0x802B]
    app_bc = [r.payload for r in tlv.parse((app / 'applogic.lgc').read_bytes(), stop_at_sentinel=False, strict=False) if r.rid == 0x802B]
    # QuickFunction uses 1-based local index (0x0001), Application script uses 0-based (0x0000)
    assert b'\x4D\x01\x00n\x00' in qf_bc[0]
    assert b'\x05\x4D\x50\x01\x00' in qf_bc[1]
    assert b'\x4D\x00\x00n\x00' in app_bc[0]
    assert b'\x05\x4D\x50\x00\x00' in app_bc[1]
