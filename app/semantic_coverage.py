"""Human-reviewed clause coverage, distinct from links and execution success."""
from sqlalchemy import select

from app import product_assets as a
from app.models import ProductAsset, ProductVersion


def obligations(content):
    values = content.get("coverage_obligations", [])
    a.require(isinstance(values, list) and len(values) <= 200, "RULE_OBLIGATIONS_INVALID", 422)
    a.require(all(isinstance(v, dict) and isinstance(v.get("id"), str) and 0 < len(v["id"]) <= 100
        and isinstance(v.get("text"), str) and bool(v["text"].strip()) for v in values), "RULE_OBLIGATIONS_INVALID", 422)
    a.require(len({v["id"] for v in values}) == len(values), "DUPLICATE_RULE_OBLIGATION", 422)
    return values


async def snapshot(session, pid, value):
    from app.test_design import case_plan
    case = case_plan(value.content)
    claims = []
    for claim in case.coverage_claims:
        rule, asset = await a.version(session, pid, claim.rule_version_id)
        a.require(asset.kind == "rule" and claim.rule_version_id in await a.dependencies(session, value.id), "COVERAGE_RULE_NOT_DEPENDENCY", 422)
        expected = next((o for o in obligations(rule.content) if o["id"] == claim.obligation_id), None)
        a.require(expected is not None, "COVERAGE_OBLIGATION_NOT_FOUND", 422)
        claims.append({**claim.model_dump(), "rule_sha256": rule.sha256, "obligation": expected})
    return {"case_version_id": value.id, "case_sha256": value.sha256, "claims": claims}


async def matrix(session, pid, case_ids=None):
    from app.execution_admission import closure, reasons
    from app.lifecycle import is_deleted
    from app.test_design import case_plan, FUNCTIONAL_SCHEMAS
    rows = (await session.execute(select(ProductVersion, ProductAsset).join(ProductAsset,
        ProductAsset.id == ProductVersion.asset_id).where(ProductAsset.project_id == pid,
        ProductAsset.kind.in_(["rule", "case"]), ProductAsset.revision == ProductVersion.number))).all()
    rules = {v.id: {"version_id": v.id, "title": v.title, "critical": v.content.get("critical") is True
        or v.content.get("priority") in {"critical", "P0", "P1"}, "linked_cases": [], "obligations": [
            {"id": o["id"], "text": o["text"], "candidate_cases": [], "reviewed_cases": []} for o in obligations(v.content)]}
        for v, asset in rows if asset.kind == "rule"}
    cases = []
    for value, asset in rows:
        if asset.kind != "case" or case_ids is not None and value.id not in case_ids:
            continue
        if await is_deleted(session, pid, "asset", asset.id) or value.content.get("schema_version") not in FUNCTIONAL_SCHEMAS:
            continue
        try:
            case = case_plan(value.content)
            review = await a.latest_review(session, value.id)
            blockers = await reasons(session, pid, await closure(session, pid, [value.id]))
            semantic_blockers = [b for b in blockers if b.get("code") != "UNRESOLVED_EXECUTION_CONDITION"]
            valid = bool(review and review.coverage_payload is not None and not semantic_blockers
                and review.decision == "approved" and review.version_id == value.id
                and review.coverage_sha256 == a.digest(review.coverage_payload)
                and review.coverage_payload == await snapshot(session, pid, value))
            cases.append({"version_id": value.id, "title": value.title, "channel": case.channel,
                "semantic_review_current": valid, "blockers": blockers})
            for rid in case.rule_version_ids:
                if rid in rules:
                    rules[rid]["linked_cases"].append(value.id)
            for claim in case.coverage_claims:
                if claim.rule_version_id not in rules:
                    continue
                item = next((o for o in rules[claim.rule_version_id]["obligations"] if o["id"] == claim.obligation_id), None)
                if item:
                    item["candidate_cases"].append(value.id)
                    if valid:
                        item["reviewed_cases"].append(value.id)
        except a.DeliveryError as exc:
            cases.append({"version_id": value.id, "title": value.title, "semantic_review_current": False,
                "blockers": [{"code": str(exc)}]})
    for row in rules.values():
        row["semantic_covered"] = bool(row["obligations"]) and all(o["reviewed_cases"] for o in row["obligations"])
        row["status"] = "covered" if row["semantic_covered"] else "unmodeled" if not row["obligations"] else "partial" if any(o["reviewed_cases"] for o in row["obligations"]) else "uncovered"
    values = list(rules.values())
    return {"denominator": len(values), "linked": sum(bool(r["linked_cases"]) for r in values),
        "semantic_covered": sum(r["semantic_covered"] for r in values),
        "critical_denominator": sum(r["critical"] for r in values),
        "critical_semantic_covered": sum(r["critical"] and r["semantic_covered"] for r in values),
        "rules": values, "cases": cases, "execution_readiness": "requires_preflight", "formal_passed": False}
