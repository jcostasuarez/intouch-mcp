"""Pure-Python offline window file (``.win``) and index (``ww_wdws.ndx``) engine.

Supports InTouch 2012 (10.5 / 10.6) and InTouch 2017 (17.x) working copies with zero
WindowMaker / Win32 / UAC invocations:

* Lossless ``ww_wdws.ndx`` reader & atomic writer preserving original BOM/encoding
  (CP1252, UTF-8-SIG, UTF-16LE, UTF-16BE) and line endings (CRLF default).
* Lossless ``.win`` header editor built on :mod:`windowsmaker_mcp.tlv` that preserves
  every untouched header record (including ``0x802B``/``0x802C``/``0x802D`` bytecode)
  and everything from the object section marker (``0x2A`` / ``0x2C``) onward
  byte-for-byte (Wizards, ActiveX CLSIDs, ArchestrA/Industrial Graphics, object
  scripts, and unknown vendor records).
* Stale derived-file & cache invalidation (``.wvw``, ``.bmp``, ``.wbk``, ``.hed``,
  ``windowcache.inf``).
* High-level offline mutations: ``delete_window``, ``rename_window``,
  ``duplicate_window``, ``update_window_properties``, and batched
  ``apply_offline_window_ops``.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import os
from pathlib import Path
import re
import stat
import struct

from .common import (
    atomic_write_bytes,
    check_window_name,
    colorref_to_hex,
    parse_colorref as _parse_colorref_int,
)
from .project_meta import decode_text_with_encoding, encode_text_with_encoding
from . import tlv

# Verified .win header TLV record IDs (aligned with binscripts.py & resolution.py).
RID_TITLE = 0x13             # 19: window title string
RID_COMMENT = 0x14           # 20: window comment string
RID_BG_COLOR = 0x17          # 23: Win32 COLORREF (<I: R, G, B, 0x00)
RID_WINDOW_TYPE = 0x1E       # 30: window type (<i: 40=Overlay, 41=Replace, 42=Popup)
RID_WIDTH = 0x21             # 33: window width (<i)
RID_HEIGHT = 0x22            # 34: window height (<i)
RID_WHILE_SHOWING_MS = 0xFC  # 252: While Showing script frequency in ms (<i, InTouch 10.5/2012)
RID_WHILE_SHOWING_MS_V17 = 0xFF  # 255: While Showing script frequency in ms (<i, InTouch 2017/17.3)
RID_WHILE_SHOWING_MS_ALL = frozenset({RID_WHILE_SHOWING_MS, RID_WHILE_SHOWING_MS_V17})

WINDOW_TYPE_TO_CODE: dict[str, int] = {'Overlay': 40, 'Replace': 41, 'Popup': 42}
CODE_TO_WINDOW_TYPE: dict[int, str] = {code: name for name, code in WINDOW_TYPE_TO_CODE.items()}

ALLOWED_PROPERTY_KEYS = frozenset({
    'comment', 'bg_color', 'width', 'height', 'while_showing_ms', 'window_type',
})
ALLOWED_HEADER_KEYS = ALLOWED_PROPERTY_KEYS | {'title'}
ALLOWED_ACTIONS = frozenset({'delete', 'rename', 'duplicate', 'update_properties'})

MAX_COMMENT_LEN = 255
MIN_DIMENSION = 1
MAX_DIMENSION = 10_000
MIN_WHILE_SHOWING_MS = 0
MAX_WHILE_SHOWING_MS = 3_600_000
MAX_WINDOW_NUMBER = 99_999

INDEX_FILE_NAME = 'ww_wdws.ndx'
WINDOW_CACHE_FILE = 'windowcache.inf'
DERIVED_EXTENSIONS = ('.wvw', '.bmp', '.wbk', '.hed')

_INDEX_LINE_RE = re.compile(r'\s*(\d+)\s+(.+)')
WIN_FILE_RE = re.compile(r'win(\d+)\.win', re.IGNORECASE)
_WIN_FILE_RE = WIN_FILE_RE

# Backwards-compatible alias while un-owned callers migrate to common.atomic_write_bytes.
_atomic_write_bytes = atomic_write_bytes


# ------------------------------------------------------------------ atomic I/O & naming helpers


def window_file_name(number: int) -> str:
    """Return the canonical ``winNNNNN.win`` filename for positive window ``number``."""
    if not isinstance(number, int) or isinstance(number, bool) or not (1 <= number <= MAX_WINDOW_NUMBER):
        raise ValueError(f'Window number must be an integer between 1 and {MAX_WINDOW_NUMBER}: {number!r}')
    return f'win{number:05d}.win'


def window_file_path(app: Path, number: int) -> Path:
    """Return ``app / winNNNNN.win`` for positive window ``number``."""
    return Path(app) / window_file_name(number)


def validate_window_name(name: str, *, encoding: str | None = 'cp1252') -> str:
    """Validate an InTouch window title for offline operations via :func:`common.check_window_name`.

    Allows 1-32 CP1252 characters (including Spanish/European accents such as
    ``Navegación`` and ``Clasificación``) while rejecting control characters, quotes,
    path separators, wildcards, and edge whitespace. When ``encoding`` is provided
    (default ``'cp1252'``), also verifies that ``name`` can be encoded cleanly in that
    target encoding.
    """
    check_window_name(name, offline=True)
    if encoding is not None:
        try:
            encode_text_with_encoding(name, encoding)
        except UnicodeEncodeError:
            raise ValueError(
                f'Window name contains characters that cannot be encoded as {encoding}: {name!r}'
            ) from None
    return name


# ------------------------------------------------------------------ ww_wdws.ndx reader & writer


def _detect_newline(text: str) -> str:
    if '\r\n' in text:
        return '\r\n'
    if '\n' in text:
        return '\n'
    if '\r' in text:
        return '\r'
    return '\r\n'


def _normalize_entries(entries: Iterable[tuple[int, str] | dict]) -> list[tuple[int, str]]:
    result: list[tuple[int, str]] = []
    for item in entries:
        if isinstance(item, dict):
            num, title = item['number'], item['title']
        else:
            num, title = item
        if not isinstance(num, int) or isinstance(num, bool) or num < 1:
            raise ValueError(f'Invalid window number in index entry: {num!r}')
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f'Invalid window title in index entry: {title!r}')
        result.append((num, title))
    return result


def read_index_file(app: Path, *, strict: bool = False) -> tuple[list[tuple[int, str]], str, str]:
    """Read ``ww_wdws.ndx`` preserving original encoding/BOM and line ending style.

    Returns ``(entries, encoding, newline)`` where ``entries`` is a list of
    ``(number, title)`` pairs in file order matching :func:`common.read_window_index`.
    """
    index_path = Path(app) / INDEX_FILE_NAME
    if not index_path.is_file():
        return [], 'cp1252', '\r\n'
    raw = index_path.read_bytes()
    text, encoding = decode_text_with_encoding(raw, errors='strict' if strict else 'replace')
    newline = _detect_newline(text)
    entries: list[tuple[int, str]] = []
    numbers, titles = set(), set()
    for lineno, line in enumerate(text.splitlines(), 1):
        match = _INDEX_LINE_RE.fullmatch(line)
        if not match or not (title := match[2].strip()):
            if strict and line.strip():
                raise ValueError(f'Unrecognized ww_wdws.ndx row {lineno}')
            continue
        number = int(match[1])
        if strict:
            window_file_name(number)
            if number in numbers or title.casefold() in titles:
                raise ValueError(f'Duplicate window number or title in ww_wdws.ndx row {lineno}: {title}')
            if any(ord(c) < 32 for c in title):
                raise ValueError(f'Invalid window title in ww_wdws.ndx row {lineno}')
            numbers.add(number)
            titles.add(title.casefold())
        entries.append((number, title))
    return entries, encoding, newline


def write_index_file(
    app: Path,
    entries: Sequence[tuple[int, str]],
    encoding: str = 'cp1252',
    newline: str = '\r\n',
) -> Path:
    """Atomically write ``ww_wdws.ndx`` preserving ``encoding``/BOM and ``newline``."""
    norm = _normalize_entries(entries)
    if norm:
        text = newline.join(f'{num:5d} {title}' for num, title in norm) + newline
    else:
        text = ''
    try:
        payload = encode_text_with_encoding(text, encoding)
    except UnicodeEncodeError:
        raise ValueError(
            f'ww_wdws.ndx contains window titles that cannot be encoded as {encoding}'
        ) from None
    index_path = Path(app) / INDEX_FILE_NAME
    atomic_write_bytes(index_path, payload)
    return index_path


def next_window_number(
    entries: Iterable[tuple[int, str] | dict],
    app: Path | None = None,
) -> int:
    """Return the next unused positive window number, avoiding collisions with ``winNNNNN.win`` on disk."""
    used: set[int] = set()
    for item in entries:
        num = item['number'] if isinstance(item, dict) else item[0]
        if isinstance(num, int) and not isinstance(num, bool) and num > 0:
            used.add(num)
    if app is not None:
        app_path = Path(app)
        if app_path.is_dir():
            for child in app_path.iterdir():
                match = WIN_FILE_RE.fullmatch(child.name)
                if match:
                    num = int(match.group(1))
                    if num > 0:
                        used.add(num)
    candidate = max(used, default=0) + 1
    if candidate <= MAX_WINDOW_NUMBER:
        return candidate
    for num in range(1, MAX_WINDOW_NUMBER + 1):
        if num not in used:
            return num
    raise ValueError(f'No unused window numbers available in range 1..{MAX_WINDOW_NUMBER}')


# ------------------------------------------------------------------ typed property validators


def parse_colorref(value) -> tuple[int, str]:
    """Validate and convert ``bg_color`` to ``(colorref_u32, '#RRGGBB')``.

    Accepts:
    * ``'#RRGGBB'`` hex string
    * ``(r, g, b)`` tuple or list of ints in ``0..255``
    * non-negative Win32 ``COLORREF`` int ``0..0x00FFFFFF`` (``r | (g << 8) | (b << 16)``)
    """
    try:
        colorref = _parse_colorref_int(value)
    except ValueError as exc:
        raise ValueError(f'bg_color: {exc}') from None
    return colorref, colorref_to_hex(colorref)


def _validate_dimension(value, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not (MIN_DIMENSION <= value <= MAX_DIMENSION):
        raise ValueError(f'{name} must be an integer between {MIN_DIMENSION} and {MAX_DIMENSION}: {value!r}')
    return value


def _validate_while_showing_ms(value) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not (MIN_WHILE_SHOWING_MS <= value <= MAX_WHILE_SHOWING_MS)
    ):
        raise ValueError(
            f'while_showing_ms must be an integer between {MIN_WHILE_SHOWING_MS} and {MAX_WHILE_SHOWING_MS}: {value!r}'
        )
    return value


def _validate_comment(value) -> str:
    if not isinstance(value, str) or len(value) > MAX_COMMENT_LEN:
        raise ValueError(f'comment must be a string of at most {MAX_COMMENT_LEN} characters')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('comment cannot contain control characters')
    return value


def _validate_window_type(value) -> str:
    if not isinstance(value, str) or value not in WINDOW_TYPE_TO_CODE:
        raise ValueError(
            f'window_type must be one of {sorted(WINDOW_TYPE_TO_CODE)}: {value!r}'
        )
    return value


def _validate_properties_dict(properties: dict, *, allow_empty: bool = False) -> dict:
    if not isinstance(properties, dict):
        raise ValueError('properties must be a dict')
    if not allow_empty and not properties:
        raise ValueError('properties must contain at least one property')
    if 'title' in properties:
        raise ValueError("Cannot update 'title' via properties; use rename_window instead")
    unknown = sorted(set(properties) - ALLOWED_PROPERTY_KEYS)
    if unknown:
        raise ValueError(
            f'Unsupported window properties: {unknown}. Allowed: {sorted(ALLOWED_PROPERTY_KEYS)}'
        )
    normalized: dict = {}
    for key, val in properties.items():
        if key == 'comment':
            normalized[key] = _validate_comment(val)
        elif key == 'bg_color':
            _, hex_str = parse_colorref(val)
            normalized[key] = hex_str
        elif key == 'width':
            normalized[key] = _validate_dimension(val, 'width')
        elif key == 'height':
            normalized[key] = _validate_dimension(val, 'height')
        elif key == 'while_showing_ms':
            normalized[key] = _validate_while_showing_ms(val)
        elif key == 'window_type':
            normalized[key] = _validate_window_type(val)
    return normalized


# ------------------------------------------------------------------ lossless .win header engine


_DEFAULT_TEXT_STYLE: dict[str, str | bool] = {
    'encoding': 'cp1252',
    'bom': False,
    'nul_terminated': True,
}


def _detect_payload_text_style(payload: bytes) -> dict[str, str | bool] | None:
    """Detect TLV text style via :func:`tlv.detect_payload_text_style`, or ``None`` if empty/ambiguous."""
    if not payload or payload in (b'\x00', b'\x00\x00'):
        return None
    if len(payload) == 4 and payload[0] != 0 and payload[1:] == b'\x00\x00\x00':
        # Ambiguous between 1-char BOM-less UTF-16LE+NUL and 1-char CP1252+padding.
        return None
    return tlv.detect_payload_text_style(payload)


def _infer_header_text_style(header_records: Sequence[tlv.TlvRecord]) -> dict[str, str | bool]:
    """Infer default text style dict from existing header text records."""
    for target_rid in (RID_TITLE, RID_COMMENT, 0x8004):
        for rec in header_records:
            if rec.rid == target_rid and rec.count == 1 and rec.items:
                style = _detect_payload_text_style(rec.payload)
                if style is not None:
                    return style
    return dict(_DEFAULT_TEXT_STYLE)


def _encode_header_text(
    text: str,
    *,
    existing_payload: bytes | None,
    default_style: dict[str, str | bool],
    field_name: str,
) -> bytes:
    style = _detect_payload_text_style(existing_payload) if existing_payload is not None else None
    resolved = style if style is not None else default_style
    try:
        return tlv.encode_matching_tlv_text(text, resolved)
    except UnicodeEncodeError:
        encoding = resolved.get('encoding', 'cp1252')
        raise ValueError(
            f'{field_name} contains characters that cannot be encoded as {encoding}: {text!r}'
        ) from None


def split_win_header(data: bytes) -> tuple[list[tlv.TlvRecord], bytes]:
    """Split a ``.win`` file into ``(header_records, tail_bytes)`` losslessly.

    ``tail_bytes`` begins at the first object section marker (``0x2A`` / ``0x2C``),
    the ``(rid=0, count=0)`` sentinel, or any trailing bytes, so
    ``tlv.serialize(header_records) + tail_bytes == data`` always holds byte-for-byte.
    """
    if len(data) < 12:
        raise ValueError('Invalid .win file: header too short')
    header_records = list(
        tlv.iter_records(
            data,
            stop_rids=tlv.OBJECT_SECTION_RIDS,
            stop_at_sentinel=True,
            strict=False,
        )
    )
    if header_records and header_records[-1].rid == 0 and header_records[-1].count == 0:
        sentinel = header_records.pop()
        header_end = sentinel.offset
    elif header_records:
        last = header_records[-1]
        header_end = last.offset + last.total_size
    else:
        _, first_rid, _ = struct.unpack_from('<III', data, 0)
        if first_rid not in tlv.OBJECT_SECTION_RIDS:
            raise ValueError('Invalid .win file: missing TLV header')
        header_end = 0
    return header_records, data[header_end:]


def _find_header_record_index(
    header_records: Sequence[tlv.TlvRecord],
    rid: int,
    *,
    prefer_last: bool = False,
    allow_empty_marker: bool = False,
) -> int | None:
    indices = range(len(header_records) - 1, -1, -1) if prefer_last else range(len(header_records))
    for idx in indices:
        rec = header_records[idx]
        if rec.rid == rid and rec.count == 1 and len(rec.items) == 1:
            return idx
    if allow_empty_marker:
        for idx in indices:
            rec = header_records[idx]
            if rec.rid == rid and rec.count == 0 and len(rec.raw) == 12:
                return idx
    return None


def read_win_header_bytes(data: bytes) -> dict:
    """Read editable header properties and detected text encoding from ``.win`` bytes."""
    header_records, _ = split_win_header(data)
    style = _infer_header_text_style(header_records)
    info: dict = {
        'title': None,
        'comment': '',
        'bg_color': None,
        'window_type': None,
        'width': None,
        'height': None,
        'while_showing_ms': None,
        'encoding': style['encoding'],
        'bom': style['bom'],
    }
    for rec in header_records:
        if rec.rid == RID_TITLE and (rec.count > 0 or info['title'] is None):
            info['title'] = tlv.decode_tlv_text(rec.payload)
        elif rec.rid == RID_COMMENT:
            info['comment'] = tlv.decode_tlv_text(rec.payload)
        elif rec.rid == RID_BG_COLOR and len(rec.payload) >= 3:
            info['bg_color'] = colorref_to_hex(
                rec.payload[0] | (rec.payload[1] << 8) | (rec.payload[2] << 16)
            )
        elif rec.rid == RID_WINDOW_TYPE and info['window_type'] is None:
            info['window_type'] = CODE_TO_WINDOW_TYPE.get(tlv.decode_i32(rec.payload))
        elif rec.rid == RID_WIDTH and info['width'] is None:
            info['width'] = tlv.decode_i32(rec.payload)
        elif rec.rid == RID_HEIGHT and info['height'] is None:
            info['height'] = tlv.decode_i32(rec.payload)
        elif rec.rid in RID_WHILE_SHOWING_MS_ALL:
            info['while_showing_ms'] = tlv.decode_i32(rec.payload)
    return info


def edit_win_header_bytes(data: bytes, updates: dict) -> bytes:
    """Update header TLV properties in ``data`` preserving all other records byte-for-byte.

    Supported keys in ``updates``: ``title``, ``comment``, ``bg_color``, ``window_type``,
    ``width``, ``height``, ``while_showing_ms``. An empty or no-op ``updates`` returns
    ``data`` byte-for-byte identical.
    """
    if not isinstance(updates, dict):
        raise ValueError('updates must be a dict')
    unknown = sorted(set(updates) - ALLOWED_HEADER_KEYS)
    if unknown:
        raise ValueError(f'Unsupported .win header properties: {unknown}. Allowed: {sorted(ALLOWED_HEADER_KEYS)}')
    if not updates:
        # Still verify data is a valid .win TLV stream, then guarantee byte identity.
        split_win_header(data)
        return data

    header_records, tail_bytes = split_win_header(data)
    default_style = _infer_header_text_style(header_records)
    records = list(header_records)

    def _upsert(rid: int, payload: bytes, *, prefer_last: bool = False, allow_empty_marker: bool = False) -> None:
        idx = _find_header_record_index(
            records, rid, prefer_last=prefer_last, allow_empty_marker=allow_empty_marker
        )
        new_rec = tlv.build_record(rid, payload)
        if idx is not None:
            records[idx] = new_rec
        else:
            records.append(new_rec)

    if 'title' in updates:
        new_title = validate_window_name(updates['title'], encoding=None)
        idx = _find_header_record_index(records, RID_TITLE, prefer_last=True)
        existing_payload = records[idx].payload if idx is not None else None
        payload = _encode_header_text(
            new_title,
            existing_payload=existing_payload,
            default_style=default_style,
            field_name='title',
        )
        if idx is None or tlv.decode_tlv_text(records[idx].payload) != new_title:
            _upsert(RID_TITLE, payload, prefer_last=True)

    if 'comment' in updates:
        new_comment = _validate_comment(updates['comment'])
        idx = _find_header_record_index(records, RID_COMMENT, allow_empty_marker=True)
        existing_payload = records[idx].payload if (idx is not None and records[idx].count > 0) else None
        payload = _encode_header_text(
            new_comment,
            existing_payload=existing_payload,
            default_style=default_style,
            field_name='comment',
        )
        if idx is None or records[idx].count == 0 or tlv.decode_tlv_text(records[idx].payload) != new_comment:
            _upsert(RID_COMMENT, payload, allow_empty_marker=True)

    if 'bg_color' in updates:
        colorref, hex_color = parse_colorref(updates['bg_color'])
        idx = _find_header_record_index(records, RID_BG_COLOR)
        current_hex = (
            colorref_to_hex(
                records[idx].payload[0] | (records[idx].payload[1] << 8) | (records[idx].payload[2] << 16)
            )
            if (idx is not None and len(records[idx].payload) >= 3)
            else None
        )
        if idx is None or current_hex != hex_color:
            _upsert(RID_BG_COLOR, struct.pack('<I', colorref))

    if 'width' in updates:
        width = _validate_dimension(updates['width'], 'width')
        idx = _find_header_record_index(records, RID_WIDTH)
        if idx is None or tlv.decode_i32(records[idx].payload) != width:
            _upsert(RID_WIDTH, tlv.encode_i32(width))

    if 'height' in updates:
        height = _validate_dimension(updates['height'], 'height')
        idx = _find_header_record_index(records, RID_HEIGHT)
        if idx is None or tlv.decode_i32(records[idx].payload) != height:
            _upsert(RID_HEIGHT, tlv.encode_i32(height))

    if 'while_showing_ms' in updates:
        ms = _validate_while_showing_ms(updates['while_showing_ms'])
        idx = _find_header_record_index(records, RID_WHILE_SHOWING_MS_V17)
        target_rid = RID_WHILE_SHOWING_MS_V17
        if idx is None:
            idx = _find_header_record_index(records, RID_WHILE_SHOWING_MS)
            target_rid = RID_WHILE_SHOWING_MS
        if idx is None or tlv.decode_i32(records[idx].payload) != ms:
            _upsert(target_rid, tlv.encode_i32(ms))

    if 'window_type' in updates:
        win_type = _validate_window_type(updates['window_type'])
        code = WINDOW_TYPE_TO_CODE[win_type]
        idx = _find_header_record_index(records, RID_WINDOW_TYPE)
        if idx is None or tlv.decode_i32(records[idx].payload) != code:
            _upsert(RID_WINDOW_TYPE, tlv.encode_i32(code))

    return tlv.serialize(records) + tail_bytes


def edit_win_header(path: Path, updates: dict) -> bytes:
    """Read, losslessly update header properties, and atomically write ``path`` if changed."""
    target = Path(path)
    original = target.read_bytes()
    updated = edit_win_header_bytes(original, updates)
    if updated != original:
        atomic_write_bytes(target, updated)
    return updated


# ------------------------------------------------------------------ cache & derived-file invalidation


def _safe_unlink(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        path.unlink()
        return True
    except PermissionError:
        os.chmod(path, stat.S_IWRITE)
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def invalidate_window_caches(
    app: Path,
    number: int | None = None,
    delete_win: bool = False,
) -> list[str]:
    """Remove stale derived files for ``win{number:05d}`` and project ``windowcache.inf``.

    Always removes ``windowcache.inf`` if present; when ``number`` is provided, also removes
    ``.wvw``, ``.bmp``, ``.wbk``, and ``.hed`` for ``win{number:05d}``. When ``delete_win=True``,
    also deletes ``win{number:05d}.win`` itself. Returns a sorted list of removed relative filenames.
    """
    app_path = Path(app)
    targets: set[str] = {WINDOW_CACHE_FILE.casefold()}
    if number is not None:
        win_name = window_file_name(number)
        stem = win_name[:-4]  # winNNNNN
        targets.update(f'{stem}{ext}'.casefold() for ext in DERIVED_EXTENSIONS)
        if delete_win:
            targets.add(win_name.casefold())
    elif delete_win:
        raise ValueError('delete_win=True requires a window number')

    removed: list[str] = []
    if not app_path.is_dir():
        return removed
    for entry in sorted(app_path.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.casefold() in targets and _safe_unlink(entry):
            removed.append(entry.name)
    return removed


# ------------------------------------------------------------------ high-level offline mutations


def _find_entry(entries: Sequence[tuple[int, str]], title: str) -> tuple[int, int, str]:
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f'Window title must be a non-empty string: {title!r}')
    wanted = title.casefold()
    for idx, (num, existing_title) in enumerate(entries):
        if existing_title.casefold() == wanted:
            return idx, num, existing_title
    raise ValueError(f'Window not found in {INDEX_FILE_NAME}: {title!r}')


def delete_window(app: Path, title: str) -> dict:
    """Offline delete of a window: removes it from ``ww_wdws.ndx`` and deletes ``.win`` + caches."""
    app_path = Path(app)
    entries, encoding, newline = read_index_file(app_path, strict=True)
    idx, number, canonical_title = _find_entry(entries, title)
    win_name = window_file_name(number)

    updated_entries = list(entries)
    del updated_entries[idx]
    write_index_file(app_path, updated_entries, encoding=encoding, newline=newline)
    removed = invalidate_window_caches(app_path, number, delete_win=True)
    return {
        'action': 'delete',
        'window': canonical_title,
        'number': number,
        'file': win_name,
        'removed_files': removed,
        'removed_caches': [name for name in removed if name.casefold() != win_name.casefold()],
    }


def rename_window(app: Path, old_title: str, new_title: str) -> dict:
    """Offline rename of a window: updates ``.win`` ``0x13`` title, ``ww_wdws.ndx``, and clears caches."""
    app_path = Path(app)
    entries, encoding, newline = read_index_file(app_path, strict=True)
    idx, number, canonical_title = _find_entry(entries, old_title)
    validate_window_name(new_title, encoding=encoding)

    if any(t.casefold() == new_title.casefold() and i != idx for i, (_, t) in enumerate(entries)):
        raise ValueError(f'A window named {new_title!r} already exists')

    win_path = window_file_path(app_path, number)
    if not win_path.is_file():
        raise ValueError(f'Window file missing for {canonical_title!r}: {win_path.name}')

    original = win_path.read_bytes()
    updated = edit_win_header_bytes(original, {'title': new_title})
    if updated != original:
        atomic_write_bytes(win_path, updated)

    updated_entries = list(entries)
    updated_entries[idx] = (number, new_title)
    write_index_file(app_path, updated_entries, encoding=encoding, newline=newline)
    removed_caches = invalidate_window_caches(app_path, number, delete_win=False)
    return {
        'action': 'rename',
        'window': canonical_title,
        'new_name': new_title,
        'number': number,
        'file': win_path.name,
        'removed_caches': removed_caches,
    }


def duplicate_window(
    app: Path,
    source_title: str,
    new_title: str,
    properties: dict | None = None,
) -> dict:
    """Offline duplicate of an existing window to a new unused number with optional header overrides."""
    app_path = Path(app)
    entries, encoding, newline = read_index_file(app_path, strict=True)
    _, src_number, canonical_source = _find_entry(entries, source_title)
    validate_window_name(new_title, encoding=encoding)

    if any(t.casefold() == new_title.casefold() for _, t in entries):
        raise ValueError(f'A window named {new_title!r} already exists')

    norm_props = _validate_properties_dict(properties, allow_empty=True) if properties is not None else {}

    src_path = window_file_path(app_path, src_number)
    if not src_path.is_file():
        raise ValueError(f'Source window file missing for {canonical_source!r}: {src_path.name}')

    new_number = next_window_number(entries, app=app_path)
    new_path = window_file_path(app_path, new_number)

    header_updates = {'title': new_title, **(properties or {})}
    duplicated_bytes = edit_win_header_bytes(src_path.read_bytes(), header_updates)
    atomic_write_bytes(new_path, duplicated_bytes)

    updated_entries = [*entries, (new_number, new_title)]
    write_index_file(app_path, updated_entries, encoding=encoding, newline=newline)
    removed_caches = invalidate_window_caches(app_path, new_number, delete_win=False)
    return {
        'action': 'duplicate',
        'window': canonical_source,
        'new_name': new_title,
        'source_number': src_number,
        'source_file': src_path.name,
        'number': new_number,
        'file': new_path.name,
        'properties': norm_props,
        'removed_caches': removed_caches,
    }


def update_window_properties(app: Path, title: str, properties: dict) -> dict:
    """Offline update of ``.win`` header properties (``comment``, ``bg_color``, ``width``, ``height``, ``while_showing_ms``)."""
    app_path = Path(app)
    norm_props = _validate_properties_dict(properties, allow_empty=False)
    entries, _, _ = read_index_file(app_path, strict=True)
    _, number, canonical_title = _find_entry(entries, title)

    win_path = window_file_path(app_path, number)
    if not win_path.is_file():
        raise ValueError(f'Window file missing for {canonical_title!r}: {win_path.name}')

    original = win_path.read_bytes()
    updated = edit_win_header_bytes(original, properties)
    changed = updated != original
    if changed:
        atomic_write_bytes(win_path, updated)
    removed_caches = invalidate_window_caches(app_path, number, delete_win=False)
    return {
        'action': 'update_properties',
        'window': canonical_title,
        'number': number,
        'file': win_path.name,
        'properties': norm_props,
        'changed': changed,
        'removed_caches': removed_caches,
    }


# ------------------------------------------------------------------ batched execution


def _pick_alias(change: dict, canonical: str, aliases: tuple[str, ...]) -> tuple[str | None, set[str]]:
    present = [k for k in (canonical, *aliases) if k in change]
    if len(present) > 1:
        raise ValueError(f'Conflicting keys for {canonical!r}: {present}')
    if not present:
        return None, set()
    return change[present[0]], {present[0]}


def _normalize_change(change: dict) -> dict:
    if not isinstance(change, dict):
        raise ValueError(f'Each window change must be a dict: {change!r}')
    action, used_action_keys = _pick_alias(change, 'action', ('op',))
    if action not in ALLOWED_ACTIONS:
        raise ValueError(
            f'Invalid offline window action {action!r}. Use one of {sorted(ALLOWED_ACTIONS)}'
        )
    used = set(used_action_keys)

    if action == 'delete':
        window, keys = _pick_alias(change, 'window', ('title',))
        used |= keys
        extra = set(change) - used
        if window is None or extra:
            raise ValueError(f'Invalid delete change {change!r}; expected {{action: "delete", window}}')
        return {'action': 'delete', 'window': window}

    if action == 'rename':
        window, keys_w = _pick_alias(change, 'window', ('old_title', 'title'))
        new_name, keys_n = _pick_alias(change, 'new_name', ('new_title',))
        used |= keys_w | keys_n
        extra = set(change) - used
        if window is None or new_name is None or extra:
            raise ValueError(
                f'Invalid rename change {change!r}; expected {{action: "rename", window, new_name}}'
            )
        return {'action': 'rename', 'window': window, 'new_name': new_name}

    if action == 'duplicate':
        window, keys_w = _pick_alias(change, 'window', ('source', 'source_title'))
        new_name, keys_n = _pick_alias(change, 'new_name', ('new_title', 'title'))
        used |= keys_w | keys_n
        props = change.get('properties')
        if 'properties' in change:
            used.add('properties')
        extra = set(change) - used
        if window is None or new_name is None or extra:
            raise ValueError(
                f'Invalid duplicate change {change!r}; expected {{action: "duplicate", window, new_name, [properties]}}'
            )
        result = {'action': 'duplicate', 'window': window, 'new_name': new_name}
        if props is not None:
            result['properties'] = props
        return result

    # update_properties
    window, keys_w = _pick_alias(change, 'window', ('title',))
    used |= keys_w
    if 'properties' not in change:
        raise ValueError(
            f'Invalid update_properties change {change!r}; expected {{action: "update_properties", window, properties}}'
        )
    used.add('properties')
    extra = set(change) - used
    if window is None or extra:
        raise ValueError(
            f'Invalid update_properties change {change!r}; expected {{action: "update_properties", window, properties}}'
        )
    return {'action': 'update_properties', 'window': window, 'properties': change['properties']}


def _prevalidate_batch(app_path: Path, normalized: Sequence[dict]) -> None:
    """Validate an entire offline change batch in memory before mutating any file on disk."""
    entries, idx_encoding, _ = read_index_file(app_path, strict=True)
    # Map casefolded title -> (canonical_title, number_or_None_if_virtual, simulated_win_bytes_or_None)
    state: dict[str, list] = {}
    for num, title in entries:
        state[title.casefold()] = [title, num, None]

    def _load_bytes(key: str) -> bytes:
        slot = state[key]
        if slot[2] is None:
            win_path = window_file_path(app_path, slot[1])
            if not win_path.is_file():
                raise ValueError(f'Window file missing for {slot[0]!r}: {win_path.name}')
            slot[2] = win_path.read_bytes()
        return slot[2]

    for op in normalized:
        action = op['action']
        target = op['window']
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f'Window title must be a non-empty string: {target!r}')
        key = target.casefold()
        if key not in state:
            raise ValueError(f'Window not found in {INDEX_FILE_NAME}: {target!r}')

        if action == 'delete':
            del state[key]
        elif action == 'rename':
            new_name = validate_window_name(op['new_name'], encoding=idx_encoding)
            new_key = new_name.casefold()
            if new_key in state and new_key != key:
                raise ValueError(f'A window named {new_name!r} already exists')
            updated_bytes = edit_win_header_bytes(_load_bytes(key), {'title': new_name})
            _, num, _ = state.pop(key)
            state[new_key] = [new_name, num, updated_bytes]
        elif action == 'duplicate':
            new_name = validate_window_name(op['new_name'], encoding=idx_encoding)
            new_key = new_name.casefold()
            if new_key in state:
                raise ValueError(f'A window named {new_name!r} already exists')
            props = op.get('properties')
            if props is not None:
                _validate_properties_dict(props, allow_empty=True)
            dup_bytes = edit_win_header_bytes(_load_bytes(key), {'title': new_name, **(props or {})})
            state[new_key] = [new_name, None, dup_bytes]
        elif action == 'update_properties':
            _validate_properties_dict(op['properties'], allow_empty=False)
            updated_bytes = edit_win_header_bytes(_load_bytes(key), op['properties'])
            state[key][2] = updated_bytes


def apply_offline_window_ops(app: Path, changes: list[dict]) -> dict:
    """Execute a batch of offline window operations in order on working copy ``app``.

    Validates the entire batch before writing to disk so invalid batches never leave
    half-applied edits. Returns ``{'applied': [...], 'removed_caches': [...], 'index': {title: number}}``.
    """
    app_path = Path(app)
    if not isinstance(changes, list) or not changes:
        raise ValueError('changes must be a non-empty list of window operations')

    normalized = [_normalize_change(ch) for ch in changes]
    _prevalidate_batch(app_path, normalized)

    applied: list[dict] = []
    removed_caches: list[str] = []
    seen_caches: set[str] = set()

    for op in normalized:
        action = op['action']
        if action == 'delete':
            res = delete_window(app_path, op['window'])
        elif action == 'rename':
            res = rename_window(app_path, op['window'], op['new_name'])
        elif action == 'duplicate':
            res = duplicate_window(app_path, op['window'], op['new_name'], op.get('properties'))
        else:
            res = update_window_properties(app_path, op['window'], op['properties'])
        applied.append(res)
        for cache_name in res.get('removed_caches', ()):
            cf = cache_name.casefold()
            if cf not in seen_caches:
                seen_caches.add(cf)
                removed_caches.append(cache_name)

    final_entries, _, _ = read_index_file(app_path, strict=True)
    return {
        'applied': applied,
        'removed_caches': removed_caches,
        'index': {title: num for num, title in final_entries},
    }
