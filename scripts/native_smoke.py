"""Import the generated demo screen through MCP into a disposable working copy (or legacy blank app).

Prefer passing ``--project`` to use the modern working-copy window flow
(``create_working_copy`` + ``prepare_window_changes`` + ``apply_window_changes``).
Without ``--project``, this script falls back to the deprecated blank-app
``prepare_import`` / ``execute_import`` / ``get_import_status`` tools.

    python scripts/native_smoke.py --project "C:\\path\\to\\InTouch\\App" --allow-elevation
"""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from mcp import Client, StdioServerParameters


def parse_args(root: Path) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--project', default=None,
                        help='Allowlisted InTouch source project for the modern working-copy window flow')
    parser.add_argument('--workspace', default=str(root / 'artifacts'))
    parser.add_argument('--allow-elevation', action='store_true')
    return parser.parse_args()


async def main():
    root = Path(__file__).resolve().parents[1]
    opts = parse_args(root)
    smoke = json.loads((root / 'work' / 'smoke-result.json').read_text(encoding='utf-8'))
    server_args = ['-m', 'intouch_mcp.server', '--allow-native', '--workspace', opts.workspace]
    if opts.project:
        server_args += ['--project', opts.project]
    params = StdioServerParameters(command=sys.executable, args=server_args)
    output = root / 'work' / 'native-result.json'
    output.parent.mkdir(parents=True, exist_ok=True)

    async with Client(params, raise_exceptions=True, read_timeout_seconds=60) as client:
        async def call(name, args):
            res = await client.call_tool(name, args)
            if res.is_error:
                raise RuntimeError(str(res.content))
            return res.structured_content

        if opts.project:
            copy = await call('create_working_copy', {'source_project': opts.project})
            patch = await call('prepare_window_changes', {
                'copy_id': copy['copy_id'],
                'changes': [{'action': 'create', 'screen_id': smoke['screen']['screen_id']}]})
            status = await call('apply_window_changes', {
                'copy_id': copy['copy_id'], 'patch_id': patch['patch_id'],
                'allow_elevation': opts.allow_elevation})
            print(json.dumps(status, indent=2), flush=True)
            if status['status'] not in ('running', 'verifying', 'verified'):
                raise RuntimeError(f'Window change did not start or verify: {status}')
            if status['status'] in ('running', 'verifying'):
                for _ in range(90):
                    await asyncio.sleep(2)
                    status = await call('get_engineering_status', {'task_id': status['task_id']})
                    if status['status'] not in ('running', 'verifying'):
                        break
            output.write_text(json.dumps(status, indent=2), encoding='utf-8')
            print(json.dumps(status, indent=2), flush=True)
            if status['status'] != 'verified':
                raise RuntimeError('Window change incomplete; inspect WindowMaker and the log. No process was killed.')
            return

        print('DEPRECATION WARNING: running without --project uses deprecated prepare_import/execute_import/'
              'get_import_status. Pass --project to use create_working_copy + prepare_window_changes.',
              file=sys.stderr, flush=True)
        job = await call('prepare_import', {'screen_id': smoke['screen']['screen_id']})
        status = await call('execute_import', {'job_id': job['job_id'], 'allow_elevation': opts.allow_elevation})
        print(json.dumps(status, indent=2), flush=True)
        if status['status'] != 'running':
            raise RuntimeError(f'Native import did not start: {status}')
        for _ in range(90):
            await asyncio.sleep(2)
            status = await call('get_import_status', {'job_id': job['job_id']})
            if status['status'] != 'running':
                break
        output.write_text(json.dumps(status, indent=2), encoding='utf-8')
        print(json.dumps(status, indent=2), flush=True)
        if status['status'] != 'imported':
            raise RuntimeError('Native import incomplete; inspect WindowMaker and the import log. No process was killed.')


if __name__ == '__main__':
    asyncio.run(main())
