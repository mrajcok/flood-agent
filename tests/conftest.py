"""Shared fixtures: tiny seeded Telemetry Database, results DB, scripted fake LLM."""

import asyncio
import copy
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

import anyio
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp.shared.memory import create_client_server_memory_streams
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from flood_agent.agent import Agent, AgentConfig, UserSpace, build_parts
from flood_agent.catalog import Catalog, CellRun, Table
from flood_agent.cell import AiDraft, AiRunSettings, MarkdownDraft, SqlDraft, SqlRunSettings
from flood_agent.cell_kinds import AI, MARKDOWN
from flood_agent.cell_kinds import SQL as SQL_KIND
from flood_agent.config import Settings
from flood_agent.events import TextDelta
from flood_agent.generator import generate
from flood_agent.llm import TextChunk, ToolCallChunk, UsageChunk
from flood_agent.mcp_server import ServerSettings, create_server
from flood_agent.model_choices import ModelChoices
from flood_agent.notebook import Notebooks, Position
from flood_agent.notebook_store import DEFAULT_MAX_ROWS, NotebookStore
from flood_agent.queries import QueryRunner
from flood_agent.semantic_layer import SemanticLayer
from flood_agent.sign_in import SignInConfig
from flood_agent.table_replacement import TableReplacement
from flood_agent.table_sources import Recorded
from flood_agent.tool_outcome import Outcome, ResultTableMade
from flood_agent.users import UserDatabases, parse_users, user_databases
from flood_agent.web import create_app

# SQLite fsyncs on every commit, and on a disk filesystem (WSL's ext4 especially) that was over
# half the suite's time. Put pytest's temp root on tmpfs where there is one. Set at import, before
# any tmp_path is made, so xdist workers (which inherit the environment) use it too.
if os.access("/dev/shm", os.W_OK):
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/dev/shm")

SCHEMA = """
CREATE TABLE flows (
  sip TEXT, dip TEXT, sport INTEGER, dport INTEGER, proto INTEGER,
  tcp_flags INTEGER, circuit TEXT, stime INTEGER, etime INTEGER,
  bytes INTEGER, pkts INTEGER
);
CREATE INDEX flows_etime ON flows(etime);
"""

# Deliberately distinctive values so the leak invariant test cannot be fooled
# by coincidental substrings.
FLOWS = [
    ("172.30.41.7", "198.18.77.200", 48213, 8443, 6, 2, "QX7ZK2M9PA41", 1_700_000_000_111, 1_700_000_000_999, 987_654, 321),
    ("172.30.41.8", "198.18.77.200", 51877, 8443, 6, 18, "QX7ZK2M9PA41", 1_700_000_001_111, 1_700_000_001_999, 123_457, 111),
    ("172.30.99.3", "198.18.12.34", 40001, 9053, 17, 0, "RT5NB8W3LC02", 1_700_000_002_111, 1_700_000_002_999, 555_321, 77),
]

TEST_SEMANTIC_LAYER = """\
dialect: sqlite
time_key: etime
tables:
  flows:
    description: Flow Records.
    columns:
      sip: {type: TEXT, description: Source IPv4, example: "192.0.2.1"}
      dport: {type: INTEGER, description: Destination port, example: 80}
      etime: {type: INTEGER, description: End time epoch ms UTC, example: 1500000000000}
      bytes: {type: INTEGER, unit: bytes, description: Total bytes, example: 1000}
"""


DIAMETER_SEED, DIAMETER_SCALE = 7, 0.05  # enough records for every kind of Diameter transaction, timeouts included
HOME_PLMN = "00101"
HOME_REALM = "epc.mnc001.mcc001.3gppnetwork.org"


def sql_rows(db: Path, sql: str, *args, row_factory=None) -> list:
    con = sqlite3.connect(db)
    con.row_factory = row_factory
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def table_rows(db: Path, table: str) -> list[tuple]:
    return sql_rows(db, f"SELECT * FROM {table} ORDER BY rowid")


def diameter_records(db: Path, where: str = "1", *args, order: str = "rowid") -> list[dict]:
    sql = f"SELECT * FROM diameter WHERE {where} ORDER BY {order}"
    return [dict(r) for r in sql_rows(db, sql, *args, row_factory=sqlite3.Row)]


def attack_entries(db: Path) -> list[dict]:
    """The generator's attacks.json beside `db`."""
    return json.loads(Path(f"{db}.attacks.json").read_text())


@pytest.fixture(scope="session")
def diameter_db(tmp_path_factory) -> Path:
    """The generated Telemetry Database the Diameter tests read; they must not change it."""
    path = tmp_path_factory.mktemp("diameter") / "telemetry.db"
    generate(path, seed=DIAMETER_SEED, scale=DIAMETER_SCALE)
    return path


def pytest_addoption(parser):
    parser.addoption("--network", action="store_true", help="also run tests marked `network` (need internet access)")
    parser.addoption("--browser", action="store_true", help="also run tests marked `browser` (headless system Chrome)")


def pytest_collection_modifyitems(config, items):
    """Tests using `live_page` get the `browser` marker. `browser` and `network` tests are opt-in
    (--browser, --network) whatever -m expression is given, so the default run stays fast and offline."""
    for item in items:
        if "live_page" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.browser)
    if not config.getoption("--browser"):
        skip_browser = pytest.mark.skip(reason="drives headless Chrome; run with --browser")
        for item in items:
            if "browser" in item.keywords:
                item.add_marker(skip_browser)
    if config.getoption("--network"):
        return
    skip = pytest.mark.skip(reason="needs internet access; run with --network")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def telemetry_db_template(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("template") / "telemetry.db"
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO flows VALUES (?,?,?,?,?,?,?,?,?,?,?)", FLOWS)
    con.commit()
    con.close()
    return path


@pytest.fixture(scope="session")
def generated_db(tmp_path_factory) -> Path:
    """A small generated Telemetry Database: every table, with the injected attacks."""
    path = tmp_path_factory.mktemp("generated") / "telemetry.db"
    generate(path, seed=1, scale=0.01)
    return path


@pytest.fixture
def telemetry_db(request, tmp_path: Path, telemetry_db_template: Path) -> Path:
    """A per-test copy of the session's test Telemetry Database. A test marked `generated_data`
    gets the generated one instead, since only it has DNS and Diameter rows."""
    generated = request.node.get_closest_marker("generated_data") is not None
    source = request.getfixturevalue("generated_db") if generated else telemetry_db_template
    return Path(shutil.copy(source, tmp_path / "telemetry.db"))


def empty_copy(source: Path, to: Path) -> Path:
    """A Telemetry Database with `source`'s tables and indexes and no rows: a query compiles on it as it would on
    `source`, and no join, however it is written, can build anything large."""
    with closing(sqlite3.connect(source)) as made:
        statements = [sql for sql, in made.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")]
    with closing(sqlite3.connect(to)) as con, con:
        for sql in statements:
            con.execute(sql)
    return to


def failed_tool_calls(trace: dict) -> list[dict]:
    """The Trace's tool calls that failed. A table add_to_scope added is answered with its part of the Semantic Layer, not JSON."""
    return [e for e in trace["entries"]
            if e["kind"] == "tool_call" and not e["query_metadata"].startswith("[Semantic Layer:")
            and not json.loads(e["query_metadata"]).get("success")]


def needs_generated_data(canned_id: str) -> bool:
    """Whether a Canned Prompt queries DNS or Diameter rows, which only the generated database has."""
    return canned_id.startswith(("dns-", "diameter-"))


def canned_params(canned_prompts):
    """Parametrize arguments for Canned Prompts: the DNS and Diameter ones are marked `generated_data`."""
    return [
        pytest.param(c, id=c.id, marks=[pytest.mark.generated_data] if needs_generated_data(c.id) else [])
        for c in canned_prompts
    ]


def all_telemetry_values(path: Path) -> set[str]:
    con = sqlite3.connect(path)
    vals = {str(v) for row in con.execute("SELECT * FROM flows") for v in row}
    con.close()
    return vals


# Result Table names and Fake Mode tool call ids are random, so they can contain a telemetry value by chance: blank them
# out of the text checked against leakable_values.
RANDOM_NAMES = r"rt_\w+|fake-[0-9a-f]{32}"


def leakable_values(path: Path, canned) -> set[str]:
    """Telemetry values that must never reach the LLM. Values the Canned Prompt's own script names
    (e.g. the victim IP), and the examples in the shipped Semantic Layer, which add_to_scope sends, are not
    leaks. The generated data the DNS prompts run on also has many short
    plain numbers that the SQL text contains by coincidence (1000, 3600, 15000), so for them a
    number is only checked from 6 digits up; large counts, byte totals and IPs as integers still are."""
    known = repr(canned) + SHIPPED_SEMANTIC_LAYER.read_text()
    min_digits = 6 if needs_generated_data(canned.id) else 4
    return {
        v for v in all_telemetry_values(path)
        if len(v) >= (min_digits if v.isdigit() else 4) and v not in known
    }


class ScriptedLLM:
    """Fake OpenRouter client. Each script step is a list of chunks, or a
    callable(messages) -> list of chunks. Records every message list it receives.

    A tool result that reports a failure (`"success": false`) fails the test, since the script carries on regardless and
    the test may pass without checking what it meant to; a test that expects failures is marked `tool_errors`."""

    made: list["ScriptedLLM"] = []  # this test's, checked by tool_errors_declared

    def __init__(self, *steps):
        self.steps = list(steps)
        self.failed_tool_results: list[str] = []
        ScriptedLLM.made.append(self)
        self.calls: list[list[dict]] = []
        self.tools_seen_names: list[str] = []
        self.cached_tokens = 0
        self.cache_write_tokens = 0

    async def stream_chat(self, messages, tools, reasoning: dict | None = None, session_id: str | None = None):
        self.calls.append(copy.deepcopy(messages))
        self._note_failed_tool_results(messages)
        self.tools_seen_names = [t["function"]["name"] for t in tools]
        step = self.steps.pop(0)
        chunks = step(messages) if callable(step) else step
        for c in chunks:
            yield c
        yield UsageChunk(prompt_tokens=100, completion_tokens=20, cost=0.0012, cached_tokens=self.cached_tokens,
                        cache_write_tokens=self.cache_write_tokens)

    def all_sent_text(self) -> str:
        return json.dumps(self.calls)

    def _note_failed_tool_results(self, messages):
        """The failures among the tool results since the last assistant message, the ones this call answers."""
        for message in reversed(messages):
            if message.get("role") != "tool":
                break
            try:
                result = json.loads(message["content"])
            except (TypeError, ValueError):
                continue
            if isinstance(result, dict) and result.get("success") is False:
                self.failed_tool_results.append(str(result.get("error")))


@pytest.fixture(autouse=True)
def tool_errors_declared(request):
    """Fails a test not marked `tool_errors` whose ScriptedLLM got a failed tool result."""
    ScriptedLLM.made.clear()
    yield
    failures = [error for llm in ScriptedLLM.made for error in llm.failed_tool_results]
    ScriptedLLM.made.clear()
    if not request.node.get_closest_marker("tool_errors"):
        assert not failures, f"a tool failed in a test not marked tool_errors: {failures}"


class GatedLLM(ScriptedLLM):
    """Waits for `gate` before its second call, so a test can look at the page mid-run."""

    def __init__(self, *steps):
        super().__init__(*steps)
        self.gate = threading.Event()

    async def stream_chat(self, messages, tools, reasoning=None, session_id=None):
        if self.calls:
            while not self.gate.is_set():
                await asyncio.sleep(0.01)
        async for chunk in super().stream_chat(messages, tools, reasoning, session_id):
            yield chunk


DAY = 24 * 3_600_000  # ms

TEST_USER, TEST_PASSWORD = "tester", "test password"
# TEST_PASSWORD's hash, with scrypt parameters far too cheap for real use so that signing in costs a test nothing.
TEST_PASSWORD_HASH = "scrypt$16$8$1$Y2Fub3B5LXRlc3Qtc2FsdA==$mfyEa7C+f7AQqmCrGJ0g7p6FXXLqzAMcV1oGBX5VuRg="
TEST_USERS = f"{TEST_USER}:{TEST_PASSWORD_HASH}"


class Clock:
    """An injectable store clock (epoch ms) that tests move forward by setting `ms`."""

    def __init__(self, ms=1_000_000):
        self.ms = ms

    def __call__(self):
        return self.ms


def tool_call(name: str, call_id: str = "c1", **args) -> ToolCallChunk:
    return ToolCallChunk(id=call_id, name=name, arguments=json.dumps(args))


def last_tool_result(messages) -> dict:
    return json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])


@pytest.fixture
def app_log(caplog):
    """`caplog`, also hearing the app's log, which uvicorn's configuration stops reaching the root."""
    log = logging.getLogger("uvicorn.error")
    log.addHandler(caplog.handler)
    yield caplog
    log.removeHandler(caplog.handler)


SHIPPED_SEMANTIC_LAYER = Path(__file__).parent.parent / "semantic_layer.yaml"


@pytest.fixture
def semantic_layer_path(tmp_path: Path) -> Path:
    p = tmp_path / "semantic_layer.yaml"
    p.write_text(TEST_SEMANTIC_LAYER)
    return p


@asynccontextmanager
async def in_process_transport(settings: ServerSettings, clock=None):
    """Client (read, write) streams to the MCP server running in this process: the same tools
    and settings as the stdio subprocess, without its 0.4 s interpreter start."""
    server = create_server(settings, clock)._mcp_server  # as the SDK's own in-memory helper does
    async with create_client_server_memory_streams() as (client_streams, (server_read, server_write)):
        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: server.run(server_read, server_write, server.create_initialization_options()))
            try:
                yield client_streams
            finally:
                tg.cancel_scope.cancel()


SPAWN_EVENTS = {"subprocess.Popen", "os.posix_spawn", "os.fork", "os.exec"}
_spawns = [0]  # processes started in this worker so far


def _count_spawns(event: str, args) -> None:
    if event in SPAWN_EVENTS:
        _spawns[0] += 1


sys.addaudithook(_count_spawns)


@pytest.fixture(autouse=True)
def in_process_mcp_server(request, monkeypatch):
    """Agents run their MCP server in this process. Tests marked `subprocess` keep the real stdio
    subprocess (process lifecycle, launch env); any other test that leaves one running fails."""
    if request.node.get_closest_marker("subprocess") is not None:
        yield
        return
    monkeypatch.setattr(Agent, "transport", lambda self: lambda: in_process_transport(self.server_settings(), self.config.clock))
    spawns = _spawns[0]
    yield
    # Scanning /proc costs a few ms, so only after a test that started a process.
    assert _spawns[0] == spawns or mcp_children() == [], "an unmarked test started an MCP server process; mark it `subprocess`"


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    """Settings must not pick up a developer's .env file or exported variables."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@functools.cache
def default_settings() -> Settings:
    """Built once per worker: constructing Settings costs about 3 ms."""
    return Settings.from_defaults()


@functools.cache
def default_agent_config() -> AgentConfig:
    """Callers get copies (`replace`)."""
    return default_settings().agent_config()


@functools.cache
def model_choices_for_test(api_key: bool = True) -> ModelChoices:
    """The defaults.toml model choices, as if an API key were set (or not, with `api_key=False`)."""
    return default_settings().model_choices(has_api_key=api_key)


def databases_for_test(tmp_path, user: str = TEST_USER) -> UserDatabases:
    """Where `config_for_test` keeps a User's databases, with their directory made, for tests that open them directly."""
    databases = user_databases(tmp_path / "users", user)
    databases.app_db.parent.mkdir(parents=True, exist_ok=True)
    return databases


def config_for_test(tmp_path, telemetry_db, semantic_layer, api_key: bool = True, **overrides) -> AgentConfig:
    """The defaults.toml settings, pointed at this test's files, for the test User alone (unless `users` says
    otherwise), with an API key set unless `api_key=False`."""
    settings: dict = {
        "choices": model_choices_for_test(api_key), "telemetry_db": telemetry_db, "users_dir": tmp_path / "users",
        "users": (TEST_USER,), "semantic_layer": semantic_layer, **overrides,
    }
    return replace(default_agent_config(), **settings)


class AgentForTest(Agent):
    """The Agent with the test User's parts at hand, which tests of one User's behaviour use directly."""

    @property
    def user(self) -> UserSpace:
        return self.for_user(TEST_USER)

    @property
    def notebooks(self) -> Notebooks:
        return self.user.notebooks

    @property
    def tables(self) -> Catalog:
        return self.user.tables

    @property
    def databases(self) -> UserDatabases:
        return self.user.databases

    # Tests swap these two for ones that fail or wait, so setting them sets the User's own.
    @property
    def queries(self) -> QueryRunner:
        return self.user.queries

    @queries.setter
    def queries(self, runner: QueryRunner) -> None:
        self.user.queries = runner

    @property
    def replacement(self) -> TableReplacement:
        return self.user.replacement

    @replacement.setter
    def replacement(self, replacement: TableReplacement) -> None:
        self.user.replacement = replacement

    def fetch_rows(self, *args, **kwargs) -> dict:
        return self.user.fetch_rows(*args, **kwargs)

    def fetch_chart_rows(self, result_table: str) -> list[dict]:
        return self.user.fetch_chart_rows(result_table)

    def refresh_table(self, name: str) -> Table:
        return self.user.refresh_table(name)

    def refresh_count(self, display_id: int) -> dict:
        return self.user.refresh_count(display_id)


def table_made(outcome: Outcome) -> ResultTableMade:
    """The Result Table a query runner's `run` made; the test fails if it failed or was stopped."""
    assert isinstance(outcome, ResultTableMade), outcome
    return outcome


@pytest.fixture
def query_runner(tmp_path, telemetry_db):
    """`query_runner(readable=set(), timeout_s=None, recorded=...)` -> a QueryRunner over the test Telemetry Database and the
    test User's results database (`databases_for_test`). `readable` is the set of tables a query may read,
    which the test may change afterwards, or a function returning it (e.g. a Catalog's `readable`). `recorded` is the
    record of each of those tables' sources (a Catalog's `recorded_sources`); by default none is known. No registry
    holds any name."""
    results_db = databases_for_test(tmp_path).results_db

    def _build(readable: set[str] | Callable[[], set[str]] | None = None, timeout_s: float | None = None,
               recorded: Recorded = lambda name: None) -> QueryRunner:
        tables = set() if readable is None else readable
        return QueryRunner(telemetry_db, results_db,
                           default_agent_config().query_timeout_s if timeout_s is None else timeout_s,
                           tables if callable(tables) else lambda: tables, recorded, lambda name: False)

    return _build


@pytest.fixture
def build_agent(tmp_path, telemetry_db, semantic_layer_path):
    """Factory for an Agent that is NOT started (web tests: the app lifespan starts it). `api_key=False`: as if no
    API key were set, so only No model can be used."""

    def _build(llm, api_key: bool = True, **overrides) -> AgentForTest:
        return AgentForTest(config_for_test(tmp_path, telemetry_db, semantic_layer_path, api_key, **overrides),
                            lambda model: llm)

    return _build


@pytest.fixture
async def make_agent(build_agent):
    """Async factory: `agent = await make_agent(llm)`. Each Agent is started, and closed at teardown."""
    agents: list[Agent] = []

    async def _make(llm, **overrides) -> Agent:
        agent = build_agent(llm, **overrides)
        await agent.start()
        agents.append(agent)
        return agent

    yield _make
    for agent in agents:
        await agent.aclose()


@pytest.fixture
def notebook_store(tmp_path) -> NotebookStore:
    """Notebook storage on the test User's app database, which this test's Agents use (`build_agent`, `make_agent`), for storage-level
    setup and checks the Notebook module does not offer: starting or finishing a Run by hand, adding messages or an
    older Cell, a Run's Displays and settings. Its clock is the wall clock, like the Agents'."""
    return NotebookStore(databases_for_test(tmp_path).app_db)


@dataclass
class NotebookParts:
    """The Notebook module on real Notebook storage and a real Table Catalog, with what a test sets up through."""

    notebooks: Notebooks
    store: NotebookStore
    tables: Catalog
    results_db: Path
    clock: "Clock"


@pytest.fixture
def notebook_parts(tmp_path, telemetry_db, semantic_layer_path):
    """`notebook_parts(api_key=True)` -> NotebookParts on a temporary database: no HTTP client, no MCP server (an AI
    Cell cannot be Run). `api_key=False`: as if no API key were set, so only No model can be used."""
    def _build(api_key: bool = True) -> NotebookParts:
        clock = Clock()
        cfg = config_for_test(tmp_path, telemetry_db, semantic_layer_path, api_key, clock=clock)

        async def no_connection():
            raise RuntimeError("no MCP server here")

        parts = build_parts(cfg, TEST_USER, SemanticLayer(cfg.semantic_layer), lambda model: ScriptedLLM(),
                            no_connection, lambda: False)
        results_db = databases_for_test(tmp_path).results_db
        return NotebookParts(parts.notebooks, parts.store, parts.tables, results_db, clock)

    return _build


def add_ai_cell(agent: Agent, notebook_id: str, prompt: str = "", model: str | None = None,
                effort: str | None = None, max_rows: int = DEFAULT_MAX_ROWS, after: str | None = None,
                position: Position | None = None, scope: tuple[str, ...] = ()) -> str:
    """Add an AI Cell (after `after`, else at `position`, else at the end) whose Draft holds this prompt and these
    settings (the default model when `model` is None), with the tables `scope` ticked."""
    settings = AiRunSettings(model or agent.config.choices.default_model, effort, max_rows, scope)
    return agent.notebooks.add_cell(notebook_id, AI, position or ("after" if after else "end"), after,
                                    draft=AiDraft(prompt, settings))


def add_sql_cell(agent: Agent, notebook_id: str, sql: str = "", max_rows: int = DEFAULT_MAX_ROWS,
                 after: str | None = None, command: str = "", table: str = "",
                 position: Position | None = None) -> str:
    """Add a SQL Cell (after `after`, else at `position`, else at the end) whose Draft holds this SQL, row cap and
    command (with its table)."""
    return agent.notebooks.add_cell(notebook_id, SQL_KIND, position or ("after" if after else "end"), after,
                                    draft=SqlDraft(sql, SqlRunSettings(max_rows, command), table))


def add_markdown_cell(agent: Agent, notebook_id: str, text: str = "", send_to_ai: bool = False,
                      after: str | None = None, position: Position | None = None) -> str:
    """Add a Markdown Cell (after `after`, else at `position`, else at the end) with this text and Send to AI."""
    return agent.notebooks.add_cell(notebook_id, MARKDOWN, position or ("after" if after else "end"), after,
                                    draft=MarkdownDraft(text, send_to_ai, ()))


ORIGIN = "http://testserver"  # where a TestClient says the app is


def sign_in_for_test(cookie_secure: bool = False, idle_timeout_ms: int = 10_000 * DAY,
                     users: tuple[str, ...] = (TEST_USER,)) -> SignInConfig:
    """The test User alone (or `users`, each with the test password). The cookie is not Secure by default: tests are plain http. Sessions far outlast the days a
    test moves the Agent's clock on to expire tables."""
    configured = parse_users(",".join(f"{name}:{TEST_PASSWORD_HASH}" for name in users))
    return SignInConfig(configured, idle_timeout_ms=idle_timeout_ms, cookie_secure=cookie_secure)


def new_client(app) -> TestClient:
    """A browser on the app, not signed in, whose requests come from the app's own origin."""
    return TestClient(app, headers={"origin": ORIGIN})


def sign_in(client, name: str = TEST_USER, password: str = TEST_PASSWORD, **data):
    """Post the sign-in form (the test User's, by default); the response is returned unfollowed."""
    return client.post("/sign-in", data={"name": name, "password": password, **data}, follow_redirects=False)


@pytest.fixture
def web_client():
    """`web_client(agent)` -> a TestClient signed in as the test User (unless `signed_in=False`), used as a context
    manager, so the app lifespan runs (starting the Agent's MCP server) and is left again at teardown."""
    with ExitStack() as stack:
        def _client(agent: Agent, signed_in: bool = True, sign_in_config: SignInConfig | None = None, **app_kwargs):
            app = create_app(agent, sign_in_config or sign_in_for_test(), **app_kwargs)
            client = stack.enter_context(new_client(app))
            if signed_in:
                assert sign_in(client).status_code == 303
            return client

        yield _client


@pytest.fixture
def live_server(build_agent):
    """`live_server(agent=None, **app_kwargs)` -> base URL of the real app served by uvicorn on a free
    port, for browser tests, with the test User configured. Defaults to an Agent with a ScriptedLLM that has no
    steps."""
    servers: list[tuple[uvicorn.Server, threading.Thread]] = []

    def _start(agent: Agent | None = None, **app_kwargs) -> str:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        app = create_app(agent or build_agent(ScriptedLLM()), sign_in_for_test(), **app_kwargs)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("live_server did not start")
            time.sleep(0.02)
        servers.append((server, thread))
        return f"http://127.0.0.1:{port}"

    yield _start
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=10)


CDN_HOSTS = ("https://unpkg.com/**", "https://cdn.jsdelivr.net/**")


@pytest.fixture(scope="module")
def chrome():
    """Headless system Chrome, shared by one test module's browser tests. Module scope, not session:
    sync Playwright keeps an event loop running in the worker while it is alive, which breaks async
    tests; pytest tears this down before the worker runs a test from another module. So keep async
    tests out of browser test modules."""
    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(channel="chrome")
    yield browser
    browser.close()
    playwright.stop()


@pytest.fixture
def live_page(chrome, live_server, request):
    """`live_page(path="/", agent=None, timezone=None, signed_in=True, **create_app_kwargs)` -> a fresh page (its own
    browser context) in headless system Chrome, opened on the live app and signed in as the test User (with
    `signed_in=False` it is not, so it lands on the sign-in page); `timezone` (e.g. "America/New_York") sets the
    browser's. CDN scripts (htmx, Alpine, Vega) are served from pytest's cache after the first
    download, so browser tests run offline once warmed; with a cold cache and no internet they skip."""
    cache_dir = request.config.cache.mkdir("cdn")
    contexts = []

    def serve_cached(route):
        path = cache_dir / hashlib.sha256(route.request.url.encode()).hexdigest()
        if not path.exists():
            try:
                response = route.fetch()
            except Exception:
                route.abort()
                return
            if not response.ok:
                route.fulfill(response=response)
                return
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_bytes(response.body())
            os.replace(tmp, path)
        route.fulfill(path=path, content_type="application/javascript")

    def _open(path: str = "/", agent: Agent | None = None, timezone: str | None = None, signed_in: bool = True,
              **app_kwargs):
        context = chrome.new_context(timezone_id=timezone)
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(5000)  # the app is local: fail fast instead of Playwright's 30s
        for pattern in CDN_HOSTS:
            page.route(pattern, serve_cached)
        base = live_server(agent, **app_kwargs)
        if signed_in:  # the context shares cookies with its pages; the redirect is not followed ("/" makes a Notebook)
            response = context.request.post(f"{base}/sign-in", headers={"origin": base}, max_redirects=0,
                                            form={"name": TEST_USER, "password": TEST_PASSWORD})
            assert response.status == 303
        page.goto(base + path)
        # The sign-in page loads neither script.
        if signed_in and not page.evaluate("() => !!(window.Alpine && window.htmx)"):
            pytest.skip("CDN scripts unavailable (no internet and nothing cached yet)")
        return page

    yield _open
    for context in contexts:
        context.close()


def mcp_children() -> list[int]:
    me, found = os.getpid(), []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            if ppid != me:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"flood_agent.mcp_server" in f.read():
                    found.append(int(pid))
        except (OSError, IndexError, ValueError):
            continue  # process vanished
    return found


async def collect(
    agent: Agent, message: str, notebook: str | None = None, max_result_rows: int = 1_000_000,
    model: str | None = None, effort: str | None = None, scope: tuple[str, ...] = (),
):
    """Run `message` as a new AI Cell at the end of `notebook` (a new notebook if None), with the tables `scope` ticked,
    and return its events. The cell is the notebook's last afterwards."""
    notebook = notebook or agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, notebook, prompt=message, model=model, effort=effort, max_rows=max_result_rows,
                       scope=scope)
    return [e async for e in agent.notebooks.run_cell(notebook, cell)]


SQL = "SELECT dport, SUM(bytes) AS total_bytes FROM flows GROUP BY dport ORDER BY total_bytes DESC"


def table_script(reply="Here you go."):
    """An AI Cell's script: run the ports query, show its Result Table, say `reply`."""
    return [
        [tool_call("run_query", sql=SQL, title="t")],
        lambda msgs: [tool_call("show_table", result_table=last_tool_result(msgs)["result_table"])],
        [TextChunk(reply)],
    ]


def main_pane(page: str) -> str:
    """The page minus the sidebar."""
    return page.split("</aside>")[1]


def post_run(client, **data):
    """POST a run of a new notebook's first AI Cell (prompt "hello", max_rows 1000 unless `data` says otherwise),
    as the page does, without streaming it; returns the response (422 for a refused run)."""
    nb = client.post("/notebooks", follow_redirects=False).headers["location"].removeprefix("/n/")
    cell = re.search(r'data-cell-id="(\w+)"', client.get(f"/n/{nb}").text).group(1)
    return client.post(f"/n/{nb}/cells/{cell}/run", data={"prompt": "hello", "max_rows": "1000", **data})


def ask(client, message: str, notebook: str | None = None, **data) -> tuple[str, str, str]:
    """Run `message` through the web client as an AI Cell: a new notebook's first cell, or a new cell at the end
    of `notebook`; the form fields in `data` override the defaults (max_rows 1000). Returns (notebook id,
    cell id, the cell's SSE stream)."""
    if notebook is None:
        notebook = client.post("/notebooks", follow_redirects=False).headers["location"].removeprefix("/n/")
        cell = re.search(r'data-cell-id="(\w+)"', client.get(f"/n/{notebook}").text).group(1)
    else:
        cell = re.search(r'data-cell-id="(\w+)"', client.post(f"/n/{notebook}/cells", data={"kind": "ai"}).text).group(1)
    ran = client.post(f"/n/{notebook}/cells/{cell}/run", data={"prompt": message, "max_rows": "1000", **data})
    assert ran.status_code == 200, ran.text
    return notebook, cell, client.get(f"/n/{notebook}/cells/{cell}/stream").text


def register_table(catalog, name: str, cell_id: str = "cell-1", run: int = 1, *args, **kwargs) -> None:
    """Register a Result Table in a Catalog as made by Run `run` of cell `cell_id`."""
    catalog.register_for(CellRun(cell_id, f"run-{run}"), name, *args, **kwargs)


def run_of(agent: Agent, notebook: str, index: int = -1) -> Any:
    """The latest Run of the notebook's `index`th cell (default: the last), with its `messages`, `trace`, `status`;
    None if it has not run."""
    return agent.notebooks.notebook_page(notebook).cells[index].run


def cell_ids(agent: Agent, notebook: str) -> list[str]:
    """The ids of the notebook's cells, in order."""
    return [c.cell.id for c in agent.notebooks.notebook_page(notebook).cells]


def latest_run(agent: Agent, notebook: str, cell: str) -> Any:
    """The record of the cell's latest Run (number, status, settings, fingerprint, result...), or None."""
    return agent.notebooks.page_cell(notebook, cell).run


def draft_of(agent: Agent, notebook: str, cell: str) -> dict:
    """The cell's Draft, as stored."""
    return agent.notebooks.cell(notebook, cell).draft.stored()


def displays_of(agent: Agent, notebook: str, cell: str) -> list[dict]:
    """The Displays of the cell's latest Run, in order: {display_id, kind, result_table, **definition}."""
    return [i for i in agent.notebooks.run_transcript(notebook, cell) if i["type"] == "display"]


def tables_in(agent: Agent, notebook: str) -> list:
    """The live Result and Saved Tables any cell of the notebook made, oldest first."""
    tables = [t for c in cell_ids(agent, notebook) for t in agent.tables.tables_of_cell(c)]
    return sorted(tables, key=lambda t: (t.created_at_ms, t.name))


def text_of(events) -> str:
    """All streamed assistant text in a turn's events, joined."""
    return "".join(e.text for e in events if isinstance(e, TextDelta))


__all__ = ["TextChunk"]


def add_below(page, kind: str, cell=None):
    """Add a cell of `kind` ("ai", "sql" or "markdown") with the insert strip under `cell` (the last cell by default):
    move the pointer into the gap below it, where the strip's buttons appear, and press one. Retried, because a
    cell that has just finished running or rendering is swapped out under the pointer."""
    try:
        page.wait_for_load_state("networkidle", timeout=3000)  # a cell finishing a run or a render is not swapped out mid-click
    except PlaywrightError:
        pass
    for attempt in range(4):  # only the pointer placement is retried; the click that posts is made once
        try:
            target = cell or page.locator(".cellblock").last
            target.scroll_into_view_if_needed()
            target.locator(".cell-insert").evaluate("e => e.scrollIntoView({ block: 'nearest' })")  # the strip is below the cell
            box = target.locator(".cell").bounding_box()
            assert box
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] + 4)
            break
        except (PlaywrightError, AssertionError):
            if attempt == 3:
                raise
            page.wait_for_timeout(250)
    target.locator(f'[data-insert="{kind}"]').click()
