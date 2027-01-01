"""``dependents_check``, ``drop_dependents``, ``probe_views``, ``tables_exist`` and the empty-run ops against Trino + Iceberg (tests/smoke/trino-stack).

Run the stack first:
    docker compose -f tests/smoke/trino-stack/docker-compose.yml up -d --wait

Every fixture creates uniquely named schemas and drops them in teardown, whether
the test passed or not.
"""
import contextlib
import io
import json
import os
import uuid
from collections.abc import Iterator

import pytest

from continuo_engine_contract import result
from continuo_python_runtime.validation import dependents_check, drop_dependents, empty_run, probe_views, tables_exist
from continuo_trino_adapter.adapter import TrinoAdapter

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def trino_env(monkeypatch):
    monkeypatch.setenv("TRINO_HOST", "localhost")
    monkeypatch.setenv("TRINO_PORT", os.environ.get("VR_IT_TRINO_PORT", "18080"))
    monkeypatch.setenv("TRINO_USER", "continuo")
    monkeypatch.setenv("TRINO_CATALOG", "iceberg")
    monkeypatch.setenv("TRINO_HTTP_SCHEME", "http")
    monkeypatch.delenv("TRINO_PASSWORD", raising=False)


@pytest.fixture
def warehouse(trino_env) -> Iterator[tuple[TrinoAdapter, str, str]]:
    """A connected adapter and two fresh schemas, ``s`` and ``other``."""
    adapter = TrinoAdapter.from_env()
    suffix = uuid.uuid4().hex[:10]
    s, other = f"pf_{suffix}", f"pfo_{suffix}"
    try:
        adapter.ensure_schema(s)
        adapter.ensure_schema(other)
        yield adapter, s, other
    finally:
        try:
            adapter.drop_schema(s)
            adapter.drop_schema(other)
        finally:
            adapter.close()


def _run(op, **env):
    out = io.StringIO()
    run = {
        "dependents_check": dependents_check.run_dependents_check,
        "drop_dependents": drop_dependents.run_drop_dependents,
        "probe_views": probe_views.run_probe_views,
        "tables_exist": tables_exist.run_tables_exist,
    }[op]
    with contextlib.redirect_stdout(out):
        code = run({**os.environ, **env}, discover=lambda: ("trino", TrinoAdapter))
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def _view(adapter, schema, name, source_schema, source):
    adapter._execute(
        f'CREATE VIEW "iceberg"."{schema}"."{name}" AS SELECT "id" FROM "iceberg"."{source_schema}"."{source}"'
    )


def test_check_stops_on_an_external_view_on_a_continuo_view_until_it_is_acknowledged(warehouse):
    adapter, s, other = warehouse
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."seed" (id integer)')
    _view(adapter, s, "cv", s, "seed")
    _view(adapter, other, "ext", s, "cv")
    seed = dict(
        DEPENDENTS_CHECK_MODE="check", DEPENDENTS_CHECK_ENGINE_FAMILY="late_binding",
        PROD_SCHEMA=s, TABLE_NAME="seed", DEPENDENTS_CHECK_ALLOWED=json.dumps([f"{s}.cv"]),
    )
    code, block = _run("dependents_check", **seed)
    assert code == 1 and block["status"] == "error" and block["reason"] == "unowned_dependents"
    assert block["completeness"] == "best_effort" and block["checked"] is True
    assert block["drop_semantics"] == "late_binding"
    assert {(d["schema"], d["name"], d["depth"], d["allowed"]) for d in block["dependents"]} == {
        (s, "cv", 1, True), (other, "ext", 2, False),
    }
    assert f"{other}.ext (view)" in block["message"]

    code, block = _run("dependents_check", **seed, DEPENDENTS_CHECK_ACKNOWLEDGED=json.dumps([f"{other}.ext"]))
    assert code == 0 and block["status"] == "success" and "reason" not in block


def test_drop_dependents_drops_the_acknowledged_views_deepest_first_and_skips_the_rest(warehouse):
    adapter, s, other = warehouse
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."seed" (id integer)')
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."t2" (id integer)')
    _view(adapter, s, "cv", s, "seed")
    _view(adapter, other, "ext", s, "cv")
    _view(adapter, other, "unrelated", s, "t2")
    code, block = _run(
        "drop_dependents", PROD_SCHEMA=s, TABLE_NAME="seed",
        DROP_DEPENDENTS_OBJECTS=json.dumps([f"{other}.unrelated", f"{s}.cv", f"{other}.ext"]),
    )
    assert code == 0 and block["status"] == "success" and block["drop_semantics"] == "late_binding"
    assert [(d["schema"], d["name"], d["depth"]) for d in block["dropped"]] == [(other, "ext", 2), (s, "cv", 1)]
    assert block["skipped"] == [f"{other}.unrelated"] and block["failed"] == []
    views = adapter._execute(
        f"SELECT table_schema, table_name FROM \"iceberg\".information_schema.views "
        f"WHERE table_schema IN ('{s}', '{other}')"
    )
    assert [tuple(row) for row in views] == [(other, "unrelated")]


def test_a_schema_bound_release_on_trino_is_engine_mismatch(warehouse):
    _, s, _ = warehouse
    code, block = _run(
        "dependents_check", DEPENDENTS_CHECK_MODE="check", DEPENDENTS_CHECK_ENGINE_FAMILY="schema_bound",
        PROD_SCHEMA=s, TABLE_NAME="seed",
    )
    assert code == 1 and block["reason"] == "engine_mismatch" and block["checked"] is False


def test_probe_names_a_view_that_no_longer_binds(warehouse):
    adapter, s, _ = warehouse
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."seed" (id integer)')
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."t2" (id integer)')
    _view(adapter, s, "ok", s, "seed")
    _view(adapter, s, "broken", s, "t2")
    adapter._execute(f'DROP TABLE "iceberg"."{s}"."t2"')
    code, block = _run("probe_views", PROBE_VIEWS=json.dumps([f"{s}.ok", f"{s}.broken"]))
    assert code == 0 and block["status"] == "success" and block["checked"] is True
    assert [(v["name"], v["ok"]) for v in block["views"]] == [("ok", True), ("broken", False)]
    assert block["views"][1]["error"] and "\n" not in block["views"][1]["error"]
    assert block["message"] == f"1 of 2 views failed: {s}.broken"


def test_drop_dependents_drops_a_view_the_reload_broke(warehouse):
    """After a reload that changed the seed's columns, the view no longer binds and is still dropped."""
    adapter, s, other = warehouse
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."seed" (id integer)')
    _view(adapter, other, "ext", s, "seed")
    adapter._execute(f'DROP TABLE "iceberg"."{s}"."seed"')
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."seed" (other varchar)')
    with pytest.raises(Exception):
        adapter._execute(f'SELECT * FROM "iceberg"."{other}"."ext"')
    code, block = _run(
        "drop_dependents", PROD_SCHEMA=s, TABLE_NAME="seed", DROP_DEPENDENTS_OBJECTS=json.dumps([f"{other}.ext"]),
    )
    assert code == 0 and [(d["schema"], d["name"]) for d in block["dropped"]] == [(other, "ext")]
    views = adapter._execute(
        f"SELECT table_name FROM \"iceberg\".information_schema.views WHERE table_schema = '{other}'"
    )
    assert views == []


def test_tables_exist_answers_a_table_and_a_view_present_and_a_missing_table_not(warehouse):
    adapter, s, _ = warehouse
    adapter._execute(f'CREATE TABLE "iceberg"."{s}"."fx_rates" ("id" integer)')
    _view(adapter, s, "fx_rates_v", s, "fx_rates")
    code, block = _run("tables_exist", TABLES=json.dumps([f"{s}.fx_rates", f"{s}.fx_rates_v", f"{s}.fx_rates_latest"]))
    assert code == 0 and block["status"] == "success"
    assert block["tables"] == [
        {"schema": s, "name": "fx_rates", "present": True},
        {"schema": s, "name": "fx_rates_v", "present": True},
        {"schema": s, "name": "fx_rates_latest", "present": False},
    ]


def _empty_run(op: str, **env: str) -> tuple[int, dict]:
    out = io.StringIO()
    run = {
        "write_empty_sql": empty_run.run_write_empty_sql,
        "copy_if_exists": empty_run.run_copy_if_exists,
        "read_columns": empty_run.run_read_columns,
    }[op]
    with contextlib.redirect_stdout(out):
        code = run({**os.environ, **env}, discover=lambda: ("trino", TrinoAdapter))
    lines = out.getvalue().splitlines()
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return code, json.loads(lines[-2])


def _drop_schema(schema: str) -> None:
    adapter = TrinoAdapter.from_env()
    try:
        adapter.drop_schema(schema)
    finally:
        adapter.close()


def test_the_steps_around_a_teams_own_dbt_give_the_columns_of_production_and_no_row(warehouse, tmp_path, request):
    """The table the written SQL creates has the columns the node's own SQL gives production, and no row."""
    adapter, prod, _ = warehouse
    candidate, execute = f"_candidate_{prod}", adapter._execute
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: _drop_schema(candidate))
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

def test_read_columns_compares_the_table_of_a_contract_with_the_columns_its_sql_gives(warehouse, tmp_path, request):
    """dbt creates the table with its contract's types, and loads the rows of the SQL into it."""
    adapter, prod, _ = warehouse
    candidate, execute = f"_candidate_{prod}", adapter._execute
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: _drop_schema(candidate))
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


def test_read_columns_names_each_column_that_differs_from_productions_table(warehouse, request):
    """Every kind of change, in a table with a row; the other order of the columns is none."""
    adapter, prod, _ = warehouse
    candidate, execute = f"_candidate_{prod}", adapter._execute
    adapter.ensure_schema(candidate)
    request.addfinalizer(lambda: _drop_schema(candidate))
    execute(
        f'CREATE TABLE "{prod}"."payments" ('
        "code varchar, label varchar, amount decimal(5,2), ratio decimal(5,2), n integer, "
        "rate real, total decimal(12,2), small decimal(12,2), kind integer, day date, gone integer"
        ")"
    )
    execute(f"INSERT INTO \"{prod}\".\"payments\" VALUES ('IT', 'a label', 1.50, 2.50, 7, 0.5, 3.50, 9.99, 3, date '2026-10-08', 1)")
    execute(
        f'CREATE TABLE "{candidate}"."payments" ('
        "fresh decimal(12,2), day date, kind varchar, small decimal(5,2), total decimal(38,2), rate double, n bigint, "
        "ratio decimal(14,4), amount decimal(12,2), label varchar, code varchar"
        ")"
    )
    node = {"DBT_TARGET_SCHEMA": candidate, "PROD_SCHEMA": prod, "TABLE_NAME": "payments", "CANDIDATE_TABLES": "[]"}

    code, block = _empty_run("read_columns", **node)
    assert code == 0 and block["status"] == "success" and block["warnings"] == []
    changes = sorted(tuple(change.values()) for change in block["column_changes"])
    assert changes == sorted([
        ("amount", "wider", "decimal(5,2)", "decimal(12,2)", True),
        ("ratio", "wider", "decimal(5,2)", "decimal(14,4)", False),
        ("n", "wider", "integer", "bigint", True),
        ("rate", "wider", "real", "double", False),
        ("total", "wider", "decimal(12,2)", "decimal(38,2)", False),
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
