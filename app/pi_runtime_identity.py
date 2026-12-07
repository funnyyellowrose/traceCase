"""Host-only runtime selection and build identity; never a per-request fallback."""
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

from app.config import get_settings
from app.product_assets import require

ROOT = Path(__file__).resolve().parents[1]


def configuration():
    from app.pi_jev_jev import JevConfig
    settings = get_settings()
    require(settings.delivery_agent_runtime == 'pi', 'LEGACY_AGENT_RUNTIME_RETIRED')
    mode = settings.delivery_decision_mode
    require(mode in {'pi_only', 'pi_jev'}, 'PI_DECISION_MODE_INVALID')
    if mode == 'pi_only':
        return mode, None
    require(bool(settings.delivery_jev_api_key), 'PI_JEV_CONFIGURATION_REQUIRED')
    return mode, JevConfig(api_key=settings.delivery_jev_api_key, model=settings.delivery_jev_model)


@lru_cache(maxsize=8)
def _node(path, size, mtime, ctime):
    result = subprocess.run([path, '--version'], capture_output=True, text=True, timeout=5, check=True)
    return {'version': result.stdout.strip(), 'binary_sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest()}


def identity(mode=None, jev=None):
    if mode is None:
        mode, jev = configuration()
    require(mode in {'pi_only', 'pi_jev'}, 'PI_DECISION_MODE_INVALID')
    require((mode == 'pi_only' and jev is None) or (mode == 'pi_jev' and jev is not None),
            'PI_JEV_CONFIGURATION_REQUIRED')
    runtime = Path(os.environ.get('TRACECASE_PI_RUNTIME_DIR', ROOT / 'agent-runtime')).resolve()
    node = shutil.which('node')
    require(node is not None, 'PI_NODE_MISSING')
    node = Path(node).resolve()
    stat = node.stat()
    actual = _node(str(node), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    require(actual['version'] == 'v22.23.4', 'PI_NODE_VERSION_CHANGED')
    files = {'app/' + name: ROOT / 'app' / name for name in (
        'pi_jev_operation.py', 'pi_jev_tools.py', 'pi_jev_model.py', 'pi_jev_jev.py',
        'pi_jev_protocol.py', 'pi_jev_runtime.py', 'pi_jev_checkpoint.py', 'pi_runtime_identity.py',
        'pi_operation_recovery.py', 'memory.py', 'workflow_context.py', 'report_preferences.py')}
    files['package-lock.json'] = runtime / 'package-lock.json'
    files['protocol/schema.json'] = runtime / 'protocol/schema.json'
    files.update({'dist/' + p.relative_to(runtime / 'dist').as_posix(): p for p in (runtime / 'dist').rglob('*.js')})
    require('dist/src/worker.js' in files, 'PI_WORKER_BUILD_MISSING')
    return {'protocol_version': 3, 'decision_mode': mode, 'node': actual,
        'jev': jev.identity if jev else None,
        'implementation': {name: hashlib.sha256(path.read_bytes()).hexdigest() for name,path in sorted(files.items())}}
