// Übersicht: Kennzahlen, Tagesplan, was Aufmerksamkeit braucht und was gerade läuft.
import { capital, card, chip, clock, count, duration, elapsed, get, head, html, jobLink, longDay, may, percent, plainLine, runHref, segments, STATUS, when } from './core.js';
import { repeatRun, startJob } from './actions.js';
import { planCard, windowStart } from './plan.js';

const HOUR = 3_600_000;

export default async function home(view) {
  let scope = may('admin') ? 'all' : 'mine';
  let hours = 6;
  let moved = 0; // verschoben um so viele ms, 0 = das Fenster wandert mit der Zeit
  let showAll = false;
  let data = null;
  let plan = null;

  const start = () => windowStart(Date.now(), hours) + moved;
  const loadPlan = async () => {
    const from = start();
    plan = (await get(`/api/plan?start=${from}&end=${from + hours * HOUR}`)).items;
  };
  const load = async () => {
    const [d] = await Promise.all([get(`/api/dashboard?scope=${scope}`), loadPlan()]);
    data = d;
    draw();
  };
  const draw = () => { if (data) view.show(page(data, plan, { scope, hours, moved, showAll, start: start() })); };

  const move = async (step) => { moved += step * (hours === 6 ? 3 : 24) * HOUR; await loadPlan(); draw(); };
  view.actions = {
    scope: (el) => { scope = el.dataset.value; return load(); },
    hours: async (el) => { hours = Number(el.dataset.value); moved = 0; await loadPlan(); draw(); },
    earlier: () => move(-1),
    later: () => move(1),
    now: async () => { moved = 0; await loadPlan(); draw(); },
    all: () => { showAll = !showAll; draw(); },
    start: (el) => startJob(el.dataset.name),
    repeat: (el) => repeatRun(el.dataset.name, Number(el.dataset.value)),
  };
  await view.refresh(load);
  view.every(10_000, draw); // Balken und Dauer wachsen mit der Uhr
  window.addEventListener('resize', draw); // andere Breite, andere Beschriftung im Tagesplan
  view.closers.push(() => window.removeEventListener('resize', draw));
}

function page(d, plan, state) {
  const now = Date.now();
  const mine = state.scope === 'mine';
  const names = new Set(d.jobNames);
  const slow = d.running.filter((r) => r.expectedMs && elapsed(r) > r.expectedMs);
  const deadlines = d.deadlinesToday;
  const missed = deadlines.filter((f) => f.state === 'missed').length;
  const chart = planCard(mine ? plan.filter((p) => names.has(p.job)) : plan, state.start, state.hours, now, state.showAll);
  const end = state.start + state.hours * HOUR;
  return html`
    ${head('Übersicht', `${longDay(now)}, ${clock(now)} Uhr`, segments('scope', [['all', 'Alle Jobs'], ['mine', 'Meine Jobs']], state.scope, 'Welche Jobs'))}
    ${d.problem && html`<div class="banner bad" role="alert"><b>Der Job-Ordner ist nicht erreichbar</b><div>${d.problem} Es gilt der zuletzt gelesene Stand.</div></div>`}
    ${mine && !d.jobs && html`<div class="banner">Dir ist noch kein Job zugeordnet. Ein Admin trägt dich im Job unter „Verantwortlich“ ein.</div>`}
    <div class="kpis">
      ${kpi('Offene Fehler', d.redJobs.length, d.redJobs.length === 1 ? 'Job' : 'Jobs', d.redJobs.length ? 'Letzter Lauf fehlgeschlagen' : 'kein Job mit Fehler', d.redJobs.length > 0)}
      ${kpi('Läuft jetzt', d.running.length, `von ${count(d.maxParallelRuns, 'Platz', 'Plätzen')}`, slow.length ? `${count(slow.length, 'Lauf', 'Läufe')} länger als üblich` : d.queued.length ? `${count(d.queued.length, 'Lauf wartet', 'Läufe warten')}` : d.running.length ? 'alle im üblichen Rahmen' : 'gerade kein Lauf')}
      ${kpi('Fristen heute', deadlines.filter((f) => f.state === 'ok').length, `von ${deadlines.length} erfüllt`, missed ? `${missed} verpasst` : 'keine verpasst', missed > 0)}
      ${kpi('Erfolgsquote, 7 Tage', percent(d.successRate), '', d.runs7d ? `${d.success7d} von ${count(d.runs7d, 'Lauf', 'Läufen')}` : 'noch keine Läufe')}
    </div>
    ${card(html`Tagesplan <small>${capital(when(state.start))} bis ${clock(end)}</small>`, html`
      <div class="legend"><span>Balkenlänge = Laufzeit</span><span><i class="fill-ok"></i>erfolgreich</span><span><i class="fill-bad"></i>fehlgeschlagen</span>
        <span><i class="fill-run"></i>läuft</span><span><i class="dashed"></i>übliche Dauer</span></div><br>
      ${chart.body}
      ${chart.idle > 0 && html`<button class="plain mut small" data-do="all">${state.showAll ? 'Jobs ohne Lauf in diesem Zeitraum ausblenden' : `${count(chart.idle, 'weiterer Job', 'weitere Jobs')} ohne Lauf in diesem Zeitraum`}</button>`}`,
    { right: html`<div class="buttons"><button class="small" data-do="earlier">Früher</button>
      ${segments('hours', [['6', '6 Stunden'], ['24', 'Ganzer Tag']], String(state.hours), 'Zeitraum')}
      <button class="small" data-do="later">Später</button>${state.moved !== 0 && html`<button class="small" data-do="now">Jetzt</button>`}</div>` })}
    <div class="columns">
      ${card('Braucht Aufmerksamkeit', attention(d))}
      ${card('Läuft gerade', running(d))}
    </div>`;
}

const kpi = (title, value, unit, note, bad = false) => html`<div class="card kpi"><span>${title}</span>
  <strong class="${bad && 'bad'}">${value} <small>${unit}</small></strong>${note}</div>`;

function attention(d) {
  const other = d.deadlinesToday.filter((f) => f.state === 'missed' && !d.redJobs.includes(f.job));
  if (!d.attention.length && !other.length && !d.jobsInvalid) return html`<p class="mut">Nichts offen.</p>`;
  return html`<ul class="rows">
    ${d.attention.map((a) => html`<li><div class="grow"><div class="title">${jobLink(a.job)}${chip(a.status)}</div>
      <div class="note">${capital(when(a.endedAt))}${a.failedStep !== null && `, Schritt ${a.failedStep + 1}`}${a.reason && `: ${plainLine(a.reason)}`}${a.deadlineMissed && html`<br>Frist verpasst`}</div></div>
      <div class="buttons"><a class="button small" href="${runHref(a.id)}">Log ansehen</a>
        ${may('operator') && html`<button class="small" data-do="repeat" data-name="${a.id}" data-value="${a.failedStep ?? 0}">Wiederholen</button>`}</div></li>`)}
    ${other.map((f) => html`<li><div class="grow"><div class="title">${jobLink(f.job)}<span class="chip bad">Frist verpasst</span></div>
      <div class="note">Sollte bis ${f.deadline} Uhr erfolgreich fertig sein</div></div>
      ${may('operator') && html`<button class="small" data-do="start" data-name="${f.job}">Starten</button>`}</li>`)}
    ${d.jobsInvalid > 0 && html`<li><div class="grow"><div class="title">${count(d.jobsInvalid, 'Job ist fehlerhaft', 'Jobs sind fehlerhaft')}</div>
      <div class="note">${d.jobsInvalid === 1 ? 'Er startet' : 'Sie starten'} erst, wenn die Fehler behoben sind.</div></div><a class="button small" href="#/jobs?filter=invalid">Ansehen</a></li>`}</ul>`;
}

function running(d) {
  if (!d.running.length && !d.queued.length) {
    const next = d.next[0];
    return html`<p class="mut">Gerade läuft kein Job.${next && html` Als Nächstes startet ${jobLink(next.job)} ${when(next.at)}.`}</p>`;
  }
  return html`<ul class="rows">
    ${d.running.map((r) => {
      const took = elapsed(r);
      const share = r.expectedMs ? Math.min((100 * took) / r.expectedMs, 100) : 100;
      const late = r.expectedMs && took > r.expectedMs;
      return html`<li><div class="grow"><div class="title"><a href="${runHref(r.id)}">${r.job}</a>${r.status !== 'running' && html`<span class="mut small">${STATUS[r.status][0]}</span>`}</div>
        <div class="meter"><span class="${late ? 'fill-wait' : 'fill-run'}" data-style="width:${share}%"></span></div>
        <div class="mut small">${took ? `${duration(took)}${r.expectedMs ? `, üblich sind ${duration(r.expectedMs)}` : ''}` : 'startet'}${r.attempt > 1 && `, Versuch ${r.attempt} von ${r.maxAttempts}`}</div></div></li>`;
    })}
    ${d.queued.map((r) => html`<li><div class="grow"><div class="title"><a href="${runHref(r.id)}">${r.job}</a>${chip('queued')}</div>
      <div class="note">${r.waitReason || 'startet gleich'}</div></div></li>`)}</ul>`;
}
