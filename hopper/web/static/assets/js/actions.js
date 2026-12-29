// Aktionen, die auf mehreren Seiten vorkommen.
import { api, attempt, confirm, count, dialog, fromLines, get, html, runHref, toLines, url } from './core.js';

export async function startJob(name) {
  const { job } = await get(url`/api/jobs/${name}`);
  const started = await dialog({
    title: `${name} starten`,
    ok: 'Starten',
    body: html`<label>Parameter für diesen Lauf
      <textarea name="parameters" placeholder="NAME=Wert, eine Zeile je Parameter"></textarea>
      <span class="hint">${toLines(job.parameters) ? `Überschreibt: ${toLines(job.parameters).replaceAll('\n', ', ')}` : 'Freiwillig. Der Job hat keine eigenen Parameter.'}</span></label>`,
    submit: (form) => api('POST', url`/api/jobs/${name}/run`, { parameters: fromLines(form.elements.parameters.value) }),
  });
  if (started) location.hash = runHref(started.run.id);
}

export async function repeatRun(id, fromStep = 0) {
  const started = await attempt(() => api('POST', url`/api/runs/${id}/rerun`, { fromStep }));
  if (started) location.hash = runHref(started.run.id);
}

export const stopRun = (id) => confirm('Lauf abbrechen?', 'Hop wird sofort beendet.', 'Lauf abbrechen',
  () => api('POST', url`/api/runs/${id}/stop`));

export const setEnabled = (job, enabled) => attempt(
  () => api('POST', url`/api/jobs/${job}/enabled`, { enabled }), enabled ? 'Job aktiviert.' : 'Job pausiert.');

export const deleteRuns = (ids) => confirm(`${count(ids.length, 'Lauf', 'Läufe')} löschen?`,
  'Die Läufe und ihre Logs sind danach endgültig weg.', 'Löschen', () => api('POST', '/api/runs/delete', { ids }));
