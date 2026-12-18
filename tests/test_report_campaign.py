"""Reproducible offline round trips for the optional unattended validation campaign."""
from pathlib import Path
import os
import random

import pytest

from intouch_mcp import binscripts, common, winfiles, winobjects
from intouch_mcp.design import Screen
from intouch_mcp.engineering import Engineering
from intouch_mcp.workspace import Workspace


def _seeds():
    start = int(os.getenv('INTOUCH_AUDIT_FIRST', '0'))
    size = int(os.getenv('INTOUCH_AUDIT_SIZE', '3'))
    if start < 0 or not 1 <= size <= 100:
        raise ValueError('Invalid campaign batch')
    return range(start, start + size)


@pytest.mark.parametrize('seed', _seeds())
def test_offline_roundtrip(seed, tmp_path: Path, make_intouch_project, no_windowmaker):
    rng = random.Random(seed)
    release = ('10.5', '10.6', '17.3')[seed % 3]
    size = rng.choice([(800, 600), (1024, 768), (1280, 720), (1920, 1080), (1600, 900)])
    src = make_intouch_project(release, screen=size)
    original = common.tree_digest(src)
    ws = Workspace(tmp_path / 'artifacts', [src], offline_only=True)
    eng = Engineering(ws)
    cid = eng.copy_project(str(src))['copy_id']
    p = eng.copy(cid)
    (p / 'win00001.wvw').write_bytes(b'cached-before-edit')
    initial = common.tree_digest(p)
    mode = (seed // 3) % 6
    title = 'Main' if mode == 1 else f'Zone – {seed}'
    width, height = rng.randint(420, size[0]), rng.randint(330, size[1])
    objects = [dict(id='go', kind='button', x=8, y=8, width=140, height=36,
                    text='Go to details', show_window='Detail')]
    for i in range(rng.randint(1, 28)):
        x, y = rng.randint(0, width - 100), rng.randint(50, height - 36)
        obj = dict(id=f'id{i}', kind=rng.choice(['ellipse', 'rectangle', 'text']),
                   x=x, y=y, width=96, height=32)
        if obj['kind'] == 'text':
            obj['text'] = f'Signal – {i} °C'
        else:
            obj['fill'] = f'#{rng.randrange(0x1000000):06x}'
        objects.append(obj)
    screen = Screen(title=title, width=width, height=height, objects=objects,
                    window_type=rng.choice(['Replace', 'Overlay', 'Popup']))
    sid = ws.save(screen)['screen_id']
    changes = [dict(action='create', screen_id=sid)]
    if mode == 1:
        changes = [dict(action='replace', window='Main', screen_id=sid)]
    elif mode == 2:
        changes.append(dict(action='duplicate', window='Main', new_name=f'Copy {seed}'))
    elif mode == 3:
        changes.append(dict(action='rename', window='Main', new_name=f'Level {seed}'))
    elif mode == 4:
        changes.append(dict(action='update_properties', window='Detail', properties={'comment': f'Basic {seed}'}))
    elif mode == 5:
        changes.append(dict(action='delete', window='Main'))
    patch = eng.prepare_window_patch(cid, changes)
    assert patch['execution_mode'] == 'offline'
    assert common.tree_digest(p) == initial
    job = eng.start(cid, 'window_changes', patch_id=patch['patch_id'])
    assert job['status'] == 'verified', job.get('error')
    saved = common.tree_digest(p)
    # Reopen the workspace without any in-memory task or parser state.
    eng = Engineering(Workspace(ws.root, [src], offline_only=True))
    assert eng.preflight_window_report(cid)['scan_complete']
    rep = eng.start(cid, 'window_report')
    assert rep['status'] == 'verified', rep.get('errors')
    entries = common.read_window_index(p)
    assert len(entries) == rep['window_count']
    assert len(eng.window_report(rep['task_id'], title)['objects']) == len(objects)
    for row in entries:
        file = winfiles.window_file_path(p, row['number'])
        doc = winobjects.checked_window(file, row['title'])
        assert doc.to_bytes() == file.read_bytes()
        if row['title'] == title:
            assert binscripts.window_header(file)['window_type'] == screen.window_type
    assert common.tree_digest(p) == saved
    with pytest.raises(ValueError, match='Navigation'):
        eng.prepare_window_patch(cid, [dict(action='delete', window='Detail')])
    assert common.tree_digest(p) == saved
    assert eng.restore_backup(job['task_id'])['status'] == 'restored'
    assert common.tree_digest(p) == initial and common.tree_digest(src) == original
