"""End-to-end engineering checks, exclusively on a new working copy.

    python scripts/engineering_smoke.py --project "C:\\path\\to\\InTouch\\App" --allow-elevation
"""
import asyncio
import hashlib
import json
from pathlib import Path
import sys
from mcp import Client, StdioServerParameters

from _args import ROOT, project_args


async def main():
    opts = project_args(__doc__.splitlines()[0])
    root, source, elevate = ROOT, Path(opts.project), opts.allow_elevation
    before = {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob('*') if p.is_file()}
    params = StdioServerParameters(command=sys.executable, args=[
        '-m', 'intouch_mcp.server', '--allow-native', '--workspace', opts.workspace, '--project', str(source)])
    async with Client(params, read_timeout_seconds=120) as client:
        async def call(name, args):
            result = await client.call_tool(name, args)
            if result.is_error:
                raise RuntimeError(str(result.content))
            return result.structured_content

        async def wait(task):
            if task['status'] not in ('running', 'verifying'):
                print(json.dumps(task, indent=2), flush=True)
                return task
            for _ in range(90):
                await asyncio.sleep(2)
                task = await call('get_engineering_status', {'task_id': task['task_id']})
                if task['status'] not in ('running', 'verifying'):
                    print(json.dumps(task, indent=2), flush=True)
                    return task
            raise RuntimeError('Native operation still running; inspect manually, no process was killed')

        inspection = await call('inspect_project', {'project_path': str(source)})
        copy = await call('create_working_copy', {'source_project': str(source)})
        print(json.dumps(copy), flush=True)
        scripts = await call('read_scripts', {'project_path': copy['project_path'], 'limit': 20})
        resolutions = await call('read_window_resolutions', {'copy_id': copy['copy_id']})

        dump = await wait(await call('export_tag_dictionary', {'copy_id': copy['copy_id'], 'allow_elevation': elevate}))
        assert dump['status'] in ('verified', 'exported'), dump
        table = await call('read_tag_dictionary', {'export_task_id': dump['task_id'], 'section': 'MemoryInt', 'limit': 1})
        print('MEMORY INTEGER FIELDS', table['schema'], flush=True)
        patch = await call('prepare_tag_changes', {'export_task_id': dump['task_id'], 'changes': [
            {'section': 'MemoryInt', 'name': 'MCP_TestCounter', 'fields': {
                'Comment': 'MCP offline engineering verification', 'InitialValue': '7',
                'MinValue': '0', 'MaxValue': '1000', 'HiAlarmState': 'On',
                'HiAlarmValue': '100', 'HiAlarmPri': '500'}}]})
        tested = await wait(await call('test_tag_changes', {'copy_id': copy['copy_id'], 'patch_id': patch['patch_id'], 'allow_elevation': elevate}))
        assert tested['status'] in ('verified', 'test_process_completed'), tested
        loaded = await wait(await call('apply_tag_changes', {'copy_id': copy['copy_id'], 'patch_id': patch['patch_id'], 'allow_elevation': elevate}))
        assert loaded['status'] == 'verified', loaded

        config = await call('update_configuration', {'copy_id': copy['copy_id'], 'changes': {'GridVisible': 1, 'GridInterval': 8}})
        actual = await call('read_configuration', {'copy_id': copy['copy_id']})
        assert actual['settings']['GridInterval'] == '8'

        screen = await call('create_screen', {'screen': {'title': 'MCP Script Test', 'on_show': 'MCP_TestCounter = 7;',
            'objects': [{'id': 'increment', 'kind': 'button', 'x': 20, 'y': 20, 'width': 160, 'height': 40,
                         'text': 'Incrementar', 'on_left_up': 'MCP_TestCounter = MCP_TestCounter + 1;'},
                        {'id': 'value', 'kind': 'text', 'x': 20, 'y': 80, 'width': 160, 'height': 40,
                         'text': '####', 'tag': 'MCP_TestCounter'}]}})
        window_patch = await call('prepare_window_changes', {
            'copy_id': copy['copy_id'],
            'changes': [{'action': 'create', 'screen_id': screen['screen_id']}]})
        window_task = await wait(await call('apply_window_changes', {
            'copy_id': copy['copy_id'], 'patch_id': window_patch['patch_id'], 'allow_elevation': elevate}))
        assert window_task['status'] == 'verified', window_task

        comparison = await call('compare_working_copy', {'copy_id': copy['copy_id']})
        after = {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob('*') if p.is_file()}
        assert before == after, 'Original project changed during engineering test'
        result = {'inspection_windows': len(inspection['windows']), 'copy': copy,
                  'script_counts': scripts['counts'], 'window_resolutions': len(resolutions['windows']),
                  'tag_alarm_roundtrip': loaded, 'configuration': config,
                  'window_changes': window_task, 'comparison': comparison,
                  'original_files_unchanged': len(before)}
        output = root / 'work' / 'engineering-result.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2), encoding='utf-8')
        print(json.dumps(result, indent=2), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
