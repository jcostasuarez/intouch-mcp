"""Shared command line for the smoke scripts: the InTouch project is never hard-coded."""
import argparse
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def project_args(description: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('--project', default=os.environ.get('WINDOWMAKER_PROJECT'),
                        help='Allowlisted InTouch source project (default: $WINDOWMAKER_PROJECT)')
    parser.add_argument('--workspace', default=str(ROOT / 'artifacts'))
    parser.add_argument('--allow-elevation', action='store_true')
    args = parser.parse_args()
    if not args.project:
        parser.error('pass --project or set WINDOWMAKER_PROJECT')
    if not (Path(args.project) / 'INTOUCH.INI').is_file():
        parser.error(f'not an InTouch project: {args.project}')
    return args
