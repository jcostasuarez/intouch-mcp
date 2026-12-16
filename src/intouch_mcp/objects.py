"""Plan and verify edits of objects inside existing windows.

All 12 supported object actions (``delete_object``, ``substitute_strings``,
``move_resize_object``, ``style_object``, ``duplicate_object``, ``set_tooltip``,
``set_archestra_properties``, ``copy_object``, ``set_trend_pens``, lockstep
``substitute_tags``, ``set_link_expression``, and ``set_action_script``) run
100% offline on saved ``.win`` files across InTouch 2012 (``10.5``/``10.6``)
and 2017 (``17.x``) via :mod:`.winobjects`, :mod:`.bytecode`, and :mod:`.qscript`
when binary ``tagname.x`` is present.

Legacy WindowMaker UI-driver planning/verification (``uidriver``, 10.5 only) is
retained strictly as a fallback when ``tagname.x`` is absent or an expression /
action script uses QuickScript constructs not yet supported by ``qscript``.
"""
from __future__ import annotations

import copy
import hashlib
import re
from pathlib import Path

from . import bytecode
from . import qscript
from . import tagdb
from . import windows as wnd
from . import winfiles
from . import winobjects
from .common import check_text, crlf, read_window_index, script_lines, substitute_tag_names

LINKS = {'disable': 'Disable - Discrete Expression', 'visibility': 'Visibility - Discrete Expression'}
ACTION = 'Push Button - Action Script'
# Simple objects WindowMaker selects by a click inside their bounds. Wizards, symbols and
# cells refuse individual link edits; lines are too thin to click reliably.
CLICKABLE = {'Button', 'Text', 'Rectangle', 'Ellipse', 'Polygon', 'Bitmap'}
# Erase and Substitute Tags work on the whole selection, so wizards and symbols qualify too.
SELECTABLE = CLICKABLE | {'Wizard', 'Symbol'}

OFFLINE_ONLY_ACTIONS = frozenset({
    'move_resize_object',
    'style_object',
    'duplicate_object',
    'set_tooltip',
    'set_archestra_properties',
    'copy_object',
    'set_trend_pens',
})
WINDOWMAKER_ONLY_ACTIONS = frozenset()
DUAL_ACTIONS = frozenset({
    'delete_object',
    'substitute_strings',
    'substitute_tags',
    'set_link_expression',
    'set_action_script',
})
OFFLINE_ACTIONS = OFFLINE_ONLY_ACTIONS | DUAL_ACTIONS
TAGDB_REQUIRED_ACTIONS = frozenset({'substitute_tags', 'set_link_expression', 'set_action_script', 'set_trend_pens'})
QSCRIPT_COMPILED_ACTIONS = frozenset({'set_link_expression', 'set_action_script', 'set_trend_pens'})

GEOM_KEYS = ('dx', 'dy', 'x', 'y', 'width', 'height')
STYLE_KEYS = (
    'fill_color', 'fill_style', 'line_color', 'line_width', 'line_style',
    'font_height', 'font_name', 'font_weight', 'font_italic', 'recursive',
    'target_types', 'trend_bg_color', 'trend_border_color', 'trend_grid_color',
    'pen_colors', 'pen_widths',
)
MAX_OFFLINE_OBJECT_CHANGES = 500
_OFFLINE_ONLY_LINK_KEYS = frozenset({
    'link_kind', 'link_type', 'link_index', 'expected_type', 'trigger',
    'create_if_missing', 'visible_when_true',
})

# (required keys, optional keys) of each change.
ACTIONS = {
    'set_link_expression': (
        {'window', 'action', 'expression'},
        {
            'index', 'bbox', 'link', 'link_kind', 'link_type', 'link_index',
            'expected_type', 'create_if_missing', 'visible_when_true',
        },
    ),
    'set_action_script': (
        {'window', 'action', 'script'},
        {'index', 'bbox', 'trigger', 'link_index'},
    ),
    'substitute_strings': ({'window', 'action', 'strings'}, {'index', 'exact'}),
    'substitute_tags': ({'window', 'action', 'tags'}, {'index'}),
    'delete_object': ({'window', 'action'}, {'index', 'bbox'}),
    'move_resize_object': ({'window', 'action', 'index'}, set(GEOM_KEYS)),
    'style_object': ({'window', 'action', 'index'}, set(STYLE_KEYS)),
    'duplicate_object': ({'window', 'action', 'index'}, {'dx', 'dy'}),
    'set_tooltip': ({'window', 'action', 'index'}, {'tooltip'}),
    'set_archestra_properties': (
        {'window', 'action'},
        {'index', 'bbox', 'custom_properties', 'substitute_strings', 'instance_name'},
    ),
    'copy_object': (
        {'window', 'action', 'source_window'},
        {'source_index', 'source_bbox', 'dx', 'dy', 'x', 'y', 'width', 'height', 'instance_name'},
    ),
    'set_trend_pens': (
        {'window', 'action', 'pens'},
        {'index', 'bbox'},
    ),
}
# Where a window report prints tag references: link fields, and wizard properties of these types.
TAG_FIELDS = re.compile(r'^((?:Expression|Tagname)\s*:\s*)(.*)$')
TAG_PROPERTY_TYPES = ('EXPRESSION', 'STATEMENT')
TAG_NAME = re.compile(r'^(?=.{1,32}$)[A-Za-z_$#@%&!?][A-Za-z0-9_$\-#@%&!?]*(?:\\[A-Za-z0-9_$\-#@%&!?]+)*$')


def window_digest(project: Path) -> str:
    """Fingerprint window bytes, the index and the positional ArchestrA symbol map."""
    digest = hashlib.sha256()
    files = [project / 'ww_wdws.ndx', project / 'MappingTable.aaMap', *project.glob('win*.win')]
    for path in sorted(files, key=lambda p: p.name.lower()):
        if path.is_file():
            digest.update(path.name.lower().encode() + b'\0' + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def report_pages(report: Path) -> dict[str, Path]:
    """Window title -> report page inside ``report`` (never outside it)."""
    index = report / 'appinfo.txt'
    if not index.is_file():
        raise ValueError('The window report has no index')
    pages = {}
    root = report.resolve()
    for title, name in wnd.report_windows(index.read_bytes()).items():
        page = (report / name).resolve()
        if not page.is_relative_to(root):
            raise ValueError('Report file outside the task folder')
        pages[title] = page
    return pages


def collapse(line: str) -> str:
    return re.sub(r'\s+', ' ', line).strip()


def box(obj: dict):
    loc = obj.get('location')
    return (loc['x'], loc['y'], loc['x'] + loc['width'], loc['y'] + loc['height']) if loc else None


def click_target(objects: list[dict], index: int, allowed: set[str] = CLICKABLE,
                 ignore: set[int] | None = None) -> dict:
    """A point inside the target that no later (drawn on top) object covers, preferably no other object at all."""
    obj = objects[index]
    target = box(obj)
    if obj['type'] not in allowed:
        raise ValueError(f'Object {index} is a {obj["type"]}; only {sorted(allowed)} can be selected for this change'
                         + ('' if 'Wizard' in allowed else
                            ' (link and script edits of wizards, symbols and cells are not supported; '
                            'substitute_tags and delete_object do accept wizards and symbols)'))
    if target is None:
        raise ValueError(f'Object {index} has no location in the report')
    left, top, right, bottom = target
    if left < 0 or top < 0:
        raise ValueError(f'Object {index} lies outside the window (x={left}, y={top}) and cannot be clicked')
    if right - left < 4 or bottom - top < 4:
        raise ValueError(f'Object {index} is too small to select reliably')
    ignored = ignore or set()
    same = [i for i, o in enumerate(objects) if i != index and i not in ignored and o.get('location') == obj['location']]
    if same:
        raise ValueError(f'Objects {same} share the location of object {index}; the selection could not be verified')
    others = [(i, box(o)) for i, o in enumerate(objects) if i != index and i not in ignored and box(o)]

    def covered(x, y, candidates):
        return any(b[0] <= x < b[2] and b[1] <= y < b[3] for _, b in candidates)

    step_x, step_y = max(2, (right - left) // 40), max(2, (bottom - top) // 40)
    points = [((left + right) // 2, (top + bottom) // 2)]
    points += [(x, y) for y in range(top + 2, bottom - 1, step_y) for x in range(left + 2, right - 1, step_x)]
    above = [(i, b) for i, b in others if i > index]
    for candidates in (others, above):
        for x, y in points:
            if not covered(x, y, candidates):
                return {'x': left, 'y': top, 'width': right - left, 'height': bottom - top, 'px': x, 'py': y}
    raise ValueError(f'Object {index} is completely covered by objects drawn on top of it; it cannot be clicked')


def check_activex(window: str, objects: list[dict]):
    """WindowMaker reports an ActiveX control whose class is not registered on this PC as "Unknown".
    Saving such a window resets its CLSID to zeros (observed on InTouch 10.5), destroying the control."""
    missing = []
    for i, obj in enumerate(objects):
        props = {p.get('name'): p.get('value', '') for p in obj.get('wizard_properties', [])}
        clsid = props.get('wcCLSID', '')
        if obj['properties'].get('Object Name') == 'Unknown' and clsid and set(clsid) - set('{}-0'):
            missing.append(f'{i} ({props.get("wcBaseClassName") or "?"} {clsid})')
    if missing:
        raise ValueError(f'{window!r} contains ActiveX controls that are not registered on this PC: {missing}. '
                         'Saving the window would erase them; install/register those controls first.')


def fingerprint(obj: dict) -> dict:
    return {'raw': list(obj['raw']), 'statements': [l.get('statement') for l in obj['links']]}


def replace_field(raw: list[str], start: int, field: str, value: str) -> int:
    """Replace the first ``field :`` line at or after ``start``; return its index."""
    pattern = re.compile(rf'^({re.escape(field)}\s*:)(.*)$')
    for i in range(start, len(raw)):
        if pattern.match(raw[i]):
            raw[i] = pattern.sub(lambda m: m.group(1) + value, raw[i])
            return i
        if i > start and raw[i] == 'Link:':
            break
    raise ValueError(f'{field} not found in the report entry')


def substitute_tags_in(fingerprint_: dict, tags: dict[str, str]) -> dict:
    """The report entry of an object after Substitute Tags: link Expression/Tagname fields, link
    statements and wizard EXPRESSION/STATEMENT property values change; nothing else does."""
    raw, mode, data_type, in_value = [], None, None, False
    for line in fingerprint_['raw']:
        if line == 'Link:':
            mode, in_value = 'link', False
        elif line == 'Property:':
            mode, data_type, in_value = 'property', None, False
        elif mode == 'property' and re.match(r'^Data Type\s*:', line):
            data_type = line.split(':', 1)[1].strip()
        elif mode == 'property' and re.match(r'^Value\s*:', line):
            in_value = data_type in TAG_PROPERTY_TYPES
            if in_value:
                prefix, value = re.match(r'^(Value\s*:\s*)(.*)$', line).groups()
                line = prefix + substitute_tag_names(value, tags)
            raw.append(line)
            continue
        elif mode == 'property' and in_value and not line.startswith(('Name:', 'Location:')):
            line = substitute_tag_names(line, tags)  # statement continuation lines
        if mode == 'link':
            match = TAG_FIELDS.match(line)
            if match:
                line = match.group(1) + substitute_tag_names(match.group(2), tags)
        raw.append(line)
    return {'raw': raw, 'statements': [substitute_tag_names(s, tags) if s else s for s in fingerprint_['statements']]}


def _check_index(number: int, window: str, objects: list, index) -> int:
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(objects):
        raise ValueError(f'Change {number}: index must be an object index of {window!r} (0-{len(objects) - 1})')
    return index


def _describe(obj: dict) -> str | None:
    return obj['properties'].get('Caption') or obj['properties'].get('Object Name')


def _has_offline_only_link_options(changes: list[dict]) -> bool:
    for change in changes:
        action = change.get('action')
        if action == 'set_link_expression':
            if any(
                change.get(k) is not None
                for k in (
                    'link_kind', 'link_type', 'link_index', 'expected_type',
                    'create_if_missing', 'visible_when_true',
                )
            ):
                return True
            if 'link' in change and change['link'] is not None and change['link'] not in LINKS:
                return True
        elif action == 'set_action_script':
            if any(change.get(k) is not None for k in ('trigger', 'link_index')):
                return True
    return False


def _check_offline_qscript_compilability(
    changes: list[dict],
    tag_by_name: dict[str, dict],
) -> str | None:
    """Return first ``UnsupportedQuickScriptError`` reason across compiled link/script changes, or ``None``."""
    tags_ci: dict[str, dict] = {}
    if isinstance(tag_by_name, dict):
        for raw_key, entry in tag_by_name.items():
            if not isinstance(entry, dict):
                continue
            ename = entry.get('name') or raw_key
            if isinstance(ename, str) and ename:
                tags_ci[ename.casefold()] = entry
            if isinstance(raw_key, str) and raw_key:
                tags_ci.setdefault(raw_key.casefold(), entry)

    for change in changes:
        action = change.get('action')
        if action == 'set_link_expression':
            expr = change.get('expression')
            if not isinstance(expr, str):
                return 'expression must be a string'
            raw_sel = change.get('link_type')
            if raw_sel is None:
                raw_sel = change.get('link_kind')
            if raw_sel is None:
                raw_sel = change.get('link')
            link_type_id = winobjects.resolve_link_type_id(raw_sel) if raw_sel is not None else None
            if link_type_id in winobjects.DIRECT_TAG_LINK_TYPES:
                tag_name = expr.strip()
                entry = tags_ci.get(tag_name.casefold())
                if entry is None:
                    return f'Unknown direct-link tag {tag_name!r}'
                continue
            exp_type = change.get('expected_type')
            if exp_type is None:
                exp_type = winobjects.infer_link_expected_type(link_type_id)
            ok, reason = qscript.can_compile_expression(expr, tag_by_name, expected_type=exp_type)
            if not ok:
                return reason
        elif action == 'set_action_script':
            script = change.get('script')
            if not isinstance(script, str):
                return 'script must be a string'
            ok, reason = qscript.can_compile_script(script, tag_by_name)
            if not ok:
                return reason
        elif action == 'set_trend_pens':
            raw_pens = change.get('pens')
            if not isinstance(raw_pens, dict) or not raw_pens:
                return 'pens must be a non-empty dict mapping pen 1..4 -> expression or None/""'
            for _raw_pen, raw_expr in raw_pens.items():
                if raw_expr is None or (isinstance(raw_expr, str) and not raw_expr.strip()):
                    continue
                if not isinstance(raw_expr, str):
                    return 'trend pen expression must be a string or None'
                ok, reason = qscript.can_compile_expression(raw_expr, tag_by_name, expected_type='real')
                if not ok:
                    return reason
    return None


def classify_execution_mode(
    changes: list[dict],
    *,
    has_win_files: bool = False,
    has_tagname_x: bool = False,
    tag_by_name: dict[str, dict] | None = None,
) -> str:
    """Classify an object change batch as ``'offline'`` or ``'windowmaker'``."""
    max_changes = MAX_OFFLINE_OBJECT_CHANGES if has_win_files else 30
    if not isinstance(changes, list) or not 1 <= len(changes) <= max_changes:
        raise ValueError(f'Supply between 1 and {max_changes} object changes')
    actions: set[str] = set()
    for number, change in enumerate(changes):
        if not isinstance(change, dict) or change.get('action') not in ACTIONS:
            raise ValueError(f'Change {number}: action must be one of {sorted(ACTIONS)}')
        actions.add(change['action'])
    has_offline_only = bool(actions & OFFLINE_ONLY_ACTIONS)
    has_wm_only = bool(actions & WINDOWMAKER_ONLY_ACTIONS)
    has_tagdb_actions = bool(actions & TAGDB_REQUIRED_ACTIONS)
    has_qscript_actions = bool(actions & QSCRIPT_COMPILED_ACTIONS)
    has_bbox = any(isinstance(c, dict) and c.get('bbox') is not None for c in changes)
    has_offline_link_opts = _has_offline_only_link_options(changes)
    requires_offline = has_offline_only or has_bbox or has_offline_link_opts

    if has_offline_only and has_wm_only:
        raise ValueError(
            f'Cannot mix offline-only object actions {sorted(actions & OFFLINE_ONLY_ACTIONS)} '
            f'with WindowMaker-only actions {sorted(actions & WINDOWMAKER_ONLY_ACTIONS)} in one batch; '
            'prepare and apply them separately'
        )
    if has_wm_only:
        if has_bbox:
            raise ValueError('bbox targeting is only supported in offline mode (cannot mix with WindowMaker actions)')
        return 'windowmaker'

    # If tag_by_name was supplied and any QuickScript expression/script cannot compile offline,
    # fall back cleanly to 'windowmaker' unless offline-only actions/options prevent fallback.
    if has_qscript_actions and has_win_files and has_tagname_x and tag_by_name is not None:
        uncompilable = _check_offline_qscript_compilability(changes, tag_by_name)
        if uncompilable is not None:
            if requires_offline:
                raise ValueError(
                    f'Cannot compile QuickScript offline ({uncompilable}) while batch also uses '
                    'offline-only actions or options; split the batch or simplify the expression/script'
                )
            return 'windowmaker'

    if requires_offline:
        if not has_win_files:
            if has_offline_only:
                raise ValueError(
                    f'Offline object actions {sorted(actions & OFFLINE_ONLY_ACTIONS)} require saved .win files '
                    'in the working copy'
                )
            raise ValueError('Offline object targeting/link options require saved .win files in the working copy')
        if has_tagdb_actions and not has_tagname_x:
            needed = sorted(actions & TAGDB_REQUIRED_ACTIONS)
            raise ValueError(
                f'Cannot mix offline-only object actions/options with {needed} when tagname.x is missing '
                'from the working copy; prepare and apply them separately'
            )
        return 'offline'

    if has_tagdb_actions:
        return 'offline' if (has_win_files and has_tagname_x) else 'windowmaker'
    return 'offline' if has_win_files else 'windowmaker'


def is_offline_plan(plan_or_info: dict) -> bool:
    """True when an object patch/plan executes 100% offline."""
    return isinstance(plan_or_info, dict) and plan_or_info.get('execution_mode') == 'offline'


def plan(pages: dict[str, dict], changes: list[dict]) -> tuple[list[dict], list[dict], dict]:
    """Validate changes against parsed report pages.

    Returns the driver job (one entry per window: deletions first, then link and script edits,
    then string and tag substitutions), a review and the expectation used by ``verify``.
    """
    if not isinstance(changes, list) or not 1 <= len(changes) <= 30:
        raise ValueError('Supply between 1 and 30 object changes')
    titles = {t.casefold(): t for t in pages}
    for number, change in enumerate(changes):
        if not isinstance(change, dict) or change.get('action') not in ACTIONS:
            raise ValueError(f'Change {number}: action must be one of {sorted(ACTIONS)}')
        action = change['action']
        if action in OFFLINE_ONLY_ACTIONS:
            raise ValueError(f'Change {number}: {action} runs offline via saved .win files, not WindowMaker UI driver')
        required, optional = ACTIONS[action]
        if set(change) - required - optional or not required <= set(change):
            raise ValueError(f'Change {number}: {action} takes {sorted(required | optional)}')
        if action in ('delete_object', 'set_link_expression', 'set_action_script'):
            if change.get('bbox') is not None:
                raise ValueError(f'Change {number}: {action} with bbox is only supported in offline mode')
            if 'index' not in change or change['index'] is None:
                raise ValueError(f'Change {number}: index (from read_window_report) is required')
        if action == 'set_link_expression':
            offline_opts = sorted(
                k for k in (
                    'link_kind', 'link_type', 'link_index', 'expected_type',
                    'create_if_missing', 'visible_when_true',
                )
                if change.get(k) is not None
            )
            if offline_opts:
                raise ValueError(f'Change {number}: set_link_expression option(s) {offline_opts} are only supported in offline mode')
            if 'link' not in change or change['link'] is None:
                raise ValueError(f'Change {number}: set_link_expression requires link in {sorted(LINKS)}')
        if action == 'set_action_script':
            offline_opts = sorted(k for k in ('trigger', 'link_index') if change.get(k) is not None)
            if offline_opts:
                raise ValueError(f'Change {number}: set_action_script option(s) {offline_opts} are only supported in offline mode')
        if str(change['window']).casefold() not in titles:
            raise ValueError(f'Change {number}: window {change["window"]!r} is not in the report')
    # Deleted objects are left out of every other change (and of whole-window substitutions).
    deleted: dict[str, set[int]] = {}
    for number, change in enumerate(changes):
        if change['action'] == 'delete_object':
            window = titles[str(change['window']).casefold()]
            index = _check_index(number, window, pages[window]['objects'], change['index'])
            if index in deleted.setdefault(window, set()):
                raise ValueError(f'Change {number}: object {index} of {window!r} is deleted twice')
            deleted[window].add(index)
    groups: dict[str, dict] = {}
    review, seen = [], set()
    # Tag substitution runs last in WindowMaker, so it is also applied last to the expectation.
    ordered = sorted(enumerate(changes), key=lambda item: item[1]['action'] == 'substitute_tags')
    for number, change in ordered:
        action = change['action']
        window = titles[str(change['window']).casefold()]
        page = pages[window]
        if window not in groups:
            check_activex(window, page['objects'])
        group = groups.setdefault(window, {'window': window, 'ops': [], 'deletes': [], 'strings': None, 'tags': None,
                                           'expected': [fingerprint(o) for o in page['objects']],
                                           'location_may_change': set()})
        objects = page['objects']
        gone = deleted.get(window, set())
        index = change.get('index')
        if index is None and action not in ('substitute_strings', 'substitute_tags'):
            raise ValueError(f'Change {number}: index (from read_window_report) is required')
        if index is not None:
            _check_index(number, window, objects, index)
            if index in gone and action != 'delete_object':
                raise ValueError(f'Change {number}: object {index} of {window!r} is also deleted')
        obj = objects[index] if index is not None else None
        allowed = SELECTABLE if action in ('substitute_tags', 'delete_object') else CLICKABLE
        ignore = {i for i in gone if i > index} if action == 'delete_object' else gone
        target = click_target(objects, index, allowed, ignore=ignore) if obj is not None else None
        if action == 'delete_object':
            key = (window, index, 'delete')
            group['deletes'].append((index, {'id': number, 'op': 'delete', 'target': target}))
            review.append({'change': number, 'window': window, 'index': index, 'object': obj['type'],
                           'caption': _describe(obj), 'location': obj.get('location'),
                           'property': 'object (deleted)', 'before': obj['type'], 'after': None,
                           'links': [l['type'] for l in obj['links']]})
        elif action == 'substitute_tags':
            tags = change['tags']
            if not isinstance(tags, dict) or not 1 <= len(tags) <= 50:
                raise ValueError(f'Change {number}: tags must map 1-50 current tag names to new ones')
            if group['tags'] is not None:
                raise ValueError(f'Change {number}: merge all tag substitutions of {window!r} into one change')
            for old, new in tags.items():
                for value, what in ((old, 'current tag'), (new, 'new tag')):
                    if not isinstance(value, str) or not TAG_NAME.fullmatch(value):
                        raise ValueError(f'Change {number}: {what} {value!r} is not an InTouch tag name')
                if old.casefold() == new.casefold():
                    raise ValueError(f'Change {number}: {old!r} is replaced by itself')
            if len({o.casefold() for o in tags}) != len(tags):
                raise ValueError(f'Change {number}: a tag is listed twice')
            scope = [index] if index is not None else [i for i in range(len(objects)) if i not in gone]
            key = (window, 'tags')
            for old, new in tags.items():
                hits = []
                for i in scope:
                    single = substitute_tags_in(group['expected'][i], {old: new})
                    if single != group['expected'][i]:
                        hits.append(i)
                if not hits:
                    raise ValueError(f'Change {number}: no link or wizard property of '
                                     f'{"object %d" % index if obj else repr(window)} uses tag {old!r}')
            for i in scope:
                current = group['expected'][i]
                used = [o for o in tags if substitute_tags_in(current, {o: tags[o]}) != current]
                if not used:
                    continue
                group['expected'][i] = substitute_tags_in(current, tags)
                review.append({'change': number, 'window': window, 'index': i, 'object': objects[i]['type'],
                               'caption': _describe(objects[i]), 'location': objects[i].get('location'),
                               'property': 'tag references', 'before': used, 'after': [tags[o] for o in used]})
            group['tags'] = {'id': number, 'op': 'tags', 'target': target, 'tags': dict(tags)}
        elif action == 'set_link_expression':
            if change['link'] not in LINKS:
                raise ValueError(f'Change {number}: link must be one of {sorted(LINKS)}')
            kind = LINKS[change['link']]
            matches = [k for k, l in enumerate(obj['links']) if l['type'] == kind]
            if len(matches) != 1:
                raise ValueError(f'Change {number}: object {index} has no {kind} link to edit (adding links is not supported)')
            before = obj['links'][matches[0]]['fields'].get('Expression', '')
            expression = check_text(change['expression'], 'expression', 1023)
            if collapse(expression) == collapse(before):
                raise ValueError(f'Change {number}: the expression is unchanged')
            key = (window, index, 'link', change['link'])
            raw = group['expected'][index]['raw']
            type_pattern = re.compile(rf'^Type\s*:\s*{re.escape(kind)}$')
            start = next((i for i, line in enumerate(raw) if type_pattern.match(line)), None)
            if start is None:
                raise ValueError(f'Change {number}: {kind} link entry not found in the report')
            replace_field(raw, start, 'Expression', expression)
            group['ops'].append({'id': number, 'op': 'link', 'link': change['link'], 'target': target,
                                 'before': before, 'expression': expression})
            review.append({'change': number, 'window': window, 'index': index, 'object': obj['type'],
                           'caption': obj['properties'].get('Caption'), 'location': obj.get('location'),
                           'property': f'{change["link"]} expression', 'before': before, 'after': expression})
        elif action == 'set_action_script':
            matches = [k for k, l in enumerate(obj['links']) if l['type'] == ACTION]
            if len(matches) != 1:
                raise ValueError(f'Change {number}: object {index} must have exactly one action script')
            link = obj['links'][matches[0]]
            script = check_text(change['script'], 'script', 16000, multiline=True)
            script = crlf(script)
            if script_lines(script) == script_lines(link.get('statement') or ''):
                raise ValueError(f'Change {number}: the script is unchanged')
            key = (window, index, 'action')
            group['expected'][index]['statements'][matches[0]] = script
            group['ops'].append({'id': number, 'op': 'action', 'target': target,
                                 'condition': link['fields'].get('Condition Type', ''),
                                 'before': link.get('statement') or '', 'script': script})
            review.append({'change': number, 'window': window, 'index': index, 'object': obj['type'],
                           'caption': obj['properties'].get('Caption'), 'location': obj.get('location'),
                           'property': f'action script ({link["fields"].get("Condition Type")})',
                           'before': link.get('statement'), 'after': script})
        else:
            strings = change['strings']
            if not isinstance(strings, dict) or not 1 <= len(strings) <= 50:
                raise ValueError(f'Change {number}: strings must map 1-50 current strings to new ones')
            if group['strings'] is not None:
                raise ValueError(f'Change {number}: merge all string substitutions of {window!r} into one change')
            scope = [index] if index is not None else [i for i in range(len(objects)) if i not in gone]
            key = (window, 'strings')
            for old, new in strings.items():
                check_text(old, 'current string', 131)
                check_text(new, 'new string', 131)
                if old == new:
                    raise ValueError(f'Change {number}: {old!r} is replaced by itself')
                hits = [i for i in scope if objects[i]['properties'].get('Caption') == old]
                if not hits:
                    raise ValueError(f'Change {number}: no caption equal to {old!r} in {"object %d" % index if obj else window!r}')
                for i in hits:
                    raw = group['expected'][i]['raw']
                    replace_field(raw, 0, 'Caption', new)
                    if objects[i]['type'] == 'Text':
                        group['location_may_change'].add(i)  # text bounds follow the caption
                    review.append({'change': number, 'window': window, 'index': i, 'object': objects[i]['type'],
                                   'location': objects[i].get('location'), 'property': 'caption',
                                   'before': old, 'after': new})
            group['strings'] = {'id': number, 'op': 'strings', 'target': target,
                                'strings': dict(strings)}
        if key in seen:
            raise ValueError(f'Change {number}: the same property is changed twice')
        seen.add(key)
    driver, expected = [], {}
    for window, group in groups.items():
        # Deleting topmost objects first leaves later click points valid: removing an object never covers another.
        deletes = [op for _, op in sorted(group['deletes'], key=lambda item: item[0], reverse=True)]
        ops = (deletes + group['ops'] + ([group['strings']] if group['strings'] else [])
               + ([group['tags']] if group['tags'] else []))
        driver.append({'window': window, 'ops': ops})
        gone = deleted.get(window, set())
        kept = [i for i in range(len(group['expected'])) if i not in gone]
        position = {old: new for new, old in enumerate(kept)}  # report index after the deletions
        changed = {position[r['index']] for r in review if r['window'] == window and r['index'] in position}
        expected[window] = {'objects': [group['expected'][i] for i in kept], 'changed': sorted(changed),
                            'location_may_change': sorted(position[i] for i in group['location_may_change']
                                                          if i in position),
                            'deleted': sorted(gone)}
    return driver, review, expected


def compare_object(want: dict, got: dict, loose: bool, location_free: bool) -> bool:
    """Untargeted objects must match exactly. A targeted one may differ in spacing and letter case
    (WindowMaker prints tag names as the dictionary spells them)."""
    def lines(raw):
        kept = [l for l in raw if not (location_free and l.startswith('Location:'))]
        return [collapse(l).casefold() for l in kept] if loose else kept
    if lines(want['raw']) != lines(got['raw']) or len(want['statements']) != len(got['statements']):
        return False
    if loose:
        return all([l.casefold() for l in script_lines(a or '')] == [l.casefold() for l in script_lines(b or '')]
                   for a, b in zip(want['statements'], got['statements']))
    return want['statements'] == got['statements']


def verify(expected: dict, before: dict[str, Path], after: dict[str, Path]) -> tuple[list[dict], dict]:
    """Return (differences, details) between the expectation and the report exported after the edit."""
    differences, details = [], {}
    if sorted(before, key=str.casefold) != sorted(after, key=str.casefold):
        differences.append({'problem': 'window list changed', 'before': sorted(before), 'after': sorted(after)})
        return differences, details
    for title, page in before.items():
        if title in expected:
            continue
        if wnd.report_lines(page.read_bytes()) != wnd.report_lines(after[title].read_bytes()):
            differences.append({'window': title, 'problem': 'a window that was not edited changed'})
    for title, want in expected.items():
        old = wnd.parse_report(before[title].read_bytes())
        new = wnd.parse_report(after[title].read_bytes())
        if old['window_scripts'] != new['window_scripts']:
            differences.append({'window': title, 'problem': 'window scripts changed'})
        if len(new['objects']) != len(want['objects']):
            differences.append({'window': title, 'problem': 'object count differs from the plan',
                                'expected': len(want['objects']), 'after': len(new['objects']),
                                'deleted': want.get('deleted', [])})
            continue
        for i, (wanted, obj) in enumerate(zip(want['objects'], new['objects'])):
            changed = i in want['changed']
            free = i in want['location_may_change']
            if not compare_object(wanted, fingerprint(obj), changed, free):
                differences.append({'window': title, 'index': i, 'type': obj['type'],
                                    'problem': 'differs from the plan' if changed else 'an object that was not targeted changed',
                                    'expected': wanted['raw'][:12], 'actual': obj['raw'][:12]})
        details[title] = {'tags_added': sorted(set(new['tags']) - set(old['tags'])),
                          'tags_removed': sorted(set(old['tags']) - set(new['tags'])),
                          'new_locations': {i: new['objects'][i].get('location') for i in want['location_may_change']}}
    return differences, details


# ------------------------------------------------------------------ 100% offline lossless object ops


def _offline_object_summary(obj: winobjects.WinObject) -> dict:
    summary = {
        'type': obj.object_type,
        'location': obj.location,
        'caption': obj.caption,
        'tooltip': obj.tooltip,
        'brush': obj.brush,
        'pen': obj.pen,
        'font': obj.font,
        'links': obj.links,
    }
    arch = obj.archestra
    if arch is not None:
        summary['archestra'] = arch
    wiz = obj.wizard
    if wiz is not None:
        summary['wizard'] = wiz
    ax = obj.activex
    if ax is not None:
        summary['activex'] = ax
    trend = obj.trend
    if trend is not None:
        summary['trend'] = trend
    return summary


def _resolve_offline_target(
    number: int,
    title: str,
    doc: winobjects.WinDocument,
    change: dict,
    *,
    action: str,
) -> int:
    """Resolve an object index in ``doc`` from ``index`` OR an exact unambiguous ``bbox``."""
    has_idx = change.get('index') is not None
    has_bbox = change.get('bbox') is not None
    if has_idx == has_bbox:
        raise ValueError(f'Change {number}: {action} requires exactly one of index or bbox')
    if has_idx:
        return _check_index(number, title, doc.objects, change['index'])
    raw_bbox = change['bbox']
    if (
        not isinstance(raw_bbox, (list, tuple))
        or len(raw_bbox) != 4
        or any(isinstance(v, bool) or not isinstance(v, int) for v in raw_bbox)
    ):
        raise ValueError(f'Change {number}: {action} bbox must be [x, y, width, height] integers')
    target_xywh = tuple(raw_bbox)
    matches = [
        i for i, o in enumerate(doc.objects)
        if o.bbox is not None and (o.x, o.y, o.width, o.height) == target_xywh
    ]
    if not matches:
        raise ValueError(f'Change {number}: no object in {title!r} matches exact bbox {list(target_xywh)}')
    if len(matches) > 1:
        raise ValueError(
            f'Change {number}: ambiguous bbox {list(target_xywh)} in {title!r} matches indices {matches}'
        )
    return matches[0]


def _collect_archestra_raw_names(obj: winobjects.WinObject) -> list[str]:
    names: list[str] = []
    arch = obj.archestra
    if arch and arch.get('raw_name'):
        names.append(arch['raw_name'])
    for child in obj.children:
        names.extend(_collect_archestra_raw_names(child))
    return names


def _resolve_offline_source_target(
    number: int,
    source_title: str,
    src_doc: winobjects.WinDocument,
    change: dict,
) -> int:
    has_idx = change.get('source_index') is not None
    has_bbox = change.get('source_bbox') is not None
    if has_idx == has_bbox:
        raise ValueError(f'Change {number}: copy_object requires exactly one of source_index or source_bbox')
    if has_idx:
        return _check_index(number, source_title, src_doc.objects, change['source_index'])
    return _resolve_offline_target(
        number,
        source_title,
        src_doc,
        {'bbox': change['source_bbox']},
        action='copy_object',
    )


def apply_offline_ops_bytes(
    data: bytes,
    ops: list[dict],
    *,
    tag_by_name: dict[str, dict] | None = None,
    source_docs: dict[str, winobjects.WinDocument] | None = None,
    target_window_number: int | None = None,
    symbol_local_indices: dict[str, int] | None = None,
) -> tuple[bytes, dict]:
    """Apply planned offline object ops (including QuickScript-compiled links/scripts, ArchestrA edits, copy_object, and ``substitute_tags``)."""
    cur = data
    before_doc = winobjects.parse_win(data)
    per_op_results: list[dict] = []
    warnings: list[str] = []

    for op in ops:
        op_name = op.get('op') or op.get('action')
        if op_name == 'substitute_tags':
            if tag_by_name is None:
                raise ValueError('substitute_tags requires tag_by_name from tagname.x')
            cur, sub_res = bytecode.substitute_tags_in_win_bytes(
                cur,
                op['tags'],
                tag_by_name,
                object_index=op.get('object_index'),
            )
            per_op_results.append({'op': 'substitute_tags', **sub_res})
            for w in sub_res.get('warnings', ()):
                if w not in warnings:
                    warnings.append(w)
        else:
            cur, step_res = winobjects.apply_object_ops_bytes(
                cur,
                [op],
                tag_by_name=tag_by_name,
                compile_expression=qscript.compile_expression,
                compile_script=qscript.compile_script,
                source_docs=source_docs,
                target_window_number=target_window_number,
                symbol_local_indices=symbol_local_indices,
            )
            per_op_results.extend(step_res['results'])

    after_doc = winobjects.parse_win(cur)
    return cur, {
        'ops_applied': len(per_op_results),
        'object_count_before': len(before_doc.objects),
        'object_count_after': len(after_doc.objects),
        'changed': cur != data,
        'results': per_op_results,
        'warnings': warnings,
    }


def plan_offline(
    app: Path,
    changes: list[dict],
    *,
    tag_by_name: dict[str, dict] | None = None,
) -> dict:
    """Validate and dry-run lossless offline object edits directly against ``.win`` files in ``app``.

    Supports all 12 offline actions (``delete_object``, ``substitute_strings``, ``move_resize_object``,
    ``style_object``, ``duplicate_object``, ``set_tooltip``, ``set_archestra_properties``,
    ``copy_object``, ``set_trend_pens``, ``substitute_tags``, ``set_link_expression``, and
    ``set_action_script``) without launching WindowMaker.
    """
    if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_OFFLINE_OBJECT_CHANGES:
        raise ValueError(f'Supply between 1 and {MAX_OFFLINE_OBJECT_CHANGES} object changes')

    entries = read_window_index(app)
    by_cf = {e['title'].casefold(): e for e in entries}

    # Pre-validate actions, keys, target windows, and source windows.
    needs_tagdb = False
    for number, change in enumerate(changes):
        if not isinstance(change, dict) or change.get('action') not in ACTIONS:
            raise ValueError(f'Change {number}: action must be one of {sorted(ACTIONS)}')
        action = change['action']
        if action not in OFFLINE_ACTIONS:
            raise ValueError(f'Change {number}: {action} is not supported in offline mode')
        if action in TAGDB_REQUIRED_ACTIONS:
            needs_tagdb = True
        required, optional = ACTIONS[action]
        if set(change) - required - optional or not required <= set(change):
            raise ValueError(f'Change {number}: {action} takes {sorted(required | optional)}')
        win_key = str(change['window']).casefold()
        if win_key not in by_cf:
            raise ValueError(f'Change {number}: window {change["window"]!r} is not in ww_wdws.ndx')
        win_path = winfiles.window_file_path(app, by_cf[win_key]['number'])
        if not win_path.is_file():
            raise ValueError(f'Change {number}: window file {win_path.name} is missing on disk')
        if action == 'copy_object':
            src_key = str(change['source_window']).casefold()
            if src_key not in by_cf:
                raise ValueError(
                    f'Change {number}: source_window {change["source_window"]!r} is not in ww_wdws.ndx'
                )
            src_path = winfiles.window_file_path(app, by_cf[src_key]['number'])
            if not src_path.is_file():
                raise ValueError(f'Change {number}: source window file {src_path.name} is missing on disk')

    if needs_tagdb and tag_by_name is None:
        tag_by_name = tagdb.read_tagname_x(app)['by_name']

    # Parse each referenced target and source .win file once (pre-edit snapshots).
    docs: dict[str, tuple[int, Path, bytes, winobjects.WinDocument]] = {}
    source_docs_map: dict[str, winobjects.WinDocument] = {}
    for change in changes:
        for wkey_field in ('window', 'source_window'):
            wname = change.get(wkey_field)
            if not wname:
                continue
            entry = by_cf[str(wname).casefold()]
            title = entry['title']
            if title not in docs:
                win_path = winfiles.window_file_path(app, entry['number'])
                raw = win_path.read_bytes()
                parsed_doc = winobjects.parse_win(raw)
                docs[title] = (entry['number'], win_path, raw, parsed_doc)
                source_docs_map[title.casefold()] = parsed_doc
                source_docs_map[win_path.name.casefold()] = parsed_doc

    # Resolve all deletions first so we catch duplicates and conflicts with other edits.
    deleted: dict[str, set[int]] = {}
    resolved_deletes: dict[int, int] = {}
    for number, change in enumerate(changes):
        if change['action'] != 'delete_object':
            continue
        title = by_cf[str(change['window']).casefold()]['title']
        doc = docs[title][3]
        idx = _resolve_offline_target(number, title, doc, change, action='delete_object')
        if idx in deleted.setdefault(title, set()):
            raise ValueError(f'Change {number}: object {idx} of {title!r} is deleted twice')
        deleted[title].add(idx)
        resolved_deletes[number] = idx

    # Group ops per window in index-safe order:
    # edits (incl. link/script edits & indexed substitute_tags) -> duplicates -> deletes (descending index) -> whole-window substitute_tags.
    grouped_edits: dict[str, list[tuple[int, dict]]] = {}
    grouped_dups: dict[str, list[tuple[int, dict]]] = {}
    grouped_deletes: dict[str, list[tuple[int, int, dict]]] = {}
    grouped_win_tagsubs: dict[str, list[tuple[int, dict]]] = {}
    window_order: list[str] = []

    for number, change in enumerate(changes):
        title = by_cf[str(change['window']).casefold()]['title']
        if title not in window_order:
            window_order.append(title)
        doc = docs[title][3]
        gone = deleted.get(title, set())
        action = change['action']

        if action == 'delete_object':
            idx = resolved_deletes[number]
            grouped_deletes.setdefault(title, []).append((idx, number, {'op': 'delete_object', 'object_index': idx}))
            continue

        if action in ('set_link_expression', 'set_action_script', 'set_archestra_properties', 'set_trend_pens'):
            index = _resolve_offline_target(number, title, doc, change, action=action)
            if index in gone:
                raise ValueError(f'Change {number}: object {index} of {title!r} is also deleted')
        elif action == 'copy_object':
            index = None
        else:
            index = change.get('index')
            if index is not None:
                index = _check_index(number, title, doc.objects, index)
                if index in gone:
                    raise ValueError(f'Change {number}: object {index} of {title!r} is also deleted')

        if action == 'move_resize_object':
            op: dict = {'op': 'move_resize_object', 'object_index': index}
            for key in GEOM_KEYS:
                if change.get(key) is not None:
                    op[key] = change[key]
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'style_object':
            op = {'op': 'style_object', 'object_index': index}
            for key in STYLE_KEYS:
                if change.get(key) is not None:
                    op[key] = change[key]
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'duplicate_object':
            op = {'op': 'duplicate_object', 'object_index': index}
            if change.get('dx') is not None:
                op['dx'] = change['dx']
            if change.get('dy') is not None:
                op['dy'] = change['dy']
            grouped_dups.setdefault(title, []).append((number, op))
        elif action == 'set_tooltip':
            raw_tip = change.get('tooltip')
            if raw_tip is not None and raw_tip != '':
                raw_tip = check_text(raw_tip, 'tooltip', 130)
            op = {'op': 'set_tooltip', 'object_index': index, 'tooltip': raw_tip}
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'set_archestra_properties':
            op = {'op': 'set_archestra_properties', 'object_index': index}
            for key in ('custom_properties', 'substitute_strings', 'instance_name'):
                if change.get(key) is not None:
                    op[key] = change[key]
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'copy_object':
            src_entry = by_cf[str(change['source_window']).casefold()]
            src_title = src_entry['title']
            src_num, src_path, _src_raw, src_doc = docs[src_title]
            src_idx = _resolve_offline_source_target(number, src_title, src_doc, change)
            op = {
                'op': 'copy_object',
                'source_window': src_title,
                'source_file': src_path.name,
                'source_index': src_idx,
            }
            for key in (*GEOM_KEYS, 'instance_name'):
                if change.get(key) is not None:
                    op[key] = change[key]
            grouped_dups.setdefault(title, []).append((number, op))
        elif action == 'set_trend_pens':
            raw_pens = change.get('pens')
            if not isinstance(raw_pens, dict) or not raw_pens:
                raise ValueError(
                    f'Change {number}: set_trend_pens requires a non-empty pens dict mapping pen 1..4 -> expression or None/""'
                )
            cleaned_pens: dict[str, str | None] = {}
            for raw_pen, raw_expr in raw_pens.items():
                try:
                    pen_num = int(raw_pen) if not isinstance(raw_pen, bool) else -1
                except (TypeError, ValueError) as exc:
                    raise ValueError(f'Change {number}: set_trend_pens invalid pen number {raw_pen!r}') from exc
                if not (1 <= pen_num <= 4):
                    raise ValueError(
                        f'Change {number}: set_trend_pens pen number must be in 1..4, got {raw_pen!r}'
                    )
                pen_key = str(pen_num)
                if pen_key in cleaned_pens:
                    raise ValueError(f'Change {number}: set_trend_pens duplicate pen number {pen_num}')
                if raw_expr is None or (isinstance(raw_expr, str) and not raw_expr.strip()):
                    cleaned_pens[pen_key] = None
                else:
                    cleaned_pens[pen_key] = check_text(raw_expr, f'pen {pen_num} expression', 1023)
            op = {'op': 'set_trend_pens', 'object_index': index, 'pens': cleaned_pens}
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'set_link_expression':
            expression = check_text(change['expression'], 'expression', 1023)
            op = {'op': 'set_link_expression', 'object_index': index, 'expression': expression}
            for key in (
                'link', 'link_kind', 'link_type', 'link_index', 'expected_type',
                'create_if_missing', 'visible_when_true',
            ):
                if change.get(key) is not None:
                    op[key] = change[key]
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'set_action_script':
            script = crlf(check_text(change['script'], 'script', 16000, multiline=True, required=False))
            op = {'op': 'set_action_script', 'object_index': index, 'script': script}
            for key in ('trigger', 'link_index'):
                if change.get(key) is not None:
                    op[key] = change[key]
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'substitute_strings':
            strings = change['strings']
            if not isinstance(strings, dict) or not 1 <= len(strings) <= 50:
                raise ValueError(f'Change {number}: strings must map 1-50 current strings to new ones')
            cleaned: dict[str, str] = {}
            for old, new in strings.items():
                check_text(old, 'current string', 131)
                check_text(new, 'new string', 131)
                if old == new:
                    raise ValueError(f'Change {number}: {old!r} is replaced by itself')
                cleaned[old] = new
            op = {'op': 'substitute_strings', 'strings': cleaned, 'exact': bool(change.get('exact', False))}
            if index is not None:
                op['object_index'] = index
            grouped_edits.setdefault(title, []).append((number, op))
        elif action == 'substitute_tags':
            tags = change['tags']
            if not isinstance(tags, dict) or not 1 <= len(tags) <= 50:
                raise ValueError(f'Change {number}: tags must map 1-50 current tag names to new ones')
            for old, new in tags.items():
                for value, what in ((old, 'current tag'), (new, 'new tag')):
                    if not isinstance(value, str) or not TAG_NAME.fullmatch(value):
                        raise ValueError(f'Change {number}: {what} {value!r} is not an InTouch tag name')
                if old.casefold() == new.casefold():
                    raise ValueError(f'Change {number}: {old!r} is replaced by itself')
            if len({o.casefold() for o in tags}) != len(tags):
                raise ValueError(f'Change {number}: a tag is listed twice')
            op = {'op': 'substitute_tags', 'tags': dict(tags)}
            if index is not None:
                op['object_index'] = index
                grouped_edits.setdefault(title, []).append((number, op))
            else:
                grouped_win_tagsubs.setdefault(title, []).append((number, op))

    # Track MappingTable.aaMap synchronization when copy_object copies any ArchestrASymbol.
    mapping_path = app / winobjects.MAPPING_TABLE_FILE
    mapping_obj = winobjects.read_archestra_mapping(app) if mapping_path.is_file() else None
    mapping_before_sha256: str | None = None
    mapping_expected_sha256: str | None = None
    mapping_updates: list[dict] = []
    mapping_touched = False
    symbol_indices_by_window: dict[str, dict[str, int]] = {}

    if mapping_obj is not None:
        mapping_before_bytes = mapping_path.read_bytes()
        for title in window_order:
            win_num = docs[title][0]
            for _cnum, op in grouped_dups.get(title, []):
                if op['op'] != 'copy_object':
                    continue
                src_doc = source_docs_map[op['source_file'].casefold()]
                raw_names = _collect_archestra_raw_names(src_doc.objects[op['source_index']])
                if not raw_names:
                    continue
                if mapping_before_sha256 is None:
                    mapping_before_sha256 = hashlib.sha256(mapping_before_bytes).hexdigest()
                win_sym_map = symbol_indices_by_window.setdefault(title, {})
                for rname in raw_names:
                    u0, changed_map = winobjects.ensure_window_symbol_mapping(mapping_obj, win_num, rname)
                    win_sym_map[rname.casefold()] = u0
                    if changed_map:
                        mapping_touched = True
                    mapping_updates.append({'window': title, 'window_number': win_num, 'raw_name': rname})
        if mapping_before_sha256 is not None:
            mapping_after_bytes = (
                winobjects.serialize_archestra_mapping(mapping_obj) if mapping_touched else mapping_before_bytes
            )
            mapping_expected_sha256 = hashlib.sha256(mapping_after_bytes).hexdigest()

    # Dry-run in memory per window to validate every parameter and capture exact expectations.
    planned_windows: list[dict] = []
    review_items: list[tuple[int, dict]] = []
    expected: dict[str, dict] = {}
    all_warnings: list[str] = []

    for title in window_order:
        win_num, win_path, raw_bytes, before_doc = docs[title]
        edits = grouped_edits.get(title, [])
        dups = grouped_dups.get(title, [])
        dels = sorted(grouped_deletes.get(title, []), key=lambda item: item[0], reverse=True)
        win_tagsubs = grouped_win_tagsubs.get(title, [])

        ordered_pairs: list[tuple[int, dict]] = (
            list(edits)
            + list(dups)
            + [(num, op) for _, num, op in dels]
            + list(win_tagsubs)
        )
        ops = [op for _, op in ordered_pairs]
        cur_bytes = raw_bytes
        per_op_results: list[dict] = []
        has_whole_window_tagsub = False
        win_sym_indices = symbol_indices_by_window.get(title)

        for change_num, op in ordered_pairs:
            op_name = op['op']
            try:
                if op_name == 'substitute_tags':
                    assert tag_by_name is not None
                    cur_bytes, sub_res = bytecode.substitute_tags_in_win_bytes(
                        cur_bytes,
                        op['tags'],
                        tag_by_name,
                        object_index=op.get('object_index'),
                    )
                    if op.get('object_index') is None:
                        has_whole_window_tagsub = True
                    per_op_results.append(sub_res)
                else:
                    cur_bytes, step_summary = winobjects.apply_object_ops_bytes(
                        cur_bytes,
                        [op],
                        tag_by_name=tag_by_name,
                        compile_expression=qscript.compile_expression,
                        compile_script=qscript.compile_script,
                        source_docs=source_docs_map,
                        target_window_number=win_num,
                        symbol_local_indices=win_sym_indices,
                    )
                    per_op_results.append(step_summary['results'][0])
            except qscript.UnsupportedQuickScriptError as exc:
                raise qscript.UnsupportedQuickScriptError(f'Window {title!r}: {exc}') from exc
            except ValueError as exc:
                raise ValueError(f'Window {title!r}: {exc}') from exc

        after_bytes = cur_bytes
        after_doc = winobjects.parse_win(after_bytes)

        for (change_num, op), op_res in zip(ordered_pairs, per_op_results):
            op_name = op['op']
            if op_name == 'set_link_expression':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'location': obj.location,
                    'property': f'{op_res["link_type"]} expression',
                    'link_type_id': op_res['link_type_id'],
                    'link_type': op_res['link_type'],
                    'before': op_res['before'],
                    'after': op_res['after'],
                    'bytecode_records': op_res.get('bytecode_records', 0),
                }))
            elif op_name == 'set_action_script':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'location': obj.location,
                    'property': f'action script ({op_res["trigger"]})',
                    'trigger': op_res['trigger'],
                    'before': op_res['before'],
                    'after': op_res['after'],
                    'bytecode_records': op_res.get('bytecode_records', 0),
                }))
            elif op_name == 'set_tooltip':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'location': obj.location,
                    'property': 'tooltip (Link 483)',
                    'before': op_res['before'],
                    'after': op_res['after'],
                }))
            elif op_name == 'substitute_tags':
                if op_res['text_replacements'] == 0 and op_res['bytecode_replacements'] == 0:
                    scope_label = f'object {op["object_index"]}' if 'object_index' in op else repr(title)
                    raise ValueError(
                        f'Change {change_num}: no link, expression, or script in {scope_label} uses {list(op["tags"])}'
                    )
                scope_idx = op.get('object_index')
                op_warnings = list(op_res.get('warnings', ()))
                for w in op_warnings:
                    msg = f'{title}: {w}'
                    if msg not in all_warnings:
                        all_warnings.append(msg)
                review_entry = {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': scope_idx,
                    'object': before_doc.objects[scope_idx].object_type if scope_idx is not None else 'window',
                    'property': 'tag references',
                    'before': list(op['tags'].keys()),
                    'after': list(op['tags'].values()),
                    'text_replacements': op_res['text_replacements'],
                    'bytecode_replacements': op_res['bytecode_replacements'],
                    'touched_objects': op_res['touched_objects'],
                }
                if op_warnings:
                    review_entry['warnings'] = op_warnings
                review_items.append((change_num, review_entry))
            elif op_name == 'substitute_strings':
                if op_res['changed_records'] == 0:
                    scope_label = f'object {op["object_index"]}' if 'object_index' in op else repr(title)
                    raise ValueError(
                        f'Change {change_num}: no caption or tooltip matched {list(op["strings"])} in {scope_label}'
                    )
                scope_idx = op.get('object_index')
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': scope_idx,
                    'object': before_doc.objects[scope_idx].object_type if scope_idx is not None else 'window',
                    'property': 'caption/tooltip',
                    'before': list(op['strings'].keys()),
                    'after': list(op['strings'].values()),
                    'changed_records': op_res['changed_records'],
                }))
            elif op_name == 'delete_object':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'location': obj.location,
                    'property': 'object (deleted)',
                    'before': obj.object_type,
                    'after': None,
                }))
            elif op_name == 'move_resize_object':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'property': 'location',
                    'before': op_res['before'],
                    'after': op_res['after'],
                }))
            elif op_name == 'style_object':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                before_style = {
                    'brush': obj.brush,
                    'pen': obj.pen,
                    'font': obj.font,
                }
                if obj.trend is not None:
                    before_style['trend'] = obj.trend
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'location': obj.location,
                    'property': 'style',
                    'before': before_style,
                    'after': op_res['updated'],
                }))
            elif op_name == 'set_trend_pens':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'location': obj.location,
                    'property': 'trend pens',
                    'before': op_res['before'],
                    'after': op_res['after'],
                    'bytecode_records': op_res.get('bytecode_records', 0),
                }))
            elif op_name == 'duplicate_object':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                rev_dup: dict = {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'new_index': op_res['new_index'],
                    'object': obj.object_type,
                    'caption': obj.caption,
                    'property': 'object (duplicated)',
                    'before': obj.location,
                    'after': op_res['location'],
                    'dx': op_res['dx'],
                    'dy': op_res['dy'],
                }
                if op_res.get('archestra') is not None:
                    rev_dup['archestra'] = op_res['archestra']
                review_items.append((change_num, rev_dup))
            elif op_name == 'set_archestra_properties':
                idx = op['object_index']
                obj = before_doc.objects[idx]
                review_items.append((change_num, {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'index': idx,
                    'object': obj.object_type,
                    'symbol_name': op_res['symbol_name'],
                    'instance_name': op_res['instance_name'],
                    'location': obj.location,
                    'property': 'archestra properties',
                    'before': op_res['before'],
                    'after': op_res['after'],
                }))
            elif op_name == 'copy_object':
                rev_copy: dict = {
                    'change': change_num,
                    'window': title,
                    'action': op_name,
                    'source_window': op['source_window'],
                    'source_index': op['source_index'],
                    'new_index': op_res['new_index'],
                    'object': op_res['type'],
                    'caption': op_res.get('caption'),
                    'property': f'object (copied from {op["source_window"]})',
                    'before': op_res['source_location'],
                    'after': op_res['location'],
                }
                if op_res.get('archestra') is not None:
                    rev_copy['archestra'] = op_res['archestra']
                review_items.append((change_num, rev_copy))

        planned_windows.append({
            'window': title,
            'number': win_num,
            'file': win_path.name,
            'ops': ops,
        })
        expected[title] = {
            'file': win_path.name,
            'number': win_num,
            'object_count_before': len(before_doc.objects),
            'object_count_after': len(after_doc.objects),
            'sha256_after': hashlib.sha256(after_bytes).hexdigest(),
            'objects_summary': [_offline_object_summary(o) for o in after_doc.objects],
            'whole_window_tag_sub': has_whole_window_tagsub,
        }

    review_items.sort(key=lambda item: item[0])
    plan_result: dict = {
        'execution_mode': 'offline',
        'windows': planned_windows,
        'review': [item for _, item in review_items],
        'expected': expected,
        'warnings': all_warnings,
        'uses_tagdb': needs_tagdb,
    }
    if mapping_before_sha256 is not None:
        plan_result['mapping_before_sha256'] = mapping_before_sha256
        plan_result['mapping_expected_sha256'] = mapping_expected_sha256
        plan_result['mapping_updates'] = mapping_updates
        plan_result['mapping_changed'] = mapping_touched
    return plan_result


def verify_offline(
    app: Path,
    expected: dict,
    untouched_before: dict[str, str],
    *,
    expected_mapping_sha256: str | None = None,
) -> tuple[list[dict], dict]:
    """Re-parse edited ``.win`` files (and ``MappingTable.aaMap`` when touched) to verify every planned offline object change."""
    differences: list[dict] = []
    details: dict[str, dict] = {}

    edited_files = {want['file'].casefold() for want in expected.values()}
    untouched_after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(app.glob('win*.win'))
        if p.name.casefold() not in edited_files
    }
    if untouched_after != untouched_before:
        differences.append({
            'problem': 'untouched window files changed',
            'before': sorted(untouched_before),
            'after': sorted(untouched_after),
        })

    mapping_after = None
    if expected_mapping_sha256 is not None:
        mpath = app / winobjects.MAPPING_TABLE_FILE
        if not mpath.is_file():
            differences.append({'problem': f'{winobjects.MAPPING_TABLE_FILE} missing after edit'})
        else:
            mraw = mpath.read_bytes()
            if hashlib.sha256(mraw).hexdigest() != expected_mapping_sha256:
                differences.append({
                    'problem': f'{winobjects.MAPPING_TABLE_FILE} digest differs from the plan',
                    'expected': expected_mapping_sha256,
                    'actual': hashlib.sha256(mraw).hexdigest(),
                })
            else:
                try:
                    mapping_after = winobjects.read_archestra_mapping(app)
                except ValueError as exc:
                    differences.append({
                        'problem': f'{winobjects.MAPPING_TABLE_FILE} failed to re-parse: {exc}',
                    })

    for title, want in expected.items():
        win_path = app / want['file']
        if not win_path.is_file():
            differences.append({'window': title, 'problem': 'edited window file missing', 'file': want['file']})
            continue
        actual_bytes = win_path.read_bytes()
        doc = winobjects.parse_win(actual_bytes)
        actual_summary = [_offline_object_summary(o) for o in doc.objects]
        if len(doc.objects) != want['object_count_after']:
            differences.append({
                'window': title,
                'problem': 'object count differs from the plan',
                'expected': want['object_count_after'],
                'actual': len(doc.objects),
            })
        elif actual_summary != want['objects_summary']:
            differences.append({
                'window': title,
                'problem': 're-parsed objects differ from the plan',
                'expected_count': len(want['objects_summary']),
                'actual_count': len(actual_summary),
            })
        elif hashlib.sha256(actual_bytes).hexdigest() != want['sha256_after']:
            differences.append({
                'window': title,
                'problem': 'edited window binary digest differs from the plan',
                'expected': want['sha256_after'],
                'actual': hashlib.sha256(actual_bytes).hexdigest(),
            })
        elif mapping_after is not None:
            wnum = want['number']
            win_syms = mapping_after['windows'].get(wnum, [])
            syms_table = mapping_after['symbols']
            for oi, obj in enumerate(doc.objects):
                arch = obj.archestra
                if not arch or not arch.get('structured'):
                    continue
                u0 = arch.get('local_symbol_index')
                if not isinstance(u0, int) or not (0 <= u0 < len(win_syms)):
                    differences.append({
                        'window': title,
                        'index': oi,
                        'problem': f'ArchestrA local_symbol_index {u0!r} out of range for {winobjects.MAPPING_TABLE_FILE}',
                    })
                elif syms_table[win_syms[u0]].casefold() != arch['raw_name'].casefold():
                    differences.append({
                        'window': title,
                        'index': oi,
                        'problem': (
                            f'ArchestrA symbol {arch["raw_name"]!r} does not match '
                            f'{winobjects.MAPPING_TABLE_FILE} entry {syms_table[win_syms[u0]]!r}'
                        ),
                    })
        details[title] = {
            'file': want['file'],
            'object_count_before': want['object_count_before'],
            'object_count_after': len(doc.objects),
        }

    return differences, details
