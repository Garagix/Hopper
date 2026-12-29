// Eigenes Konto: Passwort und Darstellung.
import { $, api, app, attempt, card, head, html, options, ROLE_NAMES } from './core.js';

export const THEMES = [['system', 'Wie Windows'], ['light', 'Hell'], ['dark', 'Dunkel']];

export default function account(view) {
  const { user, defaultTheme } = app.me;
  const standard = THEMES.find(([value]) => value === defaultTheme)[1];
  view.show(html`${head('Mein Konto', `${user.name || user.username}, Rolle ${ROLE_NAMES[user.role]}`)}
    <div class="columns">
      ${card('Passwort ändern', html`<form id="password"><div class="fields">
        <label>Aktuelles Passwort<input name="current" type="password" autocomplete="current-password" required></label>
        <label>Neues Passwort<input name="new" type="password" autocomplete="new-password" minlength="10" required><span class="hint">Mindestens 10 Zeichen. Andere Geräte werden abgemeldet.</span></label></div>
        <button class="primary">Ändern</button></form>`)}
      ${card('Darstellung', html`<label>Farben<select id="theme">${options([['', `Standard (${standard})`], ...THEMES], app.me.theme)}</select><span class="hint">Gilt für dein Konto, auch an anderen PCs.</span></label>`)}</div>`);
  $('#password', view.root).addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.target;
    const body = { current: form.elements.current.value, new: form.elements.new.value };
    if (await attempt(() => api('POST', '/api/me/password', body), 'Passwort geändert.')) form.reset();
  });
  $('#theme', view.root).addEventListener('change', (event) => {
    app.me.theme = event.target.value;
    window.Theme.apply(app.me.theme || defaultTheme);
    attempt(() => api('PUT', '/api/me/preferences', { theme: app.me.theme }));
  });
}
