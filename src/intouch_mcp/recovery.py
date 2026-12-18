"""Local operator checks. No process launch, SQL connection or automatic release."""
from __future__ import annotations

from pathlib import Path

from . import native, workspace
from .common import is_link, read_json, tree_digest, write_json
from .engineering import Engineering


def check_alarm_cycle(proof: dict, incident_id: str) -> None:
    """Validate an operator-supplied memory alarm trace, not just changing inputs."""
    if not isinstance(proof, dict) or proof.get('incident_id') != incident_id:
        raise ValueError('Alarm evidence must identify the current incident')
    # Each row is [condition active, Alarm, Ack, UnAck]. The last three are
    # independent observations, never calculated from the condition.
    rows = proof.get('samples')
    if (not isinstance(rows, list) or len(rows) != 4
            or any(not isinstance(row, list) or len(row) != 4
                   or any(type(bit) is not int or bit not in (0, 1) for bit in row) for row in rows)
            or rows != [[0, 0, 1, 0], [1, 1, 0, 1], [1, 1, 1, 0], [0, 0, 1, 0]]):
        raise ValueError('Expected normal, pending, acknowledged and returned alarm samples')
    history = proof.get('history')
    if (not isinstance(history, list) or len(history) != 3
            or any(not isinstance(event, dict) or not isinstance(event.get('alarm_id'), str)
                   or not event['alarm_id'].strip() for event in history)
            or len({event['alarm_id'] for event in history}) != 1
            or [event.get('event') for event in history] != ['ALM', 'ACK', 'RTN']):
        raise ValueError('Expected ALM, ACK and RTN in order for the same occurrence in native history')


def recover(ws: workspace.Workspace, incident_id: str, *, confirmed: bool,
            alarm_proof: Path | None = None) -> dict:
    ws.require_native()
    if confirmed is not True:
        raise ValueError('Review the incident and confirm the isolated lab checks with --confirm-lab-checks')

    def validate(incident: dict) -> None:
        if incident['alarm_check_required']:
            if (not alarm_proof or is_link(alarm_proof) or not alarm_proof.is_file()
                    or alarm_proof.stat().st_size > 8192):
                raise ValueError('Provide a small local --alarm-proof JSON file from a fresh disposable run')
            check_alarm_cycle(read_json(alarm_proof), incident_id)
        if incident['backup_sha256']:
            eng = Engineering(ws)
            folder = ws.folder('tasks', incident['task_id'])
            task = eng._read_task(folder)
            profile = task.get('app_directory') or {}
            if (task['status'] not in ('rolled_back', 'restored') or task.get('binding_version') != 1
                    or not profile.get('restored') or profile.get('lease') != incident['lease']
                    or task.get('backup_sha256') != incident['backup_sha256']):
                raise ValueError('Complete the owning task and restore its verified backup first')
            app = eng.copy(task['copy_id'])
            if ((app / 'appedit.lok').exists()
                    or tree_digest(ws.checked_path(folder / 'backup')) != incident['backup_sha256']
                    or tree_digest(app) != incident['backup_sha256']):
                raise ValueError('Cannot confirm the restored application and backup fingerprints')
        if workspace.running_intouch(include_logger=True):
            raise ValueError('Close InTouch clients and the lab alarm logger before recovery')
        if incident['backup_sha256']:
            write_json(folder / 'task.json', {**task, 'backup_reviewed': True})

    with ws.exclusive():
        return native.clear_incident(incident_id, validate)


def report_viewer_failure(value: str) -> dict:
    if value == 'frozen':
        return native.record_failure('view.exe', None, reason='frozen_alarms')
    code = int(value, 0)
    if not -(2**31) <= code <= 0xFFFFFFFF or not code:
        raise ValueError('Expected a nonzero signed or unsigned 32-bit viewer exit code')
    return native.record_failure('view.exe', code)
