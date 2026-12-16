"""Small pure helpers shared by every module (no win32 imports)."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import uuid

ID_PATTERN = re.compile(r'[0-9a-f]{12}')
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

HEX_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')
_WINDOW_NAME_ASCII_RE = re.compile(r'[ -~]{1,32}')
_FORBIDDEN_OFFLINE_NAME_CHARS = frozenset('"/\\*?')

# Canonical QuickScript protected-region lexer: double-quoted strings (with \" escapes)
# OR { ... } block comments (including unclosed '{' running to EOF).
QSCRIPT_PROTECTED_RE = re.compile(r'("(?:\\.|[^"\\])*"|\{[^}]*\}?)')
_QSCRIPT_IDENT_BEFORE = r'[\w$#@%&!?.\\-]'
_QSCRIPT_IDENT_AFTER = r'[\w$#@%&!?\\-]'
# Include an optional placeholder prefix so its name never counts as a numeric tag ID.
_QSCRIPT_IDENTIFIER = re.compile(rf'(?<!{_QSCRIPT_IDENT_BEFORE})(?:\?[a-zA-Z]:)?{_QSCRIPT_IDENT_AFTER}+')


def qscript_tag_ids(text: str, ids_by_name: dict[str, int]) -> list[int]:
    """Resolve known tag references in source order, excluding dotfields, strings and comments."""
    return [
        ids_by_name[key]
        for part in QSCRIPT_PROTECTED_RE.split(text)[::2]
        for match in _QSCRIPT_IDENTIFIER.finditer(part)
        if (key := match.group().casefold()) in ids_by_name
    ]


def new_id() -> str:
    """Artifact identity: 12 lowercase hex characters (see Workspace.folder)."""
    return uuid.uuid4().hex[:12]


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically via a unique sibling temp file + ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='wb',
            dir=target.parent,
            prefix=f'.{target.name}.',
            suffix='.tmp',
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def remove_tree(path: Path) -> None:
    """Delete a directory tree safely, clearing read-only attributes when needed."""
    target = Path(path)
    if not target.exists():
        return

    def clear_readonly(function, name, _info):
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=clear_readonly)
    else:
        shutil.rmtree(target, onerror=clear_readonly)


def parse_colorref(value: int | str | tuple[int, int, int] | list[int]) -> int:
    """Validate and convert a color value to a Win32 COLORREF int ``r | (g << 8) | (b << 16)``.

    Accepts:
    * ``'#RRGGBB'`` hex string
    * ``(r, g, b)`` tuple or list of ints in ``0..255``
    * non-negative Win32 ``COLORREF`` int ``0..0x00FFFFFF`` (rejecting ``bool``)
    """
    if isinstance(value, str):
        if not HEX_COLOR_RE.fullmatch(value):
            raise ValueError(f'Color string must be #RRGGBB hex: {value!r}')
        r = int(value[1:3], 16)
        g = int(value[3:5], 16)
        b = int(value[5:7], 16)
        return r | (g << 8) | (b << 16)
    if isinstance(value, (tuple, list)):
        if len(value) != 3 or not all(
            isinstance(c, int) and not isinstance(c, bool) and 0 <= c <= 255 for c in value
        ):
            raise ValueError(f'RGB color sequence must contain 3 ints in 0..255: {value!r}')
        r, g, b = int(value[0]), int(value[1]), int(value[2])
        return r | (g << 8) | (b << 16)
    if isinstance(value, int) and not isinstance(value, bool):
        if not (0 <= value <= 0x00FFFFFF):
            raise ValueError(f'COLORREF int must be between 0 and 0x00FFFFFF: {value!r}')
        return int(value)
    raise ValueError(f'Color must be #RRGGBB, (r, g, b), or COLORREF int: {value!r}')


def colorref_to_hex(colorref: int) -> str:
    """Convert a Win32 COLORREF integer (``r | (g << 8) | (b << 16)``) to uppercase ``'#RRGGBB'``."""
    r = colorref & 0xFF
    g = (colorref >> 8) & 0xFF
    b = (colorref >> 16) & 0xFF
    return f'#{r:02X}{g:02X}{b:02X}'


def color_hex_to_rgb_str(color: str) -> str:
    """Convert a ``'#RRGGBB'`` hex string to WindowMaker report format ``'RGB(r g b)'``."""
    if not isinstance(color, str) or not HEX_COLOR_RE.fullmatch(color):
        raise ValueError(f'Color string must be #RRGGBB hex: {color!r}')
    h = color[1:]
    return f'RGB({int(h[0:2], 16)} {int(h[2:4], 16)} {int(h[4:6], 16)})'


def check_window_name(name: str, *, offline: bool = False) -> str:
    """Validate an InTouch window name for command files (ASCII) or offline edits (CP1252)."""
    if not offline:
        # Command files are 7-bit ANSI, one command per line, whitespace-trimmed.
        if not isinstance(name, str) or not _WINDOW_NAME_ASCII_RE.fullmatch(name) or name != name.strip() or '"' in name:
            raise ValueError(f'Window name must be 1-32 printable ASCII characters without edge spaces: {name!r}')
        return name
    if not isinstance(name, str) or not (1 <= len(name) <= 32) or name != name.strip() or not name.strip():
        raise ValueError(f'Window name must be 1-32 cp1252 characters without edge spaces: {name!r}')
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in name):
        raise ValueError(f'Window name cannot contain control characters: {name!r}')
    if any(c in _FORBIDDEN_OFFLINE_NAME_CHARS for c in name):
        raise ValueError(f'Window name cannot contain quotes, path separators, or wildcards: {name!r}')
    try:
        name.encode('cp1252')
    except UnicodeEncodeError:
        raise ValueError(f'Window name must be encodable in cp1252: {name!r}') from None
    return name


def check_cp1252(text: str, label: str = 'value') -> str:
    """Validate that ``text`` is a CP1252-encodable string and return it unchanged."""
    if not isinstance(text, str):
        raise ValueError(f'{label} must be a string')
    try:
        text.encode('cp1252')
    except UnicodeEncodeError:
        raise ValueError(f'{label} contains characters that InTouch (cp1252) cannot store') from None
    return text


def strip_qscript_comments(text: str) -> str:
    """Replace QuickScript ``{ ... }`` comments outside double-quoted strings with spaces, preserving newlines."""
    if not text or '{' not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if not token.startswith('{'):
            return token
        return ''.join(ch if ch in '\r\n' else ' ' for ch in token)

    return QSCRIPT_PROTECTED_RE.sub(_replace, text)


def substitute_tag_names_counted(
    text: str,
    mapping: dict[str, str],
    *,
    is_ident_char: Callable[[str], bool] | None = None,
) -> tuple[str, int]:
    """Replace whole tag names (case-insensitive) outside quotes and ``{ ... }`` comments.

    Matches ``Tag`` and ``Tag.Field``, never a dotfield name, a partial SuperTag segment
    (``Super\\Member``), a longer identifier, or text inside double-quoted strings or comments
    (including unclosed ``{`` comments at EOF). Returns ``(new_text, replacement_count)``.
    """
    if not text or not mapping:
        return text, 0
    lookup = {old.casefold(): new for old, new in mapping.items()}
    ordered = sorted(mapping, key=len, reverse=True)
    alternatives = '|'.join(re.escape(t) for t in ordered)
    total = 0

    if is_ident_char is None:
        pattern = re.compile(
            rf'(?<!{_QSCRIPT_IDENT_BEFORE})({alternatives})(?!{_QSCRIPT_IDENT_AFTER})',
            re.IGNORECASE,
        )

        def _sub_part(part: str) -> str:
            nonlocal total

            def _repl(match: re.Match[str]) -> str:
                nonlocal total
                matched = match.group(1)
                replacement = lookup[matched.casefold()]
                if replacement != matched:
                    total += 1
                return replacement

            return pattern.sub(_repl, part)
    else:
        pattern = re.compile(rf'({alternatives})', re.IGNORECASE)

        def _sub_part(part: str) -> str:
            nonlocal total

            def _repl(match: re.Match[str]) -> str:
                nonlocal total
                start, end = match.span()
                if start > 0 and (part[start - 1] == '.' or is_ident_char(part[start - 1])):
                    return match.group(0)
                if end < len(part) and is_ident_char(part[end]):
                    return match.group(0)
                matched = match.group(1)
                replacement = lookup[matched.casefold()]
                if replacement != matched:
                    total += 1
                return replacement

            return pattern.sub(_repl, part)

    parts = QSCRIPT_PROTECTED_RE.split(text)
    new_text = ''.join(part if idx % 2 else _sub_part(part) for idx, part in enumerate(parts))
    return new_text, total


def substitute_tag_names(text: str, mapping: dict[str, str]) -> str:
    """Replace whole tag names (case-insensitive) outside quotes and ``{ ... }`` comments."""
    return substitute_tag_names_counted(text, mapping)[0]


def write_json(path: Path, data):
    """Write JSON atomically using a unique temporary file in the same directory."""
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    atomic_write_bytes(path, payload.encode('utf-8'))


def read_json(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


def _decode_index_bytes(data: bytes) -> str:
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16', errors='replace')
    if data.startswith(b'\xef\xbb\xbf'):
        return data.decode('utf-8-sig', errors='replace')
    return data.decode('cp1252', errors='replace')


def read_window_index(project: Path) -> list[dict]:
    """Saved windows from ``ww_wdws.ndx``: [{'number', 'title'}] in file order."""
    index = project / 'ww_wdws.ndx'
    if not index.is_file():
        return []
    result = []
    for line in _decode_index_bytes(index.read_bytes()).splitlines():
        match = re.fullmatch(r'\s*(\d+)\s+(.+)', line)
        if match:
            result.append({'number': int(match[1]), 'title': match[2].strip()})
    return result


def window_titles(project: Path) -> list[str]:
    """Saved window titles, sorted case-insensitively (the order every plan compares)."""
    return sorted((w['title'] for w in read_window_index(project)), key=str.casefold)


def _is_junction(entry: Path) -> bool:
    if hasattr(entry, 'is_junction'):
        return entry.is_junction()
    if os.name == 'nt':
        try:
            attrs = getattr(os.lstat(entry), 'st_file_attributes', 0)
            return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


def is_link(path: Path) -> bool:
    """Also reject other Windows reparse points and files shared through hard links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISLNK(info.st_mode) or (stat.S_ISDIR(info.st_mode) and _is_junction(path))
            or bool(getattr(info, 'st_file_attributes', 0) & FILE_ATTRIBUTE_REPARSE_POINT)
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1))


@contextmanager
def exclusive_file(path: Path, label: str):
    """Nonblocking cross-process lock, automatically released on process exit."""
    if is_link(path):
        raise ValueError(f'Unsafe lock path: {path}')
    with path.open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f'{label} is busy in another MCP process') from exc
        yield


def has_links(root: Path) -> bool:
    """Check the root before descending. Propagate unreadable-directory errors."""
    if is_link(root):
        return True
    with os.scandir(root) as entries:
        for entry in entries:
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                if has_links(path):
                    return True
            elif is_link(path):
                return True
    return False


def tree_digest(root: Path, entries: dict[str, bytes] | None = None) -> str:
    """SHA-256 of all relative names, empty directories and file contents, including caches."""
    digest = hashlib.sha256()

    def visit(path: Path) -> None:
        if is_link(path):
            raise ValueError(f'Project contains a filesystem link: {path}')
        relative = path.relative_to(root).as_posix()
        name = relative.encode('utf-8', 'surrogatepass')
        if path.is_dir():
            digest.update(b'D' + name + b'\0')
            if entries is not None:
                entries[relative] = b''
            for child in sorted(path.iterdir(), key=lambda p: p.name):
                visit(child)
        elif path.is_file():
            with path.open('rb') as handle:
                content = hashlib.file_digest(handle, 'sha256').digest()
            digest.update(b'F' + name + b'\0' + content)
            if entries is not None:
                entries[relative] = content
        else:
            raise ValueError(f'Missing or unsupported project entry: {path}')

    visit(root)
    return digest.hexdigest()


def _copy_new_tree(source: Path, target: Path) -> None:
    if target.exists() or is_link(target) or target.resolve().is_relative_to(source.resolve()):
        raise ValueError('Unsafe or existing copy destination')
    needed = tree_size(source)
    if shutil.disk_usage(target.parent).free < needed:
        raise ValueError(f'Insufficient space for a verified copy ({needed} bytes needed)')
    shutil.copytree(source, target, symlinks=True)


def stage_verified_tree(source: Path, target: Path, expected: str) -> None:
    """The caller hashed the source just before staging and checks it again at the directory switch."""
    _copy_new_tree(source, target)
    if tree_digest(target) != expected:
        raise ValueError('Working copy changed during staging or copy integrity check failed')


def verified_copytree(source: Path, target: Path, expected: str | None = None) -> str:
    """Require a new destination and matching bytes on both sides of the copy."""
    before = tree_digest(source)
    if expected is not None and before != expected:
        raise ValueError('Backup integrity check failed or working copy changed since preparation')
    _copy_new_tree(source, target)
    if tree_digest(target) != before or tree_digest(source) != before:
        raise ValueError('Files changed during copy or copy integrity check failed')
    return before


def has_control_chars(value: str, allowed: str = '\t\r\n') -> bool:
    return any(ord(c) < 32 and c not in allowed for c in value)


def check_text(value, what: str, limit: int, multiline: bool = False, required: bool = True) -> str:
    """Validate text that InTouch stores: length, control characters, cp1252."""
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f'{what} must be a {"non-empty " if required else ""}string of at most {limit} characters')
    if multiline and has_control_chars(value):
        raise ValueError(f'{what} contains control characters')
    if not multiline and (has_control_chars(value, '') or value != value.strip()):
        raise ValueError(f'{what} must be a single line without control characters or edge spaces')
    try:
        value.encode('cp1252')
    except UnicodeEncodeError:
        raise ValueError(f'{what} contains characters that InTouch (cp1252) cannot store') from None
    return value


def crlf(text: str) -> str:
    """Normalise any line ending to CRLF, as WindowMaker stores scripts."""
    return text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\r\n')


def script_lines(text: str) -> list[str]:
    """Compare scripts the way the window report prints them: no trailing blanks, common indent removed."""
    lines = [line.rstrip() for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    indent = min((len(l) - len(l.lstrip()) for l in lines if l), default=0)
    return [l[indent:] for l in lines]


def check_command_path(path: Path | str, what: str = 'Workspace path'):
    """WindowMaker command files and legacy command lines: ASCII, no delimiters, no "-l" switch."""
    value = str(path)
    if not value.isascii() or any(c in value for c in '\r\n,"'):
        raise ValueError(f'{what} must be plain ASCII without commas or quotes for WindowMaker command files')
    if '-l' in value.lower():
        raise ValueError(f'{what} cannot contain "-l" (WindowMaker reads it as a command-line switch)')
    return value


def tree_size(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob('*') if p.is_file()) if root.exists() else 0
