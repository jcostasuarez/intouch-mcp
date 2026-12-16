"""Offline diagnostics for WindowMaker reports. Never open the editor or modify a project."""
from __future__ import annotations

from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET

from . import windows, winfiles, winobjects as wo
from .common import has_links, read_json
from .objects import window_digest


def inspect_project(app: Path, reference: Path | None = None) -> dict:
    """Compare against another approved copy's ordered application map, never the live Galaxy."""
    for folder in (app, reference):
        if folder is not None and (has_links(folder) or (folder / 'appedit.lok').exists()):
            raise ValueError('Cannot inspect a project with links or an edit lock')
    if reference is not None and reference.resolve() == app.resolve():
        raise ValueError('Use a different reference copy')
    before = window_digest(app)
    reference_before = window_digest(reference) if reference else None
    ref = wo.read_archestra_mapping(reference) if reference else None
    if reference is not None and ref is None:
        raise ValueError('Reference copy has no MappingTable.aaMap')
    errors = []
    deps = None
    titles = {}
    try:
        entries, _, _ = winfiles.read_index_file(app, strict=True)
        titles = dict(entries)
        if not titles:
            raise ValueError('No windows in the index')
        deps = wo.WindowDependencies.read(app, titles)
    except (OSError, ValueError, struct.error) as exc:
        errors.append({'error': str(exc)})
    audit = wo.WindowAudit(deps.mapping if deps else None, ref)
    files = {int(path.stem[3:]): path for path in app.iterdir()
             if re.fullmatch(r'win[0-9]{5}\.win', path.name, re.I)}
    for number in sorted(files.keys() | titles.keys()):
        title = titles.get(number)
        path = files.get(number) or winfiles.window_file_path(app, number)
        try:
            if title is None:
                # The legacy native fallback is precisely where there may be no index.
                errors.append(dict(file=path.name, error='Window not in index'))
                title = wo.parse_win(path.read_bytes(), strict=True).title
            doc = wo.checked_window(path, title)
            audit.inspect(number, doc)
            if deps and number in titles:
                deps.inspect(number, doc)
        except (OSError, ValueError, struct.error, RecursionError) as exc:
            errors.append(dict(file=path.name, error=str(exc)))
    if (before != window_digest(app) or (reference and reference_before != window_digest(reference))
            or any((folder / 'appedit.lok').exists() for folder in (app, reference) if folder)):
        raise ValueError('Window files or reference mapping changed while scanning')
    return audit.result(errors)


def require_printable(audit: dict) -> None:
    if audit['native_print_risk_windows']:
        numbers = ', '.join(map(str, audit['native_print_risk_windows']))
        raise ValueError(f'Native print skipped: Alarm Viewer or CheckBox in windows {numbers}. '
                         'These controls were associated with WindowMaker 17.3 print failures. '
                         'Use preflight_window_report and the offline report on an indexed copy.')


def verify_offline_output(report: Path, result: dict) -> None:
    """Check persisted pages and previews against the parsed windows before publishing a full report."""
    if has_links(report):
        raise ValueError('Unexpected link in offline report')
    index = read_json(report / 'report.json')
    expected = {w['index_title']: f"win{w['number']:05d}" for w in result['windows']}
    pages = windows.report_windows((report / 'appinfo.txt').read_bytes())
    if (len(expected) != result['window_count'] or index['window_digest'] != result['window_digest']
            or index['windows_by_title'] != {k: f'{v}.json' for k, v in expected.items()}
            or pages != {k: f'{v}.html' for k, v in expected.items()}):
        raise ValueError('Incomplete offline report index')
    for window in result['windows']:
        title = window['index_title']
        stem = expected[title]
        detail = read_json(report / f'{stem}.json')
        page = (report / f'{stem}.html').read_text(encoding='utf-8')
        if (detail['index_title'] != title or len(detail['objects']) != window['object_count']
                or not page.rstrip().endswith('</body></html>')):
            raise ValueError(f'Incomplete offline report details for {title!r}')
        try:
            svg = ET.parse(report / f'{stem}.svg').getroot()
        except ET.ParseError as exc:
            raise ValueError(f'Invalid SVG preview for {title!r}') from exc
        if svg.tag != '{http://www.w3.org/2000/svg}svg':
            raise ValueError(f'Missing SVG preview for {title!r}')
