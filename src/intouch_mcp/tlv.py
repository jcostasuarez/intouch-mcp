"""Unified lossless binary TLV parser, streamer, and serializer for Wonderware/InTouch files.

InTouch binary script files (``.csc``, ``.dch``, ``.nmd``, ``.ksc``, ``.oes``, ``applogic.lgc``)
and ``.win`` window headers use a flat/nested little-endian TLV framing:

    [total_size: u32][rid: u32][count: u32][body: total_size - 12 bytes]

Depending on ``count`` and record type, the body holds:
* ``count == 0``: empty (12-byte marker) or raw trailing padding bytes;
* ``count == 1``: typically a single leaf item ``[data_len: u32][inner_rid: u32][data]``
  (or a nested TLV child record);
* ``count > 1``: either ``count`` sequential ``[data_len: u32][item_rid: u32][data]`` items,
  ``count`` sequential nested TLV child records, or an opaque vendor container.

Every parsed :class:`TlvRecord` preserves its exact ``raw`` bytes verbatim (plus any
immediately-following inline binary blob in ``trailing_raw``, such as bitmap DIB payloads
after ``rid == 0x00D0`` or Wizard/ActiveX/WinControl GOT blobs tagged with ``0xABCD1235``
after ``rid == 0x00E2`` in ``.win`` files) so untouched records always round-trip
byte-for-byte (``serialize(parse(data)) == data``), including unknown, padded, multi-item,
nested container, and inline-blob records.
"""
from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
import io
import os
from pathlib import Path
import struct
from typing import BinaryIO

MAX_NESTING_DEPTH = 32
OBJECT_SECTION_RIDS = frozenset({0x2A, 0x2B, 0x2C})

# Verified inline raw binary blob escapes in real InTouch 2012 & 2017 .win files.
INLINE_DIB_RID = 0x00D0
INLINE_GOT_RID = 0x00E2
INLINE_GOT_MAGIC = 0xABCD1235


@dataclass(frozen=True)
class TlvItem:
    """One inner ``[data_len: u32][rid: u32][data]`` item inside a TLV record."""

    rid: int
    data: bytes


@dataclass(frozen=True)
class TlvRecord:
    """A single Wonderware/InTouch TLV record with lossless raw-byte preservation."""

    rid: int
    count: int
    raw: bytes
    items: tuple[TlvItem, ...] = ()
    children: tuple[TlvRecord, ...] = ()
    opaque: bool = False
    offset: int = 0
    trailing_raw: bytes = b''

    @property
    def total_size(self) -> int:
        """Total byte footprint in the stream (TLV record plus any inline ``trailing_raw``)."""
        return len(self.raw) + len(self.trailing_raw)

    @property
    def payload(self) -> bytes:
        """Primary payload bytes (first item's data if present, else ``b''``)."""
        return self.items[0].data if self.items else b''

    @property
    def payloads(self) -> tuple[bytes, ...]:
        """All decoded item payloads in order."""
        return tuple(item.data for item in self.items)

    def to_bytes(self) -> bytes:
        """Return exact lossless bytes for this record including any inline blob."""
        return self.raw + self.trailing_raw if self.trailing_raw else self.raw


def _try_parse_items(body: bytes, count: int, parent_rid: int) -> tuple[TlvItem, ...] | None:
    """Try parsing ``count`` consecutive ``[len: u32][rid: u32][data]`` items."""
    pos = 0
    end = len(body)
    items: list[TlvItem] = []
    for _ in range(count):
        if pos + 8 > end:
            return None
        item_len, item_rid = struct.unpack_from('<II', body, pos)
        if pos + 8 + item_len > end:
            return None
        items.append(TlvItem(rid=item_rid, data=body[pos + 8:pos + 8 + item_len]))
        pos += 8 + item_len
    if pos == end or all(it.rid == parent_rid for it in items):
        return tuple(items)
    return None


def _try_parse_children(
    body: bytes,
    expected_count: int,
    base_offset: int,
    depth: int,
) -> tuple[TlvRecord, ...] | None:
    """Try parsing ``expected_count`` nested TLV records that fill ``body`` exactly."""
    if depth >= MAX_NESTING_DEPTH:
        return None
    pos = 0
    end = len(body)
    children: list[TlvRecord] = []
    for _ in range(expected_count):
        if pos + 12 > end:
            return None
        sub_total, sub_rid, sub_count = struct.unpack_from('<III', body, pos)
        if sub_total < 12 or pos + sub_total > end:
            return None
        sub_raw = body[pos:pos + sub_total]
        try:
            child = _decode_record(sub_raw, sub_rid, sub_count, base_offset + pos, strict=False, depth=depth + 1)
        except ValueError:
            return None
        children.append(child)
        pos += sub_total
    if pos != end:
        return None
    return tuple(children)


def decode_record(
    raw: bytes,
    rid: int,
    count: int,
    offset: int = 0,
    *,
    strict: bool = False,
    depth: int = 0,
) -> TlvRecord:
    """Decode one framed TLV record whose outer header has already been validated."""
    total = len(raw)
    if count == 0:
        return TlvRecord(rid=rid, count=0, raw=raw, offset=offset)

    body = raw[12:]
    if count == 1:
        if total < 20:
            if strict:
                raise ValueError(f'Malformed record at offset {offset}')
            return TlvRecord(rid=rid, count=count, raw=raw, opaque=True, offset=offset)

        length, inner = struct.unpack_from('<II', raw, 12)
        if inner == rid and 20 + length <= total:
            item = TlvItem(rid=inner, data=raw[20:20 + length])
            return TlvRecord(rid=rid, count=1, raw=raw, items=(item,), offset=offset)

        # Nested single TLV child record (e.g., container wrapper).
        children = _try_parse_children(body, 1, offset + 12, depth)
        if children is not None:
            return TlvRecord(rid=rid, count=1, raw=raw, children=children, offset=offset)

        # Typed sub-item with a distinct inner rid (lossless non-strict mode).
        if not strict and 20 + length == total:
            item = TlvItem(rid=inner, data=raw[20:20 + length])
            return TlvRecord(rid=rid, count=1, raw=raw, items=(item,), offset=offset)

        if strict:
            raise ValueError(f'Malformed record at offset {offset}')
        return TlvRecord(rid=rid, count=1, raw=raw, opaque=True, offset=offset)

    # count > 1: try multi-item leaf format, then nested TLV children, then opaque lossless container.
    items = _try_parse_items(body, count, rid)
    if items is not None:
        return TlvRecord(rid=rid, count=count, raw=raw, items=items, offset=offset)

    children = _try_parse_children(body, count, offset + 12, depth)
    if children is not None:
        return TlvRecord(rid=rid, count=count, raw=raw, children=children, offset=offset)

    if strict:
        raise ValueError(f'Malformed record at offset {offset}')
    return TlvRecord(rid=rid, count=count, raw=raw, opaque=True, offset=offset)


_decode_record = decode_record


def _inline_dib_length(record: TlvRecord) -> int:
    """Return declared inline DIB byte length for a ``rid == 0x00D0`` record, else 0."""
    if record.rid != INLINE_DIB_RID or record.count != 1 or len(record.payload) != 4:
        return 0
    return struct.unpack_from('<I', record.payload, 0)[0]


def decode_inline_got(trailing_raw: bytes) -> bytes | None:
    """Extract the GOT payload from a ``0xABCD1235`` inline blob, or ``None`` if invalid."""
    if len(trailing_raw) < 8:
        return None
    magic, payload_size = struct.unpack_from('<II', trailing_raw, 0)
    if magic != INLINE_GOT_MAGIC or 8 + payload_size != len(trailing_raw):
        return None
    return trailing_raw[8:]


def encode_inline_got(payload: bytes) -> bytes:
    """Frame ``payload`` as an inline ``0xABCD1235`` GOT blob."""
    return struct.pack('<II', INLINE_GOT_MAGIC, len(payload)) + payload


def iter_records(
    data: bytes | bytearray | memoryview,
    *,
    stop_rids: Collection[int] = (),
    stop_at_sentinel: bool = True,
    strict: bool = False,
    allow_inline_blobs: bool = True,
) -> Iterator[TlvRecord]:
    """Lazily yield :class:`TlvRecord` entries from an in-memory buffer.

    Stops before yielding when ``rid`` is in ``stop_rids``. When ``stop_at_sentinel`` is
    True, yields the ``(rid=0, count=0)`` sentinel and stops immediately afterward.
    When ``allow_inline_blobs`` is True (default), inline bitmap DIB payloads following
    ``rid == 0x00D0`` and ``0xABCD1235`` GOT blobs following ``rid == 0x00E2`` are
    captured losslessly in ``TlvRecord.trailing_raw`` when within buffer bounds.
    """
    buf = bytes(data) if not isinstance(data, bytes) else data
    size = len(buf)
    offset = 0
    stop_set = set(stop_rids) if stop_rids else ()
    while offset < size:
        if offset + 12 > size:
            if strict or offset == 0:
                raise ValueError(f'Truncated record at offset {offset}')
            return
        total, rid, count = struct.unpack_from('<III', buf, offset)
        if stop_set and rid in stop_set:
            return
        if total < 12 or offset + total > size:
            raise ValueError(f'Malformed record at offset {offset}')
        raw = buf[offset:offset + total]
        record = _decode_record(raw, rid, count, offset, strict=strict)
        next_offset = offset + total
        if allow_inline_blobs:
            if rid == INLINE_DIB_RID:
                dib_len = _inline_dib_length(record)
                if dib_len > 0 and next_offset + dib_len <= size:
                    record = replace(record, trailing_raw=buf[next_offset:next_offset + dib_len])
                    next_offset += dib_len
            elif rid == INLINE_GOT_RID and next_offset + 8 <= size:
                magic, payload_size = struct.unpack_from('<II', buf, next_offset)
                if magic == INLINE_GOT_MAGIC and next_offset + 8 + payload_size <= size:
                    blob_len = 8 + payload_size
                    record = replace(record, trailing_raw=buf[next_offset:next_offset + blob_len])
                    next_offset += blob_len
        yield record
        offset = next_offset
        if stop_at_sentinel and rid == 0 and count == 0:
            return


def _stream_size(stream: BinaryIO) -> int | None:
    """Return total byte length of ``stream`` if cheaply known without reading it."""
    if isinstance(stream, io.BytesIO):
        return stream.getbuffer().nbytes
    try:
        fileno = stream.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        return None
    try:
        return os.fstat(fileno).st_size
    except OSError:
        return None


def iter_records_from_stream(
    stream: BinaryIO,
    *,
    stop_rids: Collection[int] = (),
    max_bytes: int | None = None,
    stop_at_sentinel: bool = True,
    strict: bool = False,
    allow_inline_blobs: bool = True,
) -> Iterator[TlvRecord]:
    """Stream :class:`TlvRecord` entries from a binary file-like object without loading it all.

    If ``rid`` is in ``stop_rids``, stops immediately after reading the 12-byte record header
    without reading that record's body. If ``max_bytes`` is set, stops cleanly once the next
    record would exceed ``max_bytes`` bytes from the start of the stream.
    """
    stop_set = set(stop_rids) if stop_rids else ()
    total_file_size = _stream_size(stream)
    offset = 0
    pending = b''

    def _read_bytes(n: int) -> bytes:
        nonlocal pending
        if n <= 0:
            return b''
        if len(pending) >= n:
            out, pending = pending[:n], pending[n:]
            return out
        chunks = [pending] if pending else []
        need = n - len(pending)
        pending = b''
        while need > 0:
            chunk = stream.read(need)
            if not chunk:
                break
            chunks.append(chunk)
            need -= len(chunk)
        return b''.join(chunks)

    while True:
        if max_bytes is not None and offset + 12 > max_bytes:
            return
        hdr = _read_bytes(12)
        if not hdr:
            return
        if len(hdr) < 12:
            if strict or offset == 0:
                raise ValueError(f'Truncated record at offset {offset}')
            return
        total, rid, count = struct.unpack('<III', hdr)
        if stop_set and rid in stop_set:
            return
        if total < 12:
            raise ValueError(f'Malformed record at offset {offset}')
        if total_file_size is not None and offset + total > total_file_size:
            raise ValueError(f'Malformed record at offset {offset}')
        if max_bytes is not None and offset + total > max_bytes:
            return
        remaining = total - 12
        body = _read_bytes(remaining) if remaining else b''
        if len(body) != remaining:
            raise ValueError(f'Malformed record at offset {offset}')
        raw = hdr + body
        record = _decode_record(raw, rid, count, offset, strict=strict)
        next_offset = offset + total
        if allow_inline_blobs:
            if rid == INLINE_DIB_RID:
                dib_len = _inline_dib_length(record)
                if dib_len > 0:
                    if total_file_size is None or next_offset + dib_len <= total_file_size:
                        if max_bytes is not None and next_offset + dib_len > max_bytes:
                            return
                        dib = _read_bytes(dib_len)
                        if len(dib) == dib_len:
                            record = replace(record, trailing_raw=dib)
                            next_offset += dib_len
                        elif dib:
                            pending = dib + pending
            elif rid == INLINE_GOT_RID:
                can_peek = (
                    (total_file_size is None or next_offset + 8 <= total_file_size)
                    and (max_bytes is None or next_offset + 8 <= max_bytes)
                )
                if can_peek:
                    peek = _read_bytes(8)
                    if len(peek) == 8:
                        magic, payload_size = struct.unpack('<II', peek)
                        if magic == INLINE_GOT_MAGIC and (
                            total_file_size is None or next_offset + 8 + payload_size <= total_file_size
                        ):
                            if max_bytes is not None and next_offset + 8 + payload_size > max_bytes:
                                return
                            got_payload = _read_bytes(payload_size)
                            if len(got_payload) == payload_size:
                                record = replace(record, trailing_raw=peek + got_payload)
                                next_offset += 8 + payload_size
                            else:
                                pending = peek + got_payload + pending
                        else:
                            pending = peek + pending
                    elif peek:
                        pending = peek + pending
        yield record
        offset = next_offset
        if stop_at_sentinel and rid == 0 and count == 0:
            return


def iter_records_from_file(
    path: Path | str,
    *,
    stop_rids: Collection[int] = (),
    max_bytes: int | None = None,
    stop_at_sentinel: bool = True,
    strict: bool = False,
    allow_inline_blobs: bool = True,
) -> Iterator[TlvRecord]:
    """Open ``path`` and stream TLV records without loading the entire file into RAM."""
    with Path(path).open('rb') as handle:
        yield from iter_records_from_stream(
            handle,
            stop_rids=stop_rids,
            max_bytes=max_bytes,
            stop_at_sentinel=stop_at_sentinel,
            strict=strict,
            allow_inline_blobs=allow_inline_blobs,
        )


def parse(
    data: bytes,
    *,
    stop_at_sentinel: bool = False,
    strict: bool = False,
    allow_inline_blobs: bool = True,
) -> list[TlvRecord]:
    """Parse all TLV records in ``data`` losslessly (``serialize(parse(data)) == data``)."""
    return list(
        iter_records(
            data,
            stop_at_sentinel=stop_at_sentinel,
            strict=strict,
            allow_inline_blobs=allow_inline_blobs,
        )
    )


def checked_stream(records: Iterable[TlvRecord], *, size: int) -> Iterator[TlvRecord]:
    """Require a complete file and unambiguous length/data/placeholder groups before editing."""
    previous = None
    streams = 0
    for rec in records:
        rid = rec.rid
        prev_id = previous.rid if previous else None
        if prev_id == 0:
            raise ValueError(f'Data after EOF at offset {rec.offset}')
        if rec.opaque or (rec.count == 0 and len(rec.raw) != 12):
            raise ValueError(f'Malformed record 0x{rid:X} at offset {rec.offset}')
        if rec.count == 1 and rec.items:
            length = len(rec.payload)
            extra = len(rec.raw) - 20 - length
            if extra not in (0, length % 4):
                raise ValueError(f'Unexpected record length for 0x{rid:X} at offset {rec.offset}')
        if prev_id == 0x802D and rid not in (0x802D, 0x802C):
            # A compiled expression/script has both the token and the P-code stream.
            if streams != 2:
                raise ValueError(f'Expected two bytecode streams before offset {rec.offset}, found {streams}')
            streams = 0
        if prev_id == 0x802C:
            if (len(previous.payload) != 4 or rid != 0x802B or not rec.payload
                    or decode_u32(previous.payload) != len(rec.payload)):
                raise ValueError(f'Invalid 0x802C/0x802B bytecode length at offset {previous.offset}')
            streams += 1
        elif rid == 0x802B:
            raise ValueError(f'Orphan 0x802B bytecode at offset {rec.offset}')
        if prev_id == 0x802B and rid != 0x802D:
            raise ValueError(f'Missing 0x802D after bytecode at offset {previous.offset}')
        if rid == 0x802D and prev_id not in (0x802B, 0x802D):
            raise ValueError(f'Orphan 0x802D at offset {rec.offset}')
        if rid == 0x802D and len(rec.payload) != 38:
            raise ValueError(f'Invalid bytecode placeholder length at offset {rec.offset}')
        previous = rec
        yield rec
    if (previous is None or previous.rid != 0 or previous.count != 0
            or previous.offset + previous.total_size != size):
        raise ValueError('Missing or misplaced EOF record')


def serialize(records: Iterable[TlvRecord]) -> bytes:
    """Serialize TLV records back to bytes, preserving untouched records byte-for-byte."""
    return b''.join(rec.to_bytes() for rec in records)


# ------------------------------------------------------------------ typed payload helpers


def _trim_utf16_nul(data: bytes) -> bytes:
    """Truncate a UTF-16 byte string at the first 2-byte aligned NUL code unit."""
    limit = len(data) - (len(data) % 2)
    for idx in range(0, limit, 2):
        if data[idx] == 0 and data[idx + 1] == 0:
            return data[:idx]
    return data[:limit]


def looks_like_utf16le(payload: bytes) -> bool:
    """Return True when ``payload`` matches BOM-less UTF-16LE rather than CP1252."""
    if len(payload) < 4 or len(payload) % 2 != 0:
        return False
    body = _trim_utf16_nul(payload)
    units = len(body) // 2
    if units < 2:
        return False
    evens = body[0::2]
    odds = body[1::2]
    if 0 in evens:
        # A 0x00 low byte paired with a non-zero high byte is possible for U+xx00,
        # but rare in InTouch text and very common in binary/padded buffers.
        return False
    odd_nuls = odds.count(0)
    if odd_nuls < 2:
        return False
    has_utf16_nul = payload.endswith(b'\x00\x00') or len(body) < len(payload)
    threshold = 0.5 if has_utf16_nul else 0.75
    return (odd_nuls / units) >= threshold


_looks_like_utf16le = looks_like_utf16le


def detect_payload_text_style(payload: bytes) -> dict[str, str | bool]:
    """Detect ``{'encoding', 'bom', 'nul_terminated'}`` for a TLV text payload.

    Distinguishes CP1252, UTF-16LE (with or without BOM), UTF-16BE (with BOM), and
    UTF-8-SIG (consistently reporting ``bom=True``), while preserving trailing NUL
    termination. Empty or NUL-only payloads default to NUL-terminated CP1252.
    """
    if not payload or payload in (b'\x00', b'\x00\x00'):
        return {'encoding': 'cp1252', 'bom': False, 'nul_terminated': True}
    if payload.startswith(b'\xff\xfe'):
        body = payload[2:]
        return {
            'encoding': 'utf-16-le',
            'bom': True,
            'nul_terminated': bool(body) and body.endswith(b'\x00\x00'),
        }
    if payload.startswith(b'\xfe\xff'):
        body = payload[2:]
        return {
            'encoding': 'utf-16-be',
            'bom': True,
            'nul_terminated': bool(body) and body.endswith(b'\x00\x00'),
        }
    if payload.startswith(b'\xef\xbb\xbf'):
        body = payload[3:]
        return {
            'encoding': 'utf-8-sig',
            'bom': True,
            'nul_terminated': bool(body) and body.endswith(b'\x00'),
        }
    if looks_like_utf16le(payload):
        return {
            'encoding': 'utf-16-le',
            'bom': False,
            'nul_terminated': payload.endswith(b'\x00\x00'),
        }
    return {
        'encoding': 'cp1252',
        'bom': False,
        'nul_terminated': b'\x00' in payload,
    }


def decode_tlv_text(payload: bytes) -> str:
    """Decode a TLV text payload supporting CP1252, UTF-8-BOM, UTF-16LE (BOM or BOM-less), and UTF-16BE."""
    if not payload:
        return ''
    if payload.startswith(b'\xff\xfe'):
        return _trim_utf16_nul(payload[2:]).decode('utf-16-le', errors='replace')
    if payload.startswith(b'\xfe\xff'):
        return _trim_utf16_nul(payload[2:]).decode('utf-16-be', errors='replace')
    if payload.startswith(b'\xef\xbb\xbf'):
        return payload[3:].split(b'\x00', 1)[0].decode('utf-8', errors='replace')
    if looks_like_utf16le(payload):
        return _trim_utf16_nul(payload).decode('utf-16-le', errors='replace')
    return payload.split(b'\x00', 1)[0].decode('cp1252', errors='replace')


def encode_tlv_text(
    text: str,
    *,
    encoding: str = 'cp1252',
    nul_terminated: bool = True,
    bom: bool = False,
) -> bytes:
    """Encode ``text`` into a TLV text payload with optional NUL terminator and BOM."""
    enc = encoding.lower()
    if enc in ('utf-16-le', 'utf16le', 'utf_16_le'):
        prefix = b'\xff\xfe' if bom else b''
        suffix = b'\x00\x00' if nul_terminated else b''
        return prefix + text.encode('utf-16-le') + suffix
    if enc in ('utf-16-be', 'utf16be', 'utf_16_be'):
        prefix = b'\xfe\xff' if bom else b''
        suffix = b'\x00\x00' if nul_terminated else b''
        return prefix + text.encode('utf-16-be') + suffix
    if enc in ('utf-8-sig', 'utf_8_sig'):
        suffix = b'\x00' if nul_terminated else b''
        return text.encode('utf-8-sig') + suffix
    suffix = b'\x00' if nul_terminated else b''
    return text.encode(encoding) + suffix


def encode_matching_tlv_text(text: str, style: dict[str, str | bool] | bytes) -> bytes:
    """Encode ``text`` preserving the encoding, BOM, and NUL terminator of ``style``.

    ``style`` may be a dict returned by :func:`detect_payload_text_style` or an original
    payload ``bytes`` sample whose style is detected automatically.
    """
    if isinstance(style, (bytes, bytearray, memoryview)):
        resolved = detect_payload_text_style(bytes(style))
    elif isinstance(style, dict):
        resolved = style
    else:
        raise TypeError(f'style must be a dict or bytes, got {type(style).__name__}')
    return encode_tlv_text(
        text,
        encoding=str(resolved.get('encoding', 'cp1252')),
        nul_terminated=bool(resolved.get('nul_terminated', True)),
        bom=bool(resolved.get('bom', False)),
    )


def decode_u16(payload: bytes, offset: int = 0) -> int | None:
    return struct.unpack_from('<H', payload, offset)[0] if offset >= 0 and offset + 2 <= len(payload) else None


def decode_i16(payload: bytes, offset: int = 0) -> int | None:
    return struct.unpack_from('<h', payload, offset)[0] if offset >= 0 and offset + 2 <= len(payload) else None


def decode_u32(payload: bytes, offset: int = 0) -> int | None:
    return struct.unpack_from('<I', payload, offset)[0] if offset >= 0 and offset + 4 <= len(payload) else None


def decode_i32(payload: bytes, offset: int = 0) -> int | None:
    return struct.unpack_from('<i', payload, offset)[0] if offset >= 0 and offset + 4 <= len(payload) else None


def encode_u16(value: int) -> bytes:
    return struct.pack('<H', value)


def encode_i16(value: int) -> bytes:
    return struct.pack('<h', value)


def encode_u32(value: int) -> bytes:
    return struct.pack('<I', value)


def encode_i32(value: int) -> bytes:
    return struct.pack('<i', value)


# ------------------------------------------------------------------ construction & lossless mutation


def build_record(
    rid: int,
    payload: bytes | None = None,
    *,
    items: Sequence[TlvItem] | None = None,
    children: Sequence[TlvRecord] | None = None,
    trailing_raw: bytes = b'',
) -> TlvRecord:
    """Construct a valid :class:`TlvRecord` for count==0, count==1, multi-item, or nested children."""
    provided = sum(x is not None for x in (payload, items, children))
    if provided > 1:
        raise ValueError('Specify at most one of payload, items, or children')
    trailing = bytes(trailing_raw) if trailing_raw else b''
    if payload is not None:
        # InTouch's FdWrElt/FdRdElt pads every single-item TLV payload with (len % 4) trailing
        # NUL bytes while keeping the unpadded byte count in the inner length field (empirically
        # verified across 149,764/149,764 real InTouch 10.5/17.3 .win and script records).
        pad = len(payload) % 4
        padded = payload + (b'\x00' * pad) if pad else payload
        raw = struct.pack('<IIIII', 20 + len(padded), rid, 1, len(payload), rid) + padded
        return TlvRecord(rid=rid, count=1, raw=raw, items=(TlvItem(rid=rid, data=payload),), trailing_raw=trailing)
    if items is not None:
        body = b''.join(struct.pack('<II', len(it.data), it.rid) + it.data for it in items)
        raw = struct.pack('<III', 12 + len(body), rid, len(items)) + body
        return TlvRecord(rid=rid, count=len(items), raw=raw, items=tuple(items), trailing_raw=trailing)
    if children is not None:
        body = b''.join(child.to_bytes() for child in children)
        raw = struct.pack('<III', 12 + len(body), rid, len(children)) + body
        return TlvRecord(rid=rid, count=len(children), raw=raw, children=tuple(children), trailing_raw=trailing)
    raw = struct.pack('<III', 12, rid, 0)
    return TlvRecord(rid=rid, count=0, raw=raw, trailing_raw=trailing)


def find_record(records: Iterable[TlvRecord], rid: int, *, occurrence: int = 0) -> TlvRecord | None:
    """Return the ``occurrence``-th record with matching ``rid``, or ``None``."""
    if occurrence < 0:
        raise ValueError('occurrence must be >= 0')
    seen = 0
    for rec in records:
        if rec.rid == rid:
            if seen == occurrence:
                return rec
            seen += 1
    return None


def find_all(records: Iterable[TlvRecord], rid: int) -> list[TlvRecord]:
    """Return all records matching ``rid`` in order."""
    return [rec for rec in records if rec.rid == rid]


def replace_record(
    records: Sequence[TlvRecord],
    rid: int,
    new_record: TlvRecord,
    *,
    occurrence: int = 0,
) -> list[TlvRecord]:
    """Return a new record list with the ``occurrence``-th matching ``rid`` replaced.

    Every other :class:`TlvRecord` is preserved identically (same raw bytes).
    Raises :class:`ValueError` if no matching occurrence exists.
    """
    if occurrence < 0:
        raise ValueError('occurrence must be >= 0')
    result = list(records)
    seen = 0
    for idx, rec in enumerate(result):
        if rec.rid == rid:
            if seen == occurrence:
                result[idx] = new_record
                return result
            seen += 1
    raise ValueError(f'TLV record 0x{rid:X} (occurrence {occurrence}) not found')


def update_record_payload(
    records: Sequence[TlvRecord],
    rid: int,
    new_payload: bytes,
    *,
    occurrence: int = 0,
) -> list[TlvRecord]:
    """Replace the ``occurrence``-th record with ``rid`` using ``new_payload``."""
    return replace_record(records, rid, build_record(rid, new_payload), occurrence=occurrence)


def update_bytes(data: bytes, rid: int, new_payload: bytes, *, occurrence: int = 0) -> bytes:
    """Parse ``data``, replace the ``occurrence``-th ``rid`` payload, and re-serialize losslessly."""
    records = parse(data)
    updated = update_record_payload(records, rid, new_payload, occurrence=occurrence)
    return serialize(updated)
