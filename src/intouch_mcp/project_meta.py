"""Offline InTouch project version and metadata detection (zero ``wm.exe`` / Win32 calls).

Inspects project-level files present on disk (``vers_res.inf``, ``app.ver``, ``INTOUCH.INI``,
and ``.win`` TLV headers) to identify InTouch 2012 (``10.5`` / ``10.6``) vs InTouch 2017
(``17.x``) projects and surface 2017 Modern/Galaxy repository warnings completely offline.
"""
from __future__ import annotations

from pathlib import Path
import re
import struct

from .common import atomic_write_bytes, read_window_index
from . import tlv

MAX_META_FILE = 1_000_000
MAX_WIN_HEADER_SCAN = 262_144
MAX_WIN_SAMPLES = 5
MAX_DISPLAY_SAMPLE = 50

MAPPING_TABLE_FILE = 'MappingTable.aaMap'
ITOCX_FILE = 'itocx.cfg'
ITGUID_FILE = 'itguid.cfg'

_GALAXY_REPO_KEYS: tuple[tuple[str, str, bool], ...] = (
    ('repositoryname', 'repository_name', False),
    ('appmode', 'app_mode', True),
    ('idemanagedapp', 'ide_managed_app', True),
    ('saoconverted', 'sao_converted', True),
    ('cachearchestragraphics', 'cache_archestra_graphics', True),
)

# Verified 22-byte binary vers_res.inf layout (InTouch 2012 & 2017):
#   <HHIHIII -> (screen_width, screen_height, format_version, magic=25, field4=3, os_major, os_minor)
VERS_RES_STRUCT = struct.Struct('<HHIHIII')
VERS_RES_SIZE = VERS_RES_STRUCT.size
VERS_RES_MAGIC = 25
VERS_RES_DEFAULT_FIELD4 = 3

# Verified binary format_version values from vers_res.inf and .win rid=0x003C (60).
FORMAT_VERSION_MAP: dict[int, tuple[str, str]] = {
    2008: ('legacy', 'legacy'),
    2013: ('10.0', 'legacy'),
    2018: ('10.1', 'legacy'),
    2020: ('10.5/10.6', '2012'),
    2160: ('17.3', '2017'),
}

_VERSION_RE = re.compile(r'(?<![\d.])(\d{1,2})\.(\d{1,3})(?:\.(\d+))?(?:\.(\d+))?(?![\d.])')
_RES_X_RE = re.compile(r'\b(\d{3,5})(\s*[xX\u00d7]\s*)(\d{3,5})\b')
_KNOWN_BINARY_MAJORS = frozenset({7, 8, 9, 10, 11, 17, 20, 23})

REPOSITORY_WARNING = (
    'This application references an external ArchestrA/Galaxy repository '
    '(RepositoryName in INTOUCH.INI). Copying the application folder alone does '
    'not isolate the Galaxy repository; move or back it up using vendor .aaPKG.'
)
IDE_MANAGED_WARNING = (
    'This application is marked as IDE-managed (IDEManagedApp in INTOUCH.INI). '
    'Direct folder edits may conflict with the parent Galaxy IDE.'
)


def decode_text_with_encoding(data: bytes, *, errors: str = 'strict') -> tuple[str, str]:
    """Decode text bytes and return ``(text, encoding)`` preserving BOM endianness.

    Supported encodings:
    * ``utf-16-be`` (BOM ``FE FF``)
    * ``utf-16-le`` (BOM ``FF FE``)
    * ``utf-8-sig`` (BOM ``EF BB BF``)
    * ``cp1252`` fallback

    Returned text has any leading BOM stripped so INI/CSV parsers can consume it directly.
    Use :func:`encode_text_with_encoding` to re-encode with the exact original BOM/endianness.
    """
    if data.startswith(b'\xfe\xff'):
        return data[2:].decode('utf-16-be', errors=errors), 'utf-16-be'
    if data.startswith(b'\xff\xfe'):
        return data[2:].decode('utf-16-le', errors=errors), 'utf-16-le'
    if data.startswith(b'\xef\xbb\xbf'):
        return data.decode('utf-8-sig', errors=errors), 'utf-8-sig'
    return data.decode('cp1252', errors=errors), 'cp1252'


def encode_text_with_encoding(text: str, encoding: str) -> bytes:
    """Re-encode ``text`` with ``encoding`` (restoring BOM for UTF-16-BE/LE and UTF-8-SIG)."""
    enc = encoding.lower()
    if enc == 'utf-16-be':
        return b'\xfe\xff' + text.encode('utf-16-be')
    if enc == 'utf-16-le':
        return b'\xff\xfe' + text.encode('utf-16-le')
    if enc == 'utf-8-sig':
        return text.encode('utf-8-sig')
    return text.encode(encoding)


def normalize_release(version_text: str | None) -> str | None:
    """Normalize a raw InTouch version string to a release token (e.g. ``'10.5'``, ``'10.6'``, ``'17.3'``, ``'17.x'``)."""
    if not version_text:
        return None
    match = _VERSION_RE.search(version_text)
    if match:
        major = int(match.group(1))
        minor = int(match.group(2))
        if major == 10 and minor == 50:
            minor = 5
        elif major == 10 and minor == 60:
            minor = 6
        return f'{major}.{minor}'
    lowered = version_text.casefold()
    upd = re.search(r'2017\s*(?:r\d+\s*)?(?:update|u|sp)\s*(\d+)', lowered)
    if upd:
        return f'17.{int(upd.group(1))}'
    if '2017' in lowered:
        return '17.x'
    if '2012 r2' in lowered or '2012r2' in lowered:
        return '10.6'
    if '2012' in lowered:
        return '10.5'
    return None


def format_version_to_release(format_version: int | None) -> tuple[str | None, str]:
    """Map a binary InTouch ``format_version`` (e.g. ``2020``, ``2160``) to ``(release, family)``."""
    if format_version is None:
        return None, 'unknown'
    return FORMAT_VERSION_MAP.get(format_version, (None, 'unknown'))


def release_family(release: str | None) -> str:
    """Map a release string to ``'2012'``, ``'2017'``, ``'legacy'``, or ``'unknown'``."""
    if not release:
        return 'unknown'
    norm = release.strip().casefold()
    if norm in ('10.5', '10.6', '10.5/10.6') or norm.startswith(('10.5.', '10.6.')):
        return '2012'
    if norm == '17.x' or re.fullmatch(r'17\.\d+(?:\.\d+)*', norm):
        return '2017'
    if norm in ('legacy', '10.0', '10.1') or norm.startswith(('10.0.', '10.1.')):
        return 'legacy'
    return 'unknown'


def _is_plausible_resolution(width: int, height: int) -> bool:
    return 320 <= width <= 15360 and 200 <= height <= 8640


def _looks_binary(data: bytes) -> bool:
    if not data:
        return False
    if data.startswith((b'\xfe\xff', b'\xff\xfe', b'\xef\xbb\xbf')):
        return False
    if b'\x00' in data:
        return True
    control = sum(1 for b in data if b < 32 and b not in (9, 10, 13))
    return control > 0


def _extract_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((';', '#', '[')):
            continue
        if '=' in stripped:
            key, value = stripped.split('=', 1)
            key = key.strip()
            if key:
                fields[key] = value.strip()
    return fields


def _extract_version_from_text(text: str, fields: dict[str, str]) -> tuple[str | None, str | None]:
    # Prefer explicit version keys when present.
    lower_fields = {k.casefold(): v for k, v in fields.items()}
    for key in ('intouchversion', 'productversion', 'appversion', 'version', 'ver'):
        val = lower_fields.get(key)
        if val:
            rel = normalize_release(val)
            if rel:
                return val, rel
    match = _VERSION_RE.search(text)
    if match:
        raw_ver = match.group(0)
        return raw_ver, normalize_release(raw_ver)
    rel = normalize_release(text)
    if rel:
        return text.strip().splitlines()[0].strip(), rel
    return None, None


def _extract_resolution_from_text(text: str, fields: dict[str, str]) -> list[int] | None:
    lower_fields = {k.casefold(): v for k, v in fields.items()}
    for w_key, h_key in (('width', 'height'), ('screenwidth', 'screenheight'),
                         ('xres', 'yres'), ('reswidth', 'resheight'), ('devwidth', 'devheight')):
        w_val, h_val = lower_fields.get(w_key), lower_fields.get(h_key)
        if w_val and h_val and w_val.isdigit() and h_val.isdigit():
            w, h = int(w_val), int(h_val)
            if _is_plausible_resolution(w, h):
                return [w, h]
    for res_key in ('resolution', 'screen', 'screenresolution', 'devresolution'):
        val = lower_fields.get(res_key)
        if val:
            nums = [int(x) for x in re.findall(r'\d+', val)]
            if len(nums) >= 2 and _is_plausible_resolution(nums[0], nums[1]):
                return [nums[0], nums[1]]
    x_match = _RES_X_RE.search(text)
    if x_match:
        w, h = int(x_match.group(1)), int(x_match.group(3))
        if _is_plausible_resolution(w, h):
            return [w, h]
    # Positional integer tokens (excluding dotted version tokens).
    cleaned = _VERSION_RE.sub(' ', text)
    ints = [int(tok) for tok in re.findall(r'(?<![\d.])\d{3,5}(?![\d.])', cleaned)]
    for idx in range(len(ints) - 1):
        if _is_plausible_resolution(ints[idx], ints[idx + 1]):
            return [ints[idx], ints[idx + 1]]
    return None


def _extract_binary_strings(data: bytes) -> list[str]:
    found: list[str] = []
    # Embedded UTF-16LE ASCII strings (4+ chars).
    for match in re.finditer(rb'(?:[\x20-\x7e]\x00){3,}', data):
        found.append(match.group(0).decode('utf-16-le', errors='ignore'))
    # Embedded ASCII strings (3+ chars).
    for match in re.finditer(rb'[\x20-\x7e]{3,}', data):
        found.append(match.group(0).decode('ascii', errors='ignore'))
    return found


def _is_binary_vers_res_22(data: bytes) -> bool:
    """Return True when ``data`` matches the real 22-byte binary ``vers_res.inf`` header."""
    if len(data) != VERS_RES_SIZE:
        return False
    width, height, format_version, magic, _field4, _os_major, _os_minor = VERS_RES_STRUCT.unpack(data)
    if not _is_plausible_resolution(width, height):
        return False
    return format_version in FORMAT_VERSION_MAP or magic == VERS_RES_MAGIC


def encode_vers_res_bytes(
    screen_width: int,
    screen_height: int,
    format_version: int = 2020,
    *,
    magic: int = VERS_RES_MAGIC,
    field4: int = VERS_RES_DEFAULT_FIELD4,
    os_major: int = 6,
    os_minor: int = 1,
) -> bytes:
    """Encode a real 22-byte binary ``vers_res.inf`` payload (``<HHIHIII``)."""
    for name, val, lo, hi in (
        ('screen_width', screen_width, 1, 0xFFFF),
        ('screen_height', screen_height, 1, 0xFFFF),
        ('format_version', format_version, 0, 0xFFFFFFFF),
        ('magic', magic, 0, 0xFFFF),
        ('field4', field4, 0, 0xFFFFFFFF),
        ('os_major', os_major, 0, 0xFFFFFFFF),
        ('os_minor', os_minor, 0, 0xFFFFFFFF),
    ):
        if not isinstance(val, int) or isinstance(val, bool) or not (lo <= val <= hi):
            raise ValueError(f'{name} must be an integer in [{lo}, {hi}]: {val!r}')
    return VERS_RES_STRUCT.pack(
        screen_width,
        screen_height,
        format_version,
        magic,
        field4,
        os_major,
        os_minor,
    )


def parse_vers_res_bytes(data: bytes) -> dict:
    """Parse ``vers_res.inf`` bytes defensively (text, key-value, 22-byte binary, or legacy binary)."""
    if not data:
        return {'encoding': 'empty', 'raw': '', 'version': None, 'release': None,
                'format_version': None, 'resolution': None, 'fields': {}}

    if not _looks_binary(data):
        text, encoding = decode_text_with_encoding(data, errors='replace')
        fields = _extract_fields(text)
        version, release = _extract_version_from_text(text, fields)
        resolution = _extract_resolution_from_text(text, fields)
        return {
            'encoding': encoding,
            'raw': text,
            'version': version,
            'release': release,
            'format_version': None,
            'resolution': resolution,
            'fields': fields,
        }

    # Verified 22-byte binary vers_res.inf (<HHIHIII): width, height, format_version, magic, field4, os_major, os_minor.
    if _is_binary_vers_res_22(data):
        width, height, format_version, magic, field4, os_major, os_minor = VERS_RES_STRUCT.unpack(data)
        release, _family = format_version_to_release(format_version)
        return {
            'encoding': 'binary',
            'raw': data.hex(),
            'version': str(format_version),
            'release': release,
            'format_version': format_version,
            'resolution': [width, height],
            'magic': magic,
            'field4': field4,
            'os_version': [os_major, os_minor],
            'fields': {},
        }

    # Binary fallback: look for embedded strings or packed integers.
    strings = _extract_binary_strings(data)
    joined = '\n'.join(strings)
    fields = _extract_fields(joined)
    version, release = _extract_version_from_text(joined, fields)
    resolution = _extract_resolution_from_text(joined, fields)

    if release is None and len(data) >= 4:
        maj, minor = struct.unpack_from('<HH', data, 0)
        if maj in _KNOWN_BINARY_MAJORS and minor <= 99:
            version = f'{maj}.{minor}'
            release = normalize_release(version)
    if resolution is None and len(data) >= 8:
        # Check common packed <II or <HH pairs after a 4-byte or 8-byte header.
        for fmt, step in (('<II', 8), ('<HH', 4)):
            for pos in range(0, len(data) - step + 1, 2):
                w, h = struct.unpack_from(fmt, data, pos)
                if _is_plausible_resolution(w, h):
                    resolution = [w, h]
                    break
            if resolution is not None:
                break

    return {
        'encoding': 'binary',
        'raw': data.hex(),
        'version': version,
        'release': release,
        'format_version': None,
        'resolution': resolution,
        'fields': fields,
    }


def _replace_resolution_in_text(text: str, width: int, height: int) -> str | None:
    """Replace the screen resolution in a text ``vers_res.inf`` while preserving formatting."""
    lines = text.splitlines(keepends=True)
    # 1. Key-value width/height pairs.
    key_pairs = (
        ('width', 'height'),
        ('screenwidth', 'screenheight'),
        ('xres', 'yres'),
        ('reswidth', 'resheight'),
        ('devwidth', 'devheight'),
    )
    kv_line_re = re.compile(r'^(\s*)([^=\r\n]+?)(\s*=\s*)(\d+)([ \t]*(?:\r\n|\n|\r)?)$')
    for w_key, h_key in key_pairs:
        w_idx: int | None = None
        h_idx: int | None = None
        w_match = None
        h_match = None
        for idx, line in enumerate(lines):
            m = kv_line_re.match(line)
            if not m:
                continue
            key_norm = m.group(2).strip().casefold()
            if key_norm == w_key and w_idx is None:
                w_idx, w_match = idx, m
            elif key_norm == h_key and h_idx is None:
                h_idx, h_match = idx, m
        if w_idx is not None and h_idx is not None and w_match and h_match:
            if _is_plausible_resolution(int(w_match.group(4)), int(h_match.group(4))):
                lines[w_idx] = f'{w_match.group(1)}{w_match.group(2)}{w_match.group(3)}{width}{w_match.group(5)}'
                lines[h_idx] = f'{h_match.group(1)}{h_match.group(2)}{h_match.group(3)}{height}{h_match.group(5)}'
                return ''.join(lines)

    # 2. Explicit WxH pattern (e.g. 1920x1080 or Resolution=1920x1080).
    for m in _RES_X_RE.finditer(text):
        if _is_plausible_resolution(int(m.group(1)), int(m.group(3))):
            return f'{text[:m.start()]}{width}{m.group(2)}{height}{text[m.end():]}'

    # 3. Positional integer pair outside dotted version tokens.
    ver_spans = [(m.start(), m.end()) for m in _VERSION_RE.finditer(text)]
    int_matches = [
        m for m in re.finditer(r'(?<![\d.])\d{3,5}(?![\d.])', text)
        if not any(vs <= m.start() and m.end() <= ve for vs, ve in ver_spans)
    ]
    for idx in range(len(int_matches) - 1):
        m1, m2 = int_matches[idx], int_matches[idx + 1]
        if _is_plausible_resolution(int(m1.group(0)), int(m2.group(0))):
            return f'{text[:m1.start()]}{width}{text[m1.end():m2.start()]}{height}{text[m2.end():]}'
    return None


def update_vers_res_resolution(
    app: Path,
    width: int,
    height: int,
    *,
    strict_bounds: bool = True,
) -> dict:
    """Update screen width & height in ``app / vers_res.inf`` atomically.

    For real 22-byte binary ``vers_res.inf``, patches only bytes ``0..4`` (``<HH``),
    preserving ``format_version``, magic, field4, and OS version fields byte-for-byte.
    For text ``vers_res.inf``, updates the resolution in place preserving encoding/BOM.
    """
    data, result = plan_vers_res_resolution(app, width, height, strict_bounds=strict_bounds)
    if result['changed']:
        atomic_write_bytes(Path(result['path']), data)
    return result


def plan_vers_res_resolution(
    app: Path, width: int, height: int, *, strict_bounds: bool = True
) -> tuple[bytes, dict]:
    """Preview the exact metadata update without writing a file."""
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or (not _is_plausible_resolution(width, height) if strict_bounds else (width < 1 or height < 1))
    ):
        raise ValueError(f'Invalid screen resolution (expected plausible positive ints): {width!r}x{height!r}')

    path = Path(app) / 'vers_res.inf'
    if not path.is_file():
        raise FileNotFoundError(f'vers_res.inf not found in {app}')
    if path.stat().st_size > MAX_META_FILE:
        raise ValueError(f'Metadata file too large: {path.name}')

    data = path.read_bytes()
    if not data:
        raise ValueError('vers_res.inf is empty')

    if not _looks_binary(data):
        text, encoding = decode_text_with_encoding(data, errors='strict' if strict_bounds else 'replace')
        parsed = parse_vers_res_bytes(data)
        old_res = parsed.get('resolution')
        updated_text = _replace_resolution_in_text(text, width, height)
        if updated_text is None:
            raise ValueError('Could not locate screen resolution in text vers_res.inf')
        new_data = encode_text_with_encoding(updated_text, encoding)
        changed = new_data != data
        return new_data, {
            'path': str(path),
            'encoding': encoding,
            'previous_resolution': old_res,
            'resolution': [width, height],
            'format_version': None,
            'changed': changed,
        }

    is_bin_22 = _is_binary_vers_res_22(data) if strict_bounds else (len(data) == VERS_RES_SIZE)
    if is_bin_22:
        if width > 0xFFFF or height > 0xFFFF:
            raise ValueError(
                f'Binary vers_res.inf stores uint16 dimensions (<= 65535): ({width}, {height})'
            )
        old_w, old_h, format_version, _magic, _field4, _os_major, _os_minor = VERS_RES_STRUCT.unpack(data)
        new_data = struct.pack('<HH', width, height) + data[4:]
        changed = new_data != data
        return new_data, {
            'path': str(path),
            'encoding': 'binary',
            'previous_resolution': [old_w, old_h],
            'resolution': [width, height],
            'format_version': format_version,
            'changed': changed,
        }

    raise ValueError(f'Unsupported binary vers_res.inf format ({len(data)} bytes)')


def parse_vers_res(path: Path) -> dict | None:
    """Parse ``vers_res.inf`` from ``path``; returns ``None`` if absent."""
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_META_FILE:
        raise ValueError(f'Metadata file too large: {path.name}')
    return parse_vers_res_bytes(path.read_bytes())


def parse_app_ver_bytes(data: bytes) -> dict:
    """Parse ``app.ver`` bytes defensively (text, key-value, counter, or binary variants)."""
    if not data:
        return {'encoding': 'empty', 'raw': '', 'version': None, 'release': None,
                'counter': None, 'fields': {}}

    if not _looks_binary(data):
        text, encoding = decode_text_with_encoding(data, errors='replace')
        fields = _extract_fields(text)
        version, release = _extract_version_from_text(text, fields)
        counter: int | None = None
        stripped = text.strip()
        if stripped.isdigit():
            counter = int(stripped)
        else:
            lower_fields = {k.casefold(): v for k, v in fields.items()}
            for key in ('applicationversionno', 'savecounter', 'build', 'counter'):
                val = lower_fields.get(key)
                if val and val.isdigit():
                    counter = int(val)
                    break
        return {
            'encoding': encoding,
            'raw': text,
            'version': version,
            'release': release,
            'counter': counter,
            'fields': fields,
        }

    # Binary variant: extract embedded strings, packed <HH / <II major.minor, or u32 counter.
    strings = _extract_binary_strings(data)
    joined = '\n'.join(strings)
    fields = _extract_fields(joined)
    version, release = _extract_version_from_text(joined, fields)
    counter = None

    if release is None:
        if len(data) == 4:
            maj, minor = struct.unpack('<HH', data)
            if maj in _KNOWN_BINARY_MAJORS and minor <= 99:
                version = f'{maj}.{minor}'
                release = normalize_release(version)
            else:
                counter = struct.unpack('<I', data)[0]
        elif len(data) == 8:
            maj, minor = struct.unpack('<II', data)
            if maj in _KNOWN_BINARY_MAJORS and minor <= 99:
                version = f'{maj}.{minor}'
                release = normalize_release(version)
            else:
                maj16, minor16 = struct.unpack_from('<HH', data, 0)
                if maj16 in _KNOWN_BINARY_MAJORS and minor16 <= 99:
                    version = f'{maj16}.{minor16}'
                    release = normalize_release(version)

    return {
        'encoding': 'binary',
        'raw': data.hex(),
        'version': version,
        'release': release,
        'counter': counter,
        'fields': fields,
    }


def parse_app_ver(path: Path) -> dict | None:
    """Parse ``app.ver`` from ``path``; returns ``None`` if absent."""
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_META_FILE:
        raise ValueError(f'Metadata file too large: {path.name}')
    return parse_app_ver_bytes(path.read_bytes())


def _parse_intouch_ini(path: Path) -> dict | None:
    if not path.is_file() or path.stat().st_size > MAX_META_FILE:
        return None
    text, encoding = decode_text_with_encoding(path.read_bytes(), errors='replace')
    section: str | None = None
    intouch_keys: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((';', '#')):
            continue
        if stripped.startswith('[') and stripped.endswith(']'):
            section = stripped[1:-1].strip().casefold()
            continue
        if section == 'intouch' and '=' in stripped:
            key, val = stripped.split('=', 1)
            intouch_keys[key.strip().casefold()] = val.strip()

    explicit_version = None
    explicit_release = None
    for key in ('intouchversion', 'productversion', 'appversion', 'version'):
        val = intouch_keys.get(key)
        if val:
            rel = normalize_release(val)
            if rel:
                explicit_version, explicit_release = val, rel
                break

    repository = intouch_keys.get('repositoryname') or None
    ide_raw = intouch_keys.get('idemanagedapp', '').strip().casefold()
    ide_managed = bool(ide_raw and ide_raw not in ('0', 'false', 'no'))

    return {
        'encoding': encoding,
        'version': explicit_version,
        'release': explicit_release,
        'repository': repository,
        'ide_managed': ide_managed,
        'application_version_no': intouch_keys.get('applicationversionno'),
    }


def _sample_win_headers(project: Path) -> dict | None:
    candidates: list[Path] = []
    for entry in read_window_index(project):
        path = project / f"win{entry['number']:05d}.win"
        if path.is_file():
            candidates.append(path)
        if len(candidates) >= MAX_WIN_SAMPLES:
            break
    if not candidates:
        candidates = sorted(project.glob('win*.win'))[:MAX_WIN_SAMPLES]
    if not candidates:
        return None

    format_versions: set[int] = set()
    resolutions: list[list[int]] = []
    files_checked: list[str] = []
    for path in candidates:
        vals: dict[int, int] = {}
        try:
            for rec in tlv.iter_records_from_file(
                path,
                stop_rids=tlv.OBJECT_SECTION_RIDS,
                max_bytes=MAX_WIN_HEADER_SCAN,
                stop_at_sentinel=True,
                strict=False,
            ):
                if rec.rid in (60, 61, 62) and rec.rid not in vals and len(rec.payload) >= 4:
                    num = tlv.decode_i32(rec.payload)
                    if num is not None:
                        vals[rec.rid] = num
                if {60, 61, 62} <= vals.keys():
                    break
        except (ValueError, OSError, struct.error):
            continue
        if vals:
            files_checked.append(path.name)
            if 60 in vals:
                format_versions.add(vals[60])
            if 61 in vals and 62 in vals:
                res = [vals[61], vals[62]]
                if res not in resolutions:
                    resolutions.append(res)

    if not files_checked:
        return None
    return {
        'files_sampled': files_checked,
        'format_versions': sorted(format_versions),
        'screen_resolutions': resolutions,
    }


def _is_ambiguous_release(release: str) -> bool:
    return release.endswith('.x') or '/' in release


def _releases_compatible(a: str, b: str) -> bool:
    if a == b:
        return True
    if a.endswith('.x') or b.endswith('.x'):
        fam_a = release_family(a)
        return fam_a != 'unknown' and fam_a == release_family(b)
    if '/' in a:
        return b in a.split('/')
    if '/' in b:
        return a in b.split('/')
    return False


def detect_project_release(project: Path) -> dict:
    """Detect InTouch project release & metadata 100% offline from project files.

    Returns a dictionary containing:
    * ``release``: normalized release string (``'10.5'``, ``'10.6'``, ``'10.5/10.6'``,
      ``'17.3'``, ``'17.x'``, ``'10.1'``, ``'10.0'``, ``'legacy'``, or ``None``)
    * ``family``: ``'2012'`` for 10.5/10.6, ``'2017'`` for 17.x, ``'legacy'`` for older, or ``'unknown'``
    * ``format_version``: binary format version (e.g. ``2020``, ``2160``) from ``vers_res.inf`` or ``.win`` ``rid=60``
    * ``sources``: mapping of contributing file names to parsed metadata
    * ``warnings``: list of advisory warnings (e.g., 2017 Modern/Galaxy repository, source mismatch)
    * ``resolution``: ``[width, height]`` from ``vers_res.inf`` if present, else ``None``
    * ``is_modern_app``: True if ``RepositoryName`` or ``IDEManagedApp`` is set in ``INTOUCH.INI``
    """
    project = Path(project)
    sources: dict[str, dict] = {}
    warnings: list[str] = []
    detected_releases: list[tuple[str, str]] = []

    vers_res = parse_vers_res(project / 'vers_res.inf')
    if vers_res is not None:
        sources['vers_res.inf'] = vers_res
        if vers_res.get('release'):
            detected_releases.append(('vers_res.inf', vers_res['release']))

    app_ver = parse_app_ver(project / 'app.ver')
    if app_ver is not None:
        sources['app.ver'] = app_ver
        if app_ver.get('release'):
            detected_releases.append(('app.ver', app_ver['release']))

    ini = _parse_intouch_ini(project / 'INTOUCH.INI')
    is_modern = False
    if ini is not None:
        sources['INTOUCH.INI'] = ini
        if ini.get('release'):
            detected_releases.append(('INTOUCH.INI', ini['release']))
        if ini.get('repository'):
            is_modern = True
            warnings.append(REPOSITORY_WARNING)
        if ini.get('ide_managed'):
            is_modern = True
            warnings.append(IDE_MANAGED_WARNING)

    win_headers = _sample_win_headers(project)
    if win_headers is not None:
        sources['.win'] = win_headers

    format_version: int | None = None
    if vers_res and vers_res.get('format_version') is not None:
        format_version = vers_res['format_version']
    elif win_headers and win_headers.get('format_versions'):
        format_version = win_headers['format_versions'][-1]

    win_release: str | None = None
    if win_headers and win_headers.get('format_versions'):
        for fv in reversed(win_headers['format_versions']):
            mapped_rel, _mapped_fam = format_version_to_release(fv)
            if mapped_rel is not None:
                win_release = mapped_rel
                break

    # Choose the most specific release with precedence:
    # vers_res.inf > app.ver > INTOUCH.INI > .win rid=60 fallback > modern fallback.
    release: str | None = None
    if detected_releases:
        release = detected_releases[0][1]
        if _is_ambiguous_release(release):
            for _src, cand in detected_releases[1:]:
                if not _is_ambiguous_release(cand) and _releases_compatible(release, cand):
                    release = cand
                    break
    elif win_release is not None:
        release = win_release
    elif is_modern:
        release = '17.x'

    has_conflict = any(
        not _releases_compatible(detected_releases[i][1], detected_releases[j][1])
        for i in range(len(detected_releases))
        for j in range(i + 1, len(detected_releases))
    )
    if has_conflict:
        summary = ', '.join(f'{src}={rel}' for src, rel in detected_releases)
        warnings.append(f'Conflicting project versions detected across metadata files ({summary})')

    family = release_family(release)
    if family == 'unknown' and format_version is not None:
        _rel, mapped_fam = format_version_to_release(format_version)
        if mapped_fam != 'unknown':
            family = mapped_fam
    if family == 'unknown' and is_modern:
        family = '2017'

    formats = set((win_headers or {}).get('format_versions', ()))
    if format_version is not None:
        formats.add(format_version)
    if len(formats) > 1 or any(format_version_to_release(fv)[1] != family for fv in formats):
        has_conflict = True
        warnings.append(f'Conflicting .win formats and project metadata: {sorted(formats)}, family {family}')

    resolution = vers_res.get('resolution') if vers_res else None
    return {
        'format_conflict': has_conflict,
        'release': release,
        'family': family,
        'format_version': format_version,
        'sources': sources,
        'warnings': warnings,
        'resolution': resolution,
        'is_modern_app': is_modern,
    }


def _read_7bit_uint(buf: bytes, off: int) -> tuple[int, int]:
    """Read a .NET ``BinaryReader`` 7-bit LEB128 unsigned integer."""
    value = 0
    shift = 0
    while True:
        if off >= len(buf):
            raise ValueError('Truncated 7-bit length prefix')
        if shift >= 35:
            raise ValueError('Invalid 7-bit length prefix (>5 bytes)')
        byte = buf[off]
        off += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return value, off
        shift += 7


def _read_7bit_str(buf: bytes, off: int) -> tuple[str, int]:
    """Read a 7-bit length-prefixed UTF-8 string."""
    length, off = _read_7bit_uint(buf, off)
    end = off + length
    if end > len(buf):
        raise ValueError(f'Truncated 7-bit string (need {length} bytes at offset {off})')
    return buf[off:end].decode('utf-8', errors='replace'), end


def parse_mapping_table_bytes(raw: bytes) -> dict:
    """Read InTouch 2017 ``MappingTable.aaMap`` binary bytes (read-only)."""
    if len(raw) < 12:
        raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: shorter than 12 bytes')
    off = 0
    version = struct.unpack_from('<I', raw, off)[0]
    off += 4
    map_id, off = _read_7bit_str(raw, off)
    if off + 4 > len(raw):
        raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: truncated window count')
    win_count = struct.unpack_from('<I', raw, off)[0]
    off += 4
    windows: dict[int, list[int]] = {}
    for _ in range(win_count):
        if off + 8 > len(raw):
            raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: truncated window entry')
        win_num, sym_ref_count = struct.unpack_from('<II', raw, off)
        off += 8
        need = 4 * sym_ref_count
        if off + need > len(raw):
            raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: truncated window symbol indices')
        windows[win_num] = list(struct.unpack_from(f'<{sym_ref_count}I', raw, off))
        off += need
    if off + 4 > len(raw):
        raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: truncated symbol count')
    sym_count = struct.unpack_from('<I', raw, off)[0]
    off += 4
    raw_symbols: list[str] = []
    for _ in range(sym_count):
        sym, off = _read_7bit_str(raw, off)
        raw_symbols.append(sym)
    if off != len(raw):
        raise ValueError(f'Malformed {MAPPING_TABLE_FILE}: {len(raw) - off} unexpected trailing bytes')
    symbols = [s[7:] if s.startswith('Symbol:') else s for s in raw_symbols]
    return {
        'version': version,
        'map_id': map_id,
        'windows': windows,
        'raw_symbols': raw_symbols,
        'symbols': symbols,
    }


def parse_mapping_table(project: Path) -> dict | None:
    """Parse ``MappingTable.aaMap`` from ``project``, or return ``None`` if absent."""
    path = Path(project) / MAPPING_TABLE_FILE
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_META_FILE:
        raise ValueError(f'Metadata file too large: {path.name}')
    return parse_mapping_table_bytes(path.read_bytes())


def parse_mapping_table_symbols(project: Path) -> list[str]:
    """Return sorted distinct ArchestrA symbol names registered in ``MappingTable.aaMap``."""
    parsed = parse_mapping_table(project)
    if parsed is None:
        return []
    return sorted({s for s in parsed['symbols'] if s})


def _read_mfc_string_len(buf: bytes, off: int) -> tuple[int, bool, int]:
    """Read MFC ``AfxReadStringLength`` returning ``(char_count, is_unicode, next_off)``."""
    if off >= len(buf):
        raise ValueError('Truncated MFC string length')
    first = buf[off]
    off += 1
    if first < 0xFF:
        return first, False, off
    if off + 2 > len(buf):
        raise ValueError('Truncated MFC extended string length')
    word = struct.unpack_from('<H', buf, off)[0]
    off += 2
    if word == 0xFFFE:
        # Unicode prefix marker; char count follows with the same encoding.
        if off >= len(buf):
            raise ValueError('Truncated MFC Unicode string length')
        u_first = buf[off]
        off += 1
        if u_first < 0xFF:
            return u_first, True, off
        if off + 2 > len(buf):
            raise ValueError('Truncated MFC Unicode extended length')
        u_word = struct.unpack_from('<H', buf, off)[0]
        off += 2
        if u_word == 0xFFFF:
            if off + 4 > len(buf):
                raise ValueError('Truncated MFC Unicode 32-bit length')
            u_len = struct.unpack_from('<I', buf, off)[0]
            return u_len, True, off + 4
        return u_word, True, off
    if word == 0xFFFF:
        if off + 4 > len(buf):
            raise ValueError('Truncated MFC 32-bit string length')
        length = struct.unpack_from('<I', buf, off)[0]
        return length, False, off + 4
    return word, False, off


def _read_mfc_string(buf: bytes, off: int) -> tuple[str, int]:
    """Read a length-prefixed MFC ``CArchive`` ``CString`` (ANSI CP1252 or UTF-16LE)."""
    char_count, is_unicode, off = _read_mfc_string_len(buf, off)
    byte_len = char_count * (2 if is_unicode else 1)
    end = off + byte_len
    if end > len(buf):
        raise ValueError(f'Truncated MFC string payload (need {byte_len} bytes at offset {off})')
    encoding = 'utf-16-le' if is_unicode else 'cp1252'
    return buf[off:end].decode(encoding, errors='replace'), end


def parse_mfc_string_map_bytes(raw: bytes) -> list[tuple[str, str]]:
    """Parse an MFC ``CMapStringToString`` binary stream (``itocx.cfg`` / ``itguid.cfg``).

    Reads exactly ``count`` key-value pairs per the leading ``CArchive::ReadCount`` header.
    WindowMaker may overwrite ``itguid.cfg`` without truncating older bytes, so trailing
    bytes past the ``count`` live entries are ignored.
    """
    if len(raw) < 2:
        raise ValueError('Malformed MFC string map: shorter than 2 bytes')
    count = struct.unpack_from('<H', raw, 0)[0]
    off = 2
    if count == 0xFFFF:
        if off + 4 > len(raw):
            raise ValueError('Malformed MFC string map: truncated 32-bit count')
        count = struct.unpack_from('<I', raw, off)[0]
        off += 4
    pairs: list[tuple[str, str]] = []
    for _ in range(count):
        key, off = _read_mfc_string(raw, off)
        val, off = _read_mfc_string(raw, off)
        pairs.append((key, val))
    return pairs


def parse_registered_activex(project: Path) -> dict:
    """Parse ActiveX control counters (``itocx.cfg``) and instance CLSIDs (``itguid.cfg``)."""
    project = Path(project)
    controls: list[dict] = []
    instances: list[dict] = []
    sources: list[str] = []

    ocx_path = project / ITOCX_FILE
    if ocx_path.is_file():
        if ocx_path.stat().st_size > MAX_META_FILE:
            raise ValueError(f'Metadata file too large: {ocx_path.name}')
        for name, raw_next in parse_mfc_string_map_bytes(ocx_path.read_bytes()):
            next_index: int | str = int(raw_next) if raw_next.isdigit() else raw_next
            controls.append({'name': name, 'next_index': next_index})
        sources.append(ITOCX_FILE)

    guid_path = project / ITGUID_FILE
    if guid_path.is_file():
        if guid_path.stat().st_size > MAX_META_FILE:
            raise ValueError(f'Metadata file too large: {guid_path.name}')
        for inst_name, clsid in parse_mfc_string_map_bytes(guid_path.read_bytes()):
            instances.append({'name': inst_name, 'clsid': clsid})
        sources.append(ITGUID_FILE)

    clsids = sorted({entry['clsid'] for entry in instances if entry['clsid']})
    return {
        'controls': controls,
        'instances': instances,
        'clsids': clsids,
        'sources': sources,
    }


def parse_galaxy_repository(project: Path) -> dict | None:
    """Extract ArchestrA/Galaxy repository fields from ``INTOUCH.INI`` when present."""
    ini_path = Path(project) / 'INTOUCH.INI'
    if not ini_path.is_file() or ini_path.stat().st_size > MAX_META_FILE:
        return None
    text, _encoding = decode_text_with_encoding(ini_path.read_bytes(), errors='replace')
    section: str | None = None
    intouch_keys: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((';', '#')):
            continue
        if stripped.startswith('[') and stripped.endswith(']'):
            section = stripped[1:-1].strip().casefold()
            continue
        if section == 'intouch' and '=' in stripped:
            key, val = stripped.split('=', 1)
            key_norm = key.strip().casefold()
            val_clean = val.strip()
            if key_norm and val_clean:
                intouch_keys[key_norm] = val_clean

    result: dict[str, str | int | None] = {}
    any_present = False
    for ini_key, out_key, as_int in _GALAXY_REPO_KEYS:
        raw_val = intouch_keys.get(ini_key)
        if raw_val is None:
            result[out_key] = None
        else:
            any_present = True
            result[out_key] = int(raw_val) if (as_int and raw_val.isdigit()) else raw_val
    return result if any_present else None


def scan_available_galaxy_graphics(project: Path, *, sample_limit: int = MAX_DISPLAY_SAMPLE) -> dict:
    """Summarize cached ArchestrA graphics under ``Web/DisplayFiles/*.aaDisp``."""
    project = Path(project)
    display_dir = project / 'Web' / 'DisplayFiles'
    limit = max(0, int(sample_limit))
    if not display_dir.is_dir() or display_dir.is_symlink():
        return {
            'total_count': 0,
            'trend_symbols': [],
            'symbols_sample': [],
            'truncated': False,
        }

    stems: set[str] = set()
    for entry in display_dir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.casefold() == '.aadisp' and entry.stem:
            stems.add(entry.stem)

    ordered = sorted(stems)
    trend_symbols = [
        name for name in ordered
        if 'trend' in name.casefold() or 'historian' in name.casefold()
    ]
    return {
        'total_count': len(ordered),
        'trend_symbols': trend_symbols,
        'symbols_sample': ordered[:limit],
        'truncated': len(ordered) > limit,
    }


def scan_vendor_client_controls(project: Path) -> list[str]:
    """List vendor client-control DLLs under ``Vendors/*/*.dll`` as relative POSIX paths."""
    project = Path(project)
    vendors_dir = project / 'Vendors'
    if not vendors_dir.is_dir() or vendors_dir.is_symlink():
        return []

    dlls: list[str] = []
    for subdir in vendors_dir.iterdir():
        if subdir.is_symlink() or not subdir.is_dir():
            continue
        for entry in subdir.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.suffix.casefold() == '.dll':
                dlls.append(entry.relative_to(project).as_posix())
    return sorted(dlls)


def collect_project_inventory(project: Path, *, sample_limit: int = MAX_DISPLAY_SAMPLE) -> dict:
    """Collect offline ArchestrA graphics, Galaxy metadata, vendor DLLs, and ActiveX inventory."""
    project = Path(project)
    warnings: list[str] = []

    try:
        galaxy_repository = parse_galaxy_repository(project)
    except (OSError, ValueError) as exc:
        galaxy_repository = None
        warnings.append(f'INTOUCH.INI galaxy metadata unreadable: {exc}')

    try:
        embedded_symbols = parse_mapping_table_symbols(project)
    except (OSError, ValueError, struct.error) as exc:
        embedded_symbols = []
        warnings.append(f'{MAPPING_TABLE_FILE} unreadable: {exc}')

    try:
        available_graphics = scan_available_galaxy_graphics(project, sample_limit=sample_limit)
    except OSError as exc:
        available_graphics = {
            'total_count': 0,
            'trend_symbols': [],
            'symbols_sample': [],
            'truncated': False,
        }
        warnings.append(f'Web/DisplayFiles scan failed: {exc}')

    try:
        vendor_controls = scan_vendor_client_controls(project)
    except OSError as exc:
        vendor_controls = []
        warnings.append(f'Vendors scan failed: {exc}')

    try:
        registered_activex = parse_registered_activex(project)
    except (OSError, ValueError, struct.error) as exc:
        registered_activex = {'controls': [], 'instances': [], 'clsids': [], 'sources': []}
        warnings.append(f'ActiveX cfg unreadable: {exc}')

    inventory: dict = {
        'galaxy_repository': galaxy_repository,
        'embedded_archestra_symbols': embedded_symbols,
        'available_galaxy_graphics': available_graphics,
        'vendor_client_controls': vendor_controls,
        'registered_activex': registered_activex,
    }
    if warnings:
        inventory['inventory_warnings'] = warnings
    return inventory
