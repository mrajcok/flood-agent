"""Query execution against the Telemetry Database and Result Table access.

Telemetry Database: opened read-only. Result Tables: created via CTAS in a separate,
writable results database that is ATTACHed to the (read-only) telemetry connection.
"""

import ipaddress
import os
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Collection, Iterator, NamedTuple

from flood_agent import table_names
from flood_agent.table_sources import Authorizer, Recorded, fold, sources_of, telemetry_reads
from flood_agent.tool_outcome import Counted, Failed, ResultTableMade, Stopped


def _rename_table(results_db: Path, old: str, new: str) -> None:
    con = sqlite3.connect(results_db)
    try:
        taken = {r[0].lower() for r in con.execute("SELECT name FROM sqlite_master")}
        if new.lower() in taken:
            raise ValueError(f"A table named {new} already exists.")
        con.execute(f"ALTER TABLE {table_names.quote(old)} RENAME TO {table_names.quote(new)}")
        con.commit()
    finally:
        con.close()


def _drop_table(results_db: Path, name: str) -> None:
    with closing(sqlite3.connect(results_db)) as con, con:
        con.execute(f"DROP TABLE IF EXISTS {table_names.quote(name)}")


def _swap_table(results_db: Path, temp: str, name: str) -> None:
    con = sqlite3.connect(results_db, isolation_level=None, timeout=10)  # autocommit: the BEGIN below is ours
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute(f"DROP TABLE IF EXISTS {table_names.quote(name)}")
            con.execute(f"ALTER TABLE {table_names.quote(temp)} RENAME TO {table_names.quote(name)}")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.close()


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


Held = Callable[[str], bool]
"""Whether the table registry holds a name for a Result Table or Saved Table."""


def _free_name(con: sqlite3.Connection, held: Held) -> str:
    """`rt_<date>_<time>`, with `_2`, `_3`... until it names neither a table in the results database nor one the
    registry holds. `con` must hold the write lock on the results database: then no table there can be made, renamed
    or dropped, and a generated name is registered only while its table is there, so the answer stays true until the
    transaction ends."""
    base = f"rt_{_timestamp()}"
    taken = {r[0] for r in con.execute("SELECT name FROM results.sqlite_master WHERE name LIKE ? ESCAPE '\\'",
                                       (base.replace("_", "\\_") + "%",))}
    name, n = base, 1
    while name in taken or held(name):
        n += 1
        name = f"{base}_{n}"
    return name


_FORBIDDEN_WORDS = {
    "insert", "update", "delete", "drop", "create", "alter", "attach", "detach",
    "pragma", "vacuum", "reindex", "analyze", "begin", "commit",
    "rollback", "savepoint", "release",
}
_ONLY_SELECT = "Only a single read-only SELECT statement is allowed."
_QUOTE_HINT = (' A word the check does not allow (such as "analyze") may be a column name: put it in double quotes, '
               'like "analyze".')
# Words that are SQL keywords, not names: a column called one of these must be quoted to be selected.
_KEYWORDS = _FORBIDDEN_WORDS | {
    "select", "from", "where", "group", "order", "by", "having", "limit", "offset", "union", "all", "distinct",
    "as", "on", "join", "left", "right", "inner", "outer", "cross", "natural", "using", "and", "or", "not", "in",
    "is", "null", "like", "glob", "between", "case", "when", "then", "else", "end", "with", "table", "index",
    "view", "values", "set", "into", "exists", "except", "intersect", "default", "key", "primary", "references",
    "replace", "to", "add", "column", "check", "collate", "constraint", "foreign", "unique", "if", "for", "no",
    "of", "row", "rows", "range", "window", "over", "partition", "filter", "current", "escape", "cast", "plan",
    "query", "explain",
}


class QueryRejected(Exception):
    pass


class QueryFailed(Exception):
    """The database failed a query runner operation. The message holds no value from the database or the SQL; the
    database's own error is the cause."""


class _TimedOut(sqlite3.OperationalError):
    """The query timeout ended a statement. The message is ours, so it is safe as it stands."""


@contextmanager
def _database_errors():
    try:
        yield
    except sqlite3.Error as e:
        reason = str(e) if isinstance(e, _TimedOut) else sanitize_error(str(e), keep_table_names=True)
        raise QueryFailed(reason) from e


LIMIT_IN_SQL_CELL = (
    "End the query without LIMIT: a SQL Cell's row cap is set in its rows drop-down (the \u201c\u2264 N rows\u201d button at "
    "the top right of the cell), and the cap is what limits the rows kept."
)


def ends_with_limit(sql: str) -> bool:
    """True if the statement ends in `LIMIT n` (or `LIMIT n OFFSET m`, `LIMIT m, n`). A LIMIT inside a subquery does
    not count: the statement then ends in a closing bracket."""
    words = _scan(sql).words
    body = sql.rstrip().rstrip(";").rstrip()
    return bool(words) and body[-1:].isdigit() and (words[-1] == "limit" or words[-2:] == ["limit", "offset"])


def split_limit(sql: str) -> tuple[str, int | None]:
    """The statement without its final `LIMIT n`, and `n`. As it was, with None, if it does not end that way, `n` is 0,
    or it has an OFFSET (which a row cap cannot stand for)."""
    found = re.search(r"\blimit\s+([0-9]+)\s*;?\s*\Z", sql, re.IGNORECASE)
    if found and int(found[1]):
        head = sql[: found.start()].rstrip()
        if _scan(head).words + ["limit"] == _scan(sql).words:  # not a LIMIT written in a comment
            return head, int(found[1])
    return sql, None


class _String(NamedTuple):
    """A closed single-quoted string, `sql[start:end]` with its quotes. `previous_word` is the unquoted word before
    it, lower-cased, with only space or comments between them; it starts at `previous_word_start`. It is None if there
    is no such word, or the word follows a dot and so is a column of a table, as in `t.timestamp 'My col'`."""

    start: int
    end: int
    previous_word: str | None
    previous_word_start: int


class _Scan(NamedTuple):
    words: list[str]  # unquoted words, lower-cased
    semis: list[int]  # position of every ';' outside comments and quotes
    strings: list[_String]


def _scan(sql: str) -> _Scan:
    """Tokenise just enough to see past comments and quoted text. The time picker finds literals the same way
    (static/sql_times.js); tests/test_time_picker.py checks that the two agree."""
    words: list[str] = []
    semis: list[int] = []
    strings: list[_String] = []
    previous_word, previous_word_start = None, 0  # as in _String, for the token about to be read
    after_dot = False
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif c.isspace():
            i += 1
        else:  # a token: space and comments are not, so they leave what came before as it was
            word, word_start = None, i
            if c in "'\"`":
                i += 1
                while i < n:
                    if sql[i] == c:
                        if sql.startswith(c, i + 1):  # doubled quote escape
                            i += 2
                            continue
                        break
                    i += 1
                if c == "'" and i < n:
                    strings.append(_String(word_start, i + 1, previous_word, previous_word_start))
                i += 1
            elif c == "[":
                j = sql.find("]", i)
                i = n if j < 0 else j + 1
            elif c == ";":
                semis.append(i)
                i += 1
            elif c.isalpha() or c == "_":
                while i < n and (sql[i].isalnum() or sql[i] == "_"):
                    i += 1
                words.append(sql[word_start:i].lower())
                if not after_dot:
                    word = words[-1]
            else:
                i += 1
            previous_word, previous_word_start = word, word_start
            after_dot = c == "."
    return _Scan(words, semis, strings)


def leading_words(sql: str) -> list[str]:
    """The statement's unquoted words, lower-cased and in order, so comments and quoted text are not mistaken for how
    it starts."""
    return _scan(sql).words


def validate_select(sql: str) -> str:
    """Accept a single read-only SELECT (optionally WITH ... SELECT). Returns the SQL
    without its one optional trailing semicolon. Raises QueryRejected otherwise."""
    scan = _scan(sql)
    words, semis = scan.words, scan.semis
    if not words or words[0] not in ("select", "with"):
        raise QueryRejected(_ONLY_SELECT)
    if _FORBIDDEN_WORDS & set(words):
        raise QueryRejected(_ONLY_SELECT + _QUOTE_HINT)
    if len(semis) > 1:
        raise QueryRejected(_ONLY_SELECT)
    if semis:
        # The only permitted semicolon is a trailing one (only comments/space may follow).
        tail = _scan(sql[semis[0] + 1 :])
        if tail.words or tail.semis:
            raise QueryRejected(_ONLY_SELECT)
        return sql[: semis[0]]
    return sql


_BAD_TIME = "Write a time as TIMESTAMP 'YYYY-MM-DD HH:MM[:SS]', in UTC."
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# What a TIMESTAMP literal may hold: a date, optionally with a time to the minute, second or millisecond, then
# optionally `Z` or ` UTC`.
_TIME_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)(?:[ T](\d\d):(\d\d)(?::(\d\d)(?:\.(\d{1,3}))?)?)?(?:Z| UTC)?",
                      re.ASCII | re.IGNORECASE)


def _for_sqlite(select: str) -> str:
    """`select` as SQLite can run it: each `TIMESTAMP '...'` literal, a UTC time, replaced by its epoch ms, which is
    what the time columns of the SQLite stand-in hold. Raises QueryRejected for a literal that holds anything else."""
    parts, done = [], 0
    for literal in _scan(select).strings:
        if literal.previous_word == "timestamp":
            time_ms = _epoch_ms(select[literal.start + 1 : literal.end - 1])
            # Spaced, so the number does not run into a neighbouring word or minus sign.
            parts += [select[done : literal.previous_word_start], f" {time_ms} "]
            done = literal.end
    return "".join(parts) + select[done:]


def _epoch_ms(text: str) -> int:
    found = _TIME_RE.fullmatch(text)
    if not found:
        raise QueryRejected(_BAD_TIME)
    year, month, day, hour, minute, second = (int(part or 0) for part in found.groups()[:6])
    millis = int((found[7] or "").ljust(3, "0"))
    try:
        moment = datetime(year, month, day, hour, minute, second, millis * 1000, tzinfo=timezone.utc)
    except ValueError:
        raise QueryRejected(_BAD_TIME) from None  # an impossible date or time; Python's reason quotes it
    return (moment - _EPOCH) // timedelta(milliseconds=1)


def sql_name(identifier: str) -> str:
    """`identifier` as it is written in a query: bare when it is a plain name, double-quoted when it is a keyword
    or has odd characters."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", identifier) and identifier.lower() not in _KEYWORDS:
        return identifier
    return table_names.quote(identifier)


def _table_columns(telemetry_db: Path, results_db: Path, name: str, telemetry: bool) -> list[dict] | None:
    if telemetry:
        con = sqlite3.connect(f"file:{telemetry_db}?mode=ro", uri=True)
        try:
            cols = [{"name": n, "type": t or "ANY"} for n, t in
                    con.execute("SELECT name, type FROM pragma_table_info(?)", (name,))]
        finally:
            con.close()
    else:
        described = _describe_results_table(results_db, name)
        cols = described["columns"] if described else []
    return [{**c, "insert": sql_name(c["name"])} for c in cols] or None


def now_ms() -> int:
    """The SQL function now(): the current time in epoch ms. FIXED_NOW_MS (set by the eval runner)
    pins it, so a question about "the last hour" has one answer from run to run."""
    fixed = os.environ.get("FIXED_NOW_MS")
    return int(fixed) if fixed else int(time.time() * 1000)


def in_cidr(ip, cidr):
    """SQLite UDF: 1 if `ip` is inside `cidr`, else 0 (NULL/invalid input -> NULL).

    Handles IPv4 and IPv6. Mixed families give 0, except an IPv4-mapped IPv6 address
    (::ffff:a.b.c.d), which matches an IPv4 block. No Ocient equivalent yet (#251)."""
    if ip is None or cidr is None:
        return None
    try:
        addr = ipaddress.ip_address(ip)
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    if addr.version == 6 and net.version == 4 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return int(addr.version == net.version and addr in net)


def _null_safe(fn, types=None):
    """Wrap a stand-in so a NULL argument gives NULL, as in Ocient. With `types` (one per argument),
    an argument of another type (a number or blob where text is expected) gives NULL too."""

    def wrapper(*args):
        if any(a is None for a in args):
            return None
        if types and not all(isinstance(a, t) for a, t in zip(args, types)):
            return None
        return fn(*args)

    return wrapper


def _split_part(s, delim, n):
    """1-based; '' when n is out of range (PostgreSQL convention). Negative n isn't offered."""
    if n < 1:
        return ""
    parts = s.split(delim) if delim else [s]
    return parts[n - 1] if n <= len(parts) else ""


def _regexp_substr(s, pattern):
    m = re.search(pattern, s)
    return m.group(0) if m else None


# SQLite stand-ins for Ocient's string functions, registered under the Ocient names so the
# SQL the LLM writes runs unchanged in production. The regex functions use Python's re.
_STRING_FUNCTIONS = {
    "ENDSWITH": (2, lambda s, suffix: int(s.endswith(suffix)), (str, str)),
    "STARTSWITH": (2, lambda s, prefix: int(s.startswith(prefix)), (str, str)),
    "SPLIT_PART": (3, _split_part, (str, str, int)),
    "REGEXP_SUBSTR": (2, _regexp_substr, (str, str)),
    "REGEXP_COUNT": (2, lambda s, pattern: len(re.findall(pattern, s)), (str, str)),
    "REVERSE": (1, lambda s: s[::-1], (str,)),
}


_DENIAL_RE = re.compile(r"is prohibited|not authorized", re.I)
_QUALIFIED_RE = re.compile(r"\b(?:results|main|temp)\.\w+(?:\.\w+)?", re.I)
_NUMBER_RE = re.compile(r"(?<![A-Za-z_])\d+(\.\d+)*")
# A whole generated table name (group 1), else a number.
_NAME_OR_NUMBER_RE = re.compile(rf"(?<!\w)({table_names.GENERATED_RE.pattern})(?!\w)|{_NUMBER_RE.pattern}")


ACCESS_DENIED = "Access to a table or column was denied."


def sanitize_error(message: str, keep_table_names: bool = False) -> str:
    """Strip quoted literals and numbers from an SQLite error before it reaches the LLM.

    Authorizer denials ("access to results.<table>.col is prohibited", "not authorized") are
    replaced wholesale so no table or column name from a denied read (possibly another
    notebook's) reaches the LLM; any other database-qualified reference is redacted.

    `keep_table_names` leaves a whole generated table name (`rt_<date>_<time>`) as it is, so a reason
    shown to the user says which table it means. A failed run's or count's `error` does not ask for it."""
    if _DENIAL_RE.search(message):
        return ACCESS_DENIED
    message = _QUALIFIED_RE.sub("<table>", message)
    message = re.sub(r"'[^']*'?|\"[^\"]*\"?|`[^`]*`?", "<literal>", message)
    if keep_table_names:
        return _NAME_OR_NUMBER_RE.sub(lambda m: m[1] or "<n>", message)
    return _NUMBER_RE.sub("<n>", message)


_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}
_RESULT_WRITES = {sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE}


def _authorizer(allowed_tables: set[str] | None = None, refused_reads: set[str] | None = None):
    """Single authorizer enforcing both policies (SQLite allows only one per connection):
    1. action allow-list: SELECT/READ/FUNCTION/RECURSIVE, plus create/insert/update on the
       results database for the CTAS. No ATTACH, PRAGMA, DDL/DML elsewhere.
    2. reads in the results database are limited to `allowed_tables` (the live tables). The name of each table whose
       read it refuses is added to `refused_reads`."""
    allowed = {t.lower() for t in allowed_tables or ()}

    def authorizer(action, arg1, arg2, dbname, source):
        if action in _ALLOWED_ACTIONS:
            if action == sqlite3.SQLITE_READ and dbname == "results":
                name = (arg1 or "").lower()
                if not name.startswith("sqlite_") and name not in allowed:
                    if refused_reads is not None:
                        refused_reads.add(name)
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action in _RESULT_WRITES and dbname == "results":
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorizer


def _open_connection(telemetry_db: Path, results_db: Path, authorize: Authorizer | None = None) -> sqlite3.Connection:
    """Read-only Telemetry Database connection with the results database attached and a
    restrictive authorizer installed: `authorize`, or one that lets no table in the results database be read."""
    con = sqlite3.connect(f"file:{telemetry_db}?mode=ro", uri=True)
    con.execute("ATTACH DATABASE ? AS results", (f"file:{results_db}?mode=rwc",))
    con.create_function("in_cidr", 2, in_cidr, deterministic=True)
    con.create_function("now", 0, now_ms)
    for name, (nargs, fn, types) in _STRING_FUNCTIONS.items():
        con.create_function(name, nargs, _null_safe(fn, types), deterministic=True)
    con.set_authorizer(authorize or _authorizer())
    return con


_TIMEOUT_GUIDANCE = (
    "The query exceeded the {s:g} second time limit and was aborted. "
    "Aggregate the data (GROUP BY), narrow the etime time range, or add filters."
)
_TRUNCATED_NOTE = (
    "The Result Table was truncated to its first {n:,} rows; there are probably more. Do not present it as the "
    "complete answer. For a top-N question, use ORDER BY with a LIMIT; otherwise aggregate (GROUP BY) or add filters."
)


@contextmanager
def _deadline(con: sqlite3.Connection, timeout_s: float, stop: threading.Event | None = None):
    """Abort statements on `con` after `timeout_s` seconds, or as soon as `stop` is set (a user's Stop).
    Yields a callable that says whether the deadline fired."""
    end = time.monotonic() + timeout_s
    fired = False

    def _progress():
        nonlocal fired
        if stop is not None and stop.is_set():
            return 1
        if time.monotonic() > end:
            fired = True
            return 1
        return 0

    con.set_progress_handler(_progress, 1000)
    try:
        yield lambda: fired
    finally:
        con.set_progress_handler(None, 0)


def _failure(e: sqlite3.Error, timed_out: bool, timeout_s: float, refused_reads: set[str],
             stop: threading.Event | None = None, executed_sql: str | None = None) -> Failed | Stopped:
    """The outcome of a query SQLite ended: a sanitised `error` for the LLM plus `raw_error` for the Trace;
    `Stopped` when the user's Stop caused it."""
    if stop is not None and stop.is_set() and not timed_out:
        return Stopped(raw_error=str(e), executed_sql=executed_sql)
    error = _TIMEOUT_GUIDANCE.format(s=timeout_s) if timed_out else sanitize_error(str(e))
    gone = bool(refused_reads) or str(e).startswith("no such table")  # an expired or deleted table is either
    return Failed(error, raw_error=str(e), executed_sql=executed_sql, kind="table_gone" if gone else "other")


_OUT_OF_SCOPE = "{table} is not in scope; call add_to_scope first"
_ADDED_THIS_STEP = ("{table} was added to scope in this step: read what add_to_scope returned, then run the query "
                    "in your next step")


def _scope_refusal(
    con: sqlite3.Connection, query: str, authorize: Authorizer, scope: Collection[str], adding: Collection[str],
) -> Failed | None:
    """The failure for a `query` that reads a Telemetry table outside `scope`, one line naming each, else
    None. A table among `adding`, on its way into the scope, gets a line saying to try again later rather than to add
    it. It holds table names only. `authorize` is the query authorizer, and `con` is left under it."""
    read = telemetry_reads(con, query, authorize)
    con.set_authorizer(authorize)
    outside = sorted(read - {fold(table) for table in scope})
    if not outside:
        return None
    coming = {fold(table) for table in adding}
    error = "\n".join((_ADDED_THIS_STEP if table in coming else _OUT_OF_SCOPE).format(table=table) for table in outside)
    return Failed(error, raw_error=error)


def _run_query(
    telemetry_db: Path,
    results_db: Path,
    sql: str,
    timeout_s: float,
    max_rows: int,
    recorded: Recorded,
    held: Held,
    allowed_tables: set[str] | None = None,
    title: str = "",
    stop: threading.Event | None = None,
    scope: Collection[str] | None = None,
    adding: Collection[str] = (),
) -> ResultTableMade | Failed | Stopped:
    try:
        select = _for_sqlite(validate_select(sql))
    except QueryRejected as e:
        return Failed(str(e))
    refused_reads: set[str] = set()
    authorize = _authorizer(allowed_tables, refused_reads)
    con = _open_connection(telemetry_db, results_db, authorize)
    executed = ""
    try:
        query = f"SELECT * FROM (\n{select}\n) LIMIT {int(max_rows)}"
        with _deadline(con, timeout_s, stop) as timed_out:
            try:
                # One transaction until the sources are established. It takes the write lock on the results database
                # first, so the name stays free until the table is made under it, and no table the query reads can be
                # replaced.
                con.set_authorizer(None)
                con.execute("BEGIN IMMEDIATE")
                con.set_authorizer(authorize)
                name = _free_name(con, held)
                executed = f"CREATE TABLE results.{name} AS {query}"
                if scope is not None and (refusal := _scope_refusal(con, query, authorize, scope, adding)):
                    return refusal
                con.execute(executed)
            except sqlite3.Error as e:
                return _failure(e, timed_out(), timeout_s, refused_reads, stop, executed_sql=executed)
        try:
            sources = sources_of(con, query, authorize, recorded)
            con.commit()
            count = con.execute(f"SELECT COUNT(*) FROM results.{name}").fetchone()[0]
            info = [(r[1], r[2]) for r in con.execute(f"PRAGMA results.table_info({name})")]
            cols = _column_types(con, f"results.{name}", info)
        except sqlite3.Error as e:
            return _failure(e, False, timeout_s, refused_reads, stop, executed_sql=executed)
    finally:
        con.close()
    truncated_to = note = None
    if count >= max_rows:
        # Exactly `max_rows` rows are indistinguishable from "more than max_rows" without fetching an
        # extra row, so we assume there are more.
        truncated_to, note = max_rows, _TRUNCATED_NOTE.format(n=max_rows)
    return ResultTableMade(name, cols, count, truncated_to, note, executed_sql=executed, sources=sources)


def _explain_query(
    telemetry_db: Path, results_db: Path, sql: str, timeout_s: float, allowed_tables: set[str] | None = None
) -> list[dict]:
    select = _for_sqlite(validate_select(sql))
    con = _open_connection(telemetry_db, results_db, _authorizer(allowed_tables))
    try:
        with _deadline(con, timeout_s) as timed_out:
            try:
                rows = con.execute(f"EXPLAIN QUERY PLAN {select}").fetchall()
            except sqlite3.Error as e:
                if timed_out():
                    raise _TimedOut(_TIMEOUT_GUIDANCE.format(s=timeout_s)) from e
                raise
    finally:
        con.close()
    depth: dict[int, int] = {}
    plan = []
    for node, parent, _, detail in rows:
        depth[node] = depth[parent] + 1 if parent in depth else 0
        plan.append({"depth": depth[node], "detail": detail})
    return plan


COUNT_GUIDANCE = (
    "A count query must have the form SELECT COUNT(...) FROM ... (optionally COUNT(...) AS name) "
    "and return one non-negative integer, e.g. SELECT COUNT(*) FROM flows WHERE ..."
)
# The select list must be exactly one bare COUNT(...): no other column, alias trick or arithmetic.
_COUNT_FORM_RE = re.compile(r"^\s*select\s+count\s*\([^()]*\)\s*(?:as\s+\w+\s+)?from\s", re.I)


def looks_like_count(sql: str) -> bool:
    """Whether the statement has the count form (`SELECT COUNT(...) FROM ...`), as `QueryRunner.count` checks it."""
    try:
        return _COUNT_FORM_RE.match(validate_select(sql)) is not None
    except QueryRejected:
        return False


def _wrong_count_shape() -> Failed:
    return Failed(COUNT_GUIDANCE, kind="wrong_count_shape")


def _run_count_query(
    telemetry_db: Path,
    results_db: Path,
    sql: str,
    timeout_s: float,
    allowed_tables: set[str] | None = None,
    stop: threading.Event | None = None,
    scope: Collection[str] | None = None,
    adding: Collection[str] = (),
) -> Counted | Failed | Stopped:
    try:
        select = validate_select(sql)
        if not _COUNT_FORM_RE.match(select):
            return _wrong_count_shape()
        select = _for_sqlite(select)
    except QueryRejected as e:
        return Failed(str(e))
    refused_reads: set[str] = set()
    authorize = _authorizer(allowed_tables, refused_reads)
    con = _open_connection(telemetry_db, results_db, authorize)
    try:
        query = f"SELECT * FROM (\n{select}\n) LIMIT 2"
        with _deadline(con, timeout_s, stop) as timed_out:
            try:
                if scope is not None and (refusal := _scope_refusal(con, query, authorize, scope, adding)):
                    return refusal
                rows = con.execute(query).fetchall()
            except sqlite3.Error as e:
                return _failure(e, timed_out(), timeout_s, refused_reads, stop)
    finally:
        con.close()
    if len(rows) != 1 or len(rows[0]) != 1:
        return _wrong_count_shape()
    value = rows[0][0]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _wrong_count_shape()
    return Counted(value)


def shorten_sql(sql: str, limit: int = 60) -> str:
    """The SQL on one line, cut to `limit` characters (with an ellipsis): a SQL Cell's table title."""
    one_line = " ".join(sql.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1].rstrip() + "\u2026"


def _result_table_columns(results_db: Path, name: str) -> list[str] | None:
    if not Path(results_db).exists():
        return None
    con = sqlite3.connect(f"file:{results_db}?mode=ro", uri=True)
    try:
        cols = [r[0] for r in con.execute("SELECT name FROM pragma_table_info(?)", (name,))]
    finally:
        con.close()
    return cols or None


def _column_types(con: sqlite3.Connection, table: str, info: list[tuple[str, str]]) -> list[dict]:
    """Each column's declared type, or for a computed column (SUM, AVG, ...: SQLite declares
    none) the type of its first non-NULL value, e.g. INTEGER or REAL. ANY if every value is NULL.
    `table` is already quoted or qualified for SQL."""
    cols = []
    for col, declared in info:
        if not declared:
            q = table_names.quote(col)
            first = con.execute(f"SELECT upper(typeof({q})) FROM {table} WHERE {q} IS NOT NULL LIMIT 1").fetchone()
            declared = first[0] if first else "ANY"
        cols.append({"name": col, "type": declared})
    return cols


def _describe_results_table(results_db: Path, name: str) -> dict | None:
    """Column names and types plus row count of a table in the results database, never rows.
    The caller has already checked that `name` is a registered, live table."""
    if not Path(results_db).exists():
        return None
    con = sqlite3.connect(f"file:{results_db}?mode=ro", uri=True)
    try:
        info = con.execute("SELECT name, type FROM pragma_table_info(?)", (name,)).fetchall()
        if not info:
            return None
        count = con.execute(f"SELECT COUNT(*) FROM {table_names.quote(name)}").fetchone()[0]
        columns = _column_types(con, table_names.quote(name), info)
    finally:
        con.close()
    return {"columns": columns, "row_count": count}


class InvalidSort(ValueError):
    pass


def _ipv4_key(value) -> int | None:
    """The numeric value of a dotted-quad IPv4 string, or None if `value` is not one."""
    if not isinstance(value, str):
        return None
    parts = value.split(".")
    if len(parts) != 4 or not all(p.isascii() and p.isdigit() and int(p) <= 255 for p in parts):
        return None
    a, b, c, d = (int(p) for p in parts)
    return (a << 24) | (b << 16) | (c << 8) | d


def _fetch_rows(
    results_db: Path,
    name: str,
    columns: list[str] | None = None,
    page: int = 1,
    page_size: int = 50,
    sort: str | None = None,
    descending: bool = False,
) -> dict:
    all_cols = _result_table_columns(results_db, name)
    if all_cols is None:
        raise KeyError(name)
    if sort is not None and sort not in all_cols:
        raise InvalidSort(sort)
    cols = [c for c in (columns or all_cols) if c in all_cols]
    select = ", ".join(table_names.quote(c) for c in cols)
    con = sqlite3.connect(f"file:{results_db}?mode=ro", uri=True)
    con.create_function("ipv4_key", 1, _ipv4_key, deterministic=True)
    try:
        order = ""
        if sort is not None:
            q = table_names.quote(sort)
            # An IP column (every non-null value a dotted quad) sorts by numeric address value.
            tbl = table_names.quote(name)
            has_values = con.execute(f"SELECT 1 FROM {tbl} WHERE {q} IS NOT NULL LIMIT 1").fetchone()
            not_ip = has_values and con.execute(
                f"SELECT 1 FROM {tbl} WHERE {q} IS NOT NULL AND ipv4_key({q}) IS NULL LIMIT 1"
            ).fetchone()
            is_ip = bool(has_values) and not not_ip
            key = f"ipv4_key({q})" if is_ip else q
            order = f" ORDER BY {key} {'DESC' if descending else 'ASC'}, rowid"
        total = con.execute(f"SELECT COUNT(*) FROM {table_names.quote(name)}").fetchone()[0]
        rows = [
            list(r)
            for r in con.execute(
                f"SELECT {select} FROM {table_names.quote(name)}{order or ' ORDER BY rowid'} LIMIT ? OFFSET ?",
                (page_size, (page - 1) * page_size),
            )
        ]
    finally:
        con.close()
    return {"columns": cols, "rows": rows, "total": total, "page": page, "page_size": page_size}


def _result_table_row_count(results_db: Path, name: str) -> int | None:
    if _result_table_columns(results_db, name) is None:
        return None
    con = sqlite3.connect(f"file:{results_db}?mode=ro", uri=True)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table_names.quote(name)}").fetchone()[0]
    finally:
        con.close()


def _fetch_records(results_db: Path, name: str, limit: int) -> list[dict]:
    data = _fetch_rows(results_db, name, page_size=limit)
    return [dict(zip(data["columns"], row)) for row in data["rows"]]


def _iter_all_rows(results_db: Path, name: str):
    """(columns, row iterator) for the whole Result Table (PSV export). The query has started when this returns, so
    the rows are those the table holds now, even if it is replaced before they have all been read."""
    all_cols = _result_table_columns(results_db, name)
    if all_cols is None:
        raise KeyError(name)
    # The rows are read from whichever threads the response is sent on, one at a time.
    con = sqlite3.connect(f"file:{results_db}?mode=ro", uri=True, check_same_thread=False)
    try:
        cursor = con.execute(
            f"SELECT {', '.join(table_names.quote(c) for c in all_cols)} FROM {table_names.quote(name)} ORDER BY rowid")
    except BaseException:
        con.close()
        raise

    def gen():
        try:
            yield from cursor
        finally:
            con.close()

    return all_cols, gen()


class QueryRunner:
    """How callers query: built once with the Telemetry Database, the results database, the query timeout and
    `readable`, which returns the tables a query may read now (ADR 0003: every live Result Table, Saved Table and
    Lookup Table). `recorded` gives the record of a table in the results database, for the sources of a query that
    reads it, and `held` says which names the table registry holds, so that a new table is given none of them. Each
    operation takes only what varies per call.

    The SQL given to `run`, `count` and `explain` may write an absolute time as a UTC `TIMESTAMP '...'` literal
    (ADR 0009).

    A database error is raised as `QueryFailed`; `run` and `count` instead report a failure of the query itself
    in the outcome they return. The operations that take a table name do not check that it is live: the caller has."""

    def __init__(self, telemetry_db: Path, results_db: Path, timeout_s: float, readable: Callable[[], set[str]],
                 recorded: Recorded, held: Held):
        self._telemetry_db, self._results_db = telemetry_db, results_db
        self._timeout_s, self._readable, self._recorded, self._held = timeout_s, readable, recorded, held

    def run(self, sql: str, max_rows: int, title: str = "", stop: threading.Event | None = None,
            scope: Collection[str] | None = None,
            adding: Collection[str] = ()) -> ResultTableMade | Failed | Stopped:
        """Run the SQL as CTAS into a new Result Table. The `ResultTableMade` holds under `sources` the Telemetry
        Database tables its rows came from (`table_sources.Sources`, established while no table it read could be
        replaced), for the Table Catalog and never the LLM.

        At most `max_rows` rows are kept; a result of exactly `max_rows` rows is reported as truncated
        (`truncated_to`, `note`).

        A `Failed` has a sanitised `error` (safe for the LLM) and, for SQLite errors and scope refusals,
        a `raw_error`, which is for the Trace and the logs and never the LLM. Its `kind` is `table_gone` when the query
        reads a table that does not exist, or one in the results database that may not be read (expired or deleted),
        else `other`.
        Setting `stop` aborts the query; the outcome is then `Stopped`.

        `scope`, when given, holds the only Telemetry Database tables the query may read (an LLM's Semantic Layer
        scope): one that reads any other fails, naming it, and makes no table. A table in the results database may be
        read whatever it was made from. `adding` names tables outside `scope` that are on their way into it: for those
        the failure says to query them later."""
        readable = self._readable()  # outside: a failure to read the set is not a query failure
        with _database_errors():
            return _run_query(self._telemetry_db, self._results_db, sql, self._timeout_s, max_rows, self._recorded,
                              self._held, readable, title, stop, scope, adding)

    def count(self, sql: str, stop: threading.Event | None = None, scope: Collection[str] | None = None,
              adding: Collection[str] = ()) -> Counted | Failed | Stopped:
        """Run a `SELECT COUNT(...) FROM ...` and return the number itself (no Result Table). The one
        place a telemetry-derived value reaches the LLM, so the select list must be a bare COUNT and
        the result one non-negative integer: a `Failed` of kind `wrong_count_shape` otherwise. A `Failed` carries
        `raw_error` and `kind` like `run`'s, and `scope` and `adding` mean what they do there."""
        readable = self._readable()
        with _database_errors():
            return _run_count_query(self._telemetry_db, self._results_db, sql, self._timeout_s, readable, stop,
                                    scope, adding)

    def explain(self, sql: str) -> list[dict]:
        """The Query Plan of a single read-only SELECT, as steps of {depth, detail} in plan order. No rows are
        read and nothing is created. Runs under the same rails as `run` (validation, read-only connection,
        authorizer, timeout). Raises `QueryRejected` or `QueryFailed`; their messages are for the user, never
        the LLM."""
        with _database_errors():
            return _explain_query(self._telemetry_db, self._results_db, sql, self._timeout_s, self._readable())

    def describe(self, name: str) -> dict | None:
        """A results-database table's columns and row count; None if it is not there."""
        with _database_errors():
            return _describe_results_table(self._results_db, name)

    def table_columns(self, name: str, telemetry: bool) -> list[dict] | None:
        """A table's column names and types (never rows), each with `insert`, the text to put in a query. `telemetry`
        says which database `name` is in; None if it has no columns there."""
        with _database_errors():
            return _table_columns(self._telemetry_db, self._results_db, name, telemetry)

    def row_count(self, name: str) -> int | None:
        """A results-database table's row count; None if it is not there."""
        with _database_errors():
            return _result_table_row_count(self._results_db, name)

    def result_columns(self, name: str) -> list[str] | None:
        """A results-database table's column names; None if it is not there."""
        with _database_errors():
            return _result_table_columns(self._results_db, name)

    def fetch_rows(self, name: str, columns: list[str] | None = None, page: int = 1, page_size: int = 50,
                   sort: str | None = None, descending: bool = False) -> dict:
        """Internal data path: one page of a Result Table as JSON-able data. Never an LLM tool.

        `sort` must exactly match a column of the table (validated against its schema, then quoted), else
        `InvalidSort`; ties break on rowid so paging is stable. KeyError if the table is not there."""
        with _database_errors():
            return _fetch_rows(self._results_db, name, columns, page, page_size, sort, descending)

    def all_rows(self, name: str) -> tuple[list[str], Iterator[tuple]]:
        """(columns, row iterator) for a whole table (PSV export). KeyError if not there."""
        with _database_errors():
            columns, rows = _iter_all_rows(self._results_db, name)

        def guarded():
            with _database_errors():
                yield from rows

        return columns, guarded()

    def chart_rows(self, name: str, limit: int) -> list[dict]:
        """Internal data path for charts: the first `limit` rows (the chart row cap) as JSON objects (Vega-Lite's
        shape). Never an LLM tool. KeyError if the table is not there."""
        with _database_errors():
            return _fetch_records(self._results_db, name, limit)

    def drop(self, name: str) -> None:
        """Drop a results-database table if it is there."""
        with _database_errors():
            _drop_table(self._results_db, name)

    def swap(self, temp: str, name: str) -> None:
        """Replace table `name`, if it is there (a crash may have left it missing: ADR 0008), with `temp` (which takes
        the name) in one transaction, so a reader sees the old rows or the new, never a half-written table. On error
        nothing changes."""
        with _database_errors():
            _swap_table(self._results_db, temp, name)

    def rename(self, old: str, new: str) -> None:
        """Rename a results-database table; ValueError (changing nothing) if `new` is taken."""
        with _database_errors():
            _rename_table(self._results_db, old, new)
