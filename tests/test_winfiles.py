"""Tests for the pure-Python offline window file & index engine (src/windowsmaker_mcp/winfiles.py)."""
from __future__ import annotations

from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import binscripts, common, resolution, tlv, winfiles


def _build_rich_win(
    *,
    title: str = 'Main',
    comment: str | None = 'Overview window',
    bg_color: bytes = b'\x10\x20\x30\x00',
    width: int = 1024,
    height: int = 768,
    screen: tuple[int, int] = (1920, 1080),
    win_version: int = 2070,
    while_showing_ms: int | None = 500,
    encoding: str = 'cp1252',
    bom: bool = False,
    include_padded_0x13: bool = False,
    object_marker: int = 0x2C,
    trailing_blob: bytes | None = None,
) -> tuple[bytes, bytes]:
    """Construct a realistic .win binary with header scripts, compiled bytecode, and opaque object tail.

    Returns ``(full_win_bytes, exact_object_tail_bytes)``.
    """
    enc = lambda s: tlv.encode_tlv_text(s, encoding=encoding, nul_terminated=True, bom=bom)

    compiled_header = b''.join([
        tlv.build_record(0x802C, tlv.encode_i32(4)).to_bytes(),
        tlv.build_record(0x802B, b'\x06\x89\x00\x08\xAA\xBB').to_bytes(),
        tlv.build_record(0x802D, b'\x00\x01\x02\x03\x04\x05\x06\x07').to_bytes(),
    ])

    header_parts = [
        tlv.build_record(0x32).to_bytes(),
        tlv.build_record(0x3C, tlv.encode_i32(win_version)).to_bytes(),
        tlv.build_record(61, tlv.encode_i32(screen[0])).to_bytes(),
        tlv.build_record(62, tlv.encode_i32(screen[1])).to_bytes(),
    ]
    if include_padded_0x13:
        # Observed in real .win files: count=0 record with 0x13 rid and 26 padding bytes before title.
        header_parts.append(struct.pack('<III', 38, 0x13, 0) + bytes(range(26)))
    header_parts.append(tlv.build_record(0x13, enc(title)).to_bytes())
    if comment is not None:
        header_parts.append(tlv.build_record(0x14, enc(comment)).to_bytes())
    header_parts.extend([
        tlv.build_record(0x17, bg_color).to_bytes(),
        tlv.build_record(0x21, tlv.encode_i32(width)).to_bytes(),
        tlv.build_record(0x22, tlv.encode_i32(height)).to_bytes(),
        tlv.build_record(0xFA, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0xFB, tlv.encode_i32(1)).to_bytes(),
        tlv.build_record(0x8004, enc('CALL Init();')).to_bytes(),
        compiled_header,
        tlv.build_record(0xFB, tlv.encode_i32(0)).to_bytes(),
        tlv.build_record(0xFB, tlv.encode_i32(0)).to_bytes(),
    ])
    if while_showing_ms is not None:
        header_parts.append(tlv.build_record(0xFC, tlv.encode_i32(while_showing_ms)).to_bytes())

    if trailing_blob is None:
        # Realistic object section: marker + opaque Wizard + ActiveX CLSID + ArchestrA + bytecode + sentinel.
        wizard_blob = struct.pack('<III', 32, 0x901, 3) + b'WIZARD\x00\xDE\xAD\xBE\xEF' + b'\x55' * 9
        activex_clsid = tlv.build_record(0x902, b'{8856F961-340A-11D0-A96B-00C04FD705A2}\x00').to_bytes()
        archestra_ig = struct.pack('<III', 44, 0x903, 2) + b'ArchestrA.Symbol.Motor_01\x00' + b'\xCA\xFE\xBA\xBE\x01\x02'
        obj_action = tlv.build_record(0x8004, enc('Show "Detail";')).to_bytes()
        obj_bytecode = b''.join([
            tlv.build_record(0x802C, tlv.encode_i32(8)).to_bytes(),
            tlv.build_record(0x802B, b'\xDE\xAD\xBE\xEF\x01\x02\x03\x04').to_bytes(),
            tlv.build_record(0x802D, b'\x99' * 12).to_bytes(),
        ])
        trailing_blob = b''.join([
            tlv.build_record(object_marker).to_bytes(),
            wizard_blob,
            activex_clsid,
            archestra_ig,
            obj_action,
            obj_bytecode,
            tlv.build_record(0x2A).to_bytes(),
            tlv.build_record(0).to_bytes(),
        ])

    return b''.join(header_parts) + trailing_blob, trailing_blob


# ------------------------------------------------------------------ ww_wdws.ndx tests


@pytest.mark.parametrize(
    'encoding, expected_bom, newline',
    [
        ('cp1252', b'', '\r\n'),
        ('cp1252', b'', '\n'),
        ('utf-8-sig', b'\xef\xbb\xbf', '\r\n'),
        ('utf-16-le', b'\xff\xfe', '\r\n'),
        ('utf-16-be', b'\xfe\xff', '\n'),
    ],
)
def test_index_file_lossless_roundtrip_and_common_compat(tmp_path, encoding, expected_bom, newline):
    entries = [(1, 'Principal'), (7, 'Producción'), (12, 'Navegación_2')]
    path = winfiles.write_index_file(tmp_path, entries, encoding=encoding, newline=newline)
    raw = path.read_bytes()
    if expected_bom:
        assert raw.startswith(expected_bom)

    read_entries, read_enc, read_nl = winfiles.read_index_file(tmp_path)
    assert read_entries == entries
    assert read_enc == encoding
    assert read_nl == newline

    # Must match common.read_window_index 100%.
    assert common.read_window_index(tmp_path) == [
        {'number': 1, 'title': 'Principal'},
        {'number': 7, 'title': 'Producción'},
        {'number': 12, 'title': 'Navegación_2'},
    ]


def test_index_file_missing_empty_and_noise_lines(tmp_path):
    assert winfiles.read_index_file(tmp_path) == ([], 'cp1252', '\r\n')

    (tmp_path / 'ww_wdws.ndx').write_bytes(
        '  2 zeta\r\nnoise line\r\n   \r\n 10 Navegación\r\n'.encode('cp1252')
    )
    entries, enc, nl = winfiles.read_index_file(tmp_path)
    assert entries == [(2, 'zeta'), (10, 'Navegación')]
    assert enc == 'cp1252' and nl == '\r\n'

    winfiles.write_index_file(tmp_path, [], encoding='utf-8-sig', newline='\r\n')
    assert (tmp_path / 'ww_wdws.ndx').read_bytes() == b'\xef\xbb\xbf'
    assert winfiles.read_index_file(tmp_path) == ([], 'utf-8-sig', '\r\n')


def test_write_index_file_atomic_and_cleans_up_on_error(tmp_path, monkeypatch):
    winfiles.write_index_file(tmp_path, [(1, 'Main')])
    original = (tmp_path / 'ww_wdws.ndx').read_bytes()

    def fail_replace(src, dst):
        raise OSError('simulated disk full')

    monkeypatch.setattr(winfiles.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='simulated disk full'):
        winfiles.write_index_file(tmp_path, [(1, 'Main'), (2, 'Second')])
    assert (tmp_path / 'ww_wdws.ndx').read_bytes() == original
    assert [p.name for p in tmp_path.iterdir()] == ['ww_wdws.ndx']


def test_next_window_number_avoids_index_and_disk_collisions(tmp_path):
    assert winfiles.next_window_number([]) == 1
    assert winfiles.next_window_number([(1, 'A'), (4, 'B')]) == 5

    # Orphaned win00005.win and uppercase WIN00006.WIN on disk must not be collided with.
    (tmp_path / 'win00005.win').write_bytes(b'x')
    (tmp_path / 'WIN00006.WIN').write_bytes(b'x')
    assert winfiles.next_window_number([(1, 'A'), (4, 'B')], app=tmp_path) == 7

    # Wrap-around fallback when 99999 is already taken.
    assert winfiles.next_window_number([(1, 'A'), (99999, 'Max')]) == 2


# ------------------------------------------------------------------ lossless .win header tests


def test_noop_and_idempotent_edit_preserve_exact_bytes_including_opaque_tail():
    full_bytes, tail_bytes = _build_rich_win(
        title='Dashboard',
        comment='Main screen',
        bg_color=b'\x10\x20\x30\x00',
        width=1200,
        height=900,
        while_showing_ms=500,
        include_padded_0x13=True,
    )
    # Empty updates -> exact byte identity.
    assert winfiles.edit_win_header_bytes(full_bytes, {}) == full_bytes

    # Idempotent updates with identical values -> exact byte identity.
    same = winfiles.edit_win_header_bytes(
        full_bytes,
        {
            'title': 'Dashboard',
            'comment': 'Main screen',
            'bg_color': '#102030',
            'width': 1200,
            'height': 900,
            'while_showing_ms': 500,
        },
    )
    assert same == full_bytes

    # Even a non-TLV huge fake 0x2C object section (as in binscripts streaming tests) stays verbatim.
    weird_tail = struct.pack('<III', 99_000_000, 0x2C, 1) + b'\xFF\x00\xDE\xAD' * 32
    weird_win, _ = _build_rich_win(title='Weird', trailing_blob=weird_tail)
    assert winfiles.edit_win_header_bytes(weird_win, {}) == weird_win
    edited_weird = winfiles.edit_win_header_bytes(weird_win, {'title': 'WeirdRenamed', 'width': 640})
    assert edited_weird.endswith(weird_tail)


def test_edit_win_header_preserves_padded_0x13_bytecode_and_object_tail(tmp_path):
    full_bytes, tail_bytes = _build_rich_win(
        title='Original',
        comment='Old comment',
        bg_color=b'\x11\x22\x33\x00',
        width=800,
        height=600,
        while_showing_ms=250,
        include_padded_0x13=True,
    )
    # Capture original header compiled bytecode records to verify untouched preservation.
    orig_header_recs, orig_tail = winfiles.split_win_header(full_bytes)
    assert orig_tail == tail_bytes
    orig_padded_0x13 = [r.raw for r in orig_header_recs if r.rid == 0x13 and r.count == 0]
    orig_bytecode = [r.raw for r in orig_header_recs if r.rid in binscripts.COMPILED]
    assert len(orig_padded_0x13) == 1
    assert len(orig_bytecode) == 3

    updated = winfiles.edit_win_header_bytes(
        full_bytes,
        {
            'title': 'Producción_01',
            'comment': 'Descripción señalización',
            'bg_color': (0xAA, 0xBB, 0xCC),
            'width': 1280,
            'height': 720,
            'while_showing_ms': 1000,
        },
    )
    new_header_recs, new_tail = winfiles.split_win_header(updated)
    assert new_tail == tail_bytes
    assert [r.raw for r in new_header_recs if r.rid == 0x13 and r.count == 0] == orig_padded_0x13
    assert [r.raw for r in new_header_recs if r.rid in binscripts.COMPILED] == orig_bytecode

    win_path = tmp_path / 'win00001.win'
    win_path.write_bytes(updated)
    meta = binscripts.read_win_metadata(win_path)
    assert meta['title'] == 'Producción_01'
    assert meta['comment'] == 'Descripción señalización'
    assert meta['bg_color'] == '#AABBCC'
    assert meta['width'] == 1280
    assert meta['height'] == 720
    assert meta['scripts']['on_show'] == 'CALL Init();'
    assert meta['scripts']['while_showing_ms'] == 1000
    assert resolution.window_info(win_path) == {'screen': [1920, 1080], 'size': [1280, 720]}


def test_insert_missing_optional_records_before_object_marker_and_sentinel(tmp_path):
    # Case 1: .win without 0x14 (comment) or 0xFC (while_showing_ms), ending in 0x2A object section.
    full_bytes, tail_bytes = _build_rich_win(
        title='NoComment',
        comment=None,
        while_showing_ms=None,
        object_marker=0x2A,
    )
    updated = winfiles.edit_win_header_bytes(
        full_bytes,
        {'comment': 'Added safely', 'while_showing_ms': 750},
    )
    assert updated.endswith(tail_bytes)
    p1 = tmp_path / 'win00001.win'
    p1.write_bytes(updated)
    meta = binscripts.read_win_metadata(p1)
    assert meta['title'] == 'NoComment'
    assert meta['comment'] == 'Added safely'
    assert meta['scripts']['while_showing_ms'] == 750
    assert meta['scripts']['on_show'] == 'CALL Init();'

    # Case 2: Header-only .win ending in (rid=0, count=0) sentinel.
    sentinel = tlv.build_record(0).to_bytes()
    hdr_only, _ = _build_rich_win(title='HeaderOnly', comment=None, while_showing_ms=None, trailing_blob=sentinel)
    updated_hdr = winfiles.edit_win_header_bytes(hdr_only, {'comment': 'Before sentinel'})
    assert updated_hdr.endswith(sentinel)
    p2 = tmp_path / 'win00002.win'
    p2.write_bytes(updated_hdr)
    assert binscripts.read_win_metadata(p2)['comment'] == 'Before sentinel'


@pytest.mark.parametrize(
    'encoding, bom, new_title, new_comment',
    [
        ('cp1252', False, 'Señales_2012', 'Presión y temperatura (°C)'),
        ('utf-16-le', False, 'Válvula_2017', 'Control automático €100'),
        ('utf-16-le', True, 'Bom_Válvula', 'Pantalla moderna € 日本'),
        ('utf-16-be', True, 'BigEndian_Win', 'Comentario UTF-16BE'),
    ],
)
def test_header_encoding_preserved_across_2012_and_2017(tmp_path, encoding, bom, new_title, new_comment):
    # Omit comment initially to verify inserted optional text inherits header encoding & BOM!
    full_bytes, tail_bytes = _build_rich_win(
        title='InitialWin',
        comment=None,
        encoding=encoding,
        bom=bom,
    )
    updated = winfiles.edit_win_header_bytes(
        full_bytes,
        {'title': new_title, 'comment': new_comment},
    )
    assert updated.endswith(tail_bytes)

    header_recs, _ = winfiles.split_win_header(updated)
    title_rec = tlv.find_record(header_recs, winfiles.RID_TITLE)
    comment_rec = tlv.find_record(header_recs, winfiles.RID_COMMENT)
    assert title_rec is not None and comment_rec is not None
    expected_title_bytes = tlv.encode_tlv_text(new_title, encoding=encoding, nul_terminated=True, bom=bom)
    expected_comment_bytes = tlv.encode_tlv_text(new_comment, encoding=encoding, nul_terminated=True, bom=bom)
    assert title_rec.payload == expected_title_bytes
    assert comment_rec.payload == expected_comment_bytes

    path = tmp_path / 'win00001.win'
    path.write_bytes(updated)
    meta = binscripts.read_win_metadata(path)
    assert meta['title'] == new_title
    assert meta['comment'] == new_comment


def test_colorref_formats():
    # Win32 COLORREF: 0x00BBGGRR -> bytes [RR, GG, BB, 00]
    assert winfiles.parse_colorref('#102030') == (0x00302010, '#102030')
    assert winfiles.parse_colorref('#abcdef') == (0x00EFCDAB, '#ABCDEF')
    assert winfiles.parse_colorref((0x10, 0x20, 0x30)) == (0x00302010, '#102030')
    assert winfiles.parse_colorref([0, 255, 128]) == (0x0080FF00, '#00FF80')
    assert winfiles.parse_colorref(0x00302010) == (0x00302010, '#102030')
    assert winfiles.parse_colorref(0) == (0, '#000000')
    assert winfiles.parse_colorref(0xFFFFFF) == (0xFFFFFF, '#FFFFFF')


# ------------------------------------------------------------------ cache invalidation tests


def test_invalidate_window_caches_keep_or_delete_win(tmp_path):
    for name in (
        'win00001.win', 'win00001.wvw', 'win00001.bmp', 'win00001.wbk', 'win00001.hed',
        'win00002.win', 'win00002.wvw', 'windowcache.inf',
    ):
        (tmp_path / name).write_bytes(b'data')

    removed = winfiles.invalidate_window_caches(tmp_path, 1, delete_win=False)
    assert {n.casefold() for n in removed} == {
        'win00001.wvw', 'win00001.bmp', 'win00001.wbk', 'win00001.hed', 'windowcache.inf',
    }
    assert (tmp_path / 'win00001.win').is_file()
    assert (tmp_path / 'win00002.win').is_file()
    assert (tmp_path / 'win00002.wvw').is_file()

    # Recreate caches and call with delete_win=True.
    (tmp_path / 'win00001.wvw').write_bytes(b'cache')
    (tmp_path / 'windowcache.inf').write_bytes(b'inf')
    removed_del = winfiles.invalidate_window_caches(tmp_path, 1, delete_win=True)
    assert {n.casefold() for n in removed_del} == {'win00001.win', 'win00001.wvw', 'windowcache.inf'}
    assert not (tmp_path / 'win00001.win').exists()
    assert (tmp_path / 'win00002.win').is_file()


# ------------------------------------------------------------------ high-level offline mutations


@pytest.mark.parametrize('release', ['10.5', '10.6', '17.3'])
def test_high_level_mutations_across_releases(make_intouch_project, no_windowmaker, release):
    app = make_intouch_project(release=release)
    # Seed stale derived caches and windowcache.inf to confirm cleanup.
    for stale in ('win00001.wvw', 'win00001.bmp', 'win00001.wbk', 'win00001.hed', 'windowcache.inf'):
        (app / stale).write_bytes(b'stale')

    # 1. update_window_properties
    upd = winfiles.update_window_properties(
        app,
        'main',  # case-insensitive lookup
        {
            'comment': 'Pantalla Principal (Actualizada)',
            'bg_color': '#1A2B3C',
            'width': 1100,
            'height': 700,
            'while_showing_ms': 250,
        },
    )
    assert upd['action'] == 'update_properties'
    assert upd['window'] == 'Main'
    assert upd['changed'] is True
    assert not (app / 'win00001.wvw').exists()
    assert not (app / 'win00001.bmp').exists()
    assert not (app / 'windowcache.inf').exists()

    meta1 = binscripts.read_win_metadata(app / 'win00001.win')
    assert meta1['comment'] == 'Pantalla Principal (Actualizada)'
    assert meta1['bg_color'] == '#1A2B3C'
    assert meta1['width'] == 1100 and meta1['height'] == 700
    assert meta1['scripts']['while_showing_ms'] == 250
    assert meta1['scripts']['on_show'] == 'MainLoaded = 1;'

    # 2. duplicate_window (with orphan win00003.win on disk to verify collision avoidance)
    (app / 'win00003.win').write_bytes(b'orphan')
    (app / 'windowcache.inf').write_bytes(b'stale')
    dup = winfiles.duplicate_window(
        app,
        'Main',
        'Producción_Copia',
        properties={'comment': 'Copia de prueba', 'bg_color': (0x10, 0x40, 0x80)},
    )
    assert dup['number'] == 4
    assert dup['file'] == 'win00004.win'
    assert not (app / 'windowcache.inf').exists()
    meta4 = binscripts.read_win_metadata(app / 'win00004.win')
    assert meta4['title'] == 'Producción_Copia'
    assert meta4['comment'] == 'Copia de prueba'
    assert meta4['bg_color'] == '#104080'
    assert meta4['width'] == 1100 and meta4['height'] == 700
    assert meta4['scripts']['on_show'] == 'MainLoaded = 1;'

    # 3. rename_window (including case-only rename and full rename)
    ren_case = winfiles.rename_window(app, 'Detail', 'DETAIL')
    assert ren_case['window'] == 'Detail' and ren_case['new_name'] == 'DETAIL'
    assert binscripts.read_win_metadata(app / 'win00002.win')['title'] == 'DETAIL'

    (app / 'win00002.wvw').write_bytes(b'stale')
    ren = winfiles.rename_window(app, 'detail', 'Detalle_Nuevo')
    assert ren['new_name'] == 'Detalle_Nuevo'
    assert not (app / 'win00002.wvw').exists()
    assert binscripts.read_win_metadata(app / 'win00002.win')['title'] == 'Detalle_Nuevo'

    # 4. delete_window
    (app / 'win00002.bmp').write_bytes(b'stale')
    (app / 'windowcache.inf').write_bytes(b'stale')
    deleted = winfiles.delete_window(app, 'Detalle_Nuevo')
    assert deleted['number'] == 2
    assert not (app / 'win00002.win').exists()
    assert not (app / 'win00002.bmp').exists()
    assert not (app / 'windowcache.inf').exists()

    assert common.read_window_index(app) == [
        {'number': 1, 'title': 'Main'},
        {'number': 4, 'title': 'Producción_Copia'},
    ]


def test_apply_offline_window_ops_chained_batch_and_aliases(tmp_path, no_windowmaker):
    win1_bytes, win1_tail = _build_rich_win(title='Home', comment='Initial', width=1024, height=768)
    win2_bytes, _ = _build_rich_win(title='TempPopup', comment='Throwaway', width=400, height=300)
    (tmp_path / 'win00001.win').write_bytes(win1_bytes)
    (tmp_path / 'win00002.win').write_bytes(win2_bytes)
    (tmp_path / 'win00001.wvw').write_bytes(b'stale1')
    (tmp_path / 'win00002.bmp').write_bytes(b'stale2')
    (tmp_path / 'windowcache.inf').write_bytes(b'stale_cache')
    winfiles.write_index_file(tmp_path, [(1, 'Home'), (2, 'TempPopup')], encoding='cp1252', newline='\r\n')

    result = winfiles.apply_offline_window_ops(
        tmp_path,
        [
            # Canonical action + alias source/title (matching Wave 3 contract #26)
            {'action': 'duplicate', 'source': 'Home', 'title': 'Home_V2', 'properties': {'bg_color': '#203040'}},
            # 'op' alias + 'title' alias on the just-duplicated window
            {'op': 'update_properties', 'title': 'Home_V2', 'properties': {'comment': 'Updated V2', 'width': 1280}},
            # Rename original Home
            {'action': 'rename', 'window': 'Home', 'new_name': 'Home_Legacy'},
            # Delete TempPopup
            {'action': 'delete', 'window': 'TempPopup'},
        ],
    )

    assert len(result['applied']) == 4
    assert result['index'] == {'Home_Legacy': 1, 'Home_V2': 3}
    assert {c.casefold() for c in result['removed_caches']} >= {'win00001.wvw', 'win00002.bmp', 'windowcache.inf'}
    assert not (tmp_path / 'win00002.win').exists()
    # Duplicated & renamed files both keep the exact opaque object tail byte-for-byte!
    assert (tmp_path / 'win00001.win').read_bytes().endswith(win1_tail)
    assert (tmp_path / 'win00003.win').read_bytes().endswith(win1_tail)

    meta3 = binscripts.read_win_metadata(tmp_path / 'win00003.win')
    assert meta3['title'] == 'Home_V2'
    assert meta3['comment'] == 'Updated V2'
    assert meta3['bg_color'] == '#203040'
    assert meta3['width'] == 1280 and meta3['height'] == 768
    assert common.window_titles(tmp_path) == ['Home_Legacy', 'Home_V2']


def test_apply_offline_window_ops_prevalidates_atomically_on_later_error(make_intouch_project, no_windowmaker):
    app = make_intouch_project(release='10.5')
    before_ndx = (app / 'ww_wdws.ndx').read_bytes()
    before_win1 = (app / 'win00001.win').read_bytes()
    before_win2 = (app / 'win00002.win').read_bytes()

    # Step 1 is valid, Step 2 fails (non-CP1252 character) -> NOTHING on disk may be modified!
    with pytest.raises(ValueError, match='cp1252'):
        winfiles.apply_offline_window_ops(
            app,
            [
                {'action': 'rename', 'window': 'Main', 'new_name': 'MainRenamed'},
                {'action': 'update_properties', 'window': 'MainRenamed', 'properties': {'comment': 'Bad \u2265'}},
            ],
        )

    assert (app / 'ww_wdws.ndx').read_bytes() == before_ndx
    assert (app / 'win00001.win').read_bytes() == before_win1
    assert (app / 'win00002.win').read_bytes() == before_win2


# ------------------------------------------------------------------ error cases


def test_error_missing_window_and_duplicate_titles(make_intouch_project, no_windowmaker):
    app = make_intouch_project(release='10.5')

    with pytest.raises(ValueError, match='Window not found'):
        winfiles.delete_window(app, 'NoSuchWindow')
    with pytest.raises(ValueError, match='Window not found'):
        winfiles.rename_window(app, 'NoSuchWindow', 'NewName')
    with pytest.raises(ValueError, match='Window not found'):
        winfiles.duplicate_window(app, 'NoSuchWindow', 'CopyName')
    with pytest.raises(ValueError, match='Window not found'):
        winfiles.update_window_properties(app, 'NoSuchWindow', {'width': 800})

    # Duplicate target title (case-insensitive)
    with pytest.raises(ValueError, match='already exists'):
        winfiles.rename_window(app, 'Main', 'detail')
    with pytest.raises(ValueError, match='already exists'):
        winfiles.duplicate_window(app, 'Main', 'DETAIL')


@pytest.mark.parametrize(
    'bad_color',
    ['red', '#123', '#GGGGGG', '102030', (256, 0, 0), (-1, 0, 0), (1, 2), (True, 0, 0), -1, 0x1000000, True, None],
)
def test_error_invalid_bg_color(bad_color):
    win_bytes, _ = _build_rich_win()
    with pytest.raises(ValueError, match='bg_color'):
        winfiles.edit_win_header_bytes(win_bytes, {'bg_color': bad_color})


@pytest.mark.parametrize(
    'prop, bad_value',
    [
        ('width', 0),
        ('width', -100),
        ('width', 10_001),
        ('width', True),
        ('width', '800'),
        ('height', 0),
        ('height', 20_000),
        ('height', False),
        ('while_showing_ms', -1),
        ('while_showing_ms', 3_600_001),
        ('while_showing_ms', True),
        ('comment', 'Bad\nNewline'),
        ('comment', 'A' * 256),
        ('comment', 123),
    ],
)
def test_error_invalid_dimensions_and_properties(prop, bad_value):
    win_bytes, _ = _build_rich_win()
    with pytest.raises(ValueError):
        winfiles.edit_win_header_bytes(win_bytes, {prop: bad_value})


@pytest.mark.parametrize(
    'bad_name',
    ['', '   ', ' Leading', 'Trailing ', 'A' * 33, 'Line\nBreak', 'Null\x00Byte', 'Del\x7fChar', 42],
)
def test_error_invalid_window_names(make_intouch_project, bad_name):
    app = make_intouch_project(release='10.5')
    with pytest.raises(ValueError, match='Window name'):
        winfiles.validate_window_name(bad_name)
    with pytest.raises(ValueError, match='Window name'):
        winfiles.rename_window(app, 'Main', bad_name)


def test_error_non_cp1252_chars_rejected_when_cp1252(make_intouch_project, no_windowmaker):
    app = make_intouch_project(release='10.5')

    with pytest.raises(ValueError, match='cp1252'):
        winfiles.rename_window(app, 'Main', 'Main \u2265 1')

    with pytest.raises(ValueError, match='cp1252'):
        winfiles.update_window_properties(app, 'Main', {'comment': 'Temp \u2264 50'})

    # Even if ww_wdws.ndx is UTF-16LE, a CP1252 .win file must reject non-CP1252 title cleanly!
    entries, _, nl = winfiles.read_index_file(app)
    winfiles.write_index_file(app, entries, encoding='utf-16-le', newline=nl)
    with pytest.raises(ValueError, match='cp1252'):
        winfiles.rename_window(app, 'Main', '画面1')
    # Index must remain untouched on error.
    assert [t for _, t in winfiles.read_index_file(app)[0]] == ['Main', 'Detail']


def test_error_malformed_win_and_invalid_batch_specs(tmp_path):
    for bad in (b'', b'short', b'not a valid tlv header at all!!'):
        with pytest.raises(ValueError):
            winfiles.edit_win_header_bytes(bad, {})

    win_bytes, _ = _build_rich_win(title='Only')
    (tmp_path / 'win00001.win').write_bytes(win_bytes)
    winfiles.write_index_file(tmp_path, [(1, 'Only')])

    with pytest.raises(ValueError, match='rename_window'):
        winfiles.update_window_properties(tmp_path, 'Only', {'title': 'Nope'})
    with pytest.raises(ValueError, match='at least one property'):
        winfiles.update_window_properties(tmp_path, 'Only', {})
    with pytest.raises(ValueError, match='Unsupported'):
        winfiles.update_window_properties(tmp_path, 'Only', {'bogus_prop': 1})
    with pytest.raises(ValueError, match='non-empty list'):
        winfiles.apply_offline_window_ops(tmp_path, [])
    with pytest.raises(ValueError, match='Invalid offline window action'):
        winfiles.apply_offline_window_ops(tmp_path, [{'action': 'create', 'window': 'Only'}])
    with pytest.raises(ValueError, match='Conflicting keys'):
        winfiles.apply_offline_window_ops(tmp_path, [{'action': 'delete', 'op': 'delete', 'window': 'Only'}])


def test_window_type_read_edit_idempotency_and_validation(tmp_path):
    from windowsmaker_mcp import windows

    full_bytes, tail_bytes = _build_rich_win(title='Alarms', width=1920, height=880)
    # Seed initial 0x1E = 42 (Popup) before the object tail.
    header_recs, _ = winfiles.split_win_header(full_bytes)
    seeded = tlv.serialize([*header_recs, tlv.build_record(winfiles.RID_WINDOW_TYPE, tlv.encode_i32(42))]) + tail_bytes

    assert winfiles.read_win_header_bytes(seeded)['window_type'] == 'Popup'
    # Idempotent update preserves exact byte identity.
    assert winfiles.edit_win_header_bytes(seeded, {'window_type': 'Popup'}) == seeded

    # Switch Popup -> Replace (41) and verify opaque tail is preserved verbatim.
    replaced = winfiles.edit_win_header_bytes(seeded, {'window_type': 'Replace'})
    assert replaced.endswith(tail_bytes)
    assert winfiles.read_win_header_bytes(replaced)['window_type'] == 'Replace'
    recs, _ = winfiles.split_win_header(replaced)
    wt_rec = tlv.find_record(recs, winfiles.RID_WINDOW_TYPE)
    assert wt_rec is not None and tlv.decode_i32(wt_rec.payload) == 41

    # Switch Replace -> Overlay (40) via high-level update_window_properties and verify via binscripts + verify_offline.
    win_path = tmp_path / 'win00001.win'
    win_path.write_bytes(replaced)
    winfiles.write_index_file(tmp_path, [(1, 'Alarms')])

    plan = windows.plan_changes(['Alarms'], [{'action': 'update_properties', 'window': 'Alarms', 'properties': {'window_type': 'Overlay'}}])
    assert plan['execution_mode'] == 'offline'
    winfiles.apply_offline_window_ops(tmp_path, plan['changes'])

    meta = binscripts.read_win_metadata(win_path)
    assert meta['window_type'] == 'Overlay'
    assert binscripts.window_header(win_path)['window_type'] == 'Overlay'
    ver = windows.verify_offline({'Alarms': 1}, {'Alarms': 1}, {'Alarms': meta}, plan)
    assert ver['verified'] is True, ver

    # Invalid values must be rejected in both winfiles and windows validators.
    for bad in ('popup', 'REPLACE', 'Modal', '', 41, None, True):
        with pytest.raises(ValueError, match='window_type'):
            winfiles.edit_win_header_bytes(seeded, {'window_type': bad})
        with pytest.raises(ValueError, match='window_type'):
            windows.validate_window_properties({'window_type': bad})


def test_edit_win_header_preserves_v17_0xff_while_showing_ms():
    """InTouch 17.3 stores while_showing_ms in rid 0x00FF; reading & updating preserves 0x00FF."""
    recs = [
        tlv.build_record(0x0032),
        tlv.build_record(0x003C, tlv.encode_i32(2160)),
        tlv.build_record(0x0013, b'Win17\x00'),
        tlv.build_record(0x0034),
        tlv.build_record(0x00FA, tlv.encode_i32(1)),
        tlv.build_record(0x00FB, tlv.encode_i32(0)),
        tlv.build_record(0x00FB, tlv.encode_i32(1)),
        tlv.build_record(0x00FF, tlv.encode_i32(200)),
        tlv.build_record(0x00FB, tlv.encode_i32(0)),
    ]
    tail = tlv.serialize([tlv.build_record(0x0033), tlv.build_record(0x0000)])
    raw = tlv.serialize(recs) + tail

    assert winfiles.read_win_header_bytes(raw)['while_showing_ms'] == 200
    updated = winfiles.edit_win_header_bytes(raw, {'while_showing_ms': 500})
    assert winfiles.read_win_header_bytes(updated)['while_showing_ms'] == 500
    hdr_after, _ = winfiles.split_win_header(updated)
    assert tlv.find_record(hdr_after, 0x00FC) is None
    ff_rec = tlv.find_record(hdr_after, 0x00FF)
    assert ff_rec is not None and tlv.decode_i32(ff_rec.payload) == 500
