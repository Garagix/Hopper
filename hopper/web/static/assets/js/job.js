// Ein Job: letzte Läufe als Raster, Zeitplan und Verlauf der Änderungen.
import { $, api, attempt, breakable, capital, card, clock, confirm, count, dialog, duration, elapsed, get, head, html, isoDay, jobLinks, kind, may, runHref, segments, toLines, url, when, word } from './core.js';
import { days, describe, localStamp } from './schedule.js';
import { setEnabled, startJob } from './actions.js';
import { runTable } from './runs.js';
import { CROSS, stepType } from './icons.js';

const MINUTE = 60000;
const ON_ERROR = { continue: 'bei Fehler weiter', ignore: 'Fehler wird ignoriert' };
const TABS = [['runs', 'Läufe'], ['plan', 'Zeitplan'], ['history', 'Verlauf der Änderungen']];

export default async function job(view, name) {
  let tab = 'runs';
  let data = null;
  const draw = () => { if (data) view.show(page(data, tab)); };
  const load = async () => {
    const [detail, runs, list, history, owners] = await Promise.all([
      get(url`/api/jobs/${name}`), get(url`/api/runs?job=${name}&days=400&limit=30&steps=1`), get('/api/jobs'),
      get(url`/api/jobs/${name}/history`), get('/api/owners')]);
    data = {
      ...detail, runs: runs.items, history: history.items,
      info: list.items.find((j) => j.name === detail.job.name) ?? { nextRuns: [] },
      followers: list.items.filter((j) => j.after.includes(detail.job.name)).map((j) => j.name),
      owner: owners.items.find((o) => o.username.toLowerCase() === detail.job.owner.toLowerCase())?.name || detail.job.owner,
    };
    draw();
  };
  view.actions = {
    tab: (el) => { tab = el.dataset.value; draw(); },
    start: () => startJob(name),
    toggle: async () => { if (await setEnabled(name, !data.job.enabled)) await load(); },
    newKey: async () => {
      const make = () => api('POST', url`/api/jobs/${name}/webhook-token`);
      const key = data.triggers.webhook.tokenSet
        ? await confirm('Neuen Schlüssel erzeugen?', 'Der alte Schlüssel gilt danach nicht mehr.', 'Erzeugen', make)
        : await attempt(make);
      if (key) await showKey(key);
      await load();
    },
    removeKey: async () => {
      if (await confirm('Schlüssel löschen?', 'Aufrufe von außen werden danach abgewiesen.', 'Löschen',
        () => api('DELETE', url`/api/jobs/${name}/webhook-token`))) await load();
    },
    restore: async (el) => {
      const version = data.history.find((v) => v.id === Number(el.dataset.value));
      if (await confirm('Diesen Stand wiederherstellen?', `Der Job sieht danach wieder so aus wie am ${when(version.at)}.`, 'Wiederherstellen',
        () => api('PUT', url`/api/jobs/${name}`, { ...JSON.parse(version.content), name }))) await load();
    },
  };
  await view.refresh(load);
  view.every(10_000, draw);
  window.addEventListener('resize', draw); // andere Breite, andere Zahl von Läufen
  view.closers.push(() => window.removeEventListener('resize', draw));
}

function page(d, tab) {
  const { job } = d;
  return html`
    ${head(html`${breakable(job.name)}${!job.enabled && html` <span class="chip">pausiert</span>`}`,
      [job.description, job.project && `Hop-Projekt ${job.project}`].filter(Boolean).join(', '), html`
      ${may('admin') && html`<a class="button" href="#/jobs/${encodeURIComponent(job.name)}/bearbeiten">Bearbeiten</a>`}
      ${may('operator') && html`<button data-do="toggle">${job.enabled ? 'Pausieren' : 'Aktivieren'}</button>
        <button class="primary" data-do="start"${d.errors.length > 0 && html` disabled`}>Jetzt starten</button>`}`, html`<a href="#/jobs">Jobs</a>`)}
    ${d.errors.length > 0 && html`<div class="banner bad" role="alert"><b>Der Job ist fehlerhaft und startet nicht</b><div>${d.errors.join('\n')}</div></div>`}
    ${d.warnings.length > 0 && html`<div class="banner wait"><div>${d.warnings.join('\n')}</div></div>`}
    <div>${segments('tab', TABS, tab, 'Ansicht')}</div>
    ${tab === 'runs' && runsTab(d)}${tab === 'plan' && planTab(d)}${tab === 'history' && historyTab(d)}`;
}

function runsTab(d) {
  const recent = d.runs.filter((r) => r.startedAt).slice(0, fitting()).reverse();
  return html`
    ${card(recent.length ? `Letzte ${count(recent.length, 'Lauf', 'Läufe')}`.replace('Letzte 1 Lauf', 'Letzter Lauf') : 'Letzte Läufe', recent.length ? grid(recent) : html`<p class="mut">Der Job ist noch nicht gelaufen.</p>`, { right: html`
      <div class="legend"><span><i class="fill-ok"></i>erfolgreich</span><span><i class="fill-bad"></i>fehlgeschlagen</span><span><i class="fill-run"></i>läuft</span><span><i class="outline"></i>übersprungen</span></div>` })}
    <div class="columns">
      ${card('Schritte', html`<ol class="rows">${d.job.steps.map(step)}</ol>`)}
      ${card('Einstellungen', facts(settings(d)))}</div>
    ${d.runs.length > 0 && card('Alle Läufe', html`${runTable(d.runs.slice(0, 10), false)}<p><a href="#/runs?job=${encodeURIComponent(d.job.name)}">Alle Läufe dieses Jobs</a></p>`)}`;
}

/** So viele Läufe passen nebeneinander. Die neuesten sind so immer ohne Schieben zu sehen. */
const fitting = () => {
  const names = window.innerWidth <= 640 ? 130 : 220; // Breite der Schrittnamen und mindestens 28 px je Lauf, wie in app.css
  return Math.min(Math.max(Math.floor(($('#page').clientWidth - 110 - names) / 28), 5), 30);
};

/** Wie das Raster in Airflow: Spalten sind Läufe, Zeilen sind Schritte. So fällt auf, wenn immer derselbe Schritt klemmt. */
function grid(runs) {
  const axis = timeAxis(Math.max(...runs.map(elapsed), 1000));
  const rows = Math.max(...runs.map((r) => r.steps.length));
  // Beschriftung vom neuesten Lauf: Die Schritte können sich seither geändert haben
  const labels = Array.from({ length: rows }, (_, i) => runs.findLast((r) => r.steps[i])?.steps[i].label);
  const starts = startLabels(runs);
  return html`<div class="grid ${starts.withTime && 'with-time'}">
    <div class="grid-lines" aria-hidden="true">${axis.ticks.map((t) => html`<i data-style="bottom:${t.at}%"></i>`)}</div>
    <div class="grid-names"><div class="grid-axis" aria-hidden="true"><b>${axis.unit}</b>${axis.ticks.map((t) => html`<span data-style="bottom:${t.at}%">${t.value}</span>`)}</div>
      ${labels.map((label) => html`<div class="grid-name" title="${label}">${label}</div>`)}</div>
    ${runs.map((r, c) => {
      const text = `${capital(when(r.startedAt))}, ${duration(elapsed(r))}, ${word(r.status)}`;
      const failed = r.steps.findIndex((s) => kind(s.status) === 'bad');
      return html`<a class="grid-run" href="${runHref(r.id)}" title="${text}" aria-label="${text}${failed >= 0 && `, Schritt ${failed + 1} fehlgeschlagen`}">
        <span class="grid-bar"><i class="fill-${kind(r.status)}" data-style="height:${(100 * elapsed(r)) / axis.top}%"></i></span>
        ${labels.map((label, i) => {
          const status = r.steps[i]?.status;
          return html`<span class="grid-cell" title="${text}\n${label}: ${status ? word(status) : 'gab es nicht'}">${status && html`<i class="cell fill-${kind(status)}">${kind(status) === 'bad' && CROSS}</i>`}</span>`;
        })}<span class="grid-start">${starts.labels[c]}</span></a>`;
    })}
    <div class="grid-rest" aria-hidden="true"><span class="grid-bar"></span>${labels.map(() => html`<span class="grid-cell"></span>`)}</div></div>`;
}

/** Dauer-Achse mit runden Werten: höchstens vier Abschnitte, die Einheit steht einmal im Titel. */
function timeAxis(longest) {
  const [unit, size, steps] = longest < 2 * MINUTE ? ['Sekunden', 1000, [1, 2, 5, 10, 15, 30]]
    : longest < 180 * MINUTE ? ['Minuten', MINUTE, [1, 2, 5, 10, 15, 30, 45]]
      : ['Stunden', 60 * MINUTE, [1, 2, 3, 6, 12, 24]];
  const step = steps.find((n) => n * size * 4 >= longest) ?? Math.ceil(longest / size / 4);
  const parts = Math.ceil(longest / size / step);
  return { unit, top: parts * step * size, ticks: Array.from({ length: parts + 1 }, (_, i) => ({ value: i * step, at: (100 * i) / parts })) };
}

/** Jeder Lauf trägt sein eigenes Datum. Die Uhrzeit kommt dazu, sobald ein Tag mehrere Läufe hat. */
function startLabels(runs) {
  const dates = runs.map((r) => isoDay(r.startedAt).split('-'));
  const withTime = new Set(dates.map(String)).size < runs.length;
  return { withTime, labels: runs.map((r, i) => `${dates[i][2]}.${dates[i][1]}.${withTime ? ` ${clock(r.startedAt)}` : ''}`) };
}

function step(s, i) {
  const file = s.type === 'http' ? `${s.method} ${s.url}` : s.type === 'sql' ? s.procedure : s.file;
  const notes = [ON_ERROR[s.onError], s.connection && `Verbindung ${s.connection}`, s.project && `Projekt ${s.project}`, s.environment && `Environment ${s.environment}`,
    s.runConfig, toLines(s.parameters).replaceAll('\n', ', ')].filter(Boolean).join(', ');
  return html`<li><span class="number">${i + 1}</span><div class="grow">${s.name && html`<b>${s.name}</b>`}<div class="${s.name && 'mut small'} mono">${file}</div>
    ${notes && html`<div class="mut small">${notes}</div>`}</div><span class="mut small">${stepType(s.type)}</span></li>`;
}

export const facts = (items) => html`<dl class="facts">${items.filter(([, v]) => v).map(([k, v]) => html`<div><dt>${k}</dt><dd>${v}</dd></div>`)}</dl>`;

function settings({ job, triggers, followers, owner, file }) {
  const channels = job.alarm.map((c) => (c === 'teams' ? `Teams${job.alarmTeamsChannel && ` (${job.alarmTeamsChannel})`}` : `E-Mail${job.alarmEmailTo.length ? ` (${job.alarmEmailTo.join(', ')})` : ''}`));
  const key = triggers.webhook;
  return [
    ['Zeitplan', describe(job)],
    ['Startet nach', job.after.length > 0 && jobLinks(job.after)],
    ['Folgejobs', followers.length > 0 && jobLinks(followers)],
    ['Frist', job.deadline && `fertig bis ${job.deadline}, ${days(job.deadlineDays)}`],
    ['Wiederholung', job.retries ? `${job.retries} Mal, Abstand ${job.retryDelayMinutes} min` : 'keine'],
    ['Zeitlimit', [job.timeoutMinutes && `${job.timeoutMinutes} min je Schritt`, job.maxRunMinutes && `${job.maxRunMinutes} min insgesamt`].filter(Boolean).join(', ')],
    ['Warnung', [job.warnAfterMinutes && `ab ${job.warnAfterMinutes} min`, job.unusualAlarm && 'wenn deutlich länger als üblich'].filter(Boolean).join(' und ')],
    ['Wartezeit', job.maxWaitMinutes > 0 && `höchstens ${job.maxWaitMinutes} min`],
    ['Sperrgruppe', job.lockGroups.join(', ')],
    ['Parallel', job.allowParallel && 'mehrere Läufe gleichzeitig erlaubt'],
    ['Alarm', channels.length ? `${channels.join(' und ')}${job.alarmOnSuccess ? ', auch bei Erfolg' : ''}` : 'aus'],
    ['Webhook', !job.webhook ? 'aus' : html`${key.tokenSet ? `erlaubt, Schlüssel vom ${when(key.createdAt)}` : html`<span class="error">erlaubt, aber ohne Schlüssel</span>`}
      ${may('admin') && html`<div class="buttons"><button class="small" data-do="newKey">${key.tokenSet ? 'Neuer Schlüssel' : 'Schlüssel erzeugen'}</button>${key.tokenSet && html`<button class="small danger" data-do="removeKey">Löschen</button>`}</div>`}`],
    ['Parameter', Object.keys(job.parameters).length > 0 && html`<code>${toLines(job.parameters).replaceAll('\n', ', ')}</code>`],
    ['Environment', job.environment],
    ['Log-Level', job.logLevel],
    ['Verantwortlich', owner],
    ['Datei', html`<code>${file}</code>`],
  ];
}

function planTab({ job, info, triggers, errors }) {
  const misses = triggers.deadlineMisses.toReversed();
  return html`<div class="columns">
    ${card('Nächste Starts', info.nextRuns.length ? html`<ul class="rows">${info.nextRuns.map((t) => html`<li>${capital(when(t))}</li>`)}</ul>`
      : html`<p class="mut">${errors.length ? 'Der Job ist fehlerhaft.' : !job.enabled ? 'Der Job ist pausiert.' : 'Kein Start nach Zeitplan.'}</p>`)}
    ${card('Auslöser', facts([['Zeitplan', describe(job) || 'keiner'], ['Gilt ab', job.cronStartAt && localStamp(job.cronStartAt)],
      ['Startet nach', job.after.length > 0 && html`${jobLinks(job.after)}<div class="mut small">nach jedem erfolgreichen Lauf eines dieser Jobs</div>`], ['Webhook', job.webhook ? 'erlaubt' : 'aus']]))}
    ${card('Frist', html`<p>${job.deadline ? `Erfolgreich fertig bis ${job.deadline}, ${days(job.deadlineDays)}.` : 'Keine Frist.'}</p>
      ${misses.length > 0 && html`<h3>Zuletzt verpasst</h3><ul class="rows">${misses.map((m) => html`<li><div class="grow">${capital(when(m.at))}<div class="note">${m.reason}</div></div></li>`)}</ul>`}`)}</div>`;
}

function historyTab({ history }) {
  return card('Verlauf der Änderungen', html`<ol class="rows">${history.map((version, i) => {
    const before = history[i + 1];
    const title = version.content === null ? 'Datei gelöscht' : before && before.content !== null ? 'Geändert' : 'Erster bekannter Stand';
    return html`<li><div class="grow"><div class="title">${title}</div><div class="note">${capital(when(version.at))}, ${version.user || 'außerhalb der Weboberfläche'}</div>
      ${title === 'Geändert' && diff(before.content, version.content)}</div>
      ${i > 0 && version.content !== null && may('admin') && html`<button class="small" data-do="restore" data-value="${version.id}">Wiederherstellen</button>`}</li>`;
  })}</ol>`);
}

function diff(before, after) {
  let a, b;
  try { [a, b] = [JSON.parse(before), JSON.parse(after)]; } catch { return html`<div class="mut small">Die Datei war kein gültiges JSON.</div>`; }
  const text = (v) => (v === undefined ? '' : typeof v === 'string' ? v : JSON.stringify(v));
  const changed = [...new Set([...Object.keys(a), ...Object.keys(b)])].filter((k) => text(a[k]) !== text(b[k]));
  if (!changed.length) return html`<div class="mut small">Inhalt gleich, nur anders geschrieben.</div>`;
  return html`<dl class="diff">${changed.map((k) => html`<dt>${k}</dt><dd>${text(a[k]) && html`<del>${text(a[k])}</del> `}${text(b[k]) && html`<ins>${text(b[k])}</ins>`}</dd>`)}</dl>`;
}

function showKey({ token, url: address }) {
  const example = `Invoke-RestMethod -Method Post -Uri '${address}' -Headers @{ 'X-Hop-Token' = '${token}' } -ContentType 'application/json' -Body '{"parameters": {"STICHTAG": "2026-12-31"}}'`;
  return dialog({
    title: 'Webhook-Schlüssel', ok: 'Fertig', cancel: false,
    body: html`<p class="banner wait">Der Schlüssel ist nur jetzt zu sehen. Lege ihn sicher ab, zum Beispiel im Passwort-Tresor.</p><br>
      <label>Adresse<input class="mono" readonly value="${address}"></label>
      <label>Schlüssel<input class="mono" readonly value="${token}" name="token"></label>
      <label>Beispiel für PowerShell<textarea readonly>${example}</textarea></label>`,
    ready: (form) => form.elements.token.select(),
  });
}
