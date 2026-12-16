"""Exercise the actual stdio MCP handshake and tools; never starts WindowMaker.

    python scripts/smoke_mcp.py --project "C:\\path\\to\\InTouch\\App"
"""
import asyncio
import json
import sys

from mcp import Client, StdioServerParameters

from _args import ROOT, project_args

EXPECTED_TOOLS = {
    'get_capabilities', 'inspect_project', 'create_screen', 'create_pile_dashboard', 'get_screen',
    'update_objects', 'repeat_object_grid', 'update_window_scripts', 'prepare_import', 'execute_import',
    'get_import_status', 'create_working_copy', 'list_working_copies', 'compare_working_copy',
    'discard_working_copy', 'restore_backup', 'export_tag_dictionary', 'get_engineering_status',
    'read_tag_dictionary', 'prepare_tag_changes', 'test_tag_changes', 'apply_tag_changes',
    'read_configuration', 'update_configuration', 'read_scripts', 'preflight_window_report', 'export_window_report',
    'read_window_report', 'prepare_window_changes', 'apply_window_changes', 'prepare_script_changes',
    'apply_script_changes', 'prepare_object_changes', 'apply_object_changes', 'read_window_resolutions',
    'prepare_resolution_changes', 'apply_resolution_changes'}


async def main():
    args = project_args(__doc__.splitlines()[0])
    params = StdioServerParameters(command=sys.executable, args=[
        '-m', 'windowsmaker_mcp.server', '--offline-only', '--workspace', args.workspace, '--project', args.project])
    async with Client(params, raise_exceptions=False, read_timeout_seconds=30) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        missing = EXPECTED_TOOLS - names
        assert not missing, f'Missing tools: {sorted(missing)}'
        first = await client.call_tool('get_capabilities')
        assert not first.is_error, first.content
        capabilities = first.structured_content
        inspection = (await client.call_tool('inspect_project', {'project_path': args.project})).structured_content
        assert inspection['windows'], 'The project lists no saved windows'
        screen = (await client.call_tool('create_pile_dashboard')).structured_content
        spec = (await client.call_tool('get_screen', {'screen_id': screen['screen_id']})).structured_content
        assert len(spec['objects']) == 204
        copies = (await client.call_tool('list_working_copies')).structured_content
        # Validate error delivery over MCP too.
        bad = await client.call_tool('get_screen', {'screen_id': '../invalid'})
        assert bad.is_error
        result = {'tools': sorted(names), 'extra_tools': sorted(names - EXPECTED_TOOLS),
                  'version': capabilities['version'], 'sdk': capabilities['sdk'],
                  'project_windows': len(inspection['windows']), 'screen': screen,
                  'working_copies': len(copies['copies']), 'native_import_executed': False}
        output = ROOT / 'work' / 'smoke-result.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2), encoding='utf-8')
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
