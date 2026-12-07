"""Bounded data-only analysis checkpoints and legacy message-pack reader.

No object constructors, imports, pickle, or graph execution during decoding.
"""
from base64 import b64decode
from copy import deepcopy
import json
import ormsgpack
from app.fault_analysis import fingerprint

FORMAT = 'testpilot-analysis-state-v1'


def seal(state, version, rid, waiting):
    value = dict(format=FORMAT, version=version, result_id=rid, state=state, waiting=waiting)
    if len(json.dumps(value)) > 131072:
        raise ValueError('analysis checkpoint limit')
    return [{**value, 'sha256': fingerprint(value)}]


def _extension(code, data):
    value = ormsgpack.unpackb(data, ext_hook=_extension)
    if code == 0 and isinstance(value, list) and len(value) == 3 and value[:2] == ['collections', 'deque']:
        return value[2]
    if code == 2 and isinstance(value, list) and len(value) == 3 and value[:2] == ['langgraph.types', 'Interrupt']:
        if not isinstance(value[2], dict) or set(value[2]) != {'value', 'id'}:
            raise ValueError('invalid interrupt')
        return {'legacy_interrupt': value[2]}
    raise ValueError('checkpoint extension rejected')


def restore(journal, version, rid):
    if not isinstance(journal, list) or not journal or len(journal) > 96:
        raise ValueError('invalid checkpoint')
    if isinstance(journal[0], dict):
        if len(journal) != 1:
            raise ValueError('invalid state journal')
        value = deepcopy(journal[0])
        checksum = value.pop('sha256')
        if set(value) != {'format','version','result_id','state','waiting'} or value['format'] != FORMAT or checksum != fingerprint(value):
            raise ValueError('checkpoint changed')
        if value['version'] != version or value['result_id'] != rid:
            raise ValueError('checkpoint scope changed')
        state, waiting = value['state'], value['waiting']
    else:
        state = None
        checkpoint_id = None
        waiting = False
        expected = f'fault-analysis-v1:{rid}' if version == 1 else f'c08:{rid}'
        for entry in journal:
            if not isinstance(entry, list) or len(entry) != 3:
                raise ValueError('invalid legacy entry')
            method, codec, text = entry
            if codec != 'msgpack' or method not in {'put','writes'} or len(text) > 175000:
                raise ValueError('invalid legacy codec')
            data = b64decode(text, validate=True)
            if len(data) > 131072:
                raise ValueError('legacy checkpoint limit')
            args = ormsgpack.unpackb(data, ext_hook=_extension)
            if not isinstance(args, list) or len(args) != 4:
                raise ValueError('invalid saver arguments')
            config = args[0]['configurable']
            if config['thread_id'] != expected or config.get('checkpoint_ns','') != '':
                raise ValueError('legacy scope changed')
            if method == 'put':
                state = {k:v for k,v in args[1]['channel_values'].items() if not k.startswith(('branch:', '__'))}
                checkpoint_id = args[1]['id']
                waiting = False
            elif config.get('checkpoint_id') == checkpoint_id:
                for name, value in args[1]:
                    if name == '__interrupt__':
                        if not value or not all('legacy_interrupt' in item for item in value):
                            raise ValueError('invalid pending interrupt')
                        waiting = True
        if state is None:
            raise ValueError('missing legacy state')
    if not isinstance(state, dict) or fingerprint(state['facts']) != state['snapshot_hash']:
        raise ValueError('evidence snapshot changed')
    if state['facts']['result_id'] != rid:
        raise ValueError('result scope changed')
    return state, waiting


def archive_legacy(project_id, result_id, version, revision, checkpoint, view):
    """Preserve the exact old journal/view before a successful-format transition.

    Atomic create-only read-only file; a retry may reuse identical bytes, never
    replace conflicting history. No public response or SQL schema is changed.
    """
    if not checkpoint or isinstance(checkpoint[0], dict):
        return None
    import os
    from pathlib import Path
    import tempfile
    from app.config import get_settings
    from app.pi_jev_checkpoint import safe_path
    payload = dict(schema='testpilot-legacy-analysis-copy-v1', project_id=project_id,
        result_id=result_id, version=version, revision=revision, checkpoint=checkpoint, view=view)
    content = json.dumps(dict(record=payload, sha256=fingerprint(payload)), ensure_ascii=False,
        sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    if len(content) > 16 * 1024**2:
        raise ValueError('legacy copy limit')
    folder = safe_path(Path(get_settings().artifact_dir) / 'pi-analysis-legacy' / str(project_id) / str(result_id))
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = safe_path(folder / f'v{version}-r{revision}.json')
    descriptor, temporary = tempfile.mkstemp(prefix='.copy-', dir=folder)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o400)
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            if target.read_bytes() != content:
                raise ValueError('legacy copy conflicts with existing evidence') from None
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(temporary)
    return str(target)
