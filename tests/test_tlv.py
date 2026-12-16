"""Tests for the unified lossless binary TLV engine (src/windowsmaker_mcp/tlv.py)."""
from __future__ import annotations

import io
import struct

import pytest

from windowsmaker_mcp import tlv


def _raw_leaf(rid: int, payload: bytes, trailing: bytes = b'') -> bytes:
    total = 20 + len(payload) + len(trailing)
    return struct.pack('<IIIII', total, rid, 1, len(payload), rid) + payload + trailing


def test_roundtrip_count_zero_one_multi_nested_and_opaque():
    # count == 0 (standard 12-byte marker)
    r_zero = tlv.build_record(0x32).to_bytes()
    # count == 0 with extra padding bytes (as observed in .win headers)
    r_zero_padded = struct.pack('<III', 38, 0x13, 0) + bytes(range(26))
    # count == 1 standard leaf + leaf with trailing padding
    r_one = tlv.build_record(0x21, tlv.encode_i32(1024)).to_bytes()
    r_one_padded = _raw_leaf(0x14, b'Comment\x00', trailing=b'\xAA\xBB\xCC')
    # count > 1 multi-item leaf record
    r_multi = tlv.build_record(
        0x200,
        items=[
            tlv.TlvItem(0x201, b'First\x00'),
            tlv.TlvItem(0x202, tlv.encode_i32(42)),
            tlv.TlvItem(0x203, b'\x01\x02\x03'),
        ],
    ).to_bytes()
    # nested container (count == 1 child and count == 2 children)
    child_a = tlv.build_record(0x301, tlv.encode_i32(7))
    child_b = tlv.build_record(0x302, tlv.encode_tlv_text('Nested'))
    r_nested_one = tlv.build_record(0x300, children=[child_a]).to_bytes()
    r_nested_two = tlv.build_record(0x310, children=[child_a, child_b]).to_bytes()
    # unknown/opaque container (count == 3, arbitrary vendor payload)
    opaque_body = b'\xDE\xAD\xBE\xEF' * 5
    r_opaque = struct.pack('<III', 12 + len(opaque_body), 0x777, 3) + opaque_body
    # sentinel
    r_end = tlv.build_record(0).to_bytes()

    blob = b''.join([
        r_zero, r_zero_padded, r_one, r_one_padded,
        r_multi, r_nested_one, r_nested_two, r_opaque, r_end,
    ])
    parsed = tlv.parse(blob)
    assert len(parsed) == 9
    assert tlv.serialize(parsed) == blob

    assert parsed[0].count == 0 and parsed[0].payload == b''
    assert parsed[1].count == 0 and parsed[1].total_size == 38
    assert tlv.decode_i32(parsed[2].payload) == 1024
    assert tlv.decode_tlv_text(parsed[3].payload) == 'Comment'
    assert len(parsed[4].items) == 3
    assert parsed[4].payloads == (b'First\x00', tlv.encode_i32(42), b'\x01\x02\x03')
    assert len(parsed[5].children) == 1 and tlv.decode_i32(parsed[5].children[0].payload) == 7
    assert len(parsed[6].children) == 2 and tlv.decode_tlv_text(parsed[6].children[1].payload) == 'Nested'
    assert parsed[7].opaque is True and parsed[7].raw == r_opaque
    assert parsed[8].rid == 0 and parsed[8].count == 0


def test_parse_empty_bytes():
    assert tlv.parse(b'') == []
    assert tlv.serialize([]) == b''


def test_streaming_stop_rids_avoids_reading_tail(tmp_path):
    header = b''.join([
        tlv.build_record(0x32).to_bytes(),
        tlv.build_record(0x13, tlv.encode_tlv_text('Main')).to_bytes(),
        tlv.build_record(0x21, tlv.encode_i32(800)).to_bytes(),
    ])
    # Object section starts at 0x2C with a huge fake total_size and garbage tail.
    fake_object_section = struct.pack('<III', 100_000_000, 0x2C, 1) + b'\xFF' * 2048
    path = tmp_path / 'big.win'
    path.write_bytes(header + fake_object_section)

    recs = list(tlv.iter_records_from_file(path, stop_rids=(0x2A, 0x2C)))
    assert [r.rid for r in recs] == [0x32, 0x13, 0x21]
    assert tlv.decode_tlv_text(recs[1].payload) == 'Main'

    # Verify stream pointer stopped right after the 12-byte 0x2C header.
    stream = io.BytesIO(header + fake_object_section)
    streamed = list(tlv.iter_records_from_stream(stream, stop_rids=(0x2A, 0x2C)))
    assert len(streamed) == 3
    assert stream.tell() == len(header) + 12


def test_streaming_max_bytes_stops_cleanly(tmp_path):
    r1 = tlv.build_record(0x10, tlv.encode_i32(1)).to_bytes()
    r2 = tlv.build_record(0x11, tlv.encode_i32(2)).to_bytes()
    r3 = tlv.build_record(0x12, tlv.encode_i32(3)).to_bytes()
    path = tmp_path / 'sample.bin'
    path.write_bytes(r1 + r2 + r3)

    recs = list(tlv.iter_records_from_file(path, max_bytes=len(r1) + len(r2)))
    assert [r.rid for r in recs] == [0x10, 0x11]


@pytest.mark.parametrize('bad_data', [
    b'\x01\x02\x03',                                         # truncated header (< 12 bytes)
    struct.pack('<III', 8, 0x10, 0),                         # total < 12
    struct.pack('<III', 500, 0x10, 0),                       # total exceeds buffer length
    struct.pack('<III', 16, 0x10, 1) + b'\x00' * 4,          # strict: count=1, total < 20
    struct.pack('<IIIII', 24, 0x10, 1, 4, 0x99) + b'abcd',   # strict: inner != rid
    struct.pack('<IIIII', 24, 0x10, 1, 100, 0x10) + b'abcd', # strict: 20 + len > total
])
def test_malformed_records_raise_in_strict_mode(bad_data, tmp_path):
    with pytest.raises(ValueError):
        list(tlv.iter_records(bad_data, strict=True))
    path = tmp_path / 'bad.bin'
    path.write_bytes(bad_data)
    with pytest.raises(ValueError):
        list(tlv.iter_records_from_file(path, strict=True))


def test_decode_tlv_text_cp1252_and_utf16_variants():
    assert tlv.decode_tlv_text(b'') == ''
    assert tlv.decode_tlv_text(b'\x00') == ''
    assert tlv.decode_tlv_text(b'\x00\x00') == ''

    # CP1252 (including accented characters, 1-char, padded, and trailing junk after NUL)
    assert tlv.decode_tlv_text('CaféSignal \xe1\xe9\xed\xf3\xfa'.encode('cp1252') + b'\x00') == 'CaféSignal \xe1\xe9\xed\xf3\xfa'
    assert tlv.decode_tlv_text(b'A\x00') == 'A'
    assert tlv.decode_tlv_text(b'Hi\x00\x00') == 'Hi'
    assert tlv.decode_tlv_text(b'A\x00XY') == 'A'

    # UTF-16LE with BOM
    utf16_bom = b'\xff\xfe' + 'CaféValve \u20ac \u65e5\u672c'.encode('utf-16-le') + b'\x00\x00'
    assert tlv.decode_tlv_text(utf16_bom) == 'CaféValve \u20ac \u65e5\u672c'

    # UTF-16BE with BOM
    utf16_be = b'\xfe\xff' + 'Tank_01'.encode('utf-16-be') + b'\x00\x00'
    assert tlv.decode_tlv_text(utf16_be) == 'Tank_01'

    # UTF-8 with BOM
    utf8_bom = b'\xef\xbb\xbf' + 'CaféPressure'.encode('utf-8') + b'\x00'
    assert tlv.decode_tlv_text(utf8_bom) == 'CaféPressure'

    # BOM-less UTF-16LE (must NOT truncate to 1 character!)
    assert tlv.decode_tlv_text('CALL Init();'.encode('utf-16-le') + b'\x00\x00') == 'CALL Init();'
    assert tlv.decode_tlv_text('OK'.encode('utf-16-le')) == 'OK'
    assert tlv.decode_tlv_text('CaféSignal_1'.encode('utf-16-le') + b'\x00\x00') == 'CaféSignal_1'
    assert tlv.decode_tlv_text('\u20ac100'.encode('utf-16-le') + b'\x00\x00') == '\u20ac100'

    # encode_tlv_text round-trips
    for enc, bom in [('cp1252', False), ('utf-16-le', False), ('utf-16-le', True), ('utf-16-be', True), ('utf-8-sig', False)]:
        encoded = tlv.encode_tlv_text('Pump_01', encoding=enc, bom=bom)
        assert tlv.decode_tlv_text(encoded) == 'Pump_01'


def test_typed_numeric_helpers():
    assert tlv.decode_u16(tlv.encode_u16(65535)) == 65535
    assert tlv.decode_i16(tlv.encode_i16(-1234)) == -1234
    assert tlv.decode_u32(tlv.encode_u32(0xDEADBEEF)) == 0xDEADBEEF
    assert tlv.decode_i32(tlv.encode_i32(-987654)) == -987654
    assert tlv.decode_u16(b'\x01') is None
    assert tlv.decode_i16(b'') is None
    assert tlv.decode_u32(b'\x01\x02\x03') is None
    assert tlv.decode_i32(b'\x01\x02') is None


def test_update_record_preserves_every_other_record_byte_for_byte():
    r0 = struct.pack('<III', 20, 0x32, 0) + b'\x11\x22\x33\x44\x55\x66\x77\x88'
    r1 = tlv.build_record(0x13, tlv.encode_tlv_text('OldTitle')).to_bytes()
    r2 = _raw_leaf(0x21, tlv.encode_i32(800), trailing=b'\xFE\xED')
    r3 = tlv.build_record(0x13, tlv.encode_tlv_text('SecondTitle')).to_bytes()
    opaque = struct.pack('<III', 24, 0x999, 2) + b'\xAA\xBB\xCC\xDD\xEE\xFF\x00\x11\x22\x33\x44\x55'
    r_end = tlv.build_record(0).to_bytes()
    original = b''.join([r0, r1, r2, r3, opaque, r_end])

    mutated = tlv.update_bytes(original, 0x13, tlv.encode_tlv_text('NewLongerTitle'), occurrence=0)
    recs = tlv.parse(mutated)
    assert recs[0].raw == r0
    assert tlv.decode_tlv_text(recs[1].payload) == 'NewLongerTitle'
    assert recs[2].raw == r2
    assert recs[3].raw == r3
    assert recs[4].raw == opaque
    assert recs[5].raw == r_end

    # Update second occurrence only
    mutated2 = tlv.update_bytes(original, 0x13, tlv.encode_tlv_text('SecondUpdated'), occurrence=1)
    recs2 = tlv.parse(mutated2)
    assert recs2[1].raw == r1
    assert tlv.decode_tlv_text(recs2[3].payload) == 'SecondUpdated'

    assert tlv.find_record(recs2, 0x13, occurrence=1) == recs2[3]
    assert len(tlv.find_all(recs2, 0x13)) == 2
    assert tlv.find_record(recs2, 0xFFF) is None

    with pytest.raises(ValueError, match='not found'):
        tlv.update_bytes(original, 0xFFF, b'x')


class _NonSeekableReader:
    """Minimal BinaryIO-like wrapper without fileno() or seek()."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


def _synthetic_dib(pixel_bytes: int = 32) -> bytes:
    """Build a synthetic Windows BITMAPINFOHEADER (40B) + pixel payload."""
    # biSize=40, biWidth=4, biHeight=2, biPlanes=1, biBitCount=32, biCompression=0, biSizeImage=pixel_bytes
    header = struct.pack('<IiiHHIIiiII', 40, 4, 2, 1, 32, 0, pixel_bytes, 0, 0, 0, 0)
    return header + bytes(i % 256 for i in range(pixel_bytes))


def test_inline_dib_and_got_blobs_roundtrip_mem_file_and_nonseekable(tmp_path):
    assert tlv.INLINE_DIB_RID == 0x00D0
    assert tlv.INLINE_GOT_RID == 0x00E2
    assert tlv.INLINE_GOT_MAGIC == 0xABCD1235

    dib = _synthetic_dib(48)
    got_payload_ocx = b'SYNTHETIC_OCX_STREAM\x00\x01\x02\x03' * 4
    got_payload_empty = b''
    got_blob_ocx = tlv.encode_inline_got(got_payload_ocx)
    got_blob_empty = tlv.encode_inline_got(got_payload_empty)

    recs_in = [
        tlv.build_record(0x32),
        tlv.build_record(0x13, tlv.encode_tlv_text('WinWithBlobs')),
        tlv.build_record(0x2A),
        tlv.build_record(0x2D, tlv.encode_u32(2)),  # Bitmap object
        tlv.build_record(tlv.INLINE_DIB_RID, tlv.encode_u32(len(dib)), trailing_raw=dib),
        tlv.build_record(0x2F),
        tlv.build_record(0x2A),
        tlv.build_record(0x2D, tlv.encode_u32(21)),  # ActiveX object
        tlv.build_record(tlv.INLINE_GOT_RID, tlv.encode_tlv_text('ocxgot'), trailing_raw=got_blob_ocx),
        tlv.build_record(0x2F),
        tlv.build_record(0x2A),
        tlv.build_record(0x2D, tlv.encode_u32(18)),  # WinControl with 0-byte GOT payload
        tlv.build_record(tlv.INLINE_GOT_RID, tlv.encode_tlv_text('wc'), trailing_raw=got_blob_empty),
        tlv.build_record(0x2F),
        tlv.build_record(0x33),
        tlv.build_record(0x00),
    ]
    blob = tlv.serialize(recs_in)

    # In-memory parse + lossless round-trip
    parsed = tlv.parse(blob)
    assert len(parsed) == len(recs_in)
    assert tlv.serialize(parsed) == blob

    # Verify offsets & total_size invariants
    expected_offset = 0
    for rec in parsed:
        assert rec.offset == expected_offset
        expected_offset += rec.total_size
    assert expected_offset == len(blob)

    # Verify DIB & GOT trailing_raw decoded accurately
    dib_rec = tlv.find_record(parsed, tlv.INLINE_DIB_RID)
    assert dib_rec is not None
    assert dib_rec.trailing_raw == dib
    assert dib_rec.total_size == len(dib_rec.raw) + len(dib)

    got_recs = tlv.find_all(parsed, tlv.INLINE_GOT_RID)
    assert len(got_recs) == 2
    assert got_recs[0].trailing_raw == got_blob_ocx
    assert tlv.decode_inline_got(got_recs[0].trailing_raw) == got_payload_ocx
    assert got_recs[1].trailing_raw == got_blob_empty
    assert tlv.decode_inline_got(got_recs[1].trailing_raw) == b''

    # Streaming from file and non-seekable stream must match in-memory parse identically
    path = tmp_path / 'synthetic.win'
    path.write_bytes(blob)
    streamed_file = list(tlv.iter_records_from_file(path, stop_at_sentinel=False))
    streamed_ns = list(tlv.iter_records_from_stream(_NonSeekableReader(blob), stop_at_sentinel=False))
    assert streamed_file == parsed
    assert streamed_ns == parsed

    # Mutating header title preserves DIB and GOT records byte-for-byte
    mutated = tlv.update_bytes(blob, 0x13, tlv.encode_tlv_text('RenamedWin'))
    reparsed = tlv.parse(mutated)
    assert tlv.decode_tlv_text(tlv.find_record(reparsed, 0x13).payload) == 'RenamedWin'
    assert tlv.find_record(reparsed, tlv.INLINE_DIB_RID).to_bytes() == dib_rec.to_bytes()
    assert [r.to_bytes() for r in tlv.find_all(reparsed, tlv.INLINE_GOT_RID)] == [
        r.to_bytes() for r in got_recs
    ]


def test_inline_blob_guards_and_edge_cases(tmp_path):
    # 1. 0x00D0 with dib_len == 0 consumes no trailing bytes
    r_zero_dib = b''.join([
        tlv.build_record(tlv.INLINE_DIB_RID, tlv.encode_u32(0)).to_bytes(),
        tlv.build_record(0x2F).to_bytes(),
    ])
    recs_zero = tlv.parse(r_zero_dib)
    assert len(recs_zero) == 2
    assert recs_zero[0].trailing_raw == b''
    assert recs_zero[1].rid == 0x2F
    assert tlv.serialize(recs_zero) == r_zero_dib

    # 2. 0x00D0 with dib_len exceeding buffer is NOT falsely consumed (safe bounds guard)
    r_oob_dib = tlv.build_record(tlv.INLINE_DIB_RID, tlv.encode_u32(999_999)).to_bytes()
    recs_oob = tlv.parse(r_oob_dib)
    assert len(recs_oob) == 1
    assert recs_oob[0].trailing_raw == b''
    assert list(tlv.iter_records_from_stream(_NonSeekableReader(r_oob_dib))) == recs_oob

    # 3. 0x00E2 NOT followed by 0xABCD1235 resumes normal TLV parsing (both mem & stream)
    r_plain_e2 = b''.join([
        tlv.build_record(tlv.INLINE_GOT_RID, tlv.encode_tlv_text('plain')).to_bytes(),
        tlv.build_record(0x2F).to_bytes(),
        tlv.build_record(0x00).to_bytes(),
    ])
    recs_plain = tlv.parse(r_plain_e2)
    assert [r.rid for r in recs_plain] == [tlv.INLINE_GOT_RID, 0x2F, 0x00]
    assert recs_plain[0].trailing_raw == b''
    assert list(tlv.iter_records_from_stream(_NonSeekableReader(r_plain_e2), stop_at_sentinel=False)) == recs_plain

    # 4. 0x00E2 followed by 0xABCD1235 with out-of-bounds payload_size does not over-consume
    bad_got_hdr = struct.pack('<II', tlv.INLINE_GOT_MAGIC, 50_000)
    r_oob_got = tlv.build_record(tlv.INLINE_GOT_RID, tlv.encode_tlv_text('ocxgot')).to_bytes() + bad_got_hdr
    # Without enough bytes, 0xE2 yields without trailing_raw, then next iteration sees <12 bytes (returns in non-strict)
    recs_bad_got = tlv.parse(r_oob_got)
    assert len(recs_bad_got) == 1 and recs_bad_got[0].trailing_raw == b''
    assert list(tlv.iter_records_from_stream(_NonSeekableReader(r_oob_got))) == recs_bad_got

    # 5. allow_inline_blobs=False disables inline DIB/GOT consumption (causes DIB biSize=40 to fail TLV parse)
    dib = _synthetic_dib(16)
    dib_stream = (
        tlv.build_record(tlv.INLINE_DIB_RID, tlv.encode_u32(len(dib)), trailing_raw=dib).to_bytes()
        + tlv.build_record(0x2F).to_bytes()
    )
    with pytest.raises(ValueError, match='Malformed record'):
        tlv.parse(dib_stream, allow_inline_blobs=False)

    # 6. Streaming max_bytes stops cleanly when an inline DIB/GOT would exceed max_bytes
    path = tmp_path / 'dib_limit.win'
    r_head = tlv.build_record(0x32).to_bytes()
    r_dib = tlv.build_record(tlv.INLINE_DIB_RID, tlv.encode_u32(len(dib)), trailing_raw=dib).to_bytes()
    path.write_bytes(r_head + r_dib)
    limited = list(tlv.iter_records_from_file(path, max_bytes=len(r_head) + 30))
    assert [r.rid for r in limited] == [0x32]

    # 7. decode_inline_got rejects bad magic or length mismatch
    assert tlv.decode_inline_got(b'') is None
    assert tlv.decode_inline_got(struct.pack('<II', 0x12345678, 0)) is None
    assert tlv.decode_inline_got(struct.pack('<II', tlv.INLINE_GOT_MAGIC, 10) + b'short') is None


def test_public_looks_like_utf16le_and_decode_record_aliases():
    assert tlv.looks_like_utf16le is tlv._looks_like_utf16le
    assert tlv.decode_record is tlv._decode_record

    assert tlv.looks_like_utf16le('Café Menu'.encode('utf-16-le') + b'\x00\x00') is True
    assert tlv.looks_like_utf16le('Café Menu'.encode('cp1252') + b'\x00') is False
    assert tlv.looks_like_utf16le(b'A\x00') is False

    raw = tlv.build_record(0x13, b'Main\x00').raw
    rec = tlv.decode_record(raw, 0x13, 1, 0, strict=True)
    assert rec.rid == 0x13
    assert rec.payload == b'Main\x00'
    assert tlv.decode_record(raw, 0x13, 1) == rec


@pytest.mark.parametrize(
    'sample, expected_style',
    [
        (b'Main\x00', {'encoding': 'cp1252', 'bom': False, 'nul_terminated': True}),
        (b'Main', {'encoding': 'cp1252', 'bom': False, 'nul_terminated': False}),
        (b'', {'encoding': 'cp1252', 'bom': False, 'nul_terminated': True}),
        (b'\x00', {'encoding': 'cp1252', 'bom': False, 'nul_terminated': True}),
        (b'\x00\x00', {'encoding': 'cp1252', 'bom': False, 'nul_terminated': True}),
        (
            b'\xff\xfe' + 'Main'.encode('utf-16-le') + b'\x00\x00',
            {'encoding': 'utf-16-le', 'bom': True, 'nul_terminated': True},
        ),
        (
            b'\xff\xfe' + 'Main'.encode('utf-16-le'),
            {'encoding': 'utf-16-le', 'bom': True, 'nul_terminated': False},
        ),
        (
            'Main'.encode('utf-16-le') + b'\x00\x00',
            {'encoding': 'utf-16-le', 'bom': False, 'nul_terminated': True},
        ),
        (
            'Main'.encode('utf-16-le'),
            {'encoding': 'utf-16-le', 'bom': False, 'nul_terminated': False},
        ),
        (
            b'\xfe\xff' + 'Main'.encode('utf-16-be') + b'\x00\x00',
            {'encoding': 'utf-16-be', 'bom': True, 'nul_terminated': True},
        ),
        (
            b'\xfe\xff' + 'Main'.encode('utf-16-be'),
            {'encoding': 'utf-16-be', 'bom': True, 'nul_terminated': False},
        ),
        (
            b'\xef\xbb\xbfMain\x00',
            {'encoding': 'utf-8-sig', 'bom': True, 'nul_terminated': True},
        ),
        (
            b'\xef\xbb\xbfMain',
            {'encoding': 'utf-8-sig', 'bom': True, 'nul_terminated': False},
        ),
    ],
)
def test_detect_payload_text_style_and_encode_matching_roundtrip(sample, expected_style):
    style = tlv.detect_payload_text_style(sample)
    assert style == expected_style

    reencoded = tlv.encode_matching_tlv_text('Production – A', style)
    assert reencoded == tlv.encode_matching_tlv_text('Production – A', sample)
    assert tlv.decode_tlv_text(reencoded) == 'Production – A'
    assert tlv.detect_payload_text_style(reencoded) == expected_style

    if expected_style['encoding'] == 'utf-8-sig':
        assert reencoded.startswith(b'\xef\xbb\xbf')
        assert reencoded.endswith(b'\x00') == expected_style['nul_terminated']
    elif expected_style['encoding'] == 'utf-16-le':
        assert reencoded.startswith(b'\xff\xfe') == expected_style['bom']
        assert reencoded.endswith(b'\x00\x00') == expected_style['nul_terminated']
    elif expected_style['encoding'] == 'utf-16-be':
        assert reencoded.startswith(b'\xfe\xff') == expected_style['bom']
        assert reencoded.endswith(b'\x00\x00') == expected_style['nul_terminated']
    else:
        assert reencoded.endswith(b'\x00') == expected_style['nul_terminated']


def test_build_record_fdrdelt_mod4_padding():
    """Verify InTouch FdWrElt/FdRdElt single-item padding: pad = len(payload) % 4."""
    for length in range(0, 40):
        payload = bytes((i % 251) + 1 for i in range(length))
        rec = tlv.build_record(0x0013, payload)
        pad = length % 4
        expected_total = 20 + length + pad
        total, rid, count, inner_len, inner_rid = struct.unpack_from('<IIIII', rec.raw, 0)
        assert total == expected_total
        assert rid == 0x0013
        assert count == 1
        assert inner_len == length
        assert inner_rid == 0x0013
        assert rec.raw[20:20 + length] == payload
        assert rec.raw[20 + length:] == b'\x00' * pad
        assert rec.payload == payload
        # Round-trip parse preserves exact padded raw bytes and unpadded payload
        reparsed = tlv.parse(rec.to_bytes())
        assert len(reparsed) == 1
        assert reparsed[0].raw == rec.raw
        assert reparsed[0].payload == payload

    # Concrete regressions from real InTouch 17.3 WindowMaker FdRdElt checks:
    # "Demo Operation\0" (15B -> rem12=26, total=38), "Demo Adjustments\0" (17B -> rem12=26, total=38)
    for title in ('Demo Operation', 'Demo Adjustments'):
        r = tlv.build_record(0x0013, tlv.encode_tlv_text(title))
        assert len(r.raw) == 38
        assert len(r.raw) - 12 == 26
    # 1-byte flags (0x003F / 0x8003 -> total=22) and 38-byte placeholder (0x802D -> total=60)
    assert len(tlv.build_record(0x003F, b'\x00').raw) == 22
    assert len(tlv.build_record(0x802D, b'\x00' * 38).raw) == 60
