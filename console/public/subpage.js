function $(id) {
  return document.getElementById(id);
}

function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function bjToday() {
  return new Date(Date.now() + 8 * 3600e3).toISOString().slice(0, 10);
}

function storeGet(key, fallback) {
  try { return localStorage.getItem(key) ?? fallback; } catch { return fallback; }
}

function storeSet(key, val) {
  try { localStorage.setItem(key, val); } catch {}
}

async function getJson(url) {
  return (await fetch(url, { cache: 'no-store' })).json();
}

async function apiJson(url, body, netErr) {
  try {
    const opts = body !== undefined
      ? { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }
      : { cache: 'no-store' };
    const res = await fetch(url, opts);
    const text = await res.text();
    let data = {};
    try { data = JSON.parse(text); } catch {}
    return Object.assign({ status: res.status, httpOk: res.ok }, data);
  } catch (err) {
    return { status: 0, httpOk: false, ok: false, error: netErr ? netErr(err) : (err.message || String(err)) };
  }
}

async function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.cssText = 'position:fixed;left:-9999px';
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  document.body.removeChild(ta);
}

function renderKpis(elId, items) {
  $(elId).innerHTML = items
    .map((x) => `<div class="kpi"><div class="k">${esc(x.k)}</div><div class="v ${esc(x.c || '')}">${esc(x.v)}</div></div>`)
    .join('');
}

function renderTableRows(elId, list, cols, rowFn, emptyText) {
  const rows = list || [];
  $(elId).innerHTML = rows.length
    ? rows.map(rowFn).join('')
    : `<tr><td colspan="${cols}">${esc(emptyText)}</td></tr>`;
}

function applyTheme(t) {
  const next = t === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  document.documentElement.style.colorScheme = next;
  if (typeof window.onV2ThemeSkin === 'function') window.onV2ThemeSkin('theme', next);
}

function applySkin(s) {
  const next = s || 'v2';
  document.documentElement.setAttribute('data-skin', next);
  if (typeof window.onV2ThemeSkin === 'function') window.onV2ThemeSkin('skin', next);
}

(function initThemeSkin() {
  const qs = new URLSearchParams(location.search);
  const qt = qs.get('theme');
  const qk = qs.get('skin');
  const validSkins = { v1: 1, v2: 1, pulse: 1, atelier: 1 };
  const storedTheme = storeGet('hub.theme', '') || storeGet('ops-proto-theme', '');
  const defTheme = window.__HUB_DEFAULT_THEME__
    ? (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
    : 'light';
  const initTheme = (qt === 'dark' || qt === 'light') ? qt : (storedTheme || defTheme);
  const rawSkin = (qk && validSkins[qk]) ? qk : storeGet('ops-proto-skin', 'v2');
  applyTheme(initTheme);
  applySkin(validSkins[rawSkin] ? rawSkin : 'v2');
})();

window.addEventListener('message', (ev) => {
  if (ev.data && ev.data.type === 'v2-theme') applyTheme(ev.data.theme);
  if (ev.data && ev.data.type === 'v2-skin') applySkin(ev.data.skin);
});
