"""Window report parsing and planning of documented and offline window commands.

Reading: WindowMaker's ``.PRINTAPPLICATIONINFORMATION`` command writes one HTML
report and one PNG rendering per window. The report lists every object with its
location, colours, fonts, animation links and action scripts.

Writing: WindowMaker command files support WINDOWCREATE (XML), WINDOWDELETE and
WINDOWRENAME; a replacement is a delete followed by a create in the same command
file. Pure-Python offline window operations support ``delete``, ``rename``,
``duplicate``, ``update_properties``, and offline-buildable graphic ``create`` /
``replace`` screens (including CP1252 European/Spanish accented titles) without
launching WindowMaker.
"""
from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import unquote

from .common import (
    HEX_COLOR_RE,
    check_text,
    check_window_name,
    colorref_to_hex,
    parse_colorref,
)

HEX_COLOR = HEX_COLOR_RE

OFFLINE_WINDOW_OPS = frozenset({'delete', 'rename', 'duplicate', 'update_properties'})
OFFLINE_ONLY_WINDOW_OPS = frozenset({'duplicate', 'update_properties'})
WINDOWMAKER_WINDOW_OPS = frozenset({'create', 'replace'})
WINDOW_TYPES = frozenset({'Overlay', 'Replace', 'Popup'})
WINDOW_PROPERTY_KEYS = frozenset({'comment', 'bg_color', 'width', 'height', 'while_showing_ms', 'window_type'})


def validate_window_properties(properties: dict, *, allow_empty: bool = False) -> dict:
    """Validate and normalize offline window header property updates."""
    if not isinstance(properties, dict):
        raise ValueError('Window properties must be a dictionary')
    if not allow_empty and not properties:
        raise ValueError('Window properties must be a non-empty dictionary')
    unknown = sorted(k for k in properties if not isinstance(k, str) or k not in WINDOW_PROPERTY_KEYS)
    if unknown:
        raise ValueError(
            f'Unsupported window property keys: {unknown}. Allowed: {sorted(WINDOW_PROPERTY_KEYS)}'
        )
    normalized: dict = {}
    for key, value in properties.items():
        if key == 'comment':
            normalized[key] = check_text(value, 'comment', 255, multiline=False, required=False)
        elif key == 'bg_color':
            if not isinstance(value, str) or not HEX_COLOR_RE.fullmatch(value):
                raise ValueError(f"bg_color must be a '#RRGGBB' hex color string: {value!r}")
            normalized[key] = value.upper()
        elif key in ('width', 'height'):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10000:
                raise ValueError(f'{key} must be an integer between 1 and 10000: {value!r}')
            normalized[key] = value
        elif key == 'while_showing_ms':
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3600000:
                raise ValueError(f'while_showing_ms must be an integer between 0 and 3600000: {value!r}')
            normalized[key] = value
        elif key == 'window_type':
            if not isinstance(value, str) or value not in WINDOW_TYPES:
                raise ValueError(f'window_type must be one of {sorted(WINDOW_TYPES)}: {value!r}')
            normalized[key] = value
    return normalized


def _extract_action(change: dict) -> str:
    if not isinstance(change, dict):
        raise ValueError(f'Invalid window change {change!r}: expected a dictionary')
    if 'action' in change and 'op' in change:
        raise ValueError(f'Invalid window change {change!r}: specify either action or op, not both')
    action = change.get('action') if 'action' in change else change.get('op')
    if not isinstance(action, str) or action not in (OFFLINE_WINDOW_OPS | WINDOWMAKER_WINDOW_OPS):
        raise ValueError(
            f'Invalid window change {change!r}. Use create{{screen_id}}, replace{{window,screen_id}}, '
            'delete{window}, rename{window,new_name}, duplicate{window,new_name,properties?} or '
            'update_properties{window,properties}'
        )
    return action


def _normalize_change(change: dict, *, allow_plan_metadata: bool = False) -> dict:
    """Normalize a window change dict (accepting canonical 'action' and input aliases) to canonical form."""
    action = _extract_action(change)
    rest = {k: v for k, v in change.items() if k not in ('action', 'op')}
    if action == 'create':
        allowed = {'screen_id', 'title', 'properties'} if allow_plan_metadata else {'screen_id'}
        if 'screen_id' not in rest or not set(rest) <= allowed:
            raise ValueError(
                f'Invalid window change {change!r}. Use create{{screen_id}}, replace{{window,screen_id}}, '
                'delete{window}, rename{window,new_name}, duplicate{window,new_name,properties?} or '
                'update_properties{window,properties}'
            )
        normalized = {'action': 'create', 'screen_id': rest['screen_id']}
        if allow_plan_metadata:
            if 'title' in rest and rest['title'] is not None:
                normalized['title'] = rest['title']
            if 'properties' in rest and rest['properties'] is not None:
                normalized['properties'] = rest['properties']
        return normalized
    if action == 'replace':
        allowed = {'window', 'screen_id', 'title', 'properties'} if allow_plan_metadata else {'window', 'screen_id'}
        if not {'window', 'screen_id'} <= set(rest) or not set(rest) <= allowed:
            raise ValueError(
                f'Invalid window change {change!r}. Use create{{screen_id}}, replace{{window,screen_id}}, '
                'delete{window}, rename{window,new_name}, duplicate{window,new_name,properties?} or '
                'update_properties{window,properties}'
            )
        normalized = {'action': 'replace', 'window': rest['window'], 'screen_id': rest['screen_id']}
        if allow_plan_metadata:
            if 'title' in rest and rest['title'] is not None:
                normalized['title'] = rest['title']
            if 'properties' in rest and rest['properties'] is not None:
                normalized['properties'] = rest['properties']
        return normalized
    if action == 'delete':
        if set(rest) != {'window'}:
            raise ValueError(
                f'Invalid window change {change!r}. Use create{{screen_id}}, replace{{window,screen_id}}, '
                'delete{window}, rename{window,new_name}, duplicate{window,new_name,properties?} or '
                'update_properties{window,properties}'
            )
        return {'action': 'delete', 'window': rest['window']}
    if action == 'rename':
        if set(rest) != {'window', 'new_name'}:
            raise ValueError(
                f'Invalid window change {change!r}. Use create{{screen_id}}, replace{{window,screen_id}}, '
                'delete{window}, rename{window,new_name}, duplicate{window,new_name,properties?} or '
                'update_properties{window,properties}'
            )
        return {'action': 'rename', 'window': rest['window'], 'new_name': rest['new_name']}
    if action == 'duplicate':
        extra = set(rest) - {'window', 'source', 'new_name', 'title', 'properties'}
        has_src = ('window' in rest) + ('source' in rest)
        has_dst = ('new_name' in rest) + ('title' in rest)
        if extra or has_src != 1 or has_dst != 1:
            raise ValueError(
                f'Invalid duplicate change {change!r}. Use duplicate{{window|source,new_name|title,properties?}}'
            )
        source = rest['window'] if 'window' in rest else rest['source']
        new_name = rest['new_name'] if 'new_name' in rest else rest['title']
        normalized = {'action': 'duplicate', 'window': source, 'new_name': new_name}
        if 'properties' in rest and rest['properties'] is not None:
            props = validate_window_properties(rest['properties'], allow_empty=True)
            if props:
                normalized['properties'] = props
        return normalized
    # update_properties
    extra = set(rest) - {'window', 'title', 'properties'}
    has_win = ('window' in rest) + ('title' in rest)
    if extra or has_win != 1 or 'properties' not in rest:
        raise ValueError(
            f'Invalid update_properties change {change!r}. Use update_properties{{window|title,properties}}'
        )
    window = rest['window'] if 'window' in rest else rest['title']
    props = validate_window_properties(rest['properties'], allow_empty=False)
    return {'action': 'update_properties', 'window': window, 'properties': props}


def execution_mode(
    changes: list[dict],
    *,
    offline_screens: set[str] | frozenset[str] | None = None,
) -> str:
    """Classify a window change list as 'offline' or 'windowmaker'."""
    if not isinstance(changes, list) or not changes:
        raise ValueError('Supply at least one window change')
    if offline_screens is not None and not isinstance(offline_screens, (set, frozenset)):
        raise ValueError('offline_screens must be a set or frozenset of screen IDs')
    actions: set[str] = set()
    needs_windowmaker = False
    for change in changes:
        action = _extract_action(change)
        actions.add(action)
        if action in WINDOWMAKER_WINDOW_OPS:
            screen_id = change.get('screen_id')
            if not (
                offline_screens is not None
                and isinstance(screen_id, str)
                and bool(screen_id)
                and screen_id in offline_screens
            ):
                needs_windowmaker = True
    if needs_windowmaker and actions & OFFLINE_ONLY_WINDOW_OPS:
        raise ValueError(
            'Cannot mix WindowMaker create/replace with offline-only duplicate/update_properties '
            'in one batch; run them separately'
        )
    return 'windowmaker' if needs_windowmaker else 'offline'


def is_offline_plan(
    plan_or_changes: dict | list[dict],
    *,
    offline_screens: set[str] | frozenset[str] | None = None,
) -> bool:
    """True when a window plan dict or change list runs entirely offline."""
    if isinstance(plan_or_changes, dict):
        if 'execution_mode' in plan_or_changes and plan_or_changes['execution_mode'] is not None:
            mode = plan_or_changes['execution_mode']
            if mode not in ('offline', 'windowmaker'):
                raise ValueError(f'Unknown execution_mode: {mode!r}')
            return mode == 'offline'
        changes = plan_or_changes.get('changes')
        if not isinstance(changes, list) or not changes:
            return False
        effective_offline = offline_screens
        if effective_offline is None and plan_or_changes.get('offline_screens') is not None:
            effective_offline = set(plan_or_changes['offline_screens'])
        return execution_mode(changes, offline_screens=effective_offline) == 'offline'
    if isinstance(plan_or_changes, list):
        if not plan_or_changes:
            return False
        return execution_mode(plan_or_changes, offline_screens=offline_screens) == 'offline'
    raise ValueError('Expected a plan dict or list of window changes')


def command_file(log: Path, body: list[str]) -> bytes:
    if isinstance(body, dict):
        raise ValueError(
            'command_file expects WindowMaker command lines, not a plan dict; '
            'offline-only operations (duplicate, update_properties) run offline, not via WindowMaker command files'
        )
    if not isinstance(body, list) or not body:
        raise ValueError(
            'Command file body is empty; offline-only operations (duplicate, update_properties) '
            'run offline, not via WindowMaker command files'
        )
    if not all(isinstance(line, str) for line in body):
        raise ValueError('Command file body must be a list of strings')
    lines = ['.WINDOWMAKERCOMMANDFILE', '.VERSION=1', f'.COMMANDLOGFILE={log}', *body, '']
    text = '\r\n'.join(lines)
    if not text.isascii() or any(c in text for c in '"\x00'):
        raise ValueError('Command file paths and names must be plain ASCII without quotes')
    return text.encode('ascii')


def _unwrap_screen(entry) -> tuple:
    if isinstance(entry, tuple) and len(entry) == 2:
        return entry
    return entry, None


def plan_changes(
    existing: list[str],
    changes: list[dict],
    screens: dict | None = None,
    *,
    offline_screens: set[str] | frozenset[str] | None = None,
) -> dict:
    """Simulate a change list against the saved window index and return a structured plan dict.

    ``screens`` maps screen_id -> (Screen, xml_path) for ``create``/``replace`` ops.
    ``offline_screens`` optionally names ``screen_id`` values that can be compiled 100%
    offline without WindowMaker. Returns ``{'execution_mode', 'commands', 'expected', 'review', 'changes'}``.
    """
    if not isinstance(changes, list) or not 1 <= len(changes) <= 50:
        raise ValueError('Supply between 1 and 50 window changes')
    screens = screens or {}
    mode = execution_mode(changes, offline_screens=offline_screens)
    use_offline_names = (mode == 'offline')
    has_offline_only = any(_extract_action(c) in OFFLINE_ONLY_WINDOW_OPS for c in changes)
    has_screen_ops = any(_extract_action(c) in WINDOWMAKER_WINDOW_OPS for c in changes)

    titles = {t.casefold(): t for t in existing}
    body: list[str] = []
    review: list[dict] = []
    normalized_changes: list[dict] = []

    for raw_change in changes:
        change = _normalize_change(raw_change)
        action = change['action']
        if action in ('replace', 'delete', 'rename', 'duplicate', 'update_properties'):
            window = check_window_name(change['window'], offline=use_offline_names)
            if window.casefold() not in titles:
                raise ValueError(f'Window not found in the working copy: {window}')
            window = titles[window.casefold()]
        if action in ('create', 'replace'):
            screen_id = change['screen_id']
            if not isinstance(screen_id, str) or not screen_id or screen_id not in screens:
                raise ValueError(f'Unknown or missing screen_id: {screen_id!r}')
            screen, xml = _unwrap_screen(screens[screen_id])
            check_window_name(screen.title, offline=use_offline_names)
            if action == 'replace':
                if mode == 'windowmaker':
                    body += ['.WINDOWDELETE', f'.WINDOWNAME={window}', '.GO']
                del titles[window.casefold()]
            if screen.title.casefold() in titles:
                raise ValueError(f'A window named {screen.title!r} already exists; use replace')
            if mode == 'windowmaker':
                body += ['.WINDOWCREATE', f'.XMLFILEPATH={xml}', '.GO']
            titles[screen.title.casefold()] = screen.title
            if mode == 'offline':
                _, screen_props = _extract_screen_expectation(screen)
                normalized = (
                    {'action': 'replace', 'window': window, 'screen_id': screen_id,
                     'title': screen.title, 'properties': screen_props}
                    if action == 'replace'
                    else {'action': 'create', 'screen_id': screen_id,
                          'title': screen.title, 'properties': screen_props}
                )
            else:
                normalized = (
                    {'action': 'replace', 'window': window, 'screen_id': screen_id}
                    if action == 'replace'
                    else {'action': 'create', 'screen_id': screen_id}
                )
            normalized_changes.append(normalized)
            review.append({'action': action, 'window': raw_change.get('window'), 'result_title': screen.title,
                           'screen_id': screen_id, 'objects': len(screen.objects)})
        elif action == 'delete':
            if not has_offline_only and not (mode == 'offline' and has_screen_ops):
                body += ['.WINDOWDELETE', f'.WINDOWNAME={window}', '.GO']
            del titles[window.casefold()]
            normalized_changes.append({'action': 'delete', 'window': window})
            review.append({'action': 'delete', 'window': window})
        elif action == 'rename':
            new = check_window_name(change['new_name'], offline=use_offline_names)
            if new.casefold() in titles and new.casefold() != window.casefold():
                raise ValueError(f'A window named {new!r} already exists')
            if not has_offline_only and not (mode == 'offline' and has_screen_ops):
                body += ['.WINDOWRENAME', f'.OLDWINDOWNAME={window}', f'.NEWWINDOWNAME={new}', '.GO']
            del titles[window.casefold()]
            titles[new.casefold()] = new
            normalized_changes.append({'action': 'rename', 'window': window, 'new_name': new})
            review.append({'action': 'rename', 'window': window, 'new_name': new})
        elif action == 'duplicate':
            new = check_window_name(change['new_name'], offline=use_offline_names)
            if new.casefold() in titles:
                raise ValueError(f'A window named {new!r} already exists')
            titles[new.casefold()] = new
            normalized = {'action': 'duplicate', 'window': window, 'new_name': new}
            entry = {'action': 'duplicate', 'window': window, 'new_name': new, 'result_title': new}
            if 'properties' in change:
                normalized['properties'] = dict(change['properties'])
                entry['properties'] = dict(change['properties'])
            normalized_changes.append(normalized)
            review.append(entry)
        else:
            props = dict(change['properties'])
            normalized_changes.append({'action': 'update_properties', 'window': window, 'properties': props})
            review.append({'action': 'update_properties', 'window': window, 'properties': props})

    final = sorted(titles.values(), key=str.casefold)
    for entry in screens.values():
        screen, _ = _unwrap_screen(entry)
        missing = [w for w in screen.target_windows() if w.casefold() not in titles]
        if missing:
            raise ValueError(f'Navigation targets of {screen.title!r} would not exist: {missing}')
    emit_commands = (
        mode == 'windowmaker'
        or (not has_offline_only and not has_screen_ops and all(line.isascii() for line in body))
    )
    return {
        'execution_mode': mode,
        'commands': body if emit_commands else [],
        'expected': final,
        'review': review,
        'changes': normalized_changes,
    }


def plan(
    existing: list[str],
    changes: list[dict],
    screens: dict | None = None,
    *,
    offline_screens: set[str] | frozenset[str] | None = None,
) -> tuple[list[str], list[str], list[dict]]:
    """Simulate the change list against the saved window index.

    ``screens`` maps screen_id -> (Screen, xml_path). Returns command lines, the
    expected final window titles and a review of each step. Raises on anything
    WindowMaker or offline execution would refuse or silently ignore.
    """
    result = plan_changes(existing, changes, screens, offline_screens=offline_screens)
    return result['commands'], result['expected'], result['review']


def _normalize_color(value) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if HEX_COLOR_RE.fullmatch(stripped):
            return stripped.upper()
        return rgb(stripped)
    try:
        return colorref_to_hex(parse_colorref(value))
    except ValueError:
        return None


def _extract_screen_expectation(entry) -> tuple[str | None, dict]:
    """Extract (title, expected_properties) from a Screen, (Screen, Path) tuple, or dict."""
    if isinstance(entry, tuple) and entry:
        entry = entry[0]
    props: dict = {}
    if isinstance(entry, dict):
        title = entry.get('title')
        for key in ('width', 'height', 'comment'):
            if key in entry and entry[key] is not None:
                props[key] = entry[key]
        raw_bg = entry.get('bg_color') if entry.get('bg_color') is not None else entry.get('background')
        if raw_bg is not None:
            props['bg_color'] = _normalize_color(raw_bg) or raw_bg
        return title, props
    title = getattr(entry, 'title', None)
    for key in ('width', 'height', 'comment'):
        val = getattr(entry, key, None)
        if val is not None:
            props[key] = val
    raw_bg = getattr(entry, 'bg_color', None)
    if raw_bg is None:
        raw_bg = getattr(entry, 'background', None)
    if raw_bg is not None:
        props['bg_color'] = _normalize_color(raw_bg) or raw_bg
    return title, props


def _normalize_expected_props(raw_props: dict | None) -> dict:
    if not isinstance(raw_props, dict):
        return {}
    props: dict = {}
    for key, val in raw_props.items():
        if val is None:
            continue
        if key in ('bg_color', 'background'):
            props['bg_color'] = _normalize_color(val) or val
        else:
            props[key] = val
    return props


def _extract_metadata_value(meta: dict, key: str):
    if key == 'bg_color':
        if 'bg_color' in meta:
            return meta['bg_color']
        return meta.get('background')
    if key == 'while_showing_ms':
        if 'while_showing_ms' in meta:
            return meta['while_showing_ms']
        scripts = meta.get('scripts')
        if isinstance(scripts, dict):
            return scripts.get('while_showing_ms')
        return None
    return meta.get(key)


def verify_offline(
    before_index: dict[str, int],
    after_index: dict[str, int],
    after_metadata: dict[str, dict],
    plan: dict,
    *,
    screens: dict | None = None,
) -> dict:
    """Verify the result of an offline window plan against window indices and .win metadata."""
    if not isinstance(before_index, dict) or not isinstance(after_index, dict) or not isinstance(after_metadata, dict):
        raise ValueError('before_index, after_index, and after_metadata must be dictionaries')
    if screens is not None and not isinstance(screens, dict):
        raise ValueError('screens must be a dictionary when provided')
    changes = plan.get('changes') if isinstance(plan, dict) else plan
    if not isinstance(changes, list) or not changes:
        raise ValueError('Plan must contain a non-empty changes list')
    if isinstance(plan, dict) and 'execution_mode' in plan and plan['execution_mode'] is not None:
        if not is_offline_plan(plan):
            raise ValueError(
                'verify_offline only verifies offline plans '
                '(delete, rename, duplicate, update_properties, or offline create/replace)'
            )
    else:
        offline_ids = set(screens) if screens is not None else None
        if execution_mode(changes, offline_screens=offline_ids) != 'offline':
            raise ValueError(
                'verify_offline only verifies offline plans '
                '(delete, rename, duplicate, update_properties, or offline create/replace)'
            )

    review_list = plan.get('review') if isinstance(plan, dict) else None
    titles = {t.casefold(): t for t in before_index}
    expected_props: dict[str, dict] = {}
    require_metadata: set[str] = set()
    touched_titles: set[str] = set()

    for idx, raw_change in enumerate(changes):
        change = _normalize_change(raw_change, allow_plan_metadata=True)
        action = change['action']
        if action in ('create', 'replace'):
            screen_id = change['screen_id']
            if not isinstance(screen_id, str) or not screen_id:
                raise ValueError(f'Unknown or missing screen_id: {screen_id!r}')
            title = change.get('title')
            props = _normalize_expected_props(change.get('properties'))
            if screens is not None and screen_id in screens:
                screen_title, screen_props = _extract_screen_expectation(screens[screen_id])
                if screen_title is not None:
                    title = screen_title
                if screen_props:
                    props = {**props, **screen_props}
            if title is None and isinstance(review_list, list) and idx < len(review_list):
                rev_item = review_list[idx]
                if isinstance(rev_item, dict) and isinstance(rev_item.get('result_title'), str):
                    title = rev_item['result_title']
            if action == 'replace':
                window = check_window_name(change['window'], offline=True)
                old_cf = window.casefold()
                if old_cf not in titles:
                    raise ValueError(f'Window not found in before_index: {window}')
                if title is None:
                    title = titles[old_cf]
                del titles[old_cf]
                expected_props.pop(old_cf, None)
                require_metadata.discard(old_cf)
                touched_titles.discard(old_cf)
            if title is None:
                raise ValueError(
                    f'Cannot determine expected title for offline {action} screen_id={screen_id!r}; '
                    'provide screens or a plan generated by plan_changes'
                )
            new_title = check_window_name(title, offline=True)
            new_cf = new_title.casefold()
            if new_cf in titles:
                raise ValueError(f'A window named {new_title!r} already exists; use replace')
            titles[new_cf] = new_title
            touched_titles.add(new_cf)
            if props:
                expected_props[new_cf] = props
                require_metadata.add(new_cf)
        elif action == 'delete':
            window = check_window_name(change['window'], offline=True)
            cf = window.casefold()
            if cf not in titles:
                raise ValueError(f'Window not found in before_index: {window}')
            del titles[cf]
            expected_props.pop(cf, None)
            require_metadata.discard(cf)
            touched_titles.discard(cf)
        elif action == 'rename':
            window = check_window_name(change['window'], offline=True)
            cf = window.casefold()
            if cf not in titles:
                raise ValueError(f'Window not found in before_index: {window}')
            new_name = check_window_name(change['new_name'], offline=True)
            new_cf = new_name.casefold()
            if new_cf in titles and new_cf != cf:
                raise ValueError(f'A window named {new_name!r} already exists')
            del titles[cf]
            titles[new_cf] = new_name
            carried = expected_props.pop(cf, {})
            if carried:
                expected_props[new_cf] = carried
            if cf in require_metadata:
                require_metadata.discard(cf)
                require_metadata.add(new_cf)
            touched_titles.discard(cf)
            touched_titles.add(new_cf)
        elif action == 'duplicate':
            source = check_window_name(change['window'], offline=True)
            src_cf = source.casefold()
            if src_cf not in titles:
                raise ValueError(f'Window not found in before_index: {source}')
            new_name = check_window_name(change['new_name'], offline=True)
            new_cf = new_name.casefold()
            if new_cf in titles:
                raise ValueError(f'A window named {new_name!r} already exists')
            titles[new_cf] = new_name
            touched_titles.add(new_cf)
            inherited = dict(expected_props.get(src_cf, {}))
            if 'properties' in change:
                inherited.update(change['properties'])
            if inherited:
                expected_props[new_cf] = inherited
                require_metadata.add(new_cf)
        else:  # update_properties
            window = check_window_name(change['window'], offline=True)
            cf = window.casefold()
            if cf not in titles:
                raise ValueError(f'Window not found in before_index: {window}')
            expected_props.setdefault(cf, {}).update(change['properties'])
            require_metadata.add(cf)
            touched_titles.add(cf)

    expected_titles = sorted(titles.values(), key=str.casefold)
    actual_titles = sorted(after_index.keys(), key=str.casefold)
    mismatches: list[str] = []

    expected_set = set(expected_titles)
    actual_set = set(actual_titles)
    for missing in sorted(expected_set - actual_set, key=str.casefold):
        mismatches.append(f'Missing expected window: {missing!r}')
    for extra in sorted(actual_set - expected_set, key=str.casefold):
        mismatches.append(f'Unexpected window present: {extra!r}')

    for cf in sorted(touched_titles):
        title = titles[cf]
        if title not in after_index:
            continue
        meta = after_metadata.get(title)
        if meta is None:
            if cf in require_metadata:
                mismatches.append(f'Window {title!r}: missing metadata for verification')
            continue
        if not isinstance(meta, dict):
            mismatches.append(f'Window {title!r}: invalid metadata entry')
            continue
        if 'title' in meta and meta['title'] != title:
            mismatches.append(f"Window {title!r} property 'title': expected {title!r}, got {meta['title']!r}")
        for key, expected_val in expected_props.get(cf, {}).items():
            actual_val = _extract_metadata_value(meta, key)
            if key == 'bg_color':
                norm_expected = _normalize_color(expected_val)
                norm_actual = _normalize_color(actual_val)
                if norm_actual is None or norm_actual != norm_expected:
                    mismatches.append(
                        f"Window {title!r} property 'bg_color': expected {norm_expected!r}, got {actual_val!r}"
                    )
            elif key in ('width', 'height', 'while_showing_ms'):
                if isinstance(actual_val, bool) or actual_val != expected_val:
                    mismatches.append(
                        f'Window {title!r} property {key!r}: expected {expected_val!r}, got {actual_val!r}'
                    )
            else:
                if actual_val != expected_val:
                    mismatches.append(
                        f'Window {title!r} property {key!r}: expected {expected_val!r}, got {actual_val!r}'
                    )

    return {
        'verified': not mismatches,
        'mismatches': mismatches,
        'expected_titles': expected_titles,
        'actual_titles': actual_titles,
    }


# ----------------------------------------------------------------------------- report parsing

def decode_report(raw: bytes) -> str:
    """Decode a WindowMaker HTML/text report handling UTF-16, UTF-8 (with or without BOM), and CP1252."""
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16', errors='replace')
    if raw.startswith(b'\xef\xbb\xbf'):
        return raw.decode('utf-8-sig', errors='replace')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('cp1252', errors='replace')


def report_lines(raw: bytes) -> list[str]:
    content = decode_report(raw).replace('\x00', '')
    # WindowMaker writes every original space as " &nbsp " (separators included).
    content = re.sub(r' ?&nbsp;? ?', ' ', content)
    lines = []
    for part in re.split(r'<br\s*/?>', content, flags=re.I):
        part = re.sub(r'<[^>]+>', '', part)
        part = html.unescape(part).replace('\r', '').strip('\n')
        for line in part.split('\n'):
            lines.append(line.rstrip())
    return lines


def report_windows(appinfo: bytes, *, native: bool = False) -> dict[str, str]:
    """Map window title -> report file name from the index page."""
    content = decode_report(appinfo).replace('\x00', '')
    result = {}
    titles, names = set(), set()
    for href, title in re.findall(r'<a\s+href="([^"]+\.html)"[^>]*>\s*(.*?)\s*</a>', content, flags=re.I):
        # WindowMaker writes URL escapes in the href, but literal spaces on disk.
        # Decode once and leave '+' and percent signs in the display title intact.
        href = html.unescape(href)
        try:
            name = unquote(href, errors='strict')
        except UnicodeDecodeError:
            name = unquote(href, encoding='cp1252', errors='strict')
        if re.search(r'[\x00-\x1f:/\\]', name):
            raise ValueError('Invalid window report file name')
        title = html.unescape(title)
        if native:
            if name.casefold() in names or not name.casefold().endswith('.html'):
                raise ValueError('Ambiguous or invalid WindowMaker report page')
            names.add(name.casefold())
        if name.casefold() != 'application.html':
            if native and (not title.strip() or title.casefold() in titles):
                raise ValueError('Ambiguous window titles in the WindowMaker report')
            titles.add(title.casefold())
            result[title] = name
    if native and 'application.html' not in names:
        raise ValueError('Incomplete WindowMaker index: missing application.html')
    return result


def rgb(value: str) -> str | None:
    match = re.fullmatch(r'\s*RGB\s*\(\s*(\d+)\s+(\d+)\s+(\d+)\s*\)\s*', value)
    if not match:
        return None
    channels = [int(g) for g in match.groups()]
    return '#{:02X}{:02X}{:02X}'.format(*channels) if all(0 <= c <= 255 for c in channels) else None


PROPERTY = re.compile(r'^\s*([A-Za-z][A-Za-z /]*?)\s*:\s*(.*)$')


def dedent(block: list[str]) -> str:
    while block and not block[-1].strip():
        block.pop()
    while block and not block[0].strip():
        block.pop(0)
    indent = min((len(l) - len(l.lstrip()) for l in block if l.strip()), default=0)
    return '\n'.join(l[indent:] for l in block)


def parse_report(raw: bytes) -> dict:
    lines = report_lines(raw)
    window_scripts: dict[str, str] = {}
    objects: list[dict] = []
    tags: list[str] = []
    current = link = prop = None
    script_key = None
    collecting: list[str] | None = None
    section = 'header'

    def close_block():
        nonlocal collecting
        if collecting is not None:
            text = dedent(collecting)
            if section == 'scripts' and script_key:
                window_scripts[script_key] = text
            elif link is not None:
                link['statement'] = text
            collecting = None

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped.startswith('Database entries used in'):
            close_block()
            section = 'tags'
            continue
        if section == 'tags':
            tags += [t for t in stripped.split() if t]
            continue
        if stripped.startswith('Window Scripts for'):
            close_block()
            section = 'scripts'
            continue
        match = re.fullmatch(r'Script (on Show|While Showing.*|on Hide)\s*:', stripped, re.I)
        if section == 'scripts' and match:
            close_block()
            name = match.group(1).lower()
            script_key = 'on_show' if 'show' in name and 'while' not in name else ('on_hide' if 'hide' in name else 'while_showing')
            collecting = []
            continue
        if stripped.startswith('Object Type:'):
            close_block()
            section = 'objects'
            kind = stripped.split(':', 1)[1].strip()
            symbol = re.fullmatch(r'ArchestrA Symbol\s+Name:\s*(.+)', kind, re.I)
            current = {'type': 'ArchestrA Symbol' if symbol else kind,
                       'properties': {'Name': symbol[1]} if symbol else {}, 'links': [], 'raw': []}
            objects.append(current)
            link = prop = None
            continue
        if collecting is not None:
            # Script bodies are indented further than any property line.
            if not stripped or indent >= 12:
                collecting.append(line)
                continue
            close_block()
        if section != 'objects' or current is None:
            continue
        current['raw'].append(stripped)
        if (prop is not None and prop.get('data_type') == 'STATEMENT' and 'value' in prop
                and stripped not in ('Property:', 'Link:') and not stripped.startswith('Location:')):
            prop['value'] += '\n' + stripped  # wizard statements span several lines
            continue
        if not stripped:
            continue
        if stripped == 'Link:':
            prop = None
            link = {'type': None, 'fields': {}}
            current['links'].append(link)
            continue
        if stripped.startswith('Location:'):
            numbers = dict(re.findall(r'(left|top|right|bottom):\s*(-?\d+)', stripped))
            if len(numbers) == 4:
                left, top, right, bottom = (int(numbers[k]) for k in ('left', 'top', 'right', 'bottom'))
                current['location'] = {'x': left, 'y': top, 'width': right - left, 'height': bottom - top}
            continue
        if stripped == 'Statement:' and link is not None:
            collecting = []
            continue
        if stripped == 'Property:':
            link = None
            prop = {}
            current.setdefault('wizard_properties', []).append(prop)
            continue
        match = PROPERTY.match(line)
        if not match:
            continue
        key, value = match.group(1).strip(), match.group(2).strip()
        if prop is not None and key in ('Data Type', 'Name', 'Value'):
            prop[key.lower().replace(' ', '_')] = value
            continue
        if link is not None and link['type'] is None and key == 'Type':
            link['type'] = value
            continue
        target = link['fields'] if link is not None else current['properties']
        target[key] = rgb(value) or value
    close_block()
    for obj in objects:
        while obj['raw'] and not obj['raw'][-1]:
            obj['raw'].pop()
        for prop in obj.get('wizard_properties', []):
            if prop.get('data_type') == 'STATEMENT' and 'value' in prop:
                prop['value'] = prop['value'].rstrip('\n')
    return {'window_scripts': window_scripts, 'objects': objects, 'tags': tags}
