"""The SQL Cell time picker's text functions (tests/js)."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_js_sql_time_functions():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    test_file = Path(__file__).parent / "js" / "sql_times.test.js"
    r = subprocess.run(["node", "--test", str(test_file)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
