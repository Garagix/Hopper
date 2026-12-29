// Start und Navigation: Der Teil der Adresse nach # bestimmt die Seite.
import { $, $$, app, connect, html, loadMe, ROLE_NAMES, may, toast, View } from './js/core.js';

const PAGES = [
  // Muster, Datei, Bereich in der Navigation. Jede Seite wird erst beim ersten Öffnen geladen.
  [/^\/?$/, './js/home.js', 'home'],
  [/^\/jobs$/, './js/jobs.js', 'jobs'],
  [/^\/jobs\/(neu)$/, './js/edit.js', 'jobs'],
  [/^\/jobs\/([^/]+)\/bearbeiten$/, './js/edit.js', 'jobs'],
  [/^\/jobs\/([^/]+)$/, './js/job.js', 'jobs'],
  [/^\/runs$/, './js/runs.js', 'runs'],
  [/^\/runs\/([^/]+)$/, './js/run.js', 'runs'],
  [/^\/flow$/, './js/flow.js', 'flow'],
  [/^\/admin(?:\/(\w+))?$/, './js/admin.js', 'admin'],
  [/^\/account$/, './js/account.js', ''],
];
let view = null;

async function openPage() {
  const [path, query] = (location.hash.slice(1) || '/').split('?');
  view?.close();
  $('#dialog').close();
  $('#account-menu').hidePopover();
  // Neues Element je Seite: Eine langsame Antwort der alten Seite kann die neue nicht überschreiben
  const page = document.createElement('main');
  page.id = 'page';
  page.tabIndex = -1;
  const current = view = new View(page);
  const found = PAGES.map(([pattern, file, area]) => ({ match: path.match(pattern), file, area })).find((p) => p.match);
  $$('nav [data-nav]').forEach((a) => {
    if (a.dataset.nav === found?.area) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
  try {
    if (!found) throw new Error('Diese Seite gibt es nicht.');
    const module = await import(found.file);
    if (!current.open) return;
    const ready = module.default(current, decodeURIComponent(found.match[1] ?? ''), new URLSearchParams(query));
    $('#page').replaceWith(page);
    window.scrollTo(0, 0);
    page.focus({ preventScroll: true });
    await ready;
    const title = $('h1', page)?.firstChild?.textContent.trim();
    if (current.open) document.title = title ? `${title} · Hopper` : 'Hopper';
  } catch (e) {
    if (!page.isConnected && current.open) $('#page').replaceWith(page);
    current.show(html`<div class="banner bad">${e.message}</div>`);
  }
}

// Knöpfe rufen über data-do die gleichnamige Aktion der offenen Seite auf
document.addEventListener('click', (event) => {
  const el = event.target.closest('[data-do]');
  if (!el || el.disabled || !view) return;
  const action = view.actions[el.dataset.do];
  if (action) Promise.resolve(action(el, event)).catch((e) => toast(e.message, true));
});

/** Zeigt, wer angemeldet ist. Läuft auch, wenn ein Admin den Namen ändert. */
function showMe() {
  const { user, host } = app.me;
  const name = user.name || user.username;
  const words = name.split(/[\s._-]+/).filter(Boolean);
  const texts = {
    name, role: ROLE_NAMES[user.role], login: `Angemeldet als ${user.username}`, host: `Server ${host}`,
    initials: (words.length > 1 ? words[0][0] + words.at(-1)[0] : name.slice(0, 2)).toUpperCase(),
  };
  $$('[data-me]').forEach((el) => { el.textContent = texts[el.dataset.me]; });
  $('.user').title = `${name}, ${texts.role}`;
  $('[data-nav=admin]').hidden = !may('admin');
}

await loadMe();
try {
  new Intl.DateTimeFormat('de-DE', { timeZone: app.me.timeZone });
  app.tz = app.me.timeZone;
} catch { /* dem Browser unbekannt, dann Europe/Berlin */ }
window.Theme.apply(app.me.theme || app.me.defaultTheme);
showMe();
app.meChanged = showMe;
connect();
window.addEventListener('hashchange', openPage);
openPage();
