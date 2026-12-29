// Zeitpläne in Worten.
import { breakable, html } from './core.js';
import { icon } from './icons.js';

export const WEEKDAYS = [[1, 'Mo'], [2, 'Di'], [3, 'Mi'], [4, 'Do'], [5, 'Fr'], [6, 'Sa'], [7, 'So']];
export const MONTHS = ['Jan', 'Feb', 'Mär', 'Apr', 'Mai', 'Jun', 'Jul', 'Aug', 'Sep', 'Okt', 'Nov', 'Dez'].map((m, i) => [i + 1, m]);
export const WEEK_NUMBERS = [[1, 'ersten'], [2, 'zweiten'], [3, 'dritten'], [4, 'vierten'], [5, 'letzten']];
export const REPEAT_FOR = [[0, 'bis Tagesende'], [15, '15 Minuten'], [30, '30 Minuten'], [60, '1 Stunde'],
  [120, '2 Stunden'], [240, '4 Stunden'], [480, '8 Stunden'], [720, '12 Stunden']];

const nameIn = (list, value) => list.find(([v]) => v === value)?.[1] ?? value;

/** „Mo bis Fr“, „Mo, Mi, Fr“, „täglich“ */
export function days(numbers) {
  const d = [...numbers].sort();
  if (d.length === 7) return 'täglich';
  const names = d.map((n) => nameIn(WEEKDAYS, n));
  const row = d.length > 2 && d.every((n, i) => i === 0 || n === d[i - 1] + 1);
  return row ? `${names[0]} bis ${names.at(-1)}` : names.join(', ');
}
const date = (iso) => iso.split('-').reverse().join('.');
export const localStamp = (text) => { const [d, t = ''] = text.split('T'); return `${date(d)}, ${t.slice(0, 5)}`; };

/** none, cron, once, daily, weekly oder monthly */
export const planKind = (job) => (job.schedule.type !== 'cron' ? job.schedule.type : job.cron ? 'cron' : 'none');

export function describe(job) {
  const s = job.schedule;
  const at = s.time;
  let text = '';
  switch (planKind(job)) {
    case 'none': return '';
    case 'cron': return cronText(job.cron);
    case 'once': text = `einmalig am ${date(s.date)}, ${at}`; break;
    case 'daily': text = `${s.everyDays > 1 ? `alle ${s.everyDays} Tage` : 'täglich'}, ${at}`; break;
    case 'weekly': text = `${s.everyWeeks > 1 ? `alle ${s.everyWeeks} Wochen, ` : ''}${days(s.weekdays)}, ${at}`; break;
    default: {
      const months = s.months.length === 12 ? 'monatlich' : s.months.map((m) => nameIn(MONTHS, m)).join(', ');
      const on = s.monthMode === 'weekdays'
        ? `am ${s.weekNumbers.map((n) => nameIn(WEEK_NUMBERS, n)).join('/')} ${s.monthWeekdays.map((d) => nameIn(WEEKDAYS, d)).join('/')}`
        : `am ${[...s.monthDays.map((d) => `${d}.`), ...(s.lastDay ? ['letzten Tag'] : [])].join(', ')}`;
      text = `${months} ${on}, ${at}`;
    }
  }
  if (s.repeatEveryMinutes > 0) {
    const how = s.repeatForMinutes ? `für ${nameIn(REPEAT_FOR, s.repeatForMinutes) === s.repeatForMinutes ? `${s.repeatForMinutes} Minuten` : nameIn(REPEAT_FOR, s.repeatForMinutes)}` : 'bis Tagesende';
    text += `, dann alle ${s.repeatEveryMinutes} min ${how}`;
  }
  return s.until ? `${text}, bis ${date(s.until)}` : text;
}

/** Häufige Cron-Ausdrücke in Worten, alle anderen bleiben, wie sie sind. */
function cronText(cron) {
  const [minute, hour, dayOfMonth, month, weekday] = cron.split(/\s+/);
  const plainDays = { '*': 'täglich', '1-5': 'Mo bis Fr', 'mon-fri': 'Mo bis Fr' }[weekday?.toLowerCase()]
    ?? (/^[1-7](,[1-7])*$/.test(weekday) ? days(weekday.split(',').map(Number)) : null);
  if (dayOfMonth === '*' && month === '*' && plainDays) {
    if (/^\d+$/.test(minute) && /^\d+$/.test(hour)) return `${plainDays}, ${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
    if (weekday === '*' && hour === '*' && /^\d+$/.test(minute)) return `stündlich, Minute ${minute}`;
    if (weekday === '*' && hour === '*' && /^\*\/\d+$/.test(minute)) return `alle ${minute.slice(2)} min`;
  }
  if (month === '*' && weekday === '*' && [minute, hour, dayOfMonth].every((f) => /^\d+$/.test(f)) && minute < 60 && hour < 24) {
    return `monatlich am ${dayOfMonth}., ${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
  }
  return `Cron ${cron}`;
}

export const jobTrigger = (job) => {
  const parts = [['cron', describe(job)], ['after', job.after.length > 0 && html`nach ${job.after.map((n, i) => html`${i > 0 && ' oder '}${breakable(n)}`)}`], ['webhook', job.webhook && 'Webhook']].filter(([, text]) => text);
  return (parts.length ? parts : [['manual', 'nur von Hand']]).map(([name, text]) => html`<div class="with-icon">${icon(name)}<span>${text}</span></div>`);
};
