// Shared helpers for all pages.

async function api(path, opts = {}) {
  const o = { ...opts, headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) } };
  if (o.body && typeof o.body !== 'string') o.body = JSON.stringify(o.body);
  const res = await fetch(path, o);
  if (res.status === 401 && path !== '/api/login') {
    location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search + location.hash);
    throw new Error('Session expirée');
  }
  if (res.status === 403) {
    const j = await res.clone().json().catch(() => ({}));
    if (j.code === 'password_change_required' && location.pathname !== '/compte') { location.href = '/compte'; throw new Error(j.detail); }
  }
  return res;
}

async function apiJson(path, opts) {
  const res = await api(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Erreur ${res.status}`);
  return data;
}

function renderMarkdown(md) {
  return DOMPurify.sanitize(marked.parse(md || ''), { ADD_ATTR: ['target'] });
}

// el('div', {class: 'x', onclick: fn}, 'text', childNode, ...)
function el(tag, attrs, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'class') e.className = v;
    else if (v === true) e.setAttribute(k, '');
    else e.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c != null && c !== false) e.append(c instanceof Node ? c : String(c));
  return e;
}

const PARIS = { timeZone: 'Europe/Paris' };
function fmtDateTime(iso) {
  return iso ? new Date(iso).toLocaleString('fr-FR', { ...PARIS, dateStyle: 'short', timeStyle: 'short' }) : '—';
}
function fmtRelative(iso) {
  if (!iso) return '';
  const d = new Date(iso), now = new Date();
  const day = x => x.toLocaleDateString('fr-FR', PARIS);
  if (day(d) === day(now)) return d.toLocaleTimeString('fr-FR', { ...PARIS, hour: '2-digit', minute: '2-digit' });
  const yesterday = new Date(now - 86400000);
  if (day(d) === day(yesterday)) return 'Hier';
  if (now - d < 6 * 86400000) return d.toLocaleDateString('fr-FR', { ...PARIS, weekday: 'long' });
  return d.toLocaleDateString('fr-FR', { ...PARIS, day: 'numeric', month: 'short' });
}

function initials(name) {
  return (name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join('');
}

function toast(msg, ms = 2600) {
  const t = el('div', { class: 'toast', role: 'status' }, msg);
  document.body.append(t); setTimeout(() => t.remove(), ms);
}

async function logout() {
  try { await fetch('/api/logout', { method: 'POST' }); } catch {}
  location.href = '/login';
}

const ROLE_LABELS = { admin: 'Administrateur', member: 'Utilisateur' };
