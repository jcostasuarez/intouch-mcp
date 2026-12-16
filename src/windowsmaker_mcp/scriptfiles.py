"""Pure-Python 100% offline script editor, compiler, and lifecycle engine for InTouch 2012 & 2017.

Supports InTouch 2012 (10.5 / 10.6, format 2020) and InTouch 2017 (17.x, format 2160)
working copies with zero WindowMaker / Win32 / UAC invocations:

* Lossless metadata editing built on :mod:`windowsmaker_mcp.tlv` that preserves every
  compiled bytecode record (``0x802B``, ``0x802C``, ``0x802D``) and every untouched TLV
  record **byte-for-byte** (verified both before and after atomic writes, and re-parsed
  via :func:`windowsmaker_mcp.binscripts.read_all`).
* 100% offline full-body script editing via :mod:`windowsmaker_mcp.qscript` + ``tagname.x``
  across ``application`` (``applogic.lgc``), ``condition`` (``*.csc``), ``data_change``
  (``*.dch``), ``key`` (``*.ksc``), ``quickfunction`` (``*.nmd``, parameterless), and
  ``window`` (``win*.win`` header scripts, preserving the object section byte-for-byte
  and invalidating stale derived caches), replacing ONLY targeted slot(s) while keeping
  every untouched slot's source & bytecode byte-for-byte identical.
* 100% offline creation of brand-new ``condition`` (``*.csc``) and ``data_change``
  (``*.dch``) scripts from scratch with verified TLV framing and compiled bytecode.
* Offline deletion of standalone script files (``.csc``, ``.dch``, ``.nmd``, ``.ksc``,
  ``.oes``) along with their backup sidecars (``.cbk``, ``.dbk``, ``.nbk``, ``.kbk``,
  ``.obk``), refusing ``application`` (``applogic.lgc``) and ``window`` scripts.
* Offline duplication of ``condition``, ``data_change``, ``key``, and ``quickfunction``
  scripts to the next unused 8-digit decimal script filename, updating the internal
  script ID TLV record and (for QuickFunctions) renaming ``0x011F`` while preserving
  compiled body bytecode byte-for-byte.
* Unified offline classification (:func:`classify_script_edits`), pure in-memory planning
  (:func:`plan_offline`), and pre-validated batched execution (:func:`apply_offline_script_ops`).

All TLV record IDs below were verified directly against real InTouch 2012 R2 (10.6)
and InTouch 2017 (17.x) binary script files as well as :mod:`windowsmaker_mcp.binscripts`.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import hashlib
import os
from pathlib import Path
import re
import stat
from typing import Any

from . import binscripts, bytecode, common, objects as objs, project_meta, qscript, tagdb, tlv, winfiles

# ------------------------------------------------------------------ verified script TLV RIDs

# Shared slot-presence flag (applogic.lgc & *.csc) & format version marker
RID_SLOT_FLAG = 0x00EB
_RID_FORMAT_VERSION = 0x003C
_RID_DCH_START_MARKER = 0x00F3

# Application script (applogic.lgc)
RID_APP_END = 0x0101
RID_APP_ON_STARTUP = 0x0102
RID_APP_WHILE_RUNNING = 0x0103
RID_APP_ON_SHUTDOWN = 0x0104
RID_APP_WHILE_RUNNING_MS = 0x0105

# Condition script (*.csc)
RID_COND_START = 0x00E7
RID_COND_END = 0x00E8
RID_COND_ID = 0x00E9
RID_COND_COMMENT = 0x00EA
RID_COND_EXPR = 0x00EC
RID_COND_ON_FALSE = 0x00ED
RID_COND_WHILE_FALSE = 0x00EE
RID_COND_ON_TRUE = 0x00EF
RID_COND_WHILE_TRUE = 0x00F0
RID_COND_WHILE_FALSE_MS = 0x00F1
RID_COND_WHILE_TRUE_MS = 0x00F2

# Data change script (*.dch)
RID_DCH_ID = 0x00F4
RID_DCH_FLAG = 0x00F5
RID_DCH_SCRIPT = 0x00F6
RID_DCH_END = 0x00F7
RID_DCH_TRIGGER_ID = 0x00F8
RID_DCH_TRIGGER_DOTFIELD = 0x00F9
RID_DCH_TRIGGER_NAME = 0x0116

# Key script (*.ksc)
RID_KEY_END = 0x0107
RID_KEY_ID = 0x0108
RID_KEY_FLAG = 0x0109
RID_KEY_CODE = 0x010A
RID_KEY_ON_DOWN = 0x010D
RID_KEY_WHILE_DOWN = 0x010E
RID_KEY_ON_UP = 0x010F
RID_KEY_WHILE_DOWN_MS = 0x0110

# QuickFunction (*.nmd)
RID_QF_ID = 0x0119
RID_QF_FLAG = 0x011A
RID_QF_SCRIPT = 0x011B
RID_QF_END = 0x011C
RID_QF_ARG_COUNT = 0x011E
RID_QF_NAME = 0x011F
RID_QF_ARG_NAME = 0x0120
RID_QF_ARG_TYPE = 0x0121

# ActiveX event script (*.oes)
RID_OES_ID = 0x0127
RID_OES_FLAG = 0x012C
RID_OES_SCRIPT = 0x012D
RID_OES_END = 0x012E

# Window header scripts (winNNNNN.win)
RID_WIN_HEADER_END = 0x0034
RID_WIN_HAS_SCRIPTS = 0x00FA
RID_WIN_SLOT_FLAG = 0x00FB
RID_WIN_WHILE_SHOWING_MS = 0x00FC
RID_WIN_WHILE_SHOWING_MS_V17 = 0x00FF
RID_WIN_WHILE_SHOWING_MS_ALL = frozenset({RID_WIN_WHILE_SHOWING_MS, RID_WIN_WHILE_SHOWING_MS_V17})
RID_WIN_SCRIPT_SOURCE = 0x8004

# Compiled bytecode records (must remain byte-for-byte identical across untouched slots/metadata edits).
COMPILED_RIDS = frozenset(binscripts.COMPILED)

# ------------------------------------------------------------------ script kind specs & limits

ALL_SCRIPT_KINDS = frozenset({'application', 'condition', 'data_change', 'quickfunction', 'key', 'activex_event'})
BODY_EDITABLE_KINDS = frozenset({
    'application', 'condition', 'data_change', 'quickfunction', 'key', 'window', 'activex_event',
})
CREATABLE_KINDS = frozenset({'condition', 'data_change'})
DELETABLE_KINDS = frozenset({'condition', 'data_change', 'quickfunction', 'key', 'activex_event'})
DUPLICATABLE_KINDS = frozenset({'condition', 'data_change', 'key', 'quickfunction'})
COMMENT_KINDS = frozenset({'condition'})
TIMER_RIDS: dict[str, int] = {
    'application': RID_APP_WHILE_RUNNING_MS,
    'condition': RID_COND_WHILE_TRUE_MS,
    'key': RID_KEY_WHILE_DOWN_MS,
}
TIMER_FIELD_NAMES: dict[str, str] = {
    'application': 'while_running_ms',
    'condition': 'while_true_ms',
    'key': 'while_down_ms',
}
END_MARKER_RIDS: dict[str, int] = {
    'application': RID_APP_END,
    'condition': RID_COND_END,
    'data_change': RID_DCH_END,
    'key': RID_KEY_END,
    'quickfunction': RID_QF_END,
    'activex_event': RID_OES_END,
}
INTERNAL_ID_RIDS: dict[str, int] = {
    'condition': RID_COND_ID,
    'data_change': RID_DCH_ID,
    'key': RID_KEY_ID,
    'quickfunction': RID_QF_ID,
    'activex_event': RID_OES_ID,
}
SCRIPT_EXTENSIONS: dict[str, str] = {
    'condition': '.csc',
    'data_change': '.dch',
    'quickfunction': '.nmd',
    'key': '.ksc',
    'activex_event': '.oes',
}
BACKUP_EXTENSIONS: dict[str, str] = {
    'condition': '.cbk',
    'data_change': '.dbk',
    'quickfunction': '.nbk',
    'key': '.kbk',
    'activex_event': '.obk',
}

# Ordered binary slot layout per standalone script kind:
# kind -> (flag_rid, ((slot_name, source_rid, is_expr), ...))
_STANDALONE_SLOT_SPECS: dict[str, tuple[int, tuple[tuple[str, int, bool], ...]]] = {
    'application': (
        RID_SLOT_FLAG,
        (
            ('on_startup', RID_APP_ON_STARTUP, False),
            ('while_running', RID_APP_WHILE_RUNNING, False),
            ('on_shutdown', RID_APP_ON_SHUTDOWN, False),
        ),
    ),
    'condition': (
        RID_SLOT_FLAG,
        (
            ('condition', RID_COND_EXPR, True),
            ('on_false', RID_COND_ON_FALSE, False),
            ('while_false', RID_COND_WHILE_FALSE, False),
            ('on_true', RID_COND_ON_TRUE, False),
            ('while_true', RID_COND_WHILE_TRUE, False),
        ),
    ),
    'data_change': (
        RID_DCH_FLAG,
        (('script', RID_DCH_SCRIPT, False),),
    ),
    'key': (
        RID_KEY_FLAG,
        (
            ('on_key_down', RID_KEY_ON_DOWN, False),
            ('while_down', RID_KEY_WHILE_DOWN, False),
            ('on_key_up', RID_KEY_ON_UP, False),
        ),
    ),
    'quickfunction': (
        RID_QF_FLAG,
        (('script', RID_QF_SCRIPT, False),),
    ),
    'activex_event': (
        RID_OES_FLAG,
        (('script', RID_OES_SCRIPT, False),),
    ),
}

WINDOW_SCRIPT_SLOTS: tuple[str, ...] = ('on_show', 'while_showing', 'on_hide')

SCRIPT_BODY_SLOTS: dict[str, tuple[str, ...]] = {
    'application': ('on_startup', 'while_running', 'on_shutdown'),
    'condition': ('condition', 'on_true', 'while_true', 'on_false', 'while_false'),
    'data_change': ('script',),
    'key': ('on_key_down', 'while_down', 'on_key_up'),
    'quickfunction': ('script',),
    'window': WINDOW_SCRIPT_SLOTS,
    'activex_event': ('script',),
}

ALLOWED_BATCH_ACTIONS = frozenset({'update_metadata', 'delete', 'duplicate', 'set_body', 'create'})
OFFLINE_ONLY_SCRIPT_ACTIONS = frozenset({'update_metadata', 'delete', 'duplicate', 'substitute_tags', 'create'})
OFFLINE_SCRIPT_ACTIONS = frozenset({
    'update_metadata', 'delete', 'duplicate', 'substitute_tags', 'set_body', 'create',
})
SCRIPT_FILE_PATTERNS = ('*.csc', '*.dch', '*.nmd', '*.ksc', '*.oes', 'applogic.lgc')

FORMAT_VERSION_2012 = 2020
FORMAT_VERSION_2017 = 2160
SUPPORTED_FORMAT_VERSIONS = frozenset({FORMAT_VERSION_2012, 2021, FORMAT_VERSION_2017})

MIN_EVERY_MS = 0
MAX_EVERY_MS = 3_600_000
MAX_COMMENT_LEN = 255
MAX_SCRIPT_LEN = 32_000
MAX_QF_NAME_LEN = 32
MAX_SCRIPT_NUMBER = 99_999_999

_QF_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,31}$')
_NUMBERED_FILE_RE = re.compile(r'^(\d+)\.[A-Za-z0-9]+$')


# ------------------------------------------------------------------ atomic I/O & helpers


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


def _ensure_app_dir(app: Path | str) -> Path:
    app_path = Path(app)
    if not app_path.is_dir():
        raise ValueError(f'InTouch application directory does not exist: {app_path}')
    return app_path


def _read_script_bytes(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError(f'Script file does not exist: {path.name}')
    if path.stat().st_size > binscripts.MAX_FILE:
        raise ValueError(f'Script file too large: {path.name}')
    return path.read_bytes()


# ------------------------------------------------------------------ validators


def _validate_kind(kind: str, *, allowed: frozenset[str] = ALL_SCRIPT_KINDS, context: str = 'operation') -> str:
    if not isinstance(kind, str):
        raise ValueError(f'Script kind must be a string: {kind!r}')
    if kind == 'window' and 'window' not in allowed:
        raise ValueError(
            "Window scripts live inside .win headers and are not supported here; "
            "use winfiles.update_window_properties instead"
        )
    if kind not in allowed:
        raise ValueError(f'Unsupported script kind {kind!r} for {context}. Allowed: {sorted(allowed)}')
    return kind


def _validate_every_ms(value, *, field_name: str = 'every_ms') -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not (MIN_EVERY_MS <= value <= MAX_EVERY_MS)
    ):
        raise ValueError(
            f'{field_name} must be an integer between {MIN_EVERY_MS} and {MAX_EVERY_MS}: {value!r}'
        )
    return value


def _validate_comment(value) -> str:
    if not isinstance(value, str) or len(value) > MAX_COMMENT_LEN:
        raise ValueError(f'comment must be a string of at most {MAX_COMMENT_LEN} characters')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('comment cannot contain control characters')
    try:
        value.encode('cp1252')
    except UnicodeEncodeError:
        raise ValueError(f'comment contains characters that cannot be encoded as cp1252: {value!r}') from None
    return value


def validate_quickfunction_name(name: str) -> str:
    """Validate an InTouch QuickFunction identifier (1-32 ASCII identifier chars, CP1252-safe)."""
    if not isinstance(name, str) or not _QF_NAME_RE.fullmatch(name):
        raise ValueError(
            f'QuickFunction name must be 1-{MAX_QF_NAME_LEN} identifier characters '
            f'(letters, digits, underscore; starting with a letter or underscore): {name!r}'
        )
    return name


# ------------------------------------------------------------------ bytecode & TLV helpers


def _extract_compiled_records(records: Iterable[tlv.TlvRecord]) -> list[tuple[int, bytes, bytes]]:
    """Return ordered ``(rid, raw, payload)`` tuples for every compiled bytecode record."""
    out: list[tuple[int, bytes, bytes]] = []
    for rec in records:
        if rec.rid in COMPILED_RIDS:
            out.append((rec.rid, rec.raw, rec.payload))
        elif rec.children:
            out.extend(_extract_compiled_records(rec.children))
    return out


def _assert_bytecode_preserved(
    before_records: Sequence[tlv.TlvRecord],
    after_bytes: bytes,
    *,
    label: str,
) -> list[tlv.TlvRecord]:
    """Re-parse ``after_bytes`` strictly and assert every compiled bytecode record is unchanged."""
    after_records = tlv.parse(after_bytes, stop_at_sentinel=False, strict=True)
    before_bc = _extract_compiled_records(before_records)
    after_bc = _extract_compiled_records(after_records)
    if len(before_bc) != len(after_bc) or any(a != b for a, b in zip(before_bc, after_bc)):
        raise RuntimeError(f'Compiled bytecode integrity check failed for {label}')
    return after_records


def _encode_script_text(text: str, existing_payload: bytes | None, *, field_name: str) -> bytes:
    style = (
        tlv.detect_payload_text_style(existing_payload)
        if existing_payload is not None
        else {'encoding': 'cp1252', 'bom': False, 'nul_terminated': True}
    )
    try:
        return tlv.encode_matching_tlv_text(text, style)
    except UnicodeEncodeError:
        raise ValueError(
            f'{field_name} contains characters that cannot be encoded as {style["encoding"]}: {text!r}'
        ) from None


def _find_record_index(
    records: Sequence[tlv.TlvRecord],
    rid: int,
    *,
    allow_empty_marker: bool = False,
) -> int | None:
    for idx, rec in enumerate(records):
        if rec.rid == rid and rec.count == 1 and len(rec.items) == 1:
            return idx
    if allow_empty_marker:
        for idx, rec in enumerate(records):
            if rec.rid == rid and rec.count == 0 and len(rec.raw) == 12:
                return idx
    return None


def _insertion_index_before_end(records: Sequence[tlv.TlvRecord], kind: str) -> int:
    """Return index immediately before the kind's end marker or EOF sentinel (0x0000)."""
    end_rid = END_MARKER_RIDS.get(kind)
    for idx, rec in enumerate(records):
        if end_rid is not None and rec.rid == end_rid and rec.count == 0:
            return idx
        if rec.rid == 0 and rec.count == 0:
            return idx
    return len(records)


def _insertion_index_for_condition_comment(records: Sequence[tlv.TlvRecord]) -> int:
    """Return canonical position for ``0x00EA`` in a ``.csc`` stream (after ``0xE9``/``0x3C``/``0xE7``)."""
    for anchor in (RID_COND_ID, 0x003C, RID_COND_START):
        for idx, rec in enumerate(records):
            if rec.rid == anchor:
                return idx + 1
    return _insertion_index_before_end(records, 'condition')


def _insertion_index_for_timer(records: Sequence[tlv.TlvRecord], kind: str, timer_rid: int) -> int:
    if kind == 'condition':
        if timer_rid == RID_COND_WHILE_FALSE_MS:
            idx = _find_record_index(records, RID_COND_WHILE_TRUE_MS)
            if idx is not None:
                return idx
        elif timer_rid == RID_COND_WHILE_TRUE_MS:
            idx = _find_record_index(records, RID_COND_WHILE_FALSE_MS)
            if idx is not None:
                return idx + 1
    elif kind == 'key':
        idx = _find_record_index(records, RID_KEY_CODE)
        if idx is not None:
            return idx
    return _insertion_index_before_end(records, kind)


def _upsert_record(
    records: list[tlv.TlvRecord],
    rid: int,
    payload: bytes,
    *,
    insert_at: int,
    allow_empty_marker: bool = False,
) -> None:
    idx = _find_record_index(records, rid, allow_empty_marker=allow_empty_marker)
    new_rec = tlv.build_record(rid, payload)
    if idx is not None:
        records[idx] = new_rec
    else:
        records.insert(insert_at, new_rec)


def _parse_entry_from_bytes(kind: str, filename: str, data: bytes) -> dict:
    """Parse ``data`` using :mod:`windowsmaker_mcp.binscripts` parsers."""
    flatten = getattr(binscripts, 'flatten_record', binscripts._flatten_record)
    items: list[tuple[int, bytes]] = []
    for rec in tlv.iter_records(data, stop_at_sentinel=True, strict=True):
        if rec.rid in COMPILED_RIDS:
            continue
        for rid, payload in flatten(rec):
            if rid not in COMPILED_RIDS:
                items.append((rid, payload))
    if kind == 'application':
        return binscripts.application(items)
    _, parser = binscripts.KINDS[kind]
    return {'file': filename, **parser(items)}


def _canonical_entry_name(kind: str, entry: dict) -> str:
    if kind == 'application':
        return 'applogic.lgc'
    if kind == 'condition':
        return entry.get('condition') or entry['file']
    if kind == 'data_change':
        return entry.get('tag') or entry['file']
    if kind == 'quickfunction':
        return entry.get('name') or entry['file']
    if kind == 'key':
        code = entry.get('key_code')
        return str(code) if code is not None else entry['file']
    if kind == 'activex_event':
        ctrl = entry.get('control')
        ev = entry.get('event_index')
        if ctrl is not None and ev is not None:
            return f'{ctrl}:{ev}'
        return ctrl or entry['file']
    return entry.get('file', '')


# ------------------------------------------------------------------ script lookup


def _resolve_in_entries(
    kind: str,
    entries: Sequence[dict],
    name: str | None,
    *,
    errors: Sequence[dict] = (),
) -> dict:
    """Locate a single script entry by name, key, or filename (case-insensitive)."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'{kind} script name must be a non-empty string: {name!r}')
    raw_name = name.strip()
    wanted = raw_name.casefold()

    # 1. Exact filename match (case-insensitive)
    by_file = [e for e in entries if e['file'].casefold() == wanted]
    if len(by_file) == 1:
        return by_file[0]

    # 2. Primary identity key match (case-sensitive first, then case-insensitive)
    def _identity_candidates(entry: dict) -> list[str]:
        if kind == 'condition':
            return [entry['condition']] if entry.get('condition') is not None else []
        if kind == 'data_change':
            return [entry['tag']] if entry.get('tag') is not None else []
        if kind == 'quickfunction':
            return [entry['name']] if entry.get('name') is not None else []
        if kind == 'key':
            return [str(entry['key_code'])] if entry.get('key_code') is not None else []
        if kind == 'activex_event':
            cands: list[str] = []
            ctrl = entry.get('control')
            ev = entry.get('event_index')
            if ctrl is not None and ev is not None:
                cands.append(f'{ctrl}:{ev}')
                cands.append(f'{ctrl}.{ev}')
            if ctrl is not None:
                cands.append(ctrl)
            return cands
        return []

    exact_matches = [e for e in entries if raw_name in _identity_candidates(e)]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        files = [e['file'] for e in exact_matches]
        raise ValueError(
            f'Ambiguous {kind} script {name!r} matched {len(exact_matches)} files ({files}); '
            f'specify the exact filename instead'
        )

    ci_matches = [e for e in entries if any(c.casefold() == wanted for c in _identity_candidates(e))]
    if len(ci_matches) == 1:
        return ci_matches[0]
    if len(ci_matches) > 1:
        files = [e['file'] for e in ci_matches]
        raise ValueError(
            f'Ambiguous {kind} script {name!r} matched {len(ci_matches)} files ({files}); '
            f'specify the exact filename instead'
        )

    # 3. File stem match (case-insensitive)
    by_stem = [e for e in entries if Path(e['file']).stem.casefold() == wanted]
    if len(by_stem) == 1:
        return by_stem[0]
    if len(by_stem) > 1:
        files = [e['file'] for e in by_stem]
        raise ValueError(
            f'Ambiguous {kind} script stem {name!r} matched {files}; specify the exact filename'
        )

    # Surface parse errors if the caller targeted an unreadable file directly.
    for err in errors:
        err_file = err.get('file', '')
        if err_file.casefold() == wanted or Path(err_file).stem.casefold() == wanted:
            raise ValueError(f'Target {kind} script {err_file!r} could not be parsed: {err.get("error")}')

    available = [_canonical_entry_name(kind, e) for e in entries][:10]
    raise ValueError(f'{kind} script not found: {name!r}. Available: {available}')


def _find_applogic_path(app_path: Path) -> Path | None:
    direct = app_path / 'applogic.lgc'
    if direct.is_file():
        return direct
    for child in app_path.iterdir():
        if child.is_file() and child.name.casefold() == 'applogic.lgc':
            return child
    return None


def _locate_script(app_path: Path, kind: str, name: str | None) -> tuple[Path, dict, dict]:
    """Locate script file via ``binscripts.read_all(app)`` and return ``(path, entry, snapshot)``."""
    snapshot = binscripts.read_all(app_path)
    if kind == 'application':
        if name is not None and not isinstance(name, str):
            raise ValueError(f'application script name must be a string or None: {name!r}')
        logic = _find_applogic_path(app_path)
        if logic is None:
            raise ValueError('The project has no application script file (applogic.lgc)')
        if snapshot['application'] is None:
            err = next((e for e in snapshot['errors'] if e['file'].casefold() == 'applogic.lgc'), None)
            detail = f": {err['error']}" if err else ''
            raise ValueError(f'Application script applogic.lgc could not be parsed{detail}')
        return logic, snapshot['application'], snapshot

    entry = _resolve_in_entries(kind, snapshot[kind], name, errors=snapshot['errors'])
    return app_path / entry['file'], entry, snapshot


# ------------------------------------------------------------------ metadata validation & byte editing


def _validate_metadata_request(
    kind: str,
    *,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
    allow_empty: bool = False,
) -> dict[str, str | int]:
    """Validate requested metadata edits for ``kind`` and return normalized field updates."""
    if every_ms is not None and while_true_ms is not None:
        raise ValueError("Specify either 'every_ms' or 'while_true_ms', not both")

    primary_ms = every_ms if every_ms is not None else while_true_ms
    updates: dict[str, str | int] = {}

    if comment is not None:
        if kind not in COMMENT_KINDS:
            raise ValueError(
                f'Script kind {kind!r} does not have a comment TLV record; '
                f'only {sorted(COMMENT_KINDS)} scripts support comment metadata'
            )
        updates['comment'] = _validate_comment(comment)

    if primary_ms is not None:
        if kind not in TIMER_RIDS:
            raise ValueError(
                f'Script kind {kind!r} does not have a periodic timer; '
                f'every_ms is only supported for {sorted(TIMER_RIDS)}'
            )
        ms = _validate_every_ms(primary_ms, field_name='every_ms')
        updates[TIMER_FIELD_NAMES[kind]] = ms

    if while_false_ms is not None:
        if kind != 'condition':
            raise ValueError(f'while_false_ms is only supported for condition scripts, not {kind!r}')
        updates['while_false_ms'] = _validate_every_ms(while_false_ms, field_name='while_false_ms')

    if not allow_empty and not updates:
        raise ValueError('At least one metadata field (comment, every_ms, or while_false_ms) must be specified')

    return updates


def edit_script_metadata_bytes(
    data: bytes,
    kind: str,
    *,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
    allow_empty: bool = False,
) -> tuple[bytes, dict[str, str | int]]:
    """Edit metadata TLV records in ``data`` losslessly while preserving compiled bytecode byte-for-byte."""
    _validate_kind(kind, allowed=ALL_SCRIPT_KINDS, context='metadata update')
    updates = _validate_metadata_request(
        kind,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        allow_empty=allow_empty,
    )
    orig_records = tlv.parse(data, stop_at_sentinel=False, strict=True)
    if not updates:
        return data, updates

    records = list(orig_records)

    if 'comment' in updates:
        new_comment = str(updates['comment'])
        idx = _find_record_index(records, RID_COND_COMMENT, allow_empty_marker=True)
        existing_payload = records[idx].payload if (idx is not None and records[idx].count > 0) else None
        if idx is None or records[idx].count == 0 or tlv.decode_tlv_text(records[idx].payload) != new_comment:
            payload = _encode_script_text(new_comment, existing_payload, field_name='comment')
            _upsert_record(
                records,
                RID_COND_COMMENT,
                payload,
                insert_at=_insertion_index_for_condition_comment(records),
                allow_empty_marker=True,
            )

    timer_field = TIMER_FIELD_NAMES.get(kind)
    if timer_field and timer_field in updates:
        ms = int(updates[timer_field])
        timer_rid = TIMER_RIDS[kind]
        idx = _find_record_index(records, timer_rid)
        if idx is None or tlv.decode_i32(records[idx].payload) != ms:
            _upsert_record(
                records,
                timer_rid,
                tlv.encode_i32(ms),
                insert_at=_insertion_index_for_timer(records, kind, timer_rid),
            )

    if 'while_false_ms' in updates:
        ms = int(updates['while_false_ms'])
        idx = _find_record_index(records, RID_COND_WHILE_FALSE_MS)
        if idx is None or tlv.decode_i32(records[idx].payload) != ms:
            _upsert_record(
                records,
                RID_COND_WHILE_FALSE_MS,
                tlv.encode_i32(ms),
                insert_at=_insertion_index_for_timer(records, kind, RID_COND_WHILE_FALSE_MS),
            )

    updated_bytes = tlv.serialize(records)
    _assert_bytecode_preserved(orig_records, updated_bytes, label=f'{kind} metadata edit')
    return updated_bytes, updates


def _build_cloned_script_bytes(
    data: bytes,
    kind: str,
    *,
    new_number: int,
    new_name: str | None = None,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
) -> tuple[bytes, dict[str, str | int]]:
    """Build cloned script bytes updating internal ID, optional QF name, and metadata overrides."""
    orig_records = tlv.parse(data, stop_at_sentinel=False, strict=True)
    records = list(orig_records)

    # Update internal script ID TLV record if present as a 4-byte i32 record (matching real InTouch files).
    id_rid = INTERNAL_ID_RIDS.get(kind)
    if id_rid is not None:
        id_idx = _find_record_index(records, id_rid)
        if id_idx is not None and len(records[id_idx].payload) == 4:
            records[id_idx] = tlv.build_record(id_rid, tlv.encode_i32(new_number))

    # Update QuickFunction name (0x011F) if duplicating a QuickFunction.
    if kind == 'quickfunction':
        valid_name = validate_quickfunction_name(new_name)  # type: ignore[arg-type]
        name_idx = _find_record_index(records, RID_QF_NAME)
        if name_idx is None:
            raise ValueError('QuickFunction file is missing name TLV record (0x011F)')
        name_payload = _encode_script_text(valid_name, records[name_idx].payload, field_name='new_name')
        records[name_idx] = tlv.build_record(RID_QF_NAME, name_payload)

    intermediate = tlv.serialize(records)
    updated_bytes, meta_updates = edit_script_metadata_bytes(
        intermediate,
        kind,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        allow_empty=True,
    )
    _assert_bytecode_preserved(orig_records, updated_bytes, label=f'{kind} clone')
    return updated_bytes, meta_updates


# ------------------------------------------------------------------ offline body compilation & byte editing


def _validate_script_text(value: Any, *, field_name: str = 'script', allow_empty: bool = True) -> str:
    """Validate script/expression text (CP1252-safe, no NULs, <= 32,000 chars) and normalize CRLF."""
    if not isinstance(value, str):
        raise ValueError(f'{field_name} must be a string: {value!r}')
    if '\x00' in value:
        raise ValueError(f'{field_name} cannot contain NUL characters')
    if len(value) > MAX_SCRIPT_LEN:
        raise ValueError(f'{field_name} exceeds maximum length of {MAX_SCRIPT_LEN} characters')
    common.check_cp1252(value, field_name)
    norm = common.crlf(value)
    if not allow_empty and not norm.strip():
        raise ValueError(f'{field_name} cannot be empty')
    return norm


def _resolve_tag_entry(tag_name: str, tag_by_name: dict[str, dict]) -> tuple[int, str, dict]:
    """Resolve a plain tag name against ``tag_by_name`` (case-insensitive) returning ``(id, canonical_name, entry)``."""
    if not isinstance(tag_name, str) or not tag_name.strip():
        raise ValueError(f'Trigger tag name must be a non-empty string: {tag_name!r}')
    cleaned = tag_name.strip()
    if '.' in cleaned or any(ch.isspace() for ch in cleaned):
        raise qscript.UnsupportedQuickScriptError(
            f'Data Change trigger {tag_name!r} must be a plain tag name '
            '(dotfield or expression triggers are not supported offline)'
        )
    if not isinstance(tag_by_name, dict):
        raise qscript.UnsupportedQuickScriptError('tag_by_name must be a dict from tagdb.read_tagname_x()["by_name"]')
    wanted = cleaned.casefold()
    for raw_key, entry in tag_by_name.items():
        if not isinstance(entry, dict):
            continue
        canon = str(entry.get('name') or raw_key)
        if canon.casefold() == wanted or (isinstance(raw_key, str) and raw_key.casefold() == wanted):
            tid = entry.get('id')
            if not isinstance(tid, int) or isinstance(tid, bool) or not (1 <= tid <= bytecode.MAX_VALID_TAG_ID):
                raise qscript.UnsupportedQuickScriptError(f'Trigger tag {tag_name!r} has invalid tag ID {tid!r}')
            return tid, canon, entry
    raise qscript.UnsupportedQuickScriptError(f'Unknown Data Change trigger tag {tag_name!r} in tagname.x')


def _assert_quickfunction_parameterless(records: Sequence[tlv.TlvRecord], *, name: str = '') -> None:
    """Raise ``UnsupportedQuickScriptError`` if a QuickFunction defines formal parameters."""
    has_param_rec = any(rec.rid in (RID_QF_ARG_NAME, RID_QF_ARG_TYPE) for rec in records)
    arg_cnt_idx = _find_record_index(records, RID_QF_ARG_COUNT)
    arg_count = (tlv.decode_i32(records[arg_cnt_idx].payload) or 0) if arg_cnt_idx is not None else 0
    if has_param_rec or arg_count > 0:
        label = f' {name!r}' if name else ''
        raise qscript.UnsupportedQuickScriptError(
            f'QuickFunction{label} has formal parameters (0x011E/0x0120/0x0121); '
            'offline body compilation of parameterized QuickFunctions is not supported'
        )


def _verify_compiled_tlv_records(bc_records: Sequence[tlv.TlvRecord], *, label: str) -> None:
    """Verify freshly compiled ``(0x802C, 0x802B, 0x802D+)`` pairs via ``bytecode.inspect_bytecode_tag_refs``."""
    idx = 0
    n = len(bc_records)
    block = 0
    while idx < n:
        len_rec = bc_records[idx]
        if len_rec.rid != bytecode.RID_BYTECODE_LEN or idx + 1 >= n:
            raise RuntimeError(f'{label}: malformed compiled bytecode TLV sequence at index {idx}')
        data_rec = bc_records[idx + 1]
        if data_rec.rid != bytecode.RID_BYTECODE_DATA:
            raise RuntimeError(f'{label}: expected 0x802B after 0x802C, got 0x{data_rec.rid:X}')
        declared = tlv.decode_u32(len_rec.payload)
        if declared != len(data_rec.payload):
            raise RuntimeError(f'{label}: 0x802C length {declared} != 0x802B payload length {len(data_rec.payload)}')
        stream_kind = 'tokenized' if block == 0 else ('pcode' if block == 1 else None)
        info = bytecode.inspect_bytecode_tag_refs(bytecode.RID_BYTECODE_DATA, data_rec.payload, stream_kind=stream_kind)
        if not info['supported']:
            raise RuntimeError(f'{label}: compiled {stream_kind} bytecode failed verification: {info["reason"]}')
        idx += 2
        while idx < n and bc_records[idx].rid == bytecode.RID_BYTECODE_PLACEHOLDER:
            ph_info = bytecode.inspect_bytecode_tag_refs(bytecode.RID_BYTECODE_PLACEHOLDER, bc_records[idx].payload)
            if not ph_info['supported']:
                raise RuntimeError(f'{label}: compiled 0x802D placeholder failed verification: {ph_info["reason"]}')
            idx += 1
        block += 1
    if block != 2:
        raise RuntimeError(f'{label}: expected 2 compiled bytecode blocks (S1+S2), got {block}')


def _compile_slot_records(
    source_rid: int,
    text: str,
    tag_by_name: dict[str, dict],
    *,
    is_expression: bool,
    existing_payload: bytes | None,
    label: str,
) -> tuple[list[tlv.TlvRecord], qscript.CompiledBytecode]:
    """Compile ``text`` via ``qscript`` and return ``([source_rec, *bc_recs], compiled)``."""
    if is_expression:
        compiled = qscript.compile_expression(text, tag_by_name, expected_type='discrete')
    else:
        local_base = 1 if source_rid == RID_QF_SCRIPT else 0
        compiled = qscript.compile_script(text, tag_by_name, local_base_index=local_base)
    bc_recs = compiled.to_tlv_records()
    _verify_compiled_tlv_records(bc_recs, label=label)
    src_payload = _encode_script_text(text, existing_payload, field_name=label)
    return [tlv.build_record(source_rid, src_payload), *bc_recs], compiled


def _consume_compiled_records(records: Sequence[tlv.TlvRecord], start_idx: int) -> int:
    """Advance past all contiguous compiled bytecode records (``0x802C``/``0x802B``/``0x802D``)."""
    idx = start_idx
    n = len(records)
    while idx < n and records[idx].rid in COMPILED_RIDS:
        idx += 1
    return idx


def _normalize_body_edit_inputs(
    kind: str,
    *,
    slot: str | None = None,
    script: str | None = None,
    slots: dict[str, str] | None = None,
    condition: str | None = None,
    trigger: str | None = None,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
    while_running_ms: int | None = None,
    while_down_ms: int | None = None,
    while_showing_ms: int | None = None,
) -> tuple[dict[str, str], str | None, dict[str, str | int]]:
    """Validate & normalize slot body updates, optional trigger, and optional metadata/timers."""
    _validate_kind(kind, allowed=BODY_EDITABLE_KINDS, context='body edit')
    valid_slots = SCRIPT_BODY_SLOTS[kind]

    if slots is not None and (slot is not None or script is not None):
        raise ValueError("Specify either 'slots'/'scripts' or 'slot'+'script', not both")

    slot_updates: dict[str, str] = {}
    if slots is not None:
        if not isinstance(slots, dict):
            raise ValueError('slots must be a dict mapping slot name to script text')
        for s_name, s_text in slots.items():
            if s_name not in valid_slots:
                raise ValueError(f'Invalid slot {s_name!r} for {kind}; valid slots: {valid_slots}')
            slot_updates[s_name] = _validate_script_text(
                s_text,
                field_name=f'{kind}.{s_name}',
                allow_empty=(s_name != 'condition'),
            )
    elif slot is not None or script is not None:
        if script is None:
            raise ValueError(f'script text is required when slot {slot!r} is specified')
        resolved_slot = slot if slot is not None else (valid_slots[0] if len(valid_slots) == 1 else None)
        if resolved_slot not in valid_slots:
            raise ValueError(f'slot for {kind} must be one of {valid_slots}, got {slot!r}')
        slot_updates[resolved_slot] = _validate_script_text(
            script,
            field_name=f'{kind}.{resolved_slot}',
            allow_empty=(resolved_slot != 'condition'),
        )

    if condition is not None:
        if kind != 'condition':
            raise ValueError(f'condition expression is only valid for condition scripts, not {kind!r}')
        if 'condition' in slot_updates:
            raise ValueError("Conflicting 'condition' specified both directly and in slot/slots")
        slot_updates['condition'] = _validate_script_text(
            condition,
            field_name='condition.condition',
            allow_empty=False,
        )

    norm_trigger: str | None = None
    if trigger is not None:
        if kind != 'data_change':
            raise ValueError(f'trigger is only valid for data_change scripts, not {kind!r}')
        if not isinstance(trigger, str) or not trigger.strip():
            raise ValueError(f'trigger must be a non-empty tag name string: {trigger!r}')
        norm_trigger = trigger.strip()

    # Reconcile timer aliases per kind.
    meta_updates: dict[str, str | int] = {}
    if kind == 'window':
        if comment is not None:
            raise ValueError("comment is not supported via window script body edit; use winfiles.update_window_properties")
        for bad_name, bad_val in (
            ('while_true_ms', while_true_ms),
            ('while_false_ms', while_false_ms),
            ('while_running_ms', while_running_ms),
            ('while_down_ms', while_down_ms),
        ):
            if bad_val is not None:
                raise ValueError(f'{bad_name} is not valid for window scripts')
        if every_ms is not None and while_showing_ms is not None:
            raise ValueError("Specify either 'every_ms' or 'while_showing_ms', not both")
        win_ms = every_ms if every_ms is not None else while_showing_ms
        if win_ms is not None:
            meta_updates['while_showing_ms'] = _validate_every_ms(win_ms, field_name='while_showing_ms')
    else:
        if while_showing_ms is not None:
            raise ValueError(f'while_showing_ms is only valid for window scripts, not {kind!r}')
        if while_running_ms is not None:
            if kind != 'application':
                raise ValueError(f'while_running_ms is only valid for application scripts, not {kind!r}')
            if every_ms is not None:
                raise ValueError("Specify either 'every_ms' or 'while_running_ms', not both")
            every_ms = while_running_ms
        if while_down_ms is not None:
            if kind != 'key':
                raise ValueError(f'while_down_ms is only valid for key scripts, not {kind!r}')
            if every_ms is not None:
                raise ValueError("Specify either 'every_ms' or 'while_down_ms', not both")
            every_ms = while_down_ms
        meta_updates = _validate_metadata_request(
            kind,
            comment=comment,
            every_ms=every_ms,
            while_true_ms=while_true_ms,
            while_false_ms=while_false_ms,
            allow_empty=True,
        )

    if not slot_updates and norm_trigger is None and not meta_updates:
        raise ValueError(f'No script body, trigger, or metadata updates specified for {kind}')

    return slot_updates, norm_trigger, meta_updates


def _parse_window_script_section(
    header_records: Sequence[tlv.TlvRecord],
) -> tuple[int, int, list[list[tlv.TlvRecord]], tlv.TlvRecord | None]:
    """Locate the window script section (``0x00FA``..``0x00FB``/``0x8004``/bytecode/``0x00FC``|``0x00FF``).

    InTouch 2012 stores ``while_showing_ms`` as ``0x00FC`` after slot 2 (``on_hide``),
    whereas InTouch 2017/17.3 stores it as ``0x00FF`` between slot 1 (``while_showing``)
    and slot 2 (``on_hide``). Both layouts are parsed losslessly.

    Returns ``(start_idx, end_idx, slot_records_list_of_3, timer_record_or_None)``.
    Stops immediately before any non-window-script record (e.g. ``0x002B`` group start).
    """
    fa_idx = next((i for i, r in enumerate(header_records) if r.rid == RID_WIN_HAS_SCRIPTS), None)
    empty_slots: list[list[tlv.TlvRecord]] = [
        [tlv.build_record(RID_WIN_SLOT_FLAG, tlv.encode_i32(0))] for _ in range(3)
    ]
    if fa_idx is None:
        hdr_end_idx = next((i for i, r in enumerate(header_records) if r.rid == RID_WIN_HEADER_END), None)
        if hdr_end_idx is not None:
            anchor = hdr_end_idx + 1
        else:
            anchor = next((i for i, r in enumerate(header_records) if r.rid == 0x002B), len(header_records))
        return anchor, anchor, empty_slots, None

    idx = fa_idx + 1
    n = len(header_records)
    slots: list[list[tlv.TlvRecord]] = []
    fc_rec: tlv.TlvRecord | None = None

    while idx < n:
        rec = header_records[idx]
        if rec.rid == RID_WIN_SLOT_FLAG and len(slots) < 3:
            slot_start = idx
            idx += 1
            if idx < n and header_records[idx].rid == RID_WIN_SCRIPT_SOURCE:
                idx = _consume_compiled_records(header_records, idx + 1)
            slots.append(list(header_records[slot_start:idx]))
            continue
        if rec.rid in RID_WIN_WHILE_SHOWING_MS_ALL and fc_rec is None:
            fc_rec = rec
            idx += 1
            continue
        break

    while len(slots) < 3:
        slots.append([tlv.build_record(RID_WIN_SLOT_FLAG, tlv.encode_i32(0))])
    return fa_idx, idx, slots, fc_rec


def _parse_window_scripts_from_bytes(data: bytes) -> dict[str, Any]:
    """Extract window script slots & ``while_showing_ms`` from ``.win`` bytes in memory."""
    header_records, _ = winfiles.split_win_header(data)
    info: dict[str, Any] = {
        'on_show': '',
        'while_showing': '',
        'on_hide': '',
        'while_showing_ms': None,
    }
    slot_idx = -1
    pending: str | None = None
    for rec in header_records:
        if rec.rid in COMPILED_RIDS:
            continue
        if rec.rid == RID_WIN_SLOT_FLAG:
            slot_idx += 1
            pending = WINDOW_SCRIPT_SLOTS[slot_idx] if (tlv.decode_i32(rec.payload) and slot_idx < 3) else None
        elif rec.rid == RID_WIN_SCRIPT_SOURCE and pending:
            info[pending] = tlv.decode_tlv_text(rec.payload)
            pending = None
        elif rec.rid in RID_WIN_WHILE_SHOWING_MS_ALL:
            info['while_showing_ms'] = tlv.decode_i32(rec.payload)
    return info


def _edit_window_script_body_bytes(
    data: bytes,
    slot_updates: dict[str, str],
    tag_by_name: dict[str, dict],
    *,
    while_showing_ms: int | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Edit window header scripts (``on_show``/``while_showing``/``on_hide`` + timer) losslessly."""
    header_records, tail_bytes = winfiles.split_win_header(data)
    ws_start, ws_end, slots_recs, fc_rec = _parse_window_script_section(header_records)

    compiled_tag_ids: set[int] = set()
    edited_slots: list[str] = []

    for slot_name, new_text in slot_updates.items():
        s_idx = WINDOW_SCRIPT_SLOTS.index(slot_name)
        existing_src = next((r.payload for r in slots_recs[s_idx] if r.rid == RID_WIN_SCRIPT_SOURCE), None)
        if new_text == '':
            slots_recs[s_idx] = [tlv.build_record(RID_WIN_SLOT_FLAG, tlv.encode_i32(0))]
        else:
            compiled_recs, compiled = _compile_slot_records(
                RID_WIN_SCRIPT_SOURCE,
                new_text,
                tag_by_name,
                is_expression=False,
                existing_payload=existing_src,
                label=f'window.{slot_name}',
            )
            compiled_tag_ids.update(compiled.tag_ids)
            slots_recs[s_idx] = [
                tlv.build_record(RID_WIN_SLOT_FLAG, tlv.encode_i32(1)),
                *compiled_recs,
            ]
        edited_slots.append(slot_name)

    while_showing_active = (tlv.decode_i32(slots_recs[1][0].payload) or 0) != 0
    if while_showing_ms is not None:
        timer_rid = fc_rec.rid if fc_rec is not None else RID_WIN_WHILE_SHOWING_MS
        fc_rec = tlv.build_record(timer_rid, tlv.encode_i32(while_showing_ms))
    elif fc_rec is not None and fc_rec.rid == RID_WIN_WHILE_SHOWING_MS_V17 and not while_showing_active:
        # In InTouch 17.3, 0x00FF belongs strictly to an active while_showing slot (0x00FB=1);
        # leaving 0x00FF after 0x00FB=0 desynchronizes LoadApplication ('Unknown key: 251').
        fc_rec = None

    any_active = any((tlv.decode_i32(s[0].payload) or 0) != 0 for s in slots_recs)
    if not any_active and while_showing_ms is None:
        fc_rec = None

    if any_active or fc_rec is not None:
        if fc_rec is not None and fc_rec.rid == RID_WIN_WHILE_SHOWING_MS_V17 and while_showing_active:
            ws_records: list[tlv.TlvRecord] = [
                tlv.build_record(RID_WIN_HAS_SCRIPTS, tlv.encode_i32(1)),
                *slots_recs[0],
                *slots_recs[1],
                fc_rec,
                *slots_recs[2],
            ]
        else:
            ws_records = [
                tlv.build_record(RID_WIN_HAS_SCRIPTS, tlv.encode_i32(1)),
                *slots_recs[0],
                *slots_recs[1],
                *slots_recs[2],
            ]
            if fc_rec is not None and fc_rec.rid != RID_WIN_WHILE_SHOWING_MS_V17:
                ws_records.append(fc_rec)
    else:
        ws_records = [tlv.build_record(RID_WIN_HAS_SCRIPTS, tlv.encode_i32(0))]

    new_header = [*header_records[:ws_start], *ws_records, *header_records[ws_end:]]
    updated_bytes = tlv.serialize(new_header) + tail_bytes

    # Verify tail_bytes (entire object section) stayed 100% byte-for-byte identical.
    _, after_tail = winfiles.split_win_header(updated_bytes)
    if after_tail != tail_bytes:
        raise RuntimeError('Window object section integrity check failed during window script edit')

    meta_out: dict[str, Any] = {'slots': dict(slot_updates), 'edited_slots': edited_slots, 'tag_ids': sorted(compiled_tag_ids)}
    if while_showing_ms is not None:
        meta_out['while_showing_ms'] = while_showing_ms
    return updated_bytes, meta_out


def edit_script_body_bytes(
    data: bytes,
    kind: str,
    *,
    tag_by_name: dict[str, dict],
    slot: str | None = None,
    script: str | None = None,
    slots: dict[str, str] | None = None,
    condition: str | None = None,
    trigger: str | None = None,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
    while_running_ms: int | None = None,
    while_down_ms: int | None = None,
    while_showing_ms: int | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Compile and splice script body/expression slot(s) offline into binary script or ``.win`` bytes.

    Updates ONLY the targeted slot(s) (re-compiling their ``0x802C``/``0x802B``/``0x802D``
    bytecode via :mod:`windowsmaker_mcp.qscript`) and optional trigger/metadata while
    preserving every untouched slot's source & compiled bytecode **byte-for-byte**.

    Raises :class:`qscript.UnsupportedQuickScriptError` if any edited body/expression/trigger
    uses an unknown tag, unverified construct, or parameterized QuickFunction.
    """
    slot_updates, norm_trigger, meta_updates = _normalize_body_edit_inputs(
        kind,
        slot=slot,
        script=script,
        slots=slots,
        condition=condition,
        trigger=trigger,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        while_running_ms=while_running_ms,
        while_down_ms=while_down_ms,
        while_showing_ms=while_showing_ms,
    )

    if kind == 'window':
        return _edit_window_script_body_bytes(
            data,
            slot_updates,
            tag_by_name,
            while_showing_ms=int(meta_updates['while_showing_ms']) if 'while_showing_ms' in meta_updates else None,
        )

    orig_records = tlv.parse(data, stop_at_sentinel=False, strict=True)
    if kind == 'quickfunction' and slot_updates:
        qf_name_idx = _find_record_index(orig_records, RID_QF_NAME)
        qf_name = tlv.decode_tlv_text(orig_records[qf_name_idx].payload) if qf_name_idx is not None else ''
        _assert_quickfunction_parameterless(orig_records, name=qf_name)

    records = list(orig_records)
    flag_rid, slot_specs = _STANDALONE_SLOT_SPECS[kind]
    spec_by_name = {s_name: (s_idx, s_rid, is_expr) for s_idx, (s_name, s_rid, is_expr) in enumerate(slot_specs)}

    compiled_tag_ids: set[int] = set()
    edited_slots: list[str] = []

    if slot_updates:
        # Locate canonical slot spans when all N flag records are present (100% of real InTouch files).
        flag_indices = [i for i, r in enumerate(records) if r.rid == flag_rid and r.count == 1]
        canonical_spans: dict[str, tuple[int, int, bytes | None]] = {}
        if len(flag_indices) == len(slot_specs):
            for s_idx, (s_name, s_rid, _is_expr) in enumerate(slot_specs):
                f_idx = flag_indices[s_idx]
                span_end = f_idx + 1
                existing_src: bytes | None = None
                if span_end < len(records) and records[span_end].rid == s_rid:
                    existing_src = records[span_end].payload
                    span_end = _consume_compiled_records(records, span_end + 1)
                canonical_spans[s_name] = (f_idx, span_end, existing_src)

            # Capture bytecode snapshots of all UNTOUCHED slots to prove byte-identity after splice.
            untouched_bc_before = {
                s_name: _extract_compiled_records(records[start:end])
                for s_name, (start, end, _) in canonical_spans.items()
                if s_name not in slot_updates
            }

            # Build replacements first (so any UnsupportedQuickScriptError fails cleanly before mutation).
            replacements: list[tuple[int, int, list[tlv.TlvRecord]]] = []
            for s_name, new_text in slot_updates.items():
                _, s_rid, is_expr = spec_by_name[s_name]
                start, end, existing_src = canonical_spans[s_name]
                if new_text == '':
                    new_recs = [tlv.build_record(flag_rid, tlv.encode_i32(0))]
                else:
                    compiled_recs, compiled = _compile_slot_records(
                        s_rid,
                        new_text,
                        tag_by_name,
                        is_expression=is_expr,
                        existing_payload=existing_src,
                        label=f'{kind}.{s_name}',
                    )
                    compiled_tag_ids.update(compiled.tag_ids)
                    new_recs = [tlv.build_record(flag_rid, tlv.encode_i32(1)), *compiled_recs]
                replacements.append((start, end, new_recs))
                edited_slots.append(s_name)

            # Apply in reverse order so earlier indices stay valid.
            for start, end, new_recs in sorted(replacements, key=lambda item: item[0], reverse=True):
                records[start:end] = new_recs

            # Verify every untouched slot's bytecode is byte-for-byte identical.
            after_flags = [i for i, r in enumerate(records) if r.rid == flag_rid and r.count == 1]
            if len(after_flags) == len(slot_specs):
                for s_idx, (s_name, s_rid, _is_expr) in enumerate(slot_specs):
                    if s_name in untouched_bc_before:
                        af_idx = after_flags[s_idx]
                        a_end = af_idx + 1
                        if a_end < len(records) and records[a_end].rid == s_rid:
                            a_end = _consume_compiled_records(records, a_end + 1)
                        if _extract_compiled_records(records[af_idx:a_end]) != untouched_bc_before[s_name]:
                            raise RuntimeError(f'Untouched slot {kind}.{s_name} bytecode integrity check failed')
        else:
            # Minimal synthetic file fallback: locate by source RID or insert before timers/end marker.
            for s_name, new_text in slot_updates.items():
                _, s_rid, is_expr = spec_by_name[s_name]
                src_idx = _find_record_index(records, s_rid)
                existing_src = records[src_idx].payload if src_idx is not None else None
                if new_text == '':
                    new_recs = [tlv.build_record(flag_rid, tlv.encode_i32(0))]
                else:
                    compiled_recs, compiled = _compile_slot_records(
                        s_rid,
                        new_text,
                        tag_by_name,
                        is_expression=is_expr,
                        existing_payload=existing_src,
                        label=f'{kind}.{s_name}',
                    )
                    compiled_tag_ids.update(compiled.tag_ids)
                    new_recs = [tlv.build_record(flag_rid, tlv.encode_i32(1)), *compiled_recs]

                if src_idx is not None:
                    start = src_idx - 1 if (src_idx > 0 and records[src_idx - 1].rid == flag_rid) else src_idx
                    end = _consume_compiled_records(records, src_idx + 1)
                    records[start:end] = new_recs
                elif new_text != '':
                    insert_at = _insertion_index_before_end(records, kind)
                    for stop_rid in (
                        RID_COND_WHILE_FALSE_MS, RID_COND_WHILE_TRUE_MS,
                        RID_APP_WHILE_RUNNING_MS, RID_KEY_WHILE_DOWN_MS, RID_KEY_CODE,
                    ):
                        t_idx = _find_record_index(records, stop_rid)
                        if t_idx is not None and t_idx < insert_at:
                            insert_at = t_idx
                    records[insert_at:insert_at] = new_recs
                edited_slots.append(s_name)

    # Update Data Change trigger (0x00F8 tag ID + 0x0116 tag name + 0x00F9 dotfield=0) if requested.
    resolved_trigger: str | None = None
    if norm_trigger is not None:
        trig_id, canon_tag, _ = _resolve_tag_entry(norm_trigger, tag_by_name)
        resolved_trigger = canon_tag
        compiled_tag_ids.add(trig_id)

        # Determine canonical insertion anchor before 0x00F5 / 0x00F6 / end marker.
        def _dch_trigger_anchor() -> int:
            for anchor_rid in (RID_DCH_FLAG, RID_DCH_SCRIPT):
                a_idx = _find_record_index(records, anchor_rid)
                if a_idx is not None:
                    return a_idx
            return _insertion_index_before_end(records, 'data_change')

        id_idx = _find_record_index(records, RID_DCH_TRIGGER_ID)
        name_idx = _find_record_index(records, RID_DCH_TRIGGER_NAME)
        df_idx = _find_record_index(records, RID_DCH_TRIGGER_DOTFIELD)

        if id_idx is not None:
            records[id_idx] = tlv.build_record(RID_DCH_TRIGGER_ID, tlv.encode_u32(trig_id))
        else:
            ins = name_idx if name_idx is not None else _dch_trigger_anchor()
            records.insert(ins, tlv.build_record(RID_DCH_TRIGGER_ID, tlv.encode_u32(trig_id)))
            name_idx = _find_record_index(records, RID_DCH_TRIGGER_NAME)
            df_idx = _find_record_index(records, RID_DCH_TRIGGER_DOTFIELD)

        existing_trig_payload = records[name_idx].payload if name_idx is not None else None
        trig_name_payload = _encode_script_text(canon_tag, existing_trig_payload, field_name='trigger')
        if name_idx is not None:
            records[name_idx] = tlv.build_record(RID_DCH_TRIGGER_NAME, trig_name_payload)
        else:
            ins = (_find_record_index(records, RID_DCH_TRIGGER_ID) or -1) + 1
            if ins == 0:
                ins = _dch_trigger_anchor()
            records.insert(ins, tlv.build_record(RID_DCH_TRIGGER_NAME, trig_name_payload))
            df_idx = _find_record_index(records, RID_DCH_TRIGGER_DOTFIELD)

        if df_idx is not None:
            records[df_idx] = tlv.build_record(RID_DCH_TRIGGER_DOTFIELD, tlv.encode_i32(0))
        else:
            ins = (_find_record_index(records, RID_DCH_TRIGGER_NAME) or -1) + 1
            if ins == 0:
                ins = _dch_trigger_anchor()
            records.insert(ins, tlv.build_record(RID_DCH_TRIGGER_DOTFIELD, tlv.encode_i32(0)))

    intermediate = tlv.serialize(records)
    if meta_updates:
        resolved_every_ms = (
            every_ms
            if every_ms is not None
            else (
                while_running_ms
                if kind == 'application'
                else (while_down_ms if kind == 'key' else None)
            )
        )
        updated_bytes, _ = edit_script_metadata_bytes(
            intermediate,
            kind,
            comment=comment,
            every_ms=resolved_every_ms,
            while_true_ms=while_true_ms,
            while_false_ms=while_false_ms,
            allow_empty=True,
        )
    else:
        updated_bytes = intermediate

    # Strict re-parse sanity check.
    tlv.parse(updated_bytes, stop_at_sentinel=False, strict=True)

    summary: dict[str, Any] = {
        'slots': dict(slot_updates),
        'edited_slots': edited_slots,
        'metadata': dict(meta_updates),
        'tag_ids': sorted(compiled_tag_ids),
    }
    if resolved_trigger is not None:
        summary['trigger'] = resolved_trigger
    return updated_bytes, summary


def build_condition_script_bytes(
    *,
    number: int,
    condition: str,
    tag_by_name: dict[str, dict],
    on_true: str = '',
    while_true: str = '',
    on_false: str = '',
    while_false: str = '',
    comment: str = '',
    while_true_ms: int = 0,
    while_false_ms: int = 0,
    format_version: int = FORMAT_VERSION_2012,
) -> tuple[bytes, dict[str, Any]]:
    """Build authentic binary ``.csc`` condition script bytes from scratch with compiled bytecode."""
    if not isinstance(number, int) or isinstance(number, bool) or not (1 <= number <= MAX_SCRIPT_NUMBER):
        raise ValueError(f'Script number must be an integer between 1 and {MAX_SCRIPT_NUMBER}: {number!r}')
    if format_version not in SUPPORTED_FORMAT_VERSIONS:
        raise ValueError(f'Unsupported format_version {format_version!r}; expected 2020 or 2160')

    norm_cond = _validate_script_text(condition, field_name='condition', allow_empty=False)
    norm_comment = _validate_comment(comment)
    wt_ms = _validate_every_ms(while_true_ms, field_name='while_true_ms')
    wf_ms = _validate_every_ms(while_false_ms, field_name='while_false_ms')

    norm_bodies = {
        'on_false': _validate_script_text(on_false, field_name='on_false', allow_empty=True),
        'while_false': _validate_script_text(while_false, field_name='while_false', allow_empty=True),
        'on_true': _validate_script_text(on_true, field_name='on_true', allow_empty=True),
        'while_true': _validate_script_text(while_true, field_name='while_true', allow_empty=True),
    }

    compiled_tag_ids: set[int] = set()
    cond_recs, cond_comp = _compile_slot_records(
        RID_COND_EXPR,
        norm_cond,
        tag_by_name,
        is_expression=True,
        existing_payload=None,
        label='condition.condition',
    )
    compiled_tag_ids.update(cond_comp.tag_ids)

    records: list[tlv.TlvRecord] = [
        tlv.build_record(RID_COND_START),
        tlv.build_record(_RID_FORMAT_VERSION, tlv.encode_i32(format_version)),
        tlv.build_record(RID_COND_ID, tlv.encode_i32(number)),
        tlv.build_record(RID_COND_COMMENT, _encode_script_text(norm_comment, None, field_name='comment')),
        tlv.build_record(RID_SLOT_FLAG, tlv.encode_i32(1)),
        *cond_recs,
    ]

    for s_name, s_rid in (
        ('on_false', RID_COND_ON_FALSE),
        ('while_false', RID_COND_WHILE_FALSE),
        ('on_true', RID_COND_ON_TRUE),
        ('while_true', RID_COND_WHILE_TRUE),
    ):
        body = norm_bodies[s_name]
        if body:
            body_recs, body_comp = _compile_slot_records(
                s_rid,
                body,
                tag_by_name,
                is_expression=False,
                existing_payload=None,
                label=f'condition.{s_name}',
            )
            compiled_tag_ids.update(body_comp.tag_ids)
            records.append(tlv.build_record(RID_SLOT_FLAG, tlv.encode_i32(1)))
            records.extend(body_recs)
        else:
            records.append(tlv.build_record(RID_SLOT_FLAG, tlv.encode_i32(0)))

    records.extend([
        tlv.build_record(RID_COND_WHILE_FALSE_MS, tlv.encode_i32(wf_ms)),
        tlv.build_record(RID_COND_WHILE_TRUE_MS, tlv.encode_i32(wt_ms)),
        tlv.build_record(RID_COND_END),
        tlv.build_record(0),
    ])

    raw = tlv.serialize(records)
    tlv.parse(raw, stop_at_sentinel=False, strict=True)
    return raw, {
        'condition': norm_cond,
        'comment': norm_comment,
        **norm_bodies,
        'while_true_ms': wt_ms,
        'while_false_ms': wf_ms,
        'format_version': format_version,
        'tag_ids': sorted(compiled_tag_ids),
    }


def build_data_change_script_bytes(
    *,
    number: int,
    tag: str,
    script: str,
    tag_by_name: dict[str, dict],
    format_version: int = FORMAT_VERSION_2012,
) -> tuple[bytes, dict[str, Any]]:
    """Build authentic binary ``.dch`` data change script bytes from scratch with compiled bytecode."""
    if not isinstance(number, int) or isinstance(number, bool) or not (1 <= number <= MAX_SCRIPT_NUMBER):
        raise ValueError(f'Script number must be an integer between 1 and {MAX_SCRIPT_NUMBER}: {number!r}')
    if format_version not in SUPPORTED_FORMAT_VERSIONS:
        raise ValueError(f'Unsupported format_version {format_version!r}; expected 2020 or 2160')

    trig_id, canon_tag, _ = _resolve_tag_entry(tag, tag_by_name)
    norm_script = _validate_script_text(script, field_name='script', allow_empty=True)

    compiled_tag_ids: set[int] = {trig_id}
    records: list[tlv.TlvRecord] = [
        tlv.build_record(_RID_DCH_START_MARKER),
        tlv.build_record(_RID_FORMAT_VERSION, tlv.encode_i32(format_version)),
        tlv.build_record(RID_DCH_ID, tlv.encode_i32(number)),
        tlv.build_record(RID_DCH_TRIGGER_ID, tlv.encode_u32(trig_id)),
        tlv.build_record(RID_DCH_TRIGGER_NAME, _encode_script_text(canon_tag, None, field_name='tag')),
        tlv.build_record(RID_DCH_TRIGGER_DOTFIELD, tlv.encode_i32(0)),
    ]

    if norm_script:
        body_recs, body_comp = _compile_slot_records(
            RID_DCH_SCRIPT,
            norm_script,
            tag_by_name,
            is_expression=False,
            existing_payload=None,
            label='data_change.script',
        )
        compiled_tag_ids.update(body_comp.tag_ids)
        records.append(tlv.build_record(RID_DCH_FLAG, tlv.encode_i32(1)))
        records.extend(body_recs)
    else:
        records.append(tlv.build_record(RID_DCH_FLAG, tlv.encode_i32(0)))

    records.extend([
        tlv.build_record(RID_DCH_END),
        tlv.build_record(0),
    ])

    raw = tlv.serialize(records)
    tlv.parse(raw, stop_at_sentinel=False, strict=True)
    return raw, {
        'tag': canon_tag,
        'trigger_tag_id': trig_id,
        'script': norm_script,
        'format_version': format_version,
        'tag_ids': sorted(compiled_tag_ids),
    }


# ------------------------------------------------------------------ script numbering


def next_script_number(
    app: Path,
    kind: str,
    *,
    extra_used: Iterable[int] = (),
    exclude_used: Iterable[int] = (),
) -> int:
    """Return the next unused positive 8-digit decimal script number for ``kind``."""
    _validate_kind(kind, allowed=DUPLICATABLE_KINDS, context='script numbering')
    app_path = _ensure_app_dir(app)
    ext = SCRIPT_EXTENSIONS[kind].casefold()
    bak_ext = BACKUP_EXTENSIONS[kind].casefold()

    excluded: set[int] = {n for n in exclude_used if isinstance(n, int) and not isinstance(n, bool) and n > 0}
    used: set[int] = set()
    for child in app_path.iterdir():
        suffix = child.suffix.casefold()
        if suffix not in (ext, bak_ext):
            continue
        match = _NUMBERED_FILE_RE.fullmatch(child.name)
        if match:
            num = int(match.group(1))
            if num > 0 and num not in excluded:
                used.add(num)
    for num in extra_used:
        if isinstance(num, int) and not isinstance(num, bool) and num > 0:
            used.add(num)

    candidate = max(used, default=0) + 1
    if candidate <= MAX_SCRIPT_NUMBER:
        return candidate
    for num in range(1, MAX_SCRIPT_NUMBER + 1):
        if num not in used:
            return num
    raise ValueError(f'No unused script numbers available for {kind} in range 1..{MAX_SCRIPT_NUMBER}')


def script_file_name(kind: str, number: int) -> str:
    """Return canonical 8-digit decimal filename (e.g. ``00000004.csc``)."""
    _validate_kind(kind, allowed=DELETABLE_KINDS, context='script filename')
    if not isinstance(number, int) or isinstance(number, bool) or not (1 <= number <= MAX_SCRIPT_NUMBER):
        raise ValueError(f'Script number must be an integer between 1 and {MAX_SCRIPT_NUMBER}: {number!r}')
    return f'{number:08d}{SCRIPT_EXTENSIONS[kind]}'


# ------------------------------------------------------------------ public single-op APIs


def update_script_metadata(
    app: Path,
    kind: str,
    name: str | None = None,
    *,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
) -> dict:
    """Losslessly update script metadata (``comment``, ``every_ms``, ``while_false_ms``).

    Preserves every ``0x802B``/``0x802C``/``0x802D`` compiled bytecode record byte-for-byte,
    writes atomically via sibling temp file + ``os.replace``, and verifies re-parse via
    :func:`windowsmaker_mcp.binscripts.read_all`.
    """
    app_path = _ensure_app_dir(app)
    _validate_kind(kind, allowed=ALL_SCRIPT_KINDS, context='metadata update')
    # Validate requested metadata early so invalid requests fail cleanly even if target lookup is checked.
    _validate_metadata_request(
        kind,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        allow_empty=False,
    )

    target_path, before_entry, _ = _locate_script(app_path, kind, name)
    original_bytes = _read_script_bytes(target_path)
    orig_records = tlv.parse(original_bytes, stop_at_sentinel=False, strict=True)

    updated_bytes, updates = edit_script_metadata_bytes(
        original_bytes,
        kind,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        allow_empty=False,
    )
    changed = updated_bytes != original_bytes
    if changed:
        common.atomic_write_bytes(target_path, updated_bytes)

    # Post-write verification: bytecode byte-identity on disk AND binscripts.read_all re-parse.
    disk_bytes = _read_script_bytes(target_path)
    _assert_bytecode_preserved(orig_records, disk_bytes, label=target_path.name)

    after_snapshot = binscripts.read_all(app_path)
    if any(err['file'].casefold() == target_path.name.casefold() for err in after_snapshot['errors']):
        raise RuntimeError(f'Post-write binscripts.read_all failed for {target_path.name}')

    if kind == 'application':
        after_entry = after_snapshot['application']
    else:
        after_entry = next(
            (e for e in after_snapshot[kind] if e['file'].casefold() == target_path.name.casefold()),
            None,
        )
    if after_entry is None:
        raise RuntimeError(f'Post-write verification could not reload {target_path.name}')
    for field, expected_val in updates.items():
        if after_entry.get(field) != expected_val:
            raise RuntimeError(
                f'Post-write verification mismatch on {target_path.name}.{field}: '
                f'expected {expected_val!r}, got {after_entry.get(field)!r}'
            )

    return {
        'action': 'update_metadata',
        'kind': kind,
        'name': _canonical_entry_name(kind, after_entry),
        'file': target_path.name,
        'updated': updates,
        'changed': changed,
        'bytecode_records_preserved': len(_extract_compiled_records(orig_records)),
        'before': {k: before_entry.get(k) for k in updates},
        'after': {k: after_entry.get(k) for k in updates},
    }


def delete_script(app: Path, kind: str, name: str) -> dict:
    """Delete a standalone script file offline along with any matching backup sidecar.

    Supports ``condition``, ``data_change``, ``quickfunction``, ``key``, and ``activex_event``.
    Refuses ``application`` (``applogic.lgc``) and ``window`` scripts with ``ValueError``.
    """
    app_path = _ensure_app_dir(app)
    if kind == 'application':
        raise ValueError('Cannot delete application script (applogic.lgc) offline')
    if kind == 'window':
        raise ValueError('Cannot delete window scripts via scriptfiles; edit the window instead')
    _validate_kind(kind, allowed=DELETABLE_KINDS, context='delete')

    target_path, entry, _ = _locate_script(app_path, kind, name)
    canonical_name = _canonical_entry_name(kind, entry)
    backup_ext = BACKUP_EXTENSIONS[kind]
    targets = {
        target_path.name.casefold(),
        f'{target_path.stem}{backup_ext}'.casefold(),
    }

    removed: list[str] = []
    for child in sorted(app_path.iterdir(), key=lambda p: p.name.casefold()):
        if child.name.casefold() in targets and _safe_unlink(child):
            removed.append(child.name)

    return {
        'action': 'delete',
        'kind': kind,
        'name': canonical_name,
        'file': target_path.name,
        'removed_files': removed,
    }


def duplicate_script(
    app: Path,
    kind: str,
    source_name: str,
    *,
    new_name: str | None = None,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
) -> dict:
    """Clone an existing script offline to the next unused 8-digit numbered file.

    Supports ``condition`` (``.csc``), ``data_change`` (``.dch``), ``key`` (``.ksc``),
    and ``quickfunction`` (``.nmd``). For ``quickfunction``, ``new_name`` is required,
    must be a valid unique QuickFunction identifier, and updates TLV record ``0x011F``
    while keeping compiled body bytecode byte-for-byte identical.
    """
    app_path = _ensure_app_dir(app)
    _validate_kind(kind, allowed=DUPLICATABLE_KINDS, context='duplicate')

    if kind == 'quickfunction':
        if new_name is None:
            raise ValueError('new_name is required when duplicating a quickfunction script')
        validate_quickfunction_name(new_name)
    elif new_name is not None:
        raise ValueError(f'new_name is only supported when duplicating quickfunction scripts, not {kind!r}')

    _validate_metadata_request(
        kind,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        allow_empty=True,
    )

    src_path, src_entry, snapshot = _locate_script(app_path, kind, source_name)
    if kind == 'quickfunction':
        wanted_new = new_name.casefold()  # type: ignore[union-attr]
        if any((q.get('name') or '').casefold() == wanted_new for q in snapshot['quickfunction']):
            raise ValueError(f'A quickfunction named {new_name!r} already exists')

    original_bytes = _read_script_bytes(src_path)
    orig_records = tlv.parse(original_bytes, stop_at_sentinel=False, strict=True)

    new_number = next_script_number(app_path, kind)
    new_filename = script_file_name(kind, new_number)
    new_path = app_path / new_filename

    cloned_bytes, meta_updates = _build_cloned_script_bytes(
        original_bytes,
        kind,
        new_number=new_number,
        new_name=new_name,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
    )
    common.atomic_write_bytes(new_path, cloned_bytes)

    # Post-write verification: bytecode byte-identity + binscripts.read_all re-parse.
    disk_bytes = _read_script_bytes(new_path)
    _assert_bytecode_preserved(orig_records, disk_bytes, label=new_filename)

    after_snapshot = binscripts.read_all(app_path)
    if any(err['file'].casefold() == new_filename.casefold() for err in after_snapshot['errors']):
        raise RuntimeError(f'Post-write binscripts.read_all failed for {new_filename}')
    cloned_entry = next(
        (e for e in after_snapshot[kind] if e['file'].casefold() == new_filename.casefold()),
        None,
    )
    if cloned_entry is None:
        raise RuntimeError(f'Post-write verification could not reload cloned script {new_filename}')
    if kind == 'quickfunction' and cloned_entry.get('name') != new_name:
        raise RuntimeError(
            f'Post-write verification mismatch on {new_filename}.name: '
            f'expected {new_name!r}, got {cloned_entry.get("name")!r}'
        )
    for field, expected_val in meta_updates.items():
        if cloned_entry.get(field) != expected_val:
            raise RuntimeError(
                f'Post-write verification mismatch on {new_filename}.{field}: '
                f'expected {expected_val!r}, got {cloned_entry.get(field)!r}'
            )

    return {
        'action': 'duplicate',
        'kind': kind,
        'source_name': _canonical_entry_name(kind, src_entry),
        'source_file': src_path.name,
        'name': _canonical_entry_name(kind, cloned_entry),
        'file': new_filename,
        'number': new_number,
        'updated': meta_updates,
        'bytecode_records_preserved': len(_extract_compiled_records(orig_records)),
        'created_files': [new_filename],
    }


def _find_tagname_x(app_path: Path) -> Path | None:
    direct = app_path / 'tagname.x'
    if direct.is_file():
        return direct
    try:
        for entry in app_path.iterdir():
            if entry.is_file() and entry.name.casefold() == 'tagname.x':
                return entry
    except OSError:
        return None
    return None


def _load_tag_by_name(
    app_path: Path,
    tag_by_name: dict[str, dict] | None,
    *,
    action_label: str,
) -> dict[str, dict]:
    if tag_by_name is not None:
        return tag_by_name
    tag_file = _find_tagname_x(app_path)
    if tag_file is None:
        raise ValueError(f"Offline script '{action_label}' requires binary tagname.x in the working copy")
    return tagdb.read_tagname_x(tag_file)['by_name']


def _detect_script_format_version(app_path: Path, format_version: int | None = None) -> int:
    if format_version is not None:
        if (
            not isinstance(format_version, int)
            or isinstance(format_version, bool)
            or format_version not in SUPPORTED_FORMAT_VERSIONS
        ):
            raise ValueError(
                f'Unsupported format_version {format_version!r}; '
                f'expected {FORMAT_VERSION_2012} (2012) or {FORMAT_VERSION_2017} (2017)'
            )
        return format_version
    meta = project_meta.detect_project_release(app_path)
    return FORMAT_VERSION_2017 if meta.get('family') == '2017' else FORMAT_VERSION_2012


def _resolve_window_file(app_path: Path, name: str | None) -> tuple[Path, int, str]:
    """Locate an indexed ``winNNNNN.win`` file by window title or filename (case-insensitive)."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'window script name must be a non-empty window title or filename: {name!r}')
    raw = name.strip()
    wanted = raw.casefold()
    entries, _, _ = winfiles.read_index_file(app_path)

    for num, title in entries:
        if title.casefold() == wanted:
            win_path = winfiles.window_file_path(app_path, num)
            if not win_path.is_file():
                raise ValueError(f'Window file missing for {title!r}: {win_path.name}')
            return win_path, num, title

    for num, title in entries:
        fname = winfiles.window_file_name(num)
        if fname.casefold() == wanted or Path(fname).stem.casefold() == wanted:
            win_path = app_path / fname
            if not win_path.is_file():
                raise ValueError(f'Window file missing: {fname}')
            return win_path, num, title

    match = winfiles.WIN_FILE_RE.fullmatch(raw)
    if match:
        num = int(match.group(1))
        win_path = winfiles.window_file_path(app_path, num)
        if win_path.is_file():
            meta = binscripts.window_header(win_path)
            return win_path, num, meta.get('title') or win_path.name

    available = [title for _, title in entries][:10]
    raise ValueError(f'Window not found: {name!r}. Available: {available}')


def _verify_all_bytecode_in_records(records: Sequence[tlv.TlvRecord], *, label: str) -> int:
    """Verify every ``(0x802C, 0x802B, 0x802D+)`` block in ``records`` via ``bytecode.inspect_bytecode_tag_refs``."""
    idx = 0
    n = len(records)
    block_count = 0
    while idx < n:
        if records[idx].rid == bytecode.RID_BYTECODE_LEN:
            block_end = _consume_compiled_records(records, idx)
            _verify_compiled_tlv_records(records[idx:block_end], label=label)
            block_count += 1
            idx = block_end
        else:
            idx += 1
    return block_count


def set_script_body(
    app: Path,
    kind: str,
    name: str | None = None,
    *,
    tag_by_name: dict[str, dict] | None = None,
    slot: str | None = None,
    script: str | None = None,
    slots: dict[str, str] | None = None,
    condition: str | None = None,
    trigger: str | None = None,
    comment: str | None = None,
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int | None = None,
    while_running_ms: int | None = None,
    while_down_ms: int | None = None,
    while_showing_ms: int | None = None,
) -> dict[str, Any]:
    """Compile and update script body/expression slot(s) 100% offline via ``qscript`` + ``tagname.x``.

    Supports ``application`` (``applogic.lgc``), ``condition`` (``*.csc``), ``data_change``
    (``*.dch``), ``key`` (``*.ksc``), ``quickfunction`` (``*.nmd``, parameterless),
    ``window`` (``win*.win`` header scripts, preserving the object section byte-for-byte
    and invalidating stale caches), and ``activex_event`` (pure QuickScript only).
    """
    app_path = _ensure_app_dir(app)
    _validate_kind(kind, allowed=BODY_EDITABLE_KINDS, context='body edit')
    resolved_tags = _load_tag_by_name(app_path, tag_by_name, action_label='set_body')

    if kind == 'window':
        win_path, win_num, canon_title = _resolve_window_file(app_path, name)
        original_bytes = _read_script_bytes(win_path)
        before_scripts = _parse_window_scripts_from_bytes(original_bytes)
        _, orig_tail = winfiles.split_win_header(original_bytes)

        updated_bytes, summary = edit_script_body_bytes(
            original_bytes,
            'window',
            tag_by_name=resolved_tags,
            slot=slot,
            script=script,
            slots=slots,
            every_ms=every_ms,
            while_showing_ms=while_showing_ms,
        )
        changed = updated_bytes != original_bytes
        if changed:
            common.atomic_write_bytes(win_path, updated_bytes)
        removed_caches = winfiles.invalidate_window_caches(app_path, win_num, delete_win=False)

        # Post-write verification: tail byte-identity + binscripts.read_win_metadata re-parse.
        disk_bytes = _read_script_bytes(win_path)
        _, disk_tail = winfiles.split_win_header(disk_bytes)
        if disk_tail != orig_tail:
            raise RuntimeError(f'Post-write verification failed: object section changed in {win_path.name}')
        after_meta = binscripts.read_win_metadata(win_path)['scripts']
        for s_name, expected_text in summary['slots'].items():
            if after_meta.get(s_name) != expected_text:
                raise RuntimeError(
                    f'Post-write verification mismatch on {win_path.name}.{s_name}: '
                    f'expected {expected_text!r}, got {after_meta.get(s_name)!r}'
                )
        if 'while_showing_ms' in summary and after_meta.get('while_showing_ms') != summary['while_showing_ms']:
            raise RuntimeError(
                f'Post-write verification mismatch on {win_path.name}.while_showing_ms: '
                f'expected {summary["while_showing_ms"]!r}, got {after_meta.get("while_showing_ms")!r}'
            )

        tracked_keys = [*summary['slots'].keys()]
        if 'while_showing_ms' in summary:
            tracked_keys.append('while_showing_ms')
        return {
            'action': 'set_body',
            'kind': 'window',
            'name': canon_title,
            'window': canon_title,
            'number': win_num,
            'file': win_path.name,
            'edited_slots': summary['edited_slots'],
            'changed': changed,
            'before': {k: before_scripts.get(k) for k in tracked_keys},
            'after': {k: after_meta.get(k) for k in tracked_keys},
            'tag_ids': summary['tag_ids'],
            'removed_caches': removed_caches,
        }

    target_path, before_entry, _ = _locate_script(app_path, kind, name)
    original_bytes = _read_script_bytes(target_path)
    updated_bytes, summary = edit_script_body_bytes(
        original_bytes,
        kind,
        tag_by_name=resolved_tags,
        slot=slot,
        script=script,
        slots=slots,
        condition=condition,
        trigger=trigger,
        comment=comment,
        every_ms=every_ms,
        while_true_ms=while_true_ms,
        while_false_ms=while_false_ms,
        while_running_ms=while_running_ms,
        while_down_ms=while_down_ms,
    )
    changed = updated_bytes != original_bytes
    if changed:
        common.atomic_write_bytes(target_path, updated_bytes)

    # Post-write verification: strict TLV parse + binscripts.read_all field match.
    disk_bytes = _read_script_bytes(target_path)
    tlv.parse(disk_bytes, stop_at_sentinel=False, strict=True)

    after_snapshot = binscripts.read_all(app_path)
    if any(err['file'].casefold() == target_path.name.casefold() for err in after_snapshot['errors']):
        raise RuntimeError(f'Post-write binscripts.read_all failed for {target_path.name}')
    if kind == 'application':
        after_entry = after_snapshot['application']
    else:
        after_entry = next(
            (e for e in after_snapshot[kind] if e['file'].casefold() == target_path.name.casefold()),
            None,
        )
    if after_entry is None:
        raise RuntimeError(f'Post-write verification could not reload {target_path.name}')

    expected_fields: dict[str, Any] = {**summary['slots'], **summary['metadata']}
    if 'trigger' in summary:
        expected_fields['tag'] = summary['trigger']
    for field, expected_val in expected_fields.items():
        if after_entry.get(field) != expected_val:
            raise RuntimeError(
                f'Post-write verification mismatch on {target_path.name}.{field}: '
                f'expected {expected_val!r}, got {after_entry.get(field)!r}'
            )

    return {
        'action': 'set_body',
        'kind': kind,
        'name': _canonical_entry_name(kind, after_entry),
        'file': target_path.name,
        'edited_slots': summary['edited_slots'],
        'changed': changed,
        'before': {k: before_entry.get(k) for k in expected_fields},
        'after': {k: after_entry.get(k) for k in expected_fields},
        'tag_ids': summary['tag_ids'],
    }


def create_script(
    app: Path,
    kind: str,
    *,
    tag_by_name: dict[str, dict] | None = None,
    condition: str | None = None,
    tag: str | None = None,
    trigger: str | None = None,
    script: str | None = None,
    on_true: str = '',
    while_true: str = '',
    on_false: str = '',
    while_false: str = '',
    comment: str = '',
    every_ms: int | None = None,
    while_true_ms: int | None = None,
    while_false_ms: int = 0,
    format_version: int | None = None,
) -> dict[str, Any]:
    """Create a brand-new ``condition`` (``*.csc``) or ``data_change`` (``*.dch``) script 100% offline.

    Allocates the next unused 8-digit numbered filename via :func:`next_script_number`,
    compiles all expressions/bodies with :mod:`windowsmaker_mcp.qscript`, writes atomically,
    and verifies re-parse through :func:`binscripts.read_all` and
    :func:`bytecode.inspect_bytecode_tag_refs`.
    """
    app_path = _ensure_app_dir(app)
    _validate_kind(kind, allowed=CREATABLE_KINDS, context='create')
    resolved_tags = _load_tag_by_name(app_path, tag_by_name, action_label='create')
    resolved_ver = _detect_script_format_version(app_path, format_version=format_version)

    number = next_script_number(app_path, kind)
    filename = script_file_name(kind, number)
    new_path = app_path / filename

    if kind == 'condition':
        if condition is None:
            raise ValueError('condition expression is required when creating a condition script')
        if tag is not None or trigger is not None or script is not None:
            raise ValueError('tag/trigger/script are not valid when creating a condition script')
        if every_ms is not None and while_true_ms is not None:
            raise ValueError("Specify either 'every_ms' or 'while_true_ms', not both")
        wt_ms = every_ms if every_ms is not None else (while_true_ms if while_true_ms is not None else 0)
        raw_bytes, summary = build_condition_script_bytes(
            number=number,
            condition=condition,
            tag_by_name=resolved_tags,
            on_true=on_true,
            while_true=while_true,
            on_false=on_false,
            while_false=while_false,
            comment=comment,
            while_true_ms=wt_ms,
            while_false_ms=while_false_ms,
            format_version=resolved_ver,
        )
        expected_fields = {
            'condition': summary['condition'],
            'comment': summary['comment'],
            'on_true': summary['on_true'],
            'while_true': summary['while_true'],
            'on_false': summary['on_false'],
            'while_false': summary['while_false'],
            'while_true_ms': summary['while_true_ms'],
            'while_false_ms': summary['while_false_ms'],
        }
    else:  # data_change
        if tag is not None and trigger is not None:
            raise ValueError("Specify either 'tag' or 'trigger', not both")
        chosen_tag = tag if tag is not None else trigger
        if chosen_tag is None:
            raise ValueError('tag (or trigger) is required when creating a data_change script')
        if script is None:
            raise ValueError('script body is required when creating a data_change script')
        if condition is not None or any((on_true, while_true, on_false, while_false, comment)):
            raise ValueError('condition script fields are not valid when creating a data_change script')
        if every_ms is not None or while_true_ms is not None or while_false_ms != 0:
            raise ValueError('Timer fields are not valid when creating a data_change script')
        raw_bytes, summary = build_data_change_script_bytes(
            number=number,
            tag=chosen_tag,
            script=script,
            tag_by_name=resolved_tags,
            format_version=resolved_ver,
        )
        expected_fields = {
            'tag': summary['tag'],
            'script': summary['script'],
        }

    common.atomic_write_bytes(new_path, raw_bytes)

    # Post-write verification: strict TLV + bytecode.inspect_bytecode_tag_refs + binscripts.read_all.
    disk_bytes = _read_script_bytes(new_path)
    disk_recs = tlv.parse(disk_bytes, stop_at_sentinel=False, strict=True)
    _verify_all_bytecode_in_records(disk_recs, label=filename)

    after_snapshot = binscripts.read_all(app_path)
    if any(err['file'].casefold() == filename.casefold() for err in after_snapshot['errors']):
        raise RuntimeError(f'Post-write binscripts.read_all failed for {filename}')
    created_entry = next(
        (e for e in after_snapshot[kind] if e['file'].casefold() == filename.casefold()),
        None,
    )
    if created_entry is None:
        raise RuntimeError(f'Post-write verification could not reload created script {filename}')
    for field, expected_val in expected_fields.items():
        if created_entry.get(field) != expected_val:
            raise RuntimeError(
                f'Post-write verification mismatch on {filename}.{field}: '
                f'expected {expected_val!r}, got {created_entry.get(field)!r}'
            )

    return {
        'action': 'create',
        'kind': kind,
        'name': _canonical_entry_name(kind, created_entry),
        'file': filename,
        'number': number,
        'format_version': resolved_ver,
        'tag_ids': summary['tag_ids'],
        'created_files': [filename],
        'entry': created_entry,
    }


# ------------------------------------------------------------------ op normalization & classification


def _pick_alias(op: dict, canonical: str, aliases: tuple[str, ...]) -> tuple[object, set[str]]:
    present = [k for k in (canonical, *aliases) if k in op]
    if len(present) > 1:
        raise ValueError(f'Conflicting keys for {canonical!r}: {present}')
    if not present:
        return None, set()
    return op[present[0]], {present[0]}


def _normalize_set_body_op(op: dict, *, number: int | None = None) -> dict:
    """Normalize an explicit ``set_body`` op OR a legacy body-edit dict into canonical ``set_body`` form."""
    prefix = f'Change {number}: ' if number is not None else ''
    used: set[str] = set()
    if 'action' in op and 'op' in op:
        raise ValueError(f'{prefix}specify either action or op, not both')
    if 'action' in op:
        used.add('action')
    elif 'op' in op:
        used.add('op')

    if 'kind' not in op:
        raise ValueError(f'{prefix}missing required key "kind" in script body edit: {op!r}')
    kind = op['kind']
    used.add('kind')
    _validate_kind(kind, allowed=BODY_EDITABLE_KINDS, context='body edit')

    name, name_keys = _pick_alias(op, 'name', ('window',) if kind == 'window' else ())
    used |= name_keys

    slot = op.get('slot')
    if 'slot' in op:
        used.add('slot')

    single_text, text_keys = _pick_alias(op, 'script', ('body', 'text'))
    used |= text_keys

    multi_slots, multi_keys = _pick_alias(op, 'slots', ('scripts',))
    used |= multi_keys

    cond_expr = op.get('condition')
    if 'condition' in op:
        used.add('condition')

    trig_val, trig_keys = _pick_alias(op, 'trigger', ('tag',))
    used |= trig_keys

    opt_fields: dict[str, Any] = {}
    for key in ('comment', 'every_ms', 'while_true_ms', 'while_false_ms', 'while_running_ms', 'while_down_ms', 'while_showing_ms'):
        if key in op:
            used.add(key)
            if op[key] is not None:
                opt_fields[key] = op[key]

    extra = set(op) - used
    if extra:
        raise ValueError(f'{prefix}unexpected keys {sorted(extra)} in set_body op: {op!r}')

    slot_updates, norm_trigger, meta_updates = _normalize_body_edit_inputs(
        kind,
        slot=slot,
        script=single_text,  # type: ignore[arg-type]
        slots=multi_slots,  # type: ignore[arg-type]
        condition=cond_expr,
        trigger=trig_val,  # type: ignore[arg-type]
        **opt_fields,
    )

    result: dict[str, Any] = {'action': 'set_body', 'kind': kind}
    if name is not None:
        result['name'] = name
    if slot_updates:
        result['slots'] = slot_updates
    if norm_trigger is not None:
        result['trigger'] = norm_trigger
    result.update(meta_updates)
    return result


def _normalize_create_op(op: dict, *, number: int | None = None) -> dict:
    """Normalize an explicit ``{'action': 'create', ...}`` op for ``condition`` or ``data_change``."""
    prefix = f'Change {number}: ' if number is not None else ''
    used: set[str] = set()
    if 'action' in op and 'op' in op:
        raise ValueError(f'{prefix}specify either action or op, not both')
    if 'action' in op:
        used.add('action')
    elif 'op' in op:
        used.add('op')

    if 'kind' not in op:
        raise ValueError(f'{prefix}missing required key "kind" in create op: {op!r}')
    kind = op['kind']
    used.add('kind')
    _validate_kind(kind, allowed=CREATABLE_KINDS, context='create')

    fmt_ver = op.get('format_version')
    if 'format_version' in op:
        used.add('format_version')

    if kind == 'condition':
        cond_val, cond_keys = _pick_alias(op, 'condition', ('name',))
        used |= cond_keys
        if cond_val is None:
            raise ValueError(f'{prefix}create condition script requires "condition" expression')
        norm_cond = _validate_script_text(cond_val, field_name='condition', allow_empty=False)

        multi_slots, multi_keys = _pick_alias(op, 'slots', ('scripts',))
        used |= multi_keys
        body_map: dict[str, str] = {'on_true': '', 'while_true': '', 'on_false': '', 'while_false': ''}
        if multi_slots is not None:
            if not isinstance(multi_slots, dict):
                raise ValueError(f'{prefix}scripts/slots must be a dict')
            for k, v in multi_slots.items():
                if k not in body_map:
                    raise ValueError(f'{prefix}invalid condition script slot {k!r}')
                body_map[k] = _validate_script_text(v, field_name=f'condition.{k}', allow_empty=True)
        for k in ('on_true', 'while_true', 'on_false', 'while_false'):
            if k in op:
                used.add(k)
                if multi_slots is not None and k in multi_slots:
                    raise ValueError(f'{prefix}conflicting {k!r} specified both directly and in scripts/slots')
                if op[k] is not None:
                    body_map[k] = _validate_script_text(op[k], field_name=f'condition.{k}', allow_empty=True)

        comment_val = ''
        if 'comment' in op:
            used.add('comment')
            if op['comment'] is not None:
                comment_val = _validate_comment(op['comment'])

        wt_val, wt_keys = _pick_alias(op, 'while_true_ms', ('every_ms',))
        used |= wt_keys
        wt_ms = _validate_every_ms(wt_val, field_name='while_true_ms') if wt_val is not None else 0

        wf_ms = 0
        if 'while_false_ms' in op:
            used.add('while_false_ms')
            if op['while_false_ms'] is not None:
                wf_ms = _validate_every_ms(op['while_false_ms'], field_name='while_false_ms')

        extra = set(op) - used
        if extra:
            raise ValueError(f'{prefix}unexpected keys {sorted(extra)} in create condition op: {op!r}')

        res: dict[str, Any] = {
            'action': 'create',
            'kind': 'condition',
            'condition': norm_cond,
            **body_map,
            'comment': comment_val,
            'while_true_ms': wt_ms,
            'while_false_ms': wf_ms,
        }
        if fmt_ver is not None:
            res['format_version'] = fmt_ver
        return res

    # data_change
    tag_val, tag_keys = _pick_alias(op, 'tag', ('trigger', 'name'))
    used |= tag_keys
    if tag_val is None:
        raise ValueError(f'{prefix}create data_change script requires "tag" (or "trigger")')
    if not isinstance(tag_val, str) or not tag_val.strip():
        raise ValueError(f'{prefix}tag must be a non-empty string: {tag_val!r}')

    script_val, script_keys = _pick_alias(op, 'script', ('body', 'text'))
    used |= script_keys
    if script_val is None:
        raise ValueError(f'{prefix}create data_change script requires "script" (or "body"/"text")')
    norm_script = _validate_script_text(script_val, field_name='data_change.script', allow_empty=True)

    extra = set(op) - used
    if extra:
        raise ValueError(f'{prefix}unexpected keys {sorted(extra)} in create data_change op: {op!r}')

    res = {
        'action': 'create',
        'kind': 'data_change',
        'tag': tag_val.strip(),
        'script': norm_script,
    }
    if fmt_ver is not None:
        res['format_version'] = fmt_ver
    return res


def _normalize_op(op: dict) -> dict:
    if not isinstance(op, dict):
        raise ValueError(f'Each script operation must be a dict: {op!r}')
    if 'action' not in op and 'op' not in op:
        return _normalize_set_body_op(op)
    action, action_keys = _pick_alias(op, 'action', ('op',))
    if action not in ALLOWED_BATCH_ACTIONS:
        raise ValueError(
            f'Invalid offline script action {action!r}. Use one of {sorted(ALLOWED_BATCH_ACTIONS)}'
        )
    if action == 'set_body':
        return _normalize_set_body_op(op)
    if action == 'create':
        return _normalize_create_op(op)

    used = set(action_keys)

    if 'kind' not in op:
        raise ValueError(f'Missing required key "kind" in script op: {op!r}')
    kind = op['kind']
    used.add('kind')

    if action == 'delete':
        name = op.get('name')
        if 'name' in op:
            used.add('name')
        extra = set(op) - used
        if extra or 'name' not in op:
            raise ValueError(f'Invalid delete op {op!r}; expected {{action: "delete", kind, name}}')
        return {'action': 'delete', 'kind': kind, 'name': name}

    if action == 'update_metadata':
        allowed_opt = ('name', 'comment', 'every_ms', 'while_true_ms', 'while_false_ms')
        result: dict = {'action': 'update_metadata', 'kind': kind}
        for key in allowed_opt:
            if key in op:
                used.add(key)
                if op[key] is not None:
                    result[key] = op[key]
        extra = set(op) - used
        if extra:
            raise ValueError(f'Unexpected keys {sorted(extra)} in update_metadata op: {op!r}')
        return result

    # duplicate
    source_name, name_keys = _pick_alias(op, 'name', ('source_name',))
    used |= name_keys
    if not name_keys:
        raise ValueError(f'Missing required key "name" in duplicate op: {op!r}')
    result = {'action': 'duplicate', 'kind': kind, 'name': source_name}
    for key in ('new_name', 'comment', 'every_ms', 'while_true_ms', 'while_false_ms'):
        if key in op:
            used.add(key)
            if op[key] is not None:
                result[key] = op[key]
    extra = set(op) - used
    if extra:
        raise ValueError(f'Unexpected keys {sorted(extra)} in duplicate op: {op!r}')
    return result


def _normalize_offline_script_op(edit: dict, number: int) -> dict:
    if not isinstance(edit, dict):
        raise ValueError(f'Change {number}: each script edit must be a dictionary')
    if 'action' in edit and 'op' in edit:
        raise ValueError(f'Change {number}: specify either action or op, not both')
    if 'action' not in edit and 'op' not in edit:
        return _normalize_set_body_op(edit, number=number)
    action = edit.get('action') if 'action' in edit else edit.get('op')
    if action not in OFFLINE_SCRIPT_ACTIONS:
        raise ValueError(
            f'Change {number}: unsupported script action {action!r}. '
            f'Offline actions: {sorted(OFFLINE_SCRIPT_ACTIONS)}'
        )
    if action == 'set_body':
        return _normalize_set_body_op(edit, number=number)
    if action == 'create':
        return _normalize_create_op(edit, number=number)
    if action in ALLOWED_BATCH_ACTIONS:
        return _normalize_op(edit)

    # action == 'substitute_tags'
    allowed = {'action', 'op', 'tags', 'kind', 'name'}
    extra = set(edit) - allowed
    if extra or 'tags' not in edit:
        raise ValueError(
            f'Change {number}: substitute_tags takes tags (required) and optional kind, name'
        )
    tags = edit['tags']
    if not isinstance(tags, dict) or not 1 <= len(tags) <= 50:
        raise ValueError(f'Change {number}: tags must map 1-50 current tag names to new ones')
    for old, new in tags.items():
        for value, what in ((old, 'current tag'), (new, 'new tag')):
            if not isinstance(value, str) or not objs.TAG_NAME.fullmatch(value):
                raise ValueError(f'Change {number}: {what} {value!r} is not an InTouch tag name')
        if old.casefold() == new.casefold():
            raise ValueError(f'Change {number}: {old!r} is replaced by itself')
    if len({o.casefold() for o in tags}) != len(tags):
        raise ValueError(f'Change {number}: a tag is listed twice')

    kind = edit.get('kind')
    name = edit.get('name')
    if kind is not None:
        if kind == 'window':
            raise ValueError(
                f"Change {number}: window scripts live inside .win files; "
                "use prepare_object_changes with action='substitute_tags' instead"
            )
        _validate_kind(kind, allowed=ALL_SCRIPT_KINDS, context='substitute_tags')
    if name is not None:
        if kind is None:
            raise ValueError(f'Change {number}: substitute_tags with name also requires kind')
        if not isinstance(name, str) or not name:
            raise ValueError(f'Change {number}: name must be a non-empty string')

    normalized: dict = {'action': 'substitute_tags', 'tags': dict(tags)}
    if kind is not None:
        normalized['kind'] = kind
    if name is not None:
        normalized['name'] = name
    return normalized


def _probe_edit_compiles_offline(
    op: dict,
    tag_by_name: dict[str, dict],
    *,
    snapshot: dict | None = None,
) -> None:
    """Dry-compile all QuickScript bodies/expressions/triggers in a normalized op via ``qscript``."""
    action = op['action']
    if action == 'set_body':
        kind = op['kind']
        if kind == 'quickfunction' and snapshot is not None and op.get('name'):
            try:
                qf_entry = _resolve_in_entries('quickfunction', snapshot.get('quickfunction') or [], op.get('name'))
            except ValueError:
                qf_entry = None
            if qf_entry is not None and qf_entry.get('arguments'):
                raise qscript.UnsupportedQuickScriptError(
                    f'QuickFunction {qf_entry.get("name")!r} has formal parameters '
                    f'({[a.get("name") for a in qf_entry["arguments"]]}); '
                    'offline compilation of parameterized QuickFunctions is not supported'
                )
        for s_name, s_text in (op.get('slots') or {}).items():
            if s_name == 'condition':
                qscript.compile_expression(s_text, tag_by_name, expected_type='discrete')
            elif s_text != '':
                qscript.compile_script(s_text, tag_by_name, local_base_index=1 if kind == 'quickfunction' else 0)
        if 'trigger' in op:
            _resolve_tag_entry(op['trigger'], tag_by_name)
    elif action == 'create':
        kind = op['kind']
        if kind == 'condition':
            qscript.compile_expression(op['condition'], tag_by_name, expected_type='discrete')
            for s_name in ('on_true', 'while_true', 'on_false', 'while_false'):
                body = op.get(s_name) or ''
                if body:
                    qscript.compile_script(body, tag_by_name)
        elif kind == 'data_change':
            _resolve_tag_entry(op['tag'], tag_by_name)
            body = op.get('script') or ''
            if body:
                qscript.compile_script(body, tag_by_name)


def classify_script_edits(
    edits: list[dict],
    *,
    has_tagname_x: bool = False,
    tag_by_name: dict[str, dict] | None = None,
    snapshot: dict | None = None,
    return_reason: bool = False,
) -> str | tuple[str, str | None]:
    """Classify a script change batch as ``'offline'`` or ``'windowmaker'``.

    * When ``has_tagname_x=False`` (default): preserves 100% backwards compatibility —
      legacy body edits without ``action``/``op`` route to ``'windowmaker'`` and cannot
      be mixed with explicit offline actions.
    * When ``has_tagname_x=True``: legacy body-edit dicts AND explicit ``set_body`` /
      ``create`` actions route to ``'offline'`` whenever every body/expression compiles
      cleanly with :mod:`windowsmaker_mcp.qscript`, and can be freely mixed with
      ``update_metadata``, ``duplicate``, ``delete``, and ``substitute_tags``.
    * When ``tag_by_name`` is provided and any edit hits
      :class:`qscript.UnsupportedQuickScriptError`: classifies as ``'windowmaker'``
      (with the reason available via ``return_reason=True`` or
      :func:`classify_script_edits_with_reason`) if all edits are legacy body edits,
      or raises :class:`ValueError` if mixed with offline-only actions.
    """
    if not isinstance(edits, list) or not 1 <= len(edits) <= 20:
        raise ValueError('Supply between 1 and 20 script edits')

    has_explicit_offline = False
    has_offline_only = False
    has_legacy_body = False
    for number, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ValueError('Each edit must be an object')
        if 'action' in edit and 'op' in edit:
            raise ValueError(f'Change {number}: specify either action or op, not both')
        if 'action' in edit or 'op' in edit:
            action = edit.get('action') if 'action' in edit else edit.get('op')
            if action not in OFFLINE_SCRIPT_ACTIONS:
                raise ValueError(
                    f'Change {number}: unknown script action {action!r}. '
                    f'Offline actions: {sorted(OFFLINE_SCRIPT_ACTIONS)}'
                )
            has_explicit_offline = True
            if action in OFFLINE_ONLY_SCRIPT_ACTIONS:
                has_offline_only = True
        else:
            has_legacy_body = True

    if not has_tagname_x:
        if has_explicit_offline and has_legacy_body:
            raise ValueError(
                'Cannot mix offline script actions (update_metadata, delete, duplicate, substitute_tags) '
                'with WindowMaker script body edits in one batch; prepare and apply them separately'
            )
        mode = 'offline' if has_explicit_offline else 'windowmaker'
        reason = None if mode == 'offline' else 'Offline script body compilation requires binary tagname.x in the working copy'
        return (mode, reason) if return_reason else mode

    # has_tagname_x == True: probe compile all body/create ops if tag_by_name is provided.
    if tag_by_name is not None:
        for number, edit in enumerate(edits):
            is_legacy = ('action' not in edit and 'op' not in edit)
            action = None if is_legacy else (edit.get('action') if 'action' in edit else edit.get('op'))
            if is_legacy or action in ('set_body', 'create'):
                try:
                    norm = _normalize_offline_script_op(edit, number)
                    _probe_edit_compiles_offline(norm, tag_by_name, snapshot=snapshot)
                except qscript.UnsupportedQuickScriptError as exc:
                    reason = f'Change {number}: {exc}'
                    if has_offline_only or has_explicit_offline:
                        raise ValueError(
                            f'Cannot mix offline script actions with body edit that requires WindowMaker ({reason})'
                        ) from exc
                    return ('windowmaker', reason) if return_reason else 'windowmaker'

    return ('offline', None) if return_reason else 'offline'


def classify_script_edits_with_reason(
    edits: list[dict],
    *,
    has_tagname_x: bool = False,
    tag_by_name: dict[str, dict] | None = None,
    snapshot: dict | None = None,
) -> tuple[str, str | None]:
    """Return ``(execution_mode, fallback_reason)`` for a script change batch."""
    result = classify_script_edits(
        edits,
        has_tagname_x=has_tagname_x,
        tag_by_name=tag_by_name,
        snapshot=snapshot,
        return_reason=True,
    )
    assert isinstance(result, tuple)
    return result


# ------------------------------------------------------------------ offline planning, simulation & batch execution


def standalone_script_hashes(app: Path) -> dict[str, str]:
    """Map casefolded filename -> sha256 for every standalone script file in ``app``."""
    app_path = _ensure_app_dir(app)
    hashes: dict[str, str] = {}
    for pattern in SCRIPT_FILE_PATTERNS:
        for path in sorted(app_path.glob(pattern), key=lambda p: p.name.casefold()):
            if path.is_file():
                key = path.name.casefold()
                if key not in hashes:
                    hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _simulate_offline_batch(
    app_path: Path,
    normalized: Sequence[dict],
    *,
    tag_by_name: dict[str, dict] | None = None,
    snapshot: dict | None = None,
    fail_on_unrelated_errors: bool = True,
) -> dict[str, Any]:
    """Pre-validate and simulate an entire offline script op batch in memory without touching disk."""
    needs_tagdb = any(op['action'] in ('substitute_tags', 'set_body', 'create') for op in normalized)
    if needs_tagdb:
        first_action = next(op['action'] for op in normalized if op['action'] in ('substitute_tags', 'set_body', 'create'))
        tag_by_name = _load_tag_by_name(app_path, tag_by_name, action_label=first_action)

    raw_snapshot = binscripts.read_all(app_path)
    errors = raw_snapshot['errors']
    if snapshot is None:
        if fail_on_unrelated_errors and errors:
            raise ValueError(f'Unreadable script files: {errors}')
        snapshot = {k: v for k, v in raw_snapshot.items() if k != 'errors'}

    app_path_file = _find_applogic_path(app_path)
    app_state: list = [
        app_path_file.name if app_path_file else None,
        dict(snapshot['application']) if snapshot.get('application') else None,
        app_path_file.read_bytes() if app_path_file else None,
    ]
    list_state: dict[str, list[list]] = {
        k: [[entry['file'], dict(entry), (app_path / entry['file']).read_bytes()] for entry in snapshot[k]]
        for k in binscripts.KINDS
    }
    window_state: dict[int, list] = {}  # win_number -> [filename, title, bytes, scripts_dict]
    allocated_numbers: dict[str, set[int]] = {k: set() for k in DUPLICATABLE_KINDS}
    deleted_numbers: dict[str, set[int]] = {k: set() for k in DUPLICATABLE_KINDS}

    review: list[dict] = []
    all_warnings: list[str] = []

    for number, op in enumerate(normalized):
        action = op['action']

        if action == 'delete':
            kind = op['kind']
            if kind == 'application':
                raise ValueError('Cannot delete application script (applogic.lgc) offline')
            if kind == 'window':
                raise ValueError('Cannot delete window scripts via scriptfiles; edit the window instead')
            _validate_kind(kind, allowed=DELETABLE_KINDS, context='delete')
            entries = [slot[1] for slot in list_state[kind]]
            entry = _resolve_in_entries(kind, entries, op.get('name'), errors=errors)
            canon_name = _canonical_entry_name(kind, entry)
            list_state[kind] = [s for s in list_state[kind] if s[0].casefold() != entry['file'].casefold()]
            if kind in DUPLICATABLE_KINDS:
                match = _NUMBERED_FILE_RE.fullmatch(entry['file'])
                if match:
                    num = int(match.group(1))
                    allocated_numbers[kind].discard(num)
                    deleted_numbers[kind].add(num)
            review.append({
                'change': number,
                'action': 'delete',
                'kind': kind,
                'name': canon_name,
                'file': entry['file'],
                'before': entry['file'],
                'after': None,
            })

        elif action == 'update_metadata':
            kind = op['kind']
            _validate_kind(kind, allowed=ALL_SCRIPT_KINDS, context='metadata update')
            _validate_metadata_request(
                kind,
                comment=op.get('comment'),
                every_ms=op.get('every_ms'),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms'),
                allow_empty=False,
            )
            if kind == 'application':
                name = op.get('name')
                if name is not None and not isinstance(name, str):
                    raise ValueError(f'application script name must be a string or None: {name!r}')
                if app_state[0] is None or app_state[1] is None or app_state[2] is None:
                    raise ValueError('The project has no application script file (applogic.lgc)')
                before_entry = dict(app_state[1])
                updated_bytes, updates = edit_script_metadata_bytes(
                    app_state[2],
                    kind,
                    comment=op.get('comment'),
                    every_ms=op.get('every_ms'),
                    while_true_ms=op.get('while_true_ms'),
                    while_false_ms=op.get('while_false_ms'),
                    allow_empty=False,
                )
                after_entry = _parse_entry_from_bytes('application', app_state[0], updated_bytes)
                app_state[2] = updated_bytes
                app_state[1] = after_entry
                review.append({
                    'change': number,
                    'action': 'update_metadata',
                    'kind': 'application',
                    'name': None,
                    'file': app_state[0],
                    'before': {k: before_entry.get(k) for k in updates},
                    'after': {k: after_entry.get(k) for k in updates},
                })
            else:
                entries = [slot[1] for slot in list_state[kind]]
                entry = _resolve_in_entries(kind, entries, op.get('name'), errors=errors)
                slot = next(s for s in list_state[kind] if s[0].casefold() == entry['file'].casefold())
                before_entry = dict(slot[1])
                updated_bytes, updates = edit_script_metadata_bytes(
                    slot[2],
                    kind,
                    comment=op.get('comment'),
                    every_ms=op.get('every_ms'),
                    while_true_ms=op.get('while_true_ms'),
                    while_false_ms=op.get('while_false_ms'),
                    allow_empty=False,
                )
                after_entry = _parse_entry_from_bytes(kind, slot[0], updated_bytes)
                slot[2] = updated_bytes
                slot[1] = after_entry
                review.append({
                    'change': number,
                    'action': 'update_metadata',
                    'kind': kind,
                    'name': _canonical_entry_name(kind, after_entry),
                    'file': slot[0],
                    'before': {k: before_entry.get(k) for k in updates},
                    'after': {k: after_entry.get(k) for k in updates},
                })

        elif action == 'duplicate':
            kind = op['kind']
            _validate_kind(kind, allowed=DUPLICATABLE_KINDS, context='duplicate')
            new_name = op.get('new_name')
            if kind == 'quickfunction':
                if new_name is None:
                    raise ValueError('new_name is required when duplicating a quickfunction script')
                validate_quickfunction_name(new_name)
                if any((s[1].get('name') or '').casefold() == new_name.casefold() for s in list_state['quickfunction']):
                    raise ValueError(f'A quickfunction named {new_name!r} already exists')
            elif new_name is not None:
                raise ValueError(f'new_name is only supported when duplicating quickfunction scripts, not {kind!r}')
            _validate_metadata_request(
                kind,
                comment=op.get('comment'),
                every_ms=op.get('every_ms'),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms'),
                allow_empty=True,
            )
            entries = [slot[1] for slot in list_state[kind]]
            entry = _resolve_in_entries(kind, entries, op.get('name'), errors=errors)
            slot = next(s for s in list_state[kind] if s[0].casefold() == entry['file'].casefold())
            new_num = next_script_number(
                app_path,
                kind,
                extra_used=allocated_numbers[kind],
                exclude_used=deleted_numbers[kind],
            )
            deleted_numbers[kind].discard(new_num)
            allocated_numbers[kind].add(new_num)
            new_filename = script_file_name(kind, new_num)
            cloned_bytes, meta_updates = _build_cloned_script_bytes(
                slot[2],
                kind,
                new_number=new_num,
                new_name=new_name,
                comment=op.get('comment'),
                every_ms=op.get('every_ms'),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms'),
            )
            cloned_entry = _parse_entry_from_bytes(kind, new_filename, cloned_bytes)
            list_state[kind].append([new_filename, cloned_entry, cloned_bytes])
            review.append({
                'change': number,
                'action': 'duplicate',
                'kind': kind,
                'source_name': _canonical_entry_name(kind, slot[1]),
                'source_file': slot[0],
                'name': _canonical_entry_name(kind, cloned_entry),
                'file': new_filename,
                'updated': meta_updates,
            })

        elif action == 'set_body':
            assert tag_by_name is not None
            kind = op['kind']
            _validate_kind(kind, allowed=BODY_EDITABLE_KINDS, context='body edit')
            if kind == 'window':
                win_path, win_num, canon_title = _resolve_window_file(app_path, op.get('name'))
                if win_num not in window_state:
                    raw_win = _read_script_bytes(win_path)
                    window_state[win_num] = [
                        win_path.name,
                        canon_title,
                        raw_win,
                        _parse_window_scripts_from_bytes(raw_win),
                    ]
                wslot = window_state[win_num]
                before_scripts = dict(wslot[3])
                updated_bytes, summary = edit_script_body_bytes(
                    wslot[2],
                    'window',
                    tag_by_name=tag_by_name,
                    slots=op.get('slots'),
                    while_showing_ms=op.get('while_showing_ms'),
                )
                after_scripts = _parse_window_scripts_from_bytes(updated_bytes)
                wslot[2] = updated_bytes
                wslot[3] = after_scripts
                tracked = [*summary['slots'].keys()]
                if 'while_showing_ms' in summary:
                    tracked.append('while_showing_ms')
                review.append({
                    'change': number,
                    'action': 'set_body',
                    'kind': 'window',
                    'name': canon_title,
                    'file': win_path.name,
                    'edited_slots': summary['edited_slots'],
                    'before': {k: before_scripts.get(k) for k in tracked},
                    'after': {k: after_scripts.get(k) for k in tracked},
                })
            elif kind == 'application':
                name = op.get('name')
                if name is not None and not isinstance(name, str):
                    raise ValueError(f'application script name must be a string or None: {name!r}')
                if app_state[0] is None or app_state[1] is None or app_state[2] is None:
                    raise ValueError('The project has no application script file (applogic.lgc)')
                before_entry = dict(app_state[1])
                updated_bytes, summary = edit_script_body_bytes(
                    app_state[2],
                    'application',
                    tag_by_name=tag_by_name,
                    slots=op.get('slots'),
                    while_running_ms=op.get('while_running_ms'),
                )
                after_entry = _parse_entry_from_bytes('application', app_state[0], updated_bytes)
                app_state[2] = updated_bytes
                app_state[1] = after_entry
                tracked = [*summary['slots'].keys(), *summary['metadata'].keys()]
                review.append({
                    'change': number,
                    'action': 'set_body',
                    'kind': 'application',
                    'name': None,
                    'file': app_state[0],
                    'edited_slots': summary['edited_slots'],
                    'before': {k: before_entry.get(k) for k in tracked},
                    'after': {k: after_entry.get(k) for k in tracked},
                })
            else:
                entries = [slot[1] for slot in list_state[kind]]
                entry = _resolve_in_entries(kind, entries, op.get('name'), errors=errors)
                slot_rec = next(s for s in list_state[kind] if s[0].casefold() == entry['file'].casefold())
                before_entry = dict(slot_rec[1])
                updated_bytes, summary = edit_script_body_bytes(
                    slot_rec[2],
                    kind,
                    tag_by_name=tag_by_name,
                    slots=op.get('slots'),
                    trigger=op.get('trigger'),
                    comment=op.get('comment'),
                    while_true_ms=op.get('while_true_ms'),
                    while_false_ms=op.get('while_false_ms'),
                    while_down_ms=op.get('while_down_ms'),
                )
                after_entry = _parse_entry_from_bytes(kind, slot_rec[0], updated_bytes)
                slot_rec[2] = updated_bytes
                slot_rec[1] = after_entry
                tracked = [*summary['slots'].keys(), *summary['metadata'].keys()]
                if 'trigger' in summary:
                    tracked.append('tag')
                review.append({
                    'change': number,
                    'action': 'set_body',
                    'kind': kind,
                    'name': _canonical_entry_name(kind, after_entry),
                    'file': slot_rec[0],
                    'edited_slots': summary['edited_slots'],
                    'before': {k: before_entry.get(k) for k in tracked},
                    'after': {k: after_entry.get(k) for k in tracked},
                })

        elif action == 'create':
            assert tag_by_name is not None
            kind = op['kind']
            _validate_kind(kind, allowed=CREATABLE_KINDS, context='create')
            resolved_ver = _detect_script_format_version(app_path, format_version=op.get('format_version'))
            new_num = next_script_number(
                app_path,
                kind,
                extra_used=allocated_numbers[kind],
                exclude_used=deleted_numbers[kind],
            )
            deleted_numbers[kind].discard(new_num)
            allocated_numbers[kind].add(new_num)
            new_filename = script_file_name(kind, new_num)
            if kind == 'condition':
                created_bytes, summary = build_condition_script_bytes(
                    number=new_num,
                    condition=op['condition'],
                    tag_by_name=tag_by_name,
                    on_true=op.get('on_true', ''),
                    while_true=op.get('while_true', ''),
                    on_false=op.get('on_false', ''),
                    while_false=op.get('while_false', ''),
                    comment=op.get('comment', ''),
                    while_true_ms=op.get('while_true_ms', 0),
                    while_false_ms=op.get('while_false_ms', 0),
                    format_version=resolved_ver,
                )
            else:
                created_bytes, summary = build_data_change_script_bytes(
                    number=new_num,
                    tag=op['tag'],
                    script=op['script'],
                    tag_by_name=tag_by_name,
                    format_version=resolved_ver,
                )
            created_entry = _parse_entry_from_bytes(kind, new_filename, created_bytes)
            list_state[kind].append([new_filename, created_entry, created_bytes])
            review.append({
                'change': number,
                'action': 'create',
                'kind': kind,
                'name': _canonical_entry_name(kind, created_entry),
                'file': new_filename,
                'before': None,
                'after': {k: v for k, v in created_entry.items() if k != 'file'},
            })

        else:  # substitute_tags
            assert tag_by_name is not None
            kind = op.get('kind')
            name = op.get('name')
            targets_to_sub: list[tuple[str, list]] = []
            if kind is None:
                if app_state[0] is not None and app_state[2] is not None:
                    targets_to_sub.append(('application', app_state))
                for k in binscripts.KINDS:
                    for slot in list_state[k]:
                        targets_to_sub.append((k, slot))
            elif kind == 'application':
                if app_state[0] is None or app_state[2] is None:
                    raise ValueError('The project has no application script file (applogic.lgc)')
                targets_to_sub.append(('application', app_state))
            elif name is None:
                if not list_state[kind]:
                    raise ValueError(f'No {kind} scripts exist in the working copy')
                for slot in list_state[kind]:
                    targets_to_sub.append((kind, slot))
            else:
                entries = [slot[1] for slot in list_state[kind]]
                entry = _resolve_in_entries(kind, entries, name, errors=errors)
                slot = next(s for s in list_state[kind] if s[0].casefold() == entry['file'].casefold())
                targets_to_sub.append((kind, slot))

            total_text = 0
            total_bc = 0
            modified_files: list[str] = []
            op_warnings: list[str] = []
            for slot_kind, slot in targets_to_sub:
                fname = slot[0]
                cur_bytes = slot[2]
                new_bytes, sub_info = bytecode.substitute_tags_in_script_bytes(
                    cur_bytes, op['tags'], tag_by_name
                )
                total_text += sub_info['text_replacements']
                total_bc += sub_info['bytecode_replacements']
                for w in sub_info.get('warnings', ()):
                    if w not in op_warnings:
                        op_warnings.append(w)
                    if w not in all_warnings:
                        all_warnings.append(w)
                if new_bytes != cur_bytes:
                    slot[2] = new_bytes
                    slot[1] = _parse_entry_from_bytes(slot_kind, fname, new_bytes)
                    modified_files.append(fname)

            if total_text == 0 and total_bc == 0:
                scope = f'{kind} {name!r}' if (kind and name) else (kind or 'scripts')
                raise ValueError(f'Change {number}: no {scope} uses {list(op["tags"])}')

            review_entry = {
                'change': number,
                'action': 'substitute_tags',
                'kind': kind or 'all',
                'name': name,
                'property': 'tag references',
                'before': list(op['tags'].keys()),
                'after': list(op['tags'].values()),
                'files_modified': modified_files,
                'text_replacements': total_text,
                'bytecode_replacements': total_bc,
            }
            if op_warnings:
                review_entry['warnings'] = op_warnings
            review.append(review_entry)

    # Recompute expected['window'] incorporating any simulated window script edits.
    expected_windows = list(snapshot.get('window') or [])
    if window_state:
        touched_files_cf = {wslot[0].casefold(): wslot for wslot in window_state.values()}
        expected_windows = [w for w in expected_windows if (w.get('file') or '').casefold() not in touched_files_cf]
        for _win_num, wslot in sorted(window_state.items()):
            fname, title, _wbytes, wscripts = wslot
            only_slots = {k: wscripts[k] for k in WINDOW_SCRIPT_SLOTS}
            if any(only_slots.values()):
                expected_windows.append({'file': fname, 'window': title, **only_slots})

    expected_snapshot: dict = {
        'application': app_state[1],
        'window': expected_windows,
    }
    expected_files: dict[str, str] = {}
    if app_state[0] is not None and app_state[2] is not None:
        expected_files[app_state[0].casefold()] = hashlib.sha256(app_state[2]).hexdigest()
    for k in binscripts.KINDS:
        expected_snapshot[k] = [slot[1] for slot in list_state[k]]
        for slot in list_state[k]:
            expected_files[slot[0].casefold()] = hashlib.sha256(slot[2]).hexdigest()

    result: dict[str, Any] = {
        'ops': list(normalized),
        'review': review,
        'warnings': all_warnings,
        'expected': expected_snapshot,
        'expected_files': expected_files,
        'uses_tagdb': needs_tagdb,
    }
    if window_state:
        result['expected_window_files'] = {
            wslot[0].casefold(): hashlib.sha256(wslot[2]).hexdigest()
            for wslot in window_state.values()
        }
    return result


def plan_offline(
    app: Path,
    edits: list[dict],
    *,
    tag_by_name: dict[str, dict] | None = None,
    snapshot: dict | None = None,
) -> dict:
    """Pre-validate and simulate an offline script change batch in memory without touching disk."""
    app_path = _ensure_app_dir(app)
    normalized = [_normalize_offline_script_op(edit, i) for i, edit in enumerate(edits)]
    return _simulate_offline_batch(
        app_path,
        normalized,
        tag_by_name=tag_by_name,
        snapshot=snapshot,
        fail_on_unrelated_errors=True,
    )


def apply_offline_script_ops(
    app: Path,
    ops: list[dict],
    *,
    tag_by_name: dict[str, dict] | None = None,
) -> dict:
    """Execute a batch of offline script operations in order on working copy ``app``.

    Pre-validates the entire batch in memory before writing anything to disk so invalid
    batches never leave half-applied edits.

    Supported actions (including legacy body-edit dicts without ``action``/``op``):
    * ``{'action': 'update_metadata', 'kind': ..., 'name': ..., 'comment': ..., 'every_ms': ...}``
    * ``{'action': 'delete', 'kind': ..., 'name': ...}``
    * ``{'action': 'duplicate', 'kind': ..., 'name': ..., 'new_name': ..., 'comment': ..., 'every_ms': ...}``
    * ``{'action': 'set_body', 'kind': ..., 'name': ..., 'slot': ..., 'script': ...}`` (or legacy body edit)
    * ``{'action': 'create', 'kind': 'condition'|'data_change', ...}``
    * ``{'action': 'substitute_tags', 'tags': {...}, 'kind': ..., 'name': ...}``

    Returns ``{'applied': [...], 'removed_files': [...], 'created_files': [...]}``
    (plus ``'removed_caches'`` / ``'warnings'`` when applicable).
    """
    app_path = _ensure_app_dir(app)
    if not isinstance(ops, list) or not ops:
        raise ValueError('ops must be a non-empty list of script operations')

    normalized = [_normalize_offline_script_op(op, i) for i, op in enumerate(ops)]
    needs_tagdb = any(op['action'] in ('substitute_tags', 'set_body', 'create') for op in normalized)
    resolved_tags = (
        _load_tag_by_name(app_path, tag_by_name, action_label=normalized[0]['action'])
        if needs_tagdb
        else tag_by_name
    )

    # All-or-nothing in-memory pre-validation before any disk write.
    _simulate_offline_batch(
        app_path,
        normalized,
        tag_by_name=resolved_tags,
        snapshot=None,
        fail_on_unrelated_errors=False,
    )

    applied: list[dict] = []
    removed_files: list[str] = []
    seen_removed: set[str] = set()
    created_files: list[str] = []
    seen_created: set[str] = set()
    removed_caches: list[str] = []
    seen_caches: set[str] = set()
    warnings: list[str] = []

    for op in normalized:
        action = op['action']
        if action == 'update_metadata':
            res = update_script_metadata(
                app_path,
                op['kind'],
                op.get('name'),
                comment=op.get('comment'),
                every_ms=op.get('every_ms'),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms'),
            )
        elif action == 'delete':
            res = delete_script(app_path, op['kind'], op['name'])
        elif action == 'duplicate':
            res = duplicate_script(
                app_path,
                op['kind'],
                op['name'],
                new_name=op.get('new_name'),
                comment=op.get('comment'),
                every_ms=op.get('every_ms'),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms'),
            )
        elif action == 'set_body':
            assert resolved_tags is not None
            res = set_script_body(
                app_path,
                op['kind'],
                op.get('name'),
                tag_by_name=resolved_tags,
                slots=op.get('slots'),
                trigger=op.get('trigger'),
                comment=op.get('comment'),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms'),
                while_running_ms=op.get('while_running_ms'),
                while_down_ms=op.get('while_down_ms'),
                while_showing_ms=op.get('while_showing_ms'),
            )
        elif action == 'create':
            assert resolved_tags is not None
            res = create_script(
                app_path,
                op['kind'],
                tag_by_name=resolved_tags,
                condition=op.get('condition'),
                tag=op.get('tag'),
                script=op.get('script'),
                on_true=op.get('on_true', ''),
                while_true=op.get('while_true', ''),
                on_false=op.get('on_false', ''),
                while_false=op.get('while_false', ''),
                comment=op.get('comment', ''),
                while_true_ms=op.get('while_true_ms'),
                while_false_ms=op.get('while_false_ms', 0),
                format_version=op.get('format_version'),
            )
        else:  # substitute_tags
            assert resolved_tags is not None
            res = substitute_tags_in_scripts(
                app_path,
                op['tags'],
                resolved_tags,
                kind=op.get('kind'),
                name=op.get('name'),
            )

        applied.append(res)
        for fname in res.get('removed_files', ()):
            cf = fname.casefold()
            if cf not in seen_removed:
                seen_removed.add(cf)
                removed_files.append(fname)
        for fname in res.get('created_files', ()):
            cf = fname.casefold()
            if cf not in seen_created:
                seen_created.add(cf)
                created_files.append(fname)
        for cname in res.get('removed_caches', ()):
            cf = cname.casefold()
            if cf not in seen_caches:
                seen_caches.add(cf)
                removed_caches.append(cname)
        for w in res.get('warnings', ()):
            if w not in warnings:
                warnings.append(w)

    out: dict[str, Any] = {
        'applied': applied,
        'removed_files': removed_files,
        'created_files': created_files,
    }
    if removed_caches:
        out['removed_caches'] = removed_caches
    if warnings:
        out['warnings'] = warnings
    return out


def substitute_tags_in_scripts(
    app: Path,
    tags: dict[str, str],
    tag_by_name: dict[str, dict],
    *,
    kind: str | None = None,
    name: str | None = None,
) -> dict:
    """Apply lockstep text+bytecode ``substitute_tags`` across targeted standalone scripts in ``app``."""
    app_path = _ensure_app_dir(app)
    target_paths: list[Path] = []
    if kind is None:
        seen_p: set[str] = set()
        for pattern in SCRIPT_FILE_PATTERNS:
            for spath in sorted(app_path.glob(pattern), key=lambda p: p.name.casefold()):
                if spath.is_file() and spath.name.casefold() not in seen_p:
                    seen_p.add(spath.name.casefold())
                    target_paths.append(spath)
    elif kind == 'application':
        app_file = _find_applogic_path(app_path)
        if app_file is None:
            raise ValueError('The project has no application script file (applogic.lgc)')
        target_paths.append(app_file)
    elif name is None:
        _validate_kind(kind, allowed=DELETABLE_KINDS, context='substitute_tags')
        ext = SCRIPT_EXTENSIONS[kind]
        target_paths = sorted(
            (p for p in app_path.glob(f'*{ext}') if p.is_file()),
            key=lambda p: p.name.casefold(),
        )
        if not target_paths:
            raise ValueError(f'No {kind} scripts exist in the working copy')
    else:
        _validate_kind(kind, allowed=ALL_SCRIPT_KINDS, context='substitute_tags')
        spath, _, _ = _locate_script(app_path, kind, name)
        target_paths.append(spath)

    staged: list[tuple[Path, bytes]] = []
    modified_files: list[str] = []
    op_warnings: list[str] = []
    total_text = 0
    total_bc = 0
    for spath in target_paths:
        raw = spath.read_bytes()
        new_bytes, sub_info = bytecode.substitute_tags_in_script_bytes(raw, tags, tag_by_name)
        total_text += sub_info['text_replacements']
        total_bc += sub_info['bytecode_replacements']
        for w in sub_info.get('warnings', ()):
            if w not in op_warnings:
                op_warnings.append(w)
        if new_bytes != raw:
            staged.append((spath, new_bytes))
            modified_files.append(spath.name)
    for spath, payload in staged:
        common.atomic_write_bytes(spath, payload)

    return {
        'action': 'substitute_tags',
        'kind': kind or 'all',
        'name': name,
        'files_modified': modified_files,
        'text_replacements': total_text,
        'bytecode_replacements': total_bc,
        'warnings': op_warnings,
    }
