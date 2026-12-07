"""Versioned impact handling and regression baselines without shrinking rule scope."""
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app import product_assets as a, execution_admission as gate
from app.config import get_settings
from app.defect_lifecycle import human, prior, record
from app.models import ChangeImpact, DeliveryDecision, ProductAsset, ProductVersion, ProductDependency


class MaintenanceInput(a.Input):
    impact_sha256: str
    version_id: str
    action: Literal["rebase", "replace", "retire", "retain", "exclude"]
    reason: str = Field(min_length=1, max_length=4000)
    replacement_version_id: str | None = None
    content: dict | None = None
    request_key: str = Field(min_length=8, max_length=100)


class SetInput(a.Input):
    title: str = Field(min_length=1, max_length=300)
    case_version_ids: list[str] = Field(min_length=1, max_length=100)
    exclusions: dict[str, str] = Field(default_factory=dict, max_length=200)
    previous_baseline_version_id: str | None = None
    target_id: str | None = None
    reason: str = Field(min_length=1, max_length=4000)
    request_key: str = Field(min_length=8, max_length=100)


async def policy(session, pid, vid):
    rows = await session.scalars(select(DeliveryDecision).where(DeliveryDecision.project_id == pid,
        DeliveryDecision.subject == "case-policy:" + vid).order_by(DeliveryDecision.created_at.desc(), DeliveryDecision.id.desc()))
    row = next(iter(rows), None)
    if row:
        a.require(row.sha256 == a.digest(row.payload), "REGRESSION_DECISION_CHANGED")
    return row


async def is_replacement(session, pid, old_id, new_id):
    seen = set()
    while old_id not in seen:
        if old_id == new_id:
            return True
        seen.add(old_id)
        row = await policy(session, pid, old_id)
        if not row or row.payload["input"]["action"] != "replace":
            return False
        old_id = row.payload["input"]["replacement_version_id"]
    return False


def critical(value):
    return value.content.get("critical") is True or value.content.get("priority") in {"critical", "P0", "P1"}


async def maintenance(session, pid, iid, body, actor):
    human(actor)
    a.require(get_settings().delivery_regression_mutations_enabled, "REGRESSION_MUTATIONS_DISABLED", 423)
    await a.lock_scope(session, pid)
    subject = "case-policy:" + body.version_id
    old, fingerprint = await prior(session, pid, subject, body, actor)
    if old:
        return old.payload
    impact = await session.get(ChangeImpact, iid)
    a.require(impact is not None and impact.project_id == pid, "IMPACT_NOT_IN_PROJECT", 404)
    a.require(impact.sha256 == body.impact_sha256 == a.digest(impact.payload), "IMPACT_CHANGED")
    affected = {impact.payload["old_version_id"], impact.payload["new_version_id"],
        *impact.payload["affected_versions"], *impact.payload["conservative_unknown_versions"]}
    a.require(body.version_id in affected, "VERSION_OUTSIDE_CHANGE_BATCH", 403)
    value, asset = await a.version(session, pid, body.version_id)
    a.require(body.reason.strip(), "MAINTENANCE_REASON_REQUIRED", 422)
    result = {"impact_id": iid, "version_id": value.id, "action": body.action, "reason": body.reason}
    if body.action == "rebase":
        a.require(asset.kind == "case" and asset.revision == value.number, "REBASE_CURRENT_CASE_ONLY")
        content = dict(body.content if body.content is not None else value.content)
        replacements = {}
        for ref in await a.dependencies(session, value.id):
            parent, parent_asset = await a.version(session, pid, ref)
            replacements[ref] = await session.scalar(select(ProductVersion.id).where(
                ProductVersion.asset_id == parent_asset.id, ProductVersion.number == parent_asset.revision))
        if "rule_version_ids" in content:
            content["rule_version_ids"] = [replacements.get(ref, ref) for ref in content["rule_version_ids"]]
        newer = await a.append_version(session, asset, value.title, content, list(replacements.values()), actor,
            expected=value.number, origin="regression_rebase")
        result["new_version_id"] = newer.id
        result["review_required"] = True
    elif body.action == "replace":
        a.require(asset.kind == "case" and body.replacement_version_id != value.id, "DISTINCT_REPLACEMENT_CASE_REQUIRED")
        replacement, replacement_asset = await a.version(session, pid, body.replacement_version_id)
        a.require(replacement_asset.kind == "case", "REPLACEMENT_MUST_BE_CASE")
        a.require(not await gate.reasons(session, pid, await gate.closure(session, pid, [replacement.id])),
            "REPLACEMENT_CASE_REVIEW_REQUIRED")
        from app.test_design import case_plan
        before, after = case_plan(value.content), case_plan(replacement.content)
        original_rules = {(await a.version(session, pid, ref))[1].id for ref in before.rule_version_ids}
        covered_rules = {(await a.version(session, pid, ref))[1].id for ref in after.rule_version_ids}
        a.require(original_rules <= covered_rules, "REPLACEMENT_LOSES_RULE_COVERAGE")
        a.require(not await is_replacement(session, pid, replacement.id, value.id), "REPLACEMENT_CYCLE")
    elif body.action == "exclude":
        a.require(asset.kind == "rule" and not critical(value), "CRITICAL_RULE_CANNOT_BE_EXCLUDED")
        result["remains_in_denominator"] = True
    elif body.action == "retire":
        a.require(asset.kind == "case", "ONLY_CASE_CAN_BE_RETIRED")
    else:
        a.require(not await gate.reasons(session, pid, await gate.closure(session, pid, [value.id])),
            "CURRENT_REVIEW_REQUIRED_BEFORE_RETAIN")
    row = await record(session, pid, subject, body, actor, fingerprint, **result)
    return row.payload


async def impacts(session, pid):
    from app.design_issues import descendants
    rows = []
    for impact in await session.scalars(select(ChangeImpact).where(ChangeImpact.project_id == pid).order_by(ChangeImpact.created_at.desc())):
        a.require(impact.sha256 == a.digest(impact.payload), "IMPACT_CHANGED")
        old, _ = await a.version(session, pid, impact.payload["old_version_id"])
        new, _ = await a.version(session, pid, impact.payload["new_version_id"])
        fields = sorted(k for k in set(old.content) | set(new.content) if old.content.get(k) != new.content.get(k))
        tasks = []
        for vid in sorted({*impact.payload["affected_versions"], *impact.payload["conservative_unknown_versions"], new.id}):
            value, asset = await a.version(session, pid, vid)
            current_id = await session.scalar(select(ProductVersion.id).where(ProductVersion.asset_id == asset.id,
                ProductVersion.number == asset.revision))
            blockers = await gate.reasons(session, pid, await gate.closure(session, pid, [current_id]))
            decision = await policy(session, pid, vid)
            handled = decision is not None and decision.payload.get("impact_id") == impact.id
            retired = handled and decision.payload["input"]["action"] in {"retire", "replace", "exclude"}
            tasks.append({"version_id": vid, "current_version_id": current_id, "title": value.title, "kind": asset.kind,
                "state": "resolved" if retired or not blockers and handled else "needs_review",
                "blockers": blockers, "decision": decision.payload if handled else None})
        graph_ids = await descendants(session, [old.id])
        edges = [{"from": edge.source_version_id, "to": edge.version_id} for edge in await session.scalars(
            select(ProductDependency).where(ProductDependency.version_id.in_(graph_ids)))]
        rows.append({"id": impact.id, "sha256": impact.sha256, "payload": impact.payload,
            "diff": {"old_title": old.title, "new_title": new.title, "changed_content_fields": fields,
                "old_content": old.content, "new_content": new.content}, "edges": edges,
            "tasks": tasks, "state": "resolved" if all(t["state"] == "resolved" for t in tasks) else "needs_review"})
    return rows


async def rules(session, pid):
    # Deleted/uncovered rules remain visible in the denominator.
    return (await session.execute(select(ProductVersion, ProductAsset).join(ProductAsset,
        ProductAsset.id == ProductVersion.asset_id).where(ProductAsset.project_id == pid,
        ProductAsset.kind == "rule", ProductVersion.number == ProductAsset.revision))).all()


async def set_create(session, pid, body, actor):
    human(actor)
    a.require(get_settings().delivery_regression_mutations_enabled, "REGRESSION_MUTATIONS_DISABLED", 423)
    a.require(body.reason.strip(), "MAINTENANCE_REASON_REQUIRED", 422)
    await a.lock_scope(session, pid)
    old, fingerprint = await prior(session, pid, "regression-set", body, actor)
    if old:
        return old.payload
    a.require(len(body.case_version_ids) == len(set(body.case_version_ids)), "DUPLICATE_CASE", 422)
    rule_rows = await rules(session, pid)
    all_rules = {v.id: (v, asset) for v, asset in rule_rows}
    a.require(set(body.exclusions) <= all_rules.keys() and all(reason.strip() for reason in body.exclusions.values()),
        "EXCLUSION_REQUIRES_CURRENT_RULE_AND_REASON", 422)
    a.require(all(not critical(all_rules[vid][0]) for vid in body.exclusions), "CRITICAL_RULE_CANNOT_BE_EXCLUDED")
    if body.previous_baseline_version_id:
        _, previous = await a.version(session, pid, body.previous_baseline_version_id)
        a.require(previous.kind == "baseline", "PREVIOUS_BASELINE_REQUIRED")
    covered = set()
    for vid in body.case_version_ids:
        value, asset = await a.version(session, pid, vid)
        a.require(asset.kind == "case", "REGRESSION_SET_REQUIRES_CASES")
        a.require(not await gate.reasons(session, pid, await gate.closure(session, pid, [vid])), "REGRESSION_CASE_REVIEW_REQUIRED")
        from app.test_design import case_plan
        covered.update(case_plan(value.content).rule_version_ids)
    coverage = {"denominator": len(all_rules), "covered": len(covered & all_rules.keys()),
        "critical_denominator": sum(critical(v) for v, _ in rule_rows),
        "critical_covered": sum(critical(v) and v.id in covered for v, _ in rule_rows),
        "excluded_count": len(body.exclusions), "uncovered_rule_version_ids": sorted(all_rules.keys() - covered),
        "rule_scope": [{"version_id": v.id, "asset_id": asset.id, "title": v.title, "critical": critical(v),
            "covered": v.id in covered, "exclusion_reason": body.exclusions.get(v.id)} for v, asset in rule_rows]}
    from app.semantic_coverage import matrix
    coverage["association_only"] = True
    coverage["semantic"] = await matrix(session, pid, set(body.case_version_ids))
    content = {"schema_version": "regression-set-v1", "case_version_ids": body.case_version_ids,
        "coverage": coverage, "previous_baseline_version_id": body.previous_baseline_version_id, "reason": body.reason}
    if body.target_id:
        from app.execution_targets import load
        target, _, config = await load(session, pid, body.target_id)
        content.update(target_build=config["build_id"], build_capability={"name": f"target.{target.id}.build", "version": "1"})
    asset, value = await a.create(session, pid, a.AssetInput(kind="baseline", title=body.title,
        content=content, dependencies=list(dict.fromkeys([*body.case_version_ids, *all_rules]))), actor)
    row = await record(session, pid, "regression-set", body, actor, fingerprint,
        baseline_version_id=value.id, asset_id=asset.id, coverage=coverage, review_required=True)
    return row.payload


async def sets(session, pid):
    result = []
    for value, asset in (await session.execute(select(ProductVersion, ProductAsset).join(ProductAsset,
            ProductAsset.id == ProductVersion.asset_id).where(ProductAsset.project_id == pid, ProductAsset.kind == "baseline"))).all():
        if value.content.get("schema_version") != "regression-set-v1":
            continue
        blockers = await gate.reasons(session, pid, await gate.closure(session, pid, [value.id]))
        current_rules = {v.id for v, _ in await rules(session, pid)}
        frozen_rules = {r["version_id"] for r in value.content["coverage"]["rule_scope"]}
        if current_rules != frozen_rules:
            blockers.append({"code": "RULE_SCOPE_CHANGED"})
        result.append({"version_id": value.id, "asset_id": asset.id, "title": value.title, "content": value.content,
            "historical": bool(blockers) or value.number != asset.revision, "blockers": blockers,
            "review": (await a.present(session, value, asset))["review"]})
    return result
