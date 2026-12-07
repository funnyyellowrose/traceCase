"""C03 bounded, provenance-bearing terminal evidence and safe assertion contracts."""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.redaction import redact


class Assertion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=80)
    kind: Literal["url_equals", "url_contains", "title_equals", "dom_text", "dom_count",
                  "dom_value", "dom_checked", "business"]
    selector: str = Field(default="", max_length=500)
    expected: str | int | bool
    adapter: str = Field(default="", max_length=80)

    @model_validator(mode="after")
    def valid(self):
        if self.kind.startswith("dom_") and not self.selector.strip():
            raise ValueError("DOM assertions require a CSS selector")
        if self.kind == "business" and not self.adapter:
            raise ValueError("business assertions require a code-installed adapter")
        if self.kind == "dom_count":
            if type(self.expected) is not int or not 0 <= self.expected <= 10000:
                raise ValueError("dom_count requires a bounded nonnegative integer")
        elif self.kind == "dom_checked":
            if type(self.expected) is not bool:
                raise ValueError("dom_checked requires a boolean")
        elif self.kind != "business" and not isinstance(self.expected, str):
            raise ValueError("this assertion requires a string")
        if isinstance(self.expected, str) and len(self.expected) > 4000:
            raise ValueError("assertion value too long")
        return self


# Installed by trusted application code only. No HTTP/SQL/code supplied by a case is executed.
BUSINESS_ADAPTERS = {}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def record(kind, content, spec, step, *, phase="after_last_action"):
    content = redact(content)
    return {"id": f"{kind}:{step}", "source": kind, "trust": "controlled" if kind == "business" else "page_untrusted",
            "run_id": spec.run_id, "result_id": spec.result_id, "attempt_id": spec.attempt_id,
            "step_id": step, "phase": phase, "captured_at": datetime.now(UTC).isoformat(),
            "sha256": digest(content), "content": content}


_PAGE = """(checks) => {
 const results=checks.map(c=>{
  try {
   let actual;
   if(c.kind==='url_equals'||c.kind==='url_contains') actual=location.href;
   else if(c.kind==='title_equals') actual=document.title;
   else {
    const nodes=document.querySelectorAll(c.selector);
    if(c.kind==='dom_count') actual=nodes.length;
    else {
     if(nodes.length!==1) return {id:c.id,status:'unknown',reason:'selector_not_unique'};
     const el=nodes[0];
     if(el.type==='password') return {id:c.id,status:'unknown',reason:'private_field'};
     if(c.kind==='dom_text') actual=(el.innerText||'').slice(0,4000);
     if(c.kind==='dom_value') actual=String(el.value||'').slice(0,4000);
     if(c.kind==='dom_checked') actual=!!el.checked;
    }
   }
   const ok=c.kind==='url_contains'?actual.includes(c.expected):actual===c.expected;
   return {id:c.id,status:ok?'passed':'failed',actual};
  } catch(e) {return {id:c.id,status:'unknown',reason:'selector_unavailable'};}
 });
 return {url:location.href,title:document.title,ready_state:document.readyState,
  text:(document.body?.innerText||'').slice(-12000),assertions:results};
} """


async def capture_terminal(browser, spec, step, private=False):
    """Called from browser-use's post-action hook, before Agent.close kills the browser."""
    assertions = [Assertion.model_validate(a).model_dump() for a in (spec.assertions or [])]
    terminal = {"schema_version": "c03.1", "phase": "after_last_action", "step_id": step,
                "status": "unavailable", "records": [], "assertions": [], "private": private}
    if private:
        terminal["reason"] = "privacy_mode"
        terminal["assertions"] = [{"id": a["id"], "status": "unknown", "reason": "privacy_mode"}
                                  for a in assertions]
        return terminal, None
    try:
        page = await asyncio.wait_for(browser.get_current_page(), 5)
        if page is None:
            raise RuntimeError("no_page")
        data = json.loads(await asyncio.wait_for(page.evaluate(_PAGE, [a for a in assertions if a["kind"] != "business"]), 5))
        terminal.update(status="captured", url=redact(data["url"]), assertions=data.pop("assertions"))
        terminal["records"].append(record("terminal_dom", data, spec, step))
    except Exception:
        terminal["reason"] = "terminal_dom_unavailable"
        terminal["assertions"] = [{"id": a["id"], "status": "unknown", "reason": "capture_failed"}
                                  for a in assertions if a["kind"] != "business"]
    for a in assertions:
        if a["kind"] != "business":
            continue
        adapter = BUSINESS_ADAPTERS.get(a["adapter"])
        try:
            if adapter is None:
                raise ValueError("adapter_not_installed")
            # Only identifiers and declared comparison value; no network target or SQL.
            actual = await asyncio.wait_for(adapter(spec, a["id"]), 5)
            check = {"id": a["id"], "status": "unknown" if actual is None else
                     "passed" if actual == a["expected"] else "failed", "source": "business"}
            terminal["records"].append(record("business", {**check, "actual": actual}, spec, step))
        except Exception:
            check = {"id": a["id"], "status": "unknown", "source": "business", "reason": "adapter_unavailable"}
        terminal["assertions"].append(check)
    screenshot = None
    try:
        image = await asyncio.wait_for(browser.take_screenshot(), 5)
        if image:
            raw = image if isinstance(image, bytes) else base64.b64decode(image, validate=True)
            screenshot = base64.b64encode(raw).decode()
            terminal["records"].append(record("terminal_screenshot", {"image_sha256": hashlib.sha256(raw).hexdigest()}, spec, step))
    except Exception:
        pass
    terminal["screenshot_status"] = "captured" if screenshot else "unavailable"
    return redact(terminal), screenshot


def select_evidence(actions, evidence, assertions=None, limit=80):
    """Tail plus relevant earlier steps; bounded strings and explicit omission metadata."""
    total = max(len(actions), len(evidence))
    selected = set(range(max(0, total - min(60, limit)), total))
    terms = [str(a.get("expected", "")) for a in (assertions or []) if a.get("expected") not in (None, "")]
    for i in range(total - 1, -1, -1):
        if len(selected) >= limit:
            break
        if i < len(evidence) and any(t in str(evidence[i]) for t in terms):
            selected.add(i)
    for i in range(total - 1, -1, -1):
        if len(selected) >= limit:
            break
        selected.add(i)
    indices = sorted(selected)
    return {"actions": [str(actions[i])[:2000] for i in indices if i < len(actions)],
            "step_results": [str(evidence[i])[:3000] for i in indices if i < len(evidence) and evidence[i]],
            "selection": {"total_steps": total, "selected_steps": [i + 1 for i in indices],
                          "omitted_steps": total - len(indices), "per_item_char_limit": 3000,
                          "reason": "tail_60_then_assertion_matches_then_recent; bounded_payload"}}


def decision(status, reason, *, evidence_ids=(), assertions=(), method="runtime"):
    return {"schema_version": "c03.1", "status": status, "reason": str(reason)[:500],
            "legacy_status": {"passed": "passed", "assertion_failed": "failed",
                              "execution_error": "error", "insufficient_evidence": "error"}[status],
            "method": method, "evidence_ids": list(evidence_ids), "assertions": list(assertions)}


def deterministic_verdict(terminal, assertions):
    if not terminal or terminal.get("status") != "captured" or terminal.get("phase") != "after_last_action":
        return decision("insufficient_evidence", "TERMINAL_EVIDENCE_UNAVAILABLE")
    records = terminal.get("records", [])
    dom = [r for r in records if r.get("source") == "terminal_dom"]
    if not dom or any(r.get("phase") != "after_last_action" or
                      r.get("step_id") != terminal.get("step_id") or
                      r.get("sha256") != digest(r.get("content")) for r in records):
        return decision("insufficient_evidence", "TERMINAL_PROVENANCE_INVALID")
    if not assertions:
        return None
    checks = terminal.get("assertions", [])
    ids = [a["id"] for a in assertions]
    if len(ids) != len(set(ids)) or set(ids) != {c["id"] for c in checks}:
        return decision("insufficient_evidence", "ASSERTION_EVIDENCE_MISSING", assertions=checks)
    statuses = {c["status"] for c in checks}
    business = {c["status"] for c in checks if c.get("source") == "business"}
    page = {c["status"] for c in checks if c.get("source") != "business"}
    if ("passed" in business and "failed" in page) or ("failed" in business and "passed" in page):
        return decision("insufficient_evidence", "EVIDENCE_CONFLICT", assertions=checks)
    if "failed" in statuses:
        return decision("assertion_failed", "DETERMINISTIC_ASSERTION_FAILED", assertions=checks)
    if statuses != {"passed"}:
        return decision("insufficient_evidence", "REQUIRED_ASSERTION_UNAVAILABLE", assertions=checks)
    return decision("passed", "DETERMINISTIC_ASSERTIONS_PASSED", assertions=checks,
                    evidence_ids=[r["id"] for r in terminal.get("records", [])], method="deterministic")
