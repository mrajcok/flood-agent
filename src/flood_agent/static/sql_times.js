// The `TIMESTAMP '...'` literals of a SQL Cell, for its time picker. Pure functions (tested in tests/js), all in UTC.
(function (root) {
  const WORD_START = /[\p{L}_]/u, WORD = /[\p{L}\p{N}_]/u, COMPARISON = /^[<>=!]+$/;

  // The tokens of `sql`, skipping space and comments. They agree with the query runner's scan (queries.py, `_scan`):
  // tests/test_time_picker.py checks.
  function tokens(sql) {
    const out = [], n = sql.length;
    let i = 0;
    while (i < n) {
      const c = sql[i];
      if (sql.startsWith("--", i)) { const j = sql.indexOf("\n", i); i = j < 0 ? n : j + 1; continue; }
      if (sql.startsWith("/*", i)) { const j = sql.indexOf("*/", i + 2); i = j < 0 ? n : j + 2; continue; }
      if (/\s/.test(c)) { i++; continue; }
      const start = i;
      let kind = "other";
      if (c === "'" || c === '"' || c === "`") {
        for (i++; i < n; i++) {
          if (sql[i] !== c) continue;
          if (sql[i + 1] !== c) break;
          i++;  // a doubled quote is an escape
        }
        if (c === "'" && i < n) kind = "string";
        i = Math.min(i + 1, n);
      } else if (c === "[") {
        const j = sql.indexOf("]", i); i = j < 0 ? n : j + 1;
      } else if (WORD_START.test(c)) {
        while (i < n && WORD.test(sql[i])) i++;
        kind = "word";
      } else if (COMPARISON.test(c)) {
        while (i < n && COMPARISON.test(sql[i])) i++;
      } else i++;
      out.push({ kind, start, end: i, text: sql.slice(start, i) });
    }
    return out;
  }

  const isWord = (t, word) => !!t && t.kind === "word" && t.text.toLowerCase() === word;

  // Where the operand ending at `all[last]` starts: a name with any table before it, or a call or bracketed group.
  function operandStart(all, last) {
    let first = last;
    if (all[first].text === ")") {
      for (let depth = 0; first >= 0; first--) {
        depth += all[first].text === ")" ? 1 : all[first].text === "(" ? -1 : 0;
        if (!depth) break;
      }
      if (first < 0) return last;
      if (first > 0 && all[first - 1].kind === "word") first--;  // the function's name
    }
    while (first > 1 && all[first - 1].text === ".") first -= 2;
    return first;
  }

  // The short bit of SQL before the keyword at `all[at]`: "etime >=", "etime NOT BETWEEN", "etime IN (", "AND".
  function context(all, at) {
    let op = at - 1;  // where the operator before the keyword starts
    if (op < 0) return "";
    if (all[op].text === "(" && isWord(all[op - 1], "in")) op--;
    const compares = COMPARISON.test(all[op].text) || isWord(all[op], "between") || isWord(all[op], "in");
    if (compares && isWord(all[op - 1], "not")) op--;
    const words = all.slice(op, at).map((t) => t.text);
    if (compares && op > 0) {
      const first = operandStart(all, op - 1);
      // The operand as written, with any space or comment between two of its tokens shown as one space.
      words.unshift(all.slice(first, op).map((t, i) => (i && t.start > all[first + i - 1].end ? " " : "") + t.text).join(""));
    }
    return words.join(" ");
  }

  // Each literal of `sql`, in order: `sql.slice(start, end)` is its quoted text, `text` that without the quotes.
  function literals(sql) {
    const all = tokens(sql), out = [];
    all.forEach((t, i) => {
      const keyword = all[i - 1];
      if (t.kind !== "string" || !isWord(keyword, "timestamp") || (all[i - 2] && all[i - 2].text === ".")) return;
      out.push({ start: t.start, end: t.end, text: t.text.slice(1, -1), context: context(all, i - 1) });
    });
    return out;
  }

  const pad = (v, width = 2) => String(v).padStart(width, "0");

  // The date `year`-`month`-`day` at UTC midnight; a day outside the month rolls over. Date.UTC reads years under 100 as 19xx.
  function utcDate(year, month, day) {
    const d = new Date(0);
    d.setUTCFullYear(year, month - 1, day);
    return d;
  }

  const isoMonth = (d) => pad(d.getUTCFullYear(), 4) + "-" + pad(d.getUTCMonth() + 1);

  // A time field's text as "HH:MM[:SS[.mmm]]", seconds and milliseconds only when not zero; null if it is not a time.
  function time(text) {
    const m = text.trim().match(/^(\d\d?):(\d\d)(?::(\d\d)(?:\.(\d{1,3}))?)?$/);
    if (!m) return null;
    const [h, min, s, ms] = [m[1], m[2], m[3] || "0", (m[4] || "").padEnd(3, "0")].map(Number);
    if (h > 23 || min > 59 || s > 59) return null;
    return pad(h) + ":" + pad(min) + (s || ms ? ":" + pad(s) : "") + (ms ? "." + pad(ms, 3) : "");
  }

  // A literal's text as { date, time, bare }, or null if the query runner would reject it (queries.py, `_epoch_ms`).
  function read(text) {
    const m = text.match(/^(\d{4})-(\d\d)-(\d\d)(?:[ T](\d\d:\d\d(?::\d\d(?:\.\d{1,3})?)?))?(?:Z| UTC)?$/i);
    if (!m) return null;
    const [year, month, day] = [m[1], m[2], m[3]].map(Number);
    const d = utcDate(year, month, day), at = time(m[4] || "00:00");
    if (!year || !at || d.getUTCMonth() !== month - 1 || d.getUTCDate() !== day) return null;
    return { date: m[1] + "-" + m[2] + "-" + m[3], time: at, bare: !m[4] };
  }

  // The literal text for a picked date and time field; null if the time cannot be read.
  function write(date, timeText, bare) {
    const at = time(timeText);
    if (!at) return null;
    return bare && at === "00:00" ? date : date + " " + at;
  }

  const replace = (sql, literal, text) => sql.slice(0, literal.start) + "'" + text + "'" + sql.slice(literal.end);

  // The days of "YYYY-MM", after one null for each weekday before its first, in weeks that start on Monday.
  function monthDays(ym) {
    const [y, m] = ym.split("-").map(Number);
    const blanks = (utcDate(y, m, 1).getUTCDay() + 6) % 7, length = utcDate(y, m + 1, 0).getUTCDate();
    return Array(blanks).fill(null).concat(Array.from({ length }, (_, i) => ({ day: i + 1, date: ym + "-" + pad(i + 1) })));
  }

  // "YYYY-MM" moved by `by` months, kept within the years a literal can hold.
  function addMonths(ym, by) {
    const [y, m] = ym.split("-").map(Number);
    const moved = utcDate(y, m + by, 1), year = moved.getUTCFullYear();
    return year < 1 ? "0001-01" : year > 9999 ? "9999-12" : isoMonth(moved);
  }

  const today = (nowMs = Date.now()) => new Date(nowMs).toISOString().slice(0, 10);

  // The Alpine data of a SQL Cell's time picker, inside the cell's own: it reads and changes the cell's `sql`, inserts
  // with its `put`, saves its Draft with `save`, and closes its other popups.
  // `picked` is null while the popup is closed; its `index` is the literal being edited, null to insert a new one.
  function picker() {
    return {
      picked: null,
      init() { this.$watch("sql", () => this.close()); },  // the literal being edited may have moved
      get times() { return literals(this.sql).map((l) => ({ ...l, ok: !!read(l.text) })); },
      get written() { return this.picked && write(this.picked.date, this.picked.time, this.picked.bare); },
      open(index, opener) {
        const literal = index === null ? null : literals(this.sql)[index];
        const value = (literal && read(literal.text)) || { date: today(), time: "00:00", bare: false };
        this.tpop = false; this.pop = false;
        this.picked = { ...value, index, opener, month: value.date.slice(0, 7),
                        top: opener.offsetTop + opener.offsetHeight, left: opener.offsetLeft };
        this.$nextTick(() => {
          if (!this.picked) return;
          const room = this.$refs.timepop.offsetParent.clientWidth - this.$refs.timepop.offsetWidth;
          this.picked.left = Math.max(0, Math.min(this.picked.left, room));
          this.$refs.time.focus();
        });
      },
      // Focus that was in the popup goes back to the button that opened it.
      close() {
        if (!this.picked) return;
        if (this.$refs.timepop.contains(document.activeElement)) this.picked.opener.focus();
        this.picked = null;
      },
      clickedAway(event) { if (this.picked && !this.$refs.timepop.contains(event.target)) this.close(); },
      move(by) { this.picked.month = addMonths(this.picked.month, by); },
      apply() {
        const text = this.written, picked = this.picked;
        if (!text) return;
        this.close();
        if (this.running) return;
        if (picked.index === null) { this.put("TIMESTAMP '" + text + "'", "name"); return; }
        this.sql = replace(this.sql, literals(this.sql)[picked.index], text);
        this.$nextTick(() => this.save());
      },
      days() { return this.picked ? monthDays(this.picked.month) : []; },
    };
  }

  const api = { tokens, literals, read, write, replace, monthDays, addMonths, today, picker };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.FloodTimes = api;
})(typeof window !== "undefined" ? window : globalThis);
