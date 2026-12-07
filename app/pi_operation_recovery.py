"""Read-only Pi context verification; website replay remains a business decision."""
import hashlib
import json

from sqlalchemy import select

from app import product_assets as a
from app.models import WorkflowEvent
from app.pi_jev_checkpoint import load_checkpoint, safe_path


def inspect_run(folder, *, stage_id, attempt, identity_sha256):
    folder = safe_path(folder)
    status = json.loads((folder / 'process.json').read_text())
    a.require(status.get('cleanup_confirmed') is True, 'PI_RECOVERY_PROCESS_NOT_STOPPED')
    checkpoint = safe_path(status['checkpoint'])
    a.require(checkpoint.parent == folder / 'checkpoints', 'PI_RECOVERY_REFERENCE_OUTSIDE_RUN')
    record = load_checkpoint(checkpoint, require_resumable=False)
    a.require(record['purpose'] == 'operation' and record['scope']['stage_id'] == stage_id
              and record['scope']['attempt'] == attempt, 'PI_RECOVERY_SCOPE_CHANGED')
    metadata = json.loads((folder / 'binding.json').read_text())
    a.require(metadata['identity_sha256'] == identity_sha256 and metadata['run_id'] == record['run_id'],
              'PI_RECOVERY_RUNTIME_CHANGED')
    for message in record['messages']:
        if message['role'] != 'toolResult':
            continue
        for block in message['content']:
            value = json.loads(block['text'])
            ref = value['full_result_ref']
            a.require(ref['run_id'] == record['run_id'], 'PI_RECOVERY_OBSERVATION_RUN_CHANGED')
            path = safe_path(folder / ref['path'])
            a.require(path.parent == folder / 'observations' and path.stat().st_size <= 2 * 1024**2,
                      'PI_RECOVERY_OBSERVATION_PATH_INVALID')
            a.require(hashlib.sha256(path.read_bytes()).hexdigest() == ref['sha256'],
                      'PI_RECOVERY_OBSERVATION_CHANGED')
    return record


async def prior_context(session, task, identity_sha256=None):
    events = list(await session.scalars(select(WorkflowEvent).where(
        WorkflowEvent.stage_id == task.id, WorkflowEvent.event == 'pi_run_registered').order_by(WorkflowEvent.created_at, WorkflowEvent.id)))
    result = None
    for event in events:
        data = event.data
        if data['attempt'] >= task.attempt and identity_sha256 is not None:
            raise a.DeliveryError('PI_ATTEMPT_ALREADY_STARTED')
        expected = identity_sha256 or data['identity_sha256']
        a.require(expected == data['identity_sha256'], 'PI_RECOVERY_RUNTIME_CHANGED')
        try:
            result = inspect_run(data['folder'], stage_id=task.id, attempt=data['attempt'], identity_sha256=expected)
        except (OSError, ValueError, KeyError, TypeError):
            raise a.DeliveryError('PI_RECOVERY_CONTEXT_INVALID') from None
    return result
