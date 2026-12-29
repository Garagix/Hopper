// Ablauf: Welcher Job startet nach welchem, und wie weit ist die Kette gekommen?
import { capital, card, clock, count, day, duration, elapsed, get, head, html, isDone, kind, runHref, segments, when, word } from './core.js';
import { describe } from './schedule.js';

const WIDTH = 232;
const HEIGHT = 112;
const GAP_X = 83;
const GAP_Y = 32;
const LEFT = 172; // Platz für die Startzeit

export default async function flow(view, _, query) {
  let project = query.get('projekt') || '';
  let jobs = [];
  const draw = () => view.show(page(jobs, project));
  view.actions = { project: (el) => { project = el.dataset.value; draw(); } };
  await view.refresh(async () => { jobs = (await get('/api/jobs')).items; draw(); });
  view.every(10_000, draw);
}

function page(jobs, project) {
  const byName = new Map(jobs.map((j) => [j.name, j]));
  const chains = groups(jobs, byName);
  const inProject = (chain) => !project || chain.some((j) => j.project === project);
  const linked = chains.filter((c) => c.length > 1 && inProject(c));
  const single = chains.filter((c) => c.length === 1 && inProject(c)).flat();
  const projects = [...new Set(jobs.map((j) => j.project).filter(Boolean))].sort();
  return html`
    ${head('Ablauf', 'Welcher Job startet nach welchem, und wie weit ist die Kette gekommen?', projects.length > 1 && segments('project', [['', 'Alle Projekte'], ...projects.map((p) => [p, p])], project, 'Hop-Projekt'))}
    <div class="legend"><span><svg viewBox="0 0 30 8" aria-hidden="true"><path d="M2 4H28"></path></svg>startet den Folgejob</span>
      <span><svg class="waits" viewBox="0 0 30 8" aria-hidden="true"><path d="M2 4H28"></path></svg>wartet auf Erfolg des Vorgängers</span>
      <span><span class="parts"><i class="fill-ok"></i><i class="fill-bad"></i><i class="fill-off"></i></span>ein Abschnitt je Schritt: erfolgreich, fehlgeschlagen, offen oder übersprungen</span></div>
    ${linked.map((chain) => {
      const names = [...new Set(chain.map((j) => j.project).filter(Boolean))].join(', ');
      return card(html`${names || 'Kette'} <small>${state(chain, byName)}</small>`, drawing(chain, byName));
    })}
    ${single.length > 0 && card(html`Einzelne Jobs <small>ohne Vorgänger und Folgejob</small>`, html`<div class="nodes">${single.map((j) => node(j, byName))}</div>`)}
    ${!jobs.length && card('Noch keine Jobs', html`<p class="mut">Sobald es Jobs gibt, erscheinen hier ihre Ketten.</p>`)}`;
}

/** Alle Jobs, die über Vorgänger zusammenhängen, bilden eine Kette. */
function groups(jobs, byName) {
  const parent = new Map(jobs.map((j) => [j.name, j.name]));
  const root = (name) => { while (parent.get(name) !== name) name = parent.get(name); return name; };
  for (const job of jobs) for (const before of job.after) if (byName.has(before)) parent.set(root(job.name), root(before));
  return Object.values(Object.groupBy(jobs, (j) => root(j.name)));
}

/** Zeitpunkt, ab dem ein Folgejob auf diesen Lauf des Vorgängers wartet: Er ist nicht (noch) erfolgreich. */
function waitsFor(job, byName) {
  if (!job.after.length) return null;
  const own = job.lastRun?.queuedAt ?? 0;
  const newer = job.after.map((n) => byName.get(n)).filter((b) => b?.lastRun && b.lastRun.queuedAt > own);
  // Schon ein erfolgreicher Vorgänger reicht für den Start
  return newer.length && !newer.some((b) => b.lastRun.status === 'success') ? newer[0] : null;
}

function state(chain, byName) {
  const running = chain.find((j) => j.lastRun && !isDone(j.lastRun));
  if (running) return `läuft gerade bei ${running.name}`;
  const failed = chain.find((j) => ['failed', 'lost', 'aborted'].includes(j.lastRun?.status) && !waitsFor(j, byName));
  if (failed) return `${day(failed.lastRun.queuedAt)} bei ${failed.name} angehalten`;
  const runs = chain.map((j) => j.lastRun).filter(Boolean);
  if (runs.length < chain.length) return runs.length ? 'noch nicht vollständig gelaufen' : 'noch nicht gelaufen';
  const from = Math.min(...runs.map((r) => r.startedAt || r.queuedAt));
  const to = Math.max(...runs.map((r) => r.endedAt));
  return `${day(from)} von ${clock(from)} bis ${day(to) === day(from) ? '' : `${day(to)}, `}${clock(to)} vollständig gelaufen`;
}

function drawing(chain, byName) {
  const inside = (job) => job.after.filter((n) => chain.some((j) => j.name === n));
  const column = new Map();
  const place = (job, seen = []) => {
    if (seen.includes(job.name)) return 0; // Kreis: Der Job ist ohnehin fehlerhaft
    if (!column.has(job.name)) column.set(job.name, Math.max(-1, ...inside(job).map((n) => place(byName.get(n), [...seen, job.name]))) + 1);
    return column.get(job.name);
  };
  chain.forEach((j) => place(j));

  // Zeilen: Jeder Job steht so nah wie möglich an der Mitte seiner Folgejobs, von rechts nach links kann nichts überlappen
  const row = new Map();
  let free = 0;
  const children = (job) => chain.filter((j) => inside(j)[0] === job.name); // jeder Job hängt am ersten Vorgänger
  const layout = (job) => {
    const below = children(job).filter((c) => !row.has(c.name));
    row.set(job.name, -1);
    below.forEach(layout);
    const own = below.map((c) => row.get(c.name));
    row.set(job.name, own.length ? (own[0] + own.at(-1)) / 2 : free++);
  };
  chain.filter((j) => !inside(j).length).forEach(layout);
  chain.forEach((j) => { if (!row.has(j.name)) layout(j); });

  const x = (job) => LEFT + column.get(job.name) * (WIDTH + GAP_X);
  const y = (job) => row.get(job.name) * (HEIGHT + GAP_Y);
  const middle = (job) => y(job) + HEIGHT / 2;
  const width = LEFT + Math.max(...column.values()) * (WIDTH + GAP_X) + WIDTH;
  const height = Math.max(...row.values()) * (HEIGHT + GAP_Y) + HEIGHT;
  return html`<div class="scroll"><div class="flow" data-style="width:${width}px;height:${height}px">
    ${chain.map((job) => html`
      ${inside(job).map((n) => edge(x(byName.get(n)) + WIDTH, middle(byName.get(n)), x(job), middle(job), `${n} startet ${job.name}`, waitsFor(job, byName)))}
      ${describe(job) && column.get(job.name) === 0 && html`${edge(116, middle(job), LEFT, middle(job), `Zeitplan startet ${job.name}`, false)}
        <div class="flow-start" title="${describe(job)}" data-style="left:0;top:${middle(job) - 26}px">${startText(job)}</div>`}
      ${node(job, byName, `left:${x(job)}px;top:${y(job)}px`)}`)}</div></div>`;
}

function startText(job) {
  const [, before, time] = describe(job).match(/^(.*?), (\d{2}:\d{2})/) ?? [];
  return time ? html`<b>${time}</b><span>${before}</span>` : html`<span>${describe(job)}</span>`;
}

function edge(x1, y1, x2, y2, label, waits) {
  const top = Math.min(y1, y2) - 8;
  const w = x2 - x1;
  const h = Math.abs(y2 - y1) + 16;
  const [a, b] = [y1 - top, y2 - top];
  // Gebogen wird erst im letzten Zwischenraum, damit die Linie nicht hinter anderen Karten verschwindet
  const bend = Math.max(w - GAP_X, 0);
  const line = a === b ? `M0 ${a}H${w - 10}` : `M0 ${a}H${bend}C${(bend + w) / 2} ${a} ${(bend + w) / 2 - 6} ${b} ${w - 10} ${b}`;
  return html`<svg class="${waits && 'waits'}" role="img" aria-label="${label}" width="${w}" height="${h}" data-style="left:${x1}px;top:${top}px">
    <path d="${line}"></path><path class="tip" d="M${w - 11} ${b - 6}L${w - 2} ${b}L${w - 11} ${b + 6}Z"></path></svg>`;
}

function node(job, byName, style = '') {
  const run = job.lastRun;
  const blocked = waitsFor(job, byName);
  const idle = blocked || !run || !job.enabled || job.errors.length > 0;
  const label = job.errors.length ? 'fehlerhaft' : !job.enabled ? 'pausiert' : blocked ? 'nicht gestartet' : run ? word(run.status) : 'noch nie gelaufen';
  const start = run && (run.startedAt || run.queuedAt);
  const time = run && !idle && (!isDone(run) ? `seit ${duration(elapsed(run))}` : day(start) === 'heute' ? `${clock(start)}, ${duration(elapsed(run))}` : when(start));
  const failed = run ? run.stepStatus.findIndex((s) => s === 'failed' || s === 'lost') : -1;
  const note = idle && job.after.length ? 'wartet auf den Vorgänger' : failed >= 0 ? `Schritt ${failed + 1} von ${run.stepStatus.length} fehlgeschlagen`
    : job.after.length ? count(job.steps.length, 'Schritt', 'Schritte') : job.nextRuns.length ? `nächster Start ${when(job.nextRuns[0])}` : describe(job) || 'nur von Hand';
  const parts = idle ? job.steps.map(() => 'pending') : run.stepStatus;
  const href = run && !idle ? runHref(run.id) : `#/jobs/${encodeURIComponent(job.name)}`;
  return html`<a class="node ${idle ? 'idle' : kind(run.status)}" href="${href}" title="${job.name}${job.description && `: ${job.description}`}" data-style="${style}">
    <b>${job.name}</b><span class="line2"><strong class="text-${idle ? 'off' : kind(run.status)}">${label}</strong><span>${time}</span></span>
    <span class="parts" title="${capital(count(parts.length, 'Schritt', 'Schritte'))}">${parts.map((s) => html`<i class="fill-${kind(s)}"></i>`)}</span><span class="note">${note}</span></a>`;
}
