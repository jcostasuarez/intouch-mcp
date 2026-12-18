"""Vendor CSV engineering operations in disposable working copies."""
from __future__ import annotations
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import configparser
import csv
import datetime
from decimal import Decimal, InvalidOperation
import fnmatch
import hashlib
import io
import json
import shutil
from pathlib import Path
import re

from .native import (check_release, launch, launch_driver, legacy_path, pin_application, record_failure,
                     require_native_ready, require_pinned_application, restore_application)
from . import binscripts, native_report, project_meta, report_audit
from . import tagdb
from .tagdb import NUMERIC_FIELDS, SECTIONS
from .common import (ID_PATTERN, atomic_write_bytes, check_command_path, check_text, crlf, has_links, is_link, new_id,
                     read_json, read_window_index, remove_tree, stage_verified_tree, tree_digest, tree_size, verified_copytree,
                     window_titles, write_json)
from .workspace import REPOSITORY_WARNING, Workspace, check_native_project, running_intouch
from .design import window_xml
from .project_meta import decode_text_with_encoding, encode_text_with_encoding, parse_galaxy_repository
from . import windows as wnd
from . import winbuilder
from . import winfiles
from . import winobjects
from . import xrefs
from . import objects as objs
from . import resolution as res
from . import scriptfiles

CSV_SECTION_PATTERN = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,63}')
CSV_DIRECTIVE_PATTERN = re.compile(r'[A-Za-z][A-Za-z0-9_]*=.*')
CSV_NAME_PATTERN = re.compile(r'^(?=.{1,32}$)(?:[^\W\d]|[_$#@])(?:[^\W]|[_$\-#@%])*(?:\\(?:[^\W]|[_$\-#@%])+)*$')
# Observed on InTouch DBLoad: exit 1 when the file is accepted, 0 on any error.
DBLOAD_SUCCESS = 1
CONFIG = {'WinWidth': (320, 7680), 'WinHeight': (240, 4320), 'WinLeft': (-32000, 32000),
          'WinTop': (-32000, 32000), 'WinFullScreen': (0, 1), 'AlwaysMaximize': (0, 1),
          'WindowViewerStartupIconic': (0, 1), 'ViewNoTitleBar': (0, 1),
          'ViewMenuBar': (0, 1), 'ViewShowCursor': (0, 1), 'ViewHideCursor': (0, 1),
          'SnapOn': (0, 1), 'GridVisible': (0, 1), 'GridInterval': (1, 100),
          'UndoLevels': (1, 100), 'TimeUpdateFrequency': (100, 60000),
          'TimerTickInterval': (10, 1000), 'BlinkFrequencySlow': (100, 10000),
          'BlinkFrequencyMedium': (100, 10000), 'BlinkFrequencyFast': (100, 10000),
          # WindowViewer kiosk/lockdown options (1 = locked down).
          'ViewNoClose': (0, 1), 'DisableCtrlBreak': (0, 1), 'ViewDisableAltKey': (0, 1),
          'ViewDisableCtrlEscKey': (0, 1), 'ViewDisableWindowKey': (0, 1),
          # Inactivity limits, stored as InTouch writes them; 0 disables (upper bound: 1 day in seconds).
          'InactivityWarning': (0, 86400), 'InactivityTimeout': (0, 86400)}


def detect_encoding(data: bytes) -> str:
    """Detect the exact text encoding, preserving UTF-16-LE vs UTF-16-BE vs UTF-8-SIG vs CP1252."""
    return decode_text_with_encoding(data[:3], errors='ignore')[1]


def decode_text(data: bytes, errors: str = 'strict') -> str:
    return decode_text_with_encoding(data, errors=errors)[0]


encode_text = encode_text_with_encoding


def _join_continuations(text: str) -> str:
    """Join DBDump trailing-backslash line continuations outside quoted CSV fields."""
    out: list[str] = []
    in_quotes = False
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == '"':
            if in_quotes and i + 1 < length and text[i + 1] == '"':
                out.append('""')
                i += 2
                continue
            in_quotes = not in_quotes
            out.append(ch)
            i += 1
        elif not in_quotes and ch == '\\':
            if i + 2 < length and text[i + 1] == '\r' and text[i + 2] == '\n':
                i += 3
                continue
            if i + 1 < length and text[i + 1] == '\n':
                i += 2
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def parse_dump(path: Path) -> dict:
    if path.stat().st_size > 32_000_000:
        raise ValueError('Tag export exceeds the 32 MB limit')
    text = decode_text(path.read_bytes())
    # DBDump may wrap long records with a documented trailing backslash outside quoted fields.
    text = _join_continuations(text)
    sections = {}
    section = None
    seen = set()
    current_headers: list[str] = []
    for row in csv.reader(io.StringIO(text), strict=True):
        if not row or not row[0].strip() or row[0].lstrip().startswith(';'):
            continue
        first = row[0].strip()
        if first.startswith(':'):
            name = first[1:]
            if '=' in name:
                if not CSV_DIRECTIVE_PATTERN.fullmatch(name):
                    raise ValueError(f'Invalid DBDump directive: {first}')
                continue
            headers = ['Name'] + [x.strip() for x in row[1:]]
            while headers and not headers[-1]:
                headers.pop()
            if name in SECTIONS or (CSV_SECTION_PATTERN.fullmatch(name) and len(headers) >= 2):
                if len(set(h.casefold() for h in headers)) != len(headers):
                    raise ValueError('Duplicate tag attribute headers')
                section = name
                current_headers = headers
                if name not in sections:
                    sections[name] = {'fields': list(headers), 'records': []}
                else:
                    existing_cf = {h.casefold() for h in sections[name]['fields']}
                    for h in headers:
                        if h.casefold() not in existing_cf:
                            sections[name]['fields'].append(h)
                            existing_cf.add(h.casefold())
            else:
                raise ValueError(f'Unknown DBDump section: {first}')
            continue
        if section:
            if any(row[len(current_headers):]):
                raise ValueError('CSV row has data beyond the declared fields')
            record = dict(zip(current_headers, row + [''] * max(0, len(current_headers) - len(row))))
            namespace = section if section in ('IOAccess', 'AlarmGroup') else 'tags'
            key = (namespace, record['Name'].casefold())
            if key in seen:
                raise ValueError(f"Ambiguous name in tag export: {record['Name']!r}")
            seen.add(key)
            sections[section]['records'].append(record)
    if not sections:
        raise ValueError('No recognized InTouch sections in export')
    return sections


def _field_matches(field: str, expected: str | None, actual: str | None) -> bool:
    if expected is None or actual is None:
        return False
    if actual == expected:
        return True
    if field.casefold() in NUMERIC_FIELDS:
        try:
            a, b = Decimal(expected.strip()), Decimal(actual.strip())
        except InvalidOperation:
            return False
        return a.is_finite() and b.is_finite() and a == b
    return False


def verify_load(review: list[dict], data: dict) -> list[dict]:
    """Compare expected loaded tag fields against a fresh DBDump export."""
    differences = []
    for expected in review:
        record = next(
            (r for r in data.get(expected['section'], {}).get('records', [])
             if r['Name'].casefold() == expected['name'].casefold()),
            None,
        )
        for key, value in expected['after'].items():
            actual = record.get(key) if record else None
            if not _field_matches(key, value, actual):
                differences.append({'name': expected['name'], 'field': key, 'expected': value, 'actual': actual})
    return differences


def verify_dictionary(before: dict, review: list[dict], after: dict) -> list[dict]:
    """Compare complete native exports, allowing only reviewed changes and defaults on new rows."""
    def records(data):
        return {(section, row['Name'].casefold()): row
                for section, table in data.items() for row in table['records']}

    original, current = records(before), records(after)
    edits = {(r['section'], r['name'].casefold()): r for r in review}
    differences = verify_load(review, after)
    for key, row in original.items():
        actual = current.get(key)
        if actual is None:
            differences.append({'section': key[0], 'name': row['Name'], 'problem': 'missing record'})
            continue
        changed = edits.get(key, {}).get('after', {})
        for field in sorted(row.keys() | actual.keys()):
            if field not in changed and (field not in row or not _field_matches(field, row[field], actual.get(field))):
                differences.append({'section': key[0], 'name': row['Name'], 'field': field,
                                    'expected': row.get(field), 'actual': actual.get(field)})
        if len(differences) >= 100:
            return differences[:100]
    for key in current.keys() - original.keys():
        if edits.get(key, {}).get('action') != 'create':
            differences.append({'section': key[0], 'name': current[key]['Name'], 'problem': 'unexpected record'})
            if len(differences) >= 100:
                break
    return differences[:100]


def make_patch(sections: dict, changes: list[dict], mode='UPDATE', encoding: str = 'cp1252') -> tuple[bytes, list[dict]]:
    if not 1 <= len(changes) <= 500:
        raise ValueError('Supply between 1 and 500 changes')
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\r\n')
    writer.writerow([f':MODE={mode}'])
    review = []
    seen = set()
    for change in changes:
        if set(change) != {'section', 'name', 'fields'}:
            raise ValueError('Each change requires section, name and fields')
        section, name, values = change['section'], change['name'], change['fields']
        if section not in sections or not isinstance(name, str) or not CSV_NAME_PATTERN.fullmatch(name):
            raise ValueError('Invalid section or tag/access/group name')
        if (section.casefold(), name.casefold()) in seen:
            raise ValueError('Duplicate change for the same record')
        seen.add((section.casefold(), name.casefold()))
        if not isinstance(values, dict) or not values:
            raise ValueError('At least one attribute is required')
        fields = {x.casefold(): x for x in sections[section]['fields'] if x != 'Name'}
        canonical = {}
        for key, value in values.items():
            if key.casefold() not in fields:
                raise ValueError(f'Unknown {section} attribute: {key}. Read the exported schema first.')
            if not isinstance(value, str) or not value or any(c in value for c in '\r\n\x00'):
                raise ValueError('Attribute values must be non-empty single-line strings; blank UPDATE values do not clear a field')
            if fields[key.casefold()] in canonical:
                raise ValueError('Duplicate attribute spelling')
            canonical[fields[key.casefold()]] = value
        existing = next((r for r in sections[section]['records'] if r['Name'].casefold() == name.casefold()), None)
        for other, content in sections.items():
            if other != section and section not in ('IOAccess', 'AlarmGroup') and other not in ('IOAccess', 'AlarmGroup'):
                if any(r['Name'].casefold() == name.casefold() for r in content['records']):
                    raise ValueError('Changing an existing tag type is not supported by this tool')
        writer.writerow([':' + section] + list(canonical))
        writer.writerow([name] + list(canonical.values()))
        review.append({'section': section, 'name': name, 'action': 'update' if existing else 'create',
                       'before': {k: existing.get(k) for k in canonical} if existing else None, 'after': canonical})
    return encode_text(stream.getvalue(), encoding), review


# Tasks whose report folder reflects the working copy: a plain export (WindowMaker or offline),
# or the verified report exported right after an object edit.
REPORTS = {('window_report', 'exported'), ('window_report', 'verified'), ('object_changes', 'verified')}

SCRIPT_SLOTS = {'condition': ('on_true', 'while_true', 'on_false', 'while_false'),
                'application': ('on_startup', 'while_running', 'on_shutdown'),
                'quickfunction': ('script',), 'data_change': ('script',)}
SCRIPT_KEY = {'condition': 'condition', 'quickfunction': 'name', 'data_change': 'tag'}
OFFLINE_SCRIPT_ACTIONS = scriptfiles.OFFLINE_SCRIPT_ACTIONS


def script_snapshot(project: Path) -> dict:
    data = binscripts.read_all(project)
    if data['errors']:
        raise ValueError(f'Unreadable script files: {data["errors"]}')
    return {k: v for k, v in data.items() if k != 'errors'}


def script_entry(snapshot: dict, kind: str, name: str | None) -> dict:
    if kind == 'application':
        if not snapshot['application']:
            raise ValueError('The project has no application script file')
        return snapshot['application']
    if not isinstance(name, str) or not name:
        raise ValueError(f'{kind} name must be a non-empty string')
    key = SCRIPT_KEY[kind]
    matches = [e for e in snapshot[kind] if e[key] == name]
    if not matches:
        matches = [e for e in snapshot[kind] if (e[key] or '').casefold() == name.casefold()]
    if len(matches) != 1:
        close = [e[key] for e in snapshot[kind]
                 if name.casefold() in (e[key] or '').casefold()][:10]
        raise ValueError(f'{kind} {name!r} must match exactly one existing script. Similar: {close}')
    return matches[0]


def plan_script_edits(snapshot: dict, edits: list[dict]) -> tuple[list[dict], list[dict], dict]:
    """Validate edits of existing scripts; return driver edits, review and the expected snapshot."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= 20:
        raise ValueError('Supply between 1 and 20 script edits')
    expected = json.loads(json.dumps(snapshot))
    driver, review, seen = [], [], set()
    for number, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ValueError('Each edit must be an object')
        kind = edit.get('kind')
        if kind not in SCRIPT_SLOTS:
            raise ValueError(f'kind must be one of {list(SCRIPT_SLOTS)} (key and window scripts are not editable yet)')
        allowed = {'kind', 'slot', 'script'} | ({'name'} if kind != 'application' else set())
        if set(edit) - allowed or 'script' not in edit:
            raise ValueError(f'Edit fields for {kind}: {sorted(allowed)}')
        slot = edit.get('slot', 'script' if len(SCRIPT_SLOTS[kind]) == 1 else None)
        if slot not in SCRIPT_SLOTS[kind]:
            raise ValueError(f'slot for {kind} must be one of {SCRIPT_SLOTS[kind]}')
        script = crlf(check_text(edit['script'], 'script', 32000, multiline=True, required=False))
        name = edit.get('name')
        before = script_entry(snapshot, kind, name)
        canonical_name = None if kind == 'application' else before[SCRIPT_KEY[kind]]
        identity = (kind, canonical_name.casefold() if canonical_name else None, slot)
        if identity in seen:
            raise ValueError(f'Duplicate edit for {identity}')
        seen.add(identity)
        script_entry(expected, kind, canonical_name)[slot] = script
        driver.append({'id': number, 'kind': kind, 'key': canonical_name, 'slot': slot, 'script': script})
        review.append({'kind': kind, 'name': canonical_name, 'slot': slot, 'file': before.get('file'),
                       'before': before[slot], 'after': script})
    return driver, review, expected


def normalized(snapshot: dict) -> dict:
    """WindowMaker stores what the editor holds; compare ignoring trailing blanks only."""
    def clean(value):
        if isinstance(value, str):
            return '\r\n'.join(line.rstrip() for line in value.replace('\r\n', '\n').split('\n')).rstrip()
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value
    return clean(snapshot)


def comparable_scripts(snapshot: dict) -> dict:
    """Normalize a script snapshot for semantic comparison, ignoring binary filenames and file order."""
    norm = normalized(snapshot)
    result = {}
    for kind, value in norm.items():
        if isinstance(value, dict):
            result[kind] = {k: v for k, v in value.items() if k != 'file'}
        elif isinstance(value, list):
            stripped = [{k: v for k, v in item.items() if k != 'file'} for item in value]
            stripped.sort(key=lambda item: json.dumps(item, sort_keys=True))
            result[kind] = stripped
        else:
            result[kind] = value
    return result


# Operations that keep a full copy of the working copy in tasks/<id>/backup before running.
BACKUP_OPERATIONS = ('load_tags', 'window_changes', 'script_changes', 'object_changes', 'resolution_changes',
                     'configuration_changes')
# Operations that run WindowMaker itself (and so write into its current application).
WINDOWMAKER_OPERATIONS = ('window_report', 'window_changes', 'script_changes', 'object_changes')
# Operations driven by the UI driver (uidriver.py) rather than a WindowMaker command file.
DRIVER_OPERATIONS = ('script_changes', 'object_changes')
# Task outcomes that left the working copy changed (and can therefore be undone with restore_backup).
APPLIED = ('verified', 'verification_mismatch', 'failed')
FINAL_STATES = frozenset((*APPLIED, 'exported', 'partial', 'test_process_completed', 'launch_failed',
                          'rolled_back', 'restored', 'unknown_after_server_restart'))
# Files that change without being part of the application (locks, logs, our own INI backups).
NOISE = ('appedit.lok', '*.log', '*.tmp', '*.mcp-tmp', 'intouch.ini.backup-*')
SCRIPT_FILES = ('*.csc', '*.dch', '*.nmd', '*.ksc', '*.oes', 'applogic.lgc')
# Rewritten by WindowMaker whenever it opens or saves the application (backups, caches, counters).
BOOKKEEPING_FILES = (
    '*.nbk', '*.wbk', '*.xbk', '*.cbk', '*.kbk', '*.dbk', '*.lbk',
    '*.wvw', 'win*.bmp', 'win*.hed',
    'app.ver', 'vers_res.inf', 'windowcache.inf',
    'itocx.cfg', 'itguid.cfg', 'orgheir.xml',
)
TAG_FILES = ('tagname*', 'db.ini', 'retentiv.*')
BOOKKEEPING_KEYS = ('ApplicationVersionNo', 'NmdLastEdited')
SCRIPT_IDENTITY = {'condition': 'condition', 'quickfunction': 'name', 'data_change': 'tag',
                   'key': 'key_code', 'activex_event': ('control', 'event_index'), 'window': 'window'}


def created(path: Path) -> float:
    info = path.stat()
    return getattr(info, 'st_birthtime', info.st_ctime)


def timestamp(seconds: float) -> str:
    return datetime.datetime.fromtimestamp(seconds).isoformat(timespec='seconds')


def megabytes(size: int) -> float:
    return round(size / 1_048_576, 1)


def file_hashes(root: Path) -> dict[str, tuple[str, str]]:
    """casefolded relative path -> (relative path, sha256) for every application file."""
    result = {}
    for path in root.rglob('*'):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if any(fnmatch.fnmatch(path.name.lower(), pattern) for pattern in NOISE):
            continue
        result[relative.casefold()] = (relative, hashlib.sha256(path.read_bytes()).hexdigest())
    return result


def _intouch_settings(data: bytes) -> dict[str, str]:
    """Parse a view of INTOUCH.INI without rewriting vendor description fragments."""
    lines = decode_text(data).splitlines(keepends=True)
    # The 2017 demo contains unindented prose between numbered AppDesc entries.
    # Ignore it only inside that block. Keep malformed settings elsewhere fatal.
    active = False
    fragment_start = None
    for index, line in enumerate(lines):
        text = line.strip()
        if text.startswith('['):
            active = text.casefold() == '[intouch]'
        if active and re.match(r'AppDesc\d+\s*=', text, re.I):
            if fragment_start is not None:
                for i in range(fragment_start, index):
                    lines[i] = '\n'
            fragment_start = index + 1
        elif (not active or any(c in text for c in '[]=:\0') or not text
              or text.startswith((';', '#')) or len(text.split()) < 2):
            fragment_start = None
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read_string(''.join(lines))
    section = next((s for s in parser.sections() if s.casefold() == 'intouch'), None)
    return dict(parser[section]) if section is not None else {}


def _task_order_key(task: dict, folder: Path) -> tuple:
    seq = task.get('sequence')
    if isinstance(seq, int):
        return (1, seq, task.get('task_id', folder.name))
    return (0, created(folder), task.get('task_id', folder.name))


def ini_section(project: Path) -> dict[str, str]:
    path = project / 'INTOUCH.INI'
    if not path.is_file():
        return {}
    return _intouch_settings(path.read_bytes())


def diff_scripts(before: dict, after: dict) -> list[dict]:
    """Per-script differences between two binscripts.read_all() results (source text only)."""
    changes = []
    for kind in [*binscripts.KINDS, 'window', 'application']:
        if kind == 'application':
            old, new = {'application': before.get(kind)}, {'application': after.get(kind)}
            old = {k: v for k, v in old.items() if v}
            new = {k: v for k, v in new.items() if v}
        else:
            key = SCRIPT_IDENTITY[kind]
            def identity(entry):
                return str(tuple(entry.get(k) for k in key)) if isinstance(key, tuple) else str(entry.get(key))
            old = {identity(e): e for e in before.get(kind) or []}
            new = {identity(e): e for e in after.get(kind) or []}
        for name in sorted(set(old) | set(new), key=str.casefold):
            a, b = old.get(name), new.get(name)
            if a is None or b is None:
                changes.append({'kind': kind, 'name': name, 'change': 'added' if a is None else 'removed'})
                continue
            fields = {k: {'before': a.get(k), 'after': b.get(k)} for k in sorted(set(a) | set(b))
                      if k != 'file' and normalized(a.get(k)) != normalized(b.get(k))}
            if fields:
                changes.append({'kind': kind, 'name': name, 'change': 'modified', 'fields': fields})
    return changes


class Engineering:
    def __init__(self, workspace: Workspace):
        self.ws = workspace
        self.processes = {}
        # Immutable per-task owner records allow warm lookups without reading unrelated task logs.
        self._owners: dict[str, dict] = {}

    def idle(self, *, native: bool = True):
        if any(p.poll() is None for p in self.processes.values()):
            raise ValueError('Save and close InTouch and wait for the active native job before engineering operations')
        if native and running_intouch():
            raise ValueError('Save and close InTouch and wait for the active native job before engineering operations')

    def copy_project(self, source_project: str) -> dict:
        with self.ws.exclusive():
            self.idle(native=False)
            source = self.ws.project(source_project)
            if (source / 'appedit.lok').exists():
                raise ValueError('Source has an edit lock; close WindowMaker normally')
            if has_links(source):
                raise ValueError('Project contains filesystem links')
            identity = new_id()
            folder = self.ws.folder('copies', identity)
            target = folder / 'app'
            folder.mkdir(parents=True)
            write_json(folder / 'pending.json', {'copy_id': identity, 'source_project': str(source)})
            verified_copytree(source, target)
            record = {'copy_id': identity, 'source_project': str(source), 'project_path': str(target),
                      'created': timestamp(created(folder))}
            ini = {k.casefold(): v.strip() for k, v in ini_section(source).items()}
            repository = ini.get('repositoryname', '')
            ide_managed_raw = ini.get('idemanagedapp', '')
            ide_managed = ide_managed_raw.casefold() not in ('', '0', 'false', 'no')
            if repository:
                record['repository'] = repository
            if ide_managed:
                record['ide_managed'] = ide_managed_raw
            if repository and ide_managed:
                record['repository_warning'] = (
                    f'{REPOSITORY_WARNING} This application is also marked IDE-managed '
                    '(IDEManagedApp in INTOUCH.INI).'
                )
            elif repository:
                record['repository_warning'] = REPOSITORY_WARNING
            elif ide_managed:
                record['repository_warning'] = (
                    'This application is marked as IDE-managed (IDEManagedApp in INTOUCH.INI) by an ArchestrA '
                    'Galaxy. Native operations are blocked. Manage '
                    'and export it through the ArchestrA IDE (.aaPKG).'
                )
            if repository or ide_managed:
                record['native_blocked'] = True
            write_json(folder / 'copy.json', record)
            (folder / 'pending.json').unlink()
            return record

    def _copy_path(self, identity: str) -> Path:
        """Check ownership even when an interrupted switch has temporarily removed app."""
        folder = self.ws.folder('copies', identity)
        record = self.ws.checked_path(folder / 'copy.json')
        if not record.is_file():
            raise ValueError('Unknown working copy')
        target = self.ws.checked_path(folder / 'app')
        info = read_json(record)
        if info.get('copy_id') != identity or Path(info.get('project_path', '')) != target:
            raise ValueError('Working copy identity or location does not match copy.json')
        return target

    def copy(self, identity):
        target = self._copy_path(identity)
        if not target.is_dir():
            raise ValueError('Working copy is missing. Check pending tasks with get_engineering_status.')
        if has_links(target):
            raise ValueError('Working copy contains filesystem links')
        return target

    # ------------------------------------------------------------------ shared task plumbing

    @staticmethod
    def _patch_digest(info: dict) -> str:
        payload = {k: v for k, v in info.items() if k not in ('integrity_sha256', 'applied_by')}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def _save_patch(self, folder: Path, info: dict, before: str) -> None:
        record = {**info, 'before_sha256': before}
        record['integrity_sha256'] = self._patch_digest(record)
        write_json(folder / 'patch.json', record)

    @staticmethod
    def _check_before(target: Path, info: dict) -> None:
        if tree_digest(target) != info['before_sha256']:
            raise ValueError('Working copy changed since preparation; prepare again')

    def _load_patch(self, patch_id: str, copy_id: str, kind: str) -> tuple[Path, dict]:
        patch = self.ws.folder('patches', patch_id)
        record = self.ws.checked_path(patch / 'patch.json')
        if not record.is_file():
            raise ValueError(f'Unknown {kind} patch')
        info = read_json(record)
        if info['copy_id'] != copy_id or info.get('kind', 'tags') != kind:
            raise ValueError(f'Patch belongs to another working copy or is not a {kind} patch')
        if kind != 'tags' and info.get('applied_by'):
            raise ValueError(f'This {kind} patch was already applied; prepare a new one')
        if (info.get('patch_id') != patch_id or not info.get('before_sha256')
                or info.get('integrity_sha256') != self._patch_digest(info)):
            raise ValueError(f'{kind.title()} patch changed after preparation or predates integrity checks; prepare again')
        return patch, info

    def _dbdump(self, target: Path, folder: Path) -> tuple[Path, str]:
        if self.ws.wm_exe is None:
            raise ValueError('Configured WindowMaker executable not found')
        return self.ws.wm_exe.with_name('dbdump.exe'), f'{legacy_path(target)},{legacy_path(folder)}\\tags.csv,1,1,0'

    def _dbload(self, target: Path, folder: Path) -> tuple[Path, str]:
        if self.ws.wm_exe is None:
            raise ValueError('Configured WindowMaker executable not found')
        return self.ws.wm_exe.with_name('dbload.exe'), f'{legacy_path(target)},{legacy_path(folder)}\\changes.csv,0'

    def _start_checked_load(self, folder: Path, job: dict) -> dict:
        """An offline CSV omits system tags and some attributes. Obtain a native baseline first."""
        target = self.copy(job['copy_id'])
        try:
            plan = self._native_plan(job)
            baseline = self.ws.checked_path(folder / 'baseline' / 'tags.csv')
            job['baseline_sha256'] = hashlib.sha256(baseline.read_bytes()).hexdigest()
            data = parse_dump(baseline)
            _, review = make_patch(data, plan['changes'], encoding=detect_encoding(baseline.read_bytes()))
            for actual, planned in zip(review, plan['review'], strict=True):
                if (actual['action'] != planned['action']
                        or any(not _field_matches(field, value, actual['before'].get(field))
                               for field, value in (planned['before'] or {}).items())):
                    raise ValueError('Native dictionary differs from the reviewed fields')
            if hashlib.sha256(baseline.read_bytes()).hexdigest() != job['baseline_sha256']:
                raise ValueError('Native baseline changed during validation')
            export = self.ws.checked_path(self.ws.folder('tasks', plan['export_task_id']) / 'tags.csv')
            if hashlib.sha256(export.read_bytes()).hexdigest() != plan['tags_sha256']:
                raise ValueError('Reviewed export changed')
            reviewed = parse_dump(export)
            for section, table in reviewed.items():
                present = {row['Name'].casefold() for row in data.get(section, {}).get('records', ())}
                if any(row['Name'].casefold() not in present for row in table['records']):
                    raise ValueError('Native baseline is missing records from the reviewed export')
            payload, _ = make_patch(reviewed, plan['changes'], encoding=detect_encoding(export.read_bytes()))
            if self.ws.checked_path(folder / 'changes.csv').read_bytes() != payload:
                raise ValueError('DBLoad payload changed')
            self._check_before(target, plan)
            check_native_project(target)
            require_native_ready()
            require_pinned_application(target)
            # A restart from this point must never launch a second UPDATE.
            job.pop('reading_baseline')
            write_json(folder / 'task.json', job)
            process = launch(*self._dbload(target, folder), target, job['allow_elevation'])
        except (ValueError, OSError, csv.Error, RuntimeError, KeyError) as exc:
            job.pop('reading_baseline', None)
            job.update(status='rolled_back', failed_copy=self._roll_back(folder, target),
                       error=f'Could not validate the native tag baseline or start UPDATE: {exc}')
        else:
            self.processes[job['task_id']] = process
            job.update(pid=process.pid)
        write_json(folder / 'task.json', job)
        return job

    def _verify_loaded_dictionary(self, folder: Path, job: dict, data: dict) -> list[dict]:
        plan = self._native_plan(job)
        if plan.get('native_export'):
            path = self.ws.folder('tasks', plan['export_task_id']) / 'tags.csv'
            digest = plan['tags_sha256']
        else:
            path = folder / 'baseline' / 'tags.csv'
            digest = job.get('baseline_sha256')
        self.ws.checked_path(path)
        if not digest or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Missing or altered baseline for tag verification')
        before = parse_dump(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Baseline changed during tag verification')
        return verify_dictionary(before, plan['review'], data)

    def _windowmaker(self, target: Path, folder: Path) -> tuple[Path, str]:
        if self.ws.wm_exe is None:
            raise ValueError('Configured WindowMaker executable not found')
        return self.ws.wm_exe, f'{legacy_path(target)} COMMANDFILE="{folder / "commands.txt"}"'

    @staticmethod
    def _switch_app(target: Path, candidate: Path, previous: Path, expected: str) -> None:
        """Publish a complete directory, retaining the previous one for undo or recovery."""
        if previous.exists() or (target / 'appedit.lok').exists():
            raise ValueError('Cannot switch a locked application or overwrite an existing backup')
        target.rename(previous)
        try:
            if tree_digest(previous) != expected:
                raise ValueError('Working copy changed during publication')
            candidate.rename(target)
        except Exception:
            if not target.exists():
                previous.rename(target)
            raise

    def _publish_checked(self, target: Path, candidate: Path, previous: Path,
                         old_digest: str, new_digest: str) -> None:
        """Keep both trees and revert the switch if the published bytes changed."""
        self._switch_app(target, candidate, previous, old_digest)
        try:
            if tree_digest(target) != new_digest:
                raise ValueError('Published application differs from the verified result')
        except Exception:
            if tree_digest(previous) != old_digest or candidate.exists():
                raise ValueError('Ambiguous publication. Preserve both directories for recovery.')
            target.rename(candidate)
            previous.rename(target)
            raise

    @staticmethod
    def _roll_back(folder: Path, target: Path) -> str:
        """All or nothing: keep the failed result for inspection and put the backup back."""
        failed = folder / 'failed_app'
        counter = 1
        while failed.exists():
            failed = folder / f'failed_app-{counter}'
            counter += 1
        record = folder / 'task.json'
        job = read_json(record)
        if not job.get('backup_sha256'):
            raise ValueError('No verified backup digest. Preserve both copies for manual recovery.')
        if job.get('task_id') and (folder.name != job['task_id'] or target.parent.name != job.get('copy_id')
                                   or read_json(folder / 'owner.json') != Engineering._owner(job)):
            raise ValueError('Rollback target or task identity changed')
        restore_id = new_id()
        restored = folder / f'restoring-{restore_id}'
        before = tree_digest(target)
        verified_copytree(folder / 'backup', restored, job['backup_sha256'])
        write_json(record, {**job, 'status': 'rolling_back', 'restore_id': restore_id,
                            'failed_name': failed.name, 'replaced_sha256': before})
        Engineering._switch_app(target, restored, failed, before)
        if tree_digest(target) != job['backup_sha256']:
            raise ValueError('Restored bytes failed verification. Preserve the rollback journal.')
        return str(failed)

    def _resume_rollback(self, folder: Path, job: dict) -> dict:
        """A native failure was confirmed and its verified backup was staged before the crash."""
        self.ws.require_native()
        self.idle(native=True)
        if (not ID_PATTERN.fullmatch(job.get('restore_id', ''))
                or not re.fullmatch(r'failed_app(?:-[0-9]+)?', job.get('failed_name', ''))):
            raise ValueError('Invalid rollback identity')
        target = self._copy_path(job['copy_id'])
        failed = self.ws.checked_path(folder / job['failed_name'])
        candidate = self.ws.checked_path(folder / f"restoring-{job['restore_id']}")
        if not failed.exists():
            if tree_digest(candidate) != job['backup_sha256']:
                raise ValueError('Staged rollback failed integrity check')
            self._switch_app(target, candidate, failed, job['replaced_sha256'])
        elif not target.exists():
            if tree_digest(candidate) != job['backup_sha256'] or tree_digest(failed) != job['replaced_sha256']:
                raise ValueError('Interrupted rollback failed integrity check')
            candidate.rename(target)
        if (candidate.exists() or tree_digest(target) != job['backup_sha256']
                or tree_digest(failed) != job['replaced_sha256']):
            raise ValueError('Ambiguous rollback. Preserve both directories.')
        job.update(status='rolled_back', failed_copy=str(failed), recovered_after_restart=True)
        write_json(folder / 'task.json', job)
        return job

    @staticmethod
    def _driver_output(folder: Path, job: dict) -> dict | None:
        result_file = folder / 'driver_result.json'
        driver = read_json(result_file) if result_file.is_file() else None
        job['driver'] = driver
        log = folder / 'driver.log'
        if log.is_file():
            job['log_tail'] = log.read_text(encoding='utf-8', errors='replace')[-6000:]
        return driver

    @staticmethod
    def _owner(job: dict) -> dict:
        owner = {k: job.get(k) for k in ('task_id', 'copy_id', 'operation', 'sequence', 'backup_sha256',
                                          'patch_id', 'tested_sha256', 'execution_mode')}
        owner['integrity_sha256'] = Engineering._patch_digest(owner)
        return owner

    def _register_task(self, folder: Path, job: dict) -> None:
        """Write the independent binding before any modification, including a native pin."""
        owner = self._owner(job)
        job['binding_version'] = 1
        write_json(folder / 'owner.json', owner)
        self._owners[folder.name] = owner

    @staticmethod
    def _task_paths(folder: Path) -> tuple[Path, Path]:
        # Callers validate the tasks root once. Only fixed child names and hex IDs follow it.
        record, binding = folder / 'task.json', folder / 'owner.json'
        if (not ID_PATTERN.fullmatch(folder.name) or is_link(folder)
                or is_link(record) or is_link(binding)):
            raise ValueError(f'Unsafe task path or filesystem link: {folder}')
        return record, binding

    def _read_task(self, folder: Path) -> dict:
        record, binding = self._task_paths(folder)
        return self._decode_task(record, binding if binding.is_file() else None)

    def _decode_task(self, record: Path, binding: Path | None) -> dict:
        job = read_json(record)
        if (not isinstance(job, dict) or job.get('task_id') != record.parent.name
                or not isinstance(job.get('copy_id'), str) or not ID_PATTERN.fullmatch(job['copy_id'])
                or not isinstance(job.get('operation'), str) or not isinstance(job.get('status'), str)):
            raise ValueError('Invalid task identity or status')
        if binding is not None or job.get('binding_version') is not None:
            if binding is None or read_json(binding) != self._owner(job):
                raise ValueError('Task identity or backup binding changed. Preserve the task for recovery.')
        elif job.get('backup_sha256') and job['status'] in ('staging', 'publishing', 'restoring', 'rolling_back',
                                                           'running', 'verifying'):
            raise ValueError('Unbound legacy recovery. Preserve both directories for manual recovery.')
        return job

    def _next_sequence(self) -> int:
        """Monotonic per-workspace task sequence number for reliable restore ordering."""
        root = self.ws.checked_path(self.ws.root / 'tasks')
        seq_file = self.ws.checked_path(root / '.sequence')
        try:
            saved = int(seq_file.read_text(encoding='ascii').strip())
        except (FileNotFoundError, ValueError):
            saved = 0
        # _require_settled discovers new task owners under the same workspace lock.
        max_seq = max(saved, max((o['sequence'] for o in self._owners.values()
                                  if isinstance(o.get('sequence'), int)), default=0))
        seq = max_seq + 1
        atomic_write_bytes(seq_file, str(seq).encode('ascii'))
        return seq

    def _load_owner(self, folder: Path) -> dict:
        record, binding = self._task_paths(folder)
        if not binding.is_file():
            return self._owner(self._decode_task(record, None))
        owner = read_json(binding)
        if (not isinstance(owner, dict) or owner.get('task_id') != folder.name
                or not isinstance(owner.get('copy_id'), str)
                or not ID_PATTERN.fullmatch(owner['copy_id'])
                or owner.get('integrity_sha256') != self._patch_digest(owner)):
            raise ValueError('Invalid task owner')
        return owner

    def _index_owners(self, folders: list[Path]) -> None:
        """Overlap cold metadata reads, never writes. Retry any unreadable record in the strict scan."""
        def read(folder: Path):
            try:
                return self._load_owner(folder)
            except (ValueError, OSError):
                return None

        with self.ws.mutex:
            missing = [f for f in folders if f.name not in self._owners]
            if len(missing) < 32:
                return
            with ThreadPoolExecutor(max_workers=6) as pool:
                for start in range(0, len(missing), 128):
                    batch = missing[start:start + 128]
                    for folder, owner in zip(batch, pool.map(read, batch)):
                        if owner is not None:
                            self._owners[folder.name] = owner

    def _tasks(self, copy_id: str | None = None, *, errors: list | None = None,
               native_only: bool = False) -> list[dict]:
        """Scan directory names, read only the selected copy's records. Never skip an unknown owner."""
        root = self.ws.checked_path(self.ws.root / 'tasks')
        found = []
        folders = [f for f in root.iterdir() if ID_PATTERN.fullmatch(f.name)] if root.is_dir() else []
        self._index_owners(folders)
        for folder in folders:
            owner = self._owners.get(folder.name)
            try:
                if owner is None:
                    owner = self._load_owner(folder)
                    with self.ws.mutex:
                        self._owners[folder.name] = owner
                if (copy_id is not None and owner['copy_id'] != copy_id
                        or native_only and owner.get('execution_mode') == 'offline'):
                    continue
                task = self._read_task(folder)
                if owner != self._owner(task):
                    raise ValueError('Task identity changed')
                found.append({**task, 'folder': folder, 'created_at': created(folder)})
            except (ValueError, OSError) as exc:
                if errors is None:
                    raise ValueError(f'Cannot verify task {folder.name}. Preserve it for recovery: {exc}') from exc
                errors.append({'task_id': folder.name, 'copy_id': (owner or {}).get('copy_id'), 'error': str(exc)})
        return sorted(found, key=lambda t: _task_order_key(t, t['folder']))

    # ------------------------------------------------------------------ unified offline engine

    @staticmethod
    def _allowed_edits(info: dict, result: dict, ctx: dict) -> set[str]:
        """Limit the files the offline operation may change, even if domain verification succeeds."""
        names = set()
        if info['kind'] == 'configuration':
            names.add('INTOUCH.INI')
        elif info['kind'] == 'windows':
            if info.get('mapping_updates'):
                names.add(winobjects.MAPPING_TABLE_FILE)
            names.update(ctx['window_hashes'])
        elif info['kind'] == 'resolution':
            names.add('vers_res.inf')
            names.update(item['file'] for item in info['review'])
        elif info['kind'] == 'objects':
            names.update(group['file'] for group in info['offline_windows'])
            if info.get('mapping_changed'):
                names.add(winobjects.MAPPING_TABLE_FILE)
        elif info['kind'] == 'scripts':
            names.update(info['expected_files'])
            names.update(info.get('expected_window_files', {}))
            names.update(info['before_files'].keys() - info['expected_files'].keys())
            for item in result['applied']:
                if item['action'] == 'delete':
                    names.add(Path(item['file']).with_suffix(scriptfiles.BACKUP_EXTENSIONS[item['kind']]).name)
        for cache in result.get('removed_caches', ()):
            if re.fullmatch(r'windowcache\.inf|win[0-9]{5}\.(?:wvw|bmp|wbk|hed)', cache, re.I):
                names.add(cache)
        return {name.casefold() for name in names}

    @staticmethod
    def _final_mismatches(info: dict, ctx: dict, result: dict, after: dict[str, bytes]) -> list[str]:
        """Compare expectations with the very same file hashes used to authorize publication."""
        expected = {**info.get('expected_files', {}), **info.get('expected_window_files', {}),
                    **ctx.get('window_hashes', {})}
        if info['kind'] == 'objects':
            for item in info['expected'].values():
                expected[item['file']] = item['sha256_after']
        if info.get('mapping_expected_sha256'):
            expected[winobjects.MAPPING_TABLE_FILE] = info['mapping_expected_sha256']
        if info['kind'] == 'scripts':
            for name in info['before_files'].keys() - info['expected_files'].keys():
                expected[name] = None
        if info['kind'] == 'resolution':
            expected.setdefault('vers_res.inf', None)
        for name in result.get('removed_caches', ()):
            expected[name] = None
        actual = {k.casefold(): v.hex() for k, v in after.items()}
        if len(actual) != len(after):
            raise ValueError('Ambiguous case-insensitive project filenames')
        return [name for name, digest in expected.items() if actual.get(name.casefold()) != digest]

    def _run_offline_transaction(
        self,
        *,
        copy_id: str,
        target: Path,
        operation: str,
        label: str,
        patch: Path | None,
        info: dict,
        validate: Callable[[], dict],
        apply_and_verify: Callable[[Path, Path, dict], tuple[list[str], dict, dict]],
        extra_job: dict | None = None,
    ) -> dict:
        """Never edit app in place. Keep its original bytes as the backup at publication."""
        ctx = validate()
        before = {}
        if tree_digest(target, before) != info['before_sha256']:
            raise ValueError('Working copy changed since preparation; prepare again')
        ctx['before_hashes'] = {k.casefold(): v.hex() for k, v in before.items()}
        self._checked_windows(target)
        # No offline transaction is allowed to change tagname.x. Changed standalone
        # scripts are also checked by the script verifier before publication.
        self._load_tag_by_name(target)
        binscripts.check_standalone(target)
        identity = new_id()
        folder = self.ws.folder('tasks', identity)
        candidate = folder / 'candidate'
        job = {
            'task_id': identity, 'copy_id': copy_id, 'operation': operation,
            'execution_mode': 'offline', 'status': 'staging', 'allow_elevation': False,
            'sequence': self._next_sequence(), 'patch_id': info.get('patch_id'),
            'review': info['review'], 'backup_sha256': info['before_sha256'],
            **(extra_job or {}),
        }
        folder.mkdir(parents=True)
        job['created'] = timestamp(created(folder))
        self._register_task(folder, job)
        write_json(folder / 'task.json', job)
        try:
            stage_verified_tree(target, candidate, job['backup_sha256'])
            if patch is not None:
                info['applied_by'] = identity
                write_json(patch / 'patch.json', info)
            problems, success, mismatch = apply_and_verify(candidate, folder, ctx)
            if not problems:
                self._checked_windows(candidate)
                self.copy(copy_id)  # Recheck path identity and links immediately before publication.
                after = {}
                result_digest = tree_digest(candidate, after)
                allowed = self._allowed_edits(info, success, ctx)
                changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
                unexpected = [k for k in changed if k.casefold() not in allowed]
                mismatches = self._final_mismatches(info, ctx, success, after)
                if unexpected:
                    problems = ['Files outside the edit changed']
                    mismatch = {'problems': problems, 'unexpected_files': unexpected[:25]}
                elif mismatches:
                    problems = ['Final file contents differ from the planned edit']
                    mismatch = {'problems': problems, 'mismatched_files': mismatches[:25]}
            if problems:
                job.update(status='verification_mismatch', rolled_back=True, **mismatch,
                           error=f'{label} verification failed. The staged edits were not published.')
            else:
                job.update(status='publishing', result_sha256=result_digest, changed_files=changed, **success)
                write_json(folder / 'task.json', job)
                self._publish_checked(target, candidate, folder / 'backup', job['backup_sha256'], result_digest)
                job.update(status='verified', rolled_back=False)
        except Exception as exc:
            if not target.is_dir() or (folder / 'backup').exists():
                # Keep the publishing journal until recovery can resolve both directories.
                raise ValueError(f'Check interrupted publication with get_engineering_status({identity}): {exc}') from exc
            job.update(status='failed', rolled_back=True,
                       error=f'{label} failed ({exc}). The staged edits were not published.')
        if candidate.exists():
            job['failed_copy'] = str(candidate)
        write_json(folder / 'task.json', job)
        return job

    def _recover_publication(self, folder: Path, job: dict) -> dict:
        """Resolve a crash while staging or between the two directory renames."""
        target = self._copy_path(job['copy_id'])
        restoring = job['status'] == 'restoring'
        previous = self.ws.checked_path(folder / ('replaced_app' if restoring else 'backup'))
        if restoring and not ID_PATTERN.fullmatch(job.get('restore_id', '')):
            raise ValueError('Invalid restore transaction identity')
        candidate = self.ws.checked_path(folder / (f"restore-{job['restore_id']}" if restoring else 'candidate'))
        old_digest = job['replaced_sha256'] if restoring else job['backup_sha256']
        if restoring and tree_digest(folder / 'backup') != job['backup_sha256']:
            raise ValueError('Restore backup integrity check failed. Preserve all directories.')
        if previous.exists():
            if tree_digest(previous) != old_digest:
                raise ValueError('Previous application failed integrity check. Preserve both directories.')
            if not target.exists():
                previous.rename(target)
        if previous.exists():
            expected = job['backup_sha256'] if restoring else job['result_sha256']
            if candidate.exists() or tree_digest(target) != expected:
                raise ValueError('Ambiguous interrupted publication. Preserve both directories.')
            if restoring:
                job.update(status='restored', replaced_copy=str(previous), restored_at=timestamp(created(target)))
            else:
                job.update(status='verified', rolled_back=False)
        elif not target.is_dir():
            raise ValueError('Missing working copy. Preserve the task for manual recovery.')
        elif tree_digest(target) != old_digest:
            raise ValueError('Ambiguous interrupted operation: working copy failed integrity check. '
                             'Preserve all directories for recovery.')
        elif restoring:
            job.update(status=job.pop('previous_status'), restore_interrupted=True)
        else:
            job.update(status='failed', rolled_back=True, error='Interrupted before publication.')
            if candidate.exists():
                job['failed_copy'] = str(candidate)
        job['recovered_after_restart'] = True
        write_json(folder / 'task.json', job)
        return job

    def _require_settled(self, copy_id: str, *, undo: str | None = None) -> None:
        for task in self._tasks(copy_id):
            if (task['status'] == 'unknown_after_server_restart' and task['operation'] in BACKUP_OPERATIONS
                    and task['task_id'] != undo):
                raise ValueError(f"Unverified task. Use restore_backup({task['task_id']}) before editing.")
            if (task.get('native_incident') and task.get('backup_sha256') and not task.get('backup_reviewed')
                    and task['task_id'] != undo and task['status'] in ('rolled_back', 'restored')):
                raise ValueError('Pending native incident. Preserve the restored copy and backup for review.')
            if ((task.get('app_directory') and not task['app_directory'].get('restored'))
                    or task['status'] not in FINAL_STATES):
                raise ValueError(f"Pending task. Call get_engineering_status({task['task_id']}) before editing.")

    def _run_offline_task(
        self,
        *,
        copy_id: str,
        operation: str,
        label: str,
        run: Callable[[Path], dict],
        extra_job: dict | None = None,
    ) -> dict:
        """Unified wrapper for offline read/validate tasks (window_report, export_tags, test_tags)."""
        identity = new_id()
        folder = self.ws.folder('tasks', identity)
        sequence = self._next_sequence()
        folder.mkdir(parents=True)
        job = {
            'task_id': identity,
            'copy_id': copy_id,
            'operation': operation,
            'execution_mode': 'offline',
            'status': 'running',
            'allow_elevation': False,
            'sequence': sequence,
            'created': timestamp(created(folder)),
            **(extra_job or {}),
        }
        self._register_task(folder, job)
        write_json(folder / 'task.json', job)
        try:
            fields = run(folder)
        except Exception as exc:
            job.update(status='failed', error=f'{label} failed: {exc}')
            write_json(folder / 'task.json', job)
            return job
        job.update(fields)
        write_json(folder / 'task.json', job)
        return job

    # ------------------------------------------------------------------ offline & native helpers

    @staticmethod
    def _screen_uses_tagdb(screen) -> bool:
        """True when ``screen`` has window scripts or animation links compiled via ``tagname.x``."""
        if screen.on_show or screen.while_showing or screen.on_hide:
            return True
        return any(
            bool(
                obj.tag
                or obj.input is not None
                or obj.visible_when
                or obj.fill_when is not None
                or obj.line_when is not None
                or obj.text_color_when is not None
                or obj.disabled_when
                or obj.on_left_up
            )
            for obj in screen.objects
        )

    @staticmethod
    def _window_plan_digest(info: dict) -> str:
        payload = {
            'execution_mode': info.get('execution_mode'),
            'changes': info.get('changes'),
            'expected': info.get('expected'),
            'expected_index': info.get('expected_index'),
            'screen_sha256': info.get('screen_sha256'),
        }
        if 'tagname_x_sha256' in info:
            payload['tagname_x_sha256'] = info['tagname_x_sha256']
        for mkey in ('mapping_before_sha256', 'mapping_expected_sha256', 'mapping_updates'):
            if mkey in info:
                payload[mkey] = info[mkey]
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()

    @staticmethod
    def _checked_windows(target: Path, *, dependencies: winobjects.WindowDependencies | None = None) -> dict[str, int]:
        """Check every indexed file, including windows untouched by this plan."""
        entries, _, _ = winfiles.read_index_file(target, strict=True)
        if entries != [(e['number'], e['title']) for e in read_window_index(target)]:
            raise ValueError('Inconsistent decoding of ww_wdws.ndx')
        indexed = {winfiles.window_file_name(number) for number, _ in entries}
        for path in target.glob('win[0-9][0-9][0-9][0-9][0-9].win'):
            if path.name.casefold() not in indexed:
                raise ValueError(f'Window file not present in ww_wdws.ndx: {path.name}')
        expected = winbuilder.resolve_format(project_meta.detect_project_release(target)) if entries else None
        if dependencies is None:
            dependencies = winobjects.WindowDependencies.read(target, dict(entries))
        elif dependencies.titles != dict(entries):
            raise ValueError('Window index changed during preparation')
        counts = {}
        for number, title in entries:
            doc = winobjects.checked_window(winfiles.window_file_path(target, number), title)
            if doc.header_metadata()['format_version'] != expected:
                raise ValueError(f'Conflicting window format for {title!r}')
            dependencies.inspect(number, doc)
            counts[title] = len(doc.objects)
        return counts

    def _validate_window_patch_state(self, target: Path, patch: Path, info: dict) -> None:
        for name, digest in info.get('xml_sha256', {}).items():
            if hashlib.sha256((patch / name).read_bytes()).hexdigest() != digest:
                raise ValueError('Window patch changed after preparation')
        if self._window_plan_digest(info) != info.get('changes_sha256'):
            raise ValueError('Window patch changed after preparation')
        if window_titles(target) != info['existing']:
            raise ValueError('Working copy windows changed since preparation; prepare again')

    def _apply_offline_window_changes(self, copy_id: str, target: Path, patch: Path, info: dict) -> dict:
        """Apply offline window ops (create/replace graphic/linked/scripted screens, delete, rename,
        duplicate, update_properties) 100% offline with backup, verification & byte-for-byte auto-rollback."""
        def _validate() -> dict:
            self._validate_window_patch_state(target, patch, info)
            self._check_tagname_x_drift(target, info)
            screens: dict = {}
            for ch in info['changes']:
                if ch.get('action') in ('create', 'replace'):
                    sid = ch['screen_id']
                    if sid not in screens:
                        sc = self.ws.load(sid)
                        if self._patch_digest(sc.model_dump(mode='json')) != info.get('screen_sha256', {}).get(sid):
                            raise ValueError('Window patch changed after preparation: screen specification')
                        expected_xml_sha = info.get('xml_sha256', {}).get(f'{sid}.xml')
                        if expected_xml_sha and hashlib.sha256(window_xml(sc)).hexdigest() != expected_xml_sha:
                            raise ValueError('Window patch changed after preparation')
                        screens[sid] = sc
            before_index = {entry['title']: entry['number'] for entry in read_window_index(target)}
            return {'screens': screens, 'before_index': before_index, 'window_hashes': {}}

        def _apply_and_verify(target: Path, _folder: Path, ctx: dict) -> tuple[list[str], dict, dict]:
            screens = ctx['screens']
            before_index = ctx['before_index']
            expected_files = ctx['window_hashes']
            # Track intended bytes independently of later writes, including number reuse.
            if any(c['action'] != 'update_properties' for c in info['changes']):
                _, encoding, newline = winfiles.read_index_file(target, strict=True)
                rows = ''.join(f'{number:5d} {title}{newline}' for title, number in info['expected_index'].items())
                expected_files['ww_wdws.ndx'] = hashlib.sha256(encode_text(rows, encoding)).hexdigest()
            applied: list[dict] = []
            removed_caches: list[str] = []
            seen_caches: set[str] = set()
            needs_tagdb = bool(info.get('tagname_x_sha256')) or any(
                self._screen_uses_tagdb(sc) for sc in screens.values()
            )
            tag_by_name = None
            if needs_tagdb:
                tag_file = self._find_tagname_x(target)
                if tag_file is None:
                    raise ValueError('Linked/scripted offline window creation requires binary tagname.x')
                tag_by_name = tagdb.read_tagname_x(tag_file)['by_name']

            content_errors = []
            duplicates = {u['step']: u for u in info.get('mapping_updates', []) if 'duplicate' in u}
            for step, change in enumerate(info['changes'], start=1):
                action = change['action']
                if action in ('create', 'replace'):
                    sc = screens[change['screen_id']]
                    create_kwargs: dict = {}
                    if tag_by_name is not None:
                        create_kwargs['tag_by_name'] = tag_by_name
                    if action == 'replace' and change['window'].casefold() != sc.title.casefold():
                        del_res = winfiles.delete_window(target, change['window'])
                        expected_files[winfiles.window_file_name(del_res['number'])] = None
                        for cname in del_res.get('removed_caches', ()):
                            if cname.casefold() not in seen_caches:
                                seen_caches.add(cname.casefold())
                                removed_caches.append(cname)
                        expected = winbuilder.planned_window_bytes(target, sc, tag_by_name)
                        step_item = winbuilder.create_window_offline(target, sc, replace=False, **create_kwargs)
                        step_item['action'] = 'replace'
                        step_item['replaced_window'] = change['window']
                    else:
                        expected = winbuilder.planned_window_bytes(target, sc, tag_by_name)
                        step_item = winbuilder.create_window_offline(
                            target, sc, replace=(action == 'replace'), **create_kwargs
                        )
                    path = winfiles.window_file_path(target, step_item['number'])
                    expected_files[path.name] = hashlib.sha256(expected).hexdigest()
                    doc = winobjects.checked_window(path, sc.title)
                    numbers = {row['title']: row['number'] for row in read_window_index(target)}
                    content_errors.extend(winbuilder.screen_mismatches(
                        sc, doc, tag_by_name=tag_by_name, window_numbers=numbers
                    ))
                    if doc.to_bytes() != expected:
                        content_errors.append(f'{sc.title}: generated window differs from planned binary')
                    applied.append(step_item)
                    for cname in step_item.get('removed_caches', ()):
                        if cname.casefold() not in seen_caches:
                            seen_caches.add(cname.casefold())
                            removed_caches.append(cname)
                else:
                    if action != 'delete':
                        number = next(e['number'] for e in read_window_index(target)
                                      if e['title'].casefold() == change['window'].casefold())
                        source = winfiles.window_file_path(target, number)
                        raw = source.read_bytes()
                        prior = expected_files.get(source.name, ctx['before_hashes'].get(source.name.casefold()))
                        if hashlib.sha256(raw).hexdigest() != prior:
                            raise ValueError(f'{source.name}: unexpected change between window edits')
                        updates = dict(change.get('properties') or {})
                        if action in ('duplicate', 'rename'):
                            updates['title'] = change['new_name']
                        expected = winfiles.edit_win_header_bytes(raw, updates)
                    step_res = winfiles.apply_offline_window_ops(target, [change])
                    if action == 'delete':
                        expected_files[winfiles.window_file_name(step_res['applied'][0]['number'])] = None
                    else:
                        written = winfiles.window_file_path(target, step_res['applied'][0]['number'])
                        expected_files[written.name] = hashlib.sha256(expected).hexdigest()
                        if written.read_bytes() != expected:
                            content_errors.append(f'{written.name}: unexpected binary changes')
                        elif step in duplicates:
                            number = duplicates[step]['number']
                            if number != step_res['applied'][0]['number']:
                                raise ValueError('Unexpected window number for ArchestrA duplicate')
                            qualified = winobjects.requalify_window_symbols(expected, number)
                            expected_files[written.name] = hashlib.sha256(qualified).hexdigest()
                            atomic_write_bytes(written, qualified)
                            if written.read_bytes() != qualified:
                                content_errors.append(f'{written.name}: ArchestrA duplication failed')
                    applied.extend(step_res.get('applied', []))
                    for cname in step_res.get('removed_caches', ()):
                        if cname.casefold() not in seen_caches:
                            seen_caches.add(cname.casefold())
                            removed_caches.append(cname)

            after_index = {entry['title']: entry['number'] for entry in read_window_index(target)}
            if after_index != info['expected_index']:
                content_errors.append('Window numbers differ from the plan')
            remaining = {t.casefold() for t in after_index}
            removed = [t for t in before_index if t.casefold() not in remaining]
            if removed:
                for title, refs in xrefs.find_window_references(target, removed).items():
                    for ref in refs:
                        if ref['source_kind'] == 'window_object' and not ref['source_name'].endswith((':0x800D', ':0x8004')):
                            continue
                        if ref['match_kind'] == 'navigation':
                            content_errors.append(f"{ref['file']}: QuickScript still targets removed window {title!r}")
            if info.get('mapping_updates'):
                winobjects.apply_window_mapping(target, info['mapping_updates'], info['mapping_expected_sha256'])
            affected_cf: set[str] = set()
            for ch in info['changes']:
                for key in ('window', 'new_name', 'title'):
                    if isinstance(ch.get(key), str):
                        affected_cf.add(ch[key].casefold())
                sid = ch.get('screen_id')
                if sid and sid in screens:
                    affected_cf.add(screens[sid].title.casefold())
            for item in applied:
                if isinstance(item, dict):
                    for key in ('window', 'new_name', 'title'):
                        if isinstance(item.get(key), str):
                            affected_cf.add(item[key].casefold())
            after_metadata = {
                title: binscripts.read_win_metadata(winfiles.window_file_path(target, number))
                for title, number in after_index.items()
                if title.casefold() in affected_cf
            }
            verification = wnd.verify_offline(
                before_index, after_index, after_metadata, info, screens=screens or None
            )
            if content_errors:
                verification['verified'] = False
                verification.setdefault('mismatches', []).extend(content_errors)
            if not verification.get('verified'):
                problems = (
                    verification.get('mismatches')
                    or verification.get('errors')
                    or ['Offline window verification did not match the plan']
                )
                mismatch = {
                    'applied': applied,
                    'removed_caches': removed_caches,
                    'verification': verification,
                    'actual_windows': verification.get('actual_titles', sorted(after_index, key=str.casefold)),
                }
                return problems, {}, mismatch
            success = {
                'applied': applied,
                'removed_caches': removed_caches,
                'verification': verification,
            }
            return [], success, {}

        return self._run_offline_transaction(
            copy_id=copy_id,
            target=target,
            operation='window_changes',
            label='Offline window operation',
            patch=patch,
            info=info,
            validate=_validate,
            apply_and_verify=_apply_and_verify,
            extra_job={'expected_windows': info['expected']},
        )

    @staticmethod
    def _has_window_index(target: Path) -> bool:
        """Even an index with all binaries missing must go through offline diagnostics."""
        return (target / 'ww_wdws.ndx').is_file()

    @staticmethod
    def _find_tagname_x(target: Path) -> Path | None:
        direct = target / 'tagname.x'
        if direct.is_file():
            return direct
        try:
            for entry in target.iterdir():
                if entry.is_file() and entry.name.casefold() == 'tagname.x':
                    return entry
        except OSError:
            return None
        return None

    @staticmethod
    def _tagname_x_sha256(target: Path) -> str | None:
        tag_file = Engineering._find_tagname_x(target)
        if tag_file is None:
            return None
        return hashlib.sha256(tag_file.read_bytes()).hexdigest()

    @staticmethod
    def _load_tag_by_name(target: Path) -> dict[str, dict] | None:
        """Load ``by_name`` mapping from binary ``tagname.x`` when present and valid, else ``None``."""
        tag_file = Engineering._find_tagname_x(target)
        if tag_file is None:
            return None
        return tagdb.read_tagname_x(tag_file)['by_name']

    @staticmethod
    def _check_tagname_x_drift(target: Path, info: dict) -> None:
        expected = info.get('tagname_x_sha256')
        if expected is None:
            return
        if Engineering._tagname_x_sha256(target) != expected:
            raise ValueError('Working copy tagname.x changed since preparation; prepare again')

    def _should_use_offline_tagdb(self, target: Path) -> bool:
        """True when ``tagname.x`` should be processed offline via ``tagdb``."""
        tag_file = self._find_tagname_x(target)
        if tag_file is None:
            return False
        if self.ws.wm_exe is None:
            return True
        try:
            if tag_file.stat().st_size < 512:
                return False
            with tag_file.open('rb') as handle:
                head = handle.read(4)
            return len(head) == 4 and int.from_bytes(head, 'little') == 0xABCD1234
        except OSError:
            return False

    @staticmethod
    def _resolution_plan_digest(info: dict) -> str:
        payload = {
            'screen': info.get('screen'),
            'review': info.get('review'),
            'expected_files': info.get('expected_files'),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()

    @staticmethod
    def _object_plan_digest(info: dict) -> str:
        payload = {
            'execution_mode': info.get('execution_mode'),
            'offline_windows': info.get('offline_windows'),
            'expected': info.get('expected'),
        }
        if 'tagname_x_sha256' in info:
            payload['tagname_x_sha256'] = info['tagname_x_sha256']
        for mkey in ('mapping_before_sha256', 'mapping_expected_sha256', 'mapping_updates'):
            if mkey in info:
                payload[mkey] = info[mkey]
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()

    @staticmethod
    def _script_plan_digest(info: dict) -> str:
        payload = {
            'execution_mode': info.get('execution_mode'),
            'ops': info.get('ops'),
            'expected_files': info.get('expected_files'),
        }
        if 'expected_window_files' in info:
            payload['expected_window_files'] = info['expected_window_files']
        if 'tagname_x_sha256' in info:
            payload['tagname_x_sha256'] = info['tagname_x_sha256']
        for mkey in ('mapping_before_sha256', 'mapping_expected_sha256', 'mapping_updates'):
            if mkey in info:
                payload[mkey] = info[mkey]
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()

    def preflight_window_report(self, copy_id: str, reference_copy_id: str | None = None) -> dict:
        """Read only approved working copies, even in offline-only mode."""
        with self.ws.exclusive():
            self.idle(native=False)
            self._require_settled(copy_id)
            if reference_copy_id is not None:
                self._require_settled(reference_copy_id)
            target = self.copy(copy_id)
            reference = self.copy(reference_copy_id) if reference_copy_id is not None else None
            return report_audit.inspect_project(target, reference)

    def _export_offline_window_report(self, copy_id: str, target: Path) -> dict:
        """Build a 100% offline window report (HTML, SVG previews, appinfo.txt, report.json)."""
        def _run(folder: Path) -> dict:
            digest = objs.window_digest(target)
            rep = winobjects.build_offline_report(target, out_dir=folder / 'report', window_digest=digest)
            if rep['windows'] and not rep['errors']:
                report_audit.verify_offline_output(folder / 'report', rep)
            if digest != objs.window_digest(target):
                raise ValueError('Windows changed while generating the report')
            windows = [w['index_title'] for w in rep['windows']]
            svg_files = {w['index_title']: w['svg_path'] for w in rep['windows'] if w.get('svg_path')}
            fields = {
                'status': ('partial' if rep['errors'] else 'verified') if windows else 'failed',
                'window_digest': digest,
                'windows': windows,
                'window_count': rep['window_count'],
                'svg_files': svg_files,
                'tags_referenced': rep['tags_referenced'],
                'archestra_symbols': rep['archestra_symbols'],
                'preflight': rep['preflight'],
                'report_json': rep.get('report_json_path'),
                'errors': rep['errors'],
            }
            if not windows:
                fields['error'] = 'Offline window report parsed no windows; check errors for details.'
            if fields['status'] == 'verified':
                fields['report_sha256'] = tree_digest(folder / 'report')
            return fields

        return self._run_offline_task(
            copy_id=copy_id,
            operation='window_report',
            label='Offline window report',
            run=_run,
        )

    def _export_offline_tags(self, copy_id: str, target: Path) -> dict:
        """Export ``tagname.x`` to DBDump-compatible ``tags.csv`` 100% offline."""
        def _run(folder: Path) -> dict:
            tag_hash = self._tagname_x_sha256(target)
            exported = tagdb.export_tagname_x_to_csv(target, folder / 'tags.csv')
            return {
                'status': 'verified',
                'source': exported['source'],
                'sections': exported['sections'],
                'count': exported['count'],
                'csv_path': exported['csv_path'],
                'tags_sha256': hashlib.sha256((folder / 'tags.csv').read_bytes()).hexdigest(),
                'tagname_x_sha256': tag_hash,
            }

        return self._run_offline_task(
            copy_id=copy_id,
            operation='export_tags',
            label='Offline tag export',
            run=_run,
        )

    def _test_offline_tags(self, copy_id: str, target: Path, patch_id: str) -> dict:
        """Validate a prepared tag patch 100% offline against ``tagname.x``."""
        _, info = self._load_patch(patch_id, copy_id, 'tags')
        self._check_before(target, info)

        def _run(_folder: Path) -> dict:
            validation = tagdb.validate_patch_offline(target, info['changes'])
            fields = {
                'status': 'verified' if validation['valid'] else 'failed',
                'valid': validation['valid'],
                'checked': validation['checked'],
                'errors': validation['errors'],
                'warnings': validation['warnings'],
                'validation': validation,
            }
            if not validation['valid']:
                fields['error'] = '; '.join(validation['errors']) or 'Offline tag validation reported errors'
            return fields

        return self._run_offline_task(
            copy_id=copy_id,
            operation='test_tags',
            label='Offline tag validation',
            run=_run,
            extra_job={'patch_id': patch_id, 'review': info.get('review', []),
                       'tested_sha256': info['integrity_sha256']},
        )

    def _apply_offline_resolution_changes(self, copy_id: str, target: Path, patch: Path, info: dict) -> dict:
        """Rescale planned windows 100% offline with backup, verification & byte-for-byte auto-rollback."""
        target_res = info['screen']
        planned_windows = [r['window'] for r in info['review']]

        def _validate() -> dict:
            if not info.get('expected_files') or self._resolution_plan_digest(info) != info.get('plan_sha256'):
                raise ValueError('Resolution patch changed after preparation')
            self._check_resolution_patch(target, info, check_screen_size=False)
            return {}

        def _apply_and_verify(target: Path, _folder: Path, _ctx: dict) -> tuple[list[str], dict, dict]:
            op_result = res.convert_offline(target, target_res, planned_windows)
            after_scan = res.scan(target)
            differences = res.verify(info['review'], after_scan)
            problems: list[str] = []
            if differences:
                problems.append('The saved windows are not at the planned resolution')
            for name, expected in info['expected_files'].items():
                path = target / name
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                    problems.append(f'{name}: unexpected changes outside the planned resolution conversion')
            if (target / 'vers_res.inf').exists() != ('vers_res.inf' in info['expected_files']):
                problems.append('Unexpected vers_res.inf creation or deletion')
            if self._untouched_windows(target, info['review']) != info['untouched']:
                problems.append('Windows outside the plan changed')
            if window_titles(target) != info['titles']:
                problems.append('The window index changed')
            if comparable_scripts(script_snapshot(target)) != comparable_scripts(info['snapshot']):
                problems.append('Scripts changed')
            if problems:
                return problems, {}, {'problems': problems, 'differences': differences[:25]}
            converted_cf = {r['window'].casefold() for r in info['review']}
            success = {
                'windows': [
                    {'window': w['window'], 'screen': w['screen'], 'size': w['size']}
                    for w in after_scan
                    if w['window'].casefold() in converted_cf
                ],
                'converted': op_result.get('converted', []),
                'removed_caches': op_result.get('removed_caches', []),
                'vers_res_updated': op_result.get('vers_res_updated', False),
            }
            return [], success, {}

        return self._run_offline_transaction(
            copy_id=copy_id,
            target=target,
            operation='resolution_changes',
            label='Offline resolution conversion',
            patch=patch,
            info=info,
            validate=_validate,
            apply_and_verify=_apply_and_verify,
            extra_job={'target': target_res},
        )

    def _apply_offline_object_changes(self, copy_id: str, target: Path, patch: Path, info: dict) -> dict:
        """Apply lossless offline object edits (including qscript-compiled set_link_expression,
        set_action_script, and bytecode substitute_tags) with backup, re-parse verification &
        byte-for-byte auto-rollback."""
        def _validate() -> dict:
            if 'plan_sha256' in info and self._object_plan_digest(info) != info['plan_sha256']:
                raise ValueError('Object patch changed after preparation')
            self._check_tagname_x_drift(target, info)
            if 'mapping_before_sha256' in info:
                mpath = target / winobjects.MAPPING_TABLE_FILE
                if not mpath.is_file():
                    raise ValueError(f'{winobjects.MAPPING_TABLE_FILE} disappeared since preparation; prepare again')
                if hashlib.sha256(mpath.read_bytes()).hexdigest() != info['mapping_before_sha256']:
                    raise ValueError(f'{winobjects.MAPPING_TABLE_FILE} changed since preparation; prepare again')
            if objs.window_digest(target) != info['window_digest']:
                raise ValueError('Working copy windows changed since the report; export a new report and prepare again')
            if comparable_scripts(script_snapshot(target)) != comparable_scripts(info['snapshot']):
                raise ValueError('Working copy scripts changed since preparation; prepare again')
            before_titles = window_titles(target)
            edited_files = {want['file'].casefold() for want in info['expected'].values()}
            whole_window_tagsub_files = {
                want['file'].casefold()
                for want in info['expected'].values()
                if want.get('whole_window_tag_sub')
            }
            untouched_before = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(target.glob('win*.win'))
                if p.name.casefold() not in edited_files
            }
            return {
                'before_titles': before_titles,
                'whole_window_tagsub_files': whole_window_tagsub_files,
                'untouched_before': untouched_before,
            }

        def _apply_and_verify(target: Path, folder: Path, ctx: dict) -> tuple[list[str], dict, dict]:
            before_titles = ctx['before_titles']
            whole_window_tagsub_files = ctx['whole_window_tagsub_files']
            untouched_before = ctx['untouched_before']
            applied: list[dict] = []
            removed_caches: list[str] = []
            warnings: list[str] = []

            needs_tagdb = bool(info.get('uses_tagdb')) or any(
                op.get('op') in objs.TAGDB_REQUIRED_ACTIONS
                for group in info['offline_windows']
                for op in group['ops']
            )
            tag_by_name = None
            if needs_tagdb:
                tag_file = self._find_tagname_x(target)
                if tag_file is None:
                    raise ValueError('Offline object compilation/substitution requires binary tagname.x')
                tag_by_name = tagdb.read_tagname_x(tag_file)['by_name']

            # Snapshot source windows for any copy_object ops BEFORE mutating any target .win file.
            source_docs_map: dict[str, winobjects.WinDocument] = {}
            for group in info['offline_windows']:
                for op in group['ops']:
                    if op.get('op') == 'copy_object':
                        sfile = op['source_file']
                        if sfile.casefold() not in source_docs_map:
                            sdoc = winobjects.parse_win((target / sfile).read_bytes())
                            source_docs_map[sfile.casefold()] = sdoc
                            if op.get('source_window'):
                                source_docs_map[str(op['source_window']).casefold()] = sdoc

            # Synchronize MappingTable.aaMap when copying ArchestrA symbols.
            symbol_indices_by_window: dict[str, dict[str, int]] = {}
            mapping_updated = False
            if info.get('mapping_updates'):
                mapping_obj = winobjects.read_archestra_mapping(target)
                if mapping_obj is None:
                    raise ValueError(f'{winobjects.MAPPING_TABLE_FILE} missing during apply')
                for mupd in info['mapping_updates']:
                    u0, changed_map = winobjects.ensure_window_symbol_mapping(
                        mapping_obj,
                        int(mupd['window_number']),
                        str(mupd['raw_name']),
                    )
                    symbol_indices_by_window.setdefault(mupd['window'], {})[
                        str(mupd['raw_name']).casefold()
                    ] = u0
                    if changed_map:
                        mapping_updated = True
                if mapping_updated:
                    winobjects.write_archestra_mapping(target, mapping_obj)

            for group in info['offline_windows']:
                win_path = target / group['file']
                raw = win_path.read_bytes()
                if source_docs_map:
                    cur, op_res = objs.apply_offline_ops_bytes(
                        raw,
                        group['ops'],
                        tag_by_name=tag_by_name,
                        source_docs=source_docs_map,
                        target_window_number=group['number'],
                        symbol_local_indices=symbol_indices_by_window.get(group['window']),
                    )
                else:
                    cur, op_res = objs.apply_offline_ops_bytes(
                        raw,
                        group['ops'],
                        tag_by_name=tag_by_name,
                    )
                if cur != raw:
                    atomic_write_bytes(win_path, cur)
                caches = winfiles.invalidate_window_caches(target, group['number'])
                removed_caches.extend(caches)
                for w in op_res.get('warnings', ()):
                    msg = f'{group["window"]}: {w}'
                    if msg not in warnings:
                        warnings.append(msg)
                applied.append({
                    'window': group['window'],
                    'file': group['file'],
                    'ops_applied': op_res['ops_applied'],
                    'object_count_before': op_res['object_count_before'],
                    'object_count_after': op_res['object_count_after'],
                    'results': op_res['results'],
                })

            mapping_expected = info.get('mapping_expected_sha256')
            if mapping_expected is not None:
                differences, details = objs.verify_offline(
                    target,
                    info['expected'],
                    untouched_before,
                    expected_mapping_sha256=mapping_expected,
                )
            else:
                differences, details = objs.verify_offline(target, info['expected'], untouched_before)
            problems: list[str] = []
            if differences:
                problems.append('Offline object verification did not match the plan')
            if window_titles(target) != before_titles:
                problems.append('The window index changed')
            after_snap = script_snapshot(target)
            if whole_window_tagsub_files:
                before_ext = {k: v for k, v in info['snapshot'].items() if k != 'window'}
                after_ext = {k: v for k, v in after_snap.items() if k != 'window'}
                if comparable_scripts(after_ext) != comparable_scripts(before_ext):
                    problems.append('Scripts outside the edited objects changed')
                before_untouched_win = [
                    w for w in info['snapshot'].get('window', [])
                    if (w.get('file') or '').casefold() not in whole_window_tagsub_files
                ]
                after_untouched_win = [
                    w for w in after_snap.get('window', [])
                    if (w.get('file') or '').casefold() not in whole_window_tagsub_files
                ]
                if comparable_scripts({'window': after_untouched_win}) != comparable_scripts({'window': before_untouched_win}):
                    problems.append('Window scripts outside the edited windows changed')
            else:
                if comparable_scripts(after_snap) != comparable_scripts(info['snapshot']):
                    problems.append('Scripts outside the edited objects changed')

            if problems:
                mismatch = {
                    'problems': problems,
                    'differences': differences[:25],
                    'applied': applied,
                    'removed_caches': sorted(set(removed_caches)),
                }
                return problems, {}, mismatch

            # Post-verify report generation runs inside the rollback-protected transaction (Bug #1 fix).
            digest = objs.window_digest(target)
            rep = winobjects.build_offline_report(target, out_dir=folder / 'report',
                                                   published_app=self.ws.folder('copies', copy_id) / 'app',
                                                   window_digest=digest)
            if digest != objs.window_digest(target):
                raise ValueError('Windows changed during post-edit verification')
            if rep['errors']:
                return ['Incomplete post-edit report'], {}, {'errors': rep['errors']}
            report_audit.verify_offline_output(folder / 'report', rep)
            success: dict = {
                'preflight': rep['preflight'],
                'report_sha256': tree_digest(folder / 'report'),
                'window_digest': digest,
                'applied': applied,
                'removed_caches': sorted(set(removed_caches)),
                'details': details,
                'svg_files': {w['index_title']: w['svg_path'] for w in rep['windows'] if w.get('svg_path')},
            }
            if warnings:
                success['warnings'] = warnings
            return [], success, {}

        return self._run_offline_transaction(
            copy_id=copy_id,
            target=target,
            operation='object_changes',
            label='Offline object operation',
            patch=patch,
            info=info,
            validate=_validate,
            apply_and_verify=_apply_and_verify,
            extra_job={'report_task_id': info['report_task_id']},
        )

    def _apply_offline_script_changes(self, copy_id: str, target: Path, patch: Path, info: dict) -> dict:
        """Apply offline script ops (set_body, create, update_metadata, delete, duplicate, substitute_tags,
        including window header scripts) 100% offline with backup, binscripts.read_all verification &
        byte-for-byte auto-rollback."""
        def _validate() -> dict:
            if 'plan_sha256' in info and self._script_plan_digest(info) != info['plan_sha256']:
                raise ValueError('Script patch changed after preparation')
            self._check_tagname_x_drift(target, info)
            if comparable_scripts(script_snapshot(target)) != comparable_scripts(info['snapshot']):
                raise ValueError('Working copy scripts changed since preparation; prepare again')
            if 'before_files' in info and scriptfiles.standalone_script_hashes(target) != info['before_files']:
                raise ValueError('Working copy scripts changed since preparation; prepare again')
            if 'before_window_files' in info:
                win_by_cf = {p.name.casefold(): p for p in target.glob('win*.win') if p.is_file()}
                cur_win_files = {
                    cf: hashlib.sha256(win_by_cf[cf].read_bytes()).hexdigest()
                    for cf in info['before_window_files']
                    if cf in win_by_cf
                }
                if cur_win_files != info['before_window_files']:
                    raise ValueError('Working copy windows changed since preparation; prepare again')
            return {'before_titles': window_titles(target)}

        def _apply_and_verify(target: Path, _folder: Path, ctx: dict) -> tuple[list[str], dict, dict]:
            before_titles = ctx['before_titles']
            needs_tagdb = bool(info.get('uses_tagdb')) or any(
                op.get('action') in ('substitute_tags', 'set_body', 'create') for op in info['ops']
            )
            tag_by_name = None
            if needs_tagdb:
                tag_file = self._find_tagname_x(target)
                if tag_file is None:
                    raise ValueError('Offline script compilation/substitution requires binary tagname.x')
                tag_by_name = tagdb.read_tagname_x(tag_file)['by_name']

            step_res = (
                scriptfiles.apply_offline_script_ops(target, info['ops'], tag_by_name=tag_by_name)
                if tag_by_name is not None
                else scriptfiles.apply_offline_script_ops(target, info['ops'])
            )
            applied = list(step_res.get('applied', []))
            created_files = list(step_res.get('created_files', []))
            removed_files = list(step_res.get('removed_files', []))
            removed_caches = list(step_res.get('removed_caches', []))
            warnings = list(step_res.get('warnings', []))

            after_raw = binscripts.read_all(target)
            problems: list[str] = []
            differences: list[dict] = []
            if after_raw['errors']:
                problems.append(f'Unreadable script files after edit: {after_raw["errors"]}')
            else:
                after_snap = {k: v for k, v in after_raw.items() if k != 'errors'}
                actual_comp = comparable_scripts(after_snap)
                expected_comp = comparable_scripts(info['expected'])
                if actual_comp != expected_comp:
                    for k in expected_comp:
                        if expected_comp[k] != actual_comp.get(k):
                            differences.append({'kind': k, 'expected': expected_comp[k], 'actual': actual_comp.get(k)})
                    problems.append('Saved scripts differ from the plan')
            actual_files = scriptfiles.standalone_script_hashes(target)
            if actual_files != info['expected_files']:
                problems.append('Saved script binary digests differ from the plan')
                differences.append({
                    'problem': 'file_hashes_mismatch',
                    'expected_files': sorted(info['expected_files']),
                    'actual_files': sorted(actual_files),
                })
            if 'expected_window_files' in info:
                win_by_cf = {p.name.casefold(): p for p in target.glob('win*.win') if p.is_file()}
                actual_win_files = {
                    cf: hashlib.sha256(win_by_cf[cf].read_bytes()).hexdigest()
                    for cf in info['expected_window_files']
                    if cf in win_by_cf
                }
                if actual_win_files != info['expected_window_files']:
                    problems.append('Saved window script binary digests differ from the plan')
                    differences.append({
                        'problem': 'window_file_hashes_mismatch',
                        'expected_window_files': sorted(info['expected_window_files']),
                        'actual_window_files': sorted(actual_win_files),
                    })
            if window_titles(target) != before_titles:
                problems.append('The window index changed')

            if problems:
                mismatch: dict = {
                    'problems': problems,
                    'differences': differences[:10],
                    'applied': applied,
                    'created_files': created_files,
                    'removed_files': removed_files,
                }
                if removed_caches:
                    mismatch['removed_caches'] = removed_caches
                return problems, {}, mismatch

            success: dict = {
                'applied': applied,
                'created_files': created_files,
                'removed_files': removed_files,
            }
            if removed_caches:
                success['removed_caches'] = removed_caches
            if warnings:
                success['warnings'] = warnings
            return [], success, {}

        return self._run_offline_transaction(
            copy_id=copy_id,
            target=target,
            operation='script_changes',
            label='Offline script operation',
            patch=patch,
            info=info,
            validate=_validate,
            apply_and_verify=_apply_and_verify,
        )

    def start(self, copy_id, operation, allow_elevation=False, patch_id=None):
        with self.ws.exclusive():
            self.idle(native=False)
            self._require_settled(copy_id)
            target = self.copy(copy_id)
            if (target / 'appedit.lok').exists():
                raise ValueError('Working copy has an edit lock')
            valid_ops = ('export_tags', 'test_tags', 'load_tags', 'window_report', 'window_changes',
                         'script_changes', 'object_changes', 'resolution_changes')
            if operation not in valid_ops:
                raise ValueError('Unknown native operation')
            if operation == 'window_report' and (self.ws.offline_only or self._has_window_index(target)):
                return self._export_offline_window_report(copy_id, target)
            if operation == 'export_tags' and self._should_use_offline_tagdb(target):
                return self._export_offline_tags(copy_id, target)
            if operation == 'test_tags' and self._should_use_offline_tagdb(target):
                return self._test_offline_tags(copy_id, target, patch_id)
            if operation == 'resolution_changes':
                patch, info = self._load_patch(patch_id, copy_id, 'resolution')
                return self._apply_offline_resolution_changes(copy_id, target, patch, info)
            preloaded_object_patch = None
            if operation == 'object_changes':
                patch, info = self._load_patch(patch_id, copy_id, 'objects')
                self._verified_report_folder(info['report_task_id'])
                if objs.is_offline_plan(info):
                    return self._apply_offline_object_changes(copy_id, target, patch, info)
                preloaded_object_patch = (patch, info)
            preloaded_window_patch = None
            if operation == 'window_changes':
                patch, info = self._load_patch(patch_id, copy_id, 'windows')
                if wnd.is_offline_plan(info):
                    return self._apply_offline_window_changes(copy_id, target, patch, info)
                preloaded_window_patch = (patch, info)
            preloaded_script_patch = None
            if operation == 'script_changes':
                patch, info = self._load_patch(patch_id, copy_id, 'scripts')
                if info.get('execution_mode') == 'offline':
                    return self._apply_offline_script_changes(copy_id, target, patch, info)
                preloaded_script_patch = (patch, info)
            self.ws.require_native()
            if self.ws.wm_exe is None:
                raise ValueError('Configured WindowMaker executable not found')
            check_native_project(target)
            origin = read_json(target.parent / 'copy.json')
            if origin.get('repository') or origin.get('ide_managed'):
                raise ValueError('Native operations blocked for a copy of a Galaxy/IDE-managed project')
            self.idle(native=True)
            for task in self._tasks(native_only=True):
                if task.get('app_directory') and not task['app_directory'].get('restored'):
                    raise ValueError(f"Pending native task. Call get_engineering_status({task['task_id']}) first.")
                if task['copy_id'] == copy_id and task.get('native_incident') and not task.get('backup_sha256'):
                    raise ValueError('This copy had an unverified native exit without a backup. Use a fresh copy.')
            if len(str(target)) > 114:
                raise ValueError('Use a shorter workspace path')
            require_native_ready()
            if operation in WINDOWMAKER_OPERATIONS:
                check_release(self.ws.wm_exe, ui_driver=operation in DRIVER_OPERATIONS)
            identity = new_id()
            folder = self.ws.folder('tasks', identity)
            if operation in ('window_report', 'window_changes', 'object_changes'):
                check_command_path(target)
                check_command_path(folder)
            # Validate all patches, digests, and payloads BEFORE creating tasks/<id>.
            patch = info = None
            csv_bytes = cmd_bytes = None
            driver_job = None
            extra_job: dict = {}
            if operation in ('window_report', 'object_changes'):
                audit = report_audit.inspect_project(target)
                report_audit.require_printable(audit)
                extra_job['preflight'] = audit
            if operation in ('test_tags', 'load_tags'):
                patch, info = self._load_patch(patch_id, copy_id, 'tags')
                dump_path = self.ws.folder('tasks', info['export_task_id']) / 'tags.csv'
                if hashlib.sha256(dump_path.read_bytes()).hexdigest() != info['tags_sha256']:
                    raise ValueError('Tag export changed after preparation; export again')
                encoding = detect_encoding(dump_path.read_bytes())
                sections = parse_dump(dump_path)
                csv_bytes, review = make_patch(
                    sections, info['changes'], 'TEST' if operation == 'test_tags' else 'UPDATE', encoding=encoding
                )
                extra_job.update(patch_id=patch_id, review=review, tested_sha256=info['integrity_sha256'])
                if operation == 'load_tags':
                    self._check_before(target, info)
                    tests = [t for t in self._tasks(copy_id)
                             if t['operation'] == 'test_tags' and t.get('patch_id') == patch_id]
                    offline = self._should_use_offline_tagdb(target)
                    accepted = 'verified' if offline else 'test_process_completed'
                    if (not tests or tests[-1]['status'] != accepted
                            or tests[-1].get('tested_sha256') != info['integrity_sha256']):
                        raise ValueError('Run test_tag_changes successfully on this exact patch before DBLoad UPDATE')
                    if offline:
                        check = tagdb.validate_patch_offline(target, info['changes'])
                        if not check['valid']:
                            raise ValueError('Tag validation failed: ' + '; '.join(check['errors']))
                    extra_job['validation_task_id'] = tests[-1]['task_id']
                patch = None  # tag patches can be tested and loaded more than once
            elif operation == 'window_report':
                cmd_bytes = self._report_command_bytes(folder)
                extra_job['window_digest'] = objs.window_digest(target)
            elif operation == 'window_changes':
                patch, info = preloaded_window_patch
                self._validate_window_patch_state(target, patch, info)
                self._checked_windows(target)
                cmd_bytes = wnd.command_file(folder / 'commands.log', info['commands'])
                extra_job.update(
                    patch_id=patch_id,
                    execution_mode='windowmaker',
                    review=info['review'],
                    expected_windows=info['expected'],
                )
            elif operation == 'script_changes':
                patch, info = preloaded_script_patch
                if comparable_scripts(script_snapshot(target)) != comparable_scripts(info['snapshot']):
                    raise ValueError('Working copy scripts changed since preparation; prepare again')
                driver_job = {'app': str(target), 'wm_exe': str(self.ws.wm_exe), 'edits': info['edits']}
                extra_job.update(patch_id=patch_id, execution_mode='windowmaker', review=info['review'])
            elif operation == 'object_changes':
                patch, info = preloaded_object_patch
                if objs.window_digest(target) != info['window_digest']:
                    raise ValueError('Working copy windows changed since the report; export a new report and prepare again')
                cmd_bytes = self._report_command_bytes(folder)
                extra_job.update(patch_id=patch_id, execution_mode='windowmaker',
                                 review=info['review'], report_task_id=info['report_task_id'])

            if info is not None:
                self._check_before(target, info)
                extra_job['tested_sha256'] = info['integrity_sha256']
            sequence = self._next_sequence()
            executable = parameters = None
            folder.mkdir(parents=True)
            try:
                job = {'task_id': identity, 'copy_id': copy_id, 'operation': operation,
                       'status': 'prepared', 'allow_elevation': allow_elevation,
                       'sequence': sequence, 'created': timestamp(created(folder)), **extra_job}
                if operation == 'export_tags':
                    executable, parameters = self._dbdump(target, folder)
                elif operation in ('test_tags', 'load_tags'):
                    atomic_write_bytes(folder / 'changes.csv', csv_bytes)
                    if operation == 'load_tags' and not info.get('native_export'):
                        job['reading_baseline'] = True
                        (folder / 'baseline').mkdir()
                        executable, parameters = self._dbdump(target, folder / 'baseline')
                    else:
                        executable, parameters = self._dbload(target, folder)
                elif operation == 'window_report':
                    (folder / 'report').mkdir()
                    (folder / 'commands.txt').write_bytes(cmd_bytes)
                    executable, parameters = self._windowmaker(target, folder)
                elif operation == 'window_changes':
                    (folder / 'commands.txt').write_bytes(cmd_bytes)
                    executable, parameters = self._windowmaker(target, folder)
                elif operation == 'script_changes':
                    write_json(folder / 'driver_job.json', driver_job)
                elif operation == 'object_changes':
                    (folder / 'report').mkdir()
                    (folder / 'commands.txt').write_bytes(cmd_bytes)
                    exe, arguments = self._windowmaker(target, folder)
                    write_json(folder / 'driver_job.json', {'app': str(target), 'wm_exe': str(self.ws.wm_exe),
                                                            'windows': info['driver'],
                                                            'report': {'command_line': f'"{exe}" {arguments}'}})
                if operation in BACKUP_OPERATIONS:
                    # A full copy is retained; a failed verification restores it automatically
                    # and restore_backup can undo a verified change.
                    job['backup_sha256'] = verified_copytree(target, folder / 'backup', info['before_sha256'])
            except Exception:
                remove_tree(folder)
                raise
            self._register_task(folder, job)
            # WindowMaker AND InTouch 2017 DBLoad write bookkeeping (e.g. Metadata\TagDatabaseModified.txt)
            # into the per-user win.ini [InTouch] ApplicationDirectory; pin it to the working copy for
            # every native launch so the original source project is never touched.
            try:
                job['app_directory'] = pin_application(target, folder / 'task.json', job)
                job.update(status='running')
                write_json(folder / 'task.json', job)
                if operation in DRIVER_OPERATIONS:
                    process = launch_driver(folder / 'driver_job.json', folder, allow_elevation)
                else:
                    process = launch(executable, parameters, target, allow_elevation)
            except Exception as exc:  # includes a declined UAC prompt (pywintypes.error)
                # Nothing ran: drop the backup and leave the patch usable for another attempt.
                remove_tree(folder / 'backup')
                job['app_directory'] = restore_application(job.get('app_directory'))
                job.update(status='launch_failed', error=str(exc))
                write_json(folder / 'task.json', job)
                if isinstance(exc, (OSError, ValueError)):
                    raise
                raise ValueError(f'Could not start the native process: {exc}') from exc
            self.processes[identity] = process
            if patch is not None:
                info['applied_by'] = identity
                write_json(patch / 'patch.json', info)
            job.update(status='running', pid=process.pid)
            write_json(folder / 'task.json', job)
            return job

    @staticmethod
    def _native_program(job: dict) -> str:
        if job['operation'] in DRIVER_OPERATIONS:
            return 'uidriver'
        if job['operation'] in WINDOWMAKER_OPERATIONS:
            return 'wm.exe'
        if job['operation'] == 'export_tags' or job.get('reading_baseline') or job['status'] == 'verifying':
            return 'dbdump.exe'
        return 'dbload.exe'

    @staticmethod
    def _incident(folder: Path, job: dict, program: str, code: int | None, reason: str) -> None:
        job['native_incident'] = record_failure(program, code, job=job, reason=reason)
        # The rollback journal inherits this record, even if the server dies during a rename.
        write_json(folder / 'task.json', job)

    def status(self, identity):
        with self.ws.exclusive():
            job = self._status(identity)
            pinned = job.get('app_directory')
            if (job['status'] == 'verified' and job['operation'] in BACKUP_OPERATIONS
                    and job.get('execution_mode') != 'offline' and not job.get('result_sha256')):
                job['result_sha256'] = tree_digest(self.copy(job['copy_id']))
                write_json(self.ws.folder('tasks', identity) / 'task.json', job)
            if job['status'] == 'unknown_after_server_restart':
                self.ws.require_native()
                if not job.get('native_incident') or running_intouch():
                    return job
                # A lost DBLoad exit code cannot be reconstructed. Require an explicit undo.
                if job.get('backup_sha256'):
                    job['next_step'] = 'Close InTouch, then use restore_backup for this task before editing.'
                write_json(self.ws.folder('tasks', identity) / 'task.json', job)
            if pinned and not pinned.get('restored') and job['status'] not in ('running', 'verifying'):
                self.ws.require_native()
                if running_intouch():
                    return {**job, 'status': 'running', 'next_step': 'Close InTouch and poll again to restore win.ini.'}
                job['app_directory'] = restore_application(pinned)
                record = self.ws.folder('tasks', identity) / 'task.json'
                write_json(record, {**read_json(record), 'app_directory': job['app_directory']})
            return job

    def _status(self, identity):
        with self.ws.mutex:
            folder = self.ws.folder('tasks', identity)
            job = self._read_task(folder)
            if job['status'] == 'running' and job.get('execution_mode') == 'offline':
                job.update(status='failed', error='Interrupted offline inspection', recovered_after_restart=True)
                write_json(folder / 'task.json', job)
                return job
            if job['status'] == 'pinning':
                self.ws.require_native()
                job.update(status='launch_failed', error='Interrupted before native launch',
                           recovered_after_restart=True)
                write_json(folder / 'task.json', job)
                return job
            if job['status'] == 'rolling_back':
                return self._resume_rollback(folder, job)
            if job['status'] in ('staging', 'publishing', 'restoring'):
                return self._recover_publication(folder, job)
            process = self.processes.get(identity)
            if job['status'] in ('running', 'verifying'):
                self.ws.require_native()
                program = self._native_program(job)
                if process is not None:
                    code = process.poll()
                    if code is None:
                        return job
                    # The driver process can exit before its WindowMaker child.
                    if running_intouch():
                        return {**job, 'next_step': 'Close InTouch and poll again. The profile remains reserved.'}
                elif job.get('waiting_for_exit') and not running_intouch():
                    # A previously observed orphan requires rollback even after a restart.
                    code = job.get('exit_code')
                else:
                    if not running_intouch():
                        job['exit_code'] = None
                        self._incident(folder, job, program, None, 'lost_process_handle')
                    return {**job, 'status': 'unknown_after_server_restart',
                            'next_step': 'Close InTouch and poll again if still running. An unobserved exit cannot '
                                         'be verified from output files. Recover the profile and use a fresh copy.'}
                job['exit_code'] = code
                normal = (0, 1) if program in ('dbdump.exe', 'dbload.exe') else (0,)
                if type(code) is not int or code not in normal:
                    self._incident(folder, job, program, code, 'abnormal_exit')
                elif (self.copy(job['copy_id']) / 'appedit.lok').exists():
                    self._incident(folder, job, program, code, 'edit_lock_after_exit')
                if job['operation'] in BACKUP_OPERATIONS and (
                        not job.get('backup_sha256') or tree_digest(folder / 'backup') != job['backup_sha256']):
                    raise ValueError('Native backup failed integrity check. Preserve the task and working copy.')
                if job.get('native_incident'):
                    incident = job['native_incident']
                    job.pop('waiting_for_exit', None)
                    job.pop('next_step', None)
                    job['error'] = (f"{incident['program']} {incident['reason']} "
                                    f"({incident['exit_hex'] or 'unknown exit'}). Native recovery required.")
                    if job.get('backup_sha256'):
                        if (self.copy(job['copy_id']) / 'appedit.lok').exists():
                            return {**job, 'next_step': 'Edit lock remains. Preserve both trees and resolve ownership '
                                                        'before polling again for rollback.'}
                        job.update(status='rolled_back', failed_copy=self._roll_back(folder, self.copy(job['copy_id'])))
                    else:
                        job['status'] = 'failed'
                    write_json(folder / 'task.json', job)
                    return job
                if job['operation'] in DRIVER_OPERATIONS:
                    try:
                        driver = self._driver_output(folder, job)
                    except (OSError, ValueError):
                        driver = None
                    if not isinstance(driver, dict):
                        driver = {}
                    if driver.get('still_running'):
                        job.update(waiting_for_exit=True, next_step='Close WindowMaker and poll again for rollback.')
                        self._incident(folder, job, 'wm.exe', None, 'outlived_driver')
                        return job
                    child = driver.get('exit_code')
                    if type(child) is not int or child != 0 or driver.get('crashed'):
                        self._incident(folder, job, 'wm.exe', child, 'driver_child_failure')
                        job.update(status='rolled_back', failed_copy=self._roll_back(folder, self.copy(job['copy_id'])),
                                   error='Driver or WindowMaker exit was unsuccessful. Restored the verified backup.')
                        write_json(folder / 'task.json', job)
                        return job
                    if 'report_exit' in driver and (type(driver['report_exit']) is not int or driver['report_exit']):
                        self._incident(folder, job, 'wm.exe', driver['report_exit'], 'report_exit_failure')
                if job['operation'] in ('window_report', 'window_changes'):
                    return self.finish_windowmaker(folder, job)
                if job['operation'] == 'script_changes':
                    return self.finish_scripts(folder, job)
                if job['operation'] == 'object_changes':
                    return self.finish_objects(folder, job)
                if job['operation'] == 'load_tags' and job.get('reading_baseline'):
                    return self._start_checked_load(folder, job)
                dumping = job['operation'] == 'export_tags' or job['status'] == 'verifying'
                if dumping:
                    # DBDump's exit code is not a success signal (observed: 1 on success, 0 on
                    # failure). Only a freshly written, parseable dump counts as success.
                    dump = folder / 'tags.csv'
                    try:
                        data = parse_dump(dump) if dump.is_file() else None
                    except (ValueError, OSError, csv.Error) as exc:
                        data, job['error'] = None, f'Unreadable DBDump output: {exc}'
                    if data is None:
                        reason = job.get('error', 'DBDump produced no tag export; check the vendor log (SMC Logger)')
                        if job['operation'] == 'load_tags' and (folder / 'backup').is_dir():
                            target = self.copy(job['copy_id'])
                            job.update(status='rolled_back', failed_copy=self._roll_back(folder, target),
                                       error=f'{reason}; the working copy was restored from backup.')
                        else:
                            job['status'] = 'failed'
                            job['error'] = reason
                        write_json(folder / 'task.json', job)
                        return job
                elif code != DBLOAD_SUCCESS:
                    if job['operation'] == 'load_tags' and (folder / 'backup').is_dir():
                        target = self.copy(job['copy_id'])
                        job.update(status='rolled_back', failed_copy=self._roll_back(folder, target),
                                   error='DBLoad reported failure; the working copy was restored from backup. '
                                         'Check the vendor log (SMC Logger).')
                    else:
                        job['status'] = 'failed'
                        job['error'] = 'DBLoad reported failure; check the vendor log (SMC Logger)'
                    write_json(folder / 'task.json', job)
                    return job
                if job['operation'] == 'load_tags' and job['status'] == 'running':
                    target = self.copy(job['copy_id'])
                    try:
                        check_native_project(target)
                        require_native_ready()
                        require_pinned_application(target)
                        process = launch(*self._dbdump(target, folder), target, job['allow_elevation'])
                    except Exception as exc:
                        self.processes.pop(identity, None)
                        if (folder / 'backup').is_dir():
                            job.update(status='rolled_back', failed_copy=self._roll_back(folder, target),
                                       error=f'Could not launch verifying DBDump ({exc}); the working copy was restored from backup.')
                        else:
                            job.update(status='failed', error=f'Could not launch verifying DBDump: {exc}')
                        write_json(folder / 'task.json', job)
                        return job
                    self.processes[identity] = process
                    job.update(status='verifying', pid=process.pid)
                elif job['operation'] in ('export_tags', 'load_tags'):
                    job['sections'] = {k: len(v['records']) for k, v in data.items()}
                    job['tags_sha256'] = hashlib.sha256(dump.read_bytes()).hexdigest()
                    job['tagname_x_sha256'] = self._tagname_x_sha256(self.copy(job['copy_id']))
                    job['export_tree_sha256'] = tree_digest(self.copy(job['copy_id']))
                    job['status'] = 'exported'
                    if job['operation'] == 'load_tags':
                        try:
                            differences = self._verify_loaded_dictionary(folder, job, data)
                        except (OSError, ValueError, KeyError, csv.Error) as exc:
                            differences = [{'problem': f'Cannot verify complete dictionary: {exc}'}]
                        if differences:
                            if (folder / 'backup').is_dir():
                                target = self.copy(job['copy_id'])
                                job.update(status='rolled_back', reason='verification_mismatch',
                                           differences=differences, failed_copy=self._roll_back(folder, target),
                                           error='Loaded tag values did not match the plan; the working copy was restored from backup.')
                            else:
                                job.update(status='verification_mismatch', differences=differences)
                        else:
                            job.update(status='verified', differences=[])
                else:
                    # TEST has no roundtrip confirmation of every semantic rule.
                    job['status'] = 'test_process_completed'
                    job['note'] = 'DBLoad TEST accepted the file; it does not prove every row is valid. Review vendor diagnostics.'
                write_json(folder / 'task.json', job)
            return job

    def _task_snapshot(self, identity: str) -> dict:
        """Reading an artifact must never poll a process or advance recovery."""
        folder = self.ws.folder('tasks', identity)
        return self._read_task(folder)

    def tag_records(self, identity, section=None, query='', offset=0, limit=50):
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError('Invalid pagination')
        task = self._task_snapshot(identity)
        if task['operation'] not in ('export_tags', 'load_tags') or task['status'] not in ('exported', 'verified'):
            raise ValueError('An exported tag dictionary is required')
        dump = self.ws.checked_path(self.ws.folder('tasks', identity) / 'tags.csv')
        if task.get('tags_sha256') != hashlib.sha256(dump.read_bytes()).hexdigest():
            raise ValueError('Export changed. Export the tag dictionary again')
        data = parse_dump(dump)
        if section and section not in data:
            raise ValueError('Unknown section')
        records = [{'section': k, **r} for k, group in data.items() for r in group['records']
                   if (section is None or section == k) and query.casefold() in r['Name'].casefold()]
        return {'schema': {k: v['fields'] for k, v in data.items() if section is None or k == section},
                'total': len(records), 'records': records[offset:offset+limit],
                'next_offset': offset+limit if offset+limit < len(records) else None}

    def prepare_patch(self, export_task_id, changes):
        task = self._task_snapshot(export_task_id)
        if task['operation'] not in ('export_tags', 'load_tags') or task['status'] not in ('exported', 'verified'):
            raise ValueError('Export the tag dictionary first')
        dump_path = self.ws.folder('tasks', export_task_id) / 'tags.csv'
        encoding = detect_encoding(dump_path.read_bytes())
        data = parse_dump(dump_path)
        target = self.copy(task['copy_id'])
        before = tree_digest(target)
        if (task.get('tags_sha256') != hashlib.sha256(dump_path.read_bytes()).hexdigest()
                or task.get('tagname_x_sha256') != self._tagname_x_sha256(target)):
            raise ValueError('Tag dictionary changed or export predates integrity checks; export again')
        raw, review = make_patch(data, changes, encoding=encoding)
        identity = new_id()
        folder = self.ws.folder('patches', identity)
        folder.mkdir(parents=True)
        (folder / 'changes.csv').write_bytes(raw)
        result = {'patch_id': identity, 'copy_id': task['copy_id'], 'export_task_id': export_task_id,
                  'changes': changes, 'review': review, 'csv_path': str(folder / 'changes.csv'),
                  'tags_sha256': task['tags_sha256'],
                  'native_export': task.get('execution_mode') != 'offline' and task.get('export_tree_sha256') == before}
        self._save_patch(folder, result, before)
        return result

    def settings(self, copy_id, changes=None):
        with self.ws.exclusive() if changes else self.ws.mutex:
            target = self.copy(copy_id)
            path = target / 'INTOUCH.INI'
            if changes:
                self.idle(native=False)
                self._require_settled(copy_id)
                if (target / 'appedit.lok').exists():
                    raise ValueError('Working copy is being edited')
                before = tree_digest(target)
            original = path.read_bytes()
            section_items = _intouch_settings(original).items()
            config_by_cf = {k.casefold(): k for k in CONFIG}
            if not changes:
                current = {}
                for k, v in section_items:
                    canonical = config_by_cf.get(k.casefold())
                    if canonical is not None:
                        current[canonical] = v
                return {'settings': current, 'editable_ranges': CONFIG,
                        'not_set': sorted(k for k in CONFIG if k not in current)}
            existing_cf = {k.casefold(): v for k, v in section_items}
            diff = {}
            for key, value in changes.items():
                if key not in CONFIG or isinstance(value, bool) or not isinstance(value, int) or not CONFIG[key][0] <= value <= CONFIG[key][1]:
                    raise ValueError(f'Unsupported setting or out-of-range value: {key}')
                diff[key] = {'before': existing_cf.get(key.casefold()), 'after': str(value)}
            # Replace only selected existing lines in [InTouch] (case-insensitively), preserving all other text.
            lines = decode_text(original).splitlines(keepends=True)
            active = False
            found_section = False
            changes_cf = {k.casefold(): (k, v) for k, v in changes.items()}
            pending = dict(changes_cf)
            output = []
            for line in lines:
                stripped = line.strip()
                if stripped.startswith('['):
                    if active:
                        if output and not output[-1].endswith(('\n', '\r')):
                            output.append('\r\n')
                        output.extend(f'{canon}={val}\r\n' for canon, val in pending.values())
                        pending.clear()
                    active = stripped.casefold() == '[intouch]'
                    found_section = found_section or active
                    output.append(line)
                    continue
                if active and '=' in line:
                    key_cf = line.split('=', 1)[0].strip().casefold()
                    if key_cf in changes_cf:
                        canon, val = changes_cf[key_cf]
                        if key_cf in pending:
                            output.append(f'{canon}={val}\r\n')
                            pending.pop(key_cf)
                        continue
                output.append(line)
            if active:
                if output and not output[-1].endswith(('\n', '\r')):
                    output.append('\r\n')
                output.extend(f'{canon}={val}\r\n' for canon, val in pending.values())
                pending.clear()
            if not found_section or pending:
                raise ValueError('InTouch section not found')
            encoding = detect_encoding(original)
            updated = encode_text(''.join(output), encoding)
            info = {'kind': 'configuration', 'before_sha256': before,
                    'review': [{'setting': k, **v} for k, v in diff.items()],
                    'expected_files': {path.name: hashlib.sha256(updated).hexdigest()}}

            def apply_settings(candidate: Path, folder: Path, _ctx: dict):
                staged = candidate / path.name
                if staged.read_bytes() != original:
                    raise ValueError('Configuration changed during preparation')
                atomic_write_bytes(staged, updated)
                actual = {k.casefold(): v for k, v in ini_section(candidate).items()}
                expected = {**existing_cf, **{k.casefold(): str(v) for k, v in changes.items()}}
                if staged.read_bytes() != updated or actual != expected:
                    return ['Configuration verification failed'], {}, {'problems': ['Configuration mismatch']}
                return [], {'changes': diff, 'backup': str(folder / 'backup' / path.name),
                            'original_project_modified': False}, {}

            return self._run_offline_transaction(
                copy_id=copy_id, target=target, operation='configuration_changes', label='Configuration update',
                patch=None, info=info, validate=dict, apply_and_verify=apply_settings,
            )

    # ------------------------------------------------------------------ windows

    @staticmethod
    def _report_command_bytes(folder: Path) -> bytes:
        report = folder / 'report'
        return wnd.command_file(folder / 'commands.log', [
            '.PRINTAPPLICATIONINFORMATION', '.OUTPUTTARGET=TextFile',
            f'.OUTPUTTARGETNAME={report / "appinfo.txt"}', '.GO',
            '.CROSSREFERENCE', '.SEARCHFOR=TagName', '.REFERENCETYPE=ByTagName',
            f'.OUTPUTFILE={folder / "crossref.csv"}', '.GO'])

    @staticmethod
    def report_commands(folder: Path):
        report = folder / 'report'
        report.mkdir()
        (folder / 'commands.txt').write_bytes(Engineering._report_command_bytes(folder))

    def _native_report_titles(self, folder: Path, job: dict) -> list[str]:
        native_report.check_exit(job.get('exit_code'))
        target = self.copy(job['copy_id'])
        if (target / 'appedit.lok').exists():
            raise ValueError('WindowMaker left an edit lock after the report. Inspect the working copy before retrying.')
        expected = None
        if (target / 'ww_wdws.ndx').is_file():
            entries, _, _ = winfiles.read_index_file(target, strict=True)
            expected = [title for _, title in entries]
        report = self.ws.checked_path(folder / 'report')
        pages = native_report.verify_output(report, expected)
        if job.get('window_digest') != objs.window_digest(target):
            raise ValueError('Working copy windows changed during native report export')
        job['report_sha256'] = tree_digest(report)
        job['native_verification'] = dict(pages=len(pages), pngs=len(pages),
                                          exit_confirmed=job.get('exit_code') == 0)
        return list(pages)

    def _native_plan(self, job: dict) -> dict:
        path = self.ws.folder('patches', job['patch_id']) / 'patch.json'
        info = read_json(self.ws.checked_path(path))
        if (info.get('patch_id') != job['patch_id'] or info.get('copy_id') != job['copy_id']
                or self._patch_digest(info) != job.get('tested_sha256')
                or info.get('integrity_sha256') != job.get('tested_sha256')):
            raise ValueError('Cannot verify the original native change plan')
        return info

    def _verify_native_windows(self, folder: Path, job: dict, target: Path) -> None:
        if job.get('exit_code') != 0:
            raise ValueError(f"WindowMaker did not exit successfully: {job.get('exit_code')}")
        if (target / 'appedit.lok').exists():
            raise ValueError('WindowMaker left an edit lock')
        plan = self._native_plan(job)
        backup = folder / 'backup'
        if window_titles(target) != plan['expected']:
            raise ValueError('Window index differs from the reviewed plan')
        counts = self._checked_windows(target)
        numbers = {item['title']: item['number'] for item in read_window_index(target)}
        originals = {item['title']: item['number'] for item in read_window_index(backup)}
        touched = {step.get('window', '').casefold() for step in plan['changes'] if step.get('window')}
        for title, number in originals.items():
            if title.casefold() in touched:
                continue
            if (numbers.get(title) != number or winfiles.window_file_path(target, number).read_bytes()
                    != winfiles.window_file_path(backup, number).read_bytes()):
                raise ValueError(f'Unrelated window {title!r} changed during native import')
        for step in plan['review']:
            if step['action'] not in ('create', 'replace'):
                continue
            title = step['result_title']
            if counts.get(title) != step['objects']:
                raise ValueError(f'Wrong object_count for {title!r}')
            path = winfiles.window_file_path(target, numbers[title])
            if title in originals and path.read_bytes() == winfiles.window_file_path(backup, originals[title]).read_bytes():
                raise ValueError(f'Cannot confirm replacement of unchanged window {title!r}')
            sid = step['screen_id']
            screen = self.ws.load(sid)
            if self._patch_digest(screen.model_dump(mode='json')) != plan['screen_sha256'][sid]:
                raise ValueError('Screen changed during native execution')
            header = binscripts.window_header(path)
            if header.get('background') != screen.background.upper():
                raise ValueError(f'{title!r}: unexpected background after native import')
            fields = ('width', 'height', 'window_type', 'comment', 'on_show', 'on_hide', 'while_showing')
            for key in fields:
                if normalized(header.get(key)) != normalized(getattr(screen, key)):
                    raise ValueError(f'{title!r}: unexpected {key} after native import')
            if screen.while_showing and header.get('while_showing_ms') != screen.script_frequency_ms:
                raise ValueError(f'{title!r}: unexpected timer after native import')

    def finish_windowmaker(self, folder: Path, job: dict) -> dict:
        log = folder / 'commands.log'
        if log.is_file():
            job['log_tail'] = decode_text(log.read_bytes(), errors='replace')[-8000:]
        if job['operation'] == 'window_report':
            try:
                job.update(status='exported', windows=self._native_report_titles(folder, job))
            except (OSError, ValueError) as exc:
                job.update(status='failed', error=str(exc))
        else:
            target = self.copy(job['copy_id'])
            try:
                self._verify_native_windows(folder, job, target)
            except (ValueError, OSError, KeyError) as exc:
                job['verification_error'] = str(exc)
                failed = self._roll_back(folder, target)
                job.update(status='rolled_back', failed_copy=failed,
                           error=f'WindowMaker verification failed ({exc}). Restored the verified backup.')
            else:
                job['status'] = 'verified'
                created_windows = [r['result_title'] for r in job.get('review', []) if r['action'] in ('create', 'replace')]
                if created_windows:
                    # The XML import silently drops an object whose link expression does not resolve.
                    job['next_step'] = ('Run export_window_report and check that object_count of '
                                        f'{created_windows} equals the objects in the review.')
        write_json(folder / 'task.json', job)
        return job

    @staticmethod
    def _check_script_navigation(target: Path, edits: list[dict]) -> list[str]:
        sources = []
        for edit in edits:
            if edit.get('action', 'set_body') not in ('set_body', 'create', 'set_action_script'):
                continue
            slots = edit.get('slots') or edit.get('scripts') or {}
            if isinstance(slots, dict):
                sources.extend(slots.values())
            for key in {'script', 'body', 'text', *scriptfiles.SCRIPT_BODY_SLOTS.get(edit.get('kind'), ())}:
                if key in edit:
                    sources.append(edit[key])
        return xrefs.check_navigation((s for s in sources if isinstance(s, str)),
                                      (e['title'] for e in read_window_index(target)))

    def prepare_script_patch(self, copy_id: str, edits: list[dict]) -> dict:
        target = self.copy(copy_id)
        before = tree_digest(target)
        snapshot = script_snapshot(target)
        tag_by_name = self._load_tag_by_name(target)
        has_tagname_x = tag_by_name is not None
        mode, fallback_reason = scriptfiles.classify_script_edits_with_reason(
            edits,
            has_tagname_x=has_tagname_x,
            tag_by_name=tag_by_name,
            snapshot=snapshot,
        )
        if mode == 'offline':
            before_files = scriptfiles.standalone_script_hashes(target)
            planned = scriptfiles.plan_offline(
                target,
                edits,
                tag_by_name=tag_by_name,
                snapshot=snapshot,
            )
            identity = new_id()
            folder = self.ws.folder('patches', identity)
            folder.mkdir(parents=True)
            uses_tagdb = bool(planned.get('uses_tagdb'))
            result = {
                'patch_id': identity,
                'kind': 'scripts',
                'copy_id': copy_id,
                'execution_mode': 'offline',
                'ops': planned['ops'],
                'review': planned['review'],
                'warnings': planned['warnings'] + self._check_script_navigation(target, planned['ops']),
                'snapshot': snapshot,
                'expected': planned['expected'],
                'before_files': before_files,
                'expected_files': planned['expected_files'],
                'uses_tagdb': uses_tagdb,
                'note': (
                    'Offline script change plan (set_body, create, update_metadata, delete, duplicate, '
                    'substitute_tags; supports application, condition, data_change, key, parameterless '
                    'quickfunction, and window header scripts via qscript + tagname.x). apply_script_changes '
                    'runs 100% offline across InTouch 2012 & 2017 without launching WindowMaker, backs up '
                    'the working copy first, verifies all scripts via binscripts.read_all and exact file '
                    'digests, and restores the backup byte-for-byte on any error or mismatch.'
                ),
            }
            if 'expected_window_files' in planned:
                win_by_cf = {p.name.casefold(): p for p in target.glob('win*.win') if p.is_file()}
                result['before_window_files'] = {
                    cf: hashlib.sha256(win_by_cf[cf].read_bytes()).hexdigest()
                    for cf in planned['expected_window_files']
                    if cf in win_by_cf
                }
                result['expected_window_files'] = planned['expected_window_files']
            if uses_tagdb:
                result['tagname_x_sha256'] = self._tagname_x_sha256(target)
            result['plan_sha256'] = self._script_plan_digest(result)
            self._save_patch(folder, result, before)
            return {
                k: v for k, v in result.items()
                if k not in (
                    'snapshot', 'expected', 'ops', 'before_files', 'expected_files',
                    'before_window_files', 'expected_window_files',
                    'plan_sha256', 'tagname_x_sha256', 'uses_tagdb',
                )
            }

        driver, review, expected = plan_script_edits(snapshot, edits)
        navigation_warnings = self._check_script_navigation(target, edits)
        identity = new_id()
        folder = self.ws.folder('patches', identity)
        folder.mkdir(parents=True)
        result = {'patch_id': identity, 'kind': 'scripts', 'copy_id': copy_id, 'execution_mode': 'windowmaker',
                  'edits': driver, 'review': review, 'snapshot': snapshot, 'expected': expected,
                  'warnings': navigation_warnings,
                  'note': 'WindowMaker will open on the desktop and compile each script in its own editor. '
                          'Every other script must stay identical or the copy is restored.'}
        if fallback_reason:
            result['offline_fallback_reason'] = fallback_reason
        self._save_patch(folder, result, before)
        return {k: v for k, v in result.items() if k not in ('snapshot', 'expected', 'edits')}

    def finish_scripts(self, folder: Path, job: dict) -> dict:
        target = self.copy(job['copy_id'])
        info = self._native_plan(job)
        driver = job['driver']
        problems = []
        if driver is None:
            problems.append('The UI driver produced no result (was the UAC prompt declined?)')
        else:
            if driver.get('error'):
                problems.append(driver['error'].strip().splitlines()[-1])
            failed = [e for e in driver['edits'] if e['status'] != 'saved']
            problems += [f'edit {e["id"]}: {e.get("error")} {e.get("popups") or ""}'.strip() for e in failed]
            if len(driver['edits']) != len(info['edits']):
                problems.append('Not every edit was attempted')
        differences = []
        if not problems:
            try:
                actual = comparable_scripts(script_snapshot(target))
            except ValueError as exc:
                actual = None
                problems.append(str(exc))
            expected = comparable_scripts(info['expected'])
            if actual is not None and actual != expected:
                for kind in expected:
                    exp, act = expected[kind], actual.get(kind)
                    if exp != act:
                        differences.append({'kind': kind, 'expected': exp, 'actual': act})
                problems.append('Saved scripts differ from the plan')
        if problems:
            # All or nothing: never leave a partially edited copy.
            job.update(status='rolled_back', problems=problems, differences=differences[:5],
                       failed_copy=self._roll_back(folder, target),
                       error='The working copy was restored from backup; nothing was changed.')
        else:
            job['status'] = 'verified'
        write_json(folder / 'task.json', job)
        return job

    def prepare_window_patch(self, copy_id: str, changes: list[dict]) -> dict:
        target = self.copy(copy_id)
        before = tree_digest(target)
        index_entries = read_window_index(target)
        dependencies = winobjects.WindowDependencies.read(target, {e['number']: e['title'] for e in index_entries})
        self._checked_windows(target, dependencies=dependencies)
        existing = sorted((entry['title'] for entry in index_entries), key=str.casefold)
        window_numbers = {entry['title']: entry['number'] for entry in index_entries}
        identity = new_id()
        folder = self.ws.folder('patches', identity)
        screens = {}
        if isinstance(changes, list):
            for change in changes:
                screen_id = change.get('screen_id') if isinstance(change, dict) else None
                if screen_id and screen_id not in screens:
                    screens[screen_id] = (self.ws.load(screen_id), folder / f'{screen_id}.xml')
        if screens:
            winbuilder.resolve_format(project_meta.detect_project_release(target))
        tag_by_name = self._load_tag_by_name(target) if screens else None
        offline_screens: set[str] = set()
        offline_create_reasons: dict[str, list[str]] = {}
        for sid, (sc, _) in screens.items():
            can_build, reasons = winbuilder.can_build_screen_offline(
                sc,
                tag_by_name=tag_by_name,
                window_numbers=window_numbers,
            )
            if can_build:
                offline_screens.add(sid)
            else:
                offline_create_reasons[sid] = reasons
        planned = wnd.plan_changes(existing, changes, screens, offline_screens=offline_screens)
        mode = planned['execution_mode']
        cross_files = dependencies.plan(planned['changes'], {sid: sc for sid, (sc, _) in screens.items()},
                                        offline=mode == 'offline')
        if mode == 'windowmaker':
            check_command_path(folder)
        delete_titles = [c['window'] for c in planned['changes'] if c['action'] == 'delete'
                         or (c['action'] == 'replace' and
                             c['window'].casefold() != screens[c['screen_id']][0].title.casefold())]
        rename_map = {c['window']: c['new_name'] for c in planned['changes'] if c['action'] == 'rename'}
        impact = xrefs.check_window_impact(target, delete_titles=delete_titles, rename_map=rename_map)
        warnings = list(impact['warnings'])
        for sc, _ in screens.values():
            scripts = [sc.on_show, sc.while_showing, sc.on_hide, *(obj.on_left_up for obj in sc.objects)]
            warnings.extend(xrefs.check_navigation(scripts, planned['expected']))
        galaxy_repo = parse_galaxy_repository(target)
        repo_name = galaxy_repo.get('repository_name') if galaxy_repo else None
        for sid, reasons in offline_create_reasons.items():
            sc = screens[sid][0]
            sc_title = sc.title
            warnings.append(
                f'Screen {sc_title!r} ({sid}) requires WindowMaker because it uses unsupported/uncompiled links or scripts: '
                + '; '.join(reasons)
            )
            sym_refs = sc.archestra_symbols()
            if sym_refs and repo_name:
                warnings.append(
                    f'Modern/Galaxy app warning: Screen {sc_title!r} embeds ArchestrA symbol(s) {sym_refs} '
                    f'into a working copy referencing RepositoryName={repo_name!r}. Native WindowMaker XML '
                    'import is blocked because this copy may share the Galaxy repository. '
                    'Copy a template instance offline via copy_object.'
                )
        folder.mkdir(parents=True)
        digests = {}
        for screen, xml in screens.values():
            data = window_xml(screen)
            xml.write_bytes(data)
            digests[xml.name] = hashlib.sha256(data).hexdigest()
        commands = planned['commands'] if mode == 'windowmaker' else []
        note = (
            'Offline window change plan (graphic, linked, and scripted create/replace via qscript + tagname.x, '
            'plus delete, rename, duplicate, update_properties). apply_window_changes runs 100% offline across '
            'InTouch 2012 & 2017 without launching WindowMaker, backs up the working copy first, and verifies '
            'the resulting window index and .win headers automatically.'
            if mode == 'offline'
            else 'A replacement deletes the saved window and imports the screen XML in its place; '
                 'only what the screen spec contains survives.'
        )
        result = {
            'patch_id': identity,
            'kind': 'windows',
            'copy_id': copy_id,
            'execution_mode': mode,
            'changes': planned['changes'],
            'existing': existing,
            'expected': planned['expected'],
            'review': planned['review'],
            'commands': commands,
            'xml_sha256': digests,
            'screen_sha256': {sid: self._patch_digest(sc.model_dump(mode='json')) for sid, (sc, _) in screens.items()},
            **cross_files,
            'impact': impact,
            'warnings': warnings,
            'offline_create_reasons': offline_create_reasons,
            'note': note,
        }
        if mode == 'offline' and any(self._screen_uses_tagdb(screens[sid][0]) for sid in offline_screens):
            result['tagname_x_sha256'] = self._tagname_x_sha256(target)
        result['changes_sha256'] = self._window_plan_digest(result)
        self._save_patch(folder, result, before)
        return {k: v for k, v in result.items() if k != 'tagname_x_sha256'}

    def window_report(self, task_id: str, window: str | None = None, offset: int = 0,
                      limit: int = 100, include_raw: bool = False) -> dict:
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError('Invalid pagination')
        task = self._task_snapshot(task_id)
        if (task.get('operation'), task['status']) not in REPORTS | {('window_report', 'partial')}:
            raise ValueError('A completed window report task (or verified object change) is required')
        report = self.ws.folder('tasks', task_id) / 'report'
        files = wnd.report_windows((report / 'appinfo.txt').read_bytes())
        if window is None:
            windows_out = []
            for t, f in files.items():
                stem = Path(f).stem
                png = report / f'{stem}.png'
                entry = {'title': t, 'png_path': str(png) if png.is_file() else None}
                svg = report / f'{stem}.svg'
                if svg.is_file():
                    entry['svg_path'] = str(svg)
                windows_out.append(entry)
            crossref = report.parent / 'crossref.csv'
            result = {
                'windows': windows_out,
                'crossref_csv': str(crossref) if crossref.is_file() else None,
            }
            if 'preflight' in task:
                result['preflight'] = task['preflight']
            if task['status'] == 'partial':
                result.update(status='partial', errors=task['errors'])
            if task.get('execution_mode') == 'offline':
                result['execution_mode'] = 'offline'
                if (report / 'report.json').is_file():
                    result['report_json'] = str(report / 'report.json')
            return result
        title = next((t for t in files if t.casefold() == window.casefold()), None)
        if title is None:
            raise ValueError(f'Window not in report: {window}')
        page = (report / files[title]).resolve()
        if not page.is_relative_to(report.resolve()) or not page.is_file():
            raise ValueError('Report file outside the task folder')
        parsed = wnd.parse_report(page.read_bytes())
        objects = parsed['objects']
        if not include_raw:
            objects = [{k: v for k, v in o.items() if k != 'raw'} for o in objects]
        report_json_path = report / 'report.json'
        if report_json_path.is_file():
            try:
                detail = self.ws.checked_path(page.with_suffix('.json'))
                if detail.is_file() and detail != report_json_path:
                    rj_win = read_json(detail)
                    if rj_win.get('index_title') != title:
                        raise ValueError('Wrong report detail')
                else:
                    # Legacy reports embedded all object trees inside report.json.
                    by_title = read_json(report_json_path).get('windows_by_title') or {}
                    rj_win = by_title.get(title) or next(
                        (w for k, w in by_title.items() if k.casefold() == title.casefold()), None)
                rj_objs = rj_win.get('objects') if isinstance(rj_win, dict) else None
                if isinstance(rj_objs, list) and len(rj_objs) == len(objects):
                    for obj_out, rj_obj in zip(objects, rj_objs):
                        if not isinstance(rj_obj, dict):
                            continue
                        for key in ('archestra', 'trend', 'wizard', 'activex', 'control_kind'):
                            if rj_obj.get(key) is not None:
                                obj_out[key] = rj_obj[key]
                        children = rj_obj.get('children')
                        if rj_obj.get('wizard') is not None and isinstance(children, list):
                            for key in ('trend', 'activex', 'control_kind'):
                                if obj_out.get(key) is None:
                                    matches = [
                                        child[key]
                                        for child in children
                                        if isinstance(child, dict) and child.get(key) is not None
                                    ]
                                    if len(matches) == 1:
                                        obj_out[key] = matches[0]
            except (OSError, ValueError):
                pass
        png = page.with_suffix('.png')
        svg = page.with_suffix('.svg')
        objects = [{'index': i, **o} for i, o in enumerate(objects)]
        result = {'title': title, 'window_scripts': parsed['window_scripts'], 'tags': parsed['tags'],
                  'object_count': len(objects), 'objects': objects[offset:offset + limit],
                  'next_offset': offset + limit if offset + limit < len(objects) else None,
                  'png_path': str(png) if png.is_file() else None,
                  'note': ('Offline binary .win report with approximate SVG preview.'
                           if svg.is_file() and not png.is_file()
                           else 'The PNG is rendered by WindowMaker itself during the print export.')}
        if svg.is_file():
            result['svg_path'] = str(svg)
        if task['status'] == 'partial':
            result.update(status='partial', errors=task['errors'])
        if task.get('execution_mode') == 'offline':
            result['execution_mode'] = 'offline'
        return result

    # ------------------------------------------------------------------ objects

    def _verified_report_folder(self, task_id: str) -> Path:
        task = self._task_snapshot(task_id)
        report = self.ws.checked_path(self.ws.folder('tasks', task_id) / 'report')
        if task.get('report_sha256') and task['report_sha256'] != tree_digest(report):
            raise ValueError('The report files changed after verification. Export a new window report.')
        return report

    def prepare_object_patch(self, copy_id: str, report_task_id: str, changes: list[dict]) -> dict:
        target = self.copy(copy_id)
        before = tree_digest(target)
        task = self._task_snapshot(report_task_id)
        if (task.get('operation'), task['status']) not in REPORTS:
            raise ValueError('Export a window report of the working copy first (export_window_report)')
        if task['copy_id'] != copy_id:
            raise ValueError('The window report belongs to another working copy')
        digest = objs.window_digest(target)
        if task.get('window_digest') != digest:
            raise ValueError('The working copy windows changed after this report (or the report predates this check); '
                             'export a new window report and prepare again')
        pages = objs.report_pages(self._verified_report_folder(report_task_id))
        names = set()
        if isinstance(changes, list):
            for c in changes:
                if not isinstance(c, dict):
                    continue
                if c.get('window'):
                    names.add(str(c['window']).casefold())
                if c.get('source_window'):
                    names.add(str(c['source_window']).casefold())
        indexed_win_files = {
            entry['title'].casefold(): winfiles.window_file_path(target, entry['number'])
            for entry in read_window_index(target)
        }
        has_win_files = bool(names) and all(
            name in indexed_win_files and indexed_win_files[name].is_file() for name in names
        )
        tag_by_name = self._load_tag_by_name(target)
        has_tagname_x = tag_by_name is not None
        mode = objs.classify_execution_mode(
            changes,
            has_win_files=has_win_files,
            has_tagname_x=has_tagname_x,
            tag_by_name=tag_by_name,
        )
        navigation_warnings = self._check_script_navigation(target, changes)

        if mode == 'offline':
            self._checked_windows(target)
            report_titles = {t.casefold() for t in pages}
            for number, change in enumerate(changes):
                if str(change.get('window', '')).casefold() not in report_titles:
                    raise ValueError(f'Change {number}: window {change.get("window")!r} is not in the report')
                if change.get('action') == 'copy_object':
                    if str(change.get('source_window', '')).casefold() not in report_titles:
                        raise ValueError(
                            f'Change {number}: source_window {change.get("source_window")!r} is not in the report'
                        )
            planned = objs.plan_offline(target, changes, tag_by_name=tag_by_name)
            identity = new_id()
            folder = self.ws.folder('patches', identity)
            folder.mkdir(parents=True)
            uses_tagdb = bool(planned.get('uses_tagdb'))
            result = {
                'patch_id': identity,
                'kind': 'objects',
                'copy_id': copy_id,
                'report_task_id': report_task_id,
                'execution_mode': 'offline',
                'window_digest': digest,
                'changes': changes,
                'review': planned['review'],
                'warnings': planned.get('warnings', []) + navigation_warnings,
                'offline_windows': planned['windows'],
                'expected': planned['expected'],
                'snapshot': script_snapshot(target),
                'uses_tagdb': uses_tagdb,
                'note': (
                    'Offline lossless object change plan (delete_object, substitute_strings, '
                    'move_resize_object, style_object, duplicate_object, set_tooltip, '
                    'set_archestra_properties, copy_object, set_trend_pens, substitute_tags, '
                    'set_link_expression, set_action_script). apply_object_changes runs 100% offline '
                    'across InTouch 2012 & 2017 without launching WindowMaker, backs up the working '
                    'copy first, re-parses every edited .win file (and MappingTable.aaMap when touched) '
                    'to verify, and restores the backup automatically on any error or mismatch.'
                ),
            }
            if uses_tagdb:
                result['tagname_x_sha256'] = self._tagname_x_sha256(target)
            if 'mapping_before_sha256' in planned:
                result['mapping_before_sha256'] = planned['mapping_before_sha256']
                result['mapping_expected_sha256'] = planned['mapping_expected_sha256']
                result['mapping_updates'] = planned['mapping_updates']
                result['mapping_changed'] = planned['mapping_changed']
            result['plan_sha256'] = self._object_plan_digest(result)
            self._save_patch(folder, result, before)
            return {
                k: v for k, v in result.items()
                if k not in (
                    'offline_windows', 'expected', 'snapshot', 'window_digest',
                    'plan_sha256', 'tagname_x_sha256', 'uses_tagdb',
                    'mapping_before_sha256', 'mapping_expected_sha256', 'mapping_updates',
                )
            }

        parsed = {t: wnd.parse_report(p.read_bytes()) for t, p in pages.items() if t.casefold() in names}
        driver, review, expected = objs.plan(parsed, changes)
        identity = new_id()
        folder = self.ws.folder('patches', identity)
        folder.mkdir(parents=True)
        result = {'patch_id': identity, 'kind': 'objects', 'copy_id': copy_id, 'report_task_id': report_task_id,
                  'execution_mode': 'windowmaker', 'window_digest': digest, 'changes': changes, 'review': review,
                  'driver': driver, 'expected': expected, 'snapshot': script_snapshot(target),
                  'warnings': navigation_warnings,
                  'note': 'WindowMaker will open on the desktop, select each object by clicking it, check the '
                          'selection against the report and edit it in its own dialogs. A new report is then '
                          'exported: every object that was not targeted must be identical, or the copy is restored.'}
        self._save_patch(folder, result, before)
        return {k: v for k, v in result.items() if k not in ('driver', 'expected', 'snapshot', 'window_digest')}

    def finish_objects(self, folder: Path, job: dict) -> dict:
        target = self.copy(job['copy_id'])
        info = self._native_plan(job)
        driver = job['driver']
        problems, differences, after = [], [], {}
        if driver is None:
            problems.append('The UI driver produced no result (was the UAC prompt declined?)')
        else:
            if driver.get('error'):
                problems.append(driver['error'].strip().splitlines()[-1])
            outcomes = driver.get('objects', [])
            problems += [f'change {o["id"]}: {o.get("error")} {o.get("popups") or ""}'.strip()
                         for o in outcomes if o['status'] != 'applied']
            if sum(o['status'] == 'applied' for o in outcomes) != sum(len(g['ops']) for g in info['driver']):
                problems.append('Not every change was applied')
            if driver.get('save_popups'):
                problems.append(f'Saving reported: {driver["save_popups"]}')
        if not problems:
            try:
                before = objs.report_pages(self._verified_report_folder(info['report_task_id']))
                native_report.check_exit(driver.get('report_exit'))
                native_report.verify_output(self.ws.checked_path(folder / 'report'), list(before))
                after = objs.report_pages(folder / 'report')
                differences, job['details'] = objs.verify(info['expected'], before, after)
                if differences:
                    problems.append('The window report after the edit differs from the plan')
                if comparable_scripts(script_snapshot(target)) != comparable_scripts(info['snapshot']):
                    problems.append('Scripts outside the edited objects changed')
            except (ValueError, OSError) as exc:
                problems.append(f'Could not verify with a new window report: {exc}')
        if problems:
            # All or nothing: never leave a partially edited copy.
            job.update(status='rolled_back', problems=problems, differences=differences[:10],
                       failed_copy=self._roll_back(folder, target),
                       error='The working copy was restored from backup; nothing was changed.')
        else:
            job['window_digest'] = objs.window_digest(target)
            job['status'] = 'verified'
            job['png_paths'] = {g['window']: str(after[g['window']].with_suffix('.png')) for g in info['driver']}
            job['report_sha256'] = tree_digest(folder / 'report')
        write_json(folder / 'task.json', job)
        return job

    # ------------------------------------------------------------------ screen resolution

    def window_resolutions(self, copy_id: str) -> dict:
        """Screen resolution every window of a working copy was last saved at (read from the .win files)."""
        target = self.copy(copy_id)
        windows = res.scan(target)
        screen = res.screen_size()
        return {'screen': screen, 'windows': windows,
                'not_at_screen_resolution': [w['window'] for w in windows if w.get('screen') not in (None, screen)]}

    @staticmethod
    def _untouched_windows(target: Path, review: list[dict]) -> dict[str, str]:
        """sha256 of every window file the conversion must not change."""
        converted = {r['file'].casefold() for r in review}
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(target.glob('win*.win')) if p.name.casefold() not in converted}

    def prepare_resolution_patch(
        self,
        copy_id: str,
        windows: list[str] | None = None,
        target_width: int | None = None,
        target_height: int | None = None,
    ) -> dict:
        target = self.copy(copy_id)
        before = tree_digest(target)
        self._checked_windows(target)
        if (target_width is None) != (target_height is None):
            raise ValueError('Specify both target_width and target_height, or omit both to use the current screen resolution')
        if target_width is not None and target_height is not None:
            if (isinstance(target_width, bool) or not isinstance(target_width, int) or target_width < 1
                    or isinstance(target_height, bool) or not isinstance(target_height, int) or target_height < 1):
                raise ValueError(
                    f'Invalid target resolution ({target_width!r}, {target_height!r}): '
                    'target_width and target_height must be positive integers'
                )
            screen = [target_width, target_height]
            explicit_target = True
        else:
            screen = res.screen_resolution()
            explicit_target = False
        review = res.plan(res.scan(target), screen, windows)
        if not review:
            if explicit_target:
                raise ValueError(f'Every selected window is already saved at target resolution {screen[0]}x{screen[1]}')
            raise ValueError(f'Every selected window is already saved at this screen resolution {screen[0]}x{screen[1]}')
        identity = new_id()
        folder = self.ws.folder('patches', identity)
        folder.mkdir(parents=True)
        result = {
            'patch_id': identity,
            'kind': 'resolution',
            'copy_id': copy_id,
            'execution_mode': 'offline',
            'screen': screen,
            'target': screen,
            'review': review,
            'titles': window_titles(target),
            'snapshot': script_snapshot(target),
            'untouched': self._untouched_windows(target, review),
            'expected_files': res.expected_hashes(target, review, screen),
            'note': (
                f'Offline resolution conversion plan to {screen[0]}x{screen[1]}. apply_resolution_changes runs '
                '100% offline without launching WindowMaker, rescales each listed .win file and updates '
                'vers_res.inf, verifies all converted and untouched windows, and restores the backup '
                'automatically on any error or mismatch.'
            ),
        }
        result['plan_sha256'] = self._resolution_plan_digest(result)
        self._save_patch(folder, result, before)
        return {
            k: v for k, v in result.items()
            if k not in ('titles', 'snapshot', 'untouched', 'plan_sha256', 'expected_files')
        }

    def _check_resolution_patch(self, target: Path, info: dict, *, check_screen_size: bool = False):
        if check_screen_size and res.screen_size() != info['screen']:
            raise ValueError('The screen resolution changed since preparation; prepare again')
        if window_titles(target) != info['titles'] or comparable_scripts(script_snapshot(target)) != comparable_scripts(info['snapshot']):
            raise ValueError('Working copy windows or scripts changed since preparation; prepare again')
        now = {w['window']: w for w in res.scan(target)}
        for item in info['review']:
            current = now.get(item['window'], {})
            if current.get('screen') != item['saved_at'] or current.get('size') != item['size_before']:
                raise ValueError(f'Window {item["window"]!r} changed since preparation; prepare again')
        if self._untouched_windows(target, info['review']) != info['untouched']:
            raise ValueError('Other windows changed since preparation; prepare again')

    # ------------------------------------------------------------------ housekeeping

    def list_copies(self) -> dict:
        """Working copies with their size, tasks and last outcome (newest first)."""
        root = self.ws.root / 'copies'
        errors = []
        tasks = self._tasks(errors=errors)
        copies, incomplete = [], []
        grouped = {}
        for task in tasks:
            grouped.setdefault(task['copy_id'], []).append(task)
        for folder in root.iterdir() if root.is_dir() else []:
            if not ID_PATTERN.fullmatch(folder.name):
                continue
            try:
                record = read_json(self.ws.checked_path(folder / 'copy.json'))
                if not isinstance(record, dict) or record.get('copy_id') != folder.name:
                    raise ValueError('Invalid copy identity')
                if not self.ws.checked_path(folder / 'app').is_dir():
                    raise ValueError('Missing copy directory. Check interrupted publications.')
            except (OSError, ValueError) as exc:
                incomplete.append({'copy_id': folder.name, 'path': str(folder), 'error': str(exc),
                                   'tasks': [{k: t[k] for k in ('task_id', 'status')}
                                             for t in grouped.get(folder.name, [])],
                                   'note': 'Preserved for inspection. Check pending tasks before retrying.'})
                continue
            own = grouped.get(folder.name, [])
            last = own[-1] if own else None
            copies.append({'copy_id': folder.name, 'source_project': record.get('source_project'),
                           'source_available': Path(record.get('source_project', '')).is_dir(),
                           'project_path': record.get('project_path'), 'created': timestamp(created(folder)),
                           'size_mb': megabytes(tree_size(folder)), 'tasks': len(own),
                           'tasks_size_mb': megabytes(sum(tree_size(t['folder']) for t in own)),
                           'last_task': {k: last.get(k) for k in ('task_id', 'operation', 'status')} if last else None,
                           '_created': created(folder)})
        copies.sort(key=lambda c: c['_created'], reverse=True)
        for entry in copies:
            del entry['_created']
        jobs = self.ws.root / 'jobs'
        screens = self.ws.root / 'screens'
        return {'copies': copies, 'task_errors': errors, 'incomplete_copies': incomplete,
                'free_mb': megabytes(shutil.disk_usage(self.ws.root).free),
                'retention': 'Backups are kept until explicit copy disposal. No automatic pruning.',
                'orphan_tasks': sum(1 for t in tasks if not (root / str(t.get('copy_id'))).is_dir()),
                'legacy_import_jobs': {'count': len(list(jobs.iterdir())) if jobs.is_dir() else 0,
                                       'size_mb': megabytes(tree_size(jobs)), 'path': str(jobs)},
                'screens': len(list(screens.iterdir())) if screens.is_dir() else 0,
                'workspace_size_mb': megabytes(tree_size(self.ws.root)),
                'note': 'Each task with a backup holds a full copy of the application. '
                        'discard_working_copy removes a copy with its tasks and patches.'}

    def discard_copy(self, copy_id: str) -> dict:
        """Delete a working copy with all of its tasks (backups included) and patches."""
        with self.ws.exclusive():
            self.idle(native=False)
            self._require_settled(copy_id)
            target = self.copy(copy_id)
            if (target / 'appedit.lok').exists():
                raise ValueError('The working copy has an edit lock; close WindowMaker first')
            folders = [self.ws.folder('copies', copy_id)]
            folders += [t['folder'] for t in self._tasks(copy_id)]
            patches = self.ws.checked_path(self.ws.root / 'patches')
            for folder in patches.iterdir() if patches.is_dir() else []:
                record = folder / 'patch.json'
                if ID_PATTERN.fullmatch(folder.name) and record.is_file() and read_json(record).get('copy_id') == copy_id:
                    folders.append(folder)
            for folder in folders:
                self.ws.checked_path(folder)
                if folder == self.ws.root or has_links(folder):
                    raise ValueError('Refusing to delete a redirected folder')
            freed = 0
            for folder in folders:
                freed += tree_size(folder)
                remove_tree(folder)
                if folder.parent == self.ws.root / 'tasks':
                    self._owners.pop(folder.name, None)
            for identity in [i for i, p in self.processes.items() if p.poll() is not None]:
                del self.processes[identity]
            return {'copy_id': copy_id, 'removed_folders': len(folders), 'freed_mb': megabytes(freed),
                    'original_project_modified': False}

    def restore_backup(self, task_id: str, expected_current_sha256: str | None = None) -> dict:
        """Put back the copy saved right before a task, undoing it. Newer changes must be undone first."""
        with self.ws.exclusive():
            self.idle(native=False)
            folder = self.ws.folder('tasks', task_id)
            job = self._read_task(folder)
            if job.get('rolled_back'):
                raise ValueError('The copy was already restored automatically or the staged edits were never published')
            if job['operation'] not in BACKUP_OPERATIONS or not (folder / 'backup').is_dir():
                raise ValueError('This task has no backup')
            if job['status'] == 'unknown_after_server_restart':
                self.ws.require_native()
                self.idle(native=True)
            elif job['status'] not in APPLIED:
                raise ValueError(f'Task status is {job["status"]!r}; only a verified, mismatched or failed change '
                                 'can be undone (a rolled back one was already restored automatically)')
            if job.get('binding_version') != 1 or not job.get('backup_sha256'):
                raise ValueError('Cannot verify backup identity or integrity. Keep the backup for manual recovery.')
            self._require_settled(job['copy_id'], undo=task_id)
            target = self.copy(job['copy_id'])
            if (target / 'appedit.lok').exists():
                raise ValueError('The working copy has an edit lock; close WindowMaker first')
            mine_order = _task_order_key(job, folder)
            mine_time = created(folder)
            later = [t for t in self._tasks(job['copy_id'])
                     if _task_order_key(t, t['folder']) > mine_order
                     and t['operation'] in BACKUP_OPERATIONS and t['status'] in APPLIED
                     and not t.get('rolled_back')]
            if later:
                raise ValueError('Newer changes were applied to this copy after this task; restore them first, newest '
                                 f'first: {[(t["task_id"], t["operation"]) for t in reversed(later)]}')
            replaced = self.ws.checked_path(folder / 'replaced_app')
            if replaced.exists():
                raise ValueError(f'{replaced} already exists; inspect and remove it first')
            current = {}
            digest = tree_digest(target, current)
            if expected_current_sha256 is not None and digest != expected_current_sha256:
                raise ValueError('Copy changed since the restore preview. Review the latest changes first.')
            known = job.get('result_sha256')
            if job['status'] == 'unknown_after_server_restart':
                known = job['backup_sha256']
            if digest != known and expected_current_sha256 is None:
                backup = {}
                if tree_digest(folder / 'backup', backup) != job['backup_sha256']:
                    raise ValueError('Backup integrity check failed')
                changed = sorted(k for k in current.keys() | backup.keys() if current.get(k) != backup.get(k))
                return {'status': 'confirmation_required', 'copy_id': job['copy_id'], 'task_id': task_id,
                        'expected_current_sha256': digest, 'files_affected': changed[:100], 'total': len(changed),
                        'note': 'Later changes detected. Review before repeating with expected_current_sha256.'}
            # Older versions left configuration backups in the application itself.
            config_backups = sorted(p.name for p in target.glob('INTOUCH.INI.backup-*') if created(p) > mine_time)
            staging = self.ws.checked_path(folder / f'restore-{new_id()}')
            job['restore_id'] = staging.name.removeprefix('restore-')
            job.update(previous_status=job['status'], status='restoring', replaced_sha256=digest)
            write_json(folder / 'task.json', job)
            try:
                verified_copytree(folder / 'backup', staging, job['backup_sha256'])
                self._publish_checked(target, staging, replaced, job['replaced_sha256'], job['backup_sha256'])
            except Exception:
                if target.is_dir() and not replaced.exists():
                    job['status'] = job.pop('previous_status')
                    write_json(folder / 'task.json', job)
                raise
            job.update(status='restored', replaced_copy=str(replaced), restored_at=timestamp(created(target)))
            write_json(folder / 'task.json', job)
            result = {'task_id': task_id, 'copy_id': job['copy_id'], 'operation': job['operation'],
                      'status': 'restored', 'replaced_copy': str(replaced)}
            if config_backups:
                result['configuration_changes_undone'] = config_backups
            return result

    # ------------------------------------------------------------------ comparison with the original

    def compare_copy(self, copy_id: str) -> dict:
        """What differs between a working copy and its source project (read-only on both)."""
        target = self.copy(copy_id)
        record = read_json(self.ws.folder('copies', copy_id) / 'copy.json')
        source = Path(record['source_project'])
        if not (source / 'INTOUCH.INI').is_file():
            raise ValueError(f'The source project {source} is no longer available')
        source = self.ws.project(str(source))
        old_files, new_files = file_hashes(source), file_hashes(target)
        changed = {k for k in old_files.keys() & new_files.keys() if old_files[k][1] != new_files[k][1]}
        added, removed = new_files.keys() - old_files.keys(), old_files.keys() - new_files.keys()
        touched = changed | added | removed
        bookkeeping = {k for k in touched if any(fnmatch.fnmatch(k.rsplit('/', 1)[-1], p) for p in BOOKKEEPING_FILES)}
        explained = {'ww_wdws.ndx', 'intouch.ini'} | bookkeeping

        # Windows, matched by their number in the index.
        old_index = {w['number']: w['title'] for w in read_window_index(source)}
        new_index = {w['number']: w['title'] for w in read_window_index(target)}
        windows = []
        for number in sorted(old_index.keys() | new_index.keys()):
            name = f'win{number:05d}.win'
            explained.add(name)
            before, after = old_index.get(number), new_index.get(number)
            if before is None:
                windows.append({'window': after, 'change': 'added'})
            elif after is None:
                windows.append({'window': before, 'change': 'deleted'})
            elif name in removed or name in added:
                windows.append({'window': after, 'file': name,
                                'change': 'file_missing' if name in removed else 'file_added'})
            elif before != after:
                windows.append({'window': after, 'change': 'renamed', 'from': before,
                                'content_changed': name in changed})
            elif name in changed:
                windows.append({'window': after, 'change': 'modified'})
        # A replacement deletes the window and imports it again under a new number.
        deleted = {w['window'].casefold() for w in windows if w['change'] == 'deleted'}
        added_titles = {w['window'].casefold() for w in windows if w['change'] == 'added'}
        replaced = deleted & added_titles
        windows = [w for w in windows if not (w['window'].casefold() in replaced and w['change'] == 'deleted')]
        for w in windows:
            if w['window'].casefold() in replaced:
                w['change'] = 'replaced'

        # Scripts, compared by their source text.
        old_scripts, new_scripts = binscripts.read_all(source), binscripts.read_all(target)
        scripts = diff_scripts(old_scripts, new_scripts)
        explained |= {k for k in touched if any(fnmatch.fnmatch(k, p) for p in SCRIPT_FILES)}

        # INTOUCH.INI [InTouch] keys.
        old_ini, new_ini = ini_section(source), ini_section(target)
        ini_changes = {k: {'before': old_ini.get(k), 'after': new_ini.get(k)}
                       for k in sorted(old_ini.keys() | new_ini.keys()) if old_ini.get(k) != new_ini.get(k)}
        bookkeeping_keys_cf = {k.casefold() for k in BOOKKEEPING_KEYS}
        configuration = {k: v for k, v in ini_changes.items() if k.casefold() not in bookkeeping_keys_cf}

        # Tag dictionary: binary, so report the change and the verified tag loads that caused it.
        tag_keys = {k for k in touched - bookkeeping
                    if any(fnmatch.fnmatch(k.rsplit('/', 1)[-1], p) for p in TAG_FILES)}
        explained |= tag_keys

        def label(key):
            name = (new_files.get(key) or old_files[key])[0]
            return f'{name} ({"added" if key in added else "removed" if key in removed else "changed"})'

        history = []
        for task in self._tasks(copy_id):
            if (task['operation'] in BACKUP_OPERATIONS and task['status'] in (*APPLIED, 'restored')
                    and not task.get('rolled_back')):
                entry = {k: task.get(k) for k in ('task_id', 'operation', 'status', 'created', 'patch_id')}
                entry['review'] = (task.get('review') or [])[:20]
                history.append(entry)
        other = sorted(label(k) for k in touched if k not in explained)
        tag_loads = [h for h in history if h['operation'] == 'load_tags' and h['status'] in APPLIED]
        tag_note = ('Binary tag database; the tag loads in history list the exact fields.' if tag_loads else
                    'No tag load was applied to this copy; WindowMaker rewrites the tag database when it opens '
                    'the application, so this is most likely not a definition change.') if tag_keys else ''
        return {'copy_id': copy_id, 'source_project': str(source), 'working_copy': str(target),
                'identical': not touched,
                'windows': windows, 'scripts': scripts,
                'script_read_errors': old_scripts['errors'] + new_scripts['errors'],
                'configuration': configuration,
                'tag_dictionary': {'changed': bool(tag_keys), 'tag_loads_applied': len(tag_loads),
                                   'files': sorted(label(k) for k in tag_keys), 'note': tag_note},
                'other_files': other[:100], 'other_files_total': len(other),
                'editor_bookkeeping': {'files': len(bookkeeping),
                                       'ini_keys': {k: v for k, v in ini_changes.items() if k.casefold() in bookkeeping_keys_cf},
                                       'note': 'Backups, caches and counters WindowMaker rewrites on its own; '
                                               'nothing to carry to the plant.'},
                'history': history,
                'note': 'Read-only comparison. Review changes and validate the copy in a separate test environment '
                        'before deployment. Verification alone does not establish runtime compatibility.'}
