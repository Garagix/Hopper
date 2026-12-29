// Ein Lauf: Fehlerursache oben, Schritte links, Log rechts.
import { $, breakable, card, chip, clock, count, duration, elapsed, capital, get, head, html, isDone, jobLink, kind, may, plainLine, render, runHref, STATUS, toLines, trigger, url, when } from './core.js';
import { deleteRuns, repeatRun, stopRun } from './actions.js';
import { facts } from './job.js';
import { LogView } from './log.js';
import { stepIcon } from './icons.js';

export default async function run(view, id, query) {
  let data = null;
  let offset = -1;
  let quiet = 0; // so oft kam nach dem Ende des Laufs nichts Neues mehr
  view.show(html`<div id="run-top" class="run-part"></div>
    <div class="columns"><div id="run-side" class="slim run-part"></div>
    ${card('Log', html`<div class="log-tools"><input type="search" id="log-search" placeholder="Im Log suchen" aria-label="Im Log suchen">
      <label class="check"><input type="checkbox" id="log-errors">Nur Fehler und Warnungen</label><label class="check"><input type="checkbox" id="log-wrap">Zeilen umbrechen</label></div>
      <div class="log" id="log" tabindex="0"></div>
      <p class="hint">Ein Klick auf eine Zeilennummer kopiert einen Link auf genau diese Stelle.</p>`,
    { cls: 'wide', right: html`<div class="buttons"><button class="small" data-do="error" data-value="-1">Voriger Fehler</button><button class="small" data-do="error" data-value="1">Nächster Fehler</button>
      <a class="button small" href="/api/runs/${id}/log/download">Herunterladen</a></div>` })}</div>`);
  const log = new LogView($('#log', view.root), { jump: Number(query.get('z')) || 0, isDone: () => isDone(data) });

  const draw = () => {
    if (!data || !view.open) return;
    render($('#run-top', view.root), top(data));
    render($('#run-side', view.root), side(data));
  };
  const load = async () => {
    if (data && isDone(data) && quiet >= 2) return;
    data = (await get(url`/api/runs/${id}`)).run;
    draw();
    const chunk = await get(url`/api/runs/${id}/log?offset=${offset}`);
    if (!view.open) return;
    const first = offset < 0;
    offset = chunk.offset;
    if (chunk.text || first) log.append(chunk.text, first && chunk.truncated);
    if (first) log.start();
    if (chunk.text && chunk.offset < chunk.size) await load(); // große Logs kommen in Stücken
    // Nach dem Ende schreibt der Worker noch Schlusszeilen
    quiet = isDone(data) && !chunk.text ? quiet + 1 : 0;
  };

  view.actions = {
    stop: async () => { if (await stopRun(id)) await load(); },
    repeat: (el) => repeatRun(id, Number(el.dataset.value)),
    remove: async () => { if (await deleteRuns([id])) location.hash = '#/runs'; },
    step: (el) => log.showStep(Number(el.dataset.value)),
    error: (el) => log.nextError(Number(el.dataset.value)),
  };
  const search = () => log.search({ text: $('#log-search', view.root).value, errors: $('#log-errors', view.root).checked });
  let timer;
  view.root.addEventListener('input', (event) => {
    if (event.target.id === 'log-search') { clearTimeout(timer); timer = setTimeout(search, 200); }
    if (event.target.id === 'log-errors') search();
    if (event.target.id === 'log-wrap') $('#log', view.root).classList.toggle('wrap', event.target.checked);
  });
  await view.refresh(load, (type, changes) => type === 'runs' && [...changes.changed, ...changes.gone].includes(id));
  view.every(1000, draw);
}

const failedStep = (r) => r.steps.findIndex((s) => ['failed', 'lost'].includes(s.status));

function top(r) {
  const done = isDone(r);
  const failed = failedStep(r);
  const time = r.startedAt ? `${when(r.startedAt)}${r.endedAt ? ` bis ${clock(r.endedAt)}` : ''}, ${duration(elapsed(r))}` : `eingereiht ${when(r.queuedAt)}`;
  const causes = [...new Set(r.errorLines.map(plainLine))].slice(0, 3);
  return html`${head(html`${breakable(r.job)} ${chip(r.status)}`, `${capital(time)}, Auslöser: ${trigger(r)}`, html`
      ${may('operator') && (done ? html`${failed > 0 && html`<button class="primary" data-do="repeat" data-value="${failed}">Ab Schritt ${failed + 1} wiederholen</button>`}
        <button data-do="repeat" data-value="0">${failed > 0 ? 'Alles neu starten' : 'Erneut starten'}</button>` : html`<button class="danger" data-do="stop">Abbrechen</button>`)}
      ${may('admin') && done && html`<button class="danger" data-do="remove">Löschen</button>`}`,
    html`<a href="#/runs">Läufe</a> / ${jobLink(r.job)}`)}
    ${['failed', 'lost'].includes(r.status) && html`<div class="banner bad" role="alert"><b>${failed >= 0 ? `Schritt ${failed + 1} ist fehlgeschlagen: ${r.steps[failed].file}` : 'Der Lauf ist fehlgeschlagen'}</b>
      <div>${causes.length ? causes.join('\n') : r.message}</div></div>`}
    ${r.status === 'queued' && html`<div class="banner wait"><b>Der Lauf wartet</b><div>${r.waitReason || 'Er startet gleich.'}${r.waitFor && html` <a href="${runHref(r.waitFor)}">Diesen Lauf ansehen</a>`}</div></div>`}
    ${!done && r.unusualAfterMs > 0 && elapsed(r) > r.unusualAfterMs && html`<div class="banner wait"><b>Der Lauf dauert länger als üblich</b><div>Üblich sind ${duration(r.expectedMs)}.</div></div>`}`;
}

function side(r) {
  const types = r.jobSnapshot?.steps ?? [];
  const causes = r.errorLines.length > 0;
  return html`${card('Schritte', html`<ol class="steps">${r.steps.map((s, i) => {
    const took = s.startedAt ? (s.endedAt || Date.now()) - s.startedAt : 0;
    const notes = [STATUS[s.status][0], took > 0 && duration(took), s.attempts > 1 && count(s.attempts, 'Versuch', 'Versuche'), s.exitCode > 0 && `Exit-Code ${s.exitCode}`];
    return html`<li class="${kind(s.status)}"><button class="plain" data-do="step" data-value="${i}" title="Im Log zeigen">${stepIcon(types[i]?.type)}<span>${i + 1}. ${s.file}</span></button>
      <div class="small text-${kind(s.status)}">${notes.filter(Boolean).join(', ')}</div></li>`;
  })}</ol>`)}
    ${card('Einzelheiten', facts([
      ['Eingereiht', when(r.queuedAt)],
      ['Geplant für', r.scheduledFor > 0 && when(r.scheduledFor)],
      ['Gewartet', r.startedAt - r.queuedAt > 60_000 && duration(r.startedAt - r.queuedAt)],
      ['Üblich sind', r.expectedMs > 0 && duration(r.expectedMs)],
      ['Versuch', r.attempt > 0 && `${r.attempt} von ${r.maxAttempts}`],
      ['Exit-Code', r.exitCode !== null && String(r.exitCode)],
      ['Parameter', Object.keys(r.parameters).length > 0 && html`<code>${toLines(r.parameters).replaceAll('\n', ', ')}</code>`],
      ['Hinweis', !(causes && r.status === 'failed') && r.message],
      ['Server', r.host],
      ['Lauf-ID', html`<code>${r.id}</code>`],
    ]))}`;
}
