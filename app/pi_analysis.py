"""Read-only single-call Pi analysis profile; original API owns authorization/CAS."""
from contextvars import ContextVar
from pathlib import Path
import time
import uuid

from app.config import get_settings
from app.pi_jev_protocol import Counters, digest, validate_frame
from app.pi_jev_runtime import run_pi

request_scope = ContextVar('pi_analysis_scope', default=None)


async def review(role, evidence, config, deadline, output_limit, token_limit, *, transport):
    scope = request_scope.get()
    if scope is None:
        raise ValueError('ANALYSIS_REQUEST_SCOPE_REQUIRED')
    scope = dict(scope)
    run_id = uuid.uuid4().hex
    scope['request_id'] = run_id
    from app.pi_runtime_identity import identity
    import hashlib
    scope['runtime_sha256'] = digest({'pi': identity('pi_only'), 'analysis': {
        name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
        for name in ('pi_analysis.py', 'evidence_analysis.py', 'analysis_checkpoint.py')}})
    from app.pi_jev_model import _config_identity
    model = _config_identity(config)
    start = validate_frame({'version': 3, 'run_id': run_id, 'seq': 1, 'scope': scope,
        'kind': 'start', 'payload': {'purpose': 'analysis', 'decision_mode': 'pi_only', 'jev': None,
            'model': model, 'tools': [], 'approved_action_ids': [],
            'prompt': 'Read-only evidence diagnosis. The host supplies the frozen role and evidence; no tools or writes.',
            'limits': {'max_calls': 1, 'max_tokens': token_limit, 'max_steps': 1, 'max_iterations': 1,
                'max_output_tokens': output_limit, 'max_jev_calls': 0,
                'deadline_ms': int((time.time() + max(0, deadline - time.monotonic())) * 1000)},
            'counters': {key: 0 for key in Counters.model_fields},
            'observation_sha256': digest(evidence), 'previous_candidate_sha256': None}})
    output = []
    async def authorized(value):
        # Original API rechecks evidence and revision in the committing SQL CAS.
        # Within this request, cancellation/deadline fence every callback.
        return value == scope and time.monotonic() < deadline

    async def model_handler(request):
        if output or request['request']['tools']:
            raise ValueError('ANALYSIS_EXTRA_CALL_REJECTED')
        raw, tokens = await transport(role, evidence, config, deadline, output_limit, token_limit)
        if len(raw) > 6000:
            raise ValueError('ANALYSIS_OUTPUT_LIMIT')
        output.append((raw, tokens))
        return {'request_id': request['request_id'], 'model': model,
            'content': [{'type': 'text', 'text': raw}], 'stop_reason': 'stop',
            'usage': {'input_tokens': tokens['input'] if tokens else None,
                'output_tokens': tokens['output'] if tokens else None,
                'total_tokens': tokens['input'] + tokens['output'] if tokens else None}}

    async def no_tools(request):
        raise ValueError('ANALYSIS_TOOL_REJECTED')

    outcome = await run_pi(start, model_handler=model_handler, tool_handler=no_tools, authorize=authorized,
        audit_dir=Path(get_settings().artifact_dir) / 'pi-analysis' / str(scope['result_id']) / run_id)
    if outcome.decision['status'] != 'completed' or len(output) != 1:
        raise ValueError('ANALYSIS_PI_FAILED')
    return output[0]
