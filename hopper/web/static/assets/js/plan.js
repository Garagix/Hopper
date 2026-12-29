// Tagesplan: Balkenlänge = Laufzeit. Laufende Balken wachsen mit der Uhr, gestrichelt ist die übliche Dauer.
import { $, clock, duration, html, isDone, jobLink, kind, runHref, when, word } from './core.js';

const HOUR = 3_600_000;

/** So viel Prozent der Zeile braucht „seit 12 min“ neben einem Balken: 82 px, mindestens 620 px ist die Zeile breit. */
const labelWidth = () => 8200 / Math.max(620, window.innerWidth - $('.side').offsetWidth - 346);

/** Anfang des Fensters: volle Stunde, bei 6 Stunden liegt „jetzt“ in der Mitte. */
export function windowStart(now, hours) {
  const hour = Math.floor(now / HOUR) * HOUR;
  if (hours === 6) return hour - 3 * HOUR;
  const [h] = clock(now).split(':').map(Number);
  return hour - h * HOUR;
}

export function planCard(data, start, hours, now, showAll) {
  const end = start + hours * HOUR;
  const x = (ms) => (100 * (ms - start)) / (end - start);
  const items = data.map((item) => ({ ...item, bars: bars(item, x, now, end) }));
  const waiting = items.filter((i) => !i.bars.length && waitsNow(i, items));
  const busy = items.filter((i) => i.bars.length).sort((a, b) => a.bars[0].left - b.bars[0].left);
  const idle = items.filter((i) => !i.bars.length && !waiting.includes(i));
  const rows = [...busy, ...waiting, ...(showAll ? idle : [])];

  const hourMarks = Array.from({ length: hours + 1 }, (_, i) => start + i * HOUR);
  const lines = hourMarks.map((t) => html`<span class="plan-line" data-style="left:${x(t)}%"></span>`);
  const step = hours > 6 ? 2 : 1;
  return {
    idle: idle.length,
    body: !rows.length ? html`<p class="mut plan-empty">In diesem Zeitraum läuft nichts.</p>` : html`<div class="scroll"><div class="plan">
      <div class="plan-axis" aria-hidden="true"><div class="plan-name"></div><div class="plan-lane">
        ${hourMarks.map((t, i) => i % step === 0 && html`<span class="plan-hour" data-style="left:${x(t)}%">${clock(t)}</span>`)}${lines}</div></div>
      ${rows.map((item) => html`<div class="plan-row"><div class="plan-name" title="${item.job}">${jobLink(item.job)}</div>
        <div class="plan-lane">${lines}${item.bars.length ? item.bars.map(drawBar) : html`<span class="plan-text mut" data-style="left:10px">${note(item)}</span>`}</div></div>`)}
      ${now >= start && now <= end && html`<div class="plan-now" aria-hidden="true"><i data-style="left:${x(now)}%"></i><b data-style="left:${x(now)}%">Jetzt ${clock(now)}</b></div>`}
    </div></div>`,
  };
}

function bars(item, x, now, end) {
  const result = item.runs.map((run) => {
    const live = !isDone(run);
    const until = run.endedAt || now;
    const usual = live ? run.expectedMs || item.usualMs : 0;
    const took = until - run.startedAt;
    return {
      id: run.id, kind: kind(run.status), left: x(run.startedAt), right: x(until), frame: usual ? x(run.startedAt + usual) : 0,
      text: run.status === 'queued' ? 'wartet' : live ? `seit ${duration(Math.max(took, 1000))}` : duration(took),
      title: `${item.job}: ${word(run.status)}, Start ${clock(run.startedAt)}, ${live ? 'seit ' : ''}${duration(took)}`,
    };
  });
  for (const at of item.planned) {
    if (at <= now || at >= end) continue;
    const right = x(at + (item.usualMs || 60_000));
    result.push({
      planned: true, left: x(at), right, frame: right, text: item.usualMs ? `ca. ${duration(item.usualMs)}` : 'geplant',
      title: `${item.job}: geplant um ${clock(at)}${item.usualMs ? `, üblich sind ${duration(item.usualMs)}` : ''}`,
    });
  }
  result.sort((a, b) => a.left - b.left);
  const label = labelWidth();
  result.forEach((bar, i) => {
    // Text neben den Balken, sonst links davor, sonst nur als Hinweis beim Zeigen mit der Maus
    const edge = Math.max(bar.right, bar.frame);
    const before = i ? Math.max(result[i - 1].right, result[i - 1].frame) + (result[i - 1].label === 'right' ? label : 0) : 0;
    const next = result[i + 1]?.left ?? 100;
    bar.label = Math.min(next, 100) - edge > label ? 'right' : i === result.length - 1 && bar.left - before > label ? 'left' : '';
  });
  return result;
}

function drawBar(bar) {
  const from = Math.max(bar.left, 0);
  const box = (right) => `left:${from}%;width:${Math.max(Math.min(right, 100) - from, 0)}%`;
  const place = bar.label === 'right' ? `left:calc(${Math.max(bar.right, bar.frame)}% + 7px)` : `right:calc(${100 - from}% + 7px)`;
  return html`${bar.frame > from && html`<span class="plan-bar frame" title="${bar.title}" data-style="${box(bar.frame)}"></span>`}
    ${!bar.planned && html`<a class="plan-bar fill-${bar.kind}" href="${runHref(bar.id)}" title="${bar.title}" aria-label="${bar.title}" data-style="${box(bar.right)}"></a>`}
    ${bar.label && html`<span class="plan-text ${bar.planned && 'mut'}" data-style="${place}">${bar.text}</span>`}`;
}

/** Folgejob, dessen Vorgänger im Fenster zu sehen ist: Er gehört zum Bild, auch ohne eigenen Balken. */
const waitsNow = (item, all) => item.enabled && item.after.some((name) => all.find((i) => i.job === name)?.bars.length);

function note(item) {
  if (!item.enabled) return 'pausiert';
  if (item.after.length) return `startet nach ${item.after.join(' oder ')}`;
  if (item.next) return `${when(item.next)}${item.usualMs ? `, ca. ${duration(item.usualMs)}` : ''}`;
  return 'nur von Hand';
}
