"""Fixed Chinese ONNX embeddings; CPU only, no silent lexical fallback."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import threading

import numpy as np

MODEL = "BAAI/bge-small-zh-v1.5"
DIMENSION = 512
INDEX_VERSION = "b19-bge512-chunk360-overlap60-v1"
MODEL_REPOSITORY = "Qdrant/bge-small-zh-v1.5"
MODEL_REVISION = "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59"
_lock = threading.Lock()


def directory(cache):
    return Path(cache) / "models--Qdrant--bge-small-zh-v1.5" / "snapshots" / MODEL_REVISION


def asset_signature(cache):
    assets = {}
    for name in ("model_optimized.onnx", "tokenizer.json", "tokenizer_config.json", "config.json", "special_tokens_map.json"):
        path = directory(cache) / name
        if not path.is_file():
            raise ValueError("KNOWLEDGE_MODEL_NOT_INSTALLED")
        with path.open("rb") as stream:
            assets[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return INDEX_VERSION + ":" + hashlib.sha256(json.dumps(assets, sort_keys=True).encode()).hexdigest()


@lru_cache(maxsize=2)
def load(cache, download=False):
    from fastembed import TextEmbedding

    directory = Path(cache) / "models--Qdrant--bge-small-zh-v1.5" / "snapshots" / MODEL_REVISION
    if not (directory / "model_optimized.onnx").is_file() and download:
        from huggingface_hub import snapshot_download

        snapshot_download(
            MODEL_REPOSITORY,
            revision=MODEL_REVISION,
            cache_dir=cache,
            allow_patterns=[
                "model_optimized.onnx",
                "tokenizer.json",
                "tokenizer_config.json",
                "config.json",
                "special_tokens_map.json",
            ],
        )
    if not (directory / "model_optimized.onnx").is_file():
        raise ValueError("KNOWLEDGE_MODEL_NOT_INSTALLED")
    model = TextEmbedding(
        model_name=MODEL,
        cache_dir=cache,
        threads=2,
        providers=["CPUExecutionProvider"],
        specific_model_path=str(directory),
        local_files_only=True,
    )
    assets = {}
    for name in (
        "model_optimized.onnx",
        "tokenizer.json",
        "tokenizer_config.json",
        "config.json",
        "special_tokens_map.json",
    ):
        path = directory / name
        if path.is_file():
            with path.open("rb") as stream:
                assets[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    if "model_optimized.onnx" not in assets or "tokenizer.json" not in assets:
        raise ValueError("KNOWLEDGE_MODEL_ASSETS_INVALID")
    signature = (
        INDEX_VERSION
        + ":"
        + hashlib.sha256(json.dumps(assets, sort_keys=True).encode()).hexdigest()
    )
    return model, signature


def embed(texts, *, query=False, cache=None):
    if cache is None:
        from app.config import get_settings
        settings = get_settings()
        cache, download = settings.knowledge_model_cache, settings.knowledge_model_download
    else:
        download = False
    with _lock:
        model, signature = load(str(Path(cache).absolute()), download)
        prepared = [
            ("为这个句子生成表示以用于检索相关文章：" + text) if query else text for text in texts
        ]
        vectors = np.asarray(list(model.embed(prepared)), dtype=np.float32)
    if vectors.shape != (len(texts), DIMENSION) or not np.isfinite(vectors).all():
        raise ValueError("KNOWLEDGE_EMBEDDING_INVALID")
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if np.any(norms < 1e-8):
        raise ValueError("KNOWLEDGE_EMBEDDING_INVALID")
    return (vectors / norms).tolist(), signature


def main():
    import argparse
    from app.config import get_settings

    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    settings = get_settings()
    try:
        load(str(Path(settings.knowledge_model_cache).absolute()), args.download)
        vectors, signature = embed(["折扣超过百分之二十需主管审批"])
        print(
            json.dumps(
                {
                    "status": "ok",
                    "model": MODEL,
                    "dimension": len(vectors[0]),
                    "signature": signature,
                }
            )
        )
    except Exception:
        print(json.dumps({"status": "rejected", "code": "KNOWLEDGE_MODEL_UNAVAILABLE"}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
