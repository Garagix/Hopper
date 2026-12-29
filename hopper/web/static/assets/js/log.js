// Zeigt das Log eines Laufs: ein Abschnitt je Schritt, Suche, Fehler und eingeklappte Java-Stacktraces.
import { $, $$, count, html, kind, LOG_LINE, render, toast, word } from './core.js';

const MAX_LINES = 20_000; // mehr Zeilen hält der Browser nicht flüssig, den Rest gibt es über „Herunterladen“
const STEP = /^=== Schritt (\d+)\/(\d+): (.*) \(Versuch (\d+)\/(\d+)\) ===$/;
const TRACE = /^\s+at |^\s*\.\.\. \d+ (more|common frames omitted)|^Caused by: |^\s+Suppressed: /;
const NOISE = /^Picked up (JAVA_TOOL_OPTIONS|_JAVA_OPTIONS)|^HopRun exit\.$|^\s*$/;
const ERROR = /\bERROR\b|Exception\b|FEHLER:/i;
const WARNING = /\bWARN(ING)?\b|WARNUNG|\(result=\[false\]\)/i;
const ROWS = /Finished processing \(I=(\d+), O=(\d+), R=(\d+), W=(\d+), U=(\d+), E=(\d+)\)/;
const ROW_COLUMNS = ['Eingabe', 'Ausgabe', 'Gelesen', 'Geschrieben', 'Aktualisiert', 'Fehler'];

function parse(lines) {
  const sections = [];
  const add = (type, extra) => sections.push({ type, lines: [], errors: 0, warnings: 0, status: '', rows: new Map(), ...extra });
  let last = null;
  lines.forEach((raw, index) => {
    if (last && TRACE.test(raw)) { (last.trace ??= []).push(raw); return; }
    const [, , time = '', who = '', text = raw] = LOG_LINE.exec(raw) ?? [];
    const own = who === 'Orchestrator';
    const step = own && STEP.exec(text);
    if (step) add('step', { step: Number(step[1]) - 1, of: step[2], label: step[3], attempt: step[4], attempts: Number(step[5]) });
    else if (own && text.startsWith('Lauf beendet: ')) add('end');
    else if (!sections.length) add('start');
    const section = sections.at(-1);
    const level = step ? 'step' : ERROR.test(raw) ? 'err' : WARNING.test(raw) ? 'warn' : NOISE.test(raw) ? 'noise' : '';
    if (level === 'err') section.errors += 1;
    if (level === 'warn') section.warnings += 1;
    if (own && section.type === 'step') {
      if (/^Schritt \d+ erfolgreich/.test(text)) section.status = 'success';
      else if (/^FEHLER: /.test(text)) section.status = 'failed';
      else if (/^Schritt \d+ abgebrochen/.test(text)) section.status = 'aborted';
    }
    const numbers = who && ROWS.exec(text);
    if (numbers) {
      const name = who.replace(/\.\d+$/, ''); // Kopien eines Transforms zusammenzählen
      const sum = section.rows.get(name) ?? Array(6).fill(0);
      section.rows.set(name, sum.map((n, i) => n + Number(numbers[i + 1])));
    }
    last = { index, raw, time, who, text, level };
    section.lines.push(last);
  });
  return sections;
}

export class LogView {
  /** jump: Zeilennummer aus dem Link (ab 1). isDone(): Ist der Lauf beendet? */
  constructor(root, { jump = 0, isDone }) {
    this.root = root;
    this.isDone = isDone;
    this.jump = jump;
    this.lines = [];
    this.cut = false; // Anfang fehlt
    this.sections = [];
    this.toggled = new Map();
    this.filter = { text: '', errors: false };
    this.follow = !jump;
    this.wasLive = false;
    this.position = -1;
    root.addEventListener('scroll', () => {
      // Wer nach oben scrollt, will lesen. Ganz unten läuft die Anzeige wieder mit.
      this.follow = root.scrollHeight - root.scrollTop - root.clientHeight < 30;
    });
    root.addEventListener('click', (event) => this.click(event));
  }

  append(text, cut) {
    const added = text.replaceAll('\r', '').split('\n');
    if (added.at(-1) === '') added.pop();
    this.cut ||= cut;
    for (const line of added) this.lines.push(line);
    if (this.lines.length > MAX_LINES) {
      this.lines.splice(0, this.lines.length - MAX_LINES);
      this.cut = true;
    }
    this.sections = parse(this.lines);
    this.draw();
  }

  /** Erste Anzeige: zur verlinkten Zeile, sonst bei einem Fehler zur ersten Fehlerzeile des letzten Versuchs. */
  start() {
    if (this.jump) { this.reveal(this.jump - 1); return; }
    if (!this.isDone()) { this.wasLive = true; this.draw(); return; }
    const failed = this.sections.findLast((s) => s.status === 'failed') ?? this.sections.findLast((s) => s.errors);
    const line = failed?.lines.find((l) => l.level === 'err');
    if (line) this.reveal(line.index, false);
    else this.root.scrollTop = 0;
  }

  get filtering() { return Boolean(this.filter.text || this.filter.errors); }

  isOpen(section, i) {
    if (this.filtering) return true;
    if (this.toggled.has(i)) return this.toggled.get(i);
    if (this.wasLive) return true; // beim Zuschauen klappt nichts von selbst zu
    return section.errors > 0 || section.type === 'end' || this.sections.filter((s) => s.type === 'step').length <= 1;
  }

  visible(line) {
    if (this.filter.errors && !['err', 'warn', 'step'].includes(line.level)) return false;
    return !this.filter.text || this.hit(line);
  }

  hit(line) {
    const needle = this.filter.text.toLowerCase();
    return needle && [line.raw, ...(line.trace ?? [])].some((t) => t.toLowerCase().includes(needle));
  }

  draw() {
    const { root } = this;
    const top = root.scrollTop;
    render(root, html`
      ${this.cut && html`<div class="line warn"><span class="no"></span><span class="text">Der Anfang fehlt hier, das Log ist zu groß. Über „Herunterladen“ gibt es die ganze Datei.</span></div>`}
      ${this.sections.map((s, i) => this.section(s, i))}
      ${!this.sections.length && html`<div class="line"><span class="no"></span><span class="text">Noch keine Zeilen.</span></div>`}`);
    root.scrollTop = this.follow ? root.scrollHeight : top;
  }

  section(s, i) {
    const lines = this.filtering ? s.lines.filter((l) => this.visible(l)) : s.lines;
    if (!lines.length) return '';
    const open = this.isOpen(s, i);
    const status = s.status || (s.type === 'step' && !this.isDone() ? 'running' : '');
    const title = { step: `Schritt ${s.step + 1}: ${s.label}`, end: 'Abschluss', start: 'Start' }[s.type];
    return html`<section data-section="${i}"><button type="button" aria-expanded="${open}">${title}
        <span class="${kind(status) === 'bad' && 'err'}">${[status && word(status), s.attempts > 1 && `Versuch ${s.attempt} von ${s.attempts}`,
          s.errors > 0 && count(s.errors, 'Fehlerzeile', 'Fehlerzeilen'), s.warnings > 0 && count(s.warnings, 'Warnung', 'Warnungen'),
          this.filtering ? `${lines.length} von ${s.lines.length} Zeilen` : count(s.lines.length, 'Zeile', 'Zeilen')].filter(Boolean).join(', ')}</span></button>
      ${open && html`<div class="log-body">${!this.filtering && rowTable(s.rows)}${lines.map((l) => this.line(l))}</div>`}</section>`;
  }

  line(l) {
    return html`<div class="line ${l.level} ${this.hit(l) && 'hit'}" data-line="${l.index}">
      ${this.cut ? html`<span class="no"></span>` : html`<a class="no" href="#" title="Link auf diese Zeile kopieren">${l.index + 1}</a>`}${l.who && html`<span class="time">${l.time}</span><span class="who" title="${l.who}">${l.who}</span>`}<span class="text">${l.text}</span></div>
      ${l.trace && html`<details><summary>${count(l.trace.length, 'Zeile', 'Zeilen')} Stacktrace</summary>${l.trace.join('\n')}</details>`}`;
  }

  click(event) {
    const button = event.target.closest('section > button');
    if (button) {
      const i = Number(button.parentElement.dataset.section);
      this.follow = false;
      this.toggled.set(i, !this.isOpen(this.sections[i], i));
      this.draw();
      return;
    }
    const link = event.target.closest('a.no');
    if (!link) return;
    event.preventDefault();
    const address = `${location.hash.split('?')[0]}?z=${link.textContent}`;
    history.replaceState(null, '', address);
    this.flash(link.parentElement);
    // Die Zwischenablage gibt es nur über HTTPS oder auf localhost
    const copied = navigator.clipboard?.writeText(location.href) ?? Promise.reject(new Error());
    copied.then(() => toast(`Link auf Zeile ${link.textContent} kopiert.`), () => toast('Der Link steht jetzt in der Adresszeile.'));
  }

  flash(el) {
    $$('.flash', this.root).forEach((other) => other.classList.remove('flash'));
    el.classList.add('flash');
  }

  /** Klappt den Abschnitt auf und scrollt nur das Log, nicht die ganze Seite. */
  reveal(index, mark = true) {
    const i = this.sections.findIndex((s) => s.lines.some((l) => l.index >= index));
    if (i < 0) return;
    this.follow = false;
    if (!this.isOpen(this.sections[i], i)) this.toggled.set(i, true);
    this.draw();
    const line = this.sections[i].lines.find((l) => l.index >= index);
    const el = $(`[data-line="${line.index}"]`, this.root);
    if (!el) return;
    this.root.scrollTop += el.getBoundingClientRect().top - this.root.getBoundingClientRect().top - this.root.clientHeight / 3;
    if (mark) this.flash(el);
  }

  showStep(step) {
    const section = this.sections.findLast((s) => s.type === 'step' && s.step === step);
    if (section) this.reveal((section.lines.find((l) => l.level === 'err') ?? section.lines[0]).index);
    else toast('Zu diesem Schritt gibt es keine Zeilen im Log.');
  }

  nextError(direction) {
    const errors = this.sections.flatMap((s) => s.lines.filter((l) => l.level === 'err'));
    if (!errors.length) { toast('Keine Fehlerzeile im Log.'); return; }
    this.position = this.position < 0 && direction < 0 ? errors.length - 1 : (this.position + direction + errors.length) % errors.length;
    this.reveal(errors[this.position].index);
  }

  search(filter) {
    this.filter = filter;
    this.follow = false;
    this.draw();
    this.root.scrollTop = 0;
  }
}

/** Was jeder Transform verarbeitet hat, aus den Zeilen „Finished processing (I=…)“. */
function rowTable(rows) {
  if (!rows.size) return '';
  return html`<table><thead><tr><th>Transform</th>${ROW_COLUMNS.map((c) => html`<th>${c}</th>`)}</tr></thead>
    <tbody>${[...rows].map(([name, numbers]) => html`<tr><th>${name}</th>${numbers.map((n) => html`<td>${n.toLocaleString('de-DE')}</td>`)}</tr>`)}</tbody></table>`;
}
