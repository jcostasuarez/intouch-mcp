"""Synthetic controls and print fragments only. Native calls must not run."""
import struct
import zlib

import pytest

from native_report_data import APP_LINK, chunk, save_page, tiny_png
from test_archestra_and_copy import _archestra_win_obj, _build_structured_archestra_blob, _build_win_bytes
from test_controls_and_trends import _build_activex_ocxgot_obj, _build_wincontrol_wc_obj, _rect_obj
from test_engineering import engineering  # noqa: F401
from test_workspace import workspace  # noqa: F401
from windowsmaker_mcp import common, native_report, report_audit, windows, winobjects as wo
from windowsmaker_mcp import engineering as module
from windowsmaker_mcp.engineering import Engineering
from windowsmaker_mcp.workspace import Workspace


def test_preflight_identifies_embedded_controls_and_bounds(tmp_path, make_intouch_project, no_windowmaker):
    src = make_intouch_project('17.3')
    (src / 'win00001.win').write_bytes(_build_win_bytes('Main', [
        _build_activex_ocxgot_obj(), _build_wincontrol_wc_obj(),
        _build_wincontrol_wc_obj(name='ListBox_1'),
        _rect_obj(1, 910, 20, 970), _rect_obj(-4, 0, 8, 8), _rect_obj(0, 0, 1920, 880),
    ]))
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    before = common.tree_digest(eng.copy(cid))
    check = eng.preflight_window_report(cid)
    assert check['scan_complete'] and check['galaxy_queried'] is False
    assert check['native_print_risk_windows'] == [1]
    assert check['counts'] == dict(alarm_viewer=1, checkbox=1, outside_canvas=1, clipped=1)
    assert check['findings'][0]['examples']['outside_canvas'][0]['bounds'] == [1, 910, 20, 970]
    task = eng.start(cid, 'window_report')
    assert task['status'] == 'verified'
    assert eng.window_report(task['task_id'])['preflight'] == check
    assert common.tree_digest(src) == before == common.tree_digest(eng.copy(cid))


@pytest.mark.parametrize('indexed', [False, True])
@pytest.mark.parametrize('control', [_build_activex_ocxgot_obj, _build_wincontrol_wc_obj])
def test_preflight_refuses_risky_native_export_before_launch(engineering, indexed, control, monkeypatch):
    eng, cid = engineering
    target = eng.copy(cid)
    if not indexed:
        (target / 'ww_wdws.ndx').unlink()
    (target / 'win00001.win').write_bytes(_build_win_bytes('Existing', [control()]))
    before = common.tree_digest(target)
    monkeypatch.setattr(module, 'launch', lambda *a, **k: pytest.fail('launched wm.exe'))
    monkeypatch.setattr(module, 'pin_application', lambda *a: pytest.fail('pinned profile'))
    with pytest.raises(ValueError, match='Native print skipped'):
        eng.start(cid, 'window_report')
    assert common.tree_digest(target) == before


def test_reference_order_is_not_catalog_membership(tmp_path, make_intouch_project, no_windowmaker):
    src = make_intouch_project('17.3')
    blob = _build_structured_archestra_blob(symbol_name='Display', instance_name='Display1', local_symbol_index=0)
    (src / 'win00001.win').write_bytes(_build_win_bytes('Main', [_archestra_win_obj(blob)]))
    mapping = dict(version=1, map_id='Test', windows_order=[1], windows={1: [1]},
                   symbols=['Symbol:Other', 'Symbol:Display'])
    wo.write_archestra_mapping(src, mapping)
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid, rid = (eng.copy_project(str(src))['copy_id'] for _ in range(2))
    same = eng.preflight_window_report(cid, rid)
    assert same['reference_comparison']['ordered_lists_match'] and not same['counts']
    for symbols in (['Symbol:Display', 'Symbol:Other'], ['Symbol:Other']):
        wo.write_archestra_mapping(eng.copy(rid), {**mapping, 'windows': {1: [0]}, 'symbols': symbols})
        check = eng.preflight_window_report(cid, rid)
        assert check['counts'] == {'reference_mismatch': 1}
        row = check['findings'][0]
        assert row['window'] == 'Main' and row['examples']['reference_mismatch'][0]['global_index'] == 1
        assert not check['reference_comparison']['ordered_lists_match']
    with pytest.raises(ValueError, match='different reference'):
        eng.preflight_window_report(cid, cid)
    (eng.copy(rid) / 'MappingTable.aaMap').unlink()
    with pytest.raises(ValueError, match='no MappingTable'):
        eng.preflight_window_report(cid, rid)
    wo.write_archestra_mapping(eng.copy(cid), {**mapping, 'windows': {1: [0]}})
    broken = eng.preflight_window_report(cid)
    assert broken['counts']['unresolved_symbol'] == 1 and not broken['scan_complete']


def test_partial_preflight_cannot_claim_full_coverage(tmp_path):
    (tmp_path / 'win00001.win').write_bytes(b'broken')
    result = report_audit.inspect_project(tmp_path)
    assert result['errors'] and not result['scan_complete']
    assert result['scanned_windows'] == 0


def test_report_extracts_archestra_symbol_name_on_type_line():
    page = b'<br>Object Type: ArchestrA Symbol   Name: DigitalDisplay<br>Location: (1,2) (3,4)'
    obj, = windows.parse_report(page)['objects']
    assert obj['type'] == 'ArchestrA Symbol' and obj['properties']['Name'] == 'DigitalDisplay'


def test_valid_native_output_and_signed_status(tmp_path):
    (tmp_path / 'appinfo.txt').write_text('<a href="Keys%20Panel.html">Keys Panel</a>' + APP_LINK)
    save_page(tmp_path, 'Keys Panel', '')
    assert native_report.verify_output(tmp_path, ['Keys Panel']) == {'Keys Panel': 'Keys Panel.html'}
    native_report.check_exit(None, recovered=True)
    for status in (None, 3, -1073740771, 0xC0000005):
        with pytest.raises(ValueError):
            native_report.check_exit(status)


@pytest.mark.parametrize('fault', ['no_image', 'empty_image', 'wrong_image', 'partial_html', 'no_footer',
                                  'no_app', 'empty_app', 'no_app_link', 'repeat_title', 'repeat_page',
                                  'short_app', 'unfinished_app', 'missing_database', 'other_title', 'torn_footer'])
def test_incomplete_native_exports_are_rejected(tmp_path, fault):
    link = '<a href="Main.html">Main</a>'
    index = tmp_path / 'appinfo.txt'
    index.write_text(link + APP_LINK)
    save_page(tmp_path, 'Main', 'Hello')
    page = tmp_path / 'Main.html'
    if fault == 'no_image':
        (tmp_path / 'Main.png').unlink()
    elif fault == 'empty_image':
        (tmp_path / 'Main.png').write_bytes(b'')
    elif fault == 'wrong_image':
        page.write_bytes(page.read_bytes().replace(b'Main.png', b'../Main.png'))
    elif fault == 'partial_html':
        page.write_text('<html><body>Main')
    elif fault == 'no_footer':
        page.write_text('<img src="Main.png"><br><br>')
    elif fault == 'other_title':
        page.write_bytes(page.read_bytes().replace(b'used in "Main"', b'used in "Other"'))
    elif fault == 'torn_footer':
        page.write_bytes(page.read_bytes()[:-2])
    elif fault == 'no_app':
        (tmp_path / 'application.html').unlink()
    elif fault == 'empty_app':
        (tmp_path / 'application.html').write_bytes(b'')
    elif fault == 'short_app':
        (tmp_path / 'application.html').write_bytes(b'A')
    elif fault == 'unfinished_app':
        (tmp_path / 'application.html').write_bytes(b'Database &nbsp Report<br>Missing end')
    elif fault == 'missing_database':
        (tmp_path / 'application.html').write_bytes(b'Application Scripts<br><br>')
    elif fault == 'no_app_link':
        index.write_text(link)
    else:
        other = '<a href="B.html">MAIN</a>' if fault == 'repeat_title' else '<a href="Main.html">B</a>'
        index.write_text(link + other + APP_LINK)
    with pytest.raises(ValueError):
        native_report.verify_output(tmp_path)


@pytest.mark.parametrize('data', [
    b'png', tiny_png()[:-1], tiny_png()+b'junk', tiny_png(raster=b'\x00\x01'),
    tiny_png(raster=b'\x05\x00\x01\x02'), tiny_png(width=0), tiny_png(height=2**31),
    tiny_png(trailer=b'trailing'), tiny_png()[:23] + b'x' + tiny_png()[24:],
    tiny_png()[:33] + chunk(b'IDAT', b'bad deflate') + chunk(b'IEND', b''),
])
def test_bad_png_or_raster_even_with_valid_chunk_checksums(tmp_path, data):
    path = tmp_path / 'bad.png'
    path.write_bytes(data)
    with pytest.raises(ValueError, match='Invalid PNG'):
        native_report.png_size(path)


def test_png_stream_spanning_idat_and_output_blocks(tmp_path):
    path = tmp_path / 'test.png'
    pixels = zlib.compress(b'\x00' * (769 * 256))
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 256, 256, 8, 2, 0, 0, 0))
                     + chunk(b'IDAT', pixels[:7]) + chunk(b'IDAT', pixels[7:]) + chunk(b'IEND', b''))
    assert native_report.png_size(path) == (256, 256)


@pytest.mark.parametrize('which', ['index', 'detail', 'svg', 'html'])
def test_broken_offline_artifact_never_published(tmp_path, make_intouch_project, no_windowmaker, monkeypatch, which):
    src = make_intouch_project('17.3')
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    before = common.tree_digest(eng.copy(cid))
    build = wo.build_offline_report

    def incomplete(*args, **kwargs):
        result = build(*args, **kwargs)
        file = {'index': 'appinfo.txt', 'detail': 'win00001.json',
                'svg': 'win00001.svg', 'html': 'win00001.html'}[which]
        (kwargs['out_dir'] / file).write_bytes(b'')
        return result

    monkeypatch.setattr(wo, 'build_offline_report', incomplete)
    task = eng.start(cid, 'window_report')
    assert task['status'] == 'failed'
    assert common.tree_digest(eng.copy(cid)) == common.tree_digest(src) == before


@pytest.mark.parametrize('change', ['mapping', 'report'])
def test_preparation_rejects_stale_graphics_or_report(tmp_path, make_intouch_project, no_windowmaker, change):
    src = make_intouch_project('17.3')
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    task = eng.start(cid, 'window_report')
    target = eng.copy(cid)
    if change == 'mapping':
        wo.write_archestra_mapping(target, dict(version=1, map_id='Changed', windows_order=[],
                                                windows={}, symbols=['Symbol:New']))
        reason = 'windows changed'
    else:
        (eng.ws.folder('tasks', task['task_id']) / 'report' / 'win00001.html').write_bytes(b'changed')
        reason = 'report files changed'
    before = common.tree_digest(target)
    with pytest.raises(ValueError, match=reason):
        eng.prepare_object_patch(cid, task['task_id'], [dict(action='delete_object', window='Main', index=0)])
    assert common.tree_digest(target) == before


def test_changed_evidence_stops_object_apply(tmp_path, make_intouch_project, no_windowmaker):
    src = make_intouch_project('17.3')
    eng = Engineering(Workspace(tmp_path / 'ws', [src], offline_only=True))
    cid = eng.copy_project(str(src))['copy_id']
    task = eng.start(cid, 'window_report')
    patch = eng.prepare_object_patch(cid, task['task_id'], [dict(action='delete_object', window='Main', index=0)])
    before = common.tree_digest(eng.copy(cid))
    (eng.ws.folder('tasks', task['task_id']) / 'report' / 'win00001.svg').write_bytes(b'changed')
    with pytest.raises(ValueError, match='report files changed'):
        eng.start(cid, 'object_changes', patch_id=patch['patch_id'])
    assert before == common.tree_digest(eng.copy(cid))
