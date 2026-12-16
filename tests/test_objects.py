"""Object edits: planning against a window report and verification by a second report.

WindowMaker itself is simulated: the fake driver writes the report WindowMaker
would export after the edit (optionally with an unplanned change).
"""
from pathlib import Path
import json
import re

import pytest
from native_report_data import APP_BODY, tiny_png
from windowsmaker_mcp import objects as objs
from windowsmaker_mcp import windows as wnd
from windowsmaker_mcp.uidriver import script_lines
import windowsmaker_mcp.engineering as module
from test_engineering import engineering, Finished  # noqa: F401  (fixture)
from test_workspace import workspace  # noqa: F401  (fixture)


def nb(text):
    return text.replace(' ', ' &nbsp ')


def obj(kind, left, top, right, bottom, *lines):
    return [f'Object Type: {kind}', f'        Location: left: {left} top: {top} right: {right} bottom: {bottom}', *lines]


BACKGROUND = obj('Rectangle', 0, 0, 500, 400, 'Fill Color:             RGB ( 0 30 66 )')


def borrar(disable='DemoCode=="(OTRO)"', script=('IF DemoCode<>""  THEN', '    CALL DemoList( "Del", DemoCode);', 'ENDIF;'),
           location=(274, 374, 389, 398)):
    return obj('Button', *location, 'Caption  :Borrar', 'Font Name :Tahoma', 'Text Color  :RGB ( 0 0 0 )', '',
               '    Link:', 'Type: Push Button - Action Script', 'Condition Type: On Left Click/Key Down', '',
               'Statement:', *[f'               {line}' for line in script], '',
               '    Link:', 'Type: Disable - Discrete Expression', f'Expression  :{disable}', '', '',
               'Disabled When Expression is TRUE')


def label(caption='Reporte', location=(10, 10, 60, 25)):
    return obj('Text', *location, f'Caption  :{caption}', 'Font Name :Comic Sans MS', 'Font Justification  :Left',
               '', '    Link:', 'Type: Visibility - Discrete Expression', 'Expression  :DemoVisible', '', '',
               'Visible:                When Expression is TRUE')


WIZARD = obj('Wizard', 100, 100, 200, 140, 'Object Name:            Symbol Factory', 'Property:',
             'Data Type:      STATEMENT', 'Name:           TPA_STMT', 'Value:          Hide "A";', 'Show "B";', '',
             'Property:', 'Data Type:      DWORD', 'Name:           bits', 'Value:          0x0')


def page(title, *objects, scripts=('A = 1;',)):
    lines = [f'Window Report for "{title}"', f'Window Scripts for "{title}":', '        Script on Show:', '',
             *[f'                {s}' for s in scripts], '']
    for item in objects:
        lines += item
    lines += [f'Database entries used in "{title}"', '    DemoVisible', '    DemoCode']
    return (f'﻿<br> {title} <html> <body> <br> <img src="{title}.png"> \n'
            + ''.join(f'<br>{nb(line)} \n' for line in lines) + '<br>\r\n<br>').encode('utf-8')


def write_report(folder: Path, pages: dict[str, bytes]):
    folder.mkdir(parents=True, exist_ok=True)
    index = ''.join(f'<a href="{t}.html"> {t} </a>' for t in pages) + '<a href="application.html"> app </a>'
    (folder / 'appinfo.txt').write_text(index, encoding='utf-8')
    (folder / 'application.html').write_bytes(APP_BODY.encode())
    for title, data in pages.items():
        (folder / f'{title}.html').write_bytes(data)
        (folder / f'{title}.png').write_bytes(tiny_png())


DEMO_CATALOG = page('DemoCatalog', BACKGROUND, WIZARD, borrar(), label())
NAVEGACION = page('Navegación', label('Reporte', (675, 13, 707, 28)), label('Lote', (683, 26, 701, 41)))


def parsed(*titles):
    source = {'DemoCatalog': DEMO_CATALOG, 'Navegación': NAVEGACION}
    return {t: wnd.parse_report(source[t]) for t in titles}


LINK = {'window': 'DemoCatalog', 'action': 'set_link_expression', 'index': 2, 'link': 'disable',
        'expression': 'DemoCode=="(OTRO)" OR $AccessLevel < 9000'}


# ---------------------------------------------------------------- parsing helpers

def test_wizard_statement_keeps_every_line():
    wizard = wnd.parse_report(DEMO_CATALOG)['objects'][1]
    assert wizard['wizard_properties'][0]['value'] == 'Hide "A";\nShow "B";'
    assert wizard['wizard_properties'][1] == {'data_type': 'DWORD', 'name': 'bits', 'value': '0x0'}


def test_script_lines_ignores_indent_and_trailing_blanks():
    assert script_lines('\r\n    IF A THEN  \r\n        B = 1;\r\n    ENDIF;\r\n\r\n') == ['IF A THEN', '    B = 1;', 'ENDIF;']


# ---------------------------------------------------------------- planning

def test_plan_link_review_and_click_point():
    driver, review, expected = objs.plan(parsed('DemoCatalog'), [LINK])
    (group,) = driver
    op = group['ops'][0]
    assert group['window'] == 'DemoCatalog' and op['op'] == 'link' and op['before'] == 'DemoCode=="(OTRO)"'
    target = op['target']
    assert (target['x'], target['y'], target['width'], target['height']) == (274, 374, 115, 24)
    assert 274 <= target['px'] < 389 and 374 <= target['py'] < 398
    assert review[0]['caption'] == 'Borrar' and review[0]['after'].endswith('< 9000')
    raw = expected['DemoCatalog']['objects'][2]['raw']
    assert 'Expression :DemoCode=="(OTRO)" OR $AccessLevel < 9000' in [objs.collapse(l) for l in raw]
    assert expected['DemoCatalog']['changed'] == [2]


def test_click_point_avoids_objects_drawn_on_top():
    covering = obj('Rectangle', 274, 374, 340, 398)  # later in the report = drawn above the button's left part
    pages = {'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(), label(), covering))}
    target = objs.plan(pages, [LINK])[0][0]['ops'][0]['target']
    assert target['px'] >= 340


@pytest.mark.parametrize('change, message', [
    ({**LINK, 'index': 1}, 'Wizard'),
    ({**LINK, 'link': 'visibility'}, 'no Visibility'),
    ({**LINK, 'expression': 'DemoCode=="(OTRO)"'}, 'unchanged'),
    ({**LINK, 'expression': 'A\nB'}, 'single line'),
    ({**LINK, 'expression': 'A ≥ B'}, 'cp1252'),
    ({**LINK, 'index': 99}, 'index'),
    ({k: v for k, v in LINK.items() if k != 'index'}, 'index'),
    ({**LINK, 'color': 'red'}, 'takes'),
    ({**LINK, 'window': 'Nope'}, 'not in the report'),
    ({'window': 'DemoCatalog', 'action': 'substitute_strings', 'strings': {'Nada': 'X'}}, 'no caption'),
    ({'window': 'DemoCatalog', 'action': 'substitute_strings', 'strings': {'Borrar': 'Borrar'}}, 'by itself'),
    ({'window': 'DemoCatalog', 'action': 'set_action_script', 'index': 2,
      'script': 'IF DemoCode<>"" THEN\n CALL DemoList( "Del", DemoCode);\nENDIF;'}, None),
])
def test_plan_rejects_what_cannot_be_verified(change, message):
    if message is None:  # control: a real script change is accepted
        objs.plan(parsed('DemoCatalog'), [change])
        return
    with pytest.raises(ValueError, match=message):
        objs.plan(parsed('DemoCatalog'), [change])


def test_plan_refuses_covered_duplicated_and_offscreen_objects():
    cover = obj('Rectangle', 270, 370, 400, 400)
    with pytest.raises(ValueError, match='covered'):
        objs.plan({'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(), label(), cover))}, [LINK])
    twin = borrar(location=(274, 374, 389, 398))
    with pytest.raises(ValueError, match='share the location'):
        objs.plan({'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(), twin))}, [LINK])
    hidden = {'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(location=(10, -40, 60, 1))))}
    with pytest.raises(ValueError, match='outside the window'):
        objs.plan(hidden, [LINK])


def test_plan_refuses_windows_with_unregistered_activex():
    def control(clsid):
        return obj('Wizard', 300, 10, 340, 60, 'Object Name:            Unknown', 'Property:', 'Data Type:      STRING',
                   'Name:           wcCLSID', f'Value:          {clsid}', 'Property:', 'Data Type:      STRING',
                   'Name:           wcBaseClassName', 'Value:          Grid')
    unregistered = {'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(), label(),
                                                         control('{18BC065C-6FED-4B09-BB5C-80A02330143B}')))}
    with pytest.raises(ValueError, match='not registered.*Grid'):
        objs.plan(unregistered, [LINK])
    already_blank = {'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(), label(),
                                                          control('{00000000-0000-0000-0000-000000000000}')))}
    objs.plan(already_blank, [LINK])


def test_plan_orders_strings_last_and_refuses_repeats():
    strings = {'window': 'DemoCatalog', 'action': 'substitute_strings', 'strings': {'Reporte': 'Informe'}}
    driver, review, expected = objs.plan(parsed('DemoCatalog'), [strings, LINK])
    assert [op['op'] for op in driver[0]['ops']] == ['link', 'strings']
    assert driver[0]['ops'][1]['target'] is None
    assert expected['DemoCatalog']['location_may_change'] == [3]
    with pytest.raises(ValueError, match='merge'):
        objs.plan(parsed('DemoCatalog'), [strings, strings])
    with pytest.raises(ValueError, match='twice'):
        objs.plan(parsed('DemoCatalog'), [LINK, {**LINK, 'expression': 'X'}])


# ---------------------------------------------------------------- verification

def reports(tmp_path, after_pages):
    before, after = tmp_path / 'before', tmp_path / 'after'
    write_report(before, {'DemoCatalog': DEMO_CATALOG, 'Navegación': NAVEGACION})
    write_report(after, after_pages)
    return objs.report_pages(before), objs.report_pages(after)


EDITED = page('DemoCatalog', BACKGROUND, WIZARD, borrar(LINK['expression']), label())


def test_verify_accepts_exactly_the_planned_change(tmp_path):
    expected = objs.plan(parsed('DemoCatalog'), [LINK])[2]
    assert objs.verify(expected, *reports(tmp_path, {'DemoCatalog': EDITED, 'Navegación': NAVEGACION}))[0] == []


@pytest.mark.parametrize('after', [
    {'DemoCatalog': DEMO_CATALOG, 'Navegación': NAVEGACION},  # the edit did not happen
    {'DemoCatalog': page('DemoCatalog', BACKGROUND, WIZARD, borrar(LINK['expression'], location=(275, 374, 390, 398)), label()),
     'Navegación': NAVEGACION},  # the target moved one pixel
    {'DemoCatalog': page('DemoCatalog', BACKGROUND, WIZARD, borrar(LINK['expression']), label(location=(11, 10, 61, 25))),
     'Navegación': NAVEGACION},  # another object moved
    {'DemoCatalog': page('DemoCatalog', BACKGROUND, WIZARD, borrar(LINK['expression']), label(), scripts=('A = 2;',)),
     'Navegación': NAVEGACION},  # window script changed
    {'DemoCatalog': EDITED, 'Navegación': page('Navegación', label('Reporte', (675, 13, 707, 28)))},  # other window
    {'DemoCatalog': EDITED},  # a window disappeared
    {'DemoCatalog': page('DemoCatalog', BACKGROUND, WIZARD, borrar(LINK['expression'], script=('X = 1;',)), label()),
     'Navegación': NAVEGACION},  # the action script of the target changed too
])
def test_verify_rejects_anything_else(tmp_path, after):
    expected = objs.plan(parsed('DemoCatalog'), [LINK])[2]
    assert objs.verify(expected, *reports(tmp_path, after))[0]


def test_verify_strings_lets_text_bounds_follow_the_caption(tmp_path):
    change = {'window': 'Navegación', 'action': 'substitute_strings', 'strings': {'Reporte': 'Informe Lote'}}
    expected = objs.plan(parsed('Navegación'), [change])[2]
    after = page('Navegación', label('Informe Lote', (675, 13, 735, 28)), label('Lote', (683, 26, 701, 41)))
    differences, details = objs.verify(expected, *reports(tmp_path, {'DemoCatalog': DEMO_CATALOG, 'Navegación': after}))
    assert differences == []
    assert details['Navegación']['new_locations'] == {0: {'x': 675, 'y': 13, 'width': 60, 'height': 15}}
    moved = page('Navegación', label('Informe Lote', (675, 13, 735, 28)), label('Lote', (684, 26, 702, 41)))
    assert objs.verify(expected, *reports(tmp_path / 'x', {'DemoCatalog': DEMO_CATALOG, 'Navegación': moved}))[0]


# ---------------------------------------------------------------- engineering flow (WindowMaker simulated)

def fake_report(pages):
    def launch(executable, parameters, cwd, allow_elevation=False):
        commands = Path(re.search(r'COMMANDFILE="([^"]+)"', parameters)[1]).read_text(encoding='ascii')
        index = Path(re.search(r'\.OUTPUTTARGETNAME=(.+)', commands)[1].strip())
        write_report(index.parent, pages)
        return Finished(0)
    return launch


def fake_object_driver(after_pages, applied=True, touch_window=True):
    def launch_driver(job_path, cwd, allow_elevation=False):
        job = json.loads(Path(job_path).read_text(encoding='utf-8'))
        app = Path(job['app'])
        assert job['report']['command_line'].count('COMMANDFILE=') == 1
        outcomes = [{'id': op['id'], 'status': 'applied' if applied else 'failed', 'popups': [],
                     **({} if applied else {'error': 'RuntimeError: Clicking selected (0, 0, 500, 400)'})}
                    for group in job['windows'] for op in group['ops']]
        if applied and touch_window:
            (app / 'win00007.win').write_bytes(b'edited by WindowMaker')
            write_report(Path(cwd) / 'report', after_pages)
        Path(job_path).with_name('driver_result.json').write_text(json.dumps(
            {'edits': [], 'objects': outcomes, 'error': None, 'exit_code': 0, 'still_running': False,
             'save_popups': [], 'report_exit': 0}), encoding='utf-8')
        return Finished(0)
    return launch_driver


@pytest.fixture
def reported(engineering, monkeypatch):  # noqa: F811
    eng, copy_id = engineering
    app = eng.copy(copy_id)
    # Native reports are the fallback for copies without an offline window index.
    (app / 'ww_wdws.ndx').unlink()
    (app / 'win00007.win').write_bytes(b'original')
    monkeypatch.setattr(module, 'launch', fake_report({'DemoCatalog': DEMO_CATALOG, 'Navegación': NAVEGACION}))
    task = eng.start(copy_id, 'window_report')
    result = eng.status(task['task_id'])
    assert result['status'] == 'exported', result.get('error')
    return eng, copy_id, task['task_id']


def test_object_changes_verified(reported, monkeypatch):
    eng, copy_id, report = reported
    listing = eng.window_report(report, 'DemoCatalog')
    assert [o['index'] for o in listing['objects']] == [0, 1, 2, 3]
    patch = eng.prepare_object_patch(copy_id, report, [LINK])
    assert patch['review'][0]['before'] == 'DemoCode=="(OTRO)"' and 'driver' not in patch
    monkeypatch.setattr(module, 'launch_driver', fake_object_driver({'DemoCatalog': EDITED, 'Navegación': NAVEGACION}))
    task = eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])
    result = eng.status(task['task_id'])
    assert result['status'] == 'verified', result.get('problems')
    assert (eng.copy(copy_id) / 'win00007.win').read_bytes() == b'edited by WindowMaker'
    assert result['png_paths']['DemoCatalog'].endswith('DemoCatalog.png')
    # The verified report is the new baseline for further edits.
    after = eng.window_report(task['task_id'], 'DemoCatalog')
    assert after['objects'][2]['links'][1]['fields']['Expression'] == LINK['expression']
    eng.prepare_object_patch(copy_id, task['task_id'], [{**LINK, 'expression': 'X'}])
    with pytest.raises(ValueError, match='already applied'):
        eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])


@pytest.mark.parametrize('problem', ['timeout', 'exit3', 'bad_png'])
def test_object_edit_requires_a_complete_native_reprint(reported, monkeypatch, problem):
    eng, cid, report = reported
    patch = eng.prepare_object_patch(cid, report, [LINK])
    simulate = fake_object_driver({'DemoCatalog': EDITED, 'Navegación': NAVEGACION})

    def driver(job_path, cwd, allow_elevation=False):
        handle = simulate(job_path, cwd, allow_elevation)
        output = Path(job_path).with_name('driver_result.json')
        record = json.loads(output.read_text(encoding='utf-8'))
        if problem == 'bad_png':
            (Path(cwd) / 'report/DemoCatalog.png').write_bytes(b'png')
        else:
            record['report_exit'] = None if problem == 'timeout' else 3
            output.write_text(json.dumps(record), encoding='utf-8')
        return handle

    monkeypatch.setattr(module, 'launch_driver', driver)
    before = module.tree_digest(eng.copy(cid))
    task = eng.start(cid, 'object_changes', patch_id=patch['patch_id'])
    result = eng.status(task['task_id'])
    assert result['status'] == 'rolled_back' and result['problems']
    assert module.tree_digest(eng.copy(cid)) == before


@pytest.mark.parametrize('driver', [
    fake_object_driver({'DemoCatalog': page('DemoCatalog', BACKGROUND, WIZARD, borrar(LINK['expression']),
                                             label(location=(11, 10, 61, 25))), 'Navegación': NAVEGACION}),
    fake_object_driver({}, applied=False),
    fake_object_driver({'DemoCatalog': DEMO_CATALOG, 'Navegación': NAVEGACION}),
])
def test_object_changes_roll_back(reported, monkeypatch, driver):
    eng, copy_id, report = reported
    patch = eng.prepare_object_patch(copy_id, report, [LINK])
    monkeypatch.setattr(module, 'launch_driver', driver)
    result = eng.status(eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])['task_id'])
    assert result['status'] == 'rolled_back' and result['problems']
    assert (eng.copy(copy_id) / 'win00007.win').read_bytes() == b'original'


def test_object_patch_requires_current_report(reported, monkeypatch):
    eng, copy_id, report = reported
    patch = eng.prepare_object_patch(copy_id, report, [LINK])
    (eng.copy(copy_id) / 'win00007.win').write_bytes(b'changed by hand')
    with pytest.raises(ValueError, match='changed since the report'):
        eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])
    with pytest.raises(ValueError, match='changed after this report'):
        eng.prepare_object_patch(copy_id, report, [LINK])
    other = eng.copy_project(str(eng.ws.projects[0]))['copy_id']
    with pytest.raises(ValueError, match='another working copy'):
        eng.prepare_object_patch(other, report, [LINK])


# ---------------------------------------------------------------- wizards: tag substitution and deletion

def symbol(expr='Bomba_Marcha AND NOT Bomba_Falla', stmt=('Bomba_Marcha = 1;', 'Show "Bomba_Marcha";'),
           caption='Bomba_Marcha', location=(300, 100, 340, 140)):
    return obj('Wizard', *location, 'Object Name:            Symbol Factory',
               'Property:', 'Data Type:      STRING', 'Name:           CatFile', f'Value:          {caption}',
               'Property:', 'Data Type:      EXPRESSION', 'Name:           FCD_EXPR', f'Value:          {expr}', '',
               'Property:', 'Data Type:      STATEMENT', 'Name:           TPA_STMT', f'Value:          {stmt[0]}',
               *stmt[1:], '',
               'Property:', 'Data Type:      DWORD', 'Name:           bits', 'Value:          0x0')


BOMBAS = page('Bombas', BACKGROUND, symbol(), label('Bomba', (10, 10, 60, 25)), borrar())
TAGS = {'window': 'Bombas', 'action': 'substitute_tags', 'tags': {'bomba_marcha': 'Bomba2_Marcha'}}


@pytest.mark.parametrize('text, expected', [
    ('Bomba_Marcha AND NOT Bomba_Falla', 'B2 AND NOT Bomba_Falla'),
    ('bomba_marcha.Value + Bomba_Marcha2', 'B2.Value + Bomba_Marcha2'),
    ('Show "Bomba_Marcha"; X.Bomba_Marcha = 1;', 'Show "Bomba_Marcha"; X.Bomba_Marcha = 1;'),
    ('IF Bomba_Marcha THEN Msg = "Bomba_Marcha on"; ENDIF;', 'IF B2 THEN Msg = "Bomba_Marcha on"; ENDIF;')])
def test_tag_names_are_replaced_like_substitute_tags(text, expected):
    assert objs.substitute_tag_names(text, {'Bomba_Marcha': 'B2'}) == expected


def test_plan_tag_substitution_in_wizard_properties_only():
    pages = {'Bombas': wnd.parse_report(BOMBAS)}
    driver, review, expected = objs.plan(pages, [TAGS])
    assert driver[0]['ops'] == [{'id': 0, 'op': 'tags', 'target': None, 'tags': {'bomba_marcha': 'Bomba2_Marcha'}}]
    assert [(r['index'], r['before'], r['after']) for r in review] == [(1, ['bomba_marcha'], ['Bomba2_Marcha'])]
    raw = expected['Bombas']['objects'][1]['raw']
    assert 'Value:          Bomba2_Marcha AND NOT Bomba_Falla' in raw
    assert 'Value:          Bomba2_Marcha = 1;' in raw and 'Show "Bomba_Marcha";' in raw  # quoted text untouched
    assert 'Value:          Bomba_Marcha' in raw  # a STRING property (not an expression) is untouched
    assert expected['Bombas']['changed'] == [1]


def test_plan_tag_substitution_in_links_and_scripts():
    change = {'window': 'DemoCatalog', 'action': 'substitute_tags', 'tags': {'DemoCode': 'DemoId'}, 'index': 2}
    driver, review, expected = objs.plan(parsed('DemoCatalog'), [change])
    assert driver[0]['ops'][0]['target']['width'] == 115
    want = expected['DemoCatalog']['objects'][2]
    assert 'Expression  :DemoId=="(OTRO)"' in want['raw']
    assert want['statements'][0].splitlines()[1].strip() == 'CALL DemoList( "Del", DemoId);'


@pytest.mark.parametrize('change, message', [
    ({**TAGS, 'tags': {'Nadie': 'Otro'}}, 'uses tag'),
    ({**TAGS, 'tags': {'Bomba_Marcha': 'bomba_marcha'}}, 'by itself'),
    ({**TAGS, 'tags': {'Bomba_Marcha': 'Mal Nombre'}}, 'not an InTouch tag name'),
    ({**TAGS, 'tags': {}}, '1-50'),
    ({**TAGS, 'index': 2}, 'uses tag'),  # the label shows a caption, its link uses DemoVisible
])
def test_plan_tag_substitution_rejects(change, message):
    with pytest.raises(ValueError, match=message):
        objs.plan({'Bombas': wnd.parse_report(BOMBAS)}, [change])


def test_plan_delete_runs_first_and_reindexes_the_expectation():
    delete = {'window': 'DemoCatalog', 'action': 'delete_object', 'index': 1}
    driver, review, expected = objs.plan(parsed('DemoCatalog'), [LINK, delete])
    assert [op['op'] for op in driver[0]['ops']] == ['delete', 'link']
    assert driver[0]['ops'][0]['target']['x'] == 100  # the wizard's own bounds
    assert review[1]['caption'] == 'Symbol Factory' and review[1]['after'] is None
    want = expected['DemoCatalog']
    assert len(want['objects']) == 3 and want['deleted'] == [1] and want['changed'] == [1]
    with pytest.raises(ValueError, match='also deleted'):
        objs.plan(parsed('DemoCatalog'), [delete, {**LINK, 'index': 1}])
    with pytest.raises(ValueError, match='deleted twice'):
        objs.plan(parsed('DemoCatalog'), [delete, delete])


def test_verify_accepts_deletion_and_rejects_the_wrong_one(tmp_path):
    expected = objs.plan(parsed('DemoCatalog'), [{'window': 'DemoCatalog', 'action': 'delete_object', 'index': 1}])[2]
    right = page('DemoCatalog', BACKGROUND, borrar(), label())
    assert objs.verify(expected, *reports(tmp_path, {'DemoCatalog': right, 'Navegación': NAVEGACION}))[0] == []
    wrong = page('DemoCatalog', BACKGROUND, WIZARD, label())
    assert objs.verify(expected, *reports(tmp_path / 'x', {'DemoCatalog': wrong, 'Navegación': NAVEGACION}))[0]
    none = DEMO_CATALOG
    problems = objs.verify(expected, *reports(tmp_path / 'y', {'DemoCatalog': none, 'Navegación': NAVEGACION}))[0]
    assert problems[0]['problem'] == 'object count differs from the plan'


def test_verify_tag_substitution_ignores_dictionary_case(tmp_path):
    change = {'window': 'DemoCatalog', 'action': 'substitute_tags', 'tags': {'demovisible': 'demovisible2'}}
    expected = objs.plan(parsed('DemoCatalog'), [change])[2]
    after = page('DemoCatalog', BACKGROUND, WIZARD, borrar(),
                 [line.replace('DemoVisible', 'DemoVisible2') for line in label()])
    assert objs.verify(expected, *reports(tmp_path, {'DemoCatalog': after, 'Navegación': NAVEGACION}))[0] == []


def test_wizard_deletion_end_to_end(reported, monkeypatch):
    eng, copy_id, report = reported
    patch = eng.prepare_object_patch(copy_id, report, [{'window': 'DemoCatalog', 'action': 'delete_object', 'index': 1}])
    assert patch['review'][0]['object'] == 'Wizard'
    after = {'DemoCatalog': page('DemoCatalog', BACKGROUND, borrar(), label()), 'Navegación': NAVEGACION}
    monkeypatch.setattr(module, 'launch_driver', fake_object_driver(after))
    result = eng.status(eng.start(copy_id, 'object_changes', patch_id=patch['patch_id'])['task_id'])
    assert result['status'] == 'verified', result.get('problems')


# ---------------------------------------------------------------- driver restarts after a WindowMaker crash

from windowsmaker_mcp import uidriver  # noqa: E402


class FakeProcess:
    def __init__(self, code=None):
        self.returncode = code

    def poll(self):
        return self.returncode


def fake_driver_class(crash_sessions, opening_crash=True):
    sessions = []

    class FakeDriver:
        opening_crash = True

        def __init__(self, wm_exe, app, log):
            sessions.append(self)
            self.app = Path(app)
            self.lock_at_start = (self.app / 'appedit.lok').exists()
            self.opening_crash = opening_crash
            self.crash = len(sessions) <= crash_sessions
            self.process = FakeProcess()

        def start(self):
            pass

        def edit_window(self, group):
            if self.crash:
                self.process.returncode = 0xC0000005
                lock = self.app / 'appedit.lok'  # a crashing wm.exe leaves its read-only edit lock behind
                lock.write_text('lock')
                lock.chmod(0o444)
                crash = uidriver.WindowMakerCrashed('WindowMaker exited while opening (code 0xc0000005)')
                crash.opening = group['window'] if self.opening_crash else None
                raise crash
            return [{'id': op['id'], 'status': 'applied', 'popups': []} for op in group['ops']]

        def save_all(self):
            return []

        def close(self):
            self.process.returncode = 0
            return 0
    return FakeDriver, sessions


@pytest.mark.parametrize('crashes, status, sessions_used', [(1, 'applied', 2), (2, 'applied', 3), (3, None, 3), (0, 'applied', 1)])
def test_driver_restarts_after_a_crash_before_saving(tmp_path, monkeypatch, crashes, status, sessions_used):
    driver_class, sessions = fake_driver_class(crashes)
    monkeypatch.setattr(uidriver, 'Driver', driver_class)
    job = tmp_path / 'driver_job.json'
    job.write_text(json.dumps({'app': str(tmp_path), 'wm_exe': 'wm.exe',
                               'windows': [{'window': 'W', 'ops': [{'id': 0, 'op': 'delete'}]}]}), encoding='utf-8')
    uidriver.main(str(job))
    result = json.loads((tmp_path / 'driver_result.json').read_text(encoding='utf-8'))
    assert len(sessions) == sessions_used and len(result['restarts']) == min(crashes, uidriver.MAX_ATTEMPTS - 1)
    assert [o['status'] for o in result['objects']] == ([status] if status else [])
    assert result['still_running'] is False


def test_restart_removes_the_lock_the_crashed_windowmaker_left(tmp_path, monkeypatch):
    driver_class, sessions = fake_driver_class(1)
    monkeypatch.setattr(uidriver, 'Driver', driver_class)
    job = tmp_path / 'driver_job.json'
    job.write_text(json.dumps({'app': str(tmp_path), 'wm_exe': 'wm.exe',
                               'windows': [{'window': 'W', 'ops': [{'id': 0, 'op': 'delete'}]}]}), encoding='utf-8')
    uidriver.main(str(job))
    # WindowMaker started on a locked folder exits at once (code 0): the retry must start on a clean folder.
    assert [s.lock_at_start for s in sessions] == [False, False]  # session 2 starts on a clean folder
    assert not (tmp_path / 'appedit.lok').exists()
    assert 'removed the lock file' in (tmp_path / 'driver.log').read_text(encoding='utf-8')


@pytest.mark.parametrize('opening, explicit', [(True, True), (False, False)])
def test_same_window_killing_wm_every_time_is_reported_as_unopenable(tmp_path, monkeypatch, opening, explicit):
    driver_class, _ = fake_driver_class(uidriver.MAX_ATTEMPTS, opening_crash=opening)
    monkeypatch.setattr(uidriver, 'Driver', driver_class)
    job = tmp_path / 'driver_job.json'
    job.write_text(json.dumps({'app': str(tmp_path), 'wm_exe': 'wm.exe',
                               'windows': [{'window': 'Históricos', 'ops': [{'id': 0, 'op': 'delete'}]}]}), encoding='utf-8')
    uidriver.main(str(job))
    result = json.loads((tmp_path / 'driver_result.json').read_text(encoding='utf-8'))
    assert ('unopenable_window' in result) is explicit
    if explicit:
        assert result['unopenable_window'] == 'Históricos'
        last = result['error'].strip().splitlines()[-1]
        assert last.startswith('This window could not be opened on this PC') and '0xc0000005' in last


# ---------------------------------------------------------------- moving a window to reach an object

MDI = (708, 100, 978, 658)           # the real MDI area of the failed run: 270 x 558 screen pixels


def test_shift_into_view():
    assert uidriver.shift_into_view((1224, 550), MDI) == (-255, 0)     # object 331 px into a window at x 893
    assert uidriver.shift_into_view((800, 300), MDI) == (0, 0)         # already inside
    assert uidriver.shift_into_view((700, 90), MDI) == (16, 18)        # left/above: move right/down with margin
    assert uidriver.shift_into_view((850, 700), MDI) == (0, -(700 - (658 - 1 - 8)))
    assert uidriver.inside((42, 440), (0, 0, 43, 441)) and not uidriver.inside((43, 440), (0, 0, 43, 441))


class MovingGui:
    """One MDI child at a screen rectangle; the MDI client sits at MDI; child coordinates are relative to it."""

    def __init__(self, rect, can_move=True):
        self.rect, self.can_move = rect, can_move

    GetParent = staticmethod(lambda w: 'mdi')
    IsWindow = staticmethod(lambda w: True)
    GetClassName = staticmethod(lambda w: 'WindowClient')

    def GetWindowRect(self, w):
        return self.rect

    def ScreenToClient(self, parent, point):
        return point[0] - MDI[0], point[1] - MDI[1]

    def SetWindowPos(self, w, after, x, y, cx, cy, flags):
        if self.can_move:
            width, height = self.rect[2] - self.rect[0], self.rect[3] - self.rect[1]
            self.rect = (x + MDI[0], y + MDI[1], x + MDI[0] + width, y + MDI[1] + height)


class MoveDriver(uidriver.Driver):
    BORDER = (8, 31)                 # frame left / caption height: client starts here inside the window rect

    def __init__(self, rect=(885, 133, 1352, 654), can_move=True):
        self.gui = MovingGui(rect, can_move)
        self.con = type('Con', (), {'SWP_NOSIZE': 1, 'SWP_NOZORDER': 4, 'SWP_NOACTIVATE': 16})
        self.log_lines = []

    def log(self, message):
        self.log_lines.append(message)

    def geometry(self, window):
        l, t, r, b = self.gui.rect
        return {'window_rect': self.gui.rect, 'client': (l + 8, t + 31, r - 8, b - 8), 'mdi': MDI}

    def visible_area(self, window):
        l, t, r, b = self.geometry(window)['client']
        x0, y0, x1, y1 = max(l, MDI[0]), max(t, MDI[1]), min(r, MDI[2]), min(b, MDI[3])
        return (x0 - l, y0 - t, max(x0 - l, x1 - l), max(y0 - t, y1 - t))

    def log_geometry(self, window, what):
        self.log_lines.append(what)


TARGET = {'px': 331, 'py': 386}


def test_reach_leaves_a_visible_window_alone():
    driver = MoveDriver(rect=(720, 110, 1187, 631))
    assert driver.reach(None, {'px': 20, 'py': 30}) == (20, 30) and getattr(driver, 'moved', {}) == {}


def test_reach_moves_the_window_until_the_object_is_in_view_and_puts_it_back(monkeypatch):
    monkeypatch.setattr(uidriver.time, 'sleep', lambda s: None)
    original = (885, 133, 1352, 654)     # the reported case: only x 0-85 of the window is visible
    driver = MoveDriver(rect=original)
    assert driver.reach(None, TARGET) == (331, 386)   # client coordinates need no compensation
    assert driver.gui.rect != original and uidriver.inside((331, 386), driver.visible_area(None))
    assert driver.restore_positions() is True
    assert driver.gui.rect == original and driver.moved == {}


def test_restore_reports_a_window_that_did_not_go_back(monkeypatch):
    monkeypatch.setattr(uidriver.time, 'sleep', lambda s: None)
    driver = MoveDriver()
    driver.reach(None, TARGET)
    driver.gui.can_move = False                        # WindowMaker ignores the move back
    assert driver.restore_positions() is False


def test_reach_refuses_clearly_and_restores_when_the_window_cannot_be_moved(monkeypatch):
    monkeypatch.setattr(uidriver.time, 'sleep', lambda s: None)
    original = (885, 133, 1352, 654)
    driver = MoveDriver(rect=original, can_move=False)
    with pytest.raises(RuntimeError, match='outside the part of the window.*even after moving the window'):
        driver.reach(None, TARGET)
    assert driver.gui.rect == original


# ---------------------------------------------------------------- settling after startup

def test_settle_waits_until_the_cpu_use_stays_quiet(monkeypatch):
    clock = {'now': 0.0}
    monkeypatch.setattr(uidriver.time, 'time', lambda: clock['now'])
    monkeypatch.setattr(uidriver.time, 'sleep', lambda seconds: clock.__setitem__('now', clock['now'] + seconds))
    busy_until = 10                                    # wm.exe keeps loading DLLs for 10 s, then goes quiet

    class Settling(uidriver.Driver):
        def __init__(self):
            self.log_lines = []
            self.process = FakeProcess()

        def log(self, message):
            self.log_lines.append(message)

        def cpu_seconds(self):
            return min(clock['now'], busy_until)       # one CPU second per second while busy, then flat

    driver = Settling()
    monkeypatch.setitem(__import__('sys').modules, 'win32event',
                        type('E', (), {'WaitForInputIdle': staticmethod(lambda h, ms: 0)}))
    driver.process._handle = 1
    driver.settle(margin=4.0, quiet=4.0, limit=60)
    assert clock['now'] >= busy_until + 4 and 'settled after' in driver.log_lines[-1]


# ---------------------------------------------------------------- real mouse clicks (Open Window dialog)

def test_real_click_only_clicks_the_window_under_the_cursor(monkeypatch):
    events = []
    fake_api = type('Api', (), {'SetCursorPos': staticmethod(lambda p: events.append(('move', p))),
                                'mouse_event': staticmethod(lambda flag, *a: events.append(('button', flag)))})
    monkeypatch.setitem(__import__('sys').modules, 'win32api', fake_api)
    monkeypatch.setattr(uidriver.time, 'sleep', lambda s: None)

    class Clicking(uidriver.Driver):
        def __init__(self, under):
            self.log_lines = []
            self.con = type('Con', (), {'GA_ROOT': 2, 'MOUSEEVENTF_LEFTDOWN': 2, 'MOUSEEVENTF_LEFTUP': 4})
            self.gui = type('Gui', (), {'ClientToScreen': staticmethod(lambda h, p: (p[0] + 100, p[1] + 200)),
                                        'GetAncestor': staticmethod(lambda h, f: h),
                                        'SetForegroundWindow': staticmethod(lambda h: None),
                                        'WindowFromPoint': staticmethod(lambda p: under)})

        def log(self, message):
            self.log_lines.append(message)

    Clicking(under='list').real_click('list', 7, 9)
    assert events == [('move', (107, 209)), ('button', 2), ('button', 4)]
    events.clear()
    with pytest.raises(RuntimeError, match='Refusing to click'):
        Clicking(under='other').real_click('list', 7, 9)
    assert events == [('move', (107, 209))]            # the cursor moved but nothing was pressed


# ---------------------------------------------------------------- hardening regressions

def test_substitute_tag_names_skips_comments_and_escaped_quotes():
    script = (
        '{ Comment mentioning Tag1 and "Tag1"\n  still Tag1 }\n'
        'Msg = "say \\"Tag1\\" and {Tag1}";\n'
        'Tag1 = Tag1 + 1;'
    )
    out = objs.substitute_tag_names(script, {'Tag1': 'Tag2'})
    assert '{ Comment mentioning Tag1 and "Tag1"\n  still Tag1 }' in out
    assert 'Msg = "say \\"Tag1\\" and {Tag1}";' in out
    assert out.endswith('Tag2 = Tag2 + 1;')


def test_substitute_tag_names_supports_intouch_chars_and_supertag_boundaries():
    assert objs.substitute_tag_names('Pump\\Speed + Pump + Speed', {'Pump': 'Motor'}) == 'Pump\\Speed + Motor + Speed'
    assert objs.substitute_tag_names('Pump\\Speed + Pump + Speed', {'Speed': 'RPM'}) == 'Pump\\Speed + Pump + RPM'
    assert objs.substitute_tag_names('Pump\\Speed.Value + Pump', {'Pump\\Speed': 'Motor\\RPM'}) == 'Motor\\RPM.Value + Pump'
    assert objs.substitute_tag_names('Motor-1 + Motor + Tank#2', {'Motor': 'Pump'}) == 'Motor-1 + Pump + Tank#2'
    assert objs.substitute_tag_names('Motor-1 + Tank#2 + PLC@1', {
        'Motor-1': 'Motor-2', 'Tank#2': 'Tank#3', 'PLC@1': 'PLC@2',
    }) == 'Motor-2 + Tank#3 + PLC@2'
    # Plan accepts extended InTouch tag chars and SuperTag names.
    btn = obj('Button', 20, 20, 120, 50, 'Caption  :Run', '',
              '    Link:', 'Type: Disable - Discrete Expression', 'Expression  :Motor-1 OR Pump\\Speed OR Tank#2')
    pages = {'Win': wnd.parse_report(page('Win', btn))}
    driver, review, expected = objs.plan(pages, [{
        'window': 'Win', 'action': 'substitute_tags',
        'tags': {'Motor-1': 'Motor-2', 'Pump\\Speed': 'Pump\\RPM', 'Tank#2': 'Tank@2'},
    }])
    assert driver[0]['ops'][0]['op'] == 'tags'
    raw_expr = [l for l in expected['Win']['objects'][0]['raw'] if l.startswith('Expression')][0]
    assert 'Motor-2 OR Pump\\RPM OR Tank@2' in raw_expr


def test_plan_link_lookup_tolerates_colon_spacing():
    btn = obj('Button', 20, 20, 120, 50, 'Caption  :Ok', '',
              '    Link:', 'Type  :   Disable - Discrete Expression', 'Expression  :OldTag')
    pages = {'Win': wnd.parse_report(page('Win', btn))}
    driver, review, expected = objs.plan(pages, [{
        'window': 'Win', 'action': 'set_link_expression', 'index': 0, 'link': 'disable', 'expression': 'NewTag',
    }])
    assert review[0]['after'] == 'NewTag'
    assert any('NewTag' in l for l in expected['Win']['objects'][0]['raw'])


def test_click_target_ignores_objects_deleted_in_same_batch():
    cover = obj('Rectangle', 270, 370, 400, 400)
    pages = {'DemoCatalog': wnd.parse_report(page('DemoCatalog', BACKGROUND, WIZARD, borrar(), label(), cover))}
    # Without deleting the cover, object 2 is covered.
    with pytest.raises(ValueError, match='covered'):
        objs.plan(pages, [LINK])
    # Deleting the covering rectangle (index 4) in the same batch unblocks editing object 2.
    driver, review, expected = objs.plan(pages, [
        {'window': 'DemoCatalog', 'action': 'delete_object', 'index': 4},
        LINK,
    ])
    assert [op['op'] for op in driver[0]['ops']] == ['delete', 'link']
    assert expected['DemoCatalog']['deleted'] == [4]
    # Deleting both a covered object and its cover deletes the topmost (index 4) first.
    driver2, _, _ = objs.plan(pages, [
        {'window': 'DemoCatalog', 'action': 'delete_object', 'index': 2},
        {'window': 'DemoCatalog', 'action': 'delete_object', 'index': 4},
    ])
    assert [op['id'] for op in driver2[0]['ops']] == [1, 0]


# ---------------------------------------------------------------- Wave 6 offline link & action-script planning


def test_dual_actions_promotion_and_classify_execution_mode_routing():
    assert objs.WINDOWMAKER_ONLY_ACTIONS == frozenset()
    assert {'set_link_expression', 'set_action_script'} <= objs.DUAL_ACTIONS
    assert {'set_link_expression', 'set_action_script'} <= objs.OFFLINE_ACTIONS

    tags = {
        'TagA': {'id': 2, 'name': 'TagA', 'type': 'MemoryDisc'},
        'TagB': {'id': 3, 'name': 'TagB', 'type': 'MemoryInt'},
        'MsgTag': {'id': 4, 'name': 'MsgTag', 'type': 'MemoryMsg'},
    }
    link_ch = {'window': 'Main', 'action': 'set_link_expression', 'index': 0, 'link': 'visibility', 'expression': 'TagA == 1'}
    script_ch = {'window': 'Main', 'action': 'set_action_script', 'index': 0, 'script': 'TagA = 1;\r\nHideSelf;'}
    move_ch = {'window': 'Main', 'action': 'move_resize_object', 'index': 0, 'dx': 5}

    # Backwards-compatible: without .win files OR without tagname.x -> windowmaker
    assert objs.classify_execution_mode([link_ch], has_win_files=False, has_tagname_x=False) == 'windowmaker'
    assert objs.classify_execution_mode([link_ch], has_win_files=True, has_tagname_x=False) == 'windowmaker'
    assert objs.classify_execution_mode([link_ch], has_win_files=False, has_tagname_x=True) == 'windowmaker'
    assert objs.classify_execution_mode([script_ch], has_win_files=True, has_tagname_x=False) == 'windowmaker'

    # With both .win files and tagname.x -> offline (including mixed with offline-only ops!)
    assert objs.classify_execution_mode([link_ch], has_win_files=True, has_tagname_x=True) == 'offline'
    assert objs.classify_execution_mode([script_ch], has_win_files=True, has_tagname_x=True) == 'offline'
    assert objs.classify_execution_mode([move_ch, link_ch, script_ch], has_win_files=True, has_tagname_x=True) == 'offline'
    assert objs.classify_execution_mode([link_ch, script_ch], has_win_files=True, has_tagname_x=True, tag_by_name=tags) == 'offline'

    # Mixed offline-only + set_link_expression when tagname.x is missing -> ValueError
    with pytest.raises(ValueError, match='tagname.x is missing'):
        objs.classify_execution_mode([move_ch, link_ch], has_win_files=True, has_tagname_x=False)

    # UnsupportedQuickScriptError with tag_by_name -> cleanly falls back to windowmaker for pure dual batch
    bad_expr = {**link_ch, 'expression': 'UnknownTag == 1'}
    bad_script = {**script_ch, 'script': 'CALL ExternalFn(TagB);'}
    assert objs.classify_execution_mode([bad_expr], has_win_files=True, has_tagname_x=True, tag_by_name=tags) == 'windowmaker'
    assert objs.classify_execution_mode([bad_script], has_win_files=True, has_tagname_x=True, tag_by_name=tags) == 'windowmaker'

    # UnsupportedQuickScriptError mixed with offline-only action -> clear ValueError (cannot fall back)
    with pytest.raises(ValueError, match='Cannot compile QuickScript offline'):
        objs.classify_execution_mode([move_ch, bad_expr], has_win_files=True, has_tagname_x=True, tag_by_name=tags)

    # Direct-tag link compilability check
    direct_ok = {'window': 'Main', 'action': 'set_link_expression', 'index': 0, 'link_type': 609, 'expression': 'MsgTag'}
    assert objs.classify_execution_mode([direct_ok], has_win_files=True, has_tagname_x=True, tag_by_name=tags) == 'offline'
    direct_bad = {'window': 'Main', 'action': 'set_link_expression', 'index': 0, 'link_type': 609, 'expression': 'MissingMsg'}
    with pytest.raises(ValueError, match='Cannot compile QuickScript offline'):
        objs.classify_execution_mode([direct_bad], has_win_files=True, has_tagname_x=True, tag_by_name=tags)


def test_plan_offline_and_verify_offline_for_links_and_action_scripts(tmp_path: Path):
    import hashlib
    import struct
    from windowsmaker_mcp import bytecode, qscript, tagdb, tlv, winobjects as wo

    # Build a synthetic tagname.x (1-based tag IDs: 1=$System, 2=Pump_Run, 3=Batch_Cnt, 4=Level_PV, 5=Note_Msg, 6=Note_Msg2)
    def _slot(name: str, raw_type: int, *, scope: int = 0, group_id: int = 1) -> bytes:
        buf = bytearray(512)
        nb = name.encode('cp1252')
        buf[0:len(nb)] = nb
        buf[84] = raw_type
        buf[86] = scope
        struct.pack_into('<H', buf, 88, group_id)
        return bytes(buf)

    slots = [
        _slot('$System', 0xD9, scope=0xFF, group_id=0),
        _slot('Pump_Run', 0xD1),
        _slot('Batch_Cnt', 0xD3),
        _slot('Level_PV', 0xD5),
        _slot('Note_Msg', 0xD7),
        _slot('Note_Msg2', 0xD7),
    ]
    hdr = bytearray(512)
    struct.pack_into('<II', hdr, 0, 0xABCD1234, 8)
    struct.pack_into('<HH', hdr, 0x0C, len(slots), 0)
    hdr[44:48] = b'XDB_'
    app = tmp_path / 'offline_app'
    app.mkdir()
    (app / 'tagname.x').write_bytes(bytes(hdr) + b''.join(slots))
    tags = tagdb.read_tagname_x(app)['by_name']

    def _r(rid: int, payload: bytes | None = None) -> bytes:
        return tlv.build_record(rid, payload).to_bytes()

    def _enc(text: str) -> bytes:
        return text.encode('cp1252') + b'\x00'

    def _bc(cb: qscript.CompiledBytecode) -> bytes:
        return b''.join(rec.to_bytes() for rec in cb.to_tlv_records())

    # Build Main (win00001.win) with Button (Visibility + Action Script), Text (Analog Display), Text (User Input String)
    action_402 = b''.join([
        _r(wo.RID_LINK_TYPE, tlv.encode_u32(402)),
        _r(0x8003, b'\x00'),
        _r(wo.RID_ACTION_SLOT_FLAG, tlv.encode_u32(1)),
        _r(wo.RID_LINK_SCRIPT, _enc('Pump_Run = 1;')),
        _bc(qscript.compile_script('Pump_Run = 1;', tags)),
        *(_r(wo.RID_ACTION_SLOT_FLAG, tlv.encode_u32(0)) for _ in range(12)),
    ])
    btn_links = (
        _r(wo.RID_LINKS_START)
        + _r(wo.RID_LINK_START) + action_402 + _r(wo.RID_LINK_END)
        + _r(wo.RID_LINK_START)
        + _r(wo.RID_LINK_TYPE, tlv.encode_u32(581))
        + _r(wo.RID_LINK_EXPR, _enc('Pump_Run'))
        + _bc(qscript.compile_expression('Pump_Run', tags, expected_type='discrete'))
        + _r(0x8007, tlv.encode_u32(1))
        + _r(wo.RID_LINK_END)
        + _r(wo.RID_LINKS_END)
    )
    ana_links = (
        _r(wo.RID_LINKS_START)
        + _r(wo.RID_LINK_START)
        + _r(wo.RID_LINK_TYPE, tlv.encode_u32(611))
        + _r(wo.RID_LINK_EXPR, _enc('Level_PV'))
        + _bc(qscript.compile_expression('Level_PV', tags, expected_type='real'))
        + _r(wo.RID_LINK_END)
        + _r(wo.RID_LINKS_END)
    )
    dir_links = (
        _r(wo.RID_LINKS_START)
        + _r(wo.RID_LINK_START)
        + _r(wo.RID_LINK_TYPE, tlv.encode_u32(609))
        + _r(wo.RID_LINK_TAG, _enc('Note_Msg'))
        + _r(wo.RID_DIRECT_TAG_ID, tlv.encode_u32(5))
        + _r(wo.RID_LINK_END)
        + _r(wo.RID_LINKS_END)
    )

    main_win = b''.join([
        _r(0x32),
        _r(wo.RID_FORMAT_VERSION, tlv.encode_u32(2160)),
        _r(wo.RID_TITLE, _enc('Main')),
        _r(wo.RID_WIN_WIDTH, tlv.encode_i32(800)),
        _r(wo.RID_WIN_HEIGHT, tlv.encode_i32(600)),
        # Object 0: Button
        _r(wo.RID_OBJ_START),
        _r(wo.RID_OBJ_TYPE, tlv.encode_u32(17)),
        _r(wo.RID_BBOX, struct.pack('<4i', 20, 20, 140, 60)),
        _r(wo.RID_CAPTION, _enc('Start')),
        _r(wo.RID_OBJ_END),
        btn_links,
        # Object 1: Text (Value Display Analog)
        _r(wo.RID_OBJ_START),
        _r(wo.RID_OBJ_TYPE, tlv.encode_u32(13)),
        _r(wo.RID_BBOX, struct.pack('<4i', 20, 80, 160, 110)),
        _r(wo.RID_CAPTION, _enc('###.#')),
        _r(wo.RID_OBJ_END),
        ana_links,
        # Object 2: Text (User Input String - direct 0x8009/0x802A)
        _r(wo.RID_OBJ_START),
        _r(wo.RID_OBJ_TYPE, tlv.encode_u32(13)),
        _r(wo.RID_BBOX, struct.pack('<4i', 20, 130, 220, 160)),
        _r(wo.RID_CAPTION, _enc('Note')),
        _r(wo.RID_OBJ_END),
        dir_links,
        _r(wo.RID_OBJECTS_END),
        _r(wo.RID_EOF),
    ])
    other_win = b''.join([
        _r(0x32),
        _r(wo.RID_FORMAT_VERSION, tlv.encode_u32(2160)),
        _r(wo.RID_TITLE, _enc('Other')),
        _r(wo.RID_OBJECTS_END),
        _r(wo.RID_EOF),
    ])
    (app / 'ww_wdws.ndx').write_bytes(b'    1 Main\r\n    2 Other\r\n')
    (app / 'win00001.win').write_bytes(main_win)
    (app / 'win00002.win').write_bytes(other_win)

    changes = [
        {'window': 'Main', 'action': 'set_link_expression', 'index': 0, 'link': 'visibility', 'expression': 'Pump_Run == 1 AND Batch_Cnt.02'},
        {'window': 'Main', 'action': 'set_action_script', 'index': 0, 'script': 'IF Pump_Run == 1 THEN\n    Show "Other";\nELSE\n    HideSelf;\nENDIF;'},
        {'window': 'Main', 'action': 'set_link_expression', 'bbox': [20, 80, 140, 30], 'link_kind': 'value_display_analog', 'expression': 'Level_PV + Batch_Cnt'},
        {'window': 'Main', 'action': 'set_link_expression', 'index': 2, 'link_type': 609, 'expression': 'Note_Msg2'},
    ]
    planned = objs.plan_offline(app, changes)
    assert planned['execution_mode'] == 'offline'
    assert planned['uses_tagdb'] is True
    assert len(planned['review']) == 4
    assert planned['review'][0]['after'] == 'Pump_Run == 1 AND Batch_Cnt.02'
    assert planned['review'][0]['bytecode_records'] == 6
    assert 'HideSelf;' in planned['review'][1]['after']
    assert planned['review'][2]['after'] == 'Level_PV + Batch_Cnt'
    assert planned['review'][3]['after'] == 'Note_Msg2'

    # Expected summary includes the updated links from re-parsed winobjects.parse_win()!
    exp_objs = planned['expected']['Main']['objects_summary']
    assert exp_objs[0]['links'][1]['expression'] == 'Pump_Run == 1 AND Batch_Cnt.02'
    assert 'Show "Other";' in exp_objs[0]['links'][0]['statement']
    assert exp_objs[1]['links'][0]['expression'] == 'Level_PV + Batch_Cnt'
    assert exp_objs[2]['links'][0]['tagname'] == 'Note_Msg2'

    # Apply the planned ops and verify via verify_offline()
    untouched = {'win00002.win': hashlib.sha256(other_win).hexdigest()}
    updated_bytes, apply_res = objs.apply_offline_ops_bytes(
        main_win, planned['windows'][0]['ops'], tag_by_name=tags
    )
    assert apply_res['changed'] is True
    (app / 'win00001.win').write_bytes(updated_bytes)

    diffs, details = objs.verify_offline(app, planned['expected'], untouched)
    assert diffs == []
    assert details['Main']['object_count_after'] == 3

    # Every compiled 0x802B record in the saved .win file passes bytecode inspection!
    recs = tlv.parse(updated_bytes, stop_at_sentinel=False, strict=False)
    bc_recs = [r for r in recs if r.rid == 0x802B]
    assert len(bc_recs) == 6  # 3 compiled links * (S1 + S2)
    assert all(bytecode.inspect_bytecode_tag_refs(0x802B, r.payload)['supported'] for r in bc_recs)

    # Tampering with a link expression causes verify_offline() to flag a mismatch
    tampered, _ = objs.apply_offline_ops_bytes(
        updated_bytes,
        [{'op': 'set_link_expression', 'object_index': 0, 'link': 'visibility', 'expression': 'Pump_Run'}],
        tag_by_name=tags,
    )
    (app / 'win00001.win').write_bytes(tampered)
    tampered_diffs, _ = objs.verify_offline(app, planned['expected'], untouched)
    assert tampered_diffs and tampered_diffs[0]['problem'] == 're-parsed objects differ from the plan'

    # UnsupportedQuickScriptError surfaces cleanly from plan_offline()
    (app / 'win00001.win').write_bytes(main_win)
    with pytest.raises(qscript.UnsupportedQuickScriptError, match='Unknown tag'):
        objs.plan_offline(app, [
            {'window': 'Main', 'action': 'set_link_expression', 'index': 0, 'link': 'visibility', 'expression': 'NonExistent == 1'},
        ])


def test_strict_dag_zero_circular_and_zero_lazy_imports():
    import ast

    src_dir = Path(__file__).resolve().parents[1] / 'src' / 'windowsmaker_mcp'
    modules = ('winobjects', 'bytecode', 'qscript', 'objects')
    graph: dict[str, set[str]] = {m: set() for m in modules}

    for mod_name in modules:
        tree = ast.parse((src_dir / f'{mod_name}.py').read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module in graph:
                    graph[mod_name].add(node.module)
                elif node.module is None:
                    for alias in node.names:
                        if alias.name in graph:
                            graph[mod_name].add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith('windowsmaker_mcp.'):
                        target = alias.name.split('.', 1)[1]
                        if target in graph:
                            graph[mod_name].add(target)

    # winobjects must NOT import qscript, bytecode, or objects
    assert graph['winobjects'] == set(), f'winobjects must stay acyclic leaf, got {graph["winobjects"]}'

    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node_name: str) -> None:
        visiting.add(node_name)
        for dep in graph[node_name]:
            assert dep not in visiting, f'Circular import detected: {node_name} -> {dep} ({graph})'
            if dep not in visited:
                _dfs(dep)
        visiting.remove(node_name)
        visited.add(node_name)

    for m in modules:
        if m not in visited:
            _dfs(m)

    # Zero lazy in-function imports in winobjects.py and objects.py
    for owned in ('winobjects', 'objects'):
        tree = ast.parse((src_dir / f'{owned}.py').read_text(encoding='utf-8'))
        lazy = [
            child.lineno
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for child in ast.walk(node)
            if isinstance(child, (ast.Import, ast.ImportFrom))
        ]
        assert lazy == [], f'Found lazy imports in {owned}.py at lines {lazy}'
