"""Bounded local cross-encoder inference shared by the hybrid retrieval entry points."""
import atexit
import json
import math
from pathlib import Path
import select
import subprocess
import threading
import time

from app.config import get_settings

CANDIDATES = 10
_lock = threading.Lock()
_process = None
_config = None
_retry_after = 0.0


def _stop():
    global _process
    if _process is not None:
        _process.kill()
        _process.wait()
        _process.stdin.close()
        _process.stdout.close()
        _process = None


atexit.register(_stop)


def _receive(timeout):
    if not select.select([_process.stdout], [], [], timeout)[0]:
        raise TimeoutError("reranker response timed out")
    return json.loads(_process.stdout.readline())


def _score(query, texts, config):
    global _process, _config, _retry_after
    if not _lock.acquire(timeout=30):
        raise TimeoutError("reranker busy")
    try:
        if _config != config:
            _stop()
            _config, _retry_after = config, 0.0
        if time.monotonic() < _retry_after:
            raise RuntimeError("reranker restarting")
        try:
            if _process is None or _process.poll() is not None:
                _stop()
                python, directory, device = config
                worker = Path(__file__).resolve().parents[1] / "scripts/offline_reranker_worker.py"
                _process = subprocess.Popen([python, str(worker), "--model", directory, "--device", device],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8")
                if not _receive(60).get("ready"):
                    raise RuntimeError("reranker startup failed")
            _process.stdin.write(json.dumps({"query": query, "texts": texts}) + "\n")
            _process.stdin.flush()
            response = _receive(30)
            scores = response.get("scores", [])
            if not response.get("ok") or len(scores) != len(texts) or not all(math.isfinite(s) for s in scores):
                raise ValueError("invalid reranker response")
            return scores
        except (OSError, ValueError, RuntimeError):
            _stop()
            _retry_after = time.monotonic() + 30
            raise
    finally:
        _lock.release()


def rerank(query, ranked, texts):
    settings = get_settings()
    if not settings.knowledge_reranker_dir:
        return ranked, {"status": "disabled"}
    pool = ranked[:CANDIDATES]
    if len(pool) < 2:
        return ranked, {"status": "insufficient_candidates", "candidates": len(pool)}
    config = (settings.knowledge_reranker_python, settings.knowledge_reranker_dir,
              settings.knowledge_reranker_device)
    metadata = {"model_snapshot": Path(config[1]).name, "candidates": len(pool)}
    try:
        scores = _score(query, [texts[r["index"]] for r in pool], config)
    except (ValueError, OSError, RuntimeError):
        return ranked, {**metadata, "status": "unavailable"}
    ordered = sorted(({**row, "rerank_score": score} for row, score in zip(pool, scores, strict=True)),
                     key=lambda row: -row["rerank_score"])
    return ordered + ranked[len(pool):], {**metadata, "status": "applied"}
