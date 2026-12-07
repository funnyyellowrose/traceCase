"""Bounded DOM snapshots for the supervised browser (page data is never authority)."""
import hashlib
import json


SNAPSHOT = r"""() => {
  const root = document.querySelector('dialog[open]') || document.body;
  const visible = e => !!(e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden';
  const unique = s => document.querySelectorAll(s).length === 1;
  const selector = e => {
    const parts = [];
    for (let n = e; n && n.nodeType === 1; n = n.parentElement) {
      if (n.id && unique('#' + CSS.escape(n.id))) {
        parts.unshift('#' + CSS.escape(n.id)); break;
      }
      const tag = n.tagName.toLowerCase();
      const siblings = n.parentElement ? [...n.parentElement.children].filter(x => x.tagName === n.tagName) : [n];
      parts.unshift(tag + ':nth-of-type(' + (siblings.indexOf(n) + 1) + ')');
    }
    const s = parts.join(' > ');
    return s.length <= 1000 && unique(s) ? s : null;
  };
  const all = [...root.querySelectorAll('button,input,select,textarea,a[href]')].filter(visible);
  const refs = new Map(), controls = [];
  for (const e of all.slice(0, 60)) {
    const s = selector(e), tag = e.tagName.toLowerCase();
    const sensitive = e.type === 'password' || /password|secret|token|username|email/i.test(
      [e.name, e.id, e.autocomplete].join(' '));
    const row = e.closest('.line-row,tr,[role=row]');
    const label = e.getAttribute('aria-label') || (e.labels?.[0]?.textContent) || e.innerText || '';
    const c = {tag, selector:s, label:label.trim().slice(0,160)};
    if (e.id) c.id = e.id;
    if (e.name) c.name = e.name;
    if (e.type) c.type = e.type;
    if (e.dataset.action) c.data_action = e.dataset.action;
    if (e.dataset.order) c.data_order = e.dataset.order;
    if (s) refs.set(s, e);
    if (row) c.row = selector(row);
    if (e.form) c.form = selector(e.form);
    if (e.disabled) c.disabled = true;
    if (e.required) c.required = true;
    if (e.readOnly) c.readonly = true;
    if ('value' in e && !sensitive && tag !== 'button') c.value = e.value.slice(0,500);
    if (['checkbox','radio'].includes(e.type)) c.checked = e.checked;
    if (e.validity && !e.validity.valid) c.validation = e.validationMessage.slice(0,160);
    if (tag === 'select' && !sensitive) {
      c.options = [...e.options].slice(0,30).map(o => ({value:o.value.slice(0,500),label:o.label.slice(0,160),
        ...(o.disabled ? {disabled:true} : {})}));
      if (e.options.length > 30) c.options_truncated = e.options.length - 30;
    }
    controls.push(c);
  }
  globalThis.__tracecaseSnapshotRefs = refs;
  const text = root.innerText || '';
  return {url:location.href, text:text.slice(0,8000), controls,
    observed_selectors:controls.filter(c => c.selector).map(c => ({selector:c.selector,selector_source:'unique_dom_path'})),
    snapshot_scope:root.tagName.toLowerCase(), controls_truncated:Math.max(0,all.length-60),
    text_truncated:text.length>8000};
}"""


async def snapshot(page):
    result = await page.evaluate(SNAPSHOT)
    form = [{k: c.get(k) for k in ("selector", "value", "checked")} for c in result["controls"]
            if c["tag"] in {"input", "select", "textarea"}]
    result["form_state_sha256"] = hashlib.sha256(json.dumps(form, sort_keys=True).encode()).hexdigest()
    return result


async def control_is_current(page, selector):
    """Reject reused generated paths after re-render/removal; retain legacy CSS support."""
    return await page.evaluate("""s => {
      const refs = globalThis.__tracecaseSnapshotRefs;
      return !refs?.has(s) || (document.querySelectorAll(s).length === 1 && refs.get(s) === document.querySelector(s));
    }""", selector)
