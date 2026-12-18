"""Launch only the configured vendor executable, optionally via normal Windows UAC."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from .common import ID_PATTERN, atomic_write_bytes, exclusive_file, is_link, new_id, read_json, write_json


# ---------------------------------------------------------------------------- InTouch release
# wm.exe ProductVersion: '10.5' / '10.6' (InTouch 2012 / 2012 R2) and '17.x' (InTouch 2017).
# The XML import and command files are documented consistently across 10.5, 10.6, and 17.x, so
# window creation, deletion, renaming and the window report run on any of them. The legacy UI
# driver clicks dialog controls by id taken from 10.5 wm.exe and remains restricted to 10.5 only.
COMMAND_FILE_RELEASES = ('10.5', '10.6', '17.x')
UI_DRIVER_RELEASES = ('10.5',)
WAIT_OBJECT_0 = 0x00000000
WAIT_FAILED = 0xFFFFFFFF


def is_supported_command_file_release(release: str | None) -> bool:
    """True for InTouch 2012 (10.5, 10.6) and InTouch 2017 (17.x) releases."""
    if not isinstance(release, str):
        return False
    if release in ('10.5', '10.6'):
        return True
    return bool(re.fullmatch(r'17\.\d+', release))


def product_version(executable) -> str | None:
    """ProductVersion string of a vendor executable, or None if it cannot be read."""
    try:
        import win32api
    except Exception:
        return None
    path = str(executable)
    try:
        translations = win32api.GetFileVersionInfo(path, r'\VarFileInfo\Translation')
        if translations:
            lang, codepage = translations[0]
            value = win32api.GetFileVersionInfo(path, rf'\StringFileInfo\{lang:04x}{codepage:04x}\ProductVersion')
            text = str(value).strip()
            if text:
                return text
    except Exception:
        pass
    try:
        fixed = win32api.GetFileVersionInfo(path, '\\')
        if isinstance(fixed, dict) and 'ProductVersionMS' in fixed and 'ProductVersionLS' in fixed:
            ms = int(fixed['ProductVersionMS'])
            ls = int(fixed['ProductVersionLS'])
            return f'{(ms >> 16) & 0xFFFF}.{ms & 0xFFFF}.{(ls >> 16) & 0xFFFF}.{ls & 0xFFFF}'
    except Exception:
        pass
    return None


def intouch_release(executable) -> str | None:
    """'10.5', '10.6', '17.3', ... from wm.exe's ProductVersion; None if unknown."""
    match = re.match(r'\s*(\d+)\.(\d+)', product_version(executable) or '')
    return f'{int(match[1])}.{int(match[2])}' if match else None


def check_release(executable, ui_driver: bool):
    """Refuse a WindowMaker operation on a release it has not been checked against."""
    release = intouch_release(executable)
    if ui_driver:
        if release not in UI_DRIVER_RELEASES:
            raise ValueError(
                f'The WindowMaker UI driver only support InTouch {", ".join(UI_DRIVER_RELEASES)}; '
                f'{executable} is {release or "of an unknown version"}. '
                'Map the dialogs of this wm.exe before enabling it.'
            )
    else:
        if not is_supported_command_file_release(release):
            raise ValueError(
                f'WindowMaker command files only support InTouch {", ".join(COMMAND_FILE_RELEASES)}; '
                f'{executable} is {release or "of an unknown version"}.'
            )
    return release


# ---------------------------------------------------------------------------- current application
# WindowMaker 10.5 writes part of its bookkeeping (window thumbnails, INTOUCH.INI version counters,
# OrgHeir.xml, itocx.cfg, itguid.cfg) into the "current application" recorded in the per-user
# win.ini, not into the application named on its command line (observed 2026-11-17: a run on a
# working copy touched the original project). Every WindowMaker task therefore points that entry
# at its working copy while it runs and puts the previous value back afterwards.

def wonderware_ini() -> Path | None:
    base = os.environ.get('LOCALAPPDATA')
    return Path(base) / 'Wonderware' / 'win.ini' if base else None


def _is_app_line(line: str) -> bool:
    return '=' in line and line.split('=', 1)[0].strip().casefold() == 'applicationdirectory'


def read_app_directory() -> str | None:
    path = wonderware_ini()
    if path is None or not path.is_file():
        return None
    section = None
    for line in path.read_bytes().decode('cp1252', errors='replace').splitlines():
        if line.strip().startswith('['):
            section = line.strip().casefold()
        elif section == '[intouch]' and _is_app_line(line):
            return line.split('=', 1)[1].strip()
    return None


def write_app_directory(value: str | None) -> bool:
    """Set (or with None remove) [InTouch] ApplicationDirectory, preserving all other bytes untouched."""
    path = wonderware_ini()
    if path is None or not path.is_file():
        return False
    encoded_value: bytes | None = None
    if value is not None:
        if any(c in value for c in '\r\n\x00'):
            raise ValueError('ApplicationDirectory must be a single line without control characters')
        try:
            encoded_value = value.encode('cp1252')
        except UnicodeEncodeError:
            raise ValueError('ApplicationDirectory contains characters that win.ini (cp1252) cannot store') from None
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    output: list[bytes] = []
    section, done, has_section = None, False, False
    for raw_line in lines:
        line = raw_line.decode('cp1252', errors='replace')
        if line.strip().startswith('['):
            if section == '[intouch]' and not done and encoded_value is not None:
                output.append(b'ApplicationDirectory=' + encoded_value + b'\r\n')
                done = True
            section = line.strip().casefold()
            has_section = has_section or section == '[intouch]'
        if section == '[intouch]' and _is_app_line(line):
            if not done and encoded_value is not None:
                output.append(b'ApplicationDirectory=' + encoded_value + b'\r\n')
            done = True
            continue
        output.append(raw_line)
    if encoded_value is not None and not done:
        if output and not output[-1].endswith((b'\n', b'\r')):
            output.append(b'\r\n')
        if not has_section:
            output.append(b'[InTouch]\r\n')
        output.append(b'ApplicationDirectory=' + encoded_value + b'\r\n')
    atomic_write_bytes(path, b''.join(output))
    return True


def require_pinned_application(target: Path) -> None:
    current = read_app_directory()
    if not current or not _same_app_path(current, str(target)):
        raise ValueError('Cannot verify win.ini ApplicationDirectory points to the working copy')


def _profile_paths() -> tuple[Path, Path, Path]:
    path = wonderware_ini()
    if path is None or not path.is_file() or is_link(path) or is_link(path.parent):
        raise ValueError('A private, writable Wonderware win.ini is required for native operations')
    # All server versions must share these paths to detect pending changes to win.ini.
    lock = path.with_name('.windowmaker-mcp.lock')
    journal = path.with_name('.windowmaker-mcp.json')
    if is_link(journal):
        raise ValueError('Unsafe win.ini recovery journal')
    return path, lock, journal


def _incident_path() -> Path:
    path = _profile_paths()[0].with_name('.windowmaker-mcp-incident.json')
    if is_link(path):
        raise ValueError('Unsafe native incident file')
    return path


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def read_incident() -> dict | None:
    """Absence is the only clear state. Never replace damaged recovery evidence."""
    path = _incident_path()
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size > 8192:
        raise ValueError('Invalid native incident file size')
    data = read_json(path)
    checksum = data.pop('sha256', None) if isinstance(data, dict) else None
    if (not isinstance(data, dict) or checksum != _digest(data)
            or data.get('version') != 1 or not isinstance(data.get('incident_id'), str)
            or not ID_PATTERN.fullmatch(data['incident_id'])):
        raise ValueError('Damaged native incident file. Preserve it for manual review.')
    return data


def incident_summary(incident: dict) -> dict:
    return {k: incident[k] for k in ('incident_id', 'observed_utc', 'program', 'reason',
                                    'exit_hex', 'task_id', 'job_id', 'alarm_check_required')}


def native_safety() -> dict:
    """Read-only snapshot for capabilities. A launch rechecks under the profile lock."""
    try:
        incident = read_incident()
        pending = _profile_paths()[2].exists()
        return {'blocked': bool(incident or pending), 'profile_reserved': pending,
                'incident': incident_summary(incident) if incident else None}
    except (OSError, ValueError, KeyError, RecursionError):
        return {'blocked': True, 'error': 'Cannot verify the Wonderware profile or native incident file.'}


def require_native_ready() -> None:
    incident = read_incident()
    if incident:
        raise ValueError(f"Native operations blocked by incident {incident['incident_id']}. "
                         'Finish status and backup recovery, then follow the operator recovery procedure.')


def record_failure(program: str, code: int | None, *, job: dict | None = None,
                   reason: str = 'abnormal_exit') -> dict:
    """Persist the interlock before rollback or releasing the profile to another workspace."""
    _, lock, journal = _profile_paths()
    with exclusive_file(lock, 'InTouch profile'):
        saved = read_json(journal) if journal.exists() else {}
        job = job or {}
        info = job.get('app_directory') or {}
        if info and (not info.get('lease') or info['lease'] != saved.get('lease')):
            raise ValueError('Cannot attribute failure to the current profile lease')
        old = read_incident()
        if old and program != 'view.exe':
            return incident_summary(old)
        if program == 'view.exe' and saved and Path(saved['record']).name in ('task.json', 'job.json'):
            raise ValueError('Finish the pending native task before reporting a separate viewer failure')
        data = dict(version=1, incident_id=new_id(), observed_utc=datetime.now(timezone.utc).isoformat(),
                    program=program, reason=reason,
                    exit_hex=f'0x{code & 0xFFFFFFFF:08X}' if type(code) is int else None,
                    task_id=job.get('task_id'), job_id=job.get('job_id'),
                    alarm_check_required=program == 'view.exe', lease=saved.get('lease'),
                    previous_sha256=_digest(saved['previous'] if saved else read_app_directory()),
                    backup_sha256=job.get('backup_sha256'))
        if old:
            # Another viewer failure invalidates earlier proof without losing an outstanding undo.
            data.update({k: old[k] for k in ('previous_sha256', 'backup_sha256', 'task_id', 'job_id', 'lease')})
        write_json(_incident_path(), {**data, 'sha256': _digest(data)})
        return incident_summary(data)


def clear_incident(incident_id: str, check) -> dict:
    """Called only by the local operator command, never by an MCP tool."""
    _, lock, journal = _profile_paths()
    with exclusive_file(lock, 'InTouch profile'):
        incident = read_incident()
        if not incident or incident['incident_id'] != incident_id:
            raise ValueError('No matching native incident. Check the current incident ID.')
        if journal.exists():
            raise ValueError('Pending profile recovery. Poll the owning task first.')
        if _digest(read_app_directory()) != incident['previous_sha256']:
            raise ValueError('ApplicationDirectory differs from the value before the incident')
        check(incident)
        if (read_incident() != incident or journal.exists()
                or _digest(read_app_directory()) != incident['previous_sha256']):
            raise ValueError('Profile or incident changed during recovery checks')
        _incident_path().unlink()
        return {'status': 'cleared', 'incident_id': incident_id}


_DATABASE_SECTIONS = {
    'export_tags': ('[database dump]',),
    'test_tags': ('[database load]',),
    'load_tags': ('[database load]', '[database dump]'),
}


def _database_lines(lines: list[bytes], operation: str) -> dict[str, dict[str, int]]:
    """Index just the paths the vendor utilities remember, preserving the original bytes."""
    sections = _DATABASE_SECTIONS[operation]
    found = {}
    current = None
    for index, raw in enumerate(lines):
        line = raw.decode('latin1').strip().lower()
        if line.startswith('['):
            current = None
            if line in sections:
                if line in found:
                    raise ValueError('Duplicate database section in Wonderware win.ini')
                current = found[line] = {'header': index}
        elif current is not None and '=' in line:
            key = line.partition('=')[0].strip()
            if key in ('applicationdirectory', 'csvfile'):
                if key in current:
                    raise ValueError('Duplicate database path in Wonderware win.ini')
                current[key] = index
    return found


def _restore_database_paths(path: Path, info: dict, saved: dict) -> None:
    """Undo a DBLoad/DBDump path only while it still refers to this task."""
    operation = info.get('database_operation')
    if not operation:
        return
    previous = saved.get('database_paths')
    if previous is not None and _digest(previous) != info['database_sha256']:
        raise ValueError('Damaged database recovery data in win.ini journal')
    folder = Path(info['record']).parent
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    for section, indexes in _database_lines(lines, operation).items():
        csv = [folder / 'changes.csv'] if section == '[database load]' else [folder / 'tags.csv']
        if operation == 'load_tags' and section == '[database dump]':
            csv.append(folder / 'baseline' / 'tags.csv')
        changed = False
        for key, expected in [('applicationdirectory', [info['pinned']]), ('csvfile', csv)]:
            if key not in indexes:
                continue
            idx = indexes[key]
            value = lines[idx].partition(b'=')[2].decode('cp1252', errors='replace').strip().strip('"')
            if not value or not any(_same_app_path(value, str(item)) for item in expected):
                continue
            if previous is None:
                raise ValueError('Missing database recovery data. Check Wonderware win.ini manually.')
            line = bytes.fromhex(previous.get(section, {}).get(key, ''))
            if line and not line.endswith((b'\r', b'\n')) and idx + 1 < len(lines):
                line += b'\r\n'
            lines[idx] = line
            changed = True
        if changed and section not in previous:
            # Remove a newly created header only when no other settings use it.
            index = indexes['header']
            following = next((s for s in lines[index + 1:] if s.strip()), b'')
            if not following or following.lstrip().startswith(b'['):
                lines[index] = b''
    updated = b''.join(lines)
    if raw != updated:
        if path.read_bytes() != raw:
            raise ValueError('Wonderware win.ini changed during database path recovery')
        atomic_write_bytes(path, updated)
        if path.read_bytes() != updated:
            raise ValueError('Could not verify database path recovery in Wonderware win.ini')


def pin_application(target: Path, record: Path, job: dict) -> dict:
    """The profile lease survives server restarts and spans all workspaces."""
    path, lock, journal = _profile_paths()
    with exclusive_file(lock, 'InTouch profile'):
        require_native_ready()
        if journal.exists():
            pending = read_json(journal)
            raise ValueError(f"Pending native operation. Recover the owning task first: {pending['record']}")
        raw = path.read_bytes()
        if b'\0' in raw or raw.startswith(b'\xef\xbb\xbf'):
            raise ValueError('Unsupported Wonderware win.ini encoding')
        info = {'previous': read_app_directory(), 'pinned': str(target), 'restored': False,
                'lease': new_id(), 'record': str(record)}
        private = {}
        operation = job.get('operation')
        if operation in _DATABASE_SECTIONS:
            lines = raw.splitlines(keepends=True)
            paths = {section: {key: lines[idx].hex() for key, idx in indexes.items() if key != 'header'}
                     for section, indexes in _database_lines(lines, operation).items()}
            # Keep prior CSV paths out of MCP tool responses and permanent task records.
            private['database_paths'] = paths
            info.update(database_operation=operation, database_sha256=_digest(paths))
        # A crash at any subsequent instruction is recoverable through the owning task.
        job.update(status='pinning', app_directory=info)
        write_json(record, job)
        write_json(journal, {**info, **private})
        if not write_app_directory(str(target)):
            raise ValueError('Cannot redirect win.ini ApplicationDirectory to the working copy')
        require_pinned_application(target)
        return info


def _same_app_path(a: str, b: str) -> bool:
    na = a.strip().rstrip('\\/')
    nb = b.strip().rstrip('\\/')
    if na.casefold() == nb.casefold():
        return True
    try:
        return Path(na).resolve().as_posix().casefold() == Path(nb).resolve().as_posix().casefold()
    except OSError:
        return False


@contextmanager
def driver_profile(target: Path, record: Path):
    """Keep a restarted server from releasing win.ini between driver launches."""
    _, lock, journal = _profile_paths()
    with exclusive_file(lock, 'InTouch profile'):
        require_native_ready()
        saved = read_json(journal)
        job = read_json(record)
        if (saved != job.get('app_directory') or job.get('status') != 'running'
                or not saved.get('lease') or Path(saved['record']) != record or Path(saved['pinned']) != target):
            raise ValueError('The native driver no longer owns the selected application')
        require_pinned_application(target)
        yield


def restore_application(info: dict | None) -> dict | None:
    """Put the previous current application back, unless someone else changed it meanwhile."""
    if not info or info.get('restored'):
        return info
    path, lock, journal = _profile_paths()
    with exclusive_file(lock, 'InTouch profile'):
        saved = {}
        if journal.exists():
            saved = read_json(journal)
            if not info.get('lease') or any(saved.get(k) != info.get(k)
                                             for k in ('lease', 'record', 'pinned', 'previous',
                                                       'database_operation', 'database_sha256')):
                raise ValueError('Different native operation owns the win.ini journal')
        elif info.get('lease'):
            # Pinning did not start, or the journal was cleared before the task was updated.
            if read_app_directory() == info['pinned'] and info['previous'] != info['pinned']:
                raise ValueError('Missing win.ini recovery journal. Check ApplicationDirectory manually.')
            _restore_database_paths(path, info, saved)
            info['restored'] = True
            return info
        current = read_app_directory()
        if current is not None and _same_app_path(current, info['pinned']):
            if not write_app_directory(info['previous']) or read_app_directory() != info['previous']:
                raise ValueError('Could not restore win.ini ApplicationDirectory')
        elif current != info['previous']:
            info['left_alone'] = current
        if info.get('lease'):
            _restore_database_paths(path, info, saved)
            journal.unlink()
        info['restored'] = True
        return info


def legacy_path(path):
    value = str(path)
    if ' ' in value:
        import win32api
        value = win32api.GetShortPathName(value)
    if any(c in value for c in ' \t\r\n,"') or not value.isascii():
        raise ValueError('Legacy native command requires a path without spaces; choose a shorter workspace or enable an existing short path')
    return value


class ElevatedProcess:
    def __init__(self, handle):
        import win32process
        self.handle = handle
        self.pid = win32process.GetProcessId(handle)
        self.returncode = None

    def close(self):
        handle = getattr(self, 'handle', None)
        if handle is not None:
            self.handle = None
            try:
                handle.Close()
            except Exception:
                pass

    def __del__(self):
        self.close()

    def poll(self):
        if self.returncode is not None or self.handle is None:
            return self.returncode
        import win32event
        import win32process
        try:
            state = win32event.WaitForSingleObject(self.handle, 0)
        except Exception:
            self.returncode = -1
            self.close()
            return self.returncode
        if state == WAIT_OBJECT_0:
            try:
                self.returncode = win32process.GetExitCodeProcess(self.handle)
            except Exception:
                self.returncode = -1
            finally:
                self.close()
        elif (state & 0xFFFFFFFF) == WAIT_FAILED:
            self.returncode = -1
            self.close()
        return self.returncode


def launch_driver(job_path, cwd, allow_elevation=False):
    """Start the WindowMaker UI driver. It must run elevated like wm.exe, or Windows
    blocks its input to the editor; elevation always goes through normal UAC consent."""
    require_native_ready()
    import sys
    if not allow_elevation:
        return subprocess.Popen([sys.executable, '-m', 'intouch_mcp.uidriver', str(job_path)], cwd=cwd,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    from win32com.shell import shell, shellcon
    result = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb='runas',
                                  lpFile=sys.executable,
                                  lpParameters=f'-m intouch_mcp.uidriver "{job_path}"',
                                  lpDirectory=str(cwd), nShow=0)
    return ElevatedProcess(result['hProcess'])


class _ViewerProcess:
    """Observe the same poll protocol used by disposable WindowViewer lab runs."""
    def __init__(self, process):
        self.process = process
        self.pid = process.pid
        self.returncode = None

    def poll(self):
        if self.returncode is None:
            code = self.process.poll()
            if code is not None and code != 0:
                record_failure('view.exe', code)
            self.returncode = code
        return self.returncode


def launch(executable, parameters, cwd, allow_elevation=False):
    require_native_ready()
    process = _launch(executable, parameters, cwd, allow_elevation)
    return _ViewerProcess(process) if Path(executable).name.casefold() == 'view.exe' else process


def _launch(executable, parameters, cwd, allow_elevation):
    try:
        return subprocess.Popen(f'"{executable}" {parameters}', cwd=cwd, shell=False,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        if getattr(exc, 'winerror', None) != 740 or not allow_elevation:
            raise
        from win32com.shell import shell, shellcon
        # Windows presents its normal consent dialog; this code never approves it.
        result = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS,
                                     lpVerb='runas', lpFile=str(executable),
                                     lpParameters=parameters, lpDirectory=str(cwd), nShow=1)
        return ElevatedProcess(result['hProcess'])
