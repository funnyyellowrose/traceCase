"""Local sequence-classification inference only; no browser, gateway or generation API."""
import argparse
import json
import os
import sys
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    import torch
    import transformers
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    torch.manual_seed(0)
    gpu = args.device == "cuda"
    if gpu and not torch.cuda.is_available():
        raise RuntimeError("CUDA_UNAVAILABLE")
    batch = 16 if gpu else 4
    dtype = torch.float16 if gpu else torch.float32
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True, trust_remote_code=False)
    model = AutoModelForSequenceClassification.from_pretrained(args.model, local_files_only=True,
        trust_remote_code=False, torch_dtype=dtype, attn_implementation="sdpa").to(args.device).eval()
    def emit(value):
        print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)
    emit({"ready": True, "torch": torch.__version__, "transformers": transformers.__version__,
        "device": args.device, "precision": str(dtype), "batch": batch, "threads": torch.get_num_threads(),
        "gpu_name": torch.cuda.get_device_name() if gpu else None, "cuda": torch.version.cuda if gpu else None})
    for line in sys.stdin:
        try:
            body = json.loads(line)
            if body.get("command") == "stop":
                break
            started = time.perf_counter()
            texts = body["texts"]
            query = body["query"]
            lengths = [len(tokenizer(query, text, truncation=False)["input_ids"]) for text in texts]
            scores, truncations = [], []
            if gpu:
                torch.cuda.reset_peak_memory_stats()
            with torch.inference_mode():
                for offset in range(0, len(texts), batch):
                    encoded = tokenizer([query] * len(texts[offset:offset + batch]), texts[offset:offset + batch],
                        padding=True, truncation="only_second" if len(tokenizer(query)["input_ids"]) < 500
                        else "longest_first", max_length=512, return_tensors="pt")
                    used = encoded["attention_mask"].sum(dim=1).tolist()
                    truncations.extend({"original_tokens": length, "input_tokens": count,
                        "truncated": length > count, "removed_tokens": length - count}
                        for length, count in zip(lengths[offset:offset + batch], used, strict=True))
                    encoded = {k: v.to(args.device) for k, v in encoded.items()}
                    logits = model(**encoded).logits.reshape(-1).float()
                    if not torch.isfinite(logits).all():
                        raise RuntimeError("NONFINITE_RERANK_SCORE")
                    scores.extend(logits.cpu().tolist())
            if gpu:
                torch.cuda.synchronize()
            emit({"ok": True, "scores": scores, "tokens": truncations, "seconds": time.perf_counter() - started,
                "peak_gpu_allocated_bytes": torch.cuda.max_memory_allocated() if gpu else None,
                "peak_gpu_reserved_bytes": torch.cuda.max_memory_reserved() if gpu else None})
        except Exception as exc:
            emit({"ok": False, "error_type": type(exc).__name__, "error": str(exc)[:500]})


if __name__ == "__main__":
    main()
