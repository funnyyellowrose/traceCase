"""Project/version-scoped retrieval; preparation and completion surround bounded CPU work."""
import asyncio
from types import SimpleNamespace

from sqlalchemy import select

from app import product_assets as a, retrieval_sources as sources, retrieval_index as indexes
from app.db import db_session
from app.models import RetrievalIndex, RetrievalChunk, RetrievalHead, RetrievalQuery


async def prepare(session, pid, version_ids, arguments, *, historical=False):
    selected = await sources.selected(session, pid, version_ids, historical=historical)
    records, identity = [], None
    allowed = [row for row in selected if arguments.authority != "approved" or row[2]["approved"]]
    if arguments.mode != "keyword" and allowed:
        identity = indexes.model_identity()
    for value, _, manifest in allowed:
        if arguments.mode == "keyword":
            for chunk in await sources.chunks(session, value, pid):
                records.append({"id": a.digest({"version": value.id, "source": chunk["ordinal"]})[:32],
                    "source": chunk, "manifest": manifest, "parse_id": value.content.get("parse_id"),
                    "parse_warnings": value.content.get("parse_warnings", []),
                    "embedding_text": chunk["text"] + "\n" + str(chunk["metadata"]), "embedding": None,
                    "index_id": None, "index_manifest_sha256": None})
        else:
            head = await session.get(RetrievalHead, value.id)
            a.require(head is not None, "RETRIEVAL_INDEX_REQUIRED", 409)
            index = await session.get(RetrievalIndex, head.index_id)
            a.require(index is not None and index.state == "ready" and index.project_id == pid and index.version_id == value.id,
                      "RETRIEVAL_INDEX_UNAVAILABLE", 503)
            a.require(index.specification_sha256 == a.digest(index.specification)
                and index.specification["version_sha256"] == value.sha256, "RETRIEVAL_INDEX_CHANGED")
            a.require(index.specification["algorithm"] == indexes.ALGORITHM and index.specification["model"] == identity,
                      "RETRIEVAL_MODEL_CHANGED_REBUILD_REQUIRED")
            chunks = list(await session.scalars(select(RetrievalChunk).where(RetrievalChunk.index_id == index.id).order_by(RetrievalChunk.ordinal)))
            indexes.validate_rows(index, chunks)
            for chunk in chunks:
                records.append({"id": chunk.id, **chunk.payload, "manifest": manifest,
                    "parse_id": value.content.get("parse_id"), "parse_warnings": value.content.get("parse_warnings", []),
                    "embedding": chunk.embedding, "index_id": index.id, "index_manifest_sha256": index.manifest_sha256})
    from app.config import get_settings
    a.require(len(records) <= get_settings().delivery_retrieval_max_chunks, "RETRIEVAL_CHUNK_LIMIT", 413)
    return {"pid": pid, "version_ids": sorted(version_ids), "historical": historical,
        "scope": [row[2] for row in selected], "arguments": arguments.model_dump(), "identity": identity, "records": records}


async def compute(prepared):
    if prepared["identity"] is not None:
        vector = (await indexes.embed_process([prepared["arguments"]["query"]], prepared["identity"], query=True))[0]
        if prepared["arguments"]["mode"] == "hybrid":
            from app.knowledge_reranker import rerank
            ranked = await asyncio.to_thread(rank_records, prepared, vector)
            prepared["ranked"], prepared["reranker"] = await asyncio.to_thread(
                rerank, prepared["arguments"]["query"], ranked,
                [r["embedding_text"] for r in prepared["records"]])
        return vector
    return None


def rank_records(prepared, query_vector):
    from app.knowledge import rank
    body, records = prepared["arguments"], prepared["records"]
    rows = [(SimpleNamespace(id=r["id"], text=r["embedding_text"], embedding=r["embedding"]), None) for r in records]
    scope = ("delivery", prepared["pid"], tuple((r["id"], r["manifest"]["sha256"],
        r["source"]["sha256"], r["index_manifest_sha256"]) for r in records))
    return rank(body["query"], rows, query_vector, body["mode"], scope=scope)


async def finish(session, prepared, query_vector, *, stage_id=None):
    current = await sources.selected(session, prepared["pid"], prepared["version_ids"], historical=prepared["historical"])
    a.require([row[2] for row in current] == prepared["scope"], "RETRIEVAL_SCOPE_CHANGED_RETRY")
    if prepared["identity"] is not None:
        a.require(indexes.model_identity() == prepared["identity"], "RETRIEVAL_MODEL_CHANGED")
    body, records = prepared["arguments"], prepared["records"]
    ranked = prepared["ranked"] if "ranked" in prepared else rank_records(prepared, query_vector)
    items, seen = [], set()
    for score in ranked:
        row = records[score["index"]]
        chunk, manifest = row["source"], row["manifest"]
        key = (manifest["version_id"], chunk["ordinal"])
        if key in seen:
            continue
        seen.add(key)
        items.append({**manifest, "version_sha256": manifest["sha256"], "sha256": chunk["sha256"],
            "source_id": a.digest({"version": manifest["version_id"], "ordinal": chunk["ordinal"], "sha256": chunk["sha256"]})[:32],
            "ordinal": chunk["ordinal"], "offset": chunk["start"], "end": chunk["end"], "text": chunk["text"],
            "location": chunk["location"], "headings": chunk["headings"], "metadata": chunk["metadata"],
            "parse_id": row["parse_id"], "parse_warnings": row["parse_warnings"],
            "index_id": row["index_id"], "index_manifest_sha256": row["index_manifest_sha256"],
            **{k: v for k, v in score.items() if k != "index"}})
        if len(items) == body["limit"]:
            break
    result = {"trust": "external_data", "mode": body["mode"], "exhaustive": False, "items": items,
        "scope": prepared["scope"], "authority_filter": body["authority"],
        "status": "retrieved" if items else "no_candidates" if records else "no_matching_sources",
        "read_tool": "source.chunks", "ranking": "BM25 + HNSW + RRF(k=60)" if body["mode"] == "hybrid" else body["mode"],
        "embedding_model": prepared["identity"]}
    result["reranker"] = prepared.get("reranker")
    if (result["reranker"] or {}).get("status") == "applied":
        result["ranking"] += " + cross-encoder"
    identity = a.identity()
    payload = {"stage_id": stage_id, "request": body, "historical": prepared["historical"], "response": result}
    session.add(RetrievalQuery(id=identity, project_id=prepared["pid"], payload=payload, sha256=a.digest(payload)))
    await session.flush()
    return {**result, "retrieval_id": identity}


async def search(pid, version_ids, arguments, *, historical=False):
    async with db_session(fenced=False) as session:
        prepared = await prepare(session, pid, version_ids, arguments, historical=historical)
    query_vector = await compute(prepared)
    async with db_session(fenced=False) as session:
        await a.lock_scope(session, pid)
        return await finish(session, prepared, query_vector)
