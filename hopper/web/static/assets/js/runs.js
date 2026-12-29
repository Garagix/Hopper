// Alle Läufe, neueste zuerst, nach Tagen gruppiert.
import { breakable, card, capital, chip, count, clock, day, duration, elapsed, get, head, html, isDone, isoDay, longDay, may, options, runHref, segments, trigger } from './core.js';
import { deleteRuns } from './actions.js';
import { icon } from './icons.js';

const LIMIT = 500;
const FILTERS = {
  all: ['Alle', () => true],
  active: ['Läuft', (r) => !isDone(r)],
  failed: ['Fehler', (r) => ['failed', 'lost'].includes(r.status)],
  skipped: ['Übersprungen', (r) => r.status === 'skipped'],
};

export default async function runs(view, _, query) {
  const state = { job: query.get('job') || '', days: '7', filter: query.get('filter') || 'all' };
  let items = [];
  let jobs = [];
  const shown = () => items.filter(FILTERS[state.filter][1]);
  const draw = () => view.show(page(shown(), items, jobs, state));
  const load = async () => {
    const [list, all] = await Promise.all([
      get(`/api/runs?days=${state.days}&limit=${LIMIT}&job=${encodeURIComponent(state.job)}`), get('/api/jobs')]);
    items = list.items;
    jobs = all.items.map((j) => j.name);
    draw();
  };
  view.actions = {
    filter: (el) => { state.filter = el.dataset.value; draw(); },
    remove: async () => { if (await deleteRuns(shown().filter(isDone).map((r) => r.id))) await load(); },
  };
  view.root.addEventListener('change', (event) => {
    if (!['job', 'days'].includes(event.target.id)) return;
    state[event.target.id] = event.target.value;
    load();
  });
  await view.refresh(load);
  view.every(10_000, draw);
}

function page(shown, items, jobs, state) {
  const names = [...new Set([...jobs, state.job].filter(Boolean))].sort();
  const byDay = Object.groupBy(shown, (r) => isoDay(r.queuedAt));
  const done = shown.filter(isDone).length;
  return html`
    ${head('Läufe', 'Neueste zuerst, die Liste aktualisiert sich selbst')}
    <div class="toolbar">
      <label>Job<select id="job">${options([['', 'Alle Jobs'], ...names.map((n) => [n, n])], state.job)}</select></label>
      <label>Zeitraum<select id="days">${options([['1', 'Letzte 24 Stunden'], ['7', 'Letzte 7 Tage'], ['31', 'Letzte 31 Tage'], ['365', 'Letztes Jahr']], state.days)}</select></label>
      ${segments('filter', Object.entries(FILTERS).map(([key, [text]]) => [key, text]), state.filter, 'Status')}
      ${may('admin') && done > 0 && html`<button class="danger" data-do="remove">Angezeigte löschen</button>`}</div>
    ${items.length === LIMIT && html`<p class="mut small">Es sind nur die neuesten ${LIMIT} Läufe geladen. Zeitraum oder Job eingrenzen, um ältere zu sehen.</p>`}
    ${!shown.length && card('Keine Läufe', html`<p class="mut">In diesem Zeitraum gibt es keinen passenden Lauf.</p>`)}
    ${Object.keys(byDay).sort().reverse().map((d) => {
      const first = byDay[d][0].queuedAt;
      const near = day(first);
      return card(html`${/^(heute|gestern)$/.test(near) ? `${capital(near)}, ` : ''}${longDay(first)} <small>${count(byDay[d].length, 'Lauf', 'Läufe')}</small>`, runTable(byDay[d]));
    })}`;
}

/** withJob = false: Tabelle auf der Seite eines Jobs, dort steht statt des Jobs der Tag. */
export const runTable = (list, withJob = true) => html`<div class="scroll"><table class="table-runs">
  <thead><tr><th>${withJob ? 'Job' : 'Tag'}</th><th>Status</th><th>Start</th><th>Dauer</th><th>Auslöser</th></tr></thead>
  <tbody>${list.map((r) => {
    const took = elapsed(r);
    const extra = [!isDone(r) && r.expectedMs && took > r.expectedMs && 'länger als üblich', r.attempt > 1 && count(r.attempt, 'Versuch', 'Versuche')].filter(Boolean);
    return html`<tr><th scope="row"><a href="${runHref(r.id)}">${withJob ? breakable(r.job) : capital(day(r.queuedAt))}</a></th><td>${chip(r.status)}</td>
      <td title="Eingereiht ${clock(r.queuedAt)}">${r.startedAt ? clock(r.startedAt) : '–'}</td>
      <td>${[took > 0 ? duration(took) : '–', ...extra].join(', ')}${r.waitReason && r.status === 'queued' && html`<div class="sub">${r.waitReason}</div>`}</td>
      <td><div class="with-icon">${icon(r.trigger)}<span>${trigger(r)}</span></div></td></tr>`;
  })}</tbody></table></div>`;
