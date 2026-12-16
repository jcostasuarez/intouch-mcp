"""Read-only access to the script source stored in InTouch binary files (2012 10.5/10.6 & 2017 17.x).

Every script file (and the header of every ``.win``) is a sequence of little-endian TLV
records parsed via :mod:`windowsmaker_mcp.tlv`. Script records hold the source text as a
NUL-terminated CP1252 or UTF-16LE string; the compiled byte code that WindowViewer runs
sits in separate records (``0x802b``/``0x802c``/``0x802d``) and refers to tags by internal
index.

That is why this module never writes: changing the source without the vendor
compiler would leave stale byte code. Record meanings were mapped against
WindowMaker's own cross reference of a sample application (see docs in the
functions). Unknown records are ignored, never guessed at.
"""
from __future__ import annotations

from itertools import zip_longest
from pathlib import Path
import struct

from .common import colorref_to_hex, read_window_index
from . import tlv

COMPILED = {0x802B, 0x802C, 0x802D}
MAX_FILE = 8_000_000
MAX_WIN_HEADER = 8_000_000
WINDOW_TYPES = {40: 'Overlay', 41: 'Replace', 42: 'Popup'}


def flatten_record(rec: tlv.TlvRecord):
    """Yield ``(rid, payload)`` pairs for a single parsed TLV record (supporting multi-item & nested)."""
    if rec.items:
        for item in rec.items:
            yield item.rid, item.data
    elif rec.children:
        for child in rec.children:
            yield from flatten_record(child)
    else:
        yield rec.rid, b''


_flatten_record = flatten_record


def records(data: bytes):
    """Yield (record_id, payload) pairs; raise ValueError on a malformed file."""
    for rec in tlv.iter_records(data, stop_at_sentinel=True, strict=True):
        yield from flatten_record(rec)


def text(payload: bytes) -> str:
    return tlv.decode_tlv_text(payload)


def number(payload: bytes) -> int | None:
    return tlv.decode_i32(payload)


def load(path: Path) -> list[tuple[int, bytes]]:
    size = path.stat().st_size
    if size > MAX_FILE:
        raise ValueError(f'Script file too large: {path.name}')
    items: list[tuple[int, bytes]] = []
    stream = tlv.iter_records_from_file(path, stop_at_sentinel=True, strict=True)
    for rec in tlv.checked_stream(stream, size=size):
        if rec.rid in COMPILED:
            continue
        for rid, data in flatten_record(rec):
            if rid not in COMPILED:
                items.append((rid, data))
    return items


def first(items, rid, convert=text):
    return next((convert(data) for r, data in items if r == rid), None)


def condition(items) -> dict:
    # 0xef/0xf0 were matched to "On True"/"While True" and 0xed to "On False" via
    # WindowMaker's cross reference; 0xee (While False) is the remaining slot.
    return {'condition': first(items, 0xEC), 'comment': first(items, 0xEA) or '',
            'on_true': first(items, 0xEF) or '', 'while_true': first(items, 0xF0) or '',
            'on_false': first(items, 0xED) or '', 'while_false': first(items, 0xEE) or '',
            'while_true_ms': first(items, 0xF2, number), 'while_false_ms': first(items, 0xF1, number)}


def application(items) -> dict:
    return {'on_startup': first(items, 0x102) or '', 'while_running': first(items, 0x103) or '',
            'on_shutdown': first(items, 0x104) or '', 'while_running_ms': first(items, 0x105, number)}


def data_change(items) -> dict:
    return {'tag': first(items, 0x116), 'script': first(items, 0xF6) or ''}


ARG_TYPES = {1: 'Discrete', 2: 'Integer', 3: 'Real', 4: 'Message'}


def quickfunction(items) -> dict:
    names = [text(d) for r, d in items if r == 0x120]
    kinds = [number(d) for r, d in items if r == 0x121]
    arguments = [
        {
            'name': n if n is not None else f'arg_{idx}',
            'type': ARG_TYPES.get(k, f'unknown:{k}') if k is not None else 'unknown',
        }
        for idx, (n, k) in enumerate(zip_longest(names, kinds))
    ]
    return {'name': first(items, 0x11F), 'script': first(items, 0x11B) or '',
            'arguments': arguments,
            'asynchronous': bool(first(items, 0x122, number))}


def key(items) -> dict:
    # Slot order follows the editor (On Key Down, While Down, On Key Up); only
    # the first slot appears in the reference application.
    return {'key_code': first(items, 0x10A, number), 'modifier_records': [first(items, 0x10B, number), first(items, 0x10C, number)],
            'on_key_down': first(items, 0x10D) or '', 'while_down': first(items, 0x10E) or '',
            'on_key_up': first(items, 0x10F) or '', 'while_down_ms': first(items, 0x110, number)}


def activex(items) -> dict:
    return {'control': first(items, 0x129), 'event_index': first(items, 0x12F, number),
            'script': first(items, 0x12D) or ''}


def _read_win_header(path: Path) -> dict:
    """Stream window header properties and scripts without reading the object section into RAM."""
    # Script slots follow the editor order On Show / While Showing / On Hide; each
    # slot is a 0xfb flag, followed by a 0x8004 source record when set. The On Show
    # slot was verified against WindowMaker's cross reference.
    slots = ['on_show', 'while_showing', 'on_hide']
    info: dict = {
        'title': None,
        'comment': '',
        'width': None,
        'height': None,
        'screen_width': None,
        'screen_height': None,
        'background': None,
        'window_type': None,
        'while_showing_ms': None,
        **dict.fromkeys(slots, ''),
    }
    slot, pending = -1, None
    for rec in tlv.iter_records_from_file(
        path,
        stop_rids=tlv.OBJECT_SECTION_RIDS,
        max_bytes=MAX_WIN_HEADER,
        stop_at_sentinel=True,
        strict=False,
    ):
        if rec.rid in COMPILED:
            continue
        for rid, data in flatten_record(rec):
            if rid in COMPILED:
                continue
            if rid == 0x13 and (rec.count > 0 or info['title'] is None):
                info['title'] = text(data)
            elif rid == 0x14:
                info['comment'] = text(data)
            elif rid == 0x21 and info['width'] is None:
                info['width'] = number(data)
            elif rid == 0x22 and info['height'] is None:
                info['height'] = number(data)
            elif rid == 0x3D and info['screen_width'] is None:
                info['screen_width'] = number(data)
            elif rid == 0x3E and info['screen_height'] is None:
                info['screen_height'] = number(data)
            elif rid == 0x17 and len(data) >= 3:
                info['background'] = colorref_to_hex(data[0] | (data[1] << 8) | (data[2] << 16))
            elif rid == 0x1E and info['window_type'] is None:
                info['window_type'] = WINDOW_TYPES.get(number(data))
            elif rid == 0xFB:
                slot += 1
                pending = slots[slot] if number(data) and slot < len(slots) else None
            elif rid == 0x8004 and pending:
                info[pending] = text(data)
                pending = None
            elif rid in (0xFC, 0xFF):
                info['while_showing_ms'] = number(data)
    return info


def window_header(path: Path) -> dict:
    """Window properties and scripts from the header of a .win file (stops at the object list)."""
    raw = _read_win_header(path)
    info = {
        'title': raw['title'],
        'comment': raw['comment'],
        'width': raw['width'],
        'height': raw['height'],
        'background': raw['background'],
        'on_show': raw['on_show'],
        'while_showing': raw['while_showing'],
        'on_hide': raw['on_hide'],
    }
    if raw['while_showing_ms'] is not None:
        info['while_showing_ms'] = raw['while_showing_ms']
    if raw['window_type'] is not None:
        info['window_type'] = raw['window_type']
    return info


def read_win_metadata(path: Path) -> dict:
    """Structured header metadata and window scripts streamed from a ``.win`` file."""
    raw = _read_win_header(path)
    meta = {
        'title': raw['title'],
        'comment': raw['comment'],
        'bg_color': raw['background'],
        'width': raw['width'],
        'height': raw['height'],
        'screen_width': raw['screen_width'],
        'screen_height': raw['screen_height'],
        'scripts': {
            'on_show': raw['on_show'],
            'while_showing': raw['while_showing'],
            'on_hide': raw['on_hide'],
            'while_showing_ms': raw['while_showing_ms'],
        },
    }
    if raw['window_type'] is not None:
        meta['window_type'] = raw['window_type']
    return meta


def window_scripts(path: Path) -> dict:
    header = window_header(path)
    return {k: header[k] for k in ('on_show', 'while_showing', 'on_hide')}


KINDS = {'condition': ('*.csc', condition), 'data_change': ('*.dch', data_change),
         'quickfunction': ('*.nmd', quickfunction), 'key': ('*.ksc', key), 'activex_event': ('*.oes', activex)}


def check_standalone(project: Path) -> None:
    """Reject an incomplete standalone script even in a window-only transaction."""
    for pattern in ('applogic.lgc', *(pattern for pattern, _ in KINDS.values())):
        for path in project.glob(pattern):
            try:
                load(path)
            except (ValueError, OSError, struct.error) as exc:
                raise ValueError(f'Unreadable script {path.name}: {exc}') from exc


def search(project: Path, kind: str | None = None, query: str = '', offset: int = 0, limit: int = 20) -> dict:
    """Flattened, filterable view of read_all() for paginated MCP responses."""
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError('Invalid pagination')
    data = read_all(project)
    kinds = [*KINDS, 'application', 'window']
    if kind is not None and kind not in kinds:
        raise ValueError(f'Unknown script kind. Use one of {kinds}')
    items = []
    for name in kinds:
        if kind not in (None, name):
            continue
        group = data[name]
        for entry in ([group] if isinstance(group, dict) else group or []):
            if query and query.casefold() not in ' '.join(str(v) for v in entry.values()).casefold():
                continue
            items.append({'kind': name, **entry})
    counts = {k: (1 if isinstance(data[k], dict) else len(data[k] or [])) for k in kinds}
    return {'counts': counts, 'total': len(items), 'scripts': items[offset:offset + limit],
            'next_offset': offset + limit if offset + limit < len(items) else None,
            'errors': data['errors'],
            'note': 'Source text of the saved project. Read-only: compiled byte code is kept by WindowMaker.'}


def read_all(project: Path) -> dict:
    """Every script in the saved project, grouped by kind. Unsaved editor changes are not visible."""
    result: dict = {kind: [] for kind in KINDS}
    errors = []
    for kind, (pattern, parse) in KINDS.items():
        for path in sorted(project.glob(pattern)):
            try:
                result[kind].append({'file': path.name, **parse(load(path))})
            except (ValueError, struct.error, OSError) as exc:
                errors.append({'file': path.name, 'error': str(exc)})
    logic = project / 'applogic.lgc'
    result['application'] = None
    if logic.is_file():
        try:
            result['application'] = application(load(logic))
        except (ValueError, struct.error, OSError) as exc:
            errors.append({'file': logic.name, 'error': str(exc)})
    result['window'] = []
    for entry in read_window_index(project):
        title = entry['title']
        path = project / f"win{entry['number']:05d}.win"
        if not path.is_file():
            continue
        try:
            scripts = window_scripts(path)
        except (ValueError, struct.error, OSError) as exc:
            errors.append({'file': path.name, 'error': str(exc)})
            continue
        if any(scripts.values()):
            result['window'].append({'file': path.name, 'window': title, **scripts})
    result['errors'] = errors
    return result
