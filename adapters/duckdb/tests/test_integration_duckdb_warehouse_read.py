"""``dependents_check``, ``drop_dependents``, ``probe_views``, ``tables_exist`` and the empty-run ops against a real DuckLake (tests/smoke/duckdb-stack).

The ``lake_env`` and ``adapter_factory`` fixtures come from this directory's
conftest.py. DuckDB declares ``drop_semantics = "late_binding"``, lists the views
that read a table (``best_effort``) and drops them. A test that expects an op to
stop before it connects runs once against the live lake and once with the
catalog behind a refusing port, where a connection attempt would show as
``warehouse_unreachable``.
Run the stack first:
    docker compose -f tests/smoke/duckdb-stack/docker-compose.yml up -d --wait
"""
import contextlib
import io
import json
import os
import socket
import uuid
from collections.abc import Iterator

import pytest

from continuo_engine_contract import result
from continuo_duckdb_adapter.adapter import DuckDBAdapter
from continuo_duckdb_adapter.infrastructure import session as session_module
from continuo_python_runtime.validation import dependents_check, drop_dependents, empty_run, probe_views, tables_exist

pytestmark = pytest.mark.integration


def _refusing_port() -> int:
    """A local port nothing listens on. The socket is closed after reading the port:
    on macOS a bound but unlistened socket times out instead of refusing."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def lake(adapter_factory) -> Iterator[tuple[DuckDBAdapter, str]]:
    """A connected adapter and a fresh schema in the lake; the schema is dropped at the end."""
    adapter = adapter_factory()
    schema = f"pf_{uuid.uuid4().hex[:10]}"
    try:
        adapter.ensure_schema(schema)
        yield adapter, schema
    finally:
        adapter.drop_schema(schema)


@pytest.fixture
def refusing_catalog(lake_env, monkeypatch) -> int:
    """The lake's settings with the catalog address on a refusing port, and a short connect retry wait."""
    for key, value in lake_env.items():
        monkeypatch.setenv(key, value)
    port = _refusing_port()
    monkeypatch.setenv("DUCKDB_CATALOG_HOST", "127.0.0.1")
    monkeypatch.setenv("DUCKDB_CATALOG_PORT", str(port))
    monkeypatch.setattr(session_module, "_UNREACHABLE_RETRY_SECONDS", 0.01)
    return port


@pytest.fixture(params=["live_catalog", "refusing_catalog"])
def catalog(request, lake_env, monkeypatch) -> str:
    """The lake's catalog as the ops see it: the live one, or one behind a refusing port."""
    if request.param == "refusing_catalog":
        request.getfixturevalue("refusing_catalog")
    else:
        for key, value in lake_env.items():
            monkeypatch.setenv(key, value)
    return request.param


_OPS = {
    "dependents_check": dependents_check.run_dependents_check,
    "drop_dependents": drop_dependents.run_drop_dependents,
    "probe_views": probe_views.run_probe_views,
    "tables_exist": tables_exist.run_tables_exist,
}


def _run(op: str, **env: str) -> tuple[int, dict]:
    out = io.StringIO()
    run = _OPS[op]
    with contextlib.redirect_stdout(out):
        code = run({**os.environ, **env}, discover=lambda: ("duckdb", DuckDBAdapter))
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def _seed(family: str, mode: str, schema: str = "analytics") -> tuple[int, dict]:
    return _run(
        "dependents_check", DEPENDENTS_CHECK_MODE=mode, DEPENDENTS_CHECK_ENGINE_FAMILY=family,
        PROD_SCHEMA=schema, TABLE_NAME="seed",
    )


def _assert_nothing_was_listed(block: dict) -> None:
    assert block["checked"] is False and block["completeness"] == "none" and block["dependents"] == []
    assert block["drop_semantics"] == "late_binding"


def _views_in(adapter: DuckDBAdapter, schema: str) -> list[str]:
    rows = adapter.fetch(
        f"SELECT view_name FROM duckdb_views() WHERE NOT internal AND schema_name = '{schema}' ORDER BY 1"
    )
    return [str(name) for name in rows.column(0).to_pylist()]


def test_check_stops_on_a_view_that_reads_the_seed_through_another_view(lake):
    adapter, s = lake
    for statement in (
        f'CREATE TABLE "{s}"."seed" (id integer)',
        f'CREATE VIEW "{s}"."cv" AS SELECT id FROM "{s}"."seed"',
        f'CREATE VIEW "{s}"."ext" AS SELECT id FROM "{s}"."cv"',
    ):
        adapter.fetch(statement)
    code, block = _run(
        "dependents_check", DEPENDENTS_CHECK_MODE="check", DEPENDENTS_CHECK_ENGINE_FAMILY="late_binding",
        PROD_SCHEMA=s, TABLE_NAME="seed", DEPENDENTS_CHECK_ALLOWED=json.dumps([f"{s}.cv"]),
    )
    assert code == 1 and block["status"] == "error" and block["reason"] == "unowned_dependents"
    assert block["checked"] is True and block["completeness"] == "best_effort"
    assert [(d["name"], d["depth"], d["allowed"]) for d in block["dependents"]] == [
        ("cv", 1, True), ("ext", 2, False),
    ]
    assert f"{s}.ext (view)" in block["message"]

    code, block = _run(
        "dependents_check", DEPENDENTS_CHECK_MODE="check", DEPENDENTS_CHECK_ENGINE_FAMILY="late_binding",
        PROD_SCHEMA=s, TABLE_NAME="seed", DEPENDENTS_CHECK_ALLOWED=json.dumps([f"{s}.cv"]),
        DEPENDENTS_CHECK_ACKNOWLEDGED=json.dumps([f"{s}.ext"]),
    )
    assert code == 0 and block["status"] == "success" and "reason" not in block


def test_a_seed_nothing_reads_passes_a_check(lake):
    _, s = lake
    code, block = _seed("late_binding", "check", schema=s)
    assert code == 0 and block["status"] == "success" and "reason" not in block
    assert block["checked"] is True and block["completeness"] == "best_effort" and block["dependents"] == []


@pytest.mark.parametrize("mode,code,status", [("check", 1, "error"), ("report", 0, "success")])
def test_an_unreachable_lake_stops_a_check_and_a_report_says_so(refusing_catalog, mode, code, status):
    got, block = _seed("late_binding", mode)
    assert got == code and block["status"] == status
    assert block["reason"] == "warehouse_unreachable"
    _assert_nothing_was_listed(block)


def test_drop_dependents_drops_the_acknowledged_views_deepest_first_and_skips_the_rest(lake):
    adapter, s = lake
    for statement in (
        f'CREATE TABLE "{s}"."seed" (id integer)',
        f'CREATE VIEW "{s}"."v1" AS SELECT id FROM "{s}"."seed"',
        f'CREATE VIEW "{s}"."v2" AS SELECT id FROM "{s}"."v1"',
        f'CREATE TABLE "{s}"."other" (id integer)',
        f'CREATE VIEW "{s}"."unrelated" AS SELECT id FROM "{s}"."other"',
        f'CREATE VIEW "{s}"."kept" AS SELECT id FROM "{s}"."seed"',
    ):
        adapter.fetch(statement)
    code, block = _run(
        "drop_dependents", PROD_SCHEMA=s, TABLE_NAME="seed",
        DROP_DEPENDENTS_OBJECTS=json.dumps([f"{s}.v1", f"{s}.unrelated", f"{s}.v2"]),
    )
    assert code == 0 and block["status"] == "success" and block["drop_semantics"] == "late_binding"
    assert [(d["name"], d["depth"]) for d in block["dropped"]] == [("v2", 2), ("v1", 1)]
    assert block["skipped"] == [f"{s}.unrelated"] and block["failed"] == []
    assert _views_in(adapter, s) == ["kept", "unrelated"]


@pytest.mark.parametrize("mode,code,status", [("check", 1, "error"), ("report", 0, "success")])
def test_a_schema_bound_release_on_duckdb_is_engine_mismatch(catalog, mode, code, status):
    got, block = _seed("schema_bound", mode)
    assert got == code and block["status"] == status
    assert block["reason"] == "engine_mismatch" and block["message"].startswith("engine_mismatch: ")
    _assert_nothing_was_listed(block)


def test_probe_reports_a_view_that_binds_and_one_that_no_longer_does(lake):
    """DuckLake binds a view when it is read, not when it is created.

    A view whose table is dropped fails its next read with a catalog error, and a
    view whose table is recreated without the column it reads fails with a binder
    error. Both are what the probe is meant to report.
    """
    adapter, s = lake
    for statement in (
        f'CREATE TABLE "{s}"."seed" (id integer)',
        f'CREATE VIEW "{s}"."ok" AS SELECT id FROM "{s}"."seed"',
        f'CREATE TABLE "{s}"."t2" (id integer)',
        f'CREATE VIEW "{s}"."dropped" AS SELECT id FROM "{s}"."t2"',
        f'DROP TABLE "{s}"."t2"',
        f'CREATE TABLE "{s}"."t3" (id integer)',
        f'CREATE VIEW "{s}"."replaced" AS SELECT id FROM "{s}"."t3"',
        f'DROP TABLE "{s}"."t3"',
        f'CREATE TABLE "{s}"."t3" (other varchar)',
    ):
        adapter.fetch(statement)
    code, block = _run("probe_views", PROBE_VIEWS=json.dumps([f"{s}.ok", f"{s}.dropped", f"{s}.replaced"]))
    assert code == 0 and block["status"] == "success" and block["failures"] == 0
    assert block["checked"] is True and "reason" not in block
    ok, dropped, replaced = block["views"]
    assert (ok["name"], ok["ok"], ok["error"]) == ("ok", True, "")
    assert (dropped["name"], dropped["ok"]) == ("dropped", False)
    assert "does not exist" in dropped["error"]
    assert (replaced["name"], replaced["ok"]) == ("replaced", False)
    assert 'column "id" not found' in replaced["error"]
    assert all("\n" not in v["error"] and len(v["error"]) <= 500 for v in block["views"])
    assert block["message"] == f"2 of 3 views failed: {s}.dropped, {s}.replaced"


def test_probe_of_an_unreachable_lake_never_fails(refusing_catalog):
    code, block = _run("probe_views", PROBE_VIEWS=json.dumps(["pf_none.v"]))
    assert code == 0 and block["status"] == "success" and block["failures"] == 0
    assert block["checked"] is False and block["reason"] == "warehouse_unreachable" and block["views"] == []
    assert block["message"].startswith("warehouse_unreachable: ")


def test_drop_dependents_drops_a_view_the_reload_broke(lake):
    """After a reload that changed the seed's columns, the view no longer binds and is still dropped."""
    adapter, s = lake
    for statement in (
        f'CREATE TABLE "{s}"."seed" (id integer)',
        f'CREATE VIEW "{s}"."ext" AS SELECT id FROM "{s}"."seed"',
        f'DROP TABLE "{s}"."seed"',
        f'CREATE TABLE "{s}"."seed" (other varchar)',
    ):
        adapter.fetch(statement)
    with pytest.raises(Exception, match="id"):
        adapter.fetch(f'SELECT * FROM "{s}"."ext"')
    code, block = _run(
        "drop_dependents", PROD_SCHEMA=s, TABLE_NAME="seed", DROP_DEPENDENTS_OBJECTS=json.dumps([f"{s}.ext"]),
    )
    assert code == 0 and [d["name"] for d in block["dropped"]] == ["ext"]
    assert _views_in(adapter, s) == []


def test_tables_exist_answers_a_table_and_a_view_present_and_a_missing_table_not(lake, lake_env, monkeypatch):
    for key, value in lake_env.items():
        monkeypatch.setenv(key, value)
    adapter, s = lake
    adapter.fetch(f'CREATE TABLE "{s}"."fx_rates" (id integer)')
    adapter.fetch(f'CREATE VIEW "{s}"."fx_rates_v" AS SELECT id FROM "{s}"."fx_rates"')
    code, block = _run("tables_exist", TABLES=json.dumps([f"{s}.fx_rates", f"{s}.fx_rates_v", f"{s}.fx_rates_latest"]))
    assert code == 0 and block["status"] == "success"
    assert block["tables"] == [
        {"schema": s, "name": "fx_rates", "present": True},
        {"schema": s, "name": "fx_rates_v", "present": True},
        {"schema": s, "name": "fx_rates_latest", "present": False},
    ]


def test_tables_exist_fails_when_the_catalog_cannot_be_reached(refusing_catalog):
    code, block = _run("tables_exist", TABLES=json.dumps(["analytics.fx_rates"]))
    assert code == 1 and block["reason"] == "warehouse_unreachable" and block["tables"] == []


def _empty_run(op: str, **env: str) -> tuple[int, dict]:
    out = io.StringIO()
    run = {
        "write_empty_sql": empty_run.run_write_empty_sql,
        "copy_if_exists": empty_run.run_copy_if_exists,
        "read_columns": empty_run.run_read_columns,
    }[op]
    with contextlib.redirect_stdout(out):
        code = run({**os.environ, **env}, discover=lambda: ("duckdb", DuckDBAdapter))
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def test_the_steps_around_a_teams_own_dbt_give_the_columns_of_production_and_no_row(lake, lake_env, monkeypatch, tmp_path, request):
    """The table the written SQL creates has the columns the node's own SQL gives production, and no row."""
    for key, value in lake_env.items():
        monkeypatch.setenv(key, value)
    adapter, prod = lake
    candidate, execute = f"_candidate_{prod}", adapter.fetch
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: adapter.drop_schema(candidate))
    execute(f'CREATE TABLE "{prod}"."orders" (id bigint, country varchar, amount decimal(10,2))')
    execute(f"INSERT INTO \"{prod}\".\"orders\" VALUES (1, 'IT', 9.50)")
    sql = (
        f'with o as (select * from "{prod}"."orders") '
        "select id, country, cast(amount as decimal(12,3)) as amount, 'x' as mark from o "
        "union all select id, country, amount, 'yy' from o order by id"
    )
    execute(f'CREATE TABLE "{prod}"."report" AS {sql}')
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
    execute(f'CREATE TABLE "{candidate}"."report" AS ' + (tmp_path / "empty.sql").read_text(encoding="utf-8"))
    assert adapter.has_rows(prod, "report") and not adapter.has_rows(candidate, "report")
    code, block = _empty_run("read_columns", DBT_TARGET_SCHEMA=candidate, TABLE_NAME="report")
    assert code == 0
    assert block["columns"] == [
        {"name": c.name, "data_type": c.data_type, "nullable": c.nullable} for c in adapter.table_columns(prod, "report")
    ]

def test_read_columns_compares_the_table_of_a_contract_with_the_columns_its_sql_gives(
    lake, lake_env, monkeypatch, tmp_path, request
):
    """dbt creates the table with its contract's types, and loads the rows of the SQL into it."""
    for key, value in lake_env.items():
        monkeypatch.setenv(key, value)
    adapter, prod = lake
    candidate, execute = f"_candidate_{prod}", adapter.fetch
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: adapter.drop_schema(candidate))
    (tmp_path / "compiled.sql").write_text(
        "select cast(1 as decimal(12,2)) as amount, sum(o.amount) as total, sum(o.amount) as largest, 'IT' as country "
        "from (values (cast(9.5 as decimal(10,2)))) as o(amount)",
        encoding="utf-8",
    )
    node = {"DBT_TARGET_SCHEMA": candidate, "TABLE_NAME": "report", "EMPTY_SQL_PATH": str(tmp_path / "empty.sql")}
    code, _ = _empty_run(
        "write_empty_sql", CANDIDATE_TABLES="[]", CANDIDATE_SQL_PATH=str(tmp_path / "compiled.sql"), **node
    )
    assert code == 0
    others = "total decimal(7,2), largest decimal(38,2), country varchar"
    warnings = [
        "report.total: the SQL gives a number with no size, the contract allows decimal(7,2). "
        "Write decimal(38,2) in the contract."
    ]

    execute(f'CREATE TABLE "{candidate}"."report" (amount decimal(12,2), {others})')
    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["status"] == "success"
    assert block["warnings"] == warnings

    execute(f'DROP TABLE "{candidate}"."report"')
    execute(f'CREATE TABLE "{candidate}"."report" (amount decimal(5,2), {others})')
    code, block = _empty_run("read_columns", **node)
    assert code == 1 and block["reason"] == "contract_too_small"
    assert block["message"] == (
        "report.amount: the SQL gives decimal(12,2), the contract allows decimal(5,2). Make the contract decimal(12,2)."
    )
    assert block["warnings"] == warnings


def test_read_columns_names_each_column_that_differs_from_productions_table(lake, lake_env, monkeypatch, request):
    """Every kind of change, in a table with a row; the other order of the columns is none."""
    for key, value in lake_env.items():
        monkeypatch.setenv(key, value)
    adapter, prod = lake
    candidate, execute = f"_candidate_{prod}", adapter.fetch
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: adapter.drop_schema(candidate))
    execute(
        f'CREATE TABLE "{prod}"."payments" ('
        "code varchar, label varchar, amount decimal(5,2), ratio decimal(5,2), n integer, "
        "rate real, small decimal(12,2), kind integer, day date, gone integer"
        ")"
    )
    execute(f"INSERT INTO \"{prod}\".\"payments\" VALUES ('IT', 'a label', 1.50, 2.50, 7, 0.5, 9.99, 3, date '2026-10-08', 1)")
    execute(
        f'CREATE TABLE "{candidate}"."payments" ('
        "fresh decimal(12,2), day date, kind varchar, small decimal(5,2), rate double, n bigint, "
        "ratio decimal(14,4), amount decimal(12,2), label varchar, code varchar"
        ")"
    )
    node = {"DBT_TARGET_SCHEMA": candidate, "PROD_SCHEMA": prod, "TABLE_NAME": "payments", "CANDIDATE_TABLES": "[]"}

    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["status"] == "success" and block["warnings"] == []
    changes = sorted(tuple(change.values()) for change in block["column_changes"])
    assert changes == sorted([
        ("amount", "wider", "decimal(5,2)", "decimal(12,2)", True),
        ("ratio", "wider", "decimal(5,2)", "decimal(14,4)", True),
        ("n", "wider", "integer", "bigint", True),
        ("rate", "wider", "float", "double", True),
        ("small", "smaller", "decimal(12,2)", "decimal(5,2)", False),
        ("kind", "retyped", "integer", "varchar", False),
        ("fresh", "added", "", "decimal(12,2)", False),
        ("gone", "removed", "integer", "", False),
    ])

    # No change when production has no table of the name, a view of it, or a table with the same columns.
    execute(f'DROP TABLE "{prod}"."payments"')
    assert _empty_run("read_columns", **node)[1]["column_changes"] == []
    execute(f'CREATE VIEW "{prod}"."payments" AS SELECT 1 AS id')
    assert _empty_run("read_columns", **node)[1]["column_changes"] == []
    execute(f'DROP VIEW "{prod}"."payments"')
    execute(f'CREATE TABLE "{prod}"."payments" AS SELECT * FROM "{candidate}"."payments"')
    assert _empty_run("read_columns", **node)[1]["column_changes"] == []


def test_read_columns_knows_the_name_duckdb_gives_a_column_with_no_alias(lake, lake_env, monkeypatch, tmp_path, request):
    """DuckDB names it after its expression, which holds the schema of each table: here the candidate one."""
    for key, value in lake_env.items():
        monkeypatch.setenv(key, value)
    adapter, prod = lake
    candidate, execute = f"_candidate_{prod}", adapter.fetch
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: adapter.drop_schema(candidate))
    for schema in (prod, candidate):
        execute(f'CREATE TABLE "{schema}"."Orders" (id bigint)')
    # continuo lists the table in lower case, whatever the letter case it has
    sql = f'select max("lake"."{prod}"."Orders".id) from "lake"."{prod}"."Orders"'
    execute(f'CREATE TABLE "{prod}"."last_order" AS {sql}')
    assert [column.name for column in adapter.table_columns(prod, "last_order")] == [f"max(lake.{prod}.Orders.id)"]
    (tmp_path / "compiled.sql").write_text(sql, encoding="utf-8")
    node = {
        "DBT_TARGET_SCHEMA": candidate, "PROD_SCHEMA": prod, "TABLE_NAME": "last_order",
        "CANDIDATE_TABLES": json.dumps([[prod, "orders"]]), "EMPTY_SQL_PATH": str(tmp_path / "empty.sql"),
    }
    code, _ = _empty_run("write_empty_sql", CANDIDATE_SQL_PATH=str(tmp_path / "compiled.sql"), **node)
    assert code == 0
    execute(f'CREATE TABLE "{candidate}"."last_order" AS ' + (tmp_path / "empty.sql").read_text(encoding="utf-8"))

    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["column_changes"] == []
    assert [column["name"] for column in block["columns"]] == [f"max(lake.{candidate}.Orders.id)"]
