"""Regression cases for the offline publication audit. Only temporary copies are edited."""
from pathlib import Path
import struct

import pytest

from windowsmaker_mcp import common, resolution, tagdb, tlv, winbuilder, winobjects as wo, xrefs
from windowsmaker_mcp.design import Screen, window_xml
from windowsmaker_mcp.engineering import Engineering
from windowsmaker_mcp.workspace import Workspace
from test_archestra_and_copy import _archestra_win_obj, _build_structured_archestra_blob, _build_win_bytes


@pytest.fixture(params=['10.5', '10.6', '17.3'])
def project(request, tmp_path, make_intouch_project, no_windowmaker):
    src = make_intouch_project(request.param)
    original = common.tree_digest(src)
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    yield eng, cid, eng.copy(cid)
    assert common.tree_digest(src) == original


def change(project, *changes):
    eng, cid, _ = project
    p = eng.prepare_window_patch(cid, list(changes))
    return eng.start(cid, 'window_changes', patch_id=p['patch_id'])


def screen_change(project, title='Panel', replace=False, **spec):
    sid = project[0].ws.save(Screen(title=title, **spec))['screen_id']
    if replace:
        return dict(action='replace', window=title, screen_id=sid)
    return dict(action='create', screen_id=sid)


def button(**props):
    return dict(id='b', kind='button', text='Test', x=8, y=15, width=60, height=40, **props)


def grouped(body):
    return (tlv.build_record(0x2B).raw + tlv.build_record(0x2D, tlv.encode_u32(12)).raw
            + body + tlv.build_record(0x2E).raw)


@pytest.fixture
def symbols(tmp_path, make_intouch_project, no_windowmaker):
    src = make_intouch_project('17.3')
    blob = _build_structured_archestra_blob(symbol_name='Display', instance_name='Display1',
                                           local_symbol_index=1, sequence=2)
    (src / 'win00001.win').write_bytes(_build_win_bytes('Main', [grouped(_archestra_win_obj(blob))]))
    wo.write_archestra_mapping(src, dict(version=1, map_id='AUDIT', windows_order=[1], windows={1: [1, 0]},
                                         symbols=['Symbol:Display', 'Symbol:Other']))
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    return eng, cid, eng.copy(cid)


def test_duplicate_requalifies_nested_symbols_and_tracks_mapping(symbols):
    eng, cid, app = symbols
    digest = common.tree_digest(app)
    r = change(symbols, dict(action='duplicate', window='Main', new_name='New'))
    assert r['status'] == 'verified'
    assert wo.MAPPING_TABLE_FILE in r['changed_files']
    assert wo.read_archestra_mapping(app)['windows'] == {1: [1, 0], 3: [1, 0]}
    new = wo.parse_win((app/'win00003.win').read_bytes()).objects[0].children[0].archestra
    assert new['qualified_name'] == 'Window3.Display1' and new['local_symbol_index'] == 1
    assert eng.start(cid, 'window_report')['status'] == 'verified'
    assert eng.restore_backup(r['task_id'])['status'] == 'restored'
    assert digest == common.tree_digest(app)


def test_window_batch_removes_obsolete_mappings(symbols):
    _, _, app = symbols
    result = change(symbols, dict(action='duplicate', window='Main', new_name='Clone'),
                    dict(action='delete', window='Clone'), screen_change(symbols, 'Main', replace=True),
                    screen_change(symbols, 'Other'))
    assert result['status'] == 'verified'
    assert wo.read_archestra_mapping(app)['windows'] == {}


@pytest.mark.parametrize('bad', ['absent', 'missing_window', 'bad_local', 'truncated', 'duplicate'])
def test_bad_mapping_partial_and_blocks_writes(symbols, bad):
    eng, cid, app = symbols
    path = app / wo.MAPPING_TABLE_FILE
    m = wo.read_archestra_mapping(app)
    if bad == 'absent':
        path.unlink()
    elif bad == 'truncated':
        path.write_bytes(path.read_bytes()[:14])
    else:
        if bad == 'missing_window':
            m.update(windows_order=[], windows={})
        elif bad == 'bad_local':
            m['windows'][1].reverse()
        else:
            m['windows_order'].append(1)
        wo.write_archestra_mapping(app, m)
    before = common.tree_digest(app)
    report = eng.start(cid, 'window_report')
    assert report['status'] == 'partial' and 'MappingTable' in str(report['errors'])
    with pytest.raises(ValueError, match='MappingTable'):
        change(symbols, dict(action='delete', window='Detail'))
    assert common.tree_digest(app) == before


def test_activex_window_duplicate_rejected_through_rename(symbols):
    _, _, app = symbols
    path = app / 'win00002.win'
    ctrl = tlv.build_record(0x2A).raw + tlv.build_record(0x2D, tlv.encode_u32(21)).raw + tlv.build_record(0x2F).raw
    path.write_bytes(_build_win_bytes('Detail', [grouped(ctrl)]))
    before = common.tree_digest(app)
    with pytest.raises(ValueError, match='ActiveX'):
        change(symbols, dict(action='rename', window='Detail', new_name='X'),
               dict(action='duplicate', window='X', new_name='Y'))
    assert common.tree_digest(app) == before


@pytest.mark.parametrize('link', ['show_window', 'hide_window'])
def test_navigation_tracks_identity_not_recycled_number(project, link):
    eng, cid, app = project
    btn = button(**{link: 'Detail'})
    assert change(project, screen_change(project, 'Main', replace=True, objects=[btn]))['status'] == 'verified'
    delete = dict(action='delete', window='Detail')
    before = common.tree_digest(app)
    for batch in [[delete], [delete, screen_change(project, 'Other')],
                  [dict(action='duplicate', window='Main', new_name='X'),
                   dict(action='delete', window='Main'), delete]]:
        with pytest.raises(ValueError, match='Navigation'):
            change(project, *batch)
    assert common.tree_digest(app) == before
    assert change(project, dict(action='rename', window='Detail', new_name='Other'))['status'] == 'verified'
    assert change(project, dict(action='delete', window='Other'), dict(action='delete', window='Main'))['status'] == 'verified'


def test_missing_navigation_target_is_partial(project):
    eng, cid, app = project
    btn = button(show_window='Detail')
    assert change(project, screen_change(project, 'Main', replace=True, objects=[btn]))['status'] == 'verified'
    (app / 'win00002.win').unlink()
    (app / 'ww_wdws.ndx').write_bytes(b'    1 Main\r\n')
    rep = eng.start(cid, 'window_report')
    assert rep['status'] == 'partial' and 'navigation target 2' in str(rep['errors'])


def test_polygon_plan_locks_entire_spec(project):
    eng, cid, app = project
    def polygon(p):
        return Screen(title='Panel', objects=[dict(id='p', kind='polygon', points=[(0,0), p, (100,100)])])
    a, b = polygon((0, 100)), polygon((100, 0))
    saved = eng.ws.save(a)
    plan = eng.prepare_window_patch(cid, [dict(action='create', screen_id=saved['screen_id'])])
    assert window_xml(a) == window_xml(b)
    common.write_json(Path(saved['spec_path']), b.model_dump())
    before = common.tree_digest(app)
    with pytest.raises(ValueError, match='screen specification'):
        eng.start(cid, 'window_changes', patch_id=plan['patch_id'])
    assert common.tree_digest(app) == before


def test_line_when_only_compiles(project):
    _, _, app = project
    obj = dict(id='r',kind='rectangle',x=5,y=2,width=100,height=30,
               line_when=dict(expression='TagA', on_color='#FF0000', off_color='#000000'))
    assert change(project, screen_change(project, objects=[obj]))['status'] == 'verified'
    assert wo.parse_win((app/'win00003.win').read_bytes()).objects[0].links[0]['type_id'] == 201


@pytest.mark.parametrize('defect', ['start', 'nested_length', 'link_end', 'bytecode', 'stream', 'eof', 'tail'])
def test_malformed_window_is_diagnostic_only(project, defect):
    eng, cid, app = project
    path = app / 'win00001.win'
    raw = path.read_bytes()
    if defect == 'start':
        raw = raw[12:]
    elif defect == 'nested_length':
        pos = next(r.offset for r in tlv.parse(raw) if r.rid == 0x37) + 12
        raw = raw[:pos] + struct.pack('<I', 9999) + raw[pos + 4:]
    elif defect == 'link_end':
        rec = next(r for r in tlv.parse(raw) if r.rid == 0x800E)
        raw = raw[:rec.offset] + raw[rec.offset + rec.total_size:]
    elif defect in ('bytecode', 'stream'):
        raw = winbuilder.build_win_bytes(
            Screen(title='Main', on_show='TagB = 1;'),
            tag_by_name=tagdb.read_tagname_x(app)['by_name'],
            format_version=wo.parse_win(raw).header_metadata()['format_version'],
        )
        first, second = [r.offset for r in tlv.parse(raw) if r.rid == 0x802C]
        if defect == 'bytecode':
            raw = raw[:first + 20] + struct.pack('<I', 9999) + raw[first + 24:]
        else:
            raw = raw[:first] + raw[second:]
    elif defect == 'eof':
        raw = raw[:-12]
    else:
        raw += b'junk'
    path.write_bytes(raw)
    before = common.tree_digest(app)
    assert eng.start(cid, 'window_report')['status'] == 'partial'
    with pytest.raises(ValueError, match='win00001.win'):
        change(project, dict(action='duplicate', window='Main', new_name='Copy'))
    assert common.tree_digest(app) == before


@pytest.mark.parametrize('defect', ['slot_count', 'free_chain', 'script_tail'])
def test_damaged_dependencies_block_unrelated_writes(project, defect):
    _, _, app = project
    if defect == 'script_tail':
        path = app / 'applogic.lgc'
        path.write_bytes(path.read_bytes() + b'junk')
    else:
        path = app / 'tagname.x'
        data = bytearray(path.read_bytes())
        if defect == 'slot_count':
            del data[-512:]
        else:
            struct.pack_into('<H', data, 14, 65535)
        path.write_bytes(data)
    before = common.tree_digest(app)
    with pytest.raises(ValueError, match=path.name):
        change(project, dict(action='duplicate', window='Main', new_name='Copy'))
    assert common.tree_digest(app) == before


def test_quickscript_targets(project):
    eng, cid, app = project
    missing = 'Show "NoExiste";'
    before = common.tree_digest(app)
    for spec in [dict(on_show=missing), dict(objects=[button(on_left_up=missing)])]:
        with pytest.raises(ValueError, match='NoExiste'):
            change(project, screen_change(project, **spec))
    with pytest.raises(ValueError, match='NoExiste'):
        eng.prepare_script_patch(cid, [dict(action='set_body', kind='window', name='Main',
                                            slots={'on_show': missing})])
    assert common.tree_digest(app) == before
    assert change(project, screen_change(project, on_show='Show "Detail";'))['status'] == 'verified'
    before = common.tree_digest(app)
    res = change(project, dict(action='delete', window='Detail'))
    assert res['status'] == 'verification_mismatch'
    assert common.tree_digest(app) == before


def test_navigation_ignores_comments_and_string_contents_and_warns_for_expressions():
    assert not xrefs.check_navigation(['{ Show "X"; } ShowAt ("MAIN", 1, 2);', 'Msg = "Hide X";'], ['Main'])
    assert xrefs.check_navigation(['Show "Part" + Suffix;'], [])[0].startswith('Dynamic')
    assert xrefs.check_navigation(['Show(Name);'], [])[0].startswith('Dynamic')
    with pytest.raises(ValueError, match='Missing'):
        xrefs.check_navigation(['Hide {comment} ("Missing");'], ['Main'])


@pytest.mark.parametrize('defect', ['navigation', 'script', 'style'])
def test_common_writer_defect_cannot_verify_itself(project, monkeypatch, defect):
    _, _, app = project
    before = common.tree_digest(app)
    create = screen_change(project, objects=[button(show_window='Detail', tooltip='Open')], on_show='TagB = 1;')
    if defect == 'navigation':
        monkeypatch.setattr(winbuilder, '_encode_object_links', lambda *a, **kw: [])
    elif defect == 'script':
        monkeypatch.setattr(winbuilder, '_encode_window_script_records', lambda *a, **kw: [])
    else:
        encode = winbuilder._encode_logfont
        monkeypatch.setattr(winbuilder, '_encode_logfont', lambda font, size, bold: encode(font, size, not bold))
    result = change(project, create)
    assert result['status'] == 'verification_mismatch', result
    assert common.tree_digest(app) == before


@pytest.mark.parametrize('defect', ['lost_object', 'metadata', 'style'])
def test_resolution_rejects_unplanned_bytes(project, monkeypatch, defect):
    eng, cid, app = project
    before = common.tree_digest(app)
    convert = resolution.convert_offline

    def defective(candidate, *args):
        result = convert(candidate, *args)
        assert candidate.name == 'candidate'
        if defect == 'metadata':
            path = candidate / 'vers_res.inf'
            path.write_bytes((app / path.name).read_bytes())
        else:
            path = candidate / 'win00001.win'
            doc = wo.parse_win(path.read_bytes())
            if defect == 'lost_object':
                doc.objects.pop(0)
                path.write_bytes(doc.to_bytes())
            else:
                data = bytearray(path.read_bytes())
                data[next(r.offset for r in doc.objects[0].records if r.rid == 0x35) + 32] ^= 1
                path.write_bytes(data)
        return result

    monkeypatch.setattr(resolution, 'convert_offline', defective)
    plan = eng.prepare_resolution_patch(cid, ['Main'], 1600, 900)
    result = eng.start(cid, 'resolution_changes', patch_id=plan['patch_id'])
    assert result['status'] == 'verification_mismatch', result
    assert common.tree_digest(app) == before
