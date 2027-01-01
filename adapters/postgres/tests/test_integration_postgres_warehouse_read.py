"""``dependents_check``, ``probe_views``, ``tables_exist`` and the empty-run ops against postgres:16 (tests/smoke/postgres-stack).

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
from continuo_python_runtime.validation import check_seed, dependents_check, empty_run, probe_views, tables_exist

from .test_integration_postgres_conformance import PG

pytestmark = pytest.mark.integration


def _connect():
    conn = psycopg2.connect(**PG)
    conn.autocommit = True
    return conn


def _execute(sql: str) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
    finally:
        conn.close()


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
        "seed finance.fx_rates: 2 values do not fit their column's type; the first: "
        "column code, line 2: 'EURO' is 4 characters long, longer than character varying(3) allows"
    )
    assert block["refused"] == 2


def _empty_run(op: str, **env: str) -> tuple[int, dict]:
    out = io.StringIO()
    run = {
        "write_empty_sql": empty_run.run_write_empty_sql,
        "copy_if_exists": empty_run.run_copy_if_exists,
        "read_columns": empty_run.run_read_columns,
    }[op]
    with contextlib.redirect_stdout(out):
        code = run({**os.environ, **env}, discover=lambda: ("postgres", PostgresAdapter))
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


@pytest.fixture
def empty_run_schemas(estate) -> Iterator[tuple[str, str, PostgresAdapter]]:
    """A production schema, a candidate schema and an adapter signed in as the ops are."""
    prod, _ = estate
    candidate = f"_candidate_{prod}"
    adapter = PostgresAdapter.from_env()
    try:
        adapter.ensure_schema(candidate)
        yield prod, candidate, adapter
    finally:
        adapter.drop_schema(candidate)
        adapter.close()


def test_the_steps_around_a_teams_own_dbt_give_the_columns_of_production_and_no_row(empty_run_schemas, tmp_path):
    """The table the written SQL creates has the columns the node's own SQL gives production, and no row."""
    prod, candidate, adapter = empty_run_schemas
    _execute(f'CREATE TABLE "{prod}"."orders" (id bigint, country varchar(2), amount decimal(10,2))')
    _execute(f"INSERT INTO \"{prod}\".\"orders\" VALUES (1, 'IT', 9.50)")
    sql = (
        f'with o as (select * from "{prod}"."orders") '
        "select id, country, cast(amount as decimal(12,3)) as amount, 'x' as mark from o "
        "union all select id, country, amount, 'yy' from o order by id"
    )
    _execute(f'CREATE TABLE "{prod}"."report" AS {sql}')
    (tmp_path / "compiled.sql").write_text(sql, encoding="utf-8")

    code, block = _empty_run("copy_if_exists", DBT_TARGET_SCHEMA=candidate, PROD_SCHEMA=prod, TABLE_NAME="orders")
    assert code == 0 and block["copied"] is True
    code, block = _empty_run("copy_if_exists", DBT_TARGET_SCHEMA=candidate, PROD_SCHEMA=prod, TABLE_NAME="never_built")
    assert code == 0 and block["copied"] is False
    code, block = _empty_run("read_columns", DBT_TARGET_SCHEMA=candidate, TABLE_NAME="report")
    assert code == 1 and block["reason"] == "table_not_built"

    # The source is read where it is, with its row: the written SQL still gives none.
    code, _ = _empty_run(
        "write_empty_sql", DBT_TARGET_SCHEMA=candidate, TABLE_NAME="report", CANDIDATE_TABLES="[]",
        CANDIDATE_SQL_PATH=str(tmp_path / "compiled.sql"), EMPTY_SQL_PATH=str(tmp_path / "empty.sql"),
    )
    assert code == 0
    _execute(f'CREATE TABLE "{candidate}"."report" AS ' + (tmp_path / "empty.sql").read_text(encoding="utf-8"))
    assert adapter.has_rows(prod, "report") and not adapter.has_rows(candidate, "report")
    code, block = _empty_run("read_columns", DBT_TARGET_SCHEMA=candidate, TABLE_NAME="report")
    assert code == 0
    assert block["columns"] == [
        {"name": c.name, "data_type": c.data_type, "nullable": c.nullable} for c in adapter.table_columns(prod, "report")
    ]


@pytest.mark.parametrize("kind", ["TABLE", "VIEW", "MATERIALIZED VIEW"])
def test_read_columns_reports_every_kind_of_relation_dbt_builds(empty_run_schemas, kind):
    """dbt builds a model as a table, a view or a materialized view; each reports its columns in order."""
    _, candidate, _ = empty_run_schemas
    _execute(
        f'CREATE {kind} "{candidate}"."report" AS '
        "SELECT 1::bigint AS id, 'IT'::varchar(2) AS country, 9.5::numeric(12,3) AS amount WHERE 1 = 0"
    )

    code, block = _empty_run("read_columns", DBT_TARGET_SCHEMA=candidate, TABLE_NAME="report")
    assert code == 0
    assert block["columns"] == [
        {"name": "id", "data_type": "bigint", "nullable": True},
        {"name": "country", "data_type": "character varying(2)", "nullable": True},
        {"name": "amount", "data_type": "numeric(12,3)", "nullable": True},
    ]


def test_table_columns_lists_only_what_the_login_may_see(estate, monkeypatch):
    """A login sees the columns it holds a right on; a table it holds none on is not there for it."""
    schema, _ = estate
    login = f"reader_{schema}"
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE ROLE \"{login}\" LOGIN PASSWORD 'reader-pw'")
            cur.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{login}"')
            cur.execute(f'CREATE DOMAIN "{schema}".code AS text NOT NULL')
            cur.execute(f'CREATE TABLE "{schema}".shared (id int NOT NULL, gone int, code "{schema}".code, secret text)')
            cur.execute(f'ALTER TABLE "{schema}".shared DROP COLUMN gone')
            cur.execute(f'GRANT SELECT (id, code) ON "{schema}".shared TO "{login}"')
            cur.execute(f'CREATE MATERIALIZED VIEW "{schema}".stored AS SELECT id FROM "{schema}".shared')
        monkeypatch.setenv("POSTGRES_USER", login)
        monkeypatch.setenv("POSTGRES_PASSWORD", "reader-pw")
        adapter = PostgresAdapter.from_env()
        try:
            assert [(c.name, c.nullable) for c in adapter.table_columns(schema, "shared")] == [("id", False), ("code", False)]
            for hidden in ("seed", "stored"):
                with pytest.raises(LookupError):
                    adapter.table_columns(schema, hidden)
        finally:
            adapter.close()
    finally:
        with conn.cursor() as cur:
            cur.execute(f'DROP OWNED BY "{login}"')
            cur.execute(f'DROP ROLE "{login}"')
        conn.close()


def test_read_columns_compares_the_table_of_a_contract_with_the_columns_its_sql_gives(empty_run_schemas, tmp_path):
    """dbt creates the table with its contract's types, and loads the rows of the SQL into it."""
    _, candidate, _ = empty_run_schemas
    (tmp_path / "compiled.sql").write_text(
        "select 'IT'::varchar(50) as code, upper('it') as label, sum(o.amount) as total, sum(o.amount) as largest, "
        "'IT'::varchar(2) as country from (values (9.5)) as o(amount)",
        encoding="utf-8",
    )
    node = {"DBT_TARGET_SCHEMA": candidate, "TABLE_NAME": "report", "EMPTY_SQL_PATH": str(tmp_path / "empty.sql")}
    code, _ = _empty_run(
        "write_empty_sql", CANDIDATE_TABLES="[]", CANDIDATE_SQL_PATH=str(tmp_path / "compiled.sql"), **node
    )
    assert code == 0
    others = "label varchar(10), total numeric(12,2), largest numeric(38,2), country varchar(10)"
    warnings = [
        "report.label: the SQL gives text with no size, the contract allows varchar(10). "
        "Make the size in the contract bigger, or remove the size. "
        "Do not cast: a cast cuts long values without an error.",
        "report.total: the SQL gives a number with no size, the contract allows decimal(12,2). "
        "Write decimal(38,2) in the contract.",
    ]

    _execute(f'CREATE TABLE "{candidate}"."report" (code varchar(50), {others})')
    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["status"] == "success"
    assert block["warnings"] == warnings

    _execute(f'DROP TABLE "{candidate}"."report"')
    _execute(f'CREATE TABLE "{candidate}"."report" (code varchar(10), {others})')
    code, block = _empty_run("read_columns", **node)
    assert code == 1 and block["reason"] == "contract_too_small"
    assert block["message"] == (
        "report.code: the SQL gives varchar(50), the contract allows varchar(10). "
        "Make the size in the contract 50, or remove the size. "
        "Do not cast: a cast cuts long values without an error."
    )
    assert block["warnings"] == warnings


def test_read_columns_names_each_column_that_differs_from_productions_table(empty_run_schemas):
    """Every kind of change, in a table with a row; the other order of the columns is none."""
    prod, candidate, _ = empty_run_schemas
    execute = _execute
    execute(
        f'CREATE TABLE "{prod}"."payments" ('
        "code varchar(2), label varchar(10), amount decimal(5,2), ratio decimal(5,2), n integer, "
        "rate real, small decimal(12,2), kind integer, day date, gone integer"
        ")"
    )
    execute(f"INSERT INTO \"{prod}\".\"payments\" VALUES ('IT', 'a label', 1.50, 2.50, 7, 0.5, 9.99, 3, date '2026-10-08', 1)")
    execute(
        f'CREATE TABLE "{candidate}"."payments" ('
        "fresh decimal(12,2), day date, kind varchar(20), small decimal(5,2), "
        "rate double precision, n bigint, ratio decimal(14,4), amount decimal(12,2), label text, "
        "code varchar(10)"
        ")"
    )
    node = {"DBT_TARGET_SCHEMA": candidate, "PROD_SCHEMA": prod, "TABLE_NAME": "payments", "CANDIDATE_TABLES": "[]"}

    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["status"] == "success" and block["warnings"] == []
    changes = sorted(tuple(change.values()) for change in block["column_changes"])
    assert changes == sorted([
        ("code", "wider", "varchar(2)", "varchar(10)", True),
        ("label", "wider", "varchar(10)", "text", True),
        ("amount", "wider", "decimal(5,2)", "decimal(12,2)", True),
        ("ratio", "wider", "decimal(5,2)", "decimal(14,4)", False),
        ("n", "wider", "integer", "bigint", False),
        ("rate", "wider", "real", "double precision", False),
        ("small", "smaller", "decimal(12,2)", "decimal(5,2)", False),
        ("kind", "retyped", "integer", "varchar(20)", False),
        ("fresh", "added", "", "decimal(12,2)", False),
        ("gone", "removed", "integer", "", False),
    ])

    # No change when production has no table of the name, a view of it, or a table with the same columns.
    execute(f'DROP TABLE "{prod}"."payments" CASCADE')
    assert _empty_run("read_columns", **node)[1]["column_changes"] == []
    execute(f'CREATE VIEW "{prod}"."payments" AS SELECT 1 AS id')
    assert _empty_run("read_columns", **node)[1]["column_changes"] == []
    execute(f'DROP VIEW "{prod}"."payments"')
    execute(f'CREATE TABLE "{prod}"."payments" AS SELECT * FROM "{candidate}"."payments"')
    assert _empty_run("read_columns", **node)[1]["column_changes"] == []


def test_read_columns_takes_a_name_in_another_letter_case_for_another_column(empty_run_schemas):
    """It is one on postgres: a run that writes the column "code" fails on a table with the column "Code"."""
    prod, candidate, _ = empty_run_schemas
    _execute(f'CREATE TABLE "{prod}"."payments" ("Code" varchar(2))')
    _execute(f'CREATE TABLE "{candidate}"."payments" (code varchar(2))')
    code, block = _empty_run(
        "read_columns", DBT_TARGET_SCHEMA=candidate, PROD_SCHEMA=prod, TABLE_NAME="payments", CANDIDATE_TABLES="[]")
    assert code == 0
    assert [(change["name"], change["kind"]) for change in block["column_changes"]] == [("code", "added"), ("Code", "removed")]


def test_read_columns_compares_a_materialized_view_which_dbt_does_not_drop(empty_run_schemas):
    prod, candidate, _ = empty_run_schemas
    _execute(f'CREATE MATERIALIZED VIEW "{prod}"."payments" AS SELECT 1 AS id')
    _execute(f'CREATE TABLE "{candidate}"."payments" (id bigint)')
    code, block = _empty_run(
        "read_columns", DBT_TARGET_SCHEMA=candidate, PROD_SCHEMA=prod, TABLE_NAME="payments", CANDIDATE_TABLES="[]")
    assert code == 0 and [change["name"] for change in block["column_changes"]] == ["id"]


def test_read_columns_knows_the_type_of_an_upstreams_rows_in_both_schemas(empty_run_schemas, tmp_path):
    """Postgres gives the rows of each table a type of their own, whose name holds the table's schema."""
    prod, candidate, _ = empty_run_schemas
    for schema in (prod, candidate):
        _execute(f'CREATE TABLE "{schema}"."orders" (id integer, code varchar(2))')
    sql = f'select o as whole_order, array_agg(o) as all_of_them from "{prod}"."orders" o group by o'
    _execute(f'CREATE TABLE "{prod}"."payments" AS {sql}')
    (tmp_path / "compiled.sql").write_text(sql, encoding="utf-8")
    node = {
        "DBT_TARGET_SCHEMA": candidate, "PROD_SCHEMA": prod, "TABLE_NAME": "payments",
        "CANDIDATE_TABLES": json.dumps([[prod, "orders"]]), "EMPTY_SQL_PATH": str(tmp_path / "empty.sql"),
    }
    code, _ = _empty_run("write_empty_sql", CANDIDATE_SQL_PATH=str(tmp_path / "compiled.sql"), **node)
    assert code == 0
    _execute(f'CREATE TABLE "{candidate}"."payments" AS ' + (tmp_path / "empty.sql").read_text(encoding="utf-8"))

    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["column_changes"] == []
    assert block["columns"][0]["data_type"] == f"{candidate}.orders"
