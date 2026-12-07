"""F04 deterministic report builder. Missing attempts remain in the frozen denominator."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import maintenance as m, operations as ops


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rule(Strict):
    id: str
    critical: bool = False


class Sample(Strict):
    id: str
    truth: str = Field(pattern="^(normal|defect)$")
    defect_id: str | None = None
    site: Literal["order", "other"] = "order"
    split: Literal["development", "scoring"] = "development"
    seen_during_development: bool = True


class Freeze(Strict):
    format: str = Field(pattern="^testpilot-acceptance-v1$")
    mode: str = Field(pattern="^(technical|formal)$")
    created_at: datetime
    rules: list[Rule]
    samples: list[Sample]
    known_defects: list[str]
    core_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    model: str
    max_calls: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    max_seconds: int = Field(gt=0)
    max_cost: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    money_policy: Literal["capped", "usage_only"] = "capped"
    currency: Literal["CNY"] = "CNY"
    approval_records: dict[str, str] = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def unique(self):
        for values in ([r.id for r in self.rules], [s.id for s in self.samples], self.known_defects):
            m.require(len(values) == len(set(values)), "ACCEPTANCE_DUPLICATE_ID")
        m.require(all((s.truth == "defect") == (s.defect_id in self.known_defects) for s in self.samples), "ACCEPTANCE_TRUTH_INVALID")
        m.require(self.money_policy != "usage_only" or self.max_cost is None, "USAGE_ONLY_CANNOT_HIDE_AMOUNT_CAP")
        return self


def ratio(numerator, denominator, target, *, maximum=False):
    value = numerator / denominator if denominator else None
    return {"numerator": numerator, "denominator": denominator, "value": value,
        "target": target, "passed": value is not None and (value <= target if maximum else value >= target)}


def score(freeze, results):
    rules, samples = {r.id: r for r in freeze.rules}, {s.id: s for s in freeze.samples}
    outcomes = results.get("executions", [])
    m.require(len({o["sample_id"] for o in outcomes}) == len(outcomes), "ACCEPTANCE_DUPLICATE_ATTEMPT")
    m.require(all(o["sample_id"] in samples for o in outcomes), "ACCEPTANCE_SAMPLE_OUTSIDE_FREEZE")
    records = {o["sample_id"]: o for o in outcomes}
    drafts = results.get("draft_rules", [])
    m.require(len({d["id"] for d in drafts}) == len(drafts), "ACCEPTANCE_DUPLICATE_DRAFT")
    correct = [d for d in drafts if d.get("correct") is True and d.get("source_evidence")
        and set(d.get("reference_ids", [])) <= rules.keys() and d.get("reference_ids")]
    recalled = {r for d in correct for r in d["reference_ids"]}
    covered = {r for case in results.get("reviewed_cases", []) if case.get("reviewed") is True
        and case.get("semantic_evidence") for r in case.get("rule_ids", []) if r in rules}
    total = len(samples)
    complete = sum(o.get("status") in {"passed", "assertion_failed"} and o.get("action_complete") is True and o.get("manual_takeover") is False
        and bool(o.get("evidence")) for o in records.values())
    decidable = {s: o for s, o in records.items() if o.get("status") in {"passed", "assertion_failed"} and o.get("evidence")}
    false_pass = sum(samples[s].truth == "defect" and o.get("status") == "passed" for s, o in records.items())
    normal_decidable = [o for s, o in decidable.items() if samples[s].truth == "normal"]
    detected = {samples[s].defect_id for s, o in decidable.items() if o["status"] == "assertion_failed"
        and samples[s].truth == "defect" and o.get("matched_defect_id") == samples[s].defect_id}
    confirmed = set(results.get("confirmed_defects", []))
    m.require(confirmed <= set(freeze.known_defects), "ACCEPTANCE_DEFECT_OUTSIDE_FREEZE")
    reproduced = {r["defect_id"] for r in results.get("reproductions", [])
        if r.get("status") == "assertion_failed" and r.get("fresh_data") is True and r.get("evidence")}
    critical = {r.id for r in freeze.rules if r.critical}
    metrics = {"Q01": ratio(len(correct), len(drafts), .9), "Q02": ratio(len(recalled), len(rules), .9),
        "Q03": ratio(len(covered), len(rules), .95), "Q04": ratio(complete, total, .9),
        "Q05": ratio(len(decidable), total, .95), "Q06": {"false_passes": false_pass,
            "truth_failures": sum(s.truth == "defect" for s in samples.values()),
            "decidable_truth_failures": sum(samples[s].truth == "defect" for s in decidable),
            "passed": false_pass == 0 and any(s.truth == "defect" for s in samples.values())},
        "Q07": ratio(sum(o["status"] == "assertion_failed" for o in normal_decidable), len(normal_decidable), .05, maximum=True),
        "Q08": ratio(len(detected), len(freeze.known_defects), .9),
        "Q09": ratio(len(confirmed & reproduced), len(confirmed), .9)}
    metrics["Q02"]["missing_critical"] = sorted(critical - recalled)
    metrics["Q02"]["passed"] &= critical <= recalled
    metrics["Q03"]["missing_critical"] = sorted(critical - covered)
    metrics["Q03"]["passed"] &= critical <= covered
    usage = results.get("usage", {})
    budget_ok = all(type(usage.get(k)) is int and 0 <= usage[k] <= limit for k, limit in
        (("calls", freeze.max_calls), ("tokens", freeze.max_tokens), ("seconds", freeze.max_seconds)))
    nfr = results.get("nonfunctional", {})
    contract = results.get("contracts", {})
    return {"metrics": metrics, "missing_samples": sorted(samples.keys() - records.keys()), "planned_samples": total,
        "budget_passed": budget_ok, "usage": usage,
        "nonfunctional": {f"N{i:02d}": nfr.get(f"N{i:02d}", {"passed": False, "reason": "missing"}) for i in range(1, 8)},
        "contracts": {f"V{i:02d}": contract.get(f"V{i:02d}", {"passed": False, "reason": "missing"}) for i in range(1, 19)}}


def build(freeze_path, results_path, output):
    freeze = Freeze.model_validate(ops.read(freeze_path))
    results = ops.read(results_path)
    digest = m.digest(freeze_path)
    m.require(results.get("freeze_sha256") == digest, "ACCEPTANCE_FREEZE_MISMATCH")
    m.require(Path(output).resolve() not in {Path(freeze_path).resolve(), Path(results_path).resolve()}, "ACCEPTANCE_OUTPUT_OVERLAP")
    m.require(not Path(output).exists(), "ACCEPTANCE_REPORT_EXISTS")
    root = Path(freeze_path).resolve().parent
    result_files = results.get("files", {})
    all_files = {**freeze.files, **result_files}
    m.require(all(result_files.get(k, v) == v for k, v in freeze.files.items()), "ACCEPTANCE_INPUT_REPLACED")
    for key, expected in all_files.items():
        path = (root / key).resolve()
        m.require(path.is_relative_to(root) and path.is_file() and m.digest(path) == expected, "ACCEPTANCE_EVIDENCE_CHANGED")
    report = score(freeze, results)
    reasons = []
    if freeze.mode != "formal":
        reasons.append("TECHNICAL_ROUND_NOT_FORMAL")
    if len(freeze.rules) < 30 or len(freeze.samples) < 50:
        reasons.append("FORMAL_SAMPLE_MINIMUM_NOT_MET")
    if (sum(s.site == "order" for s in freeze.samples) != 40
            or sum(s.site == "other" for s in freeze.samples) != 10
            or sum(s.truth == "defect" for s in freeze.samples) < 20
            or len(freeze.known_defects) < 10
            or any(s.split != "scoring" for s in freeze.samples)):
        reasons.append("FORMAL_SITE_TRUTH_OR_SPLIT_QUOTA_NOT_MET")
    # Approval records must be separately supplied; this command never creates an approval.
    for required in ("A03", "A04"):
        reference = freeze.approval_records.get(required)
        if not reference or reference not in freeze.files:
            reasons.append(required + "_HUMAN_APPROVAL_MISSING")
        else:
            record = ops.read(root / reference)
            if (record.get("decision") != "confirmed" or not str(record.get("actor", "")).startswith("user:")
                    or record.get("scope") != required):
                reasons.append(required + "_HUMAN_APPROVAL_INVALID")
    completed = datetime.fromisoformat(results.get("started_at", "1970-01-01T00:00:00+00:00"))
    if freeze.created_at >= completed:
        reasons.append("FREEZE_MUST_PRECEDE_EXECUTION")
    if results.get("runtime") != {"model": freeze.model, "browser": "chromium", "core_sha256": freeze.core_sha256}:
        reasons.append("RUNTIME_NOT_MATCHED")
    # Every positive result must point to a hashed raw artifact, archived after execution.
    operational = all(value.get("passed") is True and value.get("evidence") in all_files
        for group in (report["nonfunctional"], report["contracts"]) for value in group.values())
    if not operational:
        reasons.append("OPERATIONAL_EVIDENCE_INCOMPLETE")
    referenced = [row.get("evidence") for row in results.get("executions", [])]
    referenced += [row.get("source_evidence") for row in results.get("draft_rules", [])]
    referenced += [row.get("semantic_evidence") for row in results.get("reviewed_cases", [])]
    referenced += [row.get("evidence") for row in results.get("reproductions", [])]
    if any(not isinstance(ref, str) or ref not in all_files for ref in referenced):
        reasons.append("QUALITY_RAW_EVIDENCE_INCOMPLETE")
    quality = all(metric["passed"] for metric in report["metrics"].values()) and report["budget_passed"]
    if not quality:
        reasons.append("QUALITY_OR_BUDGET_TARGET_NOT_MET")
    cost = results.get("usage", {}).get("cost")
    if freeze.money_policy == "capped" and (freeze.max_cost is None or type(cost) not in {int, float}
            or not math.isfinite(cost) or not 0 <= cost <= freeze.max_cost):
        reasons.append("MONETARY_COST_UNKNOWN_OR_NOT_WITHIN_FROZEN_BUDGET")
    if freeze.money_policy == "usage_only" and cost is not None and (
            type(cost) not in {int, float} or not math.isfinite(cost) or cost < 0):
        reasons.append("MONETARY_COST_INVALID")
    if not all_files:
        reasons.append("RAW_EVIDENCE_MISSING")
    report.update(format="testpilot-acceptance-report-v1", freeze_sha256=digest,
        results_sha256=m.digest(results_path), formal_passed=not reasons, blockers=reasons,
        mode=freeze.mode, generated_at=ops.now(), scoring_is_not_human_approval=True,
        money_policy=freeze.money_policy, currency=freeze.currency, cost_known=cost is not None)
    ops.write(output, report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--freeze", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = build(args.freeze, args.results, args.output)
    print(json.dumps({"report": str(args.output), "formal_passed": result["formal_passed"], "blockers": result["blockers"]}))


if __name__ == "__main__":
    main()
