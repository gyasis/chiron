'use strict';
/* Chiron mobile — connects to the LIVE library + server on the user's computer over home wifi.
 * Native (Tauri): offline lessons via import_from_server/list_lessons + the lesson:// protocol.
 * Web (browser): browse + stream + generate against the same server (no native offline). */
const TAURI = !!(window.__TAURI__ && window.__TAURI__.core);
const invoke = TAURI ? window.__TAURI__.core.invoke : null;
const isAndroid = /android/i.test(navigator.userAgent);
const DEFAULT_LIB = 'http://192.168.0.146:8911';
let LIB = localStorage.getItem('chiron.lib') || (location.port === '8911' ? location.origin : DEFAULT_LIB);
const idxUrl = () => LIB + '/library/library.index.json';
const catUrl = () => LIB + '/library/lessons';           // server_lessons(catUrl) + <catUrl>/<file>.chiron
const slugOf = id => id.replace(/\//g, '-');
let LESSONS = [], OFFLINE = {};
// Tags (chiron.json "labels" via the index) + their colours from library.yaml (library.config.json).
// Both are CACHED on the phone so the Library still lists your saved lessons when the computer is off.
let TAGSTYLE = {}, SERVER_DOWN = false;
try { TAGSTYLE = JSON.parse(localStorage.getItem('chiron.tagstyle') || '{}'); } catch (e) {}
const tagSt = t => TAGSTYLE[t] || {};
const hlOf = l => (l.labels || []).map(t => [t, tagSt(t)]).find(([, st]) => st.highlight);
// a saved lesson is STALE when the computer's copy changed after it was saved (e.g. the sans-only font fix)
const isStale = l => { const sl = slugOf(l.id); return !!OFFLINE[sl] && l.bundle && (l.mtime || 0) > (DL_TIME[sl] || 0); };
const tagChips = l => (l.labels || []).map(t => { const st = tagSt(t); return `<span class="ltag" style="--tagc:${st.color || 'var(--accent)'}">${st.icon ? st.icon + ' ' : ''}${esc(t)}</span>`; }).join('');   // slug -> {id,entry} of installed lessons (native)

/* ---------- nav: swipe panes + EDGE DRAWER ---------- */
const pane = document.getElementById('pane');
const drawerEl = document.getElementById('drawer'), scrimEl = document.getElementById('scrim');
const dItems = [...document.querySelectorAll('#drawer .ditem[data-nav]')];
let OPEN_SLUG = null;
function go(i) { pane.scrollTo({ left: i * pane.clientWidth, behavior: 'smooth' }); syncNav(i); }
function syncNav(i) { if (i == null) i = Math.round(pane.scrollLeft / pane.clientWidth);
  dItems.forEach((b, j) => b.classList.toggle('on', j === i)); }
pane.addEventListener('scroll', () => requestAnimationFrame(() => syncNav()), { passive: true });
function drawer(open) { drawerEl.classList.toggle('open', open); scrimEl.classList.toggle('on', open); }
scrimEl.onclick = () => drawer(false);
document.getElementById('ereg').onclick = () => drawer(true);          // TAP the invisible left strip → always opens (no gesture conflict)
dItems.forEach(b => b.onclick = () => { const n = +b.dataset.nav; go(n); drawer(false); if (n === 3) renderActivity(); if (n === 4 && window.ChironX) ChironX.renderCaptures(); });
// SWIPE to open — mid-band ONLY (30–62% height). Top + BOTTOM-LEFT stay free for Android system gestures (back/home).
let _sx = null, _sy = null;
document.body.addEventListener('touchstart', e => { const t = e.touches[0], h = innerHeight;
  if (t.clientX < 26 && t.clientY > h * 0.30 && t.clientY < h * 0.62) { _sx = t.clientX; _sy = t.clientY; } }, { passive: true });
document.body.addEventListener('touchmove', e => { if (_sx === null) return; const t = e.touches[0];
  if (t.clientX - _sx > 34 && Math.abs(t.clientY - _sy) < 44) { drawer(true); _sx = null; } }, { passive: true });
document.body.addEventListener('touchend', () => { _sx = null; });
// Overlays (lesson, Chiedi) sit on a history stack so Android back closes them — see nav.js.
const NAV = ChironNav.overlayStack(window, document);
function closeLesson() { NAV.close('lesson'); }
function toast(m) { const t = document.getElementById('toast'); t.textContent = m; t.classList.add('show'); setTimeout(() => t.classList.remove('show'), 2200); }

/* ---------- theme ---------- */
function paintTheme() { const dark = document.documentElement.getAttribute('data-theme') === 'dark';
  document.getElementById('themebtn').innerHTML = (dark ? '☀️' : '🌙') + ' &nbsp;Theme'; }
document.getElementById('themebtn').onclick = () => {
  const dark = document.documentElement.getAttribute('data-theme') === 'dark', nx = dark ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', nx); try { localStorage.setItem('chiron.theme', nx); } catch (e2) {}
  paintTheme(); drawer(false); ASK.theme(nx); };   // by message, so the Ask conversation is not reloaded away
paintTheme();

/* ---------- library ---------- */
const F = { only: new Set(JSON.parse(localStorage.getItem('chiron.onlyTags') || '[]')), q: '', dom: '', sort: 'domain', view: localStorage.getItem('chiron.view') || 'tiles', hideDom: new Set(), hideSys: new Set() };
try { const H = JSON.parse(localStorage.getItem('chiron.hide') || '{}'); (H.dom || []).forEach(d => F.hideDom.add(d)); (H.sys || []).forEach(s => F.hideSys.add(s)); } catch (e) {}
const saveHide = () => { try { localStorage.setItem('chiron.hide', JSON.stringify({ dom: [...F.hideDom], sys: [...F.hideSys] })); } catch (e) {} };
const DL_TIME = JSON.parse(localStorage.getItem('chiron.dltime') || '{}');   // slug → when it was synced to THIS device
function markSynced(slug) { if (!slug) return; DL_TIME[slug] = Date.now(); try { localStorage.setItem('chiron.dltime', JSON.stringify(DL_TIME)); } catch (e) {} }
const SORTS = [['domain', 'By domain'], ['generated', 'Recently made'], ['synced', 'Recently synced']];
function renderSort() { const el = document.getElementById('sortrow'); if (!el) return;
  const nHidden = F.hideDom.size + F.hideSys.size;
  el.innerHTML = `<div class="chip sm hf ${nFacets() ? 'act' : ''}" id="ffbtn" title="Filtri: CEFR, formato, fonte, argomento">☷ Filtri${nFacets() ? ' ' + nFacets() : ''}</div>`   // first: always on screen
    + '<span class="sortlab">Sort</span>'
    + SORTS.map(([v, l]) => `<div class="chip sm ${F.sort === v ? 'on' : ''}" data-s="${v}">${l}</div>`).join('')
    + '<span class="ctrlsp"></span>'
    + `<div class="chip vt ${F.view === 'tiles' ? 'on' : ''}" data-view="tiles" title="Tiles">▦</div>`
    + `<div class="chip vt ${F.view === 'index' ? 'on' : ''}" data-view="index" title="List">☰</div>`
    + `<div class="chip sm hf ${nHidden ? 'act' : ''}" id="hfbtn" title="Hide domains / systems">⚑${nHidden ? ' ' + nHidden : ''}</div>`;
  el.querySelectorAll('[data-s]').forEach(c => c.onclick = () => { F.sort = c.dataset.s; renderSort(); renderRows(); });
  el.querySelectorAll('[data-view]').forEach(c => c.onclick = () => { F.view = c.dataset.view; localStorage.setItem('chiron.view', F.view); renderSort(); renderRows(); });
  el.querySelector('#ffbtn').onclick = () => { FACET_OPEN = !FACET_OPEN; renderFacetPanel(); };
  const hf = el.querySelector('#hfbtn'); if (hf) hf.onclick = () => { HIDE_OPEN = !HIDE_OPEN; renderHidePanel(); };
}
let HIDE_OPEN = false;
function renderHidePanel() {
  const el = document.getElementById('hidepanel'); if (!el) return;
  el.style.display = HIDE_OPEN ? '' : 'none';
  if (!HIDE_OPEN) { el.innerHTML = ''; return; }
  const doms = [['medicine', 'Medicine'], ['medical-italian', 'Med-Italian'], ['language-it', 'Italian'], ['video-it', 'Italian · Video']].filter(([d]) => LESSONS.some(l => l.domain === d));
  const systems = [...new Set(LESSONS.map(l => l.system).filter(Boolean))].map(s => [s, LESSONS.filter(l => l.system === s).length]).sort((a, b) => b[1] - a[1]);
  let h = `<div class="hgh">Domain <span class="un ${F.hideDom.size ? '' : 'dim'}" data-un="dom">Unhide all</span></div><div class="hwrap">`;
  h += doms.map(([d, l]) => `<div class="hchip ${F.hideDom.has(d) ? 'off' : 'on'}" data-hd="${d}"><span class="bx"></span><span class="hn">${l}</span></div>`).join('') + `</div>`;
  h += `<div class="hgh">System <span class="un ${F.hideSys.size ? '' : 'dim'}" data-un="sys">Unhide all</span></div><div class="hwrap">`;
  h += systems.map(([s, n]) => `<div class="hchip ${F.hideSys.has(s) ? 'off' : 'on'}" data-hs="${esc(s)}"><span class="bx"></span><span class="hn">${esc(s)} <span style="opacity:.55">${n}</span></span></div>`).join('') + `</div>`;
  el.innerHTML = h;
  const refresh = () => { saveHide(); renderHidePanel(); renderSort(); renderRows(); };
  el.querySelectorAll('[data-hd]').forEach(c => c.onclick = () => { const d = c.dataset.hd; F.hideDom.has(d) ? F.hideDom.delete(d) : F.hideDom.add(d); refresh(); });
  el.querySelectorAll('[data-hs]').forEach(c => c.onclick = () => { const s = c.dataset.hs; F.hideSys.has(s) ? F.hideSys.delete(s) : F.hideSys.add(s); refresh(); });
  el.querySelectorAll('[data-un]').forEach(b => b.onclick = () => { (b.dataset.un === 'dom' ? F.hideDom : F.hideSys).clear(); refresh(); });
}
function sortLessons(arr) { const a = [...arr];
  if (F.sort === 'generated') a.sort((x, y) => (y.mtime || 0) - (x.mtime || 0));                                   // newest lesson.html first
  else if (F.sort === 'synced') a.sort((x, y) => ((DL_TIME[slugOf(y.id)] || 0) - (DL_TIME[slugOf(x.id)] || 0)) || (y.mtime || 0) - (x.mtime || 0));  // most-recently downloaded first
  else a.sort((x, y) => (x.domain || '').localeCompare(y.domain || '') || (x.title || '').localeCompare(y.title || ''));  // by domain, then title
  return a; }
const DOMS = [['', 'All'], ['medicine', 'Medicine'], ['medical-italian', 'Med-Italian'], ['language-it', 'Italian'], ['video-it', 'Italian · Video']];
function domCls(d) { return d === 'medicine' ? 'm' : d === 'medical-italian' ? 'mi' : 'l'; }
function renderChips() {
  document.getElementById('chips').innerHTML = DOMS.map(([v, l]) =>
    `<div class="chip ${F.dom === v ? 'on' : ''}" data-d="${v}">${l}</div>`).join('');
  document.querySelectorAll('#chips .chip').forEach(c => c.onclick = () => { F.dom = c.dataset.d; renderChips(); renderRows(); });
}
function renderFocus() {   // one chip per tag marked toggle:true — like the Library sidebar's Focus switches
  const el = document.getElementById('focus'); if (!el) return;
  const tags = Object.entries(TAGSTYLE).filter(([t, st]) => st.toggle && LESSONS.some(l => (l.labels || []).includes(t)));
  const nssm = LESSONS.filter(isSSM).length;
  el.style.display = tags.length || nssm ? '' : 'none';
  el.innerHTML = (nssm ? `<div class="chip fx ${F.showSSM ? 'on' : ''}" style="--hlc:var(--accent)" id="ssmchip" title="${F.showSSM ? 'Nascondi' : 'Mostra'} le ${nssm} domande d'esame SSM">🎯 SSM ${nssm}</div>` : '') + tags.map(([t, st]) => `<div class="chip fx ${F.only.has(t) ? 'on' : ''}" style="--hlc:${st.color || 'var(--accent)'}" data-t="${esc(t)}">${st.icon ? st.icon + ' ' : ''}${esc(t)} ${LESSONS.filter(l => (l.labels || []).includes(t)).length}</div>`).join('');
  const sc = el.querySelector('#ssmchip'); if (sc) sc.onclick = () => { F.showSSM = !F.showSSM;
    try { localStorage.setItem('chiron.showSSM', JSON.stringify(F.showSSM)); } catch (e) {} renderFocus(); renderFacetPanel(); renderRows(); };
  el.querySelectorAll('[data-t]').forEach(c => c.onclick = () => { const t = c.dataset.t; F.only.has(t) ? F.only.delete(t) : F.only.add(t);
    localStorage.setItem('chiron.onlyTags', JSON.stringify([...F.only])); renderFocus(); renderRows(); });
}
/* ---------- facet filters: the web library's pill facets (CEFR, Format, Source, Subject), same fields + semantics ----------
 * Only fields that exist in library.index.json. Within a facet any selected value matches, across facets all must.
 * SSM exam questions default OUT (they bury the curated subjects); the switch shares the web page's key chiron.showSSM. */
const FACETS = [['lang_level', 'CEFR', 'level'], ['format', 'Format', 'format'], ['source', 'Source', 'source'], ['subject', 'Subject', 'subject']];
const isSSM = l => l.source === 'ssm';
F.facets = {}; FACETS.forEach(([k]) => F.facets[k] = new Set());
try { const P = JSON.parse(localStorage.getItem('chiron.pfacets') || '{}'); FACETS.forEach(([k]) => (P[k] || []).forEach(v => F.facets[k].add(v))); } catch (e) {}
try { F.showSSM = JSON.parse(localStorage.getItem('chiron.showSSM') || 'false') === true; } catch (e) { F.showSSM = false; }
const saveFacets = () => { try { localStorage.setItem('chiron.pfacets', JSON.stringify(Object.fromEntries(FACETS.map(([k]) => [k, [...F.facets[k]]])))); } catch (e) {} };
const nFacets = () => FACETS.reduce((n, [k]) => n + F.facets[k].size, 0);
let SOURCES = {}; try { SOURCES = JSON.parse(localStorage.getItem('chiron.sources') || '{}'); } catch (e) {}
const FACET_ORDER = { lang_level: ['A1', 'A2', 'B1', 'B2', 'C1', 'C2'], format: ['Course', 'Passage', 'Pimsleur'] };
const visLessons = () => LESSONS.filter(l => F.showSSM || !isSSM(l));   // counts, like the web page, ignore the other filters but not SSM
const facetVals = (k, fld) => { const c = {};
  visLessons().forEach(l => [].concat(l[fld] || []).forEach(v => { if (v) c[v] = (c[v] || 0) + 1; }));
  const ord = FACET_ORDER[k] || [];
  return Object.entries(c).sort((a, b) => { const ia = ord.indexOf(a[0]), ib = ord.indexOf(b[0]);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || b[1] - a[1] || a[0].localeCompare(b[0]); }); };
const facetLabel = (k, v) => k === 'source' ? ((SOURCES[v] && SOURCES[v].label) || v[0].toUpperCase() + v.slice(1)) : v;
let FACET_OPEN = false; const FACET_GRP = new Set();   // panel open? · which groups are expanded
function renderFacetPanel() {
  const el = document.getElementById('facetpanel'); if (!el) return;
  el.style.display = FACET_OPEN ? '' : 'none';
  if (!FACET_OPEN) { el.innerHTML = ''; return; }
  let h = `<div class="hgh">Filtri <span class="un ${nFacets() ? '' : 'dim'}" data-fclr="1">Azzera</span></div>`, any = false;
  for (const [k, lab, fld] of FACETS) { const vals = facetVals(k, fld); if (!vals.length) continue; any = true;
    const sel = F.facets[k].size, open = FACET_GRP.has(k);
    h += `<div class="fgh" data-fg="${k}"><span>${lab}${sel ? ` <b>${sel}</b>` : ''}</span><span class="fc">${open ? '▾' : '▸'}</span></div>`;
    if (open) h += `<div class="hwrap fw">${vals.map(([v, n]) => `<div class="fpill ${F.facets[k].has(v) ? 'on' : ''}" data-fk="${k}" data-fv="${esc(v)}">${esc(facetLabel(k, v))}<span class="ct">${n}</span></div>`).join('')}</div>`;
  }
  if (!any) h += '<div class="fhint">Nessun filtro disponibile.</div>';
  el.innerHTML = h;
  const refresh = () => { saveFacets(); renderFacetPanel(); renderSort(); renderRows(); };
  el.querySelectorAll('[data-fg]').forEach(b => b.onclick = () => { const k = b.dataset.fg; FACET_GRP.has(k) ? FACET_GRP.delete(k) : FACET_GRP.add(k); renderFacetPanel(); });
  el.querySelectorAll('[data-fk]').forEach(b => b.onclick = () => { const set = F.facets[b.dataset.fk], v = b.dataset.fv; set.has(v) ? set.delete(v) : set.add(v); refresh(); });
  el.querySelector('[data-fclr]').onclick = () => { FACETS.forEach(([k]) => F.facets[k].clear()); refresh(); };
}
/* Search: accent- and case-free, every typed word must appear somewhere (any order); a word of 4+ letters also
 * matches a word one letter off ("centra" finds "centro"). A typed search looks across every lesson. */
const norm = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
function oneOff(a, b) {   // edit distance <= 1
  if (a === b) return true;
  const la = a.length, lb = b.length; if (Math.abs(la - lb) > 1) return false;
  let i = 0, j = 0, d = 0;
  while (i < la && j < lb) { if (a[i] === b[j]) { i++; j++; continue; } if (++d > 1) return false;
    if (la > lb) i++; else if (lb > la) j++; else { i++; j++; } }
  return d + (la - i) + (lb - j) <= 1;
}
function searchHit(l, q) {
  const hay = norm([l.title, l.system, l.subject, l.topic, (l.labels || []).join(' '), l.id, l.domain].join(' '));
  const words = hay.split(/[^a-z0-9]+/).filter(Boolean);
  return norm(q).split(/[^a-z0-9]+/).filter(Boolean).every(t =>
    hay.includes(t) || (t.length >= 4 && words.some(w => oneOff(t, w.slice(0, t.length + 1)) || oneOff(t, w))));
}
const dispTitle = t => String(t || '').replace(/^Chiron\s*·\s*/, '');
function match(l) {
  if (SERVER_DOWN && !OFFLINE[slugOf(l.id)]) return false;  // computer unreachable: only what is ON the phone opens
  if (isSSM(l) && !F.showSSM) return false;                  // SSM exam questions are OUT by default, like the web library
  const q = (F.q || '').trim();
  if (!q && F.only.size && !(l.labels || []).some(t => F.only.has(t))) return false;   // focus chips narrow browsing only
  if (F.hideDom.has(l.domain)) return false;                 // hide-filters win, incl. over search
  if (l.system && F.hideSys.has(l.system)) return false;
  if (!q && F.dom && l.domain !== F.dom) return false;      // a typed search looks in every domain
  for (const [k, , fld] of FACETS) { const set = F.facets[k]; if (!set.size) continue;   // across facets AND, within one OR
    const v = l[fld]; if (Array.isArray(v) ? !v.some(x => set.has(x)) : !(v && set.has(v))) return false; }
  return !q || searchHit(l, q);
}
function lessonAction(l) {   // shared by the list (Index) rows and the Tiles cards
  const slug = slugOf(l.id), off = !!OFFLINE[slug];
  if (window.ChironX && ChironX.selMode) { const sa = ChironX.selAction(l); if (sa) return sa; }   // select mode (batch generate / bake)
  if (!l.ready) { const gs = l.subject || l.system || l.topic || l.title, aj = activeFor(gs);
    return aj ? `<span class="btn spin" data-recon="${aj.id}"><span class="spinc"></span>Generating</span>`
              : `<span class="btn gen" data-gen="${esc(gs)}" data-dom="${l.domain}">✦ Generate</span>`; }
  if (l.status === 'staged') return `<span class="btn acc" data-acc="${slug}">✓ Accept</span>`;
  if (off) return `<span class="btn" data-open="${slug}">Open →</span>`;
  if (l.bundle) return `<span class="btn dl" data-dl="${slug}">⬇ ${l.sizeMB || ''}${l.sizeMB ? 'MB' : 'Get'}</span>`;
  return `<span class="btn" data-open="${slug}">Open →</span>`;
}
function rowHtml(l) {   // Index view — dense one-line rows
  const off = !!OFFLINE[slugOf(l.id)];
  const cat = l.system ? `<span class="tag ${domCls(l.domain)}">${l.system}</span>` : l.topic ? `<span class="tag l">${l.topic}</span>` : '';
  const lvl = l.level ? `<span class="tag">${l.level}</span>` : '';
  const hl = hlOf(l);
  return `<div class="row ${domCls(l.domain)}${hl ? ' hl' : ''}"${hl ? ` style="--hlc:${hl[1].color}"` : ''}><div class="edge"></div>
    <div class="body"><div class="t">${esc(dispTitle(l.title))}</div>
      <div class="meta">${l.status === 'staged' ? '<span class="tag rev">🟡 REVIEW</span>' : ''}<span class="tag ${domCls(l.domain)}">${l.domain}</span>${cat}${lvl}${l.clips ? `<span class="clip">▸${l.clips}${off ? ' · ✓' : ''}</span>` : ''}</div>${tagChips(l)}</div>
    <div class="act">${lessonAction(l)}</div></div>`;
}
function tileHtml(l) {   // Tiles view — 2-up cards
  const off = !!OFFLINE[slugOf(l.id)];
  const sub = l.subject || l.system || l.topic || (l.level ? 'Livello ' + l.level : '') || '';
  const hl = hlOf(l);
  return `<div class="tcard ${domCls(l.domain)}${l.ready ? '' : ' q'}${hl ? ' hl' : ''}"${hl ? ` style="--hlc:${hl[1].color}"` : ''}><div class="tstrip"></div>
    <div class="tbd"><div class="tt">${esc(dispTitle(l.title))}</div><div class="tsub">${esc(sub)}</div>${tagChips(l)}${l.status === 'staged' ? '<span class="tag rev">🟡 REVIEW</span>' : ''}</div>
    <div class="tft"><span class="tag ${domCls(l.domain)}">${esc(l.domain)}</span>${l.clips ? `<span class="clip">▸${l.clips}${off ? ' ✓' : ''}</span>` : ''}${lessonAction(l)}</div></div>`;
}
function group(arr) { return F.view === 'tiles' ? `<div class="tgrid">${arr.map(tileHtml).join('')}</div>` : arr.map(rowHtml).join(''); }
function esc(s) { return String(s == null ? '' : s).replace(/"/g, '&quot;').replace(/</g, '&lt;'); }
/* ---- generation status: poll active jobs, show spinners, tap to reconnect ---- */
let ACTIVE = [], ACTIVE_SIG = '';
// Name a job shows: its title, else a prettified slug; a subject equal to the slug or a question id is never shown.
function prettySlug(slug) {
  let w = String(slug || '').replace(/^chiron-/, '').split('-').filter(Boolean);
  if (w.length > 1 && /^(ssm|ward|italian|pimsleur)$/.test(w[0])) w = w.slice(1);
  if (w.length > 1 && /^(systematic|atlas|primer|amboss)$/.test(w[w.length - 1])) w = w.slice(0, -1);
  const s = w.join(' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
}
function jobName(j) {
  if (j && j.title) return j.title;
  const subj = j && j.subject;
  if (subj && subj !== j.slug && !/^chiron-/.test(subj) && !/^ssm\d{4}_\d+$/i.test(subj)) return subj;
  return prettySlug((j && (j.slug || j.id)) || '') || 'lesson';
}
function activeFor(subject) { const s = (subject || '').toLowerCase().trim(); return s && ACTIVE.find(j => (j.subject || '').toLowerCase().trim() === s); }
async function pollActive() {
  try {
    const d = await (await fetch(LIB + '/jobs')).json();
    const a = (d.jobs || []).filter(j => j.status === 'queued' || j.status === 'running');
    const sig = a.map(j => j.id + j.status + (j.phase || '')).join(',');
    if (sig !== ACTIVE_SIG) { ACTIVE = a; ACTIVE_SIG = sig; renderRows(); }
  } catch (e) {}
}
async function quickGen(subject, dom) {   // queue a lesson straight from a library row — never cancels others
  try {
    const r = await (await fetch(LIB + '/generate', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ domain: dom || 'medicine', subject, depth: null, stage: 'all' }) })).json();
    if (r.job_id) { toast('Queued: ' + subject); pollActive(); } else toast('Queue failed');
  } catch (e) { toast('Queue failed — library reachable?'); }
}
function reconnect(job) { if (!job) return; go(1); showProg({ slug: job.slug, depth: job.depth }); poll(job.id); }
function renderRows() {
  const list = LESSONS.filter(match);
  const staged = sortLessons(list.filter(l => l.ready && l.status === 'staged'));
  const ready = sortLessons(list.filter(l => l.ready && l.status !== 'staged'));
  const queued = list.filter(l => !l.ready);
  const q = (F.q || '').trim();
  const hdr = (i, t, n, note) => `<div class="sec">${i} ${t} <span class="ct">${n}</span><span class="note">${note}</span></div>`;
  let h = '';
  if (ACTIVE.length) h += `<div class="sec">⏳ Generating <span class="ct">${ACTIVE.length}</span><span class="note">tap to watch</span></div>` +
    ACTIVE.map(j => `<div class="genrow" data-recon="${j.id}"><span class="spinc"></span><div class="gi"><b>${esc(jobName(j))}</b><small>${j.status === 'queued' ? 'queued…' : (j.phase || 'generating') + '…'}</small></div><span class="chev">›</span></div>`).join('');
  const stale = TAURI && !SERVER_DOWN ? LESSONS.filter(l => l.ready && isStale(l)) : [];
  if (stale.length) h += `<div class="saveall" id="updsaved">⟳ Update ${stale.length} saved lesson${stale.length > 1 ? 's' : ''} — newer version on your computer</div>`;
  if (F.only.size && TAURI && !SERVER_DOWN) {   // one tap: put every lesson of the focused tag(s) on the phone
    const todo = list.filter(l => l.ready && l.bundle && !OFFLINE[slugOf(l.id)]);
    const st = tagSt([...F.only][0]);
    h += todo.length ? `<div class="saveall" style="--hlc:${st.color || 'var(--accent)'}" id="saveall">⬇ Save all ${todo.length} to this phone (${Math.round(todo.reduce((a, l) => a + (l.sizeMB || 0), 0))} MB)</div>`
                     : `<div class="offbanner">✓ Every ${[...F.only].join(' + ')} lesson that can be saved is on this phone.</div>`;
  }
  if (q && (F.dom || F.only.size)) h += `<div class="offbanner">🔎 ${list.length} match${list.length === 1 ? '' : 'es'} for “${esc(q)}” across all lessons — chips are paused while you search.</div>`;
  if (staged.length) { h += `<div class="reviewband">🟡 Needs Review — ${staged.length} generated, not yet published.</div>` + group(staged); }
  if (ready.length) { const dl = ready.filter(l => l.bundle).length; h += hdr('📚', 'Available', ready.length, dl ? dl + ' downloadable' : 'open to study') + group(ready); }
  if (queued.length) h += hdr('○', 'To generate', queued.length, 'tap Generate') + group(queued.slice(0, 400));
  document.getElementById('rows').innerHTML = h || `<div class="empty">No lessons match${F.hideDom.size || F.hideSys.size ? ' — some domains/systems are hidden (tap ⚑ to unhide)' : ''}${nFacets() ? ' — filtri attivi (☷ Filtri › Azzera)' : ''}${!F.showSSM && LESSONS.some(isSSM) ? ' — domande SSM nascoste (🎯)' : ''}.</div>`;
  const sa = document.getElementById('saveall'); if (sa) sa.onclick = saveAll;
  const us = document.getElementById('updsaved'); if (us) us.onclick = updateSaved;
  document.querySelectorAll('#rows [data-open]').forEach(e => e.onclick = ev => { ev.stopPropagation(); openLesson(e.dataset.open); });
  document.querySelectorAll('#rows [data-dl]').forEach(e => e.onclick = ev => { ev.stopPropagation(); download(e.dataset.dl); });
  document.querySelectorAll('#rows [data-acc]').forEach(e => e.onclick = ev => { ev.stopPropagation(); accept(e.dataset.acc); });
  document.querySelectorAll('#rows [data-gen]').forEach(e => e.onclick = ev => { ev.stopPropagation(); quickGen(e.dataset.gen, e.dataset.dom); });
  document.querySelectorAll('#rows [data-recon]').forEach(e => e.onclick = ev => { ev.stopPropagation(); reconnect(ACTIVE.find(j => j.id === e.dataset.recon)); });
  if (window.ChironX) ChironX.afterRows();
}
document.getElementById('q').oninput = e => { F.q = e.target.value; renderRows(); };

/* ---------- Activity: persistent cross-source job journal (survives app close) ---------- */
const PHASES = [['grounding', 'Grounding'], ['planning', 'Planning'], ['writing', 'Writing'], ['assembling', 'Assembling'], ['baking', 'Baking audio'], ['ready', 'Ready']];
function fmtDur(s) { if (s == null) return ''; s = Math.round(s); if (s < 60) return s + 's'; const m = Math.floor(s / 60); return m + 'm' + (s % 60 ? ' ' + (s % 60) + 's' : ''); }
function relTime(iso) { if (!iso) return ''; const t = Date.parse(iso); if (!t) return ''; const d = (Date.now() - t) / 1000;
  if (d < 60) return 'just now'; if (d < 3600) return Math.floor(d / 60) + 'm ago'; if (d < 86400) return Math.floor(d / 3600) + 'h ago'; return Math.floor(d / 86400) + 'd ago'; }
function actCard(j) {
  const src = j.source || (j.external ? 'External' : 'App'), srcCls = (j.external || (j.source && j.source !== 'App')) ? 'ext' : 'app';
  const live = j.status === 'queued' || j.status === 'running' || j.status === 'baking';
  const ci = PHASES.findIndex(([p]) => p === j.phase);
  const curIdx = (j.status === 'ready' || j.status === 'published') ? PHASES.length : (ci < 0 ? 0 : ci);
  if (live) {
    const bars = PHASES.map((_, i) => `<i class="${i < curIdx ? 'done' : i === curIdx ? 'now' : ''}"></i>`).join('');
    const phaseLabel = (PHASES[curIdx] || ['', 'Working'])[1];
    const eta = j.eta_seconds != null ? `<span class="eta">~${fmtDur(j.eta_seconds)} left</span>` : '';
    return `<div class="acard live tapp"><div class="ah"><span class="sp"></span><span class="at">${esc(jobName(j))}</span><span class="atime">${fmtDur(j.elapsed_seconds)}</span></div>
      <div class="asub"><span class="src ${srcCls}">${esc(src)}</span>${j.chain ? `<span>${esc(j.chain)}</span>` : ''}${j.depth ? `<span>· ${esc(j.depth)}</span>` : ''}</div>
      <div class="prog">${bars}</div><div class="plabel"><span>${phaseLabel}…</span>${eta}</div></div>`;
  }
  const ok = j.status === 'ready' || j.status === 'published';
  const staged = j.status === 'ready';        // generated, not yet accepted → Preview + Accept
  // actions: failed → Retry · staged → Preview + Accept · accepted(published) → Open
  let acts = '';
  if (j.status === 'error') acts = `<button class="abtn retry">↻ Retry</button>`;
  else if (staged && j.slug) acts = `<button class="abtn ghost preview">👁 Preview</button><button class="abtn accept">✓ Accept & keep</button>`;
  else if (j.status === 'published' && j.slug) acts = `<button class="abtn ghost open">Open →</button>`;
  return `<div class="acard"><div class="ah"><span class="ico ${ok ? 'ok' : 'err'}">${ok ? '✓' : '✕'}</span><span class="at">${esc(jobName(j))}</span><span class="atime">${relTime(j.finished || j.created)}</span></div>
    <div class="asub"><span class="src ${srcCls}">${esc(src)}</span>${j.chain ? `<span>${esc(j.chain)}</span>` : ''}${j.elapsed_seconds != null ? `<span>· took ${fmtDur(j.elapsed_seconds)}</span>` : ''}${staged ? '<span style="color:var(--review)">· needs review</span>' : j.status === 'error' ? '<span style="color:#dc2626">· failed</span>' : ''}</div>
    ${acts ? `<div class="aacts">${acts}</div>` : ''}</div>`;
}
async function retryJob(j) { try { const r = await (await fetch(LIB + '/retry/' + j.id, { method: 'POST' })).json();
  if (r.job_id) { toast('Retrying: ' + jobName(j)); pollActive(); renderActivity(); } else toast(r.detail || 'Retry failed'); }
  catch (e) { toast('Retry failed — library reachable?'); } }
async function acceptJob(j) { const ref = j.slug || j.id; try { const r = await (await fetch(LIB + '/accept/' + ref, { method: 'POST' })).json();
  if (r.ok) { toast('Kept in your library ✓'); loadLibrary(); renderActivity(); } else toast('Accept failed'); } catch (e) { toast('Accept failed'); } }
let ACT_BUSY = false;
async function renderActivity() {
  const body = document.getElementById('act-body'); if (!body || ACT_BUSY) return; ACT_BUSY = true;
  try {
    const d = await (await fetch(LIB + '/activity?limit=80')).json();
    const c = d.counts || { active: 0, done: 0, error: 0 };
    let h = `<div class="actsum"><div class="pill2 live"><b>${c.active}</b><span>active</span></div><div class="pill2 ok"><b>${c.done}</b><span>completed</span></div><div class="pill2 err"><b>${c.error}</b><span>failed</span></div></div>`;
    if (d.active.length) h += `<div class="acthead">Now running</div>` + d.active.map(actCard).join('');
    if (d.history.length) h += `<div class="acthead">History</div>` + d.history.map(actCard).join('');
    if (!d.active.length && !d.history.length) h += `<div class="empty">No lessons generated yet — start one from Generate. Anything you kick off will show here, even if you close the app.</div>`;
    body.innerHTML = h;
    const all = [...d.active, ...d.history];
    body.querySelectorAll('.acard').forEach((el, i) => { const j = all[i]; if (!j) return;
      if (j.status === 'queued' || j.status === 'running' || j.status === 'baking') el.onclick = () => reconnect(j);
      const on = (sel, fn) => { const b = el.querySelector(sel); if (b) b.onclick = ev => { ev.stopPropagation(); fn(); }; };
      on('.retry', () => retryJob(j));
      on('.preview', () => openLesson(j.slug));
      on('.open', () => openLesson(j.slug));
      on('.accept', () => acceptJob(j)); });
    if (window.ChironX) ChironX.afterActivity(d, body, all);
    const sub = document.getElementById('act-sub'); if (sub) sub.textContent = `${c.active} live · ${c.done} done · ${c.error} failed`;
  } catch (e) { body.innerHTML = `<div class="empty">Can't reach your library for activity.<br>Is the computer running Chiron on the same wifi?</div>`; }
  ACT_BUSY = false;
}
function curPane() { return Math.round(pane.scrollLeft / pane.clientWidth); }
// The server answers with an ETag and 'no-cache', so a plain fetch revalidates and gets a 304 when
// nothing changed. The time limit covers only the wait for response headers: a slow link that is
// still delivering the body is not cut off.
async function fetchHeaders(url, ms) {
  const ac = new AbortController(), t = setTimeout(() => ac.abort(), ms);
  try { return await fetch(url, { cache: 'no-cache', signal: ac.signal }); }
  catch (e) { throw ac.signal.aborted ? new Error('no answer in ' + (ms / 1000) + ' s') : e; }
  finally { clearTimeout(t); }
}
async function loadLibrary() {
  let why = '';
  try {
    let d = null;
    for (const wait of [0, 1500, 4000]) {      // a dropped first request (network still waking) must not strand the phone offline
      if (wait) await new Promise(r => setTimeout(r, wait));
      try { const r = await fetchHeaders(idxUrl(), 8000); if (!r.ok) throw new Error('HTTP ' + r.status); d = await r.json(); break; }
      catch (e) { why = String(e && e.message || e); }
    }
    if (!d) throw new Error(why);
    LESSONS = d.lessons || []; SERVER_DOWN = false;
    try { localStorage.setItem('chiron.idx', JSON.stringify(LESSONS.filter(l => l.ready))); } catch (e) {}
    try { const c = await (await fetchHeaders(LIB + '/library/library.config.json', 8000)).json();
      TAGSTYLE = (c.facets && c.facets.tags && c.facets.tags.styles) || {}; localStorage.setItem('chiron.tagstyle', JSON.stringify(TAGSTYLE));
      SOURCES = c.sources || {}; localStorage.setItem('chiron.sources', JSON.stringify(SOURCES)); } catch (e) {}
    document.getElementById('offbanner').style.display = 'none';
    renderChips(); renderFocus(); renderSort(); renderFacetPanel(); renderRows(); refreshSync();
  } catch (e) {
    why = why || String(e && e.message || e);    // a render error lands here too: show it rather than blame the network
    // Computer off / power cut: fall back to the last library this phone saw, showing only lessons saved on it.
    let cached = []; try { cached = JSON.parse(localStorage.getItem('chiron.idx') || '[]'); } catch (e2) {}
    if (TAURI && cached.length) {
      LESSONS = cached; SERVER_DOWN = true;
      await refreshOffline();
      const b = document.getElementById('offbanner'); b.style.display = '';
      b.innerHTML = `⚡ Your computer isn't reachable — showing the <b>${Object.keys(OFFLINE).length}</b> lessons saved on this phone. They work fully offline. Pull down to retry.<br><small>${esc(LIB)} · ${esc(why || 'no answer')}</small>`;
      renderChips(); renderFocus(); renderSort(); renderFacetPanel(); renderRows();
      document.getElementById('syncedtag').textContent = 'offline';
      return;
    }
    document.getElementById('rows').innerHTML = `<div class="empty">Can't reach your library at<br><b>${LIB}</b><br><br>Make sure the computer running Chiron is on, on the same wifi. Set the address in the Offline tab.</div>`;
    document.getElementById('syncedtag').textContent = 'offline';
  }
}

/* ---------- open a lesson (offline lesson:// when installed, else stream from the box) ---------- */
// Lessons STREAM from the library computer by default (always current, and the server injects the tutor);
// a saved offline copy is only the fallback when the computer is unreachable. Reachability is probed with a
// ~2 s HEAD and cached for 60 s.
let REACH = { ok: null, ts: 0 };
async function libReachable() {
  if (REACH.ok !== null && Date.now() - REACH.ts < 60000) return REACH.ok;
  const ac = new AbortController(), t = setTimeout(() => ac.abort(), 2000);
  let ok = false;
  try { const r = await fetch(LIB + '/ask/', { method: 'HEAD', signal: ac.signal }); ok = r.ok; }   // a tiny static route served by both :8911 and the hub
  catch (e) { console.warn('chiron: library unreachable, using offline copies', LIB, e && e.name); }
  clearTimeout(t); REACH = { ok, ts: Date.now() }; return ok;
}
function offlineSrc(slug) { const o = OFFLINE[slug]; const base = isAndroid ? 'http://lesson.localhost/' : 'lesson://localhost/'; return base + o.id + '/' + o.entry; }
// ?inapp=1 tells the in-lesson web tutor to stay hidden: the app has its own tutor panel.
function lessonSrc(l, slug, up, hash) { return ((up || !OFFLINE[slug]) ? LIB + '/lessons/' + l.id + '/lesson.html?inapp=1' : offlineSrc(slug)) + (hash || ''); }
async function openLesson(slug, hash, rawId) {   // hash: e.g. '#t=42' from an Ask citation; rawId: the nested library id, if known
  const l = LESSONS.find(x => slugOf(x.id) === slug) || { id: rawId || slug, title: slug, clips: 0 };
  // A saved copy that matches the computer's copy opens from the phone at once. Only a lesson with no
  // saved copy, or a stale one, waits on the reachability probe and streams.
  const fresh = !!OFFLINE[slug] && !isStale(l);
  const up = fresh ? false : await libReachable();
  const streaming = up || !OFFLINE[slug];
  document.getElementById('l-title').textContent = l.title.replace(/^Chiron\s*·\s*/, '');
  const tag = document.getElementById('l-mode');
  tag.textContent = streaming ? '▶ in streaming' : '📥 offline'; tag.className = 'lmode ' + (streaming ? 'st' : 'off'); tag.style.display = '';
  ChironNav.loadFrame(document, 'l-frame', lessonSrc(l, slug, up, hash));
  document.getElementById('pl-cover').textContent = l.title.replace(/^Chiron\s*·\s*/, '');
  const r = document.getElementById('l-resume'); const pos = localStorage.getItem('chiron.pos.' + slug);
  r.style.display = pos ? '' : 'none'; if (pos) r.innerHTML = '↩ Continue where you left off';
  localStorage.setItem('chiron.pos.' + slug, '1');
  OPEN_SLUG = slug; setMode('read');
  if (window.ChironPlay && ChironPlay.load) ChironPlay.load({ slug, title: l.title.replace(/^Chiron\s*·\s*/, ''), sub: l.system || l.topic || '', pageUrl: lessonSrc(l, slug, up, '') });
  // "save offline" stays available whenever there is no saved copy (a saved copy is the fallback, not the default)
  document.getElementById('l-save').style.display = OFFLINE[slug] ? 'none' : '';
  NAV.open('lesson');
}
function setMode(m) {
  document.getElementById('mread').style.display = m === 'read' ? '' : 'none';
  document.getElementById('mplay').style.display = m === 'play' ? '' : 'none';
  document.getElementById('m-read').classList.toggle('mon', m === 'read');
  document.getElementById('m-play').classList.toggle('mon', m === 'play');
}
document.getElementById('l-save').onclick = () => { if (OPEN_SLUG) download(OPEN_SLUG); };   // cache the streaming lesson for offline

/* ---------- download / sync from the live library (native) ---------- */
async function download(slug) {
  if (!TAURI) { openLesson(slug); return; }   // web: just stream
  toast('Downloading…');
  try {
    const l = await invoke('import_from_server', { url: catUrl(), file: slug + '.chiron' });
    OFFLINE[slug] = { id: l.id, entry: l.entry }; markSynced(slug); renderRows(); refreshOffline(); toast('Saved offline ✓');
  } catch (e) { toast('Download failed'); }
}
async function saveAll() {   // download every bundled lesson of the focused tag(s), one at a time
  const todo = LESSONS.filter(match).filter(l => l.ready && l.bundle && !OFFLINE[slugOf(l.id)]);
  let n = 0;
  for (const l of todo) { const el = document.getElementById('saveall'); if (el) el.textContent = `⬇ Saving ${n + 1} of ${todo.length}: ${l.title.replace(/^Chiron\s*·\s*/, '')}…`;
    const slug = slugOf(l.id);
    try { const r = await invoke('import_from_server', { url: catUrl(), file: slug + '.chiron' }); OFFLINE[slug] = { id: r.id, entry: r.entry }; markSynced(slug); n++; } catch (e) {} }
  toast(`Saved ${n} of ${todo.length} lessons to this phone`); await refreshOffline(); renderRows();
}
async function updateSaved() {   // replace each stale saved lesson: install the new copy, then remove the old one
  const todo = LESSONS.filter(l => l.ready && isStale(l));
  let n = 0;
  for (const l of todo) { const el = document.getElementById('updsaved'); if (el) el.textContent = `⟳ Updating ${n + 1} of ${todo.length}: ${l.title.replace(/^Chiron\s*·\s*/, '')}…`;
    const slug = slugOf(l.id), old = OFFLINE[slug];
    try { const r = await invoke('import_from_server', { url: catUrl(), file: slug + '.chiron' });
      if (old && old.id && old.id !== r.id) { try { await invoke('delete_lesson', { id: old.id }); } catch (e) {} }
      OFFLINE[slug] = { id: r.id, entry: r.entry }; markSynced(slug); n++; } catch (e) {} }
  toast(`Updated ${n} of ${todo.length}`); await refreshOffline(); renderRows();
}
async function refreshOffline() {
  const box = document.getElementById('offrows');
  if (TAURI) {
    try { const ls = await invoke('list_lessons'); OFFLINE = {};
      // map each saved copy onto its library slug; a copy saved before slugs were recorded falls back to its title
      ls.forEach(o => { const m = o.slug ? null : LESSONS.find(l => (l.title || '').includes(o.title) || o.title.includes(l.title));
        OFFLINE[o.slug || (m ? slugOf(m.id) : o.title)] = { id: o.id, entry: o.entry }; });
      if (LESSONS.length) renderRows();   // the Library's ✓ / ⟳ Update state depends on what is on the phone
      box.innerHTML = ls.length ? ls.map(o => `<div class="row m"><div class="edge"></div><div class="body"><div class="t">${esc(dispTitle(o.title))}</div><div class="meta"><span class="clip">✓ offline</span></div></div><div class="act"><span class="btn" data-oid="${o.id}" data-oentry="${o.entry}">Open →</span></div></div>`).join('') : `<div class="empty">Nothing saved yet. Download lessons from the Library.</div>`;
      box.querySelectorAll('[data-oid]').forEach(e => e.onclick = () => { const base = isAndroid ? 'http://lesson.localhost/' : 'lesson://localhost/'; const pu = base + e.dataset.oid + '/' + e.dataset.oentry; ChironNav.loadFrame(document, 'l-frame', pu); document.getElementById('l-title').textContent = 'Lesson'; setMode('read');
        if (window.ChironPlay) ChironPlay.load({ slug: 'offline-' + e.dataset.oid, title: (e.closest('.row').querySelector('.t') || {}).textContent || 'Lezione', sub: '', pageUrl: pu }); go(2); });
    } catch (e) { box.innerHTML = `<div class="empty">—</div>`; }
  } else box.innerHTML = `<div class="empty">Offline install works in the installed app. In the browser, lessons stream from your library.</div>`;
}
async function syncNow() {
  const tag = document.getElementById('syncedtag'); tag.textContent = 'syncing…';
  await loadLibrary();                           // re-reads the library index too, so a refresh clears a stale offline state
  if (!TAURI) return;
  try {
    const cat = await invoke('server_lessons', { url: catUrl() });
    const files = (cat.lessons || []).map(e => e.file);
    let n = 0;
    for (const f of files) { const slug = f.replace(/\.chiron$/, ''); if (OFFLINE[slug]) continue;
      try { const l = await invoke('import_from_server', { url: catUrl(), file: f }); OFFLINE[slug] = { id: l.id, entry: l.entry }; markSynced(slug); n++; } catch (e) {} }
    renderRows(); refreshOffline(); toast(n ? `Synced ${n} new lesson${n > 1 ? 's' : ''}` : 'Up to date'); refreshSync();
  } catch (e) { toast('Sync failed — is the library reachable?'); tag.textContent = 'offline'; }
}
document.getElementById('syncbtn').onclick = syncNow;
async function refreshSync() {
  const tag = document.getElementById('syncedtag'), sub = document.getElementById('syncsub');
  const ready = LESSONS.filter(l => l.ready).length, dl = LESSONS.filter(l => l.bundle).length;
  if (LESSONS.length) { sub.textContent = `${LIB} · ${ready} lessons · ${dl} downloadable`; tag.textContent = '✓ synced'; tag.style.color = 'var(--ok)'; }
  else { sub.textContent = `${LIB} (not reachable)`; tag.textContent = 'offline'; tag.style.color = 'var(--muted)'; }
}

/* ---------- import a .chiron file (native) ---------- */
document.getElementById('impfile').onclick = document.getElementById('importbtn').onclick = async () => {
  drawer(false);
  if (!TAURI) { toast('File import works in the installed app'); return; }
  try {
    const { open } = window.__TAURI__.dialog; const { readFile } = window.__TAURI__.fs;
    // MULTI-select: an offline pack is a folder of .chiron files (lesson_tags.py pack) — pick them all at once.
    let paths = await open({ multiple: true, filters: [{ name: 'Chiron', extensions: ['chiron', 'zip'] }] });
    if (!paths) return; if (!Array.isArray(paths)) paths = [paths];
    let ok = 0;
    for (let i = 0; i < paths.length; i++) {
      toast(`Importing ${i + 1} of ${paths.length}…`);
      try { const l = await invoke('import_lesson', { data: Array.from(await readFile(paths[i])) });
        OFFLINE[l.slug || l.title] = { id: l.id, entry: l.entry }; ok++; } catch (e) {}
    }
    await refreshOffline(); renderRows(); toast(ok === paths.length ? `Imported ${ok} ✓` : `Imported ${ok} of ${paths.length}`);
  } catch (e) { toast('Import failed'); }
};

/* ---------- library address setting ---------- */
document.getElementById('liburl').value = LIB;
document.getElementById('libsave').onclick = () => {
  let v = document.getElementById('liburl').value.trim().replace(/\/$/, '');
  if (v) { LIB = v; localStorage.setItem('chiron.lib', v); toast('Saved — reconnecting'); loadLibrary(); }
};

/* ---------- tutor address + Studio (web pages of the library, opened in the system browser) ---------- */
// Hub = the https reverse proxy on the computer (:8943). Its certificate is mkcert-signed. wry's Android WebViewClient
// has no onReceivedSslError override, so an in-app iframe/navigation to it is cancelled by the WebView; and the
// oral page needs a secure context for the mic. So Studio opens in the system browser (Chrome), not an overlay.
// Exception: Chiedi (/ask/) needs no secure context — its only mic is acolyte's Web Speech input, which Android
// WebView does not implement on any origin — so in the app it opens in an overlay from plain-HTTP :8911 (openAsk).
const libHost = () => { try { return new URL(LIB).hostname; } catch (e) { return ''; } };
const isHub = () => { try { const u = new URL(LIB); return u.protocol === 'https:' && u.port === '8943'; } catch (e) { return false; } };
const hubBase = () => isHub() ? new URL(LIB).origin : 'https://' + libHost() + ':8943';
const tutorUrlEl = document.getElementById('tutorurl');
tutorUrlEl.value = localStorage.getItem('chiron.tutor') || '';
document.getElementById('tutorsave').onclick = () => {
  const v = tutorUrlEl.value.trim().replace(/\/$/, '');
  if (v) localStorage.setItem('chiron.tutor', v); else localStorage.removeItem('chiron.tutor');
  toast(v ? 'Tutor address saved' : 'Tutor address: automatic');
};
async function openStudio(path) {
  const url = hubBase() + path;
  try {
    if (TAURI) await invoke('plugin:opener|open_url', { url });
    else window.open(url, '_blank');
    toast('Aperto nel browser — ' + path.split('?')[0]);
  } catch (e) {
    console.warn('chiron studio: could not open', url, e);
    toast('Impossibile aprire il browser: ' + (e && e.message || e));
  }
}
// Ask's URLs are all root-relative (/ask/*, /library/*, /lessons/*), so loading the page FROM :8911 keeps every call
// same-origin — no CORS. Never the hub: that is the cert the WebView refuses.
const askBase = () => isHub() ? 'http://' + libHost() + ':8911' : LIB;
const askOrigin = () => { try { return new URL(askBase()).origin; } catch (e) { return ''; } };
// Ask asks US to open what would leave it: a new window inside the iframe would replace this whole WebView.
const ASK = ChironNav.askBridge(window, { frames: () => ['ask-frame', 'studio-frame', 'l-frame'].map(i => document.getElementById(i)), origin: askOrigin,
  openLesson: (id, hash) => openLesson(slugOf(id), hash),
  // another in-app page (Sessione ↔ Ascolto, a Mazzi deck → its drill, Ask): load it here instead of the system browser
  openStudio: u => { if (u.pathname.startsWith('/ask/')) { openAsk(); return true; }
    if (!STUDIO_PAGES[u.pathname]) return false;
    const q = new URLSearchParams(u.search); q.delete('inapp'); q.delete('theme');
    openStudioIn(u.pathname + (q.toString() ? '?' + q : '')); return true; },
  currentTheme: () => document.documentElement.getAttribute('data-theme') || 'light',
  openExternal: async url => { try { if (/^matchmadness:/.test(url) && window.ChironOpen && window.ChironOpen.open(url)) return; if (TAURI) await invoke('plugin:opener|open_url', { url }); else window.open(url, '_blank'); }
    catch (e) { console.warn('chiron ask: could not open', url, e); toast('Impossibile aprire il browser: ' + (e && e.message || e)); } } });
// Reachability: 6 s and one retry — slow home Wi-Fi took longer than the old 2.5 s and raised a false "not reachable".
async function askUp() {
  for (let i = 0; i < 2; i++) {
    const ac = new AbortController(), t = setTimeout(() => ac.abort(), 6000);
    const r = await fetch(askBase() + '/ask/', { method: 'HEAD', signal: ac.signal }).then(r => r.ok ? 'ok' : 'bad', e => (console.warn('chiron ask: HEAD failed', i + 1, e && e.name), 'err'));
    clearTimeout(t);
    if (r === 'ok') return true;
    if (r === 'bad') return false;   // the server answered: retrying will not change it
  }
  return false;
}
// The Ask page's build fingerprint from the server ('' when unreachable or when the server has no /ask/build.json).
async function askBuild() {
  const ac = new AbortController(), t = setTimeout(() => ac.abort(), 3000);
  try { const r = await fetch(askBase() + '/ask/build.json', { cache: 'no-store', signal: ac.signal }); return r.ok ? ((await r.json()).build || '') : ''; }
  catch (e) { console.warn('chiron ask: build check failed', e && e.name); return ''; }
  finally { clearTimeout(t); }
}
// The open conversation is kept across close/reopen. The frame reloads when the address changed, or when the server
// serves a different Ask build from the one loaded.
async function openAsk() {
  const theme = document.documentElement.getAttribute('data-theme') || 'light';
  const key = askBase() + '/ask/?inapp=1';
  const fr = document.getElementById('ask-frame');
  const build = await askBuild();
  const stale = fr.dataset.src === key && !!build && !!fr.dataset.build && build !== fr.dataset.build;
  if (fr.dataset.src !== key || stale) {
    if (!build && !await askUp()) { console.warn('chiron ask: unreachable', key); toast('Chiedi needs the library computer — ' + askBase() + ' not reachable'); return; }
    if (stale) console.info('chiron ask: new build', fr.dataset.build, '->', build);
    const f = ChironNav.loadFrame(document, 'ask-frame', key + '&theme=' + theme);
    f.dataset.src = key; f.dataset.build = build;
  } else { if (build && !fr.dataset.build) fr.dataset.build = build; ASK.theme(theme); }
  NAV.open('askov');
}
function closeAsk() { NAV.close('askov'); }
// Sessione / Ascolto / Mazzi: same pattern as Ask — the page from :8911 in an overlay frame, ?inapp=1 (+ &theme) appended
// correctly whether or not the path already has a query. Prova orale stays external: it needs an https mic.
const STUDIO_PAGES = { '/sessione': '🎯 Sessione', '/ascolto': '🎧 Ascolto', '/mazzi': '🎴 Mazzi', '/raccolte': '⭐ Raccolte', '/videos': '🎬 Videos' };
async function openStudioIn(path) {
  const theme = document.documentElement.getAttribute('data-theme') || 'light';
  const key = askBase() + path + (path.includes('?') ? '&' : '?') + 'inapp=1';
  const fr = document.getElementById('studio-frame');
  document.getElementById('studio-title').textContent = STUDIO_PAGES[path.split('?')[0]] || 'Studio';
  if (fr.dataset.src !== key) {   // reopening the same page keeps its state; a different page/deck reloads
    if (!await askUp()) { console.warn('chiron studio: unreachable', key); toast('Serve il computer della libreria — ' + askBase() + ' non raggiungibile'); return; }
    ChironNav.loadFrame(document, 'studio-frame', key + '&theme=' + theme).dataset.src = key;
  } else ASK.theme(theme);
  NAV.open('studioov');
}
function closeStudioIn() { NAV.close('studioov'); }
document.querySelectorAll('#drawer [data-studio]').forEach(b => b.onclick = () => { drawer(false);
  const p = b.dataset.studio, base = p.split('?')[0];
  if (TAURI && p === '/ask/') openAsk(); else if (TAURI && STUDIO_PAGES[base]) openStudioIn(p); else openStudio(p); });
// Visible ways in: the drawer and Chiedi were reachable only by an invisible edge strip or a swipe (2026-10-18).
document.getElementById('menubtn').onclick = () => drawer(true);
document.getElementById('askbtn').onclick = () => document.querySelector('#drawer [data-studio="/ask/"]').click();
document.getElementById('mazzibtn').onclick = () => document.querySelector('#drawer [data-studio="/mazzi"]').click();

/* ---------- generate wizard ---------- */
const DEPTHS = { medicine: [['', 'Auto'], ['primer', 'Primer'], ['atlas', 'Atlas'], ['systematic', 'Systematic'], ['drug', 'Drug'], ['amboss', 'AMBOSS']],
  'medical-italian': [['ward', 'Ward'], ['passage', 'Passage']], italian: [['lesson', 'Lesson']] };
const ATLAS = ['cardiovascular', 'respiratory', 'gastrointestinal', 'renal', 'endocrine', 'metabolic', 'hematolog', 'oncolog', 'neurolog', 'psychiatr', 'musculoskeletal', 'rheumatolog', 'dermatolog', 'infectious', 'immunolog', 'reproductive', 'geriatric'];
const G = { dom: 'medicine', dep: '', imgs: [], paths: [], autofill: true, suggested: false, system: '', sysAutofill: true };
let sysTimer;
function scheduleResolve() { clearTimeout(sysTimer); sysTimer = setTimeout(resolveSystem, 700); }
async function resolveSystem() {   // pre-send preview: infer the medical system from the typed subject (spinner → editable)
  const row = document.getElementById('w-sysrow'), fld = document.getElementById('w-system'), spin = document.getElementById('w-sysspin');
  if (!row) return;
  if (G.dom !== 'medicine') { row.style.display = 'none'; return; }
  row.style.display = '';
  const subj = document.getElementById('w-subject').value.trim();
  if (!subj) { if (G.sysAutofill) { fld.value = ''; G.system = ''; } return; }
  if (!G.sysAutofill) return;   // you edited the system → yours wins
  spin.classList.add('on'); const ph = fld.getAttribute('placeholder'); fld.setAttribute('placeholder', 'detecting specialty…');
  try {
    const r = await (await fetch(LIB + '/resolve', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ subject: subj, domain: G.dom, depth: G.dep || null }) })).json();
    if (r && r.system && G.sysAutofill) { fld.value = r.system; G.system = r.system; }
  } catch (e) {}
  spin.classList.remove('on'); fld.setAttribute('placeholder', ph);
}
function detectDepth(s) { s = (s || '').toLowerCase().trim(); if (!s) return ''; if (s.includes('geriatr')) return 'primer'; if (ATLAS.some(k => s === k || s.includes(k))) return 'atlas'; return 'systematic'; }
function renderSegs() {
  document.getElementById('w-domseg').innerHTML = Object.keys(DEPTHS).map(d => `<div class="chip ${G.dom === d ? 'on' : ''}" data-d="${d}">${d === 'medical-italian' ? 'Med-Italian' : d[0].toUpperCase() + d.slice(1)}</div>`).join('');
  document.getElementById('w-depseg').innerHTML = DEPTHS[G.dom].map(([v, l]) => `<div class="chip ${G.dep === v ? 'on' : ''}" data-v="${v}">${l}</div>`).join('');
  document.querySelectorAll('#w-domseg .chip').forEach(c => c.onclick = () => { G.dom = c.dataset.d; G.dep = ''; renderSegs(); hint(); resolveSystem(); });
  document.querySelectorAll('#w-depseg .chip').forEach(c => c.onclick = () => { G.dep = c.dataset.v; renderSegs(); hint(); });
}
function hint() { const s = document.getElementById('w-subject').value, h = document.getElementById('w-hint');
  if (G.suggested) { h.innerHTML = '✨ suggested from your photos — edit if you like'; return; }
  if (G.dom === 'medicine' && !G.dep) { const d = detectDepth(s); h.innerHTML = d ? `Auto → <b>${d}</b> lesson` : 'Type a subject — depth auto-detects'; } else h.innerHTML = ''; }
document.getElementById('w-subject').oninput = () => { G.autofill = false; G.suggested = false; G.sysAutofill = true; hint(); scheduleResolve(); };   // you typed → your subject wins; re-infer system
document.getElementById('w-system').oninput = e => { G.sysAutofill = false; G.system = e.target.value.trim(); };   // you edited the system → yours wins
function genFor(subject, dom) { document.getElementById('w-subject').value = subject || ''; G.autofill = false; G.suggested = false; G.sysAutofill = true; if (dom && DEPTHS[dom]) { G.dom = dom; G.dep = ''; } renderSegs(); hint(); resolveSystem(); go(1); }
async function addImgs(input) {
  const files = [...input.files]; input.value = ''; if (!files.length) return;
  files.forEach(f => G.imgs.push(f)); renderThumbs('uploading');
  try { const fd = new FormData(); files.forEach((f, i) => fd.append('files', f, f.name || `page-${i + 1}.jpg`));
    const up = await (await fetch(LIB + '/upload', { method: 'POST', body: fd })).json(); G.paths.push(...(up.paths || [])); } catch (e) {}
  renderThumbs(); maybeSuggest();
}
async function maybeSuggest() {   // async subject suggestion — ONLY when the subject is blank / still auto-filled
  const field = document.getElementById('w-subject'), spin = document.getElementById('w-spin');
  if (!G.paths.length) return;
  if (field.value.trim() && !G.autofill) return;      // you typed a subject → don't touch it
  const ph = field.getAttribute('placeholder');
  spin.classList.add('on'); field.setAttribute('placeholder', 'Reading your photos to name this lesson…');
  document.getElementById('w-hint').innerHTML = '✨ finding a good subject from your photos…';
  try {
    const s = await (await fetch(LIB + '/suggest', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ images: G.paths }) })).json();
    if (s && s.subject && G.autofill) {
      field.value = s.subject; G.suggested = true;
      if (s.domain && DEPTHS[s.domain]) G.dom = s.domain;
      G.dep = (s.depth && DEPTHS[G.dom].some(([v]) => v === s.depth)) ? s.depth : '';
      renderSegs(); hint();
      if (s.system && G.dom === 'medicine' && G.sysAutofill) { document.getElementById('w-system').value = s.system; G.system = s.system; document.getElementById('w-sysrow').style.display = ''; }
      else resolveSystem();
    } else if (!field.value.trim()) hint();
  } catch (e) { hint(); }
  finally { spin.classList.remove('on'); field.setAttribute('placeholder', ph); }
}
function renderThumbs(state) { document.getElementById('w-thumbs').innerHTML = G.imgs.map((f, i) => `<span class="thumbwrap"><img class="thumb" src="${URL.createObjectURL(f)}"><b data-rm="${i}">×</b></span>`).join('') + (G.imgs.length ? `<span class="clip">${G.imgs.length} page(s)${state === 'uploading' ? ' · uploading…' : ' · used as context'}</span>` : '');
  document.querySelectorAll('#w-thumbs [data-rm]').forEach(e => e.onclick = () => { const i = +e.dataset.rm; G.imgs.splice(i, 1); G.paths.splice(i, 1);
    if (!G.paths.length && G.autofill) { document.getElementById('w-subject').value = ''; G.suggested = false; } renderThumbs();
    if (G.paths.length && G.autofill) maybeSuggest(); else hint(); }); }
document.getElementById('w-cam').onchange = e => addImgs(e.target);
document.getElementById('w-gal').onchange = e => addImgs(e.target);
document.getElementById('w-go').onclick = async () => {
  const subject = document.getElementById('w-subject').value.trim();
  if (!subject) { toast(G.paths.length ? 'Reading your photos — one moment, then Generate' : 'Type a subject, or add a photo'); return; }
  const btn = document.getElementById('w-go'); btn.disabled = true; btn.textContent = 'Starting…';
  try {
    // same params as the web wizard: grounding notes + "skip audio bake" (stage 'audio' = text + narration transcripts, no synth; bake later)
    const grounding = document.getElementById('w-grounding').value.trim() || null;
    const stage = document.getElementById('w-nobake').checked ? 'audio' : 'all';
    const send = depth => fetch(LIB + '/generate', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ domain: G.dom, subject, depth, grounding, images: G.paths.length ? G.paths : null, stage, extra: (G.dom === 'medicine' && G.system) ? { system: G.system } : {} }) }).then(x => x.json());
    let r = await send(G.dep || null);
    if (r && r.needs_switch) {   // Atlas pre-validation: not an organ-system overview → offer the suggested depth
      if (await ChironX.ask('Different depth suggested', ChironX.esc(r.reason || 'This subject fits another depth better.'), 'Switch to ' + (r.suggested_depth || 'systematic'))) r = await send(r.suggested_depth || 'systematic');
      else { btn.disabled = false; btn.textContent = '✦ Generate'; return; }
    }
    if (!r.job_id) throw new Error(r.detail || r.reason || 'generate failed');
    showProg(r); poll(r.job_id);
  } catch (e) { toast('Generate failed — ' + (e && e.message ? e.message : 'is the library reachable?')); }
  btn.disabled = false; btn.textContent = '✦ Generate';
};
function showProg(r) { document.getElementById('genform').style.display = 'none'; document.getElementById('genprog').style.display = '';
  document.getElementById('p-title').firstChild.textContent = 'Generating: ' + (r.slug || ''); document.getElementById('p-sub').textContent = r.depth ? '(' + r.depth + ')' : ''; renderSteps('queued'); }
function renderSteps(phase) { const order = ['grounding', 'planning', 'writing', 'assembling', 'baking', 'ready'];
  const lab = { grounding: 'Grounding (Harrison / OCR)', planning: 'Planning chapters', writing: 'Writing chapters', assembling: 'Assembling', baking: 'Baking audio (Mac)', ready: 'Ready' };
  let ci = order.indexOf(phase); if (phase === 'queued' || ci < 0) ci = phase === 'ready' ? order.length - 1 : 0;
  document.getElementById('p-steps').innerHTML = order.map(s => { const i = order.indexOf(s), c = i < ci ? 'done' : i === ci ? 'now' : ''; return `<div class="step ${c}"><span class="dot">${i < ci ? '✓' : ''}</span>${lab[s]}</div>`; }).join(''); }
async function poll(jid) {
  try { const d = await (await fetch(LIB + '/jobs/' + jid)).json();
    renderSteps(d.phase || d.status);
    if (d.log_tail) { const lg = document.getElementById('p-log'); const atBottom = lg.scrollHeight - lg.scrollTop - lg.clientHeight < 40;
      lg.textContent = d.log_tail; if (atBottom) lg.scrollTop = lg.scrollHeight; }   // auto-follow unless you scrolled up
    if (d.status === 'ready' || d.status === 'published') { document.getElementById('p-title').firstChild.textContent = '✓ Ready — staged for review'; loadLibrary();
      setTimeout(() => { document.getElementById('genform').style.display = ''; document.getElementById('genprog').style.display = 'none'; }, 4000); return; }
    if (d.status === 'error') { document.getElementById('p-title').firstChild.textContent = '✗ Failed — see log'; return; }
    setTimeout(() => poll(jid), 2500);
  } catch (e) { setTimeout(() => poll(jid), 4000); }
}
async function accept(slug) { try { const r = await (await fetch(LIB + '/accept/' + slug, { method: 'POST' })).json(); if (r.ok) { toast('Published ✓'); loadLibrary(); } } catch (e) { toast('Accept failed'); } }

/* ---------- boot ---------- */
renderSegs(); hint();
loadLibrary().then(() => { refreshOffline(); pollActive(); renderActivity(); });
setInterval(() => { pollActive(); if (curPane() === 3) renderActivity(); }, 4000);   // keep the "Generating" band, row spinners + Activity feed live

/* ---- pull-down-to-sync on the Library ---- */
(function () {
  const scr = document.getElementById('s-lib'); if (!scr) return;
  const ind = document.createElement('div'); ind.className = 'ptr'; ind.innerHTML = '<span class="spinc"></span>'; scr.insertBefore(ind, scr.firstChild);
  let startY = null, dy = 0, busy = false;
  scr.addEventListener('touchstart', e => { startY = (scr.scrollTop <= 0 && !busy) ? e.touches[0].clientY : null; dy = 0; }, { passive: true });
  scr.addEventListener('touchmove', e => { if (startY === null) return; dy = e.touches[0].clientY - startY;
    if (dy > 0 && scr.scrollTop <= 0) { ind.style.height = Math.min(dy * 0.5, 64) + 'px'; ind.style.opacity = Math.min(dy / 64, 1); if (e.cancelable && dy > 6) e.preventDefault(); }
    else startY = null; }, { passive: false });
  scr.addEventListener('touchend', async () => {
    if (startY !== null && dy > 64) { busy = true; ind.style.height = '46px'; ind.style.opacity = '1';
      try { await (typeof syncNow === 'function' ? syncNow() : loadLibrary()); } catch (e) {} busy = false; }
    ind.style.height = '0'; ind.style.opacity = '0'; startY = null; dy = 0;
  }, { passive: true });
})();

/* ---------- deep links: chiron://lesson?id=<lesson id>&s=<section id>  |  chiron://ascolto?lesson=<id> or ?w=<it>|<en>&w=... ----------
   Match Madness's end card ("📖 Studia nella lezione", "🎧 Ascolta queste parole") opens these. Cold start: the launch URL
   (getCurrent); app already running: onOpenUrl. Only the two hosts below are honoured; anything else is logged and ignored. */
function handleDeepLink(raw) {
  let u; try { u = new URL(raw); } catch (e) { console.warn('chiron: bad deep link', raw); return; }
  if (u.protocol !== 'chiron:') return;
  const q = u.searchParams;
  if (u.hostname === 'lesson' && q.get('id')) {
    const s = (q.get('s') || '').replace(/[^\w.-]/g, ''), id = q.get('id');
    /* A cold-start link arrives before the library has loaded: wait for it (≤8 s) so the lesson resolves to its real
       title and nested id; a flattened slug 404s on the server (2026-10-18). */
    (async () => { for (let i = 0; i < 40 && !LESSONS.length; i++) await new Promise(r => setTimeout(r, 200));
      openLesson(slugOf(id), s ? '#' + s : '', id); })();
  } else if (u.hostname === 'ascolto' && TAURI) {
    const out = new URLSearchParams(); q.forEach((v, k) => { if (k === 'lesson' || k === 'focus' || k === 'w' || k === 'from' || k === 'mode') out.append(k, v); });
    openStudioIn('/ascolto' + (out.toString() ? '?' + out : ''));
  } else console.warn('chiron: unhandled deep link', raw);
}
(function () {
  const dl = window.__TAURI__ && window.__TAURI__.deepLink; if (!dl) return;
  dl.getCurrent().then(urls => (urls || []).forEach(handleDeepLink)).catch(e => console.warn('chiron: deep-link getCurrent failed', e));
  dl.onOpenUrl(urls => (urls || []).forEach(handleDeepLink)).catch(e => console.warn('chiron: deep-link listener failed', e));
})();
