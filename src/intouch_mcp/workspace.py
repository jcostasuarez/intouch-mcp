from __future__ import annotations

from contextlib import contextmanager
import csv
import hashlib
import os
from pathlib import Path
import subprocess
import threading
import xml.etree.ElementTree as ET

from .common import (ID_PATTERN, check_command_path, exclusive_file, has_links, is_link, new_id, read_json,
                     read_window_index, remove_tree, verified_copytree, write_json)
from .design import Screen, window_xml, preview_svg
from .native import (check_release, launch, legacy_path, pin_application, record_failure,
                     require_native_ready, restore_application)
from .project_meta import (collect_project_inventory, decode_text_with_encoding,
                           detect_project_release)

# INTOUCH.INI keys worth reporting; the values are WindowMaker's, unchanged.
APPLICATION_KEYS = {'appname0': 'name', 'appdesc0': 'description', 'applicationversionno': 'save_counter',
                    'repositoryname': 'repository', 'idemanagedapp': 'ide_managed',
                    'winwidth': 'viewer_width', 'winheight': 'viewer_height'}
INT_APPLICATION_KEYS = {'save_counter', 'ide_managed', 'viewer_width', 'viewer_height'}
INTOUCH_PROCESSES = ('wm.exe', 'view.exe', 'intouch.exe', 'dbdump.exe', 'dbload.exe', 'aaide.exe')
# Observed on InTouch 2017 Update 3 (ISISA, 2026-12-06): every application with Industrial Graphics has
# RepositoryName=<id> in INTOUCH.INI, and that id names a SQL Server database, a GalaxyData folder and a
# FileRepository folder of ArchestrA on the same PC. The application folder alone is not the whole application.
REPOSITORY_WARNING = ('This application may share a Galaxy repository with the source, outside the project '
                      'folder. Native operations are blocked. Use offline edits on disposable copies only '
                      'and the vendor backup (.aaPKG) for the complete application.')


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


def application_info(project: Path) -> dict:
    """A few [InTouch] values of INTOUCH.INI (name, save counter, repository, viewer size)."""
    ini = project / 'INTOUCH.INI'
    if not ini.is_file() or ini.stat().st_size > 1_000_000:
        return {}
    info, section = {}, None
    text, _ = decode_text_with_encoding(ini.read_bytes(), errors='replace')
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('['):
            section = stripped.casefold()
        elif section == '[intouch]' and '=' in stripped:
            key, value = stripped.split('=', 1)
            name = APPLICATION_KEYS.get(key.strip().casefold())
            if name and value.strip():
                value = value.strip()
                info[name] = int(value) if name in INT_APPLICATION_KEYS and value.isdigit() else value
    return info


def running_intouch(*, include_logger: bool = False) -> list[dict]:
    if os.name != 'nt':
        return []
    try:
        result = subprocess.run(
            ['tasklist.exe', '/FO', 'CSV', '/NH'],
            capture_output=True,
            timeout=15,
            check=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except FileNotFoundError as exc:
        raise ValueError('Cannot check active InTouch processes') from exc
    rows = list(csv.reader(result.stdout.decode('utf-8', errors='replace').splitlines()))
    if not rows or any(len(row) < 2 or not row[1].isascii() or not row[1].isdigit() for row in rows):
        raise ValueError('Cannot verify active InTouch processes from tasklist output')
    names = INTOUCH_PROCESSES + (('wwalmlogger.exe', 'almlogwiz.exe') if include_logger else ())
    return [{'name': row[0], 'pid': int(row[1])} for row in rows if row[0].lower() in names]


def check_native_project(project: Path) -> None:
    """A folder copy cannot isolate the Galaxy repository used by a managed application."""
    ini = project / 'INTOUCH.INI'
    if not ini.is_file() or ini.stat().st_size > 1_000_000:
        raise ValueError('Cannot verify project isolation from INTOUCH.INI')
    text, _ = decode_text_with_encoding(ini.read_bytes())
    found = False
    for line in text.splitlines():
        if line.strip().casefold() == '[intouch]':
            found = True
        key, sep, value = line.partition('=')
        key, value = key.strip().casefold(), value.strip().casefold()
        if sep and ((key == 'repositoryname' and value)
                    or (key == 'idemanagedapp' and value not in ('', '0', 'false', 'no'))):
            raise ValueError('Native operations blocked for Galaxy/IDE-managed projects: '
                             'the repository may be shared with the source. Use offline tools only.')
    if not found:
        raise ValueError('Cannot verify project isolation: missing [InTouch] section')


class Workspace:
    def __init__(self, root: Path, projects: list[Path], wm_exe: Path | None = None,
                 *, offline_only: bool = True):
        self.root = root.resolve()
        self.projects = [p.resolve() for p in projects]
        if any(p.is_relative_to(self.root) or self.root.is_relative_to(p) for p in self.projects):
            raise ValueError('Workspace and configured source projects must not overlap')
        self.root.mkdir(parents=True, exist_ok=True)
        self.offline_only = offline_only
        self.wm_exe = wm_exe.resolve() if wm_exe is not None and not offline_only else None
        self.processes = {}
        self.mutex = threading.RLock()

    def require_native(self) -> None:
        if self.offline_only:
            raise ValueError('Native operations disabled by --offline-only (default). '
                             'Use --allow-native only on an isolated engineering system.')

    def checked_path(self, path: Path) -> Path:
        """Reject any redirection, even to a different artifact in the same workspace."""
        if not path.is_relative_to(self.root) or path.resolve() != path:
            raise ValueError(f'Unsafe workspace path: {path}')
        current = path
        while True:
            if is_link(current):
                raise ValueError(f'Workspace path contains a filesystem link: {current}')
            if current == self.root:
                return path
            current = current.parent

    @contextmanager
    def exclusive(self):
        """Serialize changes across MCP servers sharing one workspace. OS releases on exit."""
        with self.mutex:
            lock = self.checked_path(self.root / '.mcp.lock')
            with exclusive_file(lock, 'Workspace'):
                yield

    def folder(self, category: str, identity: str) -> Path:
        if not isinstance(identity, str) or not ID_PATTERN.fullmatch(identity):
            raise ValueError('Invalid artifact id')
        return self.checked_path(self.root / category / identity)

    def project(self, project_path: str) -> Path:
        project = Path(project_path).resolve(strict=True)
        owned_copy = (project.name == 'app' and project.parent.parent == self.root / 'copies'
                      and ID_PATTERN.fullmatch(project.parent.name)
                      and (project.parent / 'copy.json').is_file())
        if project not in self.projects and not owned_copy:
            raise ValueError('Project is not in the configured read allowlist')
        if not (project / 'INTOUCH.INI').is_file():
            raise ValueError('Not an InTouch project')
        return project

    def save(self, screen: Screen) -> dict:
        # Immutable revisions make edits reviewable and prevent partial overwrites.
        identity = new_id()
        folder = self.folder('screens', identity)
        folder.mkdir(parents=True)
        write_json(folder / 'screen.json', screen.model_dump())
        (folder / 'window.xml').write_bytes(window_xml(screen))
        (folder / 'preview.svg').write_text(preview_svg(screen), encoding='utf-8')
        return {'screen_id': identity, 'title': screen.title, 'objects': len(screen.objects),
                'spec_path': str(folder / 'screen.json'), 'xml_path': str(folder / 'window.xml'),
                'preview_path': str(folder / 'preview.svg'),
                'preview_note': 'Approximate layout, not a WindowMaker rendering. Tags are not live.',
                'required_tags': sorted({o.tag for o in screen.objects if o.tag}),
                'expressions': screen.expressions(),
                'required_windows': screen.target_windows(),
                'window': {'type': screen.window_type, 'left': screen.left, 'top': screen.top,
                           'width': screen.width, 'height': screen.height}}

    def load(self, identity: str) -> Screen:
        return Screen.model_validate_json((self.folder('screens', identity) / 'screen.json').read_text(encoding='utf-8'))

    def inspect(self, project_path: str) -> dict:
        project = self.project(project_path)
        scripts = []
        org = project / 'OrgHeir.xml'
        if org.exists():
            if org.stat().st_size > 4_000_000:
                raise ValueError('Project metadata too large')
            data = org.read_bytes()
            decoded = _decode_xml_text(data)
            upper_bytes = data.upper()
            upper_text = decoded.upper()
            if (b'<!DOCTYPE' in upper_bytes or b'<!ENTITY' in upper_bytes
                    or '<!DOCTYPE' in upper_text or '<!ENTITY' in upper_text):
                raise ValueError('External entities are not supported')
            try:
                root = ET.fromstring(data)
            except ET.ParseError:
                root = ET.fromstring(data.decode('cp1252', errors='replace'))
            scripts = [dict(s.attrib) for s in root.iter('Script')]
        inventory = collect_project_inventory(project)
        result = {'path': str(project), 'windows': read_window_index(project), 'scripts': scripts,
                  'edit_lock_present': (project / 'appedit.lok').exists(),
                  'application': application_info(project),
                  'project_release': detect_project_release(project),
                  **inventory,
                  'note': 'Reads saved metadata only, not unsaved editor state or binary object definitions.'}
        if result['application'].get('repository') or result['application'].get('ide_managed'):
            result['repository_warning'] = REPOSITORY_WARNING
            result['native_blocked'] = True
        return result

    # ------------------------------------------------------------------ legacy import (deprecated)
    # Superseded by create_working_copy + prepare_window_changes {action:'create'}; kept working.

    def prepare(self, screen_id: str, project_path: str | None) -> dict:
        screen = self.load(screen_id)
        source = self.project(project_path) if project_path else None
        existing = {w['title'].casefold() for w in read_window_index(source)} if source else set()
        if screen.title.casefold() in existing:
            raise ValueError('Window already exists. To replace it, use create_working_copy and '
                             "prepare_window_changes {action:'replace'}.")
        if not source and screen.has_dependencies():
            raise ValueError('A blank application cannot resolve tags, expressions, navigation or scripts. '
                             'Use a configured source project or working copy.')
        if source:
            missing = [w for w in screen.target_windows() if w.casefold() not in existing]
            if missing:
                raise ValueError(f'Navigation targets not found in saved project: {missing}')
        identity = new_id()
        folder = self.folder('jobs', identity)
        target = folder / 'app'
        # Legacy command-file paths must be ASCII and cannot contain command delimiters.
        check_command_path(target)
        if len(str(target)) > 114:
            raise ValueError('Application path exceeds the legacy 114 character limit; configure a shorter workspace')
        folder.mkdir(parents=True)
        xml = window_xml(screen)
        (folder / 'window.xml').write_bytes(xml)
        command = '\r\n'.join(['.WINDOWMAKERCOMMANDFILE', '.VERSION=1',
            f'.COMMANDLOGFILE={folder / "import.log"}', '.WINDOWCREATE',
            f'.XMLFILEPATH={folder / "window.xml"}', '.GO', ''])
        (folder / 'import.txt').write_bytes(command.encode('ascii'))
        job = {'job_id': identity, 'screen_id': screen_id, 'title': screen.title,
               'source_project': str(source) if source else None, 'target_project': str(target),
               'status': 'prepared', 'xml_sha256': hashlib.sha256(xml).hexdigest(),
               'command_sha256': hashlib.sha256(command.encode('ascii')).hexdigest(),
               'required_tags': sorted({o.tag for o in screen.objects if o.tag}),
               'tag_validation': 'Tag existence and type are validated by WindowMaker during import.',
               'deprecated': "Use create_working_copy + prepare_window_changes {action:'create'} instead."}
        write_json(folder / 'job.json', job)
        return job

    def execute(self, identity: str, allow_elevation: bool = False) -> dict:
        with self.exclusive():
            folder = self.folder('jobs', identity)
            job = read_json(self.checked_path(folder / 'job.json'))
            if job['status'] != 'prepared':
                raise ValueError('Job already attempted; prepare a fresh job to retry')
            self.require_native()
            require_native_ready()
            active = running_intouch()
            if active:
                return {'status': 'blocked', 'reason': 'Save and close WindowMaker, WindowViewer and Application Manager before native import.', 'processes': active, 'job_id': identity}
            if not self.wm_exe or not self.wm_exe.is_file() or self.wm_exe.name.lower() != 'wm.exe':
                raise ValueError('Configured WindowMaker executable not found')
            check_release(self.wm_exe, ui_driver=False)
            for filename, key in [('window.xml', 'xml_sha256'), ('import.txt', 'command_sha256')]:
                if hashlib.sha256((folder / filename).read_bytes()).hexdigest() != job[key]:
                    raise ValueError('Import artifact changed after preparation')
            target = folder / 'app'
            self.checked_path(target)
            if target.exists():
                raise ValueError('Target must not already exist')
            if job['source_project']:
                source = self.project(job['source_project'])
                if (source / 'appedit.lok').exists():
                    return {'status': 'blocked', 'reason': 'Source project has an edit lock. Close it normally and verify ownership.', 'job_id': identity}
                if job['title'].casefold() in {w['title'].casefold() for w in read_window_index(source)}:
                    raise ValueError('Window was added to source after preparation; prepare again')
                # Reject junctions/symlinks before copying; never follow a project link outside its root.
                if has_links(source):
                    raise ValueError('Source project contains a filesystem link')
                check_native_project(source)
                verified_copytree(source, target)
            else:
                target.mkdir()
            # WindowMaker writes bookkeeping into its "current application"; make that the target.
            try:
                if job['source_project']:
                    check_native_project(target)
                job['app_directory'] = pin_application(target, folder / 'job.json', job)
                job.update(status='running')
                write_json(folder / 'job.json', job)
                # InTouch 10.5 includes a comma in AppPath if one is used as the
                # separator shown in the legacy manual. A space selects the exact path.
                parameters = f'{legacy_path(target)} COMMANDFILE="{folder / "import.txt"}"'
                process = launch(self.wm_exe, parameters, target, allow_elevation)
            except Exception as exc:
                job['app_directory'] = restore_application(job.get('app_directory'))
                remove_tree(target)
                job.update(status='launch_failed', error=str(exc))
                write_json(folder / 'job.json', job)
                if getattr(exc, 'winerror', None) == 740:
                    return {**job, 'status': 'requires_elevation',
                            'next_step': 'Prepare a fresh job and call execute_import with allow_elevation=true. Windows will request consent.'}
                raise
            self.processes[identity] = process
            job.update(status='running', pid=process.pid)
            write_json(folder / 'job.json', job)
            return job

    def status(self, identity: str) -> dict:
        with self.exclusive():
            folder = self.folder('jobs', identity)
            job = read_json(self.checked_path(folder / 'job.json'))
            process = self.processes.get(identity)
            if job['status'] == 'pinning':
                self.require_native()
                job.update(status='launch_failed', app_directory=restore_application(job['app_directory']),
                           error='Interrupted before launch', recovered_after_restart=True)
                write_json(folder / 'job.json', job)
            if job['status'] == 'running':
                self.require_native()
                if process is None:
                    if running_intouch():
                        return {**job, 'status': 'unknown_after_server_restart',
                                'next_step': 'Close InTouch and poll again to restore win.ini.'}
                    job['native_incident'] = record_failure('wm.exe', None, job=job, reason='lost_process_handle')
                    job['status'] = 'unknown_after_server_restart'
                    write_json(folder / 'job.json', job)
                elif (code := process.poll()) is not None:
                    if running_intouch():
                        return {**job, 'next_step': 'Close InTouch and poll again to restore win.ini.'}
                    locked = (folder / 'app' / 'appedit.lok').exists()
                    if type(code) is not int or code or locked:
                        reason = 'abnormal_exit' if code else 'edit_lock_after_exit'
                        job['native_incident'] = record_failure('wm.exe', code, job=job, reason=reason)
                    present = (not job.get('native_incident') and job['title'].casefold() in
                               {w['title'].casefold() for w in read_window_index(folder / 'app')})
                    job.update(status='imported' if present else 'import_failed',
                               exit_code=code, window_in_saved_index=present)
                    write_json(folder / 'job.json', job)
            # Write the observed result before releasing the lease. A restart in between
            # can finish profile recovery without inventing a second exit or incident.
            pinned = job.get('app_directory')
            if pinned and not pinned.get('restored') and job['status'] in (
                    'imported', 'import_failed', 'unknown_after_server_restart'):
                self.require_native()
                if running_intouch():
                    return {**job, 'status': 'running', 'next_step': 'Close InTouch and poll again to restore win.ini.'}
                job['app_directory'] = restore_application(pinned)
                write_json(folder / 'job.json', job)
            log = folder / 'import.log'
            if log.is_file():
                job['log_tail'] = log.read_bytes()[-16000:].decode('cp1252', errors='replace')
            job['original_project_modified'] = False
            job['note'] = 'Import success requires exit code 0 and window in saved index. Visual validation is separate.'
            return job
