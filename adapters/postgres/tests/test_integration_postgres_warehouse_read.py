"""``dependents_check``, ``probe_views`` and ``tables_exist`` against postgres:16 (tests/smoke/postgres-stack).

Run the stack first:
    docker compose -f tests/smoke/postgres-stack/docker-compose.yml up -d --wait

Every fixture creates uniquely named schemas and a NOLOGIN role and drops them in
teardown, whether the test passed or not.
"""
import contextlib
import io
import json
import os
import socket
import uuid
from collections.abc import Iterator

import psycopg2
import pytest

from continuo_engine_contract import result
from continuo_postgres_adapter import adapter as adapter_module
from continuo_postgres_adapter.adapter import PostgresAdapter
from continuo_python_runtime.validation import check_seed, dependents_check, probe_views, tables_exist

from .test_integration_postgres_conformance import PG

pytestmark = pytest.mark.integration


def _connect():
    conn = psycopg2.connect(**PG)
    conn.autocommit = True
    return conn


@pytest.fixture
def estate(monkeypatch) -> Iterator[tuple[str, str]]:
    """A seed with a continuo view in schema ``s``, and a view of another owner in schema ``b``."""
    suffix = uuid.uuid4().hex[:10]
    s, b = f"pf_{suffix}", f"pfb_{suffix}"
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE ROLE "{b}" NOLOGIN')
            cur.execute(f'CREATE SCHEMA "{s}"')
            cur.execute(f'CREATE SCHEMA "{b}" AUTHORIZATION "{b}"')
            cur.execute(f'CREATE TABLE "{s}".seed (id int)')
            cur.execute(f'CREATE VIEW "{s}".v AS SELECT id FROM "{s}".seed')
            cur.execute(f'CREATE VIEW "{b}".bi_v AS SELECT id FROM "{s}".seed')
            cur.execute(f'ALTER VIEW "{b}".bi_v OWNER TO "{b}"')
        monkeypatch.setenv("POSTGRES_HOST", "localhost")
        monkeypatch.setenv("POSTGRES_PORT", str(PG["port"]))
        monkeypatch.setenv("POSTGRES_DB", PG["dbname"])
        monkeypatch.setenv("POSTGRES_USER", PG["user"])
        monkeypatch.setenv("POSTGRES_PASSWORD", PG["password"])
        yield s, b
    finally:
        with conn.cursor() as cur:
            for schema in (s, b):
                with contextlib.suppress(psycopg2.Error):
                    cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP OWNED BY "{b}"')
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP ROLE IF EXISTS "{b}"')
        conn.close()


def _run(op, **env):
    out = io.StringIO()
    run = dependents_check.run_dependents_check if op == "dependents_check" else probe_views.run_probe_views
    with contextlib.redirect_stdout(out):
        code = run({**os.environ, **env}, discover=lambda: ("postgres", PostgresAdapter))
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def _seed(s, mode="check", table="seed", allowed=(), acknowledged=(), **env):
    return _run(
        "dependents_check", DEPENDENTS_CHECK_MODE=mode, DEPENDENTS_CHECK_ENGINE_FAMILY="schema_bound",
        PROD_SCHEMA=s, TABLE_NAME=table, DEPENDENTS_CHECK_ALLOWED=json.dumps(list(allowed)),
        DEPENDENTS_CHECK_ACKNOWLEDGED=json.dumps(list(acknowledged)), **env,
    )


def test_check_stops_on_a_view_continuo_does_not_own(estate):
    s, b = estate
    code, block = _seed(s, allowed=[f"{s}.v"])
    assert code == 1 and block["status"] == "error"
    assert block["reason"] == "unowned_dependents" and block["completeness"] == "exact"
    assert block["checked"] is True and block["drop_semantics"] == "cascade"
    assert {(d["schema"], d["name"], d["allowed"]) for d in block["dependents"]} == {(s, "v", True), (b, "bi_v", False)}
    assert f"{b}.bi_v (view, owner {b})" in block["message"]


def test_check_passes_once_the_operator_acknowledges_the_view(estate):
    s, b = estate
    code, block = _seed(s, allowed=[f"{s}.v"], acknowledged=[f"{b}.bi_v"])
    assert code == 0 and block["status"] == "success" and "reason" not in block
    assert all(d["allowed"] for d in block["dependents"])


def test_report_lists_the_same_objects_and_never_fails(estate):
    s, b = estate
    code, block = _seed(s, mode="report", allowed=[f"{s}.v"])
    assert code == 0 and block["status"] == "success" and block["reason"] == "unowned_dependents"
    assert {(d["schema"], d["name"]) for d in block["dependents"]} == {(s, "v"), (b, "bi_v")}


def test_check_of_a_seed_table_that_does_not_exist_yet_passes(estate):
    s, _ = estate
    code, block = _seed(s, table="new_seed")
    assert code == 0 and block["status"] == "success" and block["dependents"] == []
    assert block["checked"] is True


def test_probe_names_a_view_that_does_not_exist_or_cannot_be_read(estate):
    s, b = estate
    code, block = _run("probe_views", PROBE_VIEWS=json.dumps([f"{s}.v", f"{b}.bi_v", f"{s}.missing"]))
    assert code == 0 and block["status"] == "success" and block["checked"] is True
    assert [(v["name"], v["ok"]) for v in block["views"]] == [("v", True), ("bi_v", False), ("missing", False)]
    assert "permission denied" in block["views"][1]["error"]
    assert "does not exist" in block["views"][2]["error"]
    assert all("\n" not in v["error"] for v in block["views"])
    assert block["message"] == f"2 of 3 views failed: {b}.bi_v, {s}.missing"


def test_an_unreachable_warehouse_is_warehouse_unreachable(estate, monkeypatch):
    s, _ = estate
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", str(port))
    monkeypatch.setattr(adapter_module, "_CONNECT_RETRY_SECONDS", 0.01)
    code, block = _seed(s)
    assert code == 1 and block["status"] == "error"
    assert block["reason"] == "warehouse_unreachable" and block["checked"] is False
    code, block = _run("probe_views", PROBE_VIEWS=json.dumps([f"{s}.v"]))
    assert code == 0 and block["reason"] == "warehouse_unreachable" and block["views"] == []


@pytest.fixture
def owned(monkeypatch) -> Iterator[tuple[str, str]]:
    """A schema whose table and view a LOGIN role owns, a schema of another owner the
    role cannot use, and the env connecting as that role."""
    suffix = uuid.uuid4().hex[:10]
    s, hidden, owner, stranger = f"te_{suffix}", f"teh_{suffix}", f"te_owner_{suffix}", f"te_other_{suffix}"
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE ROLE \"{owner}\" LOGIN PASSWORD 'owner-pw'")
            cur.execute(f'CREATE ROLE "{stranger}" NOLOGIN')
            cur.execute(f'CREATE SCHEMA "{s}" AUTHORIZATION "{owner}"')
            cur.execute(f'CREATE SCHEMA "{hidden}" AUTHORIZATION "{stranger}"')
            cur.execute(f'CREATE TABLE "{hidden}".fx_rates (id int)')
            cur.execute(f'ALTER TABLE "{hidden}".fx_rates OWNER TO "{stranger}"')
            cur.execute(f'SET ROLE "{owner}"')
            cur.execute(f'CREATE TABLE "{s}".fx_rates (id int)')
            cur.execute(f'CREATE VIEW "{s}".fx_rates_v AS SELECT id FROM "{s}".fx_rates')
            cur.execute("RESET ROLE")
        monkeypatch.setenv("POSTGRES_HOST", "localhost")
        monkeypatch.setenv("POSTGRES_PORT", str(PG["port"]))
        monkeypatch.setenv("POSTGRES_DB", PG["dbname"])
        monkeypatch.setenv("POSTGRES_USER", owner)
        monkeypatch.setenv("POSTGRES_PASSWORD", "owner-pw")
        yield s, hidden
    finally:
        with conn.cursor() as cur:
            for schema in (s, hidden):
                with contextlib.suppress(psycopg2.Error):
                    cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            for role in (owner, stranger):
                with contextlib.suppress(psycopg2.Error):
                    cur.execute(f'DROP OWNED BY "{role}"')
                with contextlib.suppress(psycopg2.Error):
                    cur.execute(f'DROP ROLE IF EXISTS "{role}"')
        conn.close()


def _tables_exist(*tables):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = tables_exist.run_tables_exist(
            {**os.environ, "TABLES": json.dumps(list(tables))}, discover=lambda: ("postgres", PostgresAdapter)
        )
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def test_tables_exist_answers_as_the_owner_sees_its_tables(owned):
    s, hidden = owned
    code, block = _tables_exist(f"{s}.fx_rates", f"{s}.fx_rates_v", f"{s}.fx_rates_latest", f"{hidden}.fx_rates")
    assert code == 0 and block["status"] == "success"
    assert block["tables"] == [
        {"schema": s, "name": "fx_rates", "present": True},
        {"schema": s, "name": "fx_rates_v", "present": True},
        {"schema": s, "name": "fx_rates_latest", "present": False},
        # Another owner's table the login has no right on is not there for it.
        {"schema": hidden, "name": "fx_rates", "present": False},
    ]


@pytest.fixture
def seed_table(monkeypatch, tmp_path) -> Iterator[tuple[str, psycopg2.extensions.connection]]:
    """A candidate schema whose seed table a LOGIN role owns and created with no rows, as a
    release check's seed build leaves it, and the env connecting as that role."""
    suffix = uuid.uuid4().hex[:10]
    schema, owner = f"_candidate_cs_{suffix}", f"cs_owner_{suffix}"
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE ROLE \"{owner}\" LOGIN PASSWORD 'owner-pw'")
            cur.execute(f'CREATE SCHEMA "{schema}" AUTHORIZATION "{owner}"')
            cur.execute(f'SET ROLE "{owner}"')
            cur.execute(f'CREATE TABLE "{schema}".fx_rates (code varchar(3), rate numeric(10,4), units integer)')
            cur.execute("RESET ROLE")
        monkeypatch.setenv("POSTGRES_HOST", "localhost")
        monkeypatch.setenv("POSTGRES_PORT", str(PG["port"]))
        monkeypatch.setenv("POSTGRES_DB", PG["dbname"])
        monkeypatch.setenv("POSTGRES_USER", owner)
        monkeypatch.setenv("POSTGRES_PASSWORD", "owner-pw")
        monkeypatch.setenv("DBT_TARGET_SCHEMA", schema)
        monkeypatch.setenv("TABLE_NAME", "fx_rates")
        monkeypatch.setenv("NODE_ID", "finance.fx_rates")
        yield schema, conn
    finally:
        with conn.cursor() as cur:
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP OWNED BY "{owner}"')
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP ROLE IF EXISTS "{owner}"')
        conn.close()


def _check_seed(tmp_path, csv_text, column_types=None):
    path = tmp_path / "seed.json"
    path.write_text(json.dumps({"version": 1, "csv": csv_text, "delimiter": ",", "column_types": column_types or {}}))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = check_seed.run_check_seed(
            {**os.environ, "SEED_CHECK_PATH": str(path)}, discover=lambda: ("postgres", PostgresAdapter)
        )
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def test_check_seed_passes_an_empty_seed_table_whose_values_fit(seed_table, tmp_path):
    code, block = _check_seed(tmp_path, "code,rate,units\nEUR,1.0832,3\nUSD,1,\n", {"code": "varchar(3)"})

    assert code == 0 and block["status"] == "success", block["message"]


def test_check_seed_fails_a_seed_table_that_holds_a_row_naming_the_seed(seed_table, tmp_path):
    schema, conn = seed_table
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO \"{schema}\".fx_rates VALUES ('EUR', 1.0832, 3)")

    code, block = _check_seed(tmp_path, "code,rate,units\nEUR,1.0832,3\n")

    assert code == 1 and block["reason"] == "seed_table_not_empty"
    assert block["message"].startswith(f"seed finance.fx_rates: its candidate table {schema}.fx_rates holds rows")


def test_check_seed_reads_the_tables_types_from_postgres(seed_table, tmp_path):
    # Neither column is declared: varchar(3) and integer come from the table itself.
    code, block = _check_seed(tmp_path, "code,rate,units\nEURO,1.0832,9999999999\n")

    assert code == 1 and block["reason"] == "seed_value_refused"
    assert block["message"] == (
        "seed finance.fx_rates: 2 values do not fit their column's type: "
        "column code, line 2: 'EURO' is 4 characters long, longer than character varying(3) allows; "
        "column units, line 2: '9999999999' is out of the range of integer (-2147483648 to 2147483647)"
    )
