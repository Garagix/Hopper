// Administration. Jeder Reiter lädt seine Daten selbst.
import { $, api, attempt, card, confirm, count, dialog, get, head, html, jobLinks, may, options, render, ROLE_NAMES, app, segments, stamp, toast, toList, url, loadMe } from './core.js';
import { WEEKDAYS } from './schedule.js';
import { THEMES } from './account.js';
import { facts } from './job.js';
import { icon } from './icons.js';

const TABS = {
  connections: ['Verbindungen', connections], notify: ['Benachrichtigungen', notify], users: ['Benutzer', users], hop: ['Hop-Projekte', hop],
  settings: ['Einstellungen', settings], check: ['Betrieb', check], audit: ['Protokoll', audit],
};

export default async function admin(view, tab) {
  if (!may('admin')) throw new Error('Die Administration ist nur für Admins.');
  const key = tab in TABS ? tab : 'connections';
  view.show(html`${head('Administration', 'Nur für die Rolle Admin sichtbar')}
    <div>${segments('tab', Object.entries(TABS).map(([k, [text]]) => [k, text]), key, 'Bereich')}</div><div id="tab" class="run-part"><p class="mut">Lädt …</p></div>`);
  const root = $('#tab', view.root);
  view.actions = { tab: (el) => { location.hash = `#/admin/${el.dataset.value}`; } };
  await TABS[key][1](view, (content) => { if (view.open) render(root, content); });
}

const tick = (name, text, on, value = 'on') => html`<label class="check"><input type="checkbox" name="${name}" value="${value}"${on && html` checked`}>${text}</label>`;
const NOT_WINDOWS = html`<div class="banner wait"><div>Dieser Server läuft nicht unter Windows. Passwörter sind hier nur kodiert, nicht verschlüsselt.</div></div>`;

/** Bindet Formulare: data-form nennt die Funktion, die speichert. */
function onSubmit(view, handlers) {
  view.root.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    await attempt(() => handlers[event.target.dataset.form](event.target.elements, event.target));
    button.disabled = false;
  });
}

// --- Verbindungen -----------------------------------------------------------------------------

const KINDS = {
  sqlserver: { label: 'SQL Server', server: ['Server', 'sql01 oder sql01\\INSTANZ'], port: '1433', database: ['Datenbank', 'dwh'], auth: [['windows', 'Windows-Konto des Dienstes'], ['password', 'Benutzer und Passwort']], options: 'Encrypt=yes' },
  oracle: { label: 'Oracle', server: ['Server', 'ora01, leer = TNS-Alias'], port: '1521', database: ['Dienstname oder TNS-Alias', 'ERP'], auth: [['password', 'Benutzer und Passwort'], ['os', 'Windows-Konto des Dienstes']] },
  postgresql: { label: 'PostgreSQL', server: ['Server', 'pg01'], port: '5432', database: ['Datenbank', 'shop'], auth: [['password', 'Benutzer und Passwort']], options: 'sslmode=require' },
  mysql: { label: 'MySQL', server: ['Server', 'my01'], port: '3306', database: ['Datenbank', 'tickets'], auth: [['password', 'Benutzer und Passwort']] },
  odbc: { label: 'ODBC, zum Beispiel DB2', server: ['Datenquelle (DSN)', 'ERP'], auth: [['password', 'Benutzer und Passwort'], ['none', 'keine, steht in der Datenquelle']] },
  http: { label: 'API', auth: [['bearer', 'Bearer-Token'], ['basic', 'Benutzer und Passwort (Basic)'], ['header', 'eigener Authorization-Header']] },
};

async function connections(view, show) {
  let items = [];
  const load = async () => {
    ({ items } = await get('/api/connections'));
    show(card('Verbindungen', html`${items.length ? html`<div class="scroll"><table class="table-wide">
      <thead><tr><th>Name</th><th>Art</th><th>Ziel</th><th>Benutzer</th><th>Benutzt von</th><th></th></tr></thead>
      <tbody>${items.map((c) => html`<tr><th scope="row">${c.name}</th><td><div class="with-icon">${icon(c.kind === 'http' ? 'http' : 'sql')}<span>${c.kindLabel}</span></div></td><td>${c.legacy ? html`<span class="error">alte Form, bitte neu erfassen</span>` : c.target}</td><td>${c.user || '–'}</td>
        <td>${c.jobs.length ? jobLinks(c.jobs) : 'keinem Job'}</td><td><div class="buttons">
          ${c.kind !== 'http' && html`<button class="small" data-do="test" data-name="${c.name}">Testen</button>`}<button class="small" data-do="edit" data-name="${c.name}">Bearbeiten</button>
          <button class="small danger" data-do="remove" data-name="${c.name}"${c.jobs.length > 0 && html` disabled title="Jobs benutzen diese Verbindung"`}>Entfernen</button></div></td></tr>`)}</tbody></table></div>`
      : html`<p class="mut">Noch keine Verbindungen. API- und Datenbank-Schritte brauchen sie für die Anmeldung.</p>`}
      <p class="hint">Passwörter liegen verschlüsselt auf dem Server und werden nie wieder angezeigt.</p>`, { right: html`<button class="primary" data-do="add">Neue Verbindung</button>` }));
  };
  const open = async (name) => {
    const old = name ? await get(url`/api/connections/${name}`) : { kind: 'sqlserver' };
    const saved = await dialog({
      title: name ? `Verbindung ${name}` : 'Neue Verbindung',
      body: html`<div class="fields"><label>Name<input name="name" value="${name}" placeholder="dwh"${name && html` disabled`}></label>
        <label>Art<select name="kind"${name && html` disabled`}>${options(Object.entries(KINDS).map(([k, d]) => [k, d.label]), old.kind)}</select></label></div><div id="connection"></div>`,
      ready: (form) => {
        const box = $('#connection', form);
        const draw = (auth) => render(box, connectionFields(form.elements.kind.value, old, auth));
        draw();
        form.addEventListener('change', (event) => {
          if (event.target.name === 'kind') draw();
          if (event.target.name === 'auth') $('#login', form).replaceChildren(...loginNodes(event.target.value, old));
        });
      },
      submit: async (form) => {
        const f = form.elements;
        const target = f.name.value.trim();
        if (!name && items.some((c) => c.name.toLowerCase() === target.toLowerCase())) throw new Error(`Die Verbindung „${target}“ gibt es schon.`);
        const body = Object.fromEntries(['kind', 'auth', 'server', 'port', 'database', 'user', 'password', 'token', 'options'].map((k) => [k, f[k]?.value ?? '']));
        await api('PUT', url`/api/connections/${target}`, { ...body, trustServerCertificate: f.trust?.checked ?? false });
      },
    });
    if (saved) { toast('Verbindung gespeichert.'); await load(); }
  };
  Object.assign(view.actions, {
    add: () => open(''),
    edit: (el) => open(el.dataset.name),
    test: async (el) => {
      el.disabled = true;
      const result = await attempt(() => api('POST', url`/api/connections/${el.dataset.name}/test`));
      if (result) toast(result.message);
      el.disabled = false;
    },
    remove: async (el) => { if (await confirm(`Verbindung ${el.dataset.name} entfernen?`, 'Die Zugangsdaten werden gelöscht.', 'Entfernen', () => api('DELETE', url`/api/connections/${el.dataset.name}`))) await load(); },
  });
  await load();
}

function connectionFields(kind, saved, auth) {
  const k = KINDS[kind];
  const old = saved.kind === kind && !saved.legacy ? saved : {};
  const chosen = auth ?? old.auth ?? k.auth[0][0];
  return html`${k.server && html`<div class="fields"><label>${k.server[0]}<input name="server" value="${old.server}" placeholder="${k.server[1]}"></label>
      ${k.port && html`<label>Port<input name="port" inputmode="numeric" value="${old.port}" placeholder="${k.port}"></label>`}
      ${k.database && html`<label>${k.database[0]}<input name="database" value="${old.database}" placeholder="${k.database[1]}"></label>`}</div>`}
    <label>Anmeldung<select name="auth">${options(k.auth, chosen)}</select></label><div id="login">${loginFields(chosen, old)}</div>
    ${kind === 'sqlserver' && tick('trust', 'Server-Zertifikat ohne Prüfung vertrauen', old.trustServerCertificate ?? true)}
    ${k.server && html`<label>Weitere Optionen<input name="options" value="${old.options}" placeholder="${k.options ?? 'Schlüssel=Wert;Schlüssel=Wert'}"></label>`}`;
}

function loginFields(auth, old) {
  const kept = (set) => (set ? 'gespeichert, leer = unverändert' : '');
  if (auth === 'password' || auth === 'basic') {
    return html`<div class="fields"><label>Benutzer<input name="user" value="${old.user}"></label>
      <label>Passwort<input name="password" type="password" autocomplete="new-password" placeholder="${kept(old.passwordSet && old.auth === auth)}"></label></div>`;
  }
  if (auth === 'bearer' || auth === 'header') {
    return html`<label>${auth === 'bearer' ? 'Token' : 'Wert des Headers'}<input name="token" type="password" autocomplete="new-password" placeholder="${kept(old.tokenSet && old.auth === auth)}">
      <span class="hint">${auth === 'bearer' ? 'Nur das Token, „Bearer“ setzt Hopper davor.' : 'Geht unverändert als Authorization-Header raus.'}</span></label>`;
  }
  return '';
}

function loginNodes(auth, old) {
  const box = document.createElement('div');
  render(box, loginFields(auth, old));
  return box.childNodes;
}

// --- Benachrichtigungen -----------------------------------------------------------------------

async function notify(view, show) {
  let data = null;
  const load = async () => { data = await get('/api/settings'); show(notifyPage(data)); };
  const save = async (patch) => { await saveSettings(patch); await load(); };
  const channelSecret = (name) => url`/api/secrets/${`teamsWebhook.${name}`}`;
  onSubmit(view, {
    teams: async (f) => {
      if (f.webhook.value) await api('PUT', '/api/secrets/teamsWebhookUrl', { value: f.webhook.value.trim() });
      await save({ notify: { ...data.settings.notify, teams: { ...data.settings.notify.teams, enabled: f.enabled.checked } } });
    },
    email: async (f) => {
      if (f.password.value) await api('PUT', '/api/secrets/smtpPassword', { value: f.password.value });
      await save({ notify: { ...data.settings.notify, email: { ...data.settings.notify.email, enabled: f.enabled.checked, smtpHost: f.smtpHost.value.trim(), smtpPort: Number(f.smtpPort.value) || 25,
        useSsl: f.useSsl.checked, from: f.from.value.trim(), to: toList(f.to.value), user: f.user.value.trim() } } });
    },
    summary: (f, form) => save({ summary: { ...data.settings.summary, enabled: f.enabled.checked, time: f.time.value || '07:00', days: [...form.querySelectorAll('[name=days]:checked')].map((el) => Number(el.value)),
      channels: [...form.querySelectorAll('[name=channels]:checked')].map((el) => el.value), teamsChannel: f.teamsChannel.value, emailTo: toList(f.emailTo.value), skipIfOk: f.skipIfOk.checked } }),
  });
  Object.assign(view.actions, {
    test: (el) => attempt(() => api('POST', '/api/notify/test', { channel: el.dataset.value, teamsChannel: el.dataset.name ?? '' }), 'Testnachricht gesendet.'),
    sendSummary: async () => { const r = await attempt(() => api('POST', '/api/notify/summary')); if (r) toast(`Gesendet: ${r.sent.join(', ')}`); },
    channel: async (el) => {
      const name = el.dataset.name;
      if (await dialog({
        title: name ? `Neue Adresse für ${name}` : 'Teams-Kanal hinzufügen',
        body: html`${!name && html`<label>Name<input name="name" placeholder="Vertrieb" required></label>`}<label>Webhook-Adresse<input name="webhook" type="password" autocomplete="off" placeholder="https://…" required></label>`,
        submit: (form) => {
          const channel = name || form.elements.name.value.trim();
          if (!name && data.secrets.teamsChannels.some((c) => c.name.toLowerCase() === channel.toLowerCase())) throw new Error(`Den Kanal „${channel}“ gibt es schon.`);
          if (!form.elements.webhook.value.trim()) throw new Error('Die Webhook-Adresse fehlt.');
          return api('PUT', channelSecret(channel), { value: form.elements.webhook.value.trim() });
        },
      })) await load();
    },
    removeChannel: async (el) => { if (await confirm(`Kanal ${el.dataset.name} entfernen?`, 'Die Webhook-Adresse wird gelöscht.', 'Entfernen', () => api('PUT', channelSecret(el.dataset.name), { value: '' }))) await load(); },
  });
  await load();
}

function notifyPage({ settings: s, secrets, isWindows }) {
  const mail = s.notify.email;
  const sum = s.summary;
  const stored = (name) => (secrets[name].set ? 'gespeichert, leer = unverändert' : 'noch nicht hinterlegt');
  return html`${!isWindows && NOT_WINDOWS}
    ${card('Microsoft Teams', html`<form data-form="teams">${tick('enabled', 'Alarme an Teams senden', s.notify.teams.enabled)}<br>
      <div class="fields"><label>Webhook-Adresse des Standard-Kanals<input name="webhook" type="password" autocomplete="off" placeholder="${stored('teamsWebhookUrl')}">
        <span class="hint">In Teams beim Kanal unter Workflows: „Beim Empfang einer Webhookanforderung in einem Kanal posten“</span></label></div>
      <div class="buttons"><button class="primary">Speichern</button><button type="button" data-do="test" data-value="teams">Testnachricht senden</button></div></form>
      <h3>Weitere Kanäle</h3><ul class="rows">${secrets.teamsChannels.map((c) => html`<li><div class="grow"><b>${c.name}</b><div class="note">${c.jobs.length ? jobLinks(c.jobs) : 'von keinem Job benutzt'}</div></div><div class="buttons">
        <button class="small" data-do="test" data-value="teams" data-name="${c.name}">Testen</button><button class="small" data-do="channel" data-name="${c.name}">Adresse ändern</button>
        <button class="small danger" data-do="removeChannel" data-name="${c.name}"${c.jobs.length > 0 && html` disabled`}>Entfernen</button></div></li>`)}</ul>
      <button class="small" data-do="channel" data-name="">Kanal hinzufügen</button>`)}
    ${card('E-Mail', html`<form data-form="email">${tick('enabled', 'Alarme per E-Mail senden', mail.enabled)}<br><div class="fields">
      <label>SMTP-Server<input name="smtpHost" value="${mail.smtpHost}"></label><label>Port<input name="smtpPort" type="number" min="1" max="65535" value="${mail.smtpPort}"></label>
      <label>Absender<input name="from" value="${mail.from}"></label><label>Empfänger<input name="to" value="${mail.to.join(', ')}"><span class="hint">mehrere mit Komma trennen</span></label>
      <label>Benutzer<input name="user" value="${mail.user}" placeholder="freiwillig"></label><label>Passwort<input name="password" type="password" autocomplete="new-password" placeholder="${stored('smtpPassword')}"></label></div>
      ${tick('useSsl', 'Verschlüsselt senden (STARTTLS)', mail.useSsl)}<br>
      <div class="buttons"><button class="primary">Speichern</button><button type="button" data-do="test" data-value="email">Testmail senden</button></div></form>`)}
    ${card('Morgen-Zusammenfassung', html`<form data-form="summary"><p class="mut">Eine Nachricht mit den letzten 24 Stunden: Läufe, Fehler, verpasste Fristen und auffällig langsame Läufe.</p>
      ${tick('enabled', 'Zusammenfassung senden', sum.enabled)}<br><div class="fields"><label>Uhrzeit<input name="time" type="time" value="${sum.time}"></label>
      <label>Teams-Kanal<select name="teamsChannel">${options([['', 'Standard-Kanal'], ...secrets.teamsChannels.map((c) => [c.name, c.name])], sum.teamsChannel)}</select></label>
      <label>E-Mail-Empfänger<input name="emailTo" value="${sum.emailTo.join(', ')}" placeholder="${mail.to.join(', ') || 'Standard-Empfänger'}"></label></div>
      <fieldset><legend>An diesen Tagen</legend><div class="choices">${WEEKDAYS.map(([v, t]) => tick('days', t, sum.days.includes(v), v))}</div></fieldset>
      <div class="choices">${tick('channels', 'an Teams', sum.channels.includes('teams'), 'teams')}${tick('channels', 'per E-Mail', sum.channels.includes('email'), 'email')}${tick('skipIfOk', 'nur, wenn es etwas zu melden gibt', sum.skipIfOk)}</div><br>
      <div class="buttons"><button class="primary">Speichern</button><button type="button" data-do="sendSummary">Jetzt senden</button></div></form>`)}`;
}

/** Schickt nur die geänderten Teile. Der Rest kommt frisch vom Server, damit nichts Altes überschrieben wird. */
async function saveSettings(patch) {
  const { settings: current } = await get('/api/settings');
  const result = await api('PUT', '/api/settings', { ...current, ...patch });
  app.me.defaultTheme = result.settings.ui.defaultTheme;
  if (!app.me.theme) window.Theme.apply(app.me.defaultTheme);
  toast('Gespeichert.');
}

// --- Benutzer ---------------------------------------------------------------------------------

async function users(view, show) {
  let items = [];
  const load = async () => {
    ({ items } = await get('/api/users'));
    loadMe().catch(() => {}); // eigener Name in der Seitenleiste
    show(card('Benutzer', html`<div class="scroll"><table class="table-wide"><thead><tr><th>Benutzername</th><th>Name</th><th>Rolle</th><th>Status</th><th></th></tr></thead>
      <tbody>${items.map((u) => html`<tr><th scope="row">${u.username}</th><td>${u.name}</td><td>${ROLE_NAMES[u.role] ?? u.role}</td><td>${u.disabled ? 'gesperrt' : 'aktiv'}</td><td><div class="buttons">
        <button class="small" data-do="edit" data-name="${u.username}">Bearbeiten</button>
        ${u.username.toLowerCase() !== app.me.user.username.toLowerCase() && html`<button class="small danger" data-do="remove" data-name="${u.username}">Löschen</button>`}</div></td></tr>`)}</tbody></table></div>
      <p class="hint">Leser sehen alles. Bediener starten, brechen ab und pausieren. Admins ändern auch Jobs, Einstellungen und Benutzer.</p>`, { right: html`<button class="primary" data-do="add">Neuer Benutzer</button>` }));
  };
  const open = async (user) => {
    if (await dialog({
      title: user ? `Benutzer ${user.username}` : 'Neuer Benutzer',
      body: html`<div class="fields">${!user && html`<label>Benutzername<input name="username" required></label>`}<label>Name<input name="name" value="${user?.name}"></label>
        <label>Rolle<select name="role">${options(Object.entries(ROLE_NAMES), user?.role ?? 'operator')}</select></label>
        <label>Passwort<input name="password" type="password" autocomplete="new-password"><span class="hint">Mindestens 10 Zeichen${user && ', leer = unverändert'}</span></label></div>${tick('disabled', 'Gesperrt', user?.disabled)}`,
      submit: ({ elements: f }) => {
        const username = user?.username ?? f.username.value.trim();
        if (!user && items.some((u) => u.username.toLowerCase() === username.toLowerCase())) throw new Error(`Den Benutzer „${username}“ gibt es schon.`);
        return api('PUT', url`/api/users/${username}`, { name: f.name.value.trim(), role: f.role.value, password: f.password.value, disabled: f.disabled.checked });
      },
    })) await load();
  };
  Object.assign(view.actions, {
    add: () => open(null),
    edit: (el) => open(items.find((u) => u.username === el.dataset.name)),
    remove: async (el) => { if (await confirm(`Benutzer ${el.dataset.name} löschen?`, 'Der Benutzer wird sofort abgemeldet.', 'Löschen', () => api('DELETE', url`/api/users/${el.dataset.name}`))) await load(); },
  });
  await load();
}

// --- Hop-Projekte -----------------------------------------------------------------------------

async function hop(view, show) {
  let config = null;
  const load = async () => {
    config = await get('/api/hop/config');
    show(card('Hop-Projekte', html`<div class="scroll"><table class="table-wide"><thead><tr><th>Projekt</th><th>Ordner</th><th>Environments</th><th></th></tr></thead>
      <tbody>${config.projects.map((p) => html`<tr><th scope="row">${p.name}${p.name === config.defaultProject && html`<div class="sub">Standard</div>`}</th><td><code>${p.home}</code>${p.problem && html`<div class="error small">${p.problem}</div>`}</td>
        <td>${config.environments.filter((e) => e.project === p.name).map((e) => e.name).join(', ') || '–'}</td><td><div class="buttons"><button class="small" data-do="pull" data-name="${p.name}">Git pull</button>
        ${p.name !== 'default' && html`<button class="small" data-do="edit" data-name="${p.name}">Ordner ändern</button><button class="small danger" data-do="remove" data-name="${p.name}">Entfernen</button>`}</div></td></tr>`)}</tbody></table></div>
      <p class="hint">Aus ${config.path}. Änderungen gehen direkt in Hops Konfiguration und gelten auch in der Hop-GUI. Konto des Dienstes: ${config.account}</p>`, { right: html`<button class="primary" data-do="add">Projekt anmelden</button>` }));
  };
  const open = async (project) => {
    if (await dialog({
      title: project ? `Ordner von ${project.name} ändern` : 'Projekt in Hop anmelden',
      body: html`${!project && html`<label>Projektname<input name="name" placeholder="vertrieb"></label>`}<label>Ordner auf diesem Server<input name="home" value="${project?.home}" placeholder="D:\\hop-projekte\\vertrieb"><span class="hint">Den Ordner muss es schon geben.</span></label>`,
      submit: ({ elements: f }) => (project ? api('PUT', url`/api/hop/projects/${project.name}`, { name: project.name, home: f.home.value.trim() })
        : api('POST', '/api/hop/projects', { name: f.name.value.trim(), home: f.home.value.trim() })),
    })) { toast('Gespeichert.'); await load(); }
  };
  Object.assign(view.actions, {
    add: () => open(null),
    edit: (el) => open(config.projects.find((p) => p.name === el.dataset.name)),
    remove: async (el) => { if (await confirm(`Projekt ${el.dataset.name} entfernen?`, 'Hop vergisst das Projekt. Die Dateien im Ordner bleiben.', 'Entfernen', () => api('DELETE', url`/api/hop/projects/${el.dataset.name}`))) await load(); },
    pull: async (el) => {
      el.disabled = true;
      const result = await attempt(() => api('POST', '/api/hop/git-pull', { project: el.dataset.name }));
      el.disabled = false;
      if (result) await dialog({ title: result.ok ? 'Projekt aktualisiert' : 'Git pull ist fehlgeschlagen', body: html`<pre>${result.output || 'Keine Ausgabe'}</pre>`, ok: 'Schließen', cancel: false });
    },
  });
  await load();
}

// --- Einstellungen ----------------------------------------------------------------------------

const LIMITS = [
  ['maxRunMinutes', 'Höchste Laufzeit in Minuten', 'Danach wird ein Lauf abgebrochen. 0 = kein Limit'],
  ['maxWaitMinutes', 'Höchste Wartezeit in Minuten', 'Danach wird ein wartender Lauf übersprungen. 0 = unbegrenzt'],
  ['unusualFactor', '„Länger als üblich“ ab Faktor', 'Verglichen mit der üblichen Dauer. 0 = aus'],
  ['unusualMinExtraMinutes', 'und mindestens so viele Minuten länger', 'Verhindert Warnungen bei kurzen Jobs'],
  ['unusualMinRuns', 'erst ab so vielen Läufen', ''],
];

async function settings(view, show) {
  let data = null;
  const load = async () => {
    data = await get('/api/settings');
    const { settings: s, resolved: r } = data;
    const resolved = (raw, value) => raw.includes('%') && html`<span class="hint">zurzeit ${value}</span>`;
    show(html`${card('Allgemein', html`<form data-form="general"><div class="fields">
        <label>Adresse der Weboberfläche<input name="baseUrl" value="${s.baseUrl}"><span class="hint">Für Links in Meldungen</span></label><label>Zeitzone<input name="timeZone" value="${s.timeZone}"></label>
        <label>Gleichzeitige Läufe<input name="maxParallelRuns" type="number" min="1" max="20" value="${s.maxParallelRuns}"><span class="hint">Jeder Hop-Lauf braucht eigenen Arbeitsspeicher</span></label>
        <label>Läufe aufbewahren, in Tagen<input name="retentionDays" type="number" min="0" value="${s.retentionDays}"><span class="hint">0 = für immer</span></label>
        <label>Farben<select name="defaultTheme">${options(THEMES, s.ui.defaultTheme)}</select><span class="hint">Für alle, die nichts Eigenes gewählt haben</span></label></div><button class="primary">Speichern</button></form>`)}
      ${card('Archiv der Datenbank', html`<form data-form="archive"><p class="hint">Jede Nacht um 03:00 Uhr entsteht eine geprüfte Kopie, ohne den Betrieb anzuhalten. Die erste Kopie jedes Monats bleibt für immer.</p><br>
        ${tick('enabled', 'Jede Nacht archivieren', s.archive.enabled)}<br><div class="fields">
        <label>Ordner<input name="folder" value="${s.archive.folder}"><span class="hint">Am besten auf einem anderen Laufwerk oder einer Freigabe</span></label>
        <label>Tageskopien aufbewahren, in Tagen<input name="keepDays" type="number" min="1" value="${s.archive.keepDays}"></label></div><button class="primary">Speichern</button></form>`)}
      ${card('Zeitgrenzen für alle Jobs', html`<form data-form="limits"><div class="fields">${LIMITS.map(([k, t, hint]) => html`<label>${t}<input name="${k}" type="number" min="0" step="${k === 'unusualFactor' ? '0.1' : '1'}" value="${s.limits[k]}">${hint && html`<span class="hint">${hint}</span>`}</label>`)}</div><button class="primary">Speichern</button></form>`)}
      ${card('Apache Hop', html`<form data-form="hop"><div class="fields">
        <label>Installationsordner<input name="home" value="${s.hop.home}">${resolved(s.hop.home, r.hop.home)}<span class="hint">Ordner mit hop-run.bat</span></label><label>Java-Optionen<input name="javaOptions" value="${s.hop.javaOptions}"></label>
        <label>Java-Ordner<input name="javaHome" value="${s.hop.javaHome}" placeholder="JAVA_HOME">${resolved(s.hop.javaHome, r.hop.javaHome)}</label><label>Konfigurationsordner<input name="configFolder" value="${s.hop.configFolder}" placeholder="Standard von Hop">${resolved(s.hop.configFolder, r.hop.configFolder)}</label></div><button class="primary">Speichern</button></form>`)}
      ${card('Nur in config/settings.json änderbar', facts([['Adresse', `${s.server.address}:${s.server.port}`], ['Datenordner', html`<code>${s.dataFolder}</code>`], ['Job-Ordner', html`<code>${s.jobsFolder}</code>`]]))}`);
  };
  onSubmit(view, {
    general: async (f) => { await saveSettings({ baseUrl: f.baseUrl.value.trim(), timeZone: f.timeZone.value.trim(), maxParallelRuns: Number(f.maxParallelRuns.value), retentionDays: Number(f.retentionDays.value), ui: { ...data.settings.ui, defaultTheme: f.defaultTheme.value } }); await load(); },
    archive: async (f) => { await saveSettings({ archive: { enabled: f.enabled.checked, folder: f.folder.value.trim(), keepDays: Number(f.keepDays.value) } }); await load(); },
    limits: async (f) => { await saveSettings({ limits: { ...data.settings.limits, ...Object.fromEntries(LIMITS.map(([k]) => [k, Number(f[k].value) || 0])) } }); await load(); },
    hop: async (f) => { await saveSettings({ hop: { ...data.settings.hop, ...Object.fromEntries(['home', 'javaOptions', 'javaHome', 'configFolder'].map((k) => [k, f[k].value.trim()])) } }); await load(); },
  });
  await load();
}

// --- Betrieb und Protokoll --------------------------------------------------------------------

const CHECK = { ok: ['in Ordnung', 'ok'], warn: ['Hinweis', 'wait'], error: ['Problem', 'bad'], info: ['Info', ''] };

async function check(view, show) {
  const load = async () => {
    show(html`<p class="mut">Prüfe …</p>`);
    const r = await get('/api/system/check');
    const bad = r.items.filter((i) => i.status === 'error').length;
    show(html`<div class="banner ${bad > 0 && 'bad'}"><b>${bad ? `${count(bad, 'Problem', 'Probleme')} gefunden` : 'Hopper kann arbeiten'}</b><div>Geprüft mit dem Konto ${r.account}, ${stamp(r.checkedAt)}. Was hier fehlt, fehlt auch den Jobs.</div></div>
      ${card('Prüfung', html`<ul class="rows">${r.items.map((i) => html`<li><div class="grow"><b>${i.title}</b><div class="note">${i.detail}</div></div><span class="chip ${CHECK[i.status][1]}">${CHECK[i.status][0]}</span></li>`)}</ul>`, { right: html`<button class="small" data-do="again">Erneut prüfen</button>` })}`);
  };
  view.actions.again = load;
  await load();
}

async function audit(view, show) {
  const { items } = await get('/api/audit');
  const state = { user: '', action: '', text: '' };
  const unique = (key) => [['', 'alle'], ...[...new Set(items.map((a) => a[key]))].sort().map((v) => [v, v])];
  const draw = () => {
    const found = items.filter((a) => (!state.user || a.user === state.user) && (!state.action || a.action === state.action)
      && `${a.target} ${a.details}`.toLowerCase().includes(state.text.toLowerCase()));
    show(html`<div class="toolbar"><label>Benutzer<select id="user">${options(unique('user'), state.user)}</select></label><label>Aktion<select id="action">${options(unique('action'), state.action)}</select></label>
        <label>Suchen<input type="search" id="text" value="${state.text}" placeholder="Ziel oder Einzelheiten"></label></div>
      ${card(html`Protokoll <small>${count(found.length, 'Eintrag', 'Einträge')}</small>`, html`<div class="scroll"><table class="table-wide"><thead><tr><th>Zeit</th><th>Benutzer</th><th>Aktion</th><th>Ziel</th><th>Einzelheiten</th></tr></thead>
        <tbody>${found.map((a) => html`<tr><td>${stamp(a.at)}</td><td>${a.user}</td><td>${a.action}</td><td>${a.target}</td><td>${a.details}</td></tr>`)}</tbody></table></div>
        ${items.length >= 300 && html`<p class="hint">Geladen sind die neuesten ${items.length} Einträge.</p>`}`)}`);
  };
  view.root.addEventListener('input', (event) => { if (event.target.id in state) { state[event.target.id] = event.target.value; draw(); } });
  draw();
}
