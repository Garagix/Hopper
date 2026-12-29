// Job anlegen und bearbeiten.
import { $, $$, api, app, card, confirm, get, head, html, may, options, render, toast, toLines, fromLines, toList, url, when } from './core.js';
import { MONTHS, planKind, REPEAT_FOR, WEEK_NUMBERS, WEEKDAYS } from './schedule.js';
import { DOWN, icon, stepType, UP } from './icons.js';

const PLAN_KINDS = [['none', 'Kein Zeitplan'], ['once', 'Einmalig'], ['daily', 'Täglich'], ['weekly', 'Wöchentlich'], ['monthly', 'Monatlich'], ['cron', 'Cron-Ausdruck']];
const CRON_EXAMPLES = [['', 'Vorlage wählen'], ['0 6 * * 1-5', 'Mo bis Fr, 06:00'], ['0 2 * * *', 'täglich, 02:00'], ['0 * * * *', 'stündlich'],
  ['*/15 * * * *', 'alle 15 Minuten'], ['0 7 1 * *', 'monatlich am 1., 07:00']];
const LOG_LEVELS = ['Nothing', 'Error', 'Minimal', 'Basic', 'Detailed', 'Debug', 'Rowlevel'].map((l) => [l, l]);
const ON_ERROR = [['stop', 'Lauf abbrechen'], ['continue', 'Weitermachen, Lauf gilt am Ende als fehlgeschlagen'], ['ignore', 'Weitermachen und den Fehler ignorieren']];
const NEW_STEP = {
  hop: { file: '', runConfig: '', project: '', environment: '' },
  http: { method: 'POST', url: '', headers: {}, body: '', connection: '', expectStatus: '200-299' },
  sql: { connection: '', procedure: '' },
};
const NEW_JOB = {
  name: '', description: '', enabled: true, cron: '', after: [], steps: [{ type: 'hop' }], project: '', environment: '', logLevel: 'Basic', parameters: {},
  retries: 1, retryDelayMinutes: 5, timeoutMinutes: 60, warnAfterMinutes: 0, maxRunMinutes: 0, maxWaitMinutes: 0, unusualAlarm: true, lockGroups: [],
  alarm: ['teams', 'email'], alarmTeamsChannel: '', alarmEmailTo: [], alarmOnSuccess: false, allowParallel: false, deadline: '', deadlineDays: [1, 2, 3, 4, 5],
  webhook: false, cronStartAt: '',
  schedule: { type: 'weekly', time: '06:00', date: '', everyDays: 1, everyWeeks: 1, weekdays: [1, 2, 3, 4, 5], months: MONTHS.map(([n]) => n), monthMode: 'days',
    monthDays: [1], lastDay: false, weekNumbers: [1], monthWeekdays: [1], repeatEveryMinutes: 0, repeatForMinutes: 0, until: '' },
};
const NUMBERS = ['retries', 'retryDelayMinutes', 'timeoutMinutes', 'warnAfterMinutes', 'maxRunMinutes', 'maxWaitMinutes'];

export default async function edit(view, param) {
  if (!may('admin')) throw new Error('Jobs bearbeiten dürfen nur Admins.');
  const name = param === 'neu' ? '' : param;
  const [detail, jobs, hop, notify, connections, owners] = await Promise.all([
    name ? get(url`/api/jobs/${name}`) : null, get('/api/jobs'),
    get('/api/hop/config').catch((e) => ({ error: e.message, projects: [], environments: [], defaultProject: '', defaultEnvironment: '' })),
    get('/api/notify/options'), get('/api/connections'), get('/api/owners')]);
  if (!view.open) return;
  const first = hop.projects.find((p) => p.name === hop.defaultProject && p.name !== 'default') ?? hop.projects.find((p) => !['default', 'samples'].includes(p.name));
  const job = detail?.job ?? { ...structuredClone(NEW_JOB), project: first?.name ?? '', environment: hop.defaultEnvironment, owner: app.me.user.username };
  const matching = hop.environments.filter((e) => e.project === job.project);
  if (!name && !job.environment && matching.length === 1) job.environment = matching[0].name;
  const steps = job.steps.map((s) => editable(s, !name));
  let plan = planKind(job);
  view.show(page(job, name, { jobs: jobs.items, hop, notify, owners: owners.items }));

  const form = $('form', view.root);
  const fields = form.elements;
  const checked = (field) => $$(`[name="${field}"]:checked`, form).map((el) => el.value);

  // --- Hop-Dateien ---
  const files = new Map(); // Projekt -> { items, error }, je Projekt einmal geladen
  const details = new Map(); // Projekt|Datei -> Beschreibung der Parameter
  const loadFiles = async (project) => {
    if (project && !files.has(project)) {
      files.set(project, await get(url`/api/hop/files?project=${project}`).catch((e) => ({ items: [], error: e.message })));
    }
  };
  const loadDetails = async (step) => {
    const project = step.project || fields.project.value;
    const key = `${project}|${step.file}`;
    if (step.type !== 'hop' || !step.file || details.has(key) || !files.get(project)?.items.includes(step.file)) return;
    details.set(key, await get(url`/api/hop/file?project=${project}&path=${step.file}`).catch(() => ({ parameters: [] })));
    drawSteps();
  };
  const drawSteps = () => {
    if (!view.open) return;
    render($('#steps', form), steps.map((s, i) => stepBox(s, i, steps.length, { hop, files, details, connections: connections.items, project: fields.project.value })));
    steps.filter((s) => s.open).forEach(loadDetails);
  };
  const drawProject = async () => {
    const project = fields.project.value;
    const own = hop.environments.filter((e) => !e.project || e.project === project);
    const names = [...new Set([...own.map((e) => e.name), ...(project === job.project && job.environment ? [job.environment] : [])])];
    const old = fields.environment.value || job.environment;
    render(fields.environment, options([['', 'keins'], ...names.map((n) => [n, n])], names.includes(old) ? old : ''));
    await Promise.all([...new Set([project, ...steps.map((s) => s.project)])].map(loadFiles));
    if (!view.open) return;
    const problem = $('#project-problem', form);
    problem.textContent = files.get(project)?.error ?? '';
    drawSteps();
  };

  // --- Zeitplan ---
  const schedule = () => ({
    type: plan === 'none' ? 'cron' : plan, time: fields.time.value || '06:00', date: fields.date.value, until: fields.until.value,
    everyDays: Number(fields.everyDays.value) || 1, everyWeeks: Number(fields.everyWeeks.value) || 1, weekdays: checked('weekdays').map(Number),
    months: checked('months').map(Number), monthMode: checked('monthMode')[0], monthDays: checked('monthDays').map(Number), lastDay: fields.lastDay.checked,
    weekNumbers: checked('weekNumbers').map(Number), monthWeekdays: checked('monthWeekdays').map(Number),
    repeatEveryMinutes: fields.repeat.checked ? Number(fields.repeatEveryMinutes.value) || 0 : 0, repeatForMinutes: fields.repeat.checked ? Number(fields.repeatForMinutes.value) : 0,
  });
  const cron = () => (plan === 'cron' ? fields.cron.value.trim() : '');
  const showPlan = () => {
    const mode = checked('monthMode')[0];
    $$('[data-plan]', form).forEach((el) => { el.hidden = !el.dataset.plan.split(' ').includes(plan); });
    $$('[data-mode]', form).forEach((el) => { el.hidden = el.dataset.mode !== mode; });
    $('#repeat-box', form).hidden = !fields.repeat.checked;
    $('#deadline-days', form).hidden = !fields.deadline.value;
    $$('[data-do=plan]', form).forEach((el) => el.setAttribute('aria-pressed', el.dataset.value === plan));
  };
  let request = 0;
  const preview = async () => {
    const box = $('#preview', form);
    const mine = ++request;
    let text = 'Ohne Zeitplan startet der Job von Hand, nach anderen Jobs oder per Webhook.';
    let bad = false;
    if (plan !== 'none' && (plan !== 'cron' || cron())) {
      try {
        const { next } = await api('POST', '/api/cron/preview', { cron: cron(), schedule: schedule(), startAt: fields.cronStartAt.value });
        text = next.length ? `Nächste Starts: ${next.map(when).join(' · ')}` : 'Mit diesem Zeitplan gibt es keinen Start mehr.';
        bad = !next.length;
      } catch (e) { text = e.message; bad = true; }
    }
    if (mine !== request) return; // eine neuere Anfrage ist unterwegs
    box.textContent = text;
    box.classList.toggle('error', bad);
  };
  let timer;
  const previewSoon = () => { clearTimeout(timer); timer = setTimeout(preview, 300); };

  // --- Eingaben ---
  form.addEventListener('input', (event) => {
    const el = event.target;
    const box = el.closest('[data-step]');
    if (box) { changeStep(steps[box.dataset.step], el); return; }
    if (el.name === 'project') drawProject();
    if (el.closest('#plan, #deadline')) { showPlan(); previewSoon(); }
    if (el.name === 'example' && el.value) { fields.cron.value = el.value; el.value = ''; preview(); }
  });
  const changeStep = async (step, el) => {
    const { field, pair, side } = el.dataset;
    if (pair !== undefined) { step[field][pair][side] = el.value; return; }
    if (field === 'file' && el.value === '\n') { step.free = true; step.file = ''; drawSteps(); return; }
    step[field] = el.type === 'checkbox' ? el.checked : el.value;
    if (field === 'project') { step.environment = ''; step.file = ''; step.free = false; await loadFiles(el.value); }
    if (el.matches('select')) drawSteps();
  };

  const at = (el) => Number(el.closest('[data-step]').dataset.step);
  view.actions = {
    plan: (el) => {
      plan = el.dataset.value;
      if (plan === 'once' && !fields.date.value) fields.date.value = new Date().toLocaleDateString('sv-SE', { timeZone: app.tz });
      showPlan();
      preview();
    },
    addStep: (el) => {
      steps.forEach((s) => { s.open = false; });
      steps.push(editable({ type: el.dataset.value }, true));
      drawSteps();
      $(`[data-step="${steps.length - 1}"] select`, form)?.focus();
    },
    toggleStep: (el) => { steps[at(el)].open = !steps[at(el)].open; drawSteps(); },
    moveStep: (el) => { const i = at(el); const to = i + Number(el.dataset.value); [steps[i], steps[to]] = [steps[to], steps[i]]; drawSteps(); },
    copyStep: (el) => { const i = at(el); steps.splice(i + 1, 0, { ...structuredClone(steps[i]), open: true }); drawSteps(); },
    removeStep: (el) => { steps.splice(at(el), 1); drawSteps(); },
    addPair: (el) => { const list = steps[at(el)][el.dataset.value]; list.push(['', '']); drawSteps(); $(`[data-step="${at(el)}"] [data-field="${el.dataset.value}"][data-pair="${list.length - 1}"]`, form)?.focus(); },
    removePair: (el) => { steps[at(el)][el.dataset.name].splice(Number(el.dataset.value), 1); drawSteps(); },
    takeParameters: (el) => {
      const step = steps[at(el)];
      const known = details.get(`${step.project || fields.project.value}|${step.file}`).parameters;
      step.parameters = step.parameters.filter(([k]) => k);
      for (const p of known) if (!step.parameters.some(([k]) => k === p.name)) step.parameters.push([p.name, p.default || '']);
      drawSteps();
    },
    remove: async () => {
      if (await confirm(`${name} löschen?`, 'Die Job-Datei wird gelöscht. Die bisherigen Läufe bleiben erhalten.', 'Löschen', () => api('DELETE', url`/api/jobs/${name}`))) location.hash = '#/jobs';
    },
  };

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const problem = $('#form-error', form);
    problem.hidden = true;
    try {
      const text = (field) => fields[field].value.trim();
      const body = {
        ...job, // Felder, die hier nicht vorkommen, bleiben erhalten
        name: text('name'), description: text('description'), owner: fields.owner.value, enabled: fields.enabled.checked,
        project: fields.project.value, environment: fields.environment.value, logLevel: fields.logLevel.value,
        steps: steps.map(stepJson), parameters: fromLines(fields.parameters.value),
        cron: cron(), schedule: schedule(), cronStartAt: plan === 'none' ? '' : fields.cronStartAt.value,
        after: checked('after'), webhook: fields.webhook.checked, allowParallel: fields.allowParallel.checked, lockGroups: toList(fields.lockGroups.value.toLowerCase()),
        ...Object.fromEntries(NUMBERS.map((n) => [n, Number(fields[n].value) || 0])),
        unusualAlarm: fields.unusualAlarm.checked, deadline: fields.deadline.value, deadlineDays: checked('deadlineDays').map(Number),
        alarm: checked('alarm'), alarmOnSuccess: fields.alarmOnSuccess.checked, alarmTeamsChannel: fields.alarmTeamsChannel.value, alarmEmailTo: toList(fields.alarmEmailTo.value),
      };
      const saved = name ? await api('PUT', url`/api/jobs/${name}`, body) : await api('POST', '/api/jobs', body);
      toast('Job gespeichert.');
      location.hash = `#/jobs/${encodeURIComponent(saved.job.name)}`;
    } catch (e) {
      problem.textContent = e.message;
      problem.hidden = false;
      problem.scrollIntoView({ block: 'center' });
    }
  });

  showPlan();
  preview();
  await drawProject();
}

// --- Schritte ---------------------------------------------------------------------------------

/** Parameter und Header werden zum Bearbeiten zu Listen aus [Name, Wert]. */
function editable(step, open) {
  const pairs = (object) => Object.entries(object ?? {}).map(([k, v]) => [k, String(v)]);
  return { name: '', onError: 'stop', ...NEW_STEP[step.type], ...step, parameters: pairs(step.parameters), headers: pairs(step.headers), open };
}

function stepJson(step, i) {
  const { open, free, ...rest } = step;
  const object = (list, what) => {
    const result = {};
    for (const [key, value] of list.map(([k, v]) => [k.trim(), v])) {
      if (!key && !value) continue;
      if (!key) throw new Error(`Schritt ${i + 1}, ${what}: Name fehlt bei „${value}“`);
      if (key in result) throw new Error(`Schritt ${i + 1}, ${what}: „${key}“ ist doppelt`);
      result[key] = value;
    }
    return result;
  };
  const result = { ...rest, name: step.name.trim(), parameters: object(step.parameters, 'Parameter') };
  if (step.type === 'http') Object.assign(result, { url: step.url.trim(), headers: object(step.headers, 'Header'), body: step.method === 'GET' ? '' : step.body });
  else delete result.headers;
  return result;
}

const summary = (s) => s.name || { hop: [s.project, s.file].filter(Boolean).join(': '), http: s.url && `${s.method} ${s.url}`, sql: s.procedure }[s.type] || 'noch leer';

function stepBox(s, i, total, context) {
  return html`<div class="step-box" data-step="${i}">
    <div class="step-head">
      <button type="button" data-do="toggleStep" data-name="${i}" aria-expanded="${s.open}"><span class="number">${i + 1}</span><span class="label" title="${summary(s)}">${summary(s)}</span><span class="type">${stepType(s.type)}</span></button>
      <button type="button" class="small" data-do="moveStep" data-value="-1" data-name="${i}" aria-label="Schritt ${i + 1} nach oben"${i === 0 && html` disabled`}>${UP}</button>
      <button type="button" class="small" data-do="moveStep" data-value="1" data-name="${i}" aria-label="Schritt ${i + 1} nach unten"${i === total - 1 && html` disabled`}>${DOWN}</button>
      <button type="button" class="small" data-do="copyStep" data-name="${i}">Kopieren</button>
      <button type="button" class="small danger" data-do="removeStep" data-name="${i}"${total === 1 && html` disabled`}>Entfernen</button></div>
    ${s.open && html`<div class="step-body">${{ hop: hopFields, http: httpFields, sql: sqlFields }[s.type](s, context)}
      <div class="fields"><label>Anzeigename<input data-field="name" value="${s.name}" placeholder="freiwillig"></label>
        <label>Wenn der Schritt fehlschlägt<select data-field="onError">${options(ON_ERROR, s.onError)}</select></label></div></div>`}</div>`;
}

function hopFields(s, { hop, files, details, project }) {
  const own = s.project || project;
  const list = files.get(own) ?? { items: [] };
  const known = list.items.includes(s.file);
  const free = s.free || (s.file && !known);
  const folders = Object.groupBy(list.items, (f) => (f.includes('/') ? f.slice(0, f.lastIndexOf('/')) : 'Projektordner'));
  const parameters = details.get(`${own}|${s.file}`)?.parameters ?? [];
  const missing = parameters.some((p) => !s.parameters.some(([k]) => k === p.name));
  const environments = hop.environments.filter((e) => !e.project || e.project === s.project).map((e) => e.name);
  return html`<div class="fields">
      <label>Hop-Projekt<select data-field="project">${options([['', `wie der Job (${project || 'keins'})`], ...withCurrent(hop.projects.map((p) => p.name), s.project)], s.project)}</select></label>
      ${s.project && html`<label>Environment<select data-field="environment">${options([['', 'keins'], ...withCurrent(environments, s.environment)], s.environment)}</select></label>`}
      <label>Workflow oder Pipeline<select data-field="file">
        ${!s.file && !free && html`<option value="" selected>${list.error ? 'Projektordner nicht lesbar' : list.items.length ? 'Datei wählen' : 'keine Dateien im Projekt'}</option>`}
        ${Object.keys(folders).sort().map((folder) => html`<optgroup label="${folder}">${options(folders[folder].map((f) => [f, f.slice(f.lastIndexOf('/') + 1)]), free ? null : s.file)}</optgroup>`)}
        <option value="&#10;"${free && html` selected`}>Andere Datei eintragen</option></select>
        ${free && html`<input data-field="file" value="${s.file}" placeholder="workflows/mein_workflow.hwf" aria-label="Pfad der Datei"><span class="hint">Pfad ab dem Projektordner</span>`}
        ${list.error && html`<span class="error small">${list.error}</span>`}</label>
      <label>Run-Configuration<input data-field="runConfig" value="${s.runConfig}" placeholder="Standard des Projekts"></label></div>
    ${pairs('parameters', 'Parameter nur für diesen Schritt', s.parameters)}
    ${parameters.length > 0 && html`<p class="hint">Die Datei kennt: ${parameters.map((p) => (p.default ? `${p.name} (Standard ${p.default})` : p.name)).join(', ')}
      ${missing && html`<button type="button" class="plain" data-do="takeParameters">übernehmen</button>`}</p>`}`;
}

const httpFields = (s, { connections }) => html`<div class="fields">
    <label>Methode<select data-field="method">${options(['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].map((m) => [m, m]), s.method)}</select></label>
    <label>Adresse<input data-field="url" value="${s.url}" placeholder="https://erp.example/api/import?tag=\${STICHTAG}"></label>
    <label>Anmeldung<select data-field="connection">${options([['', 'keine'], ...connectionNames(connections, s, true)], s.connection)}</select></label>
    <label>Erfolgreich bei Status<input data-field="expectStatus" value="${s.expectStatus}" placeholder="200-299"></label></div>
  ${s.method !== 'GET' && html`<label>Inhalt<textarea data-field="body" placeholder="{&quot;stichtag&quot;: &quot;\${STICHTAG}&quot;}">${s.body}</textarea><span class="hint">Beginnt der Text mit { oder [, geht er als JSON raus.</span></label>`}
  ${pairs('headers', 'Weitere Header', s.headers)}`;

const sqlFields = (s, { connections }) => html`<div class="fields">
    <label>Verbindung<select data-field="connection">${options([['', 'Verbindung wählen'], ...connectionNames(connections, s, false)], s.connection)}</select><span class="hint">Verbindungen legst du unter Administration an.</span></label>
    <label>Prozedur<input class="mono" data-field="procedure" value="${s.procedure}" placeholder="dbo.usp_Tagesladung"><span class="hint">Ein Rückgabewert ungleich 0 gilt als Fehler.</span></label></div>
  ${pairs('parameters', 'Parameter der Prozedur', s.parameters)}
  <p class="hint">SQL Server, Oracle und PostgreSQL ordnen nach dem Namen zu, MySQL und ODBC nach der Reihenfolge.</p>`;

const withCurrent = (names, current) => [...new Set([...names, ...(current ? [current] : [])])].map((n) => [n, names.includes(n) ? n : `${n} (nicht vorhanden)`]);
const connectionNames = (all, step, http) => withCurrent(all.filter((c) => (c.kind === 'http') === http).map((c) => c.name), step.connection);

const pairs = (field, title, list) => html`<fieldset><legend>${title}</legend>
  ${list.map(([key, value], r) => html`<div class="pair"><input data-field="${field}" data-pair="${r}" data-side="0" value="${key}" placeholder="Name" aria-label="Name">
    <input data-field="${field}" data-pair="${r}" data-side="1" value="${value}" placeholder="Wert" aria-label="Wert">
    <button type="button" data-do="removePair" data-name="${field}" data-value="${r}">Entfernen</button></div>`)}
  <button type="button" class="small" data-do="addPair" data-value="${field}">Zeile hinzufügen</button></fieldset>`;

// --- Formular ---------------------------------------------------------------------------------

const check = (name, text, on, value = 'on', type = 'checkbox') => html`<label class="check"><input type="${type}" name="${name}" value="${value}"${on && html` checked`}><span>${text}</span></label>`;
const choices = (name, title, items, selected) => html`<fieldset><legend>${title}</legend><div class="choices">${items.map(([v, t]) => check(name, t, selected.includes(v), v))}</div></fieldset>`;
const number = (name, title, value, hint, max = '') => html`<label>${title}<input type="number" name="${name}" min="0"${max && html` max="${max}"`} value="${value}">${hint && html`<span class="hint">${hint}</span>`}</label>`;

function page(job, name, { jobs, hop, notify, owners }) {
  const s = { ...NEW_JOB.schedule, ...job.schedule };
  const others = jobs.map((j) => j.name).filter((n) => n !== name);
  const groups = [...new Set(jobs.flatMap((j) => j.lockGroups))];
  const ownerKnown = owners.find((o) => o.username.toLowerCase() === job.owner.toLowerCase());
  const back = name ? `#/jobs/${encodeURIComponent(name)}` : '#/jobs';
  const repeatFor = REPEAT_FOR.some(([v]) => v === s.repeatForMinutes) ? REPEAT_FOR : [...REPEAT_FOR, [s.repeatForMinutes, `${s.repeatForMinutes} Minuten`]];
  const buttons = html`<a class="button" href="${back}">Abbrechen</a><button class="primary">Speichern</button>`;
  return html`<form class="run-part" autocomplete="off" novalidate>
    ${head(name ? `${name} bearbeiten` : 'Neuer Job', name ? job.description : 'Ein Job besteht aus einem oder mehreren Schritten, die nacheinander laufen.', html`
      ${name && html`<button type="button" class="danger" data-do="remove">Löschen</button>`}${buttons}`, html`<a href="#/jobs">Jobs</a>`)}
    <div class="banner bad error" id="form-error" role="alert" hidden></div>
    ${card('Allgemein', html`<div class="fields">
      <label>Name<input name="name" value="${job.name}" placeholder="vertrieb_tagesladung"><span class="hint">Buchstaben ohne Umlaute, Ziffern, _ und -. So heißt auch die Datei.</span></label>
      <label>Beschreibung<input name="description" value="${job.description}"></label>
      <label>Verantwortlich<select name="owner">${options([['', 'niemand'], ...owners.map((o) => [o.username, o.name || o.username]), ...(job.owner && !ownerKnown ? [[job.owner, `${job.owner} (kein Benutzer)`]] : [])], ownerKnown?.username ?? job.owner)}</select></label></div>
      ${check('enabled', 'Job ist aktiv', job.enabled)}<p class="hint">Ohne Haken startet er nur von Hand.</p>`)}
    ${card('Was soll laufen?', html`${hop.error && html`<p class="error">${hop.error}</p>`}<div class="fields">
      <label>Hop-Projekt<select name="project">${options([['', 'keins'], ...withCurrent(hop.projects.map((p) => p.name), job.project)], job.project)}</select><span class="error" id="project-problem"></span></label>
      <label>Environment<select name="environment"></select></label>
      <label>Log-Level<select name="logLevel">${options(LOG_LEVELS, LOG_LEVELS.find(([l]) => l.toLowerCase() === job.logLevel.toLowerCase())?.[0])}</select><span class="hint">Basic reicht meistens.</span></label></div>
      <h3>Schritte</h3><div id="steps"></div>
      <div class="buttons"><button type="button" data-do="addStep" data-value="hop">${icon('hop')}Hop-Schritt hinzufügen</button><button type="button" data-do="addStep" data-value="http">${icon('http')}API-Schritt hinzufügen</button><button type="button" data-do="addStep" data-value="sql">${icon('sql')}Datenbank-Schritt hinzufügen</button></div>
      <h3>Parameter für alle Schritte</h3><textarea name="parameters" aria-label="Parameter für alle Schritte" placeholder="NAME=Wert, eine Zeile je Parameter">${toLines(job.parameters)}</textarea>
      <p class="hint">Parameter eines Schritts und Werte beim Start von Hand gehen vor. API- und Datenbank-Schritte setzen den Wert für \${NAME} ein.</p>`)}
    ${card('Wann soll der Job starten?', html`<h3>Nach Zeitplan</h3><div id="plan">
      <div class="seg" role="group" aria-label="Art des Zeitplans">${PLAN_KINDS.map(([v, t]) => html`<button type="button" data-do="plan" data-value="${v}">${t}</button>`)}</div>
      <div class="inset" data-plan="once daily weekly monthly cron">
        <div class="fields" data-plan="cron"><label>Cron-Ausdruck<input name="cron" class="mono" value="${job.cron}" placeholder="Minute Stunde Tag Monat Wochentag"></label><label>Vorlage<select name="example">${options(CRON_EXAMPLES, '')}</select></label></div>
        <div class="fields narrow" data-plan="once daily weekly monthly">
          <label data-plan="once">Datum<input type="date" name="date" value="${s.date}"></label><label>Uhrzeit<input type="time" name="time" value="${s.time}"></label>
          <label data-plan="daily">Alle … Tage<input type="number" name="everyDays" min="1" max="365" value="${s.everyDays}"><span class="hint">Ab 2 gezählt ab „Gilt ab“</span></label>
          <label data-plan="weekly">Alle … Wochen<input type="number" name="everyWeeks" min="1" max="52" value="${s.everyWeeks}"><span class="hint">Ab 2 gezählt ab „Gilt ab“</span></label></div>
        <div data-plan="weekly">${choices('weekdays', 'Wochentage', WEEKDAYS, s.weekdays)}</div>
        <div data-plan="monthly">${choices('months', 'Monate', MONTHS, s.months)}
          <div class="choices">${check('monthMode', 'an bestimmten Tagen', s.monthMode !== 'weekdays', 'days', 'radio')}${check('monthMode', 'an einem Wochentag, zum Beispiel am ersten Montag', s.monthMode === 'weekdays', 'weekdays', 'radio')}</div>
          <div data-mode="days">${choices('monthDays', 'Tage', Array.from({ length: 31 }, (_, i) => [i + 1, i + 1]), s.monthDays)}${check('lastDay', 'letzter Tag des Monats', s.lastDay)}</div>
          <div data-mode="weekdays">${choices('weekNumbers', 'Am', WEEK_NUMBERS, s.weekNumbers)}${choices('monthWeekdays', 'Wochentag', WEEKDAYS, s.monthWeekdays)}</div></div>
        <div data-plan="once daily weekly monthly">${check('repeat', 'Danach am selben Tag wiederholen', s.repeatEveryMinutes > 0)}
          <div class="fields narrow" id="repeat-box"><label>Alle … Minuten<input type="number" name="repeatEveryMinutes" min="1" max="1440" value="${s.repeatEveryMinutes || 15}"></label>
            <label>Für die Dauer von<select name="repeatForMinutes">${options(repeatFor, s.repeatForMinutes)}</select></label></div></div>
        <div class="fields narrow"><label>Gilt ab<input type="datetime-local" name="cronStartAt" value="${job.cronStartAt}"><span class="hint">leer = sofort</span></label>
          <label data-plan="daily weekly monthly">Endet am<input type="date" name="until" value="${s.until}"><span class="hint">leer = ohne Ende</span></label></div></div>
      <p class="preview" id="preview" role="status"></p></div>
      <h3>Nach anderen Jobs</h3>${others.length ? choices('after', 'Startet nach jedem erfolgreichen Lauf eines dieser Jobs', others.map((n) => [n, n]), job.after) : html`<p class="mut">Es gibt noch keine anderen Jobs.</p>`}
      <h3>Von außen</h3>${check('webhook', 'Start per Webhook erlauben', job.webhook)}<p class="hint">Den Schlüssel erzeugst du nach dem Speichern auf der Seite des Jobs.</p>
      <h3>Gleichzeitige Läufe</h3>${check('allowParallel', 'Mehrere Läufe dieses Jobs gleichzeitig erlauben', job.allowParallel)}<p class="hint">Ohne Haken entfällt ein Start nach Zeitplan, solange der vorige Lauf noch läuft. Andere Starts warten.</p>
      <div class="fields"><label>Sperrgruppen<input name="lockGroups" list="lock-groups" value="${job.lockGroups.join(', ')}" placeholder="dwh-kunden, sap-export"><datalist id="lock-groups">${groups.map((g) => html`<option value="${g}"></option>`)}</datalist><span class="hint">Jobs mit derselben Gruppe laufen nie gleichzeitig. Sinnvoll, wenn sie dieselben Tabellen schreiben.</span></label></div>`)}
    ${card('Überwachung und Fehler', html`<h3>Wiederholen bei Fehler</h3><div class="fields">
        ${number('retries', 'Wiederholungen', job.retries, 'Ein neuer Versuch beginnt beim fehlgeschlagenen Schritt.', 10)}${number('retryDelayMinutes', 'Abstand in Minuten', job.retryDelayMinutes)}</div>
      <h3>Zeitgrenzen in Minuten</h3><div class="fields">
        ${number('timeoutMinutes', 'Zeitlimit je Schritt', job.timeoutMinutes, '0 = keins')}${number('maxRunMinutes', 'Höchste Laufzeit insgesamt', job.maxRunMinutes, '0 = Standard aus den Einstellungen')}
        ${number('maxWaitMinutes', 'Höchste Wartezeit', job.maxWaitMinutes, '0 = Standard aus den Einstellungen')}${number('warnAfterMinutes', 'Warnen ab', job.warnAfterMinutes, '0 = keine feste Grenze')}</div>
      ${check('unusualAlarm', 'Warnen, wenn ein Lauf deutlich länger dauert als üblich', job.unusualAlarm)}
      <h3>Frist</h3><div id="deadline"><div class="fields"><label>Erfolgreich fertig bis<input type="time" name="deadline" value="${job.deadline}"><span class="hint">Leer = keine Frist. Sonst meldet Hopper sich, auch wenn gar kein Lauf gestartet ist.</span></label></div>
        <div id="deadline-days">${choices('deadlineDays', 'An diesen Tagen', WEEKDAYS, job.deadlineDays)}</div></div>`)}
    ${card('Benachrichtigung', html`<div class="choices">${check('alarm', 'Teams', job.alarm.includes('teams'), 'teams')}${check('alarm', 'E-Mail', job.alarm.includes('email'), 'email')}${check('alarmOnSuccess', 'auch bei Erfolg', job.alarmOnSuccess)}</div><br>
      <div class="fields"><label>Teams-Kanal<select name="alarmTeamsChannel">${options([['', 'Standard-Kanal'], ...withCurrent(notify.teamsChannels, job.alarmTeamsChannel)], job.alarmTeamsChannel)}</select></label>
        <label>E-Mail-Empfänger<input name="alarmEmailTo" value="${job.alarmEmailTo.join(', ')}" placeholder="${notify.defaultEmailTo.join(', ') || 'Standard-Empfänger'}"><span class="hint">Leer = Standard-Empfänger, mehrere mit Komma trennen</span></label></div>`)}
    <div class="buttons end">${buttons}</div></form>`;
}
