// Liste aller Jobs, gruppiert nach Hop-Projekt.
import { capital, card, chip, count, day, duration, elapsed, get, head, html, jobLink, kind, may, runHref, segments, when, word } from './core.js';
import { jobTrigger } from './schedule.js';
import { startJob } from './actions.js';

const failed = (job) => ['failed', 'lost'].includes(job.lastRun?.status);

export default async function jobs(view, _, query) {
  let filter = query.get('filter') || 'all';
  let search = '';
  let items = [];
  const draw = () => view.show(page(items, filter, search));
  view.actions = {
    filter: (el) => { filter = el.dataset.value; draw(); },
    start: (el) => startJob(el.dataset.name),
  };
  view.root.addEventListener('input', (event) => {
    if (event.target.id !== 'search') return;
    search = event.target.value;
    draw();
  });
  await view.refresh(async () => {
    ({ items } = await get('/api/jobs'));
    draw();
  });
}

function page(items, filter, search) {
  const filters = {
    all: ['Alle', () => true],
    failed: ['Fehler', failed],
    active: ['Läuft', (j) => j.active > 0],
    paused: ['Pausiert', (j) => !j.enabled],
    invalid: ['Fehlerhaft', (j) => j.errors.length > 0],
  };
  const shownFilters = Object.entries(filters).filter(([key]) => key !== 'invalid' || filter === key || items.some(filters.invalid[1]));
  const needle = search.toLowerCase();
  const found = items.filter((j) => filters[filter][1](j) && [j.name, j.description, j.owner].some((t) => t.toLowerCase().includes(needle)));
  const groups = Object.groupBy(found, (j) => j.project || 'ohne Hop-Projekt');
  return html`
    ${head('Jobs', 'Gruppiert nach Hop-Projekt', may('admin') && html`<a class="button" href="#/jobs/neu">Neuer Job</a>`)}
    <div class="toolbar"><label>Suchen<input type="search" id="search" value="${search}" placeholder="Name oder Beschreibung"></label>
      ${segments('filter', shownFilters.map(([key, [text, test]]) => [key, `${text} ${items.filter(test).length}`]), filter, 'Status')}</div>
    ${!found.length && card(items.length ? 'Kein passender Job' : 'Noch keine Jobs', html`<p class="mut">${items.length ? 'Suche oder Filter ändern.' : 'Lege den ersten Job an oder kopiere vorhandene Job-Dateien in den Job-Ordner.'}</p>`)}
    ${Object.keys(groups).sort().map((project) => {
      const environments = [...new Set(groups[project].map((j) => j.environment).filter(Boolean))];
      return card(html`${project} <small>${environments.length > 0 && `Environment ${environments.join(', ')}, `}${count(groups[project].length, 'Job', 'Jobs')}</small>`, html`
        <div class="scroll"><table class="table-jobs"><thead><tr><th>Job</th><th>Auslöser</th><th>Nächster Lauf</th><th>Letzter Lauf</th><th>Letzte 14 Läufe</th><th></th></tr></thead>
          <tbody>${groups[project].map(row)}</tbody></table></div>`);
    })}`;
}

function row(job) {
  const last = job.lastRun;
  const next = job.errors.length ? 'startet nicht' : !job.enabled ? 'pausiert' : job.nextRuns.length ? when(job.nextRuns[0]) : job.after.length ? 'nach Vorgänger' : '–';
  return html`<tr>
    <th scope="row">${jobLink(job.name)}<div class="sub">${job.description}</div>
      ${job.errors.length > 0 && html`<div class="sub error">${job.errors[0]}</div>`}${job.warnings.length > 0 && html`<div class="sub text-wait">${job.warnings[0]}</div>`}</th>
    <td>${jobTrigger(job)}</td><td>${next}</td>
    <td>${last ? html`<a href="${runHref(last.id)}">${chip(last.status)}</a><div class="sub">${last.endedAt ? day(last.startedAt || last.queuedAt) : 'seit'}${elapsed(last) > 0 && `${last.endedAt ? ',' : ''} ${duration(elapsed(last))}`}</div>` : '–'}</td>
    <td>${strip(job.history)}</td>
    <td><div class="buttons">${may('operator') && html`<button class="small" data-do="start" data-name="${job.name}"${job.errors.length > 0 && html` disabled`}>Starten</button>`}</div></td></tr>`;
}

function strip(history) {
  const runs = history.slice(0, 14).reverse();
  if (!runs.length) return html`<span class="mut">–</span>`;
  const label = capital(runs.map((r) => word(r.status)).join(', '));
  return html`<span class="strip" role="img" aria-label="Älteste zuerst: ${label}">${runs.map((r) => html`<span class="fill-${kind(r.status)}" title="${word(r.status)}, ${duration(r.seconds * 1000)}"></span>`)}</span>`;
}
