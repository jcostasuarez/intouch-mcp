from pathlib import Path
import runpy
import sys

import pytest

from intouch_mcp import server, uidriver


@pytest.mark.parametrize('args, expected', [
    (['--offline-only', '--workspace', 'Test Workspace'], 'server'),
    (['-m', 'intouch_mcp.uidriver', 'Test Workspace/job.json'], 'Test Workspace/job.json'),
    (['-m', 'another.module', 'job.json'], 'server'),
])
def test_windows_entry_point(monkeypatch, args, expected):
    entry = Path(__file__).resolve().parents[1] / 'scripts' / 'standalone.py'
    monkeypatch.setattr(sys, 'argv', ['intouch-mcp.exe', *args])
    monkeypatch.setattr(server, 'main', lambda: 'server')
    monkeypatch.setattr(uidriver, 'main', lambda job: job)
    assert runpy.run_path(str(entry))['main']() == expected
