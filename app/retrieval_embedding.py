"""Bounded local-only BGE protocol. No DB, application settings or model gateway."""
import json
from pathlib import Path
import sys

QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


def tokenizer(cache):
    from tokenizers import Tokenizer
    from app.knowledge_embeddings import directory
    result = Tokenizer.from_file(str(directory(cache) / "tokenizer.json"))
    result.no_truncation()
    result.no_padding()
    return result


def segments(text, encoder):
    result, start = [], 0
    while start < len(text):
        end = min(start + 320, len(text))
        while len(encoder.encode(text[start:end]).ids) > 480:
            end = start + (end - start) // 2
            if end <= start:
                raise ValueError("RETRIEVAL_TOKEN_LIMIT")
        result.append(text[start:end])
        if end == len(text):
            break
        start = max(start + 1, end - 32)
    return result


def main():
    import ctypes
    import os
    import resource
    import signal
    if sys.platform == "linux":
        parent = os.getppid()
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)
        if parent != os.getppid():
            raise SystemExit(1)
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from app.knowledge_embeddings import embed, asset_signature
        cache = sys.argv[1]
        body = json.loads(sys.stdin.buffer.read(128 * 1024 + 1))
        texts = body["texts"]
        if not isinstance(texts, list) or not 1 <= len(texts) <= 16 or not all(isinstance(t, str) and 0 < len(t) <= 4000 for t in texts):
            raise ValueError("RETRIEVAL_EMBEDDING_INPUT_INVALID")
        encoder = tokenizer(cache)
        if any(len(encoder.encode((QUERY_PREFIX if body["query"] else "") + t).ids) > 480 for t in texts):
            raise ValueError("RETRIEVAL_QUERY_TOKEN_LIMIT")
        if asset_signature(cache) != body["signature"]:
            raise ValueError("RETRIEVAL_MODEL_CHANGED")
        vectors, signature = embed(texts, query=body["query"], cache=cache)
        if signature != body["signature"]:
            raise ValueError("RETRIEVAL_MODEL_CHANGED")
        print(json.dumps({"ok": True, "vectors": vectors, "signature": signature}))
    except Exception as exc:
        code = str(exc)
        allowed = {"KNOWLEDGE_MODEL_NOT_INSTALLED", "RETRIEVAL_QUERY_TOKEN_LIMIT", "RETRIEVAL_MODEL_CHANGED", "RETRIEVAL_EMBEDDING_INPUT_INVALID"}
        print(json.dumps({"ok": False, "code": code if code in allowed else "RETRIEVAL_EMBEDDING_UNAVAILABLE"}))


if __name__ == "__main__":
    main()
