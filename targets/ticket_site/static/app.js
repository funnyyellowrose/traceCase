const $ = s => document.querySelector(s);
let user = null, rows = [];
const esc = x => String(x).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path, method='GET', body) {
  const r = await fetch(path, {method, headers:body?{'Content-Type':'application/json'}:{}, body:body?JSON.stringify(body):undefined});
  const v = await r.json(); if (!r.ok) throw Error(v.detail?.code || 'Request failed'); return v;
}
function render() {
  $('#login').hidden = !!user; $('#desk').hidden = !user; $('#logout').hidden = !user;
  $('#identity').textContent = user ? `${user.username} · ${user.role}` : '';
  $('#identity').setAttribute('data-testid', 'identity');
  $('#tickets').innerHTML = rows.map(r => `<article class="ticket"><div class="details"><h3>${esc(r.title)}</h3><small>${esc(r.id)}</small><small>Assigned to ${esc(r.assignee)} · Priority ${esc(r.priority)} · Revision ${r.revision}</small></div><span class="state ${esc(r.state)}">${esc(r.state)}</span>${user?.role==='agent'&&r.state==='assigned'?`<button data-action="resolve" data-ticket="${esc(r.id)}">Resolve Ticket</button>`:''}</article>`).join('');
  document.querySelectorAll('[data-action=resolve]').forEach(b => b.onclick = async () => {
    b.disabled = true; try { const r=rows.find(r=>r.id===b.dataset.ticket); await api(`/api/tickets/${encodeURIComponent(r.id)}/actions`,'POST',{action:'resolve',revision:r.revision,request_key:crypto.randomUUID()}); await load(); } catch(e) { $('#notice').textContent=e.message; b.disabled=false; }
  });
}
async function load() { rows=(await api('/api/tickets?namespace='+encodeURIComponent($('#namespace').value))).items; render(); }
$('#login').onsubmit = async e => { e.preventDefault(); try { await api('/api/login','POST',Object.fromEntries(new FormData(e.target))); user=await api('/api/me'); await load(); $('#notice').textContent=''; } catch(e) { $('#notice').textContent=e.message; } };
$('#refresh').onclick = () => load().catch(e=>$('#notice').textContent=e.message);
$('#logout').onclick = async () => { await api('/api/logout','POST',{}); user=null; rows=[]; render(); };
api('/api/me').then(async v=>{user=v;await load();}).catch(()=>render());
