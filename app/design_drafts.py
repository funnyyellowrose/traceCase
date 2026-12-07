"""Explicit human adoption of selected candidate items; no auto approval or overwrite."""
from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, workflows as w
from app.models import DraftPublication, ProductAsset, ProductVersion
from app.test_design import case_plan


class Adoption(a.Input):
    candidate_key: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=300)
    content: dict
    target_asset_id: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class PublishInput(a.Input):
    expected_contract_sha256: str
    items: list[Adoption] = Field(min_length=1, max_length=50)
    request_key: str = Field(min_length=8, max_length=100)


async def publish(session, pid, sid, body, actor):
    await w.lock_project(session, pid)
    task, flow = await w.stage(session, pid, sid)
    fingerprint = a.digest({"stage": sid, "body": body.model_dump(), "actor": actor})
    previous = await session.scalar(select(DraftPublication).where(DraftPublication.request_key == body.request_key))
    if previous:
        a.require(previous.fingerprint == fingerprint, "IDEMPOTENCY_KEY_REUSED")
        return previous.payload
    envelope = await w.validate_inputs(session, task, pid)
    a.require(task.state == "completed" and task.role in {"requirements", "design"} and task.output,
              "STAGE_HAS_NO_ADOPTABLE_DRAFT")
    a.require(task.contract_sha256 == body.expected_contract_sha256, "TASK_CONTRACT_CHANGED")
    kind = "rule" if task.role == "requirements" else "case"
    output = task.output["content"]
    candidates = {r["key"]: r for r in output["rules" if kind == "rule" else "cases"]}
    a.require(len({r.candidate_key for r in body.items}) == len(body.items), "DUPLICATE_ADOPTION_KEY", 422)
    results = []
    for item in body.items:
        a.require(item.candidate_key in candidates, "CANDIDATE_NOT_IN_STAGE", 403)
        original = candidates[item.candidate_key]
        content = dict(item.content)
        if kind == "rule":
            refs = sorted({s["version_id"] for s in original["sources"]})
            a.require(isinstance(content.get("text"), str) and content["text"].strip(), "RULE_TEXT_REQUIRED", 422)
            content["sources"] = original["sources"]
        else:
            plan = case_plan(content)
            a.require(set(plan.rule_version_ids) <= {v.version_id for v in envelope.input_versions}, "OUTPUT_RULE_OUTSIDE_TASK", 403)
            from app.selector_provenance import validate
            await validate(session, pid, plan, sid)
            refs = plan.rule_version_ids
            content = plan.model_dump(mode="json")
        content["provenance"] = {"stage_id": sid, "attempt": task.attempt, "contract_sha256": task.contract_sha256,
            "candidate_key": item.candidate_key, "original_sha256": a.digest(original), "human_editor": actor}
        # One adoption per candidate and human revision target; lost responses cannot fork assets.
        for publication in await session.scalars(select(DraftPublication).where(DraftPublication.stage_id == sid)):
            a.require(not any(r["candidate_key"] == item.candidate_key for r in publication.payload["items"]), "CANDIDATE_ALREADY_ADOPTED")
        if item.target_asset_id:
            asset = await session.get(ProductAsset, item.target_asset_id)
            a.require(asset is not None and asset.project_id == pid and asset.kind == kind and item.expected_revision,
                      "ADOPTION_TARGET_INVALID", 403)
            old, _ = await a.version(session, pid, (await session.scalar(select(ProductVersion.id).where(
                ProductVersion.asset_id == asset.id, ProductVersion.number == asset.revision))))
            # Human supplies the complete replacement after reviewing the existing content.
            content["previous_human_version_id"] = old.id
            value = await a.append_version(session, asset, item.title, content, refs, actor,
                expected=item.expected_revision, origin="human_adopted_agent")
        else:
            asset, value = await a.create(session, pid, a.AssetInput(kind=kind, title=item.title, content=content,
                dependencies=refs), actor, origin="human_adopted_agent")
        results.append({"candidate_key": item.candidate_key, "asset_id": asset.id, "version_id": value.id, "number": value.number})
    result = {"items": results, "formal_approval": False}
    row = DraftPublication(id=a.identity(), stage_id=sid, payload=result, sha256=a.digest(result),
        request_key=body.request_key, fingerprint=fingerprint)
    session.add(row)
    await session.flush()
    w.event(session, flow, "draft_items_adopted", actor, {"publication_id": row.id, **result}, task)
    return result
