"""Exact version selection, authority labels and exhaustive structural reads."""
from app import product_assets as a
from app.lifecycle import active


async def selected(session, pid, version_ids, *, historical=False):
    a.require(0 < len(version_ids) <= 200 and len(version_ids) == len(set(version_ids)), "RETRIEVAL_SCOPE_INVALID", 422)
    result = []
    for vid in sorted(version_ids):
        value, asset = await a.version(session, pid, vid)
        await active(session, pid, "asset", asset.id)
        a.require(historical or value.number == asset.revision, "INPUT_VERSION_SUPERSEDED")
        reviewed = await a.latest_review(session, vid)
        approved = reviewed is not None and reviewed.decision == "approved"
        authority = {"source": "reviewed_source", "rule": "confirmed_rule", "case": "reviewed_case", "baseline": "reviewed_baseline"}[asset.kind] if approved else ("raw_source" if asset.kind == "source" else "draft_" + asset.kind)
        result.append((value, asset, {"version_id": vid, "asset_id": asset.id, "number": value.number,
            "sha256": value.sha256, "title": value.title, "kind": asset.kind, "authority": authority,
            "approved": approved, "review_id": reviewed.id if reviewed else None,
            "historical": value.number != asset.revision}))
    return result


async def chunks(session, value, pid):
    from app.workflow_context import document_text
    text = document_text(value)
    if value.content.get("parse_id"):
        from app.materials import get_parse
        parsed, _ = await get_parse(session, pid, value.content["parse_id"])
        a.require(parsed.sha256 == value.content.get("parse_sha256") and parsed.payload["text"] == text,
                  "MATERIAL_PARSE_HASH_CHANGED")
        return parsed.payload["chunks"]
    import re
    import hashlib
    output = []
    for match in re.finditer(r"\S[\s\S]*?(?=\n\s*\n|\Z)", text):
        for start in range(match.start(), match.end(), 1200):
            end = min(start + 1200, match.end())
            output.append({"ordinal": len(output), "start": start, "end": end, "text": text[start:end],
                "sha256": hashlib.sha256(text[start:end].encode()).hexdigest(), "kind": "text",
                "location": {"line_start": text.count("\n", 0, start) + 1, "line_end": text.count("\n", 0, end) + 1},
                "headings": [], "metadata": {}})
    a.require(bool(output) and len(output) <= 512, "RETRIEVAL_SOURCE_CHUNK_LIMIT", 413)
    return output


async def read_chunks(session, pid, vid, offset=0, limit=20, *, historical=False):
    value, _, manifest = (await selected(session, pid, [vid], historical=historical))[0]
    parts = await chunks(session, value, pid)
    a.require(0 <= offset <= len(parts) and 1 <= limit <= 50, "SOURCE_OFFSET_INVALID", 422)
    return {"trust": "external_data", **manifest, "parse_id": value.content.get("parse_id"),
        "parse_sha256": value.content.get("parse_sha256"), "parse_warnings": value.content.get("parse_warnings", []),
        "chunks": parts[offset:offset + limit], "offset": offset, "total_chunks": len(parts),
        "next_offset": offset + limit if offset + limit < len(parts) else None,
        "end_of_source": offset + limit >= len(parts), "exhaustive": offset == 0 and limit >= len(parts)}
