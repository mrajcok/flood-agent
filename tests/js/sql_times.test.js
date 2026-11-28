const test = require("node:test");
const assert = require("node:assert/strict");
const T = require("../../src/flood_agent/static/sql_times.js");

const found = (sql) => T.literals(sql).map((l) => [l.context, l.text]);

test("each TIMESTAMP literal is found in query order, with the SQL just before it", () => {
  const sql = "SELECT * FROM flows f WHERE f.etime >= TIMESTAMP '2026-01-01 00:00' AND f.etime<timestamp'2026-01-02'";
  assert.deepEqual(found(sql), [["f.etime >=", "2026-01-01 00:00"], ["f.etime <", "2026-01-02"]]);
});

test("the ends of a BETWEEN show the column and then AND", () => {
  const sql = "WHERE etime BETWEEN TIMESTAMP '2026-01-01' AND TIMESTAMP '2026-01-02'";
  assert.deepEqual(found(sql), [["etime BETWEEN", "2026-01-01"], ["AND", "2026-01-02"]]);
  assert.deepEqual(found("TIMESTAMP '2026-01-01'"), [["", "2026-01-01"]]);
});

test("the context keeps the column through NOT BETWEEN, a function call and the start of an IN list", () => {
  const context = (sql) => T.literals(sql + " TIMESTAMP '2026-01-01'")[0].context;
  assert.equal(context("WHERE etime NOT BETWEEN"), "etime NOT BETWEEN");
  assert.equal(context("WHERE max(f.etime, min(stime)) >"), "max(f.etime, min(stime)) >");
  assert.equal(context("WHERE (a OR b) AND etime IN ("), "etime IN (");
  assert.equal(context("WHERE etime NOT IN ("), "etime NOT IN (");
});

test("what the query runner does not read as a literal is not one here", () => {
  for (const sql of [
    "-- TIMESTAMP '2026-01-01'",
    "/* TIMESTAMP '2026-01-01' */",
    "SELECT 'TIMESTAMP ''2026-01-01'''",
    'SELECT "timestamp" \'x\'',
    "SELECT [timestamp] 'x'",
    "SELECT t.timestamp 'My col' FROM t",
    "SELECT t. /* c */ timestamp 'My col' FROM t",
    "SELECT mytimestamp '2026-01-01'",
    "SELECT timestamp, '2026-01-01'",
    "WHERE etime >= TIMESTAMP '2026-01-01",
    "SELECT 'a",
  ]) assert.deepEqual(found(sql), [], sql);
  assert.deepEqual(found("x = TIMESTAMP /* from */ '2026-01-01'"), [["x =", "2026-01-01"]]);
});

test("a literal's text is read as a UTC date and time, in each form the query runner accepts", () => {
  const read = (text) => { const v = T.read(text); return v && [v.date, v.time, v.bare]; };
  assert.deepEqual(read("2026-01-02"), ["2026-01-02", "00:00", true]);
  assert.deepEqual(read("2026-01-02 14:05"), ["2026-01-02", "14:05", false]);
  assert.deepEqual(read("2026-01-02T14:05:09Z"), ["2026-01-02", "14:05:09", false]);
  assert.deepEqual(read("2026-01-02t14:05:00.5 utc"), ["2026-01-02", "14:05:00.500", false]);
  assert.deepEqual(read("2024-02-29 00:00:00"), ["2024-02-29", "00:00", false]);
});

test("text the query runner rejects is not read", () => {
  for (const text of ["", "2026-13-01", "2026-02-29", "0000-01-01", "2026-01-01 24:00", "2026-01-01 10:60",
    "2026-01-01 10:00:60", "2026-01-01 10", "10:00", "2026-01-01 10:00+02:00", "2026-01-01 10:00:00.1234",
    "2026-1-1", "now"]) assert.equal(T.read(text), null, text);
});

test("a picked time is written to the minute, with seconds and milliseconds only when not zero", () => {
  assert.equal(T.write("2026-01-02", "14:05", false), "2026-01-02 14:05");
  assert.equal(T.write("2026-01-02", "9:05:00.000", false), "2026-01-02 09:05");
  assert.equal(T.write("2026-01-02", " 14:05:09 ", false), "2026-01-02 14:05:09");
  assert.equal(T.write("2026-01-02", "14:05:00.5", false), "2026-01-02 14:05:00.500");
  assert.equal(T.write("2026-01-02", "00:00", false), "2026-01-02 00:00");
});

test("a bare date stays bare while its time is midnight", () => {
  assert.equal(T.write("2026-01-02", "00:00", true), "2026-01-02");
  assert.equal(T.write("2026-01-02", "00:01", true), "2026-01-02 00:01");
});

test("a time that cannot be read is not written", () => {
  for (const time of ["", "14", "24:00", "14:60", "14:05:60", "14:05 PM", "14:05Z", "14:05:00.1234"])
    assert.equal(T.write("2026-01-02", time, false), null, time);
});

test("replacing a literal rewrites only its quoted text", () => {
  const sql = "a >= Timestamp '2026-01-01T00:00Z' AND a < TIMESTAMP '2026-01-02' -- end";
  assert.equal(T.replace(sql, T.literals(sql)[1], "2026-01-03"),
    "a >= Timestamp '2026-01-01T00:00Z' AND a < TIMESTAMP '2026-01-03' -- end");
});

test("a month is laid out in weeks that start on Monday", () => {
  const jan = T.monthDays("2026-01");  // 1 January 2026 is a Thursday
  assert.deepEqual(jan.slice(0, 4), [null, null, null, { day: 1, date: "2026-01-01" }]);
  assert.deepEqual(jan.at(-1), { day: 31, date: "2026-01-31" });
  assert.equal(jan.length, 3 + 31);
  assert.equal(T.monthDays("2024-02").filter(Boolean).length, 29);
  assert.equal(T.monthDays("2026-06")[0].date, "2026-06-01");  // a Monday
});

test("moving between months crosses years and stops at the first and last the query runner accepts", () => {
  assert.equal(T.addMonths("2026-01", -1), "2025-12");
  assert.equal(T.addMonths("2026-12", 1), "2027-01");
  assert.equal(T.addMonths("2026-03", 12), "2027-03");
  assert.equal(T.addMonths("0001-01", -1), "0001-01");
  assert.equal(T.addMonths("9999-12", 12), "9999-12");
});

test("today is the UTC date", () => {
  assert.equal(T.today(Date.UTC(2026, 0, 2, 23, 59)), "2026-01-02");
});
