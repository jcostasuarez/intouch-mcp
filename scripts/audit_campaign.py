"""Run resumable, isolated synthetic report tests. No project path or native executable is accepted."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from windowsmaker_mcp.common import exclusive_file, is_link, read_json, write_json  # noqa: E402

TEST = 'tests/test_report_campaign.py'
BATCH = 36
OUT = ROOT / 'work' / 'auditoria-mcp' / 'campana'


def now():
    return datetime.now(timezone.utc).isoformat()


def revision():
    files = [ROOT / TEST, ROOT / 'tests/conftest.py', *sorted((ROOT / 'src/windowsmaker_mcp').glob('*.py'))]
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.name.encode() + hashlib.sha256(item.read_bytes()).digest())
    return digest.hexdigest()


def run_batch(start, count, log, xml):
    env = {**os.environ, 'WM_AUDIT_FIRST': str(start), 'WM_AUDIT_SIZE': str(count),
           'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTEST_ADDOPTS': ''}
    command = [sys.executable, '-B', '-m', 'pytest', '-p', 'no:cacheprovider', '-x', '-q',
               '--tb=short', '--junitxml', str(xml), TEST]
    # The previous attempt can only be resumed after the child has finished.
    with log.open('xb') as output:
        result = subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT, timeout=900,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError(f'Failed tests in {log.name} (exit {result.returncode})')
    cases = list(ET.parse(xml).iter('testcase'))
    expected = {f'test_offline_roundtrip[{seed}]' for seed in range(start, start + count)}
    if len(cases) != count or {c.get('name') for c in cases} != expected or any(
            c.find(name) is not None for c in cases for name in ('error', 'failure', 'skipped')):
        raise RuntimeError(f'Incomplete test results in {xml.name}')


def run(total, hours):
    for path in (ROOT / 'work', OUT.parent, OUT):
        if is_link(path):
            raise ValueError('Unsafe campaign directory')
        path.mkdir(exist_ok=True)
    checkpoint = OUT / 'estado.json'
    if is_link(checkpoint):
        raise ValueError('Unsafe checkpoint')
    with exclusive_file(OUT / 'campana.lock', 'Offline campaign'):
        state = read_json(checkpoint) if checkpoint.exists() else {
            'started': now(), 'next_seed': 0, 'passed': 0, 'batches': 0, 'versions': [], 'active_seconds': 0,
        }
        if not 0 <= state['next_seed'] == state['passed'] <= total:
            raise ValueError('Incompatible checkpoint. Supply the original or a higher case count.')
        state.update(total=total, pid=os.getpid(), status='running', hours_limit=hours)
        state.pop('error', None)
        stamp = time.monotonic()

        def save():
            nonlocal stamp
            current = time.monotonic()
            state['active_seconds'] += current - stamp
            stamp = current
            state['updated'] = now()
            write_json(checkpoint, state)

        try:
            while state['next_seed'] < total:
                if (OUT / 'PAUSA').exists() or state['active_seconds'] >= hours * 3600:
                    state['status'] = 'paused'
                    break
                if shutil.disk_usage(OUT).free < 2 * 1024 ** 3:
                    raise RuntimeError('Less than 2 GiB available. Pausing before the next batch.')
                start = state['next_seed']
                count = min(BATCH, total - start)
                digest = revision()
                if not state['versions'] or state['versions'][-1]['sha256'] != digest:
                    state['versions'].append({'first': start, 'sha256': digest})
                stem = f'{start:07d}-{time.time_ns()}'
                log = OUT / (stem + '.log')
                xml = OUT / (stem + '.xml')
                state.update(last_log=log.name, batch_size=count)
                save()
                run_batch(start, count, log, xml)
                if revision() != digest:
                    state['status'] = 'paused_source_changed'
                    break
                state.update(next_seed=start + count, passed=start + count, batches=state['batches'] + 1)
                save()
            else:
                state['status'] = 'complete'
        except BaseException as exc:
            state.update(status='failed', error=str(exc)[:500])
            raise
        finally:
            save()
        print(state['status'], state['passed'], '/', total, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=int, default=14400)
    parser.add_argument('--hours', type=float, default=6)
    args = parser.parse_args()
    if not 1 <= args.cases <= 100000 or not 0 < args.hours <= 24:
        parser.error('Expected 1 to 100000 cases and a duration up to 24 hours')
    run(args.cases, args.hours)
