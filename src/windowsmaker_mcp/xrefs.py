"""100% offline window cross-reference scanner for InTouch 2012 (10.5/10.6) and 2017 (17.x).

Before deleting or renaming a window offline, this module scans all project sources
without launching WindowMaker or any Win32/native process:

* All QuickScript files via :mod:`windowsmaker_mcp.binscripts` (``applogic.lgc``,
  ``*.csc``, ``*.dch``, ``*.nmd``, ``*.ksc``, ``*.oes``, and window header scripts).
* Text-bearing TLV records inside ``.win`` object/link sections (``0x8004`` action/link
  expressions and printable text records after the header, skipping each window's own
  ``0x13`` title record and compiled bytecode ``0x802B``/``0x802C``/``0x802D``).
* Startup/home window keys in ``INTOUCH.INI`` (BOM/encoding-aware via
  :func:`windowsmaker_mcp.project_meta.decode_text_with_encoding`).
* Folder/hierarchy metadata in ``OrgHeir.xml`` (safely guarded against XXE).
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET

from . import binscripts, tlv
from .common import QSCRIPT_PROTECTED_RE, read_window_index, strip_qscript_comments
from .project_meta import decode_text_with_encoding

MAX_WIN_SCAN = 32_000_000
MAX_INI_FILE = 4_000_000
MAX_XML_FILE = 4_000_000
MAX_SNIPPET = 160

COMPILED_RIDS = frozenset({0x802B, 0x802C, 0x802D})
HEADER_SKIP_RIDS = frozenset({0x13, 0x14})
_WINDOW_SCRIPT_SLOTS = ('on_show', 'while_showing', 'on_hide')

NAVIGATION_FUNCTIONS = (
    'Show',
    'ShowAt',
    'ShowTopLeftAt',
    'ShowHome',
    'Hide',
    'OpenWindow',
    'CloseWindow',
    'WindowState',
    'PrintWindow',
)

# Matches a QuickScript navigation call immediately preceding a quoted window title.
_NAV_PREFIX = (
    r'(?<![A-Za-z0-9_.])(?:'
    + '|'.join(NAVIGATION_FUNCTIONS)
    + r')(?:\s*\(\s*|\s+)'
)
_NAV_PREFIX_RE = re.compile(_NAV_PREFIX + '$', re.IGNORECASE)
_NAV_TOKEN = re.compile(QSCRIPT_PROTECTED_RE.pattern + '|(?P<call>' + _NAV_PREFIX + ')', re.IGNORECASE)
_ARG_END = re.compile(r'\s*(?:[,;)]|$)')

# Exact known startup/home window keys in INTOUCH.INI [InTouch].
_INI_STARTUP_KEYS = frozenset({
    'startupwindows',
    'startupwindow',
    'homewindows',
    'homewindow',
    'startwindows',
    'startwindow',
    'initialwindows',
    'initialwindow',
    'viewhomewindows',
    'windowviewerhomewindows',
})

_INI_STARTUP_PREFIXES = ('startup', 'start', 'home', 'initial')


# ------------------------------------------------------------------ text & snippet helpers


def _unescape_quickscript_string(raw: str) -> str:
    """Unquote a QuickScript ``"..."`` token (handling ``\\"`` and ``\\\\`` escapes)."""
    inner = raw[1:-1]
    if '\\' not in inner:
        return inner
    return re.sub(r'\\(.)', r'\1', inner)


def check_navigation(scripts: Iterable[str], titles: Iterable[str]) -> list[str]:
    """Check new literal destinations. Expressions can only be resolved at runtime."""
    known = {title.casefold() for title in titles}
    warnings = []
    for source in scripts:
        stripped = strip_qscript_comments(source)
        for token in _NAV_TOKEN.finditer(stripped):
            if not token['call'] or stripped[token.end():token.end()+1] in ('', ';', ')'):
                continue
            arg = QSCRIPT_PROTECTED_RE.match(stripped, token.end())
            if arg and _ARG_END.match(stripped, arg.end()):
                title = _unescape_quickscript_string(arg[0])
                if title.casefold() not in known:
                    raise ValueError(f'Unknown QuickScript window target {title!r} in {token[0].strip()}')
            else:
                warnings.append(f'Dynamic QuickScript window target in {token[0].strip()} requires runtime validation.')
    return list(dict.fromkeys(warnings))


def _line_and_snippet(original_text: str, start: int, end: int, limit: int = MAX_SNIPPET) -> tuple[int, str]:
    """Return 1-based line number and bounded single-line snippet around ``[start, end)``."""
    normalized = original_text.replace('\r\n', '\n').replace('\r', '\n')
    line_no = normalized.count('\n', 0, start) + 1
    line_start = normalized.rfind('\n', 0, start) + 1
    line_end = normalized.find('\n', start)
    if line_end == -1:
        line_end = len(normalized)
    raw_line = normalized[line_start:line_end]
    # Replace each control char/tab with a single space to preserve exact column offsets.
    clean_line = re.sub(r'[\t\x00-\x1f\x7f]', ' ', raw_line)
    leading = len(clean_line) - len(clean_line.lstrip())
    trimmed = clean_line.strip()
    if len(trimmed) <= limit:
        return line_no, trimmed

    match_col = max(0, (start - line_start) - leading)
    match_len = max(1, min(end - start, limit - 6))
    half = max(0, (limit - 6 - match_len) // 2)
    win_start = max(0, match_col - half)
    win_end = min(len(trimmed), win_start + (limit - 6))
    if win_end == len(trimmed):
        win_start = max(0, win_end - (limit - 6))

    prefix = '...' if win_start > 0 else ''
    suffix = '...' if win_end < len(trimmed) else ''
    budget = limit - len(prefix) - len(suffix)
    body = trimmed[win_start:win_start + budget]
    return line_no, f'{prefix}{body}{suffix}'


def _bound_snippet(text: str, limit: int = MAX_SNIPPET) -> str:
    clean = re.sub(r'[\r\n\t\x00-\x1f\x7f]+', ' ', text).strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit - 3].rstrip() + '...'


def _make_ref(
    *,
    source_kind: str,
    source_name: str,
    file: str,
    line: int | None,
    match_kind: str,
    snippet: str,
) -> dict:
    return {
        'source_kind': source_kind,
        'source_name': source_name,
        'file': file,
        'line': line,
        'match_kind': match_kind,
        'snippet': snippet,
    }


def _record_matches(
    results: dict[str, list[dict]],
    target_map: dict[str, list[str]],
    title_cf: str,
    ref: dict,
) -> None:
    for canonical in target_map[title_cf]:
        results[canonical].append(dict(ref))


# ------------------------------------------------------------------ QuickScript matching


def _scan_quickscript(
    text: str,
    *,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
    source_kind: str,
    source_name: str,
    file: str,
) -> set[str]:
    """Scan QuickScript text for quoted window references, returning matched casefolded titles."""
    matched_titles: set[str] = set()
    if not text or '"' not in text:
        return matched_titles

    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    stripped = strip_qscript_comments(normalized)

    for match in QSCRIPT_PROTECTED_RE.finditer(stripped):
        raw_str = match.group(0)
        if not raw_str.startswith('"'):
            continue
        literal = _unescape_quickscript_string(raw_str)
        lit_cf = literal.casefold()
        if lit_cf not in target_map:
            continue

        start, end = match.span()
        prefix = stripped[:start]
        navigation = _NAV_PREFIX_RE.search(prefix) and _ARG_END.match(stripped, end)
        match_kind = 'navigation' if navigation else 'string_literal'
        line_no, snippet = _line_and_snippet(normalized, start, end)
        _record_matches(
            results,
            target_map,
            lit_cf,
            _make_ref(
                source_kind=source_kind,
                source_name=source_name,
                file=file,
                line=line_no,
                match_kind=match_kind,
                snippet=snippet,
            ),
        )
        matched_titles.add(lit_cf)

    return matched_titles


# ------------------------------------------------------------------ script scanner (binscripts)


def _scan_binscripts(
    app: Path,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> set[str]:
    """Scan all scripts returned by ``binscripts.read_all(app)``.

    Returns the set of casefolded ``.win`` filenames whose header scripts were
    successfully handled by ``binscripts.read_all``.
    """
    try:
        data = binscripts.read_all(app)
    except (ValueError, struct.error, OSError):
        return set()

    errored_files = {err['file'].casefold() for err in data.get('errors', []) if 'file' in err}

    app_scripts = data.get('application')
    if isinstance(app_scripts, dict):
        for slot in ('on_startup', 'while_running', 'on_shutdown'):
            body = app_scripts.get(slot) or ''
            if body:
                _scan_quickscript(
                    body,
                    target_map=target_map,
                    results=results,
                    source_kind='application',
                    source_name=slot,
                    file='applogic.lgc',
                )

    for entry in data.get('condition', []):
        filename = entry.get('file', '')
        cond_expr = (entry.get('condition') or '').strip()
        label = cond_expr or filename
        for slot in ('condition', 'on_true', 'while_true', 'on_false', 'while_false'):
            body = entry.get(slot) or ''
            if body:
                _scan_quickscript(
                    body,
                    target_map=target_map,
                    results=results,
                    source_kind='condition',
                    source_name=f'{label}:{slot}',
                    file=filename,
                )

    for entry in data.get('data_change', []):
        body = entry.get('script') or ''
        if body:
            filename = entry.get('file', '')
            tag = (entry.get('tag') or '').strip()
            _scan_quickscript(
                body,
                target_map=target_map,
                results=results,
                source_kind='data_change',
                source_name=tag or filename,
                file=filename,
            )

    for entry in data.get('quickfunction', []):
        body = entry.get('script') or ''
        if body:
            filename = entry.get('file', '')
            name = (entry.get('name') or '').strip()
            _scan_quickscript(
                body,
                target_map=target_map,
                results=results,
                source_kind='quickfunction',
                source_name=name or filename,
                file=filename,
            )

    for entry in data.get('key', []):
        filename = entry.get('file', '')
        key_code = entry.get('key_code')
        prefix = f'key_{key_code}' if key_code is not None else filename
        for slot in ('on_key_down', 'while_down', 'on_key_up'):
            body = entry.get(slot) or ''
            if body:
                _scan_quickscript(
                    body,
                    target_map=target_map,
                    results=results,
                    source_kind='key',
                    source_name=f'{prefix}:{slot}',
                    file=filename,
                )

    for entry in data.get('activex_event', []):
        body = entry.get('script') or ''
        if body:
            filename = entry.get('file', '')
            control = (entry.get('control') or '').strip()
            event_idx = entry.get('event_index')
            if control and event_idx is not None:
                source_name = f'{control}:{event_idx}'
            else:
                source_name = control or filename
            _scan_quickscript(
                body,
                target_map=target_map,
                results=results,
                source_kind='activex_event',
                source_name=source_name,
                file=filename,
            )

    for entry in data.get('window', []):
        filename = entry.get('file', '')
        win_name = entry.get('window') or filename
        for slot in _WINDOW_SCRIPT_SLOTS:
            body = entry.get(slot) or ''
            if body:
                _scan_quickscript(
                    body,
                    target_map=target_map,
                    results=results,
                    source_kind='window_script',
                    source_name=f'{win_name}:{slot}',
                    file=filename,
                )

    # Every indexed .win file that exists and did not fail in read_all had its header scripts scanned.
    scanned_headers: set[str] = set()
    for entry in read_window_index(app):
        fname = f"win{entry['number']:05d}.win"
        if (app / fname).is_file() and fname.casefold() not in errored_files:
            scanned_headers.add(fname.casefold())
    return scanned_headers


# ------------------------------------------------------------------ .win body TLV scanner


def _is_printable_text(text: str) -> bool:
    if not text or '\ufffd' in text:
        return False
    has_visible = False
    for ch in text:
        code = ord(ch)
        if ch in ('\t', '\r', '\n'):
            continue
        if code < 32 or code == 0x7F or not ch.isprintable():
            return False
        if not ch.isspace():
            has_visible = True
    return has_visible


def _decode_printable_text_payload(data: bytes) -> str | None:
    """Return decoded text if ``data`` looks like a genuine printable TLV text payload, else ``None``."""
    if not data:
        return None

    # UTF-16 / UTF-8 BOM or BOM-less UTF-16LE text.
    if data.startswith((b'\xff\xfe', b'\xfe\xff', b'\xef\xbb\xbf')) or tlv.looks_like_utf16le(data):
        text = tlv.decode_tlv_text(data)
        return text if _is_printable_text(text) else None

    # CP1252 NUL-terminated string (avoid misclassifying 4-byte ints like b'A\x00\x00\x00').
    if b'\x00' in data:
        before_nul, after_nul = data.split(b'\x00', 1)
        if not before_nul:
            return None
        if after_nul.strip(b'\x00'):
            return None
        # Reject NUL-padded 4-byte integers (e.g. b'A\x00\x00\x00' or b'AB\x00\x00').
        if len(after_nul) > 0 and (len(before_nul) < 2 or len(data) == 4):
            return None
        text = before_nul.decode('cp1252', errors='replace')
        return text if _is_printable_text(text) else None

    # Unterminated printable CP1252 text (require at least 2 bytes to reduce noise).
    if len(data) < 2:
        return None
    text = data.decode('cp1252', errors='replace')
    return text if _is_printable_text(text) else None


def _scan_win_body_payload(
    rid: int,
    data: bytes,
    *,
    win_title: str,
    filename: str,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> None:
    if rid in COMPILED_RIDS or rid == 0x13 or not data:
        return

    if rid == 0x8004:
        text = tlv.decode_tlv_text(data)
        if not _is_printable_text(text):
            return
    else:
        decoded = _decode_printable_text_payload(data)
        if decoded is None:
            return
        text = decoded

    source_name = f'{win_title}:0x{rid:04X}'
    matched_quoted = _scan_quickscript(
        text,
        target_map=target_map,
        results=results,
        source_kind='window_object',
        source_name=source_name,
        file=filename,
    )

    # Also catch bare window names stored directly in Touch Pushbutton Show/Hide Window links.
    stripped_whole = strip_qscript_comments(text).strip()
    whole_cf = stripped_whole.casefold()
    if whole_cf in target_map and whole_cf not in matched_quoted:
        _record_matches(
            results,
            target_map,
            whole_cf,
            _make_ref(
                source_kind='window_object',
                source_name=source_name,
                file=filename,
                line=1,
                match_kind='window_link',
                snippet=_bound_snippet(text),
            ),
        )


def _walk_body_record(
    rec: tlv.TlvRecord,
    *,
    win_title: str,
    filename: str,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> None:
    if rec.rid in COMPILED_RIDS:
        return
    if rec.items:
        for item in rec.items:
            if item.rid in COMPILED_RIDS:
                continue
            _scan_win_body_payload(
                item.rid,
                item.data,
                win_title=win_title,
                filename=filename,
                target_map=target_map,
                results=results,
            )
    elif rec.children:
        for child in rec.children:
            _walk_body_record(
                child,
                win_title=win_title,
                filename=filename,
                target_map=target_map,
                results=results,
            )


def _scan_win_file(
    path: Path,
    *,
    indexed_title: str | None,
    header_already_scanned: bool,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> None:
    win_title = indexed_title
    in_body = False
    header_slot = -1
    pending_slot: str | None = None

    try:
        for rec in tlv.iter_records_from_file(
            path,
            stop_rids=(),
            max_bytes=MAX_WIN_SCAN,
            stop_at_sentinel=True,
            strict=False,
        ):
            if rec.rid in COMPILED_RIDS:
                continue

            if not in_body and rec.rid in tlv.OBJECT_SECTION_RIDS:
                in_body = True
                display_title = win_title or path.stem
                _walk_body_record(
                    rec,
                    win_title=display_title,
                    filename=path.name,
                    target_map=target_map,
                    results=results,
                )
                continue

            if in_body:
                display_title = win_title or path.stem
                _walk_body_record(
                    rec,
                    win_title=display_title,
                    filename=path.name,
                    target_map=target_map,
                    results=results,
                )
                continue

            # Header records before the object section (0x2A/0x2C).
            for rid, data in binscripts.flatten_record(rec):
                if rid in COMPILED_RIDS:
                    continue
                if rid == 0x13:
                    # Never treat a window's own 0x13 title record as a reference.
                    if win_title is None:
                        win_title = tlv.decode_tlv_text(data)
                elif rid in HEADER_SKIP_RIDS:
                    continue
                elif rid == 0xFB:
                    header_slot += 1
                    flag = tlv.decode_i32(data)
                    if flag and header_slot < len(_WINDOW_SCRIPT_SLOTS):
                        pending_slot = _WINDOW_SCRIPT_SLOTS[header_slot]
                    else:
                        pending_slot = None
                elif rid == 0x8004:
                    if pending_slot is not None:
                        slot_name = pending_slot
                        pending_slot = None
                        if not header_already_scanned:
                            script_text = tlv.decode_tlv_text(data)
                            if script_text:
                                _scan_quickscript(
                                    script_text,
                                    target_map=target_map,
                                    results=results,
                                    source_kind='window_script',
                                    source_name=f'{win_title or path.stem}:{slot_name}',
                                    file=path.name,
                                )
                    else:
                        _scan_win_body_payload(
                            rid,
                            data,
                            win_title=win_title or path.stem,
                            filename=path.name,
                            target_map=target_map,
                            results=results,
                        )
    except (ValueError, struct.error, OSError):
        # Resilient to corrupt/truncated .win files; any records yielded earlier are preserved.
        return


def _scan_win_files(
    app: Path,
    *,
    scanned_headers: set[str],
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> None:
    index_titles = {
        f"win{entry['number']:05d}.win".casefold(): entry['title']
        for entry in read_window_index(app)
    }
    seen: set[str] = set()
    candidates: list[Path] = []
    for entry in read_window_index(app):
        path = app / f"win{entry['number']:05d}.win"
        key = path.name.casefold()
        if path.is_file() and key not in seen:
            seen.add(key)
            candidates.append(path)
    try:
        for path in sorted(app.glob('*.win'), key=lambda p: p.name.casefold()):
            key = path.name.casefold()
            if path.is_file() and key not in seen:
                seen.add(key)
                candidates.append(path)
    except OSError:
        pass

    for path in candidates:
        key = path.name.casefold()
        _scan_win_file(
            path,
            indexed_title=index_titles.get(key),
            header_already_scanned=key in scanned_headers,
            target_map=target_map,
            results=results,
        )


# ------------------------------------------------------------------ INTOUCH.INI scanner


def _find_case_insensitive_file(app: Path, name: str) -> Path | None:
    direct = app / name
    if direct.is_file():
        return direct
    target = name.casefold()
    try:
        for entry in app.iterdir():
            if entry.is_file() and entry.name.casefold() == target:
                return entry
    except OSError:
        return None
    return None


def _is_startup_window_key(key_cf: str) -> bool:
    if key_cf in _INI_STARTUP_KEYS:
        return True
    return 'window' in key_cf and any(tok in key_cf for tok in _INI_STARTUP_PREFIXES)


def _scan_intouch_ini(
    app: Path,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> None:
    ini = _find_case_insensitive_file(app, 'INTOUCH.INI')
    if ini is None:
        return
    try:
        if ini.stat().st_size > MAX_INI_FILE:
            return
        raw = ini.read_bytes()
    except OSError:
        return

    text, _encoding = decode_text_with_encoding(raw, errors='replace')
    section: str | None = None
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith((';', '#')):
            continue
        if stripped.startswith('[') and stripped.endswith(']'):
            section = stripped[1:-1].strip().casefold()
            continue
        if section != 'intouch' or '=' not in stripped:
            continue

        key, value = stripped.split('=', 1)
        key_name = key.strip()
        if not _is_startup_window_key(key_name.casefold()):
            continue

        val_clean = value.strip()
        if not val_clean:
            continue

        whole_unquoted = val_clean.strip('"\'').strip()
        whole_cf = whole_unquoted.casefold()
        if whole_cf in target_map:
            _record_matches(
                results,
                target_map,
                whole_cf,
                _make_ref(
                    source_kind='intouch_ini',
                    source_name=key_name,
                    file=ini.name,
                    line=line_no,
                    match_kind='startup_window',
                    snippet=_bound_snippet(stripped),
                ),
            )
            continue

        for part in re.split(r'[,;]', val_clean):
            item = part.strip().strip('"\'').strip()
            if not item:
                continue
            item_cf = item.casefold()
            if item_cf in target_map:
                _record_matches(
                    results,
                    target_map,
                    item_cf,
                    _make_ref(
                        source_kind='intouch_ini',
                        source_name=key_name,
                        file=ini.name,
                        line=line_no,
                        match_kind='startup_window',
                        snippet=_bound_snippet(stripped),
                    ),
                )


# ------------------------------------------------------------------ OrgHeir.xml scanner


def _decode_xml_text(data: bytes) -> str:
    if data.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        return data.decode('utf-32', errors='replace')
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16', errors='replace')
    if data.startswith(b'\xef\xbb\xbf'):
        return data.decode('utf-8-sig', errors='replace')
    if data.startswith(b'\x00<') or (len(data) >= 4 and data[0] == 0 and data[2] == 0):
        return data.decode('utf-16-be', errors='replace')
    if data.startswith(b'<\x00') or (len(data) >= 4 and data[1] == 0 and data[3] == 0):
        return data.decode('utf-16-le', errors='replace')
    return data.decode('utf-8', errors='replace')


def _parse_org_heir(path: Path) -> ET.Element | None:
    try:
        if path.stat().st_size > MAX_XML_FILE:
            return None
        data = path.read_bytes()
    except OSError:
        return None

    if not data.strip():
        return None

    decoded = _decode_xml_text(data)
    upper_bytes = data.upper()
    upper_text = decoded.upper()
    if (
        b'<!DOCTYPE' in upper_bytes
        or b'<!ENTITY' in upper_bytes
        or '<!DOCTYPE' in upper_text
        or '<!ENTITY' in upper_text
    ):
        raise ValueError('External entities are not supported')

    try:
        return ET.fromstring(data)
    except ET.ParseError:
        # Fallback for CP1252-encoded XML lacking an encoding declaration.
        try:
            cp_text = data.decode('cp1252', errors='strict')
            return ET.fromstring(cp_text)
        except (UnicodeDecodeError, ET.ParseError):
            return None


def _xml_snippet(elem: ET.Element, *, text_value: str | None = None) -> str:
    attrs = ' '.join(f'{k}="{v}"' for k, v in elem.attrib.items())
    open_tag = f'<{elem.tag} {attrs}>' if attrs else f'<{elem.tag}>'
    if text_value is not None:
        return _bound_snippet(f'{open_tag}{text_value}</{elem.tag}>')
    return _bound_snippet(open_tag[:-1] + '/>')


def _scan_org_heir(
    app: Path,
    target_map: dict[str, list[str]],
    results: dict[str, list[dict]],
) -> None:
    org = _find_case_insensitive_file(app, 'OrgHeir.xml')
    if org is None:
        return

    root = _parse_org_heir(org)
    if root is None:
        return

    def _walk(elem: ET.Element, parents: tuple[str, ...]) -> None:
        name_attr = elem.attrib.get('Name') or elem.attrib.get('name')
        node_label = f'{elem.tag}[{name_attr}]' if name_attr else elem.tag
        path_parts = (*parents, node_label)
        base_path = '/'.join((*parents, elem.tag))

        for attr_name, attr_val in elem.attrib.items():
            if elem.tag.casefold() == 'script' and attr_name.casefold() in ('name', 'type'):
                continue
            val_cf = attr_val.strip().casefold()
            if val_cf in target_map:
                _record_matches(
                    results,
                    target_map,
                    val_cf,
                    _make_ref(
                        source_kind='org_heir',
                        source_name=f'{base_path}@{attr_name}',
                        file=org.name,
                        line=None,
                        match_kind='hierarchy',
                        snippet=_xml_snippet(elem),
                    ),
                )

        if elem.text:
            text_val = elem.text.strip()
            text_cf = text_val.casefold()
            if text_cf in target_map:
                _record_matches(
                    results,
                    target_map,
                    text_cf,
                    _make_ref(
                        source_kind='org_heir',
                        source_name=base_path,
                        file=org.name,
                        line=None,
                        match_kind='hierarchy',
                        snippet=_xml_snippet(elem, text_value=text_val),
                    ),
                )

        for child in elem:
            _walk(child, path_parts)

    _walk(root, ())


# ------------------------------------------------------------------ public API


def _ref_sort_key(ref: dict) -> tuple:
    return (
        ref['file'].casefold(),
        ref['source_kind'],
        ref['source_name'].casefold(),
        ref['line'] if ref['line'] is not None else -1,
        ref['match_kind'],
        ref['snippet'],
    )


def find_window_references(app: Path, titles: Iterable[str]) -> dict[str, list[dict]]:
    """Find every offline reference to each requested window title in ``app``.

    Returns a mapping ``{title: [ref, ...]}`` where each entry has keys:
    ``source_kind``, ``source_name``, ``file``, ``line``, ``match_kind``, and ``snippet``.
    """
    app_path = Path(app)
    requested: list[str] = []
    seen_exact: set[str] = set()
    for title in titles:
        if not isinstance(title, str):
            continue
        cleaned = title.strip()
        if not cleaned or cleaned in seen_exact:
            continue
        seen_exact.add(cleaned)
        requested.append(cleaned)

    results: dict[str, list[dict]] = {title: [] for title in requested}
    if not requested or not app_path.is_dir():
        return results

    target_map: dict[str, list[str]] = {}
    for title in requested:
        target_map.setdefault(title.casefold(), []).append(title)

    scanned_headers = _scan_binscripts(app_path, target_map, results)
    _scan_win_files(app_path, scanned_headers=scanned_headers, target_map=target_map, results=results)
    _scan_intouch_ini(app_path, target_map, results)
    _scan_org_heir(app_path, target_map, results)

    for title in requested:
        results[title].sort(key=_ref_sort_key)

    return results


def _summarize_files(refs: list[dict], limit: int = 5) -> tuple[int, str]:
    files = sorted({r['file'] for r in refs}, key=str.casefold)
    if len(files) <= limit:
        return len(files), ', '.join(files)
    shown = ', '.join(files[:limit])
    return len(files), f'{shown}, ... (+{len(files) - limit} more)'


def check_window_impact(
    app: Path,
    delete_titles: Iterable[str] = (),
    rename_map: dict[str, str] | None = None,
) -> dict:
    """Assess offline impact of deleting and/or renaming windows in ``app``.

    Returns:
    ``{'references': {title: [...]}, 'warnings': [...], 'affected_windows': int, 'total_references': int}``.
    """
    deletes: list[str] = []
    seen_del: set[str] = set()
    for title in delete_titles:
        if not isinstance(title, str):
            continue
        cleaned = title.strip()
        if cleaned and cleaned.casefold() not in seen_del:
            seen_del.add(cleaned.casefold())
            deletes.append(cleaned)

    renames: list[tuple[str, str]] = []
    seen_ren: set[str] = set()
    for old, new in (rename_map or {}).items():
        if not isinstance(old, str) or not isinstance(new, str):
            continue
        old_clean = old.strip()
        new_clean = new.strip()
        if old_clean and new_clean and old_clean.casefold() not in seen_ren:
            seen_ren.add(old_clean.casefold())
            renames.append((old_clean, new_clean))

    all_titles: list[str] = list(deletes)
    existing = set(all_titles)
    for old_title, _new_title in renames:
        if old_title not in existing:
            existing.add(old_title)
            all_titles.append(old_title)

    references = find_window_references(app, all_titles)
    warnings: list[str] = []

    for title in deletes:
        refs = references.get(title, [])
        if refs:
            file_count, file_summary = _summarize_files(refs)
            warnings.append(
                f"Deleting window '{title}' leaves {len(refs)} dangling reference(s) "
                f"in {file_count} file(s): {file_summary}."
            )

    for old_title, new_title in renames:
        if old_title == new_title:
            continue
        refs = references.get(old_title, [])
        if refs:
            file_count, file_summary = _summarize_files(refs)
            warnings.append(
                f"Renaming window '{old_title}' to '{new_title}' affects {len(refs)} reference(s) "
                f"in {file_count} file(s): {file_summary} (offline rename does not rewrite scripts, "
                f"links, or INTOUCH.INI)."
            )

    affected_windows = sum(1 for refs in references.values() if refs)
    total_references = sum(len(refs) for refs in references.values())
    return {
        'references': references,
        'warnings': warnings,
        'affected_windows': affected_windows,
        'total_references': total_references,
    }
