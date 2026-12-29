// Grundlagen für alle Seiten: HTML erzeugen, API aufrufen, Live-Verbindung, Dialoge, Texte formatieren.

export const app = { me: null, tz: 'Europe/Berlin', meChanged: null };

// --- HTML -------------------------------------------------------------------------------------

class Html {
  constructor(text) { this.text = text; }
  toString() { return this.text; }
}
const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

function toHtml(value) {
  if (value === null || value === undefined || value === false) return '';
  if (value instanceof Html) return value.text;
  if (Array.isArray(value)) return value.map(toHtml).join('');
  return String(value).replace(/[&<>"']/g, (c) => ENTITIES[c]);
}

/** html`<b>${name}</b>`: Alles in ${} wird maskiert, außer es stammt selbst aus html`…`. */
export function html(parts, ...values) {
  return new Html(parts.reduce((text, part, i) => text + toHtml(values[i - 1]) + part));
}

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

/**
 * Zeichnet den Inhalt neu, aber nur bei Änderungen. Fokus und Scroll-Stand bleiben erhalten.
 * Die Sicherheitsregeln des Servers verbieten style="…" im HTML. Positionen stehen deshalb in data-style.
 */
export function render(root, content) {
  const text = toHtml(content);
  if (root.drawn === text) return;
  const active = root.contains(document.activeElement) ? document.activeElement : null;
  const focusKey = active && (active.id ? `#${CSS.escape(active.id)}` : keyOf(active));
  const typed = active?.matches('input[type=search], input:not([type]), textarea') ? [active.value, active.selectionStart, active.selectionEnd] : null;
  const scrolled = $$('.scroll', root).map((el) => el.scrollLeft);
  root.innerHTML = text;
  root.drawn = text;
  $$('[data-style]', root).forEach((el) => { el.style.cssText = el.dataset.style; });
  $$('.scroll', root).forEach((el, i) => { el.scrollLeft = scrolled[i] || 0; });
  const again = focusKey && $(focusKey, root);
  if (!again) return;
  again.focus({ preventScroll: true });
  if (typed) {
    again.value = typed[0];
    again.setSelectionRange(typed[1], typed[2]);
  }
}

function keyOf(el) {
  const names = ['href', 'data-do', 'data-name', 'data-value'].filter((n) => el.hasAttribute(n));
  return names.map((n) => `[${n}="${CSS.escape(el.getAttribute(n))}"]`).join('') || null;
}

// --- API --------------------------------------------------------------------------------------

export async function api(method, path, body) {
  const options = { method, headers: { 'X-Hop-UI': '1' } };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error('Der Server antwortet nicht.');
  }
  if (response.status === 401) {
    location.href = '/login';
    throw new Error('Nicht angemeldet.');
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(data?.error || `Fehler ${response.status}`);
  return data;
}
export const get = (path) => api('GET', path);
export const url = (parts, ...values) => parts.reduce((text, part, i) => text + encodeURIComponent(values[i - 1]) + part);

/** Lädt den angemeldeten Benutzer und meldet Änderungen an die Seitenleiste. */
export async function loadMe() {
  const before = app.me;
  app.me = await get('/api/me');
  if (before && JSON.stringify(before.user) !== JSON.stringify(app.me.user)) app.meChanged?.();
}

const ROLES = ['viewer', 'operator', 'admin'];
export const ROLE_NAMES = { viewer: 'Leser', operator: 'Bediener', admin: 'Admin' };
export const may = (role) => ROLES.indexOf(app.me.user.role) >= ROLES.indexOf(role);

// --- Meldungen und Dialoge --------------------------------------------------------------------

let toastTimer;
export function toast(text, bad = false) {
  const el = $('#toast');
  el.textContent = text;
  el.classList.toggle('bad', bad);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 8000 : 4000);
}

/** Führt eine Aktion aus und meldet das Ergebnis. Liefert bei einem Fehler null. */
export async function attempt(action, done) {
  try {
    const result = await action();
    if (done) toast(done);
    return result ?? true;
  } catch (e) {
    toast(e.message, true);
    return null;
  }
}

/**
 * Öffnet einen Dialog. submit(form) führt die Aktion aus, ein Fehler erscheint im Dialog.
 * Das Ergebnis ist der Rückgabewert von submit oder null, wenn der Dialog so geschlossen wird.
 */
export function dialog({ title, body, ok = 'Speichern', danger = false, cancel = true, submit = () => true, ready }) {
  const el = $('#dialog');
  render(el, html`<form method="dialog" autocomplete="off">
    <h2>${title}</h2>${body}
    <p class="error" role="alert" hidden></p>
    <div class="buttons end">
      ${cancel && html`<button type="button" data-cancel>${danger ? 'Zurück' : 'Abbrechen'}</button>`}
      <button class="${danger ? 'danger' : 'primary'}">${ok}</button>
    </div></form>`);
  el.drawn = null;
  const form = $('form', el);
  return new Promise((resolve) => {
    let result = null;
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = $('button:not([type])', form);
      const error = $('.error[role=alert]', form);
      button.disabled = true;
      error.hidden = true;
      try {
        result = (await submit(form)) ?? true;
        el.close();
      } catch (e) {
        error.textContent = e.message;
        error.hidden = false;
      }
      button.disabled = false;
    });
    $('[data-cancel]', form)?.addEventListener('click', () => el.close());
    el.addEventListener('close', () => resolve(result), { once: true });
    el.showModal();
    ready?.(form);
  });
}
export const confirm = (title, text, ok, submit) => dialog({ title, body: html`<p>${text}</p>`, ok, danger: true, submit });

// --- Live-Verbindung --------------------------------------------------------------------------

const live = { on: false, listeners: new Set() };

/** Der Server klingelt bei Änderungen, die Seite lädt dann ihre Daten neu. */
export function connect() {
  const source = new EventSource('/api/live');
  const mark = async (on) => {
    live.on = on;
    showState();
  };
  source.addEventListener('pode.open', () => mark(true));
  source.onerror = () => mark(false); // der Browser verbindet sich selbst neu
  for (const type of ['runs', 'jobs']) {
    source.addEventListener(type, (event) => live.listeners.forEach((fn) => fn(type, JSON.parse(event.data))));
  }
  live.listeners.add(countSoon);
  setInterval(showState, 30_000);
}

// Zahlen in der Navigation: höchstens alle 5 Sekunden, denn ein laufendes Log klingelt jede Sekunde
let countTimer;
let counted = 0;
function countSoon() {
  countTimer ??= setTimeout(showCounts, Math.max(counted + 5000 - Date.now(), 200));
}
async function showCounts() {
  clearTimeout(countTimer);
  countTimer = null;
  counted = Date.now();
  const data = await get('/api/dashboard?scope=all').catch(() => null);
  if (!data) return;
  const put = (id, n, text) => {
    const el = $(id);
    el.hidden = !n;
    el.textContent = n;
    el.title = text;
    el.setAttribute('aria-label', text);
  };
  put('#count-failed', data.redJobs.length, `${count(data.redJobs.length, 'Job', 'Jobs')} mit offenem Fehler`);
  put('#count-running', data.running.length, count(data.running.length, 'laufender Lauf', 'laufende Läufe'));
}

async function showState() {
  loadMe().catch(() => {}); // auch eine abgelaufene Anmeldung: api() führt dann zur Anmeldeseite
  showCounts();
  let planner = false;
  try { planner = (await (await fetch('/api/health')).json()).ok; } catch { /* Server nicht erreichbar */ }
  const el = $('#live');
  const [short, long] = !live.on ? ['Offline', 'Keine Verbindung zum Server'] : planner ? ['Live', 'Live-Verbindung steht, der Planer läuft'] : ['Planer steht', 'Der Planer steht, Zeitpläne starten nicht'];
  el.className = live.on && planner ? 'on' : 'off';
  el.textContent = short;
  el.title = long;
}

/** Eine geöffnete Seite. Nach dem Verlassen zeichnet sie nichts mehr und bekommt keine Ereignisse. */
export class View {
  constructor(root) {
    this.root = root;
    this.open = true;
    this.actions = {};
    this.closers = [];
  }

  show(content) {
    if (this.open) render(this.root, content);
  }

  close() {
    this.open = false;
    this.closers.forEach((fn) => fn());
  }

  every(ms, fn) {
    const timer = setInterval(fn, ms);
    this.closers.push(() => clearInterval(timer));
  }

  /** Lädt bei passenden Ereignissen neu und zur Sicherheit im Takt, ohne Live-Verbindung öfter. */
  async refresh(load, wanted = () => true) {
    let busy = false;
    let again = false;
    let last = 0;
    const run = async () => {
      if (!this.open) return;
      if (busy) { again = true; return; }
      busy = true;
      last = Date.now();
      try { await load(); } finally { busy = false; }
      if (again) { again = false; await run(); }
    };
    await run();
    if (!this.open) return;
    const quiet = () => run().catch(() => {}); // Aussetzer: Der letzte Stand bleibt stehen
    let timer;
    const listener = (type, data) => {
      if (!wanted(type, data)) return;
      clearTimeout(timer);
      timer = setTimeout(quiet, 200);
    };
    live.listeners.add(listener);
    this.closers.push(() => { live.listeners.delete(listener); clearTimeout(timer); });
    this.every(3000, () => { if (Date.now() - last > (live.on ? 30_000 : 5000)) quiet(); });
  }
}

// --- Texte ------------------------------------------------------------------------------------

export const STATUS = {
  queued: ['wartet', 'wait'], starting: ['startet', 'run'], running: ['läuft', 'run'],
  retrying: ['wartet auf Wiederholung', 'wait'], success: ['erfolgreich', 'ok'], failed: ['fehlgeschlagen', 'bad'],
  lost: ['verloren', 'bad'], aborted: ['abgebrochen', 'off'], skipped: ['übersprungen', 'off'], pending: ['offen', 'off'],
};
export const FINAL = ['success', 'failed', 'aborted', 'lost', 'skipped'];
export const isDone = (run) => FINAL.includes(run.status);
export const kind = (status) => (STATUS[status] || ['', 'off'])[1];
export const word = (status) => (STATUS[status] || [status])[0];
export const chip = (status) => html`<span class="chip ${kind(status)}">${word(status)}</span>`;

export function trigger(run) {
  const by = run.triggeredBy;
  switch (run.trigger) {
    case 'cron': return 'Zeitplan';
    case 'after': return `nach ${by}`;
    case 'manual': return `von Hand, ${by}`;
    case 'webhook': return `Webhook, ${by}`;
    case 'cli': return `Kommandozeile, ${by}`;
    default: return run.trigger;
  }
}

const local = (ms, options) => new Date(ms).toLocaleString('de-DE', { timeZone: app.tz, ...options });
export const isoDay = (ms) => new Date(ms).toLocaleDateString('sv-SE', { timeZone: app.tz });
export const clock = (ms) => local(ms, { hour: '2-digit', minute: '2-digit' });
export const longDay = (ms) => local(ms, { weekday: 'long', day: '2-digit', month: '2-digit', year: 'numeric' });
export const stamp = (ms) => (ms ? local(ms, { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '–');

const DAY = 86_400_000;
/** „heute“, „gestern“, „morgen“ oder „Mi, 30.12.“ */
export function day(ms, weekday = 'short') {
  const names = { [isoDay(Date.now() - DAY)]: 'gestern', [isoDay(Date.now())]: 'heute', [isoDay(Date.now() + DAY)]: 'morgen' };
  const near = names[isoDay(ms)];
  if (near) return near;
  const year = isoDay(ms).slice(0, 4) === isoDay(Date.now()).slice(0, 4) ? {} : { year: 'numeric' };
  return local(ms, { weekday, day: '2-digit', month: '2-digit', ...year }).replace('.,', ',');
}
export const when = (ms) => (ms ? `${day(ms)}, ${clock(ms)}` : '–');

export function duration(ms) {
  if (!(ms > 0)) return '–';
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${Math.max(seconds, 1)} s`;
  const minutes = Math.round(seconds / 60);
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, '0')} min`;
}
export const elapsed = (run) => (run.startedAt ? (run.endedAt || Date.now()) - run.startedAt : 0);
export const count = (n, one, many) => `${n.toLocaleString('de-DE')} ${n === 1 ? one : many}`;
export const percent = (n) => (n === null ? '–' : `${n.toLocaleString('de-DE', { maximumFractionDigits: 1 })} %`);
export const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** Lange Namen brechen am Unterstrich um statt mitten im Wort. */
export const breakable = (name) => String(name).split('_').map((part, i) => html`${i > 0 && html`_<wbr>`}${part}`);
export const jobLink = (name) => html`<a href="#/jobs/${encodeURIComponent(name)}">${breakable(name)}</a>`;
export const jobLinks = (names) => names.map((n, i) => html`${i > 0 && ', '}${jobLink(n)}`);
export const runHref = (id) => `#/runs/${encodeURIComponent(id)}`;

/** Umschalter mit mehreren Möglichkeiten, items: [[Wert, Text], …] */
export const segments = (action, items, current, label) => html`<div class="seg" role="group" aria-label="${label}">
  ${items.map(([value, text]) => html`<button type="button" data-do="${action}" data-value="${value}" aria-pressed="${value === current}">${text}</button>`)}</div>`;

export const options = (items, current) => items.map(([value, text]) =>
  html`<option value="${value}"${value === current && html` selected`}>${text}</option>`);

export const head = (title, sub, right = '', crumb = '') => html`<header class="head">
  <div>${crumb && html`<div class="crumb">${crumb}</div>`}<h1>${title}</h1><div class="sub">${sub}</div></div>
  <div class="buttons">${right}</div></header>`;

export const card = (title, body, { right = '', cls = '' } = {}) => html`<section class="card ${cls}">
  <div class="card-head"><h2>${title}</h2>${right}</div>${body}</section>`;

/** Logzeile ohne Zeit und Quelle: „2026/12/29 07:19:11 - LFA1 lesen - ERROR: …“ wird zu „ERROR: …“ */
export const LOG_LINE = /^(\d{4}\/\d{2}\/\d{2}) (\d{2}:\d{2}:\d{2}) - (.+?) - (.*)$/;
export const plainLine = (line) => (LOG_LINE.exec(line)?.[4] ?? line).replace(/^(ERROR|FEHLER): /, '');

// --- Parameter als Text -----------------------------------------------------------------------

export const toLines = (object) => Object.entries(object || {}).map(([k, v]) => `${k}=${v}`).join('\n');
export function fromLines(text) {
  const result = {};
  for (const line of text.split('\n').map((l) => l.trim())) {
    if (!line || line.startsWith('#')) continue;
    const at = line.indexOf('=');
    if (at < 1) throw new Error(`Zeile „${line}“: erwartet NAME=Wert`);
    result[line.slice(0, at).trim()] = line.slice(at + 1).trim();
  }
  return result;
}
export const toList = (text) => text.split(/[,;]/).map((t) => t.trim()).filter(Boolean);
