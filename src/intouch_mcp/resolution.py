"""Screen resolution inspection and 100% offline conversion for InTouch ``win*.win`` files.

Supports InTouch 2012 (10.5/10.6, format 2020) and InTouch 2017 (17.x, format 2160) completely
offline without launching WindowMaker, Win32 UI automation, or UAC.

Binary ``.win`` format summary (verified against real InTouch 2012 R2 and 2017 U3 projects):

* Header TLV records (before the object section ``0x2A``/``0x2B``/``0x2C``):
  - ``0x003C`` (60): format version (``2020`` = 2012, ``2160`` = 2017)
  - ``0x003D`` (61): screen width (``<i``) where the window was last saved
  - ``0x003E`` (62): screen height (``<i``) where the window was last saved
  - ``0x001F`` (31): window left / X coordinate (``<i``)
  - ``0x0020`` (32): window top / Y coordinate (``<i``)
  - ``0x0021`` (33): window width (``<i``)
  - ``0x0022`` (34): window height (``<i``)
* Object section TLV records (at or after ``0x2A``/``0x2B``/``0x2C``):
  - ``0x0037`` (55): 16-byte bounding box ``<4i`` (left, top, right, bottom)
  - ``0x0038`` (56): 8-byte anchor/origin point ``<2i`` (x, y)
  - ``0x0039`` (57): 8-byte endpoint/offset ``<2i`` (x, y)
  - ``0x0027`` (39): 8-byte polygon/polyline vertex ``<2i`` (x, y)
  - ``0x0028`` (40): 4-byte RoundRect X corner radius ``<i``
  - ``0x0029`` (41): 4-byte RoundRect Y corner radius ``<i``
  - ``0x0023`` (35): 60-byte Win32 ``LOGFONTA`` (signed ``<i`` ``lfHeight`` at offset 0)
  - ``0x013C`` (316): 60-byte Win32 ``LOGFONTA`` for buttons (signed ``<i`` ``lfHeight`` at offset 0)
* Inline raw binary blob escapes preserved byte-for-byte:
  - ``0x00D0`` (208): 4-byte ``<I`` byte length immediately followed by raw DIB bytes
  - ``0x00E2`` (226): GOT/Wizard/ActiveX control type; when immediately followed by magic
    ``0xABCD1235`` (``<I``), a raw ``[magic: u32][payload_size: u32][payload]`` block follows
* ``vers_res.inf``: 22-byte binary ``<HHIHIII`` storing ``(screen_w, screen_h, format_version,
  25, 3, os_major, os_minor)`` (text variants are also supported).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path
import struct

from .common import atomic_write_bytes, read_window_index
from .project_meta import (
    VERS_RES_SIZE,
    VERS_RES_STRUCT,
    parse_vers_res,
    parse_vers_res_bytes,
    plan_vers_res_resolution,
    update_vers_res_resolution,
)
from . import tlv, winfiles, winobjects

# Verified .win header TLV record IDs (2012 R2 format 2020 & 2017 U3 format 2160).
RID_FORMAT_VERSION = 0x003C   # 60: window binary format version (<i)
RID_SCREEN_WIDTH = 0x003D     # 61: saved PC screen width (<i)
RID_SCREEN_HEIGHT = 0x003E    # 62: saved PC screen height (<i)
RID_WINDOW_X = 0x001F         # 31: window left / X position (<i)
RID_WINDOW_Y = 0x0020         # 32: window top / Y position (<i)
RID_WINDOW_WIDTH = 0x0021     # 33: window width (<i)
RID_WINDOW_HEIGHT = 0x0022    # 34: window height (<i)

# Backwards-compatible aliases.
SCREEN_WIDTH = RID_SCREEN_WIDTH
SCREEN_HEIGHT = RID_SCREEN_HEIGHT
WINDOW_X = RID_WINDOW_X
WINDOW_Y = RID_WINDOW_Y
WIDTH = RID_WINDOW_WIDTH
HEIGHT = RID_WINDOW_HEIGHT
WANTED = {SCREEN_WIDTH, SCREEN_HEIGHT, WIDTH, HEIGHT}

# Object section start markers (object=0x2A, cell/group=0x2B, SmartSymbol/nested=0x2C).
OBJECT_START_RIDS = frozenset({0x002A, 0x002B, 0x002C})

# Inline raw binary blob escapes inside .win TLV streams.
RID_INLINE_DIB_LEN = 0x00D0   # 208: <I raw DIB length immediately following record
RID_GOT_TYPE = 0x00E2         # 226: wizard/OCX/control type preceding optional 0xABCD1235 blob
GOT_BLOB_MAGIC = 0xABCD1235

# Verified geometric object TLV record IDs (inside object section).
RID_BBOX = 0x0037             # 55: 16B <4i bounding box (left, top, right, bottom)
RID_ANCHOR = 0x0038           # 56: 8B <2i anchor/origin point (x, y)
RID_ENDPOINT = 0x0039         # 57: 8B <2i endpoint/offset (x, y)
RID_POLY_POINT = 0x0027       # 39: 8B <2i polygon/polyline vertex (x, y)
RID_ROUNDRECT_RX = 0x0028     # 40: 4B <i RoundRect X corner radius
RID_ROUNDRECT_RY = 0x0029     # 41: 4B <i RoundRect Y corner radius
RID_LOGFONT = 0x0023          # 35: 60B Win32 LOGFONTA (signed <i lfHeight at offset 0)
RID_BUTTON_LOGFONT = 0x013C   # 316: 60B Win32 LOGFONTA for buttons
LOGFONTA_SIZE = 60

# vers_res.inf 22-byte binary layout: (screen_w, screen_h, format_version, 25, 3, os_major, os_minor).
VERS_RES_FILENAME = 'vers_res.inf'
VERS_RES_BINARY_STRUCT = VERS_RES_STRUCT
VERS_RES_BINARY_SIZE = VERS_RES_SIZE  # 22 bytes

# Derived / cache files invalidated when a window is rescaled offline.
WINDOW_CACHE_FILE = winfiles.WINDOW_CACHE_FILE
STALE_WINDOW_CACHE_EXTS = winfiles.DERIVED_EXTENSIONS

MAX_HEADER_BYTES = 8_000_000
TOLERANCE = 2                 # pixels of rounding allowed when checking a converted window size
# The title bar of a popup window keeps its height when WindowMaker rescales it (about 19 px):
# * scaling DOWN leaves a titled popup taller than the pure ratio (+7 px for 1920x1200 -> 1024x768);
# * scaling UP leaves a titled popup shorter than the pure ratio (-10 to -11 px for 1024x768 -> 1920x1200).
TITLE_BAR_HEIGHT = 19
TITLE_BAR_SLACK = 10


@dataclass(frozen=True)
class _TlvChunk:
    rid: int
    count: int
    raw: bytes
    payload_len: int | None
    inner_rid: int | None
    offset: int


@dataclass(frozen=True)
class _RawBlobChunk:
    kind: str  # 'dib' or 'got'
    raw: bytes
    offset: int


def _validate_positive_int(value: int, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f'Invalid {name} (must be an integer >= 1): {value!r}')
    return value


def _normalize_resolution(value: Sequence[int], label: str = 'target screen resolution') -> list[int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f'Invalid {label} (must be a 2-element [width, height] sequence): {value!r}')
    w = _validate_positive_int(value[0], f'{label} width')
    h = _validate_positive_int(value[1], f'{label} height')
    return [w, h]


def _extract_header_values(records: Iterable[tlv.TlvRecord], limit: int | None = None) -> dict[int, int]:
    """Read int32 header record values up to the object section (``0x2A`` / ``0x2C``)."""
    values: dict[int, int] = {}
    seen = 0
    try:
        for rec in records:
            seen += 1
            if rec.count == 1 and len(rec.payload) == 4:
                val = tlv.decode_i32(rec.payload)
                if val is not None:
                    values.setdefault(rec.rid, val)
            if WANTED <= values.keys():
                break
            if limit is not None and seen >= limit:
                break
    except ValueError as exc:
        if seen == 0:
            raise ValueError('Not a WindowMaker window file (invalid TLV header)') from exc
    if seen == 0:
        raise ValueError('Not a WindowMaker window file (empty header)')
    missing = WANTED - values.keys()
    if missing:
        raise ValueError(f'Window file header lacks records {sorted(missing)}')
    return values


def header(data: bytes, limit: int | None = None) -> dict[int, int]:
    """Values of the int32 TLV records in a window file header, by record id (first occurrence)."""
    if len(data) < 12:
        raise ValueError('Not a WindowMaker window file (header too short)')
    records = tlv.iter_records(
        data,
        stop_rids=tlv.OBJECT_SECTION_RIDS,
        stop_at_sentinel=True,
        strict=False,
    )
    return _extract_header_values(records, limit=limit)


def window_file(project: Path, number: int) -> Path:
    return project / f'win{number:05d}.win'


def window_info(path: Path) -> dict:
    """Stream the ``.win`` header and return saved screen resolution and window size."""
    records = tlv.iter_records_from_file(
        path,
        stop_rids=tlv.OBJECT_SECTION_RIDS,
        max_bytes=MAX_HEADER_BYTES,
        stop_at_sentinel=True,
        strict=False,
    )
    values = _extract_header_values(records)
    return {'screen': [values[SCREEN_WIDTH], values[SCREEN_HEIGHT]], 'size': [values[WIDTH], values[HEIGHT]]}


def project_resolution(project: Path) -> dict | None:
    """Read ``vers_res.inf`` metadata for ``project`` if present."""
    try:
        vr = parse_vers_res(project / VERS_RES_FILENAME)
    except (ValueError, OSError):
        return None
    if vr is None:
        return None
    return {
        'version': vr.get('version'),
        'release': vr.get('release'),
        'resolution': vr.get('resolution'),
    }


def scan(project: Path) -> list[dict]:
    """Every saved window with the screen resolution it was saved at and its size.

    When ``vers_res.inf`` is present in ``project``, attaches a non-breaking ``vers_res``
    metadata dict to each scanned window entry.
    """
    vers_res = project_resolution(project)
    result = []
    for entry in read_window_index(project):
        path = window_file(project, entry['number'])
        item: dict = {'window': entry['title'], 'file': path.name}
        if not path.is_file():
            item['error'] = 'window file missing'
        else:
            try:
                item.update(window_info(path))
            except (ValueError, OSError) as exc:
                item['error'] = str(exc)
        if vers_res is not None:
            item['vers_res'] = vers_res
        result.append(item)
    return result


def screen_size() -> list[int]:
    """Resolution of the primary screen, as WindowMaker (a DPI-unaware program) sees it."""
    import ctypes
    metrics = ctypes.windll.user32.GetSystemMetrics
    return [int(metrics(0)), int(metrics(1))]


def screen_resolution() -> list[int]:
    """Alias for :func:`screen_size` returning ``[width, height]``."""
    return screen_size()


def scaled(size: list[int], source: list[int], target: list[int]) -> list[int]:
    if source[0] <= 0 or source[1] <= 0:
        raise ValueError(f'Invalid source screen resolution (must be positive): {source}')
    if target[0] <= 0 or target[1] <= 0:
        raise ValueError(f'Invalid target screen resolution (must be positive): {target}')
    return [max(1, round(size[0] * target[0] / source[0])), max(1, round(size[1] * target[1] / source[1]))]


# ------------------------------------------------------------------ 100% offline .win rescaler


def _parse_win_stream(data: bytes) -> list[_TlvChunk | _RawBlobChunk]:
    """Parse a full ``.win`` binary stream losslessly, including inline DIB and GOT blobs.

    Handles both verified inline binary escapes from real InTouch 2012 & 2017 ``.win`` files:
    1. Inline DIB immediately following ``rid == 0x00D0`` (length given by ``<I`` payload).
    2. Inline Wizard/OCX/Control GOT blob (``[0xABCD1235: u32][size: u32][payload]``)
       immediately following ``rid == 0x00E2``.
    """
    size = len(data)
    if size < 12:
        raise ValueError('Not a WindowMaker window file (file too short)')
    chunks: list[_TlvChunk | _RawBlobChunk] = []
    pos = 0
    while pos < size:
        if pos + 12 > size:
            raise ValueError(f'Truncated TLV record at offset {pos}')
        total, rid, count = struct.unpack_from('<III', data, pos)
        if total < 12 or pos + total > size:
            raise ValueError(f'Malformed TLV record at offset {pos} (rid=0x{rid:X}, total={total})')
        raw = data[pos:pos + total]
        payload_len: int | None = None
        inner_rid: int | None = None
        if count == 1 and total >= 20:
            ilen, irid = struct.unpack_from('<II', raw, 12)
            if 20 + ilen <= total:
                payload_len = ilen
                inner_rid = irid
        chunks.append(_TlvChunk(
            rid=rid,
            count=count,
            raw=raw,
            payload_len=payload_len,
            inner_rid=inner_rid,
            offset=pos,
        ))
        pos += total

        if rid == RID_INLINE_DIB_LEN and count == 1 and inner_rid == rid and payload_len == 4:
            dib_len = struct.unpack_from('<I', raw, 20)[0]
            if pos + dib_len > size:
                raise ValueError(f'Truncated inline DIB blob at offset {pos} (expected {dib_len} bytes)')
            if dib_len > 0:
                chunks.append(_RawBlobChunk(kind='dib', raw=data[pos:pos + dib_len], offset=pos))
                pos += dib_len
        elif rid == RID_GOT_TYPE and pos + 4 <= size:
            magic = struct.unpack_from('<I', data, pos)[0]
            if magic == GOT_BLOB_MAGIC:
                if pos + 8 > size:
                    raise ValueError(f'Truncated inline GOT blob header at offset {pos}')
                got_payload_size = struct.unpack_from('<I', data, pos + 4)[0]
                blob_total = 8 + got_payload_size
                if pos + blob_total > size:
                    raise ValueError(f'Truncated inline GOT blob at offset {pos} (expected {blob_total} bytes)')
                chunks.append(_RawBlobChunk(kind='got', raw=data[pos:pos + blob_total], offset=pos))
                pos += blob_total
    return chunks


def _rewrite_fixed_payload(raw: bytes, new_payload: bytes) -> bytes:
    """Replace a fixed-length ``count == 1`` TLV payload while keeping header & padding verbatim."""
    return raw[:20] + new_payload + raw[20 + len(new_payload):]


def _scale_logfont_height(lf_height: int, sy: float) -> int:
    """Scale signed Win32 ``LOGFONTA.lfHeight`` by ``sy``, preserving sign and ``|h| >= 1``."""
    if lf_height == 0:
        return 0
    mag = max(1, round(abs(lf_height) * sy))
    return -mag if lf_height < 0 else mag


def _scaled_controls(doc: winobjects.WinDocument, sx: float, sy: float) -> dict[int, bytes]:
    updates = {}
    for obj in doc.walk_objects():
        if obj.object_type_id not in (18, 21) or obj.raw_bbox is None:
            continue
        before = obj.raw_bbox
        after = tuple(round(v * factor) for v, factor in zip(before, (sx, sy, sx, sy)))
        for blob in obj.blobs:
            if blob.kind == 'got':
                updates[blob.offset] = winobjects.sync_got_bounds(blob.raw, before, after)
    return updates


def rescale_win_bytes(data: bytes, target_width: int, target_height: int) -> tuple[bytes, dict]:
    """Losslessly rescale an InTouch ``.win`` binary payload offline to ``(target_width, target_height)``.

    Preserves every non-geometric TLV record (GOT data except mirrored RECT16, ``0x00D0`` inline
    DIBs, 2017 ArchestrA ``0x01A2`` symbols, ``0x802B/C/D`` compiled bytecode, ``0x8004`` links,
    and unknown vendor records) **byte-for-byte**.

    When the source screen resolution already equals ``(target_width, target_height)``, returns
    the exact input ``bytes`` object unchanged (byte-for-byte no-op).
    """
    target_width = _validate_positive_int(target_width, 'target_width')
    target_height = _validate_positive_int(target_height, 'target_height')
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError('data must be a bytes-like object')
    buf = data if isinstance(data, bytes) else bytes(data)

    chunks = _parse_win_stream(buf)

    # First pass over header records (before the object section) to extract source screen & window geometry.
    hdr_vals: dict[int, int] = {}
    for chunk in chunks:
        if isinstance(chunk, _RawBlobChunk):
            continue
        if chunk.rid in OBJECT_START_RIDS:
            break
        if chunk.count == 1 and chunk.inner_rid == chunk.rid and chunk.payload_len == 4:
            hdr_vals.setdefault(chunk.rid, struct.unpack_from('<i', chunk.raw, 20)[0])

    missing = WANTED - hdr_vals.keys()
    if missing:
        raise ValueError(f'Window file header lacks records {sorted(missing)}')

    src_w = hdr_vals[RID_SCREEN_WIDTH]
    src_h = hdr_vals[RID_SCREEN_HEIGHT]
    if src_w <= 0 or src_h <= 0:
        raise ValueError(f'Invalid source screen resolution (must be positive): [{src_w}, {src_h}]')

    win_w = hdr_vals[RID_WINDOW_WIDTH]
    win_h = hdr_vals[RID_WINDOW_HEIGHT]
    win_x = hdr_vals.get(RID_WINDOW_X)
    win_y = hdr_vals.get(RID_WINDOW_Y)

    dib_count = sum(1 for c in chunks if isinstance(c, _RawBlobChunk) and c.kind == 'dib')
    got_count = sum(1 for c in chunks if isinstance(c, _RawBlobChunk) and c.kind == 'got')
    tlv_count = sum(1 for c in chunks if isinstance(c, _TlvChunk))

    if src_w == target_width and src_h == target_height:
        info = {
            'changed': False,
            'source_screen': [src_w, src_h],
            'target_screen': [target_width, target_height],
            'size_before': [win_w, win_h],
            'size_after': [win_w, win_h],
            'position_before': [win_x, win_y] if (win_x is not None and win_y is not None) else None,
            'position_after': [win_x, win_y] if (win_x is not None and win_y is not None) else None,
            'scale_x': 1.0,
            'scale_y': 1.0,
            'records_total': tlv_count,
            'records_scaled': 0,
            'scaled_counts': {'header': 0, 'bbox': 0, 'points': 0, 'roundrect': 0, 'fonts': 0},
            'inline_dibs': dib_count,
            'inline_gots': got_count,
        }
        return buf, info

    sx = target_width / src_w
    sy = target_height / src_h
    controls = _scaled_controls(winobjects.parse_win(buf), sx, sy) if got_count else {}

    out_parts: list[bytes] = []
    in_objects = False
    current_obj_type: int | None = None
    scaled_counts = {'header': 0, 'bbox': 0, 'points': 0, 'roundrect': 0, 'fonts': 0}
    new_win_w = max(1, round(win_w * sx))
    new_win_h = max(1, round(win_h * sy))
    new_win_x = round(win_x * sx) if win_x is not None else None
    new_win_y = round(win_y * sy) if win_y is not None else None

    for chunk in chunks:
        if isinstance(chunk, _RawBlobChunk):
            out_parts.append(controls.get(chunk.offset, chunk.raw))
            continue

        rid = chunk.rid
        if rid in OBJECT_START_RIDS:
            in_objects = True
            current_obj_type = None

        raw = chunk.raw
        is_leaf = chunk.count == 1 and chunk.inner_rid == rid and chunk.payload_len is not None
        plen = chunk.payload_len

        if not in_objects:
            if is_leaf and plen == 4:
                if rid == RID_SCREEN_WIDTH:
                    out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', target_width)))
                    scaled_counts['header'] += 1
                    continue
                if rid == RID_SCREEN_HEIGHT:
                    out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', target_height)))
                    scaled_counts['header'] += 1
                    continue
                if rid == RID_WINDOW_WIDTH:
                    val = struct.unpack_from('<i', raw, 20)[0]
                    out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', max(1, round(val * sx)))))
                    scaled_counts['header'] += 1
                    continue
                if rid == RID_WINDOW_HEIGHT:
                    val = struct.unpack_from('<i', raw, 20)[0]
                    out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', max(1, round(val * sy)))))
                    scaled_counts['header'] += 1
                    continue
                if rid == RID_WINDOW_X:
                    val = struct.unpack_from('<i', raw, 20)[0]
                    out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', round(val * sx))))
                    scaled_counts['header'] += 1
                    continue
                if rid == RID_WINDOW_Y:
                    val = struct.unpack_from('<i', raw, 20)[0]
                    out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', round(val * sy))))
                    scaled_counts['header'] += 1
                    continue
            out_parts.append(raw)
            continue

        # Inside object section: scale geometric & LOGFONTA records only; preserve everything else verbatim.
        if is_leaf:
            if rid == 0x002D and plen == 4:
                current_obj_type = struct.unpack_from('<i', raw, 20)[0]
                out_parts.append(raw)
                continue
            if rid in (RID_BBOX, winobjects.RID_WIZARD_BBOX) and plen == 16:
                left, top, right, bottom = struct.unpack_from('<4i', raw, 20)
                new_payload = struct.pack(
                    '<4i',
                    round(left * sx),
                    round(top * sy),
                    round(right * sx),
                    round(bottom * sy),
                )
                out_parts.append(_rewrite_fixed_payload(raw, new_payload))
                scaled_counts['bbox'] += 1
                continue
            if rid in (RID_ANCHOR, RID_ENDPOINT, RID_POLY_POINT) and plen == 8:
                # ArchestrA Embedded Symbols (object_type 24) store native design size in 0x38/0x39,
                # not screen coordinates; leave them verbatim.
                if current_obj_type == 24 and rid in (RID_ANCHOR, RID_ENDPOINT):
                    out_parts.append(raw)
                    continue
                px, py = struct.unpack_from('<2i', raw, 20)
                new_payload = struct.pack('<2i', round(px * sx), round(py * sy))
                out_parts.append(_rewrite_fixed_payload(raw, new_payload))
                scaled_counts['points'] += 1
                continue
            if rid == RID_ROUNDRECT_RX and plen == 4:
                rx = struct.unpack_from('<i', raw, 20)[0]
                out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', round(rx * sx))))
                scaled_counts['roundrect'] += 1
                continue
            if rid == RID_ROUNDRECT_RY and plen == 4:
                ry = struct.unpack_from('<i', raw, 20)[0]
                out_parts.append(_rewrite_fixed_payload(raw, struct.pack('<i', round(ry * sy))))
                scaled_counts['roundrect'] += 1
                continue
            if rid in (RID_LOGFONT, RID_BUTTON_LOGFONT) and plen == LOGFONTA_SIZE:
                lf_height, lf_width = struct.unpack_from('<ii', raw, 20)
                new_lf_height = _scale_logfont_height(lf_height, sy)
                if lf_width != 0:
                    new_lf_width = _scale_logfont_height(lf_width, sx)
                else:
                    new_lf_width = 0
                new_payload = struct.pack('<ii', new_lf_height, new_lf_width) + raw[28:20 + LOGFONTA_SIZE]
                out_parts.append(_rewrite_fixed_payload(raw, new_payload))
                scaled_counts['fonts'] += 1
                continue

        out_parts.append(raw)

    result_bytes = b''.join(out_parts)
    info = {
        'changed': True,
        'source_screen': [src_w, src_h],
        'target_screen': [target_width, target_height],
        'size_before': [win_w, win_h],
        'size_after': [new_win_w, new_win_h],
        'position_before': [win_x, win_y] if (win_x is not None and win_y is not None) else None,
        'position_after': [new_win_x, new_win_y] if (new_win_x is not None and new_win_y is not None) else None,
        'scale_x': sx,
        'scale_y': sy,
        'records_total': tlv_count,
        'records_scaled': sum(scaled_counts.values()),
        'scaled_counts': scaled_counts,
        'inline_dibs': dib_count,
        'inline_gots': got_count,
    }
    return result_bytes, info


def _expected_window_hash(doc: winobjects.WinDocument, target: list[int]) -> str:
    """Allow only known geometry fields to change at their original offsets.

    Walk the object tree independently of the streaming converter. The result pins
    every other byte, including order, scripts, links, unknown fields and padding.
    """
    raw = bytearray(doc.to_bytes())
    meta = doc.header_metadata()
    sx, sy = target[0] / meta['screen_width'], target[1] / meta['screen_height']
    for r in doc.header_records:
        if r.rid in (RID_SCREEN_WIDTH, RID_SCREEN_HEIGHT):
            struct.pack_into('<i', raw, r.offset + 20, target[int(r.rid == RID_SCREEN_HEIGHT)])
        elif r.rid in (RID_WINDOW_X, RID_WINDOW_Y, RID_WINDOW_WIDTH, RID_WINDOW_HEIGHT):
            factor = sx if r.rid in (RID_WINDOW_X, RID_WINDOW_WIDTH) else sy
            value = round(tlv.decode_i32(r.payload) * factor)
            if r.rid in (RID_WINDOW_WIDTH, RID_WINDOW_HEIGHT):
                value = max(1, value)
            struct.pack_into('<i', raw, r.offset + 20, value)
    for obj in doc.walk_objects():
        for r in obj.records:
            if r.rid in (RID_BBOX, winobjects.RID_WIZARD_BBOX):
                scales = (sx, sy, sx, sy)
            elif r.rid == RID_POLY_POINT or (r.rid in (RID_ANCHOR, RID_ENDPOINT) and obj.object_type_id != 24):
                scales = (sx, sy)
            elif r.rid in (RID_ROUNDRECT_RX, RID_ROUNDRECT_RY):
                scales = (sx if r.rid == RID_ROUNDRECT_RX else sy,)
            elif r.rid in (RID_LOGFONT, RID_BUTTON_LOGFONT) and len(r.payload) == LOGFONTA_SIZE:
                height, width = struct.unpack_from('<ii', r.payload)
                struct.pack_into('<ii', raw, r.offset + 20, _scale_logfont_height(height, sy),
                                 _scale_logfont_height(width, sx))
                continue
            else:
                continue
            fmt = f'<{len(scales)}i'
            if len(r.payload) != struct.calcsize(fmt):
                raise ValueError(f'Unexpected geometry at offset {r.offset} in {doc.title}')
            values = struct.unpack(fmt, r.payload)
            struct.pack_into(fmt, raw, r.offset + 20, *(round(x * f) for x, f in zip(values, scales)))
        if obj.object_type_id in (18, 21) and obj.raw_bbox:
            for blob in obj.blobs:
                pos = 8 + winobjects.GOT_RECT16_OFFSET
                if blob.kind != 'got' or len(blob.raw) < pos + 8:
                    continue
                if struct.unpack_from('<4h', blob.raw, pos) == obj.raw_bbox:
                    rect = tuple(round(v * f) for v, f in zip(obj.raw_bbox, (sx, sy, sx, sy)))
                    if any(not -32768 <= v <= 32767 for v in rect):
                        raise ValueError(f'GOT RECT16 outside signed 16-bit range in {doc.title}')
                    struct.pack_into('<4h', raw, blob.offset + pos, *rect)
    return hashlib.sha256(raw).hexdigest()


def expected_hashes(app: Path, review: list[dict], target: list[int]) -> dict[str, str]:
    expected = {}
    for row in review:
        doc = winobjects.checked_window(app / row['file'], row['window'])
        expected[row['file']] = _expected_window_hash(doc, target)
    if (app / 'vers_res.inf').is_file():
        preview, _ = plan_vers_res_resolution(app, *target)
        if parse_vers_res_bytes(preview).get('resolution') != target:
            raise ValueError('Could not verify target resolution in vers_res.inf')
        expected['vers_res.inf'] = hashlib.sha256(preview).hexdigest()
    return expected


# ------------------------------------------------------------------ vers_res.inf updater


def update_vers_res_file(app: Path, target_width: int, target_height: int) -> bool:
    """Update ``vers_res.inf`` screen resolution atomically via :func:`project_meta.update_vers_res_resolution`.

    * For real 22-byte binary ``vers_res.inf`` (``<HHIHIII``): updates only ``screen_width`` and
      ``screen_height`` at bytes ``0..4``, preserving ``format_version`` (bytes ``4..8``) and OS
      metadata (bytes ``8..22``) byte-for-byte.
    * For text ``vers_res.inf`` variants: updates width and height while preserving original BOM,
      encoding, version lines, and line endings.
    * Returns ``True`` if ``vers_res.inf`` was modified on disk, or ``False`` if absent,
      already at ``(target_width, target_height)``, or an unrecognized binary format.
    """
    target_width = _validate_positive_int(target_width, 'target_width')
    target_height = _validate_positive_int(target_height, 'target_height')
    try:
        result = update_vers_res_resolution(
            Path(app),
            target_width,
            target_height,
            strict_bounds=False,
        )
    except FileNotFoundError:
        return False
    except ValueError as exc:
        if 'uint16' in str(exc):
            raise
        return False
    return bool(result['changed'])


# ------------------------------------------------------------------ planning, conversion, verification


def _select_windows(scanned: list[dict], only: list[str] | None) -> list[dict]:
    by_title = {w['window'].casefold(): w for w in scanned}
    if only is not None:
        if not isinstance(only, list) or not only or not all(isinstance(t, str) for t in only):
            raise ValueError('windows must be a non-empty list of window titles')
        unknown = [t for t in only if t.casefold() not in by_title]
        if unknown:
            raise ValueError(f'Unknown windows: {unknown}')
        if len({t.casefold() for t in only}) != len(only):
            raise ValueError('A window is listed twice')
        chosen = [by_title[t.casefold()] for t in only]
    else:
        chosen = scanned
    broken = [w for w in chosen if 'error' in w]
    if broken:
        raise ValueError(f'Cannot read the resolution of {[(w["window"], w["error"]) for w in broken]}')
    return chosen


def _build_review(scanned: list[dict], target_list: list[int], only: list[str] | None) -> list[dict]:
    chosen = _select_windows(scanned, only)
    review = []
    for w in chosen:
        if w['screen'] == target_list:
            continue
        review.append({
            'window': w['window'],
            'file': w['file'],
            'saved_at': w['screen'],
            'size_before': w['size'],
            'converted_to': target_list,
            'size_expected': scaled(w['size'], w['screen'], target_list),
            'execution_mode': 'offline',
        })
    return review


def _looks_like_resolution(value: object) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
    )


def plan(
    windows_or_app: list[dict] | Path | str,
    target: Sequence[int] | list[str] | None = None,
    only: list[str] | Sequence[int] | None = None,
    *,
    windows: list[str] | None = None,
) -> list[dict] | dict:
    """Plan offline resolution conversion to any target resolution.

    Supports both calling conventions for 100% backwards compatibility:

    * ``plan(scanned_windows, target=None, only=None)`` -> ``list[dict]`` (each entry includes
      ``'execution_mode': 'offline'``). When ``target`` is omitted, falls back to
      :func:`screen_resolution`.
    * ``plan(app_path, windows=..., target=...)`` -> ``dict`` containing
      ``{'target': [w, h], 'execution_mode': 'offline', 'review': [...]}``.
    """
    if isinstance(windows_or_app, (Path, str)):
        if only is not None and windows is not None:
            raise ValueError('Specify only one of windows or only')
        if windows is not None:
            selected_only: list[str] | None = windows
            raw_target = target
        elif target is not None and only is not None:
            if not _looks_like_resolution(target) and _looks_like_resolution(only):
                selected_only = target  # type: ignore[assignment]
                raw_target = only       # type: ignore[assignment]
            else:
                raw_target = target
                selected_only = only    # type: ignore[assignment]
        elif target is not None and isinstance(target, list) and target and all(isinstance(x, str) for x in target):
            selected_only = target
            raw_target = None
        else:
            raw_target = target
            selected_only = only        # type: ignore[assignment]

        target_list = _normalize_resolution(
            screen_resolution() if raw_target is None else raw_target,  # type: ignore[arg-type]
        )
        scanned = scan(Path(windows_or_app))
        review = _build_review(scanned, target_list, selected_only)
        return {
            'target': target_list,
            'execution_mode': 'offline',
            'review': review,
        }

    # Backwards-compatible list[dict] signature: plan(scanned_windows, target=None, only=None)
    if only is not None and windows is not None:
        raise ValueError('Specify only one of windows or only')
    selected_only = windows if windows is not None else only  # type: ignore[assignment]
    target_list = _normalize_resolution(
        screen_resolution() if target is None else target,  # type: ignore[arg-type]
    )
    return _build_review(windows_or_app, target_list, selected_only)


def convert_offline(
    app: Path,
    target: tuple[int, int] | Sequence[int],
    windows: list[str] | None = None,
) -> dict:
    """Rescale targeted (or all mismatched) ``.win`` files in ``app`` 100% offline.

    Atomically rewrites each mismatched ``.win`` file, removes stale ``winNNNNN.wvw``,
    ``winNNNNN.bmp``, ``winNNNNN.wbk``, ``winNNNNN.hed``, and ``windowcache.inf`` caches
    via :func:`winfiles.invalidate_window_caches`, and updates ``vers_res.inf`` if present.
    """
    app_path = Path(app)
    target_list = _normalize_resolution(target)
    target_w, target_h = target_list

    scanned = scan(app_path)
    chosen = _select_windows(scanned, windows)

    converted: list[dict] = []
    skipped: list[dict] = []
    removed_caches: list[str] = []
    seen_caches: set[str] = set()

    def _record_caches(names: Iterable[str]) -> None:
        for name in names:
            cf = name.casefold()
            if cf not in seen_caches:
                seen_caches.add(cf)
                removed_caches.append(name)

    for entry in chosen:
        if entry['screen'] == target_list:
            skipped.append({
                'window': entry['window'],
                'file': entry['file'],
                'screen': entry['screen'],
                'size': entry['size'],
                'reason': 'already at target resolution',
            })
            continue

        win_path = app_path / entry['file']
        original_bytes = win_path.read_bytes()
        rescaled_bytes, info = rescale_win_bytes(original_bytes, target_w, target_h)
        atomic_write_bytes(win_path, rescaled_bytes)
        match = winfiles.WIN_FILE_RE.fullmatch(entry['file'])
        win_num = int(match.group(1)) if match else None
        _record_caches(winfiles.invalidate_window_caches(app_path, win_num, delete_win=False))
        converted.append({
            'window': entry['window'],
            'file': entry['file'],
            'saved_at': info['source_screen'],
            'converted_to': info['target_screen'],
            'size_before': info['size_before'],
            'size_after': info['size_after'],
            'position_before': info['position_before'],
            'position_after': info['position_after'],
            'records_scaled': info['records_scaled'],
        })

    vers_res_updated = update_vers_res_file(app_path, target_w, target_h)
    if vers_res_updated and not converted:
        _record_caches(winfiles.invalidate_window_caches(app_path, None, delete_win=False))

    return {
        'target': target_list,
        'converted': converted,
        'skipped': skipped,
        'removed_caches': removed_caches,
        'vers_res_updated': vers_res_updated,
    }


def size_matches(
    actual: list[int],
    expected: list[int],
    *,
    upscaling: bool = False,
    slack: int = TITLE_BAR_SLACK,
) -> bool:
    """Check whether ``actual`` matches ``expected`` allowing rounding and fixed title-bar slack.

    * When downscaling (``upscaling=False``), a fixed title bar makes a popup taller than the
      pure ratio: ``-TOLERANCE <= actual_h - expected_h <= slack``.
    * When upscaling (``upscaling=True``), a fixed title bar makes a popup shorter than the
      pure ratio: ``-slack <= actual_h - expected_h <= TOLERANCE``.
    """
    width_ok = abs(actual[0] - expected[0]) <= TOLERANCE
    diff_y = actual[1] - expected[1]
    if upscaling:
        height_ok = -slack <= diff_y <= TOLERANCE
    else:
        height_ok = -TOLERANCE <= diff_y <= slack
    return width_ok and height_ok


def verify(review: list[dict] | dict, after: list[dict]) -> list[dict]:
    """Differences between the planned conversion and the saved ``.win`` files."""
    items = review['review'] if isinstance(review, dict) else review
    by_title = {w['window'].casefold(): w for w in after}
    differences = []
    for item in items:
        now = by_title.get(item['window'].casefold())
        if now is None or 'error' in now:
            differences.append({'window': item['window'], 'problem': (now or {}).get('error', 'window missing')})
            continue
        if now['screen'] != item['converted_to']:
            differences.append({'window': item['window'], 'problem': 'still saved at another resolution',
                                'expected': item['converted_to'], 'actual': now['screen']})
            continue
        saved_at = item.get('saved_at') or [0, 0]
        converted_to = item['converted_to']
        upscaling = bool(saved_at[1] > 0 and converted_to[1] > saved_at[1])
        slack = TITLE_BAR_SLACK
        if upscaling:
            ratio_y = converted_to[1] / saved_at[1]
            slack = max(TITLE_BAR_SLACK, round(TITLE_BAR_HEIGHT * (ratio_y - 1)) + TOLERANCE)
        if not size_matches(now['size'], item['size_expected'], upscaling=upscaling, slack=slack):
            differences.append({'window': item['window'], 'problem': 'window size not scaled as expected',
                                'expected': item['size_expected'], 'actual': now['size']})
    return differences
