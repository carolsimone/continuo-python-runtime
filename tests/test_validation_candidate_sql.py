"""The rewrite a validation pod applies to a node's compiled SQL before it runs it.

dbt compiles a node against the production schemas. The release check builds the
node's upstreams, empty, in the release's candidate schema first, and the rewrite
points each listed upstream at that candidate schema, so the node is checked
against the candidate versions and never reads production.
"""
import pytest

from continuo_python_runtime.validation.candidate_sql import (
    CandidateSqlRefused,
    move_to_candidate_schema,
)

CANDIDATE = "_candidate_r42"


def test_each_listed_upstream_is_read_from_the_candidate_schema() -> None:
    sql = (
        'select o.order_id, c.region from "analytics"."stg_orders" o '
        'join "analytics"."dim_customers" c using (customer_id)'
    )
    out = move_to_candidate_schema(
        sql, [("analytics", "stg_orders"), ("analytics", "dim_customers")], CANDIDATE, engine="postgres"
    )
    assert out == (
        'SELECT o.order_id, c.region FROM "_candidate_r42"."stg_orders" AS o '
        'JOIN "_candidate_r42"."dim_customers" AS c USING (customer_id)'
    )


def test_a_table_the_list_does_not_name_keeps_its_schema() -> None:
    sql = "select e.id from raw.events e join analytics.stg_orders o on o.id = e.id"
    out = move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")
    assert out == (
        'SELECT e.id FROM raw.events AS e JOIN "_candidate_r42".stg_orders AS o ON o.id = e.id'
    )


def test_the_list_matches_a_table_whatever_the_case_of_its_name() -> None:
    sql = 'select * from "Analytics"."Stg_Orders"'
    out = move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")
    assert out == 'SELECT * FROM "_candidate_r42"."Stg_Orders"'


def test_a_name_with_no_schema_is_never_moved() -> None:
    sql = "with stg_orders as (select 1 as id) select * from stg_orders"
    out = move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")
    assert out == "WITH stg_orders AS (SELECT 1 AS id) SELECT * FROM stg_orders"


def test_a_read_in_trinos_system_catalog_is_never_moved() -> None:
    # The release builds warehouse.runtime.nodes. Trino's own system.runtime.nodes
    # has the same schema and table name, and has no candidate version.
    sql = "select * from system.runtime.nodes s, warehouse.runtime.nodes w"
    out = move_to_candidate_schema(sql, [("runtime", "nodes")], CANDIDATE, engine="trino")
    assert out == 'SELECT * FROM system.runtime.nodes AS s, warehouse."_candidate_r42".nodes AS w'


@pytest.mark.parametrize(
    ("engine", "sql", "table"),
    [
        ("postgres", "select * from information_schema.tables", ("information_schema", "tables")),
        ("postgres", "select * from pg_catalog.pg_class", ("pg_catalog", "pg_class")),
        ("trino", "select * from information_schema.tables", ("information_schema", "tables")),
        ("duckdb", "select * from pg_catalog.pg_class", ("pg_catalog", "pg_class")),
        ("duckdb", "select * from system.main.duckdb_tables", ("main", "duckdb_tables")),
    ],
)
def test_a_read_of_the_engines_own_schema_is_never_moved(engine: str, sql: str, table: tuple[str, str]) -> None:
    out = move_to_candidate_schema(sql, [table], CANDIDATE, engine=engine)
    assert CANDIDATE not in out


@pytest.mark.parametrize(
    "sql",
    [
        "select 1; select 2",
        "delete from analytics.stg_orders",
        "create table analytics.x as select 1",
        "with x as (delete from analytics.stg_orders returning *) select * from x",
        "select * into analytics.copy from analytics.stg_orders",
        "select from from",
        "",
    ],
)
def test_anything_but_one_read_query_is_refused(sql: str) -> None:
    with pytest.raises(CandidateSqlRefused):
        move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")


def test_an_engine_with_no_rewrite_rules_is_refused() -> None:
    with pytest.raises(CandidateSqlRefused, match="snowflake"):
        move_to_candidate_schema("select 1", [], CANDIDATE, engine="snowflake")
