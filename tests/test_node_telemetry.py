"""Node telemetry: the spans a run writes into continuo's folder, and what cannot change them.

Every test runs a whole node through ``run_node`` and reads the file back as
JSON, the way continuo's reader does. The queries of each real engine are
checked by the entry-point tests in ``adapters/<engine>/tests``.
"""
import json
import logging
import os
import random
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pyarrow as pa
import pytest
from continuo_engine_contract.queries import timed_query

from continuo_python_runtime.csv_source import CsvSourceReader
from continuo_python_runtime.harness import run_node
from continuo_python_runtime.query_spans import QuerySpans
from tests.conftest import NODE_T, FakeWarehouseAdapter
from tests.odcs_builder import write_contract

ROOT = Path(__file__).resolve().parents[1]
READ = "select id from analytics.a"
SPAN_CLIENT = 3
SPAN_INTERNAL = 1
STATUS_ERROR = 2


def _env(repo, folder=None):
    env = {
        "NODE_ID": "python-node.svc.analytics.t",
        "TABLE_NAME": "t",
        "TARGET_SCHEMA": "analytics",
        "CONTRACT_DIR": str(repo / "contracts"),
        "APP_ROOT": str(repo),
    }
    if folder is not None:
        env["CONTINUO_NODE_TELEMETRY_FOLDER"] = str(folder)
    return env


def _adapter():
    return FakeWarehouseAdapter({READ: pa.table({"id": [1, 2]})})


def _spans(folder):
    """Every span in *folder*, in the order written: one JSON document per line."""
    (file,) = folder.iterdir()
    return [
        span
        for line in file.read_text(encoding="utf-8").splitlines()
        for resource in json.loads(line)["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    ]


def _attributes(span):
    """The span's attributes as plain values. OTLP JSON writes a 64-bit integer as a string."""
    plain = {}
    for attribute in span.get("attributes", []):
        ((kind, value),) = attribute["value"].items()
        plain[attribute["key"]] = int(value) if kind == "intValue" else value
    return plain


def _summary(folder):
    return [(span["name"], _attributes(span)) for span in _spans(folder)]


CODE_START = [("node code starts", {})]
READ_OF_2_ROWS = [
    ("query sent", {"continuo.query.kind": "SELECT"}),
    ("SELECT", {"db.system.name": "fake", "db.operation.name": "SELECT", "db.response.returned_rows": 2}),
]
WRITE_OF_2_ROWS = [
    ("query sent", {"continuo.query.kind": "CREATE", "db.collection.name": "analytics.t"}),
    ("CREATE analytics.t", {
        "db.system.name": "fake", "db.operation.name": "CREATE", "db.collection.name": "analytics.t",
    }),
    ("query sent", {"continuo.query.kind": "INSERT", "db.collection.name": "analytics.t"}),
    ("INSERT analytics.t", {
        "db.system.name": "fake", "db.operation.name": "INSERT", "db.collection.name": "analytics.t",
        "db.response.returned_rows": 2,
    }),
]
EXPECTED = CODE_START + READ_OF_2_ROWS + WRITE_OF_2_ROWS


def _files(root):
    """Every file under *root*, without the bytecode Python caches for an imported script."""
    return {p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts}


@pytest.fixture
def folder(tmp_path):
    """The telemetry folder continuo mounts, empty and outside the node's repository."""
    path = tmp_path / "node-telemetry"
    path.mkdir()
    return path


def test_a_run_writes_each_query_twice_and_marks_where_the_nodes_code_starts(harness_repo, folder):
    before = time.time_ns()
    assert run_node(_env(harness_repo, folder), adapter=_adapter()) == 0
    after = time.time_ns()

    assert _summary(folder) == EXPECTED
    marker, *lines = _spans(folder)
    sent, queries = lines[::2], lines[1::2]
    assert {span["kind"] for span in [marker, *sent]} == {SPAN_INTERNAL}
    assert {query["kind"] for query in queries} == {SPAN_CLIENT}
    assert all(span["startTimeUnixNano"] == span["endTimeUnixNano"] for span in [marker, *sent])
    times = [int(s[key]) for s in _spans(folder) for key in ("startTimeUnixNano", "endTimeUnixNano")]
    assert before <= min(times) and max(times) <= after
    ends = [int(span["endTimeUnixNano"]) for span in _spans(folder)]
    assert ends == sorted(ends)
    # The two lines of a query share the trace id, which no other query has, and its start.
    for key in ("traceId", "startTimeUnixNano"):
        assert [span[key] for span in sent] == [query[key] for query in queries]
    assert len({span["traceId"] for span in [marker, *queries]}) == 1 + len(queries)
    # A query's span is a root: none is the child of a span the node's own code opened.
    assert not any(span.get("parentSpanId") for span in [marker, *queries])
    assert [span["parentSpanId"] for span in sent] == [query["spanId"] for query in queries]


def test_queries_that_wait_at_once_each_end_their_own_span(harness_repo, folder):
    """A script may read from threads of its own, and the first query sent may be the last to end."""
    class Reading(FakeWarehouseAdapter):
        def fetch(self, sql):
            with timed_query("SELECT", system="fake") as outer:
                with timed_query("SHOW", system="fake") as inner:
                    inner.rows = 1
                outer.rows = 2
            return self.tables[sql]

    adapter = Reading({READ: pa.table({"id": [1, 2]})})
    assert run_node(_env(harness_repo, folder), adapter=adapter) == 0
    _, select_sent, show_sent, show, select, *_ = _spans(folder)
    assert [span["name"] for span in (select_sent, show_sent, show, select)] == [
        "query sent", "query sent", "SHOW", "SELECT",
    ]
    assert (_attributes(show)["db.response.returned_rows"], _attributes(select)["db.response.returned_rows"]) == (1, 2)
    assert (show_sent["traceId"], select_sent["traceId"]) == (show["traceId"], select["traceId"])


def test_a_run_stopped_while_a_query_waits_leaves_the_line_of_that_query(harness_repo, folder):
    """Kubernetes stops a pod with SIGTERM, which ends the process at once: it writes nothing more."""
    program = textwrap.dedent("""
        import os, sys, time
        from continuo_engine_contract.queries import timed_query
        from continuo_python_runtime.harness import run_node
        from tests.conftest import FakeWarehouseAdapter

        class Waiting(FakeWarehouseAdapter):
            def fetch(self, sql):
                with timed_query("SELECT", system="fake"):
                    print("waiting", file=sys.stderr, flush=True)
                    time.sleep(60)

        run_node(os.environ, adapter=Waiting())
    """)
    with subprocess.Popen(
        [sys.executable, "-c", program], env=_process_env(_env(harness_repo, folder)), cwd=ROOT,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            assert "waiting\n" in iter(proc.stderr.readline, "")
            proc.terminate()
            assert proc.wait(timeout=30) == -signal.SIGTERM
        finally:
            proc.kill()
    assert _summary(folder) == CODE_START + READ_OF_2_ROWS[:1]
    (file,) = folder.iterdir()
    text = file.read_text().lower()
    assert "analytics.a" not in text and "select id" not in text


@pytest.mark.parametrize("value", [None, ""])
def test_without_the_variable_no_file_is_written(harness_repo, tmp_path, monkeypatch, value):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    env = _env(harness_repo)
    if value is not None:
        env["CONTINUO_NODE_TELEMETRY_FOLDER"] = value
    before = _files(tmp_path)
    assert run_node(env, adapter=_adapter()) == 0
    assert _files(tmp_path) == before


@pytest.mark.parametrize("settings", [
    {"OTEL_SDK_DISABLED": "true"},
    {"OTEL_TRACES_SAMPLER": "always_off"},
    {"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "0"},
    {"OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT": "0"},
    {"OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT": "2"},
    {"OTEL_TRACES_EXPORTER": "none"},
], ids=lambda s: " ".join(f"{k}={v}" for k, v in s.items()))
def test_a_teams_opentelemetry_settings_leave_the_spans_unchanged(
    harness_repo, folder, monkeypatch, settings
):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert run_node(_env(harness_repo, folder), adapter=_adapter()) == 0
    assert _summary(folder) == EXPECTED


def test_the_resource_names_the_runtime_and_not_the_teams_service(harness_repo, folder, monkeypatch):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "the-teams-service")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "team=payments")
    assert run_node(_env(harness_repo, folder), adapter=_adapter()) == 0
    (file,) = folder.iterdir()
    resources = {
        json.dumps(_attributes(resource["resource"]))
        for line in file.read_text().splitlines()
        for resource in json.loads(line)["resourceSpans"]
    }
    assert resources == {json.dumps({"service.name": "continuo-python-runtime"})}


def _process_env(env):
    """The environment of a process that runs a node with *env* and imports this repository."""
    return {"PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT), **env}


def _run_in_a_process(env, after=""):
    """Run the node in a process of its own, and return what it logged.

    OpenTelemetry's globals can be set once per process.
    """
    program = textwrap.dedent(f"""
        import os, sys
        import pyarrow as pa
        from continuo_python_runtime.harness import run_node
        from tests.conftest import FakeWarehouseAdapter
        adapter = FakeWarehouseAdapter({{{READ!r}: pa.table({{"id": [1, 2]}})}})
        assert run_node(os.environ, adapter=adapter) == 0
    """)
    proc = subprocess.run(
        [sys.executable, "-c", program + after],
        env=_process_env(env), cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stderr


def test_the_spans_are_unchanged_when_the_settings_exist_before_the_process_starts(harness_repo, folder):
    """As in a Job: OpenTelemetry reads some of its settings while it is imported."""
    _run_in_a_process({
        "OTEL_SDK_DISABLED": "true", "OTEL_TRACES_SAMPLER": "always_off", "OTEL_TRACES_EXPORTER": "none",
        "OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT": "0", "OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT": "2",
        "OTEL_PROPAGATORS": "none", **_env(harness_repo, folder),
    })
    assert _summary(folder) == EXPECTED


def test_a_setting_opentelemetry_refuses_is_logged_and_the_node_still_runs(harness_repo, folder):
    logged = _run_in_a_process(
        {"OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT": "not a number", **_env(harness_repo, folder)}
    )
    assert "no node telemetry" in logged and "OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT" in logged


def test_a_nodes_own_global_tracer_exports_its_spans_and_neither_side_sees_the_others(
    harness_repo, folder, tmp_path
):
    (harness_repo / "scripts" / "t.py").write_text(textwrap.dedent("""
        import os

        from opentelemetry import trace
        from opentelemetry.exporter.otlp.json.file.trace_exporter import FileSpanExporter
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor

        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(FileSpanExporter(os.environ["TEAM_FILE"])))
        trace.set_tracer_provider(provider)


        def run(ctx):
            with trace.get_tracer("team").start_as_current_span("team work"):
                return ctx.read("ids")
    """))
    team_file = tmp_path / "team" / "spans.jsonl"
    team_file.parent.mkdir()
    _run_in_a_process({
        "TEAM_FILE": str(team_file), "OTEL_SERVICE_NAME": "the-teams-service",
        **_env(harness_repo, folder),
    })
    assert _summary(folder) == EXPECTED
    (team_span,) = _spans(team_file.parent)
    assert team_span["name"] == "team work"
    assert '"the-teams-service"' in team_file.read_text()
    # The read ran inside the team's span, and still starts a trace of its own.
    assert team_span["traceId"] not in {span["traceId"] for span in _spans(folder)}


def test_the_runtimes_spans_are_not_counted_in_a_teams_own_metrics(harness_repo, folder, tmp_path):
    """The SDK counts its spans in the global meter when a team turns its internal metrics on."""
    (harness_repo / "scripts" / "t.py").write_text(textwrap.dedent("""
        import os
        from pathlib import Path

        from opentelemetry import metrics
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader

        reader = InMemoryMetricReader()
        metrics.set_meter_provider(MeterProvider([reader]))
        metrics.get_meter("team").create_counter("team.rows").add(2)


        def run(ctx):
            rows = ctx.read("ids")
            data = reader.get_metrics_data()
            names = [m.name for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics]
            Path(os.environ["TEAM_FILE"]).write_text(" ".join(names))
            return rows
    """))
    team_file = tmp_path / "names"
    _run_in_a_process({
        "TEAM_FILE": str(team_file), "OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED": "true",
        **_env(harness_repo, folder),
    })
    assert _summary(folder) == EXPECTED
    assert team_file.read_text() == "team.rows"


def test_telemetry_does_not_change_the_random_numbers_of_a_node(harness_repo, folder, tmp_path):
    """The SDK's own ids come from the ``random`` module, which a node may seed."""
    (harness_repo / "scripts" / "t.py").write_text(textwrap.dedent("""
        import random

        import pyarrow as pa


        def run(ctx):
            random.seed(7)
            ctx.read("ids")
            return pa.table({"id": [random.randrange(10**6)]})
    """))
    second = tmp_path / "second"
    second.mkdir()
    drawn = []
    state = random.getstate()
    try:
        for env in (_env(harness_repo), _env(harness_repo, folder), _env(harness_repo, second)):
            adapter = _adapter()
            assert run_node(env, adapter=adapter) == 0
            drawn.append(adapter.loaded[2].to_pylist())
    finally:
        random.setstate(state)
    assert drawn[0] == drawn[1] == drawn[2]
    # Nor does the node's seed repeat an id from one run to the next.
    ids = [{span[key] for span in _spans(f) for key in ("traceId", "spanId")} for f in (folder, second)]
    assert ids[0].isdisjoint(ids[1])


def test_a_failed_query_is_marked_failed_and_no_span_holds_sql_or_the_error(harness_repo, folder):
    class Refusing(FakeWarehouseAdapter):
        def fetch(self, sql):
            with timed_query("SELECT", system="fake"):
                raise RuntimeError(f"syntax error in: {sql}")

    assert run_node(_env(harness_repo, folder), adapter=Refusing()) == 1
    marker, sent, query = _spans(folder)
    assert (marker["name"], sent["name"]) == ("node code starts", "query sent")
    assert all(span.get("status", {}).get("code") != STATUS_ERROR for span in (marker, sent))
    assert query["status"] == {"code": STATUS_ERROR}
    assert _attributes(query) == {"db.system.name": "fake", "db.operation.name": "SELECT"}
    (file,) = folder.iterdir()
    text = file.read_text().lower()
    assert "analytics.a" not in text and "syntax error" not in text and not query.get("events")


def test_a_csv_node_is_marked_where_its_csv_read_starts(tmp_path, folder):
    """It runs no code of its own: reading the file is its work before the write."""
    fetched_at = []

    class Reader(CsvSourceReader):
        def fetch_header_line(self, uri):
            raise AssertionError("the run reads the whole file")

        def fetch(self, uri, dest):
            fetched_at.append(time.time_ns())
            dest.write_text("id\n1\n2\n", encoding="utf-8")
            return dest

    repo = tmp_path / "csv"
    write_contract(repo / "contracts", **{
        **{key: value for key, value in NODE_T.items() if key != "script"},
        "kind": "python-csv", "reads": {"csv": "s3://drops/t.csv"},
    })
    env = {**_env(repo, folder), "NODE_ID": "python-csv.svc.analytics.t"}
    assert run_node(env, adapter=_adapter(), reader=Reader()) == 0
    assert _summary(folder) == CODE_START + WRITE_OF_2_ROWS
    marker, create, *_ = _spans(folder)
    assert int(marker["startTimeUnixNano"]) <= fetched_at[0] <= int(create["startTimeUnixNano"])


def test_a_folder_that_is_missing_is_logged_and_the_node_still_runs(harness_repo, tmp_path, caplog):
    adapter = _adapter()
    with caplog.at_level(logging.WARNING):
        assert run_node(_env(harness_repo, tmp_path / "absent"), adapter=adapter) == 0
    assert adapter.loaded is not None
    assert not (tmp_path / "absent").exists()
    assert "node telemetry" in caplog.text and str(tmp_path / "absent") in caplog.text


def test_a_query_whose_first_line_could_not_be_written_still_gets_its_second(
    harness_repo, folder, monkeypatch, caplog
):
    def fail(self, query):
        raise OSError("no space left on device")

    monkeypatch.setattr(QuerySpans, "mark_sent", fail)
    with caplog.at_level(logging.WARNING):
        assert run_node(_env(harness_repo, folder), adapter=_adapter()) == 0
    assert "no space left on device" in caplog.text
    assert _summary(folder) == [line for line in EXPECTED if line[0] != "query sent"]


@pytest.mark.parametrize("step", ["mark_sent", "record", "mark_code_start", "close"])
def test_a_writer_that_fails_is_logged_and_the_node_still_runs(
    harness_repo, folder, monkeypatch, caplog, step
):
    """As with an OpenTelemetry version of the team's own that the writer cannot work with."""
    def fail(self, *args):
        raise TypeError("an OpenTelemetry of another version")

    monkeypatch.setattr(QuerySpans, step, fail)
    adapter = _adapter()
    with caplog.at_level(logging.WARNING):
        assert run_node(_env(harness_repo, folder), adapter=adapter) == 0
    assert adapter.loaded is not None
    assert "an OpenTelemetry of another version" in caplog.text


def test_stdout_holds_only_the_result_block(harness_repo, folder, capsys):
    assert run_node(_env(harness_repo, folder), adapter=_adapter()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and json.loads(lines[1])["status"] == "success"


def test_the_queries_of_connecting_and_closing_are_written_too(harness_repo, folder, monkeypatch):
    class Connecting(FakeWarehouseAdapter):
        @classmethod
        def from_env(cls):
            with timed_query("SET", system="fake"):
                return cls({READ: pa.table({"id": [1, 2]})})

        def close(self):
            with timed_query("ROLLBACK", system="fake"):
                super().close()

    monkeypatch.setattr(
        "continuo_python_runtime.harness.discover_adapter", lambda: ("fake", Connecting)
    )
    assert run_node(_env(harness_repo, folder)) == 0
    names = [span["name"] for span in _spans(folder) if span["name"] != "query sent"]
    assert names == ["SET", "node code starts", "SELECT", "CREATE analytics.t", "INSERT analytics.t", "ROLLBACK"]


def test_the_opentelemetry_sdk_is_not_imported_without_the_variable(harness_repo):
    """A node without telemetry does not pay for the import, in time or in clashes."""
    _run_in_a_process(
        _env(harness_repo),
        after='assert not [name for name in sys.modules if name.startswith("opentelemetry")]\n',
    )
