import json
import shutil
import subprocess
from pathlib import Path

import pytest

from flood_agent import queries

SQL_TIMES = Path(__file__).parents[1] / "src" / "flood_agent" / "static" / "sql_times.js"


def test_js_sql_time_functions():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    test_file = Path(__file__).parent / "js" / "sql_times.test.js"
    r = subprocess.run(["node", "--test", str(test_file)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


SCAN_CASES = [
    "SELECT * FROM flows WHERE etime >= TIMESTAMP '2026-01-01 00:00' AND etime < timestamp'2026-01-02';",
    "-- TIMESTAMP '2026-01-01'\nSELECT 1",
    "/* TIMESTAMP '2026-01-01' */ SELECT 1 /* unclosed",
    "SELECT 'it''s', \"a \"\"b\"\"\", `c``d` FROM t",
    "SELECT 'unclosed",
    "SELECT \"unclosed",
    "SELECT [my col], [unclosed",
    "SELECT '-- not a comment', '/* nor this */' FROM t",
    "SELECT t.timestamp 'x', _a1, a_b2, 3e5, 0x1F FROM t",
    "SELECT naïve, 日本, Ünïcödé, x² FROM t",
    "SELECT a FROM\tt\r\nWHERE b",
    "SELECT a;b; ;",
    "SELECT a<=b, a<>b, a!=b, a==b",
    "",
    "--",
    "'",
]


def test_the_time_pickers_tokens_agree_with_the_query_runners_scan():
    """The page finds TIMESTAMP literals with its own tokenizer (static/sql_times.js); it must see the same words and
    quoted strings as the query runner (`queries._scan`), or the picker offers literals the runner would not read."""
    if not shutil.which("node"):
        pytest.skip("node not installed")
    script = (f"const T = require({json.dumps(str(SQL_TIMES))});"
              "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "console.log(JSON.stringify(cases.map(sql => T.tokens(sql))));")
    r = subprocess.run(["node", "-e", script], input=json.dumps(SCAN_CASES), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    for sql, tokens in zip(SCAN_CASES, json.loads(r.stdout), strict=True):
        scan = queries._scan(sql)
        assert [t["text"].lower() for t in tokens if t["kind"] == "word"] == scan.words, sql
        assert [(t["start"], t["end"]) for t in tokens if t["kind"] == "string"] == \
            [(s.start, s.end) for s in scan.strings], sql
