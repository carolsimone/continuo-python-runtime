"""The rewrite a validation pod applies to a node's compiled SQL before it runs it.

dbt compiles a node against the production schemas. The release check builds the
node's upstreams, empty, in the release's candidate schema first, and the rewrite
points each listed upstream at that candidate schema, so the node is checked
against the candidate versions and not against production's. Every other character
is the team's: the check runs the text production runs.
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
        'select o.order_id, c.region from "_candidate_r42"."stg_orders" o '
        'join "_candidate_r42"."dim_customers" c using (customer_id)'
    )


def test_a_table_the_list_does_not_name_keeps_its_schema() -> None:
    sql = "select e.id from raw.events e join analytics.stg_orders o on o.id = e.id"
    out = move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")
    assert out == 'select e.id from raw.events e join "_candidate_r42".stg_orders o on o.id = e.id'


def test_the_list_matches_a_table_whatever_the_case_of_its_name() -> None:
    sql = 'select * from "Analytics"."Stg_Orders"'
    out = move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")
    assert out == 'select * from "_candidate_r42"."Stg_Orders"'


@pytest.mark.parametrize(
    ("engine", "sql"),
    [
        # decimal(3,2) as the team writes it, decimal(38,0) when sqlglot prints it.
        ("trino", "select decimal '1.10' as price from {}.orders"),
        # Each of these gives a column with no alias another name when it is printed.
        ("postgres", "select now() from {}.orders"),
        ("postgres", "select mod(x, 3) from {}.orders"),
        ("postgres", "select substr(code, 1, 2) from {}.orders"),
        ("duckdb", "select mod(x, 3) from {}.orders"),
        # Postgres has no such function: printed as a case, it would pass.
        ("postgres", "select if(x = 1, 2, 3) from {}.orders"),
        ("postgres", "select id from {}.orders ;\n"),
    ],
)
def test_what_the_sql_computes_stays_as_the_team_wrote_it(engine: str, sql: str) -> None:
    out = move_to_candidate_schema(sql.format("analytics"), [("analytics", "orders")], CANDIDATE, engine=engine)
    assert out == sql.format('"_candidate_r42"')


@pytest.mark.parametrize("engine", ["postgres", "trino", "duckdb"])
def test_only_the_name_changes_beside_other_characters_line_ends_comments_and_strings(engine: str) -> None:
    sql = (
        "-- analytics.orders 🎉\r\nselect\t'Zürich 🚀 analytics.orders' as s, \"città\"\r\n"
        "from /* analytics.orders */ {}.orders o\r\n\r\nwhere s <> 'è' -- analytics.orders"
    )
    out = move_to_candidate_schema(sql.format("analytics"), [("analytics", "orders")], CANDIDATE, engine=engine)
    assert out == sql.format('"_candidate_r42"')


def test_a_table_read_twice_is_moved_twice() -> None:
    sql = "select id from {0}.orders union all select id from {0}.orders where id in (select max(id) from {0}.orders)"
    out = move_to_candidate_schema(sql.format("analytics"), [("analytics", "orders")], CANDIDATE, engine="postgres")
    assert out == sql.format('"_candidate_r42"')


@pytest.mark.parametrize(
    ("engine", "schema", "sql"),
    [
        # What {{ ref('orders') }}.id compiles to.
        ("postgres", '"analytics"', 'select "db".{0}."orders".id from "db".{0}."orders" where "db".{0}."orders".x > 1 order by "db".{0}."orders".x'),
        ("duckdb", '"analytics"', 'select "lake".{0}."orders".id from "lake".{0}."orders"'),
        ("trino", '"analytics"', 'select "warehouse".{0}."orders".* from "warehouse".{0}."orders"'),
        ("postgres", "analytics", "select {0}.orders.*, count(*) over (partition by {0}.orders.x) from {0}.orders"),
        ("postgres", "analytics", "select o.id from raw.o o join {0}.orders on {0}.orders.id = o.id group by o.id having max({0}.orders.x) > 1"),
        ("postgres", "Analytics", "select (select max({0}.orders.x)) from {0}.orders"),
        # A field of a row column, with and without the catalog.
        ("trino", "analytics", "select {0}.orders.address.city from {0}.orders"),
        ("trino", "analytics", "select warehouse.{0}.orders.address.city from warehouse.{0}.orders"),
        # Read by a query around the column's own.
        ("postgres", "analytics", "select 1 from {0}.orders where exists (select 1 from raw.o where o.id = {0}.orders.id)"),
        ("trino", "analytics", "select (with c as (select {0}.orders.id as i) select i from c) from {0}.orders"),
        # In the ORDER BY of a query in brackets, and of a union.
        ("postgres", "analytics", "(select id from {0}.orders) order by {0}.orders.id"),
        ("postgres", "analytics", "select * from (((select id from {0}.orders)) order by {0}.orders.id) x"),
        ("duckdb", "analytics", "select id from {0}.orders union all select id from raw.o order by {0}.orders.id"),
    ],
)
def test_a_column_written_with_its_table_is_read_from_the_candidate_schema_too(engine: str, schema: str, sql: str) -> None:
    out = move_to_candidate_schema(sql.format(schema), [("analytics", "orders")], CANDIDATE, engine=engine)
    assert out == sql.format('"_candidate_r42"')


@pytest.mark.parametrize("engine", ["postgres", "trino", "duckdb"])
def test_a_relation_with_the_schemas_name_does_not_keep_a_column_of_the_table(engine: str) -> None:
    # Every engine reads analytics.orders.id as the column of the table then.
    sql = "with analytics as (select 1 as a) select {0}.orders.id, analytics.a from {0}.orders cross join analytics"
    out = move_to_candidate_schema(sql.format("analytics"), [("analytics", "orders")], CANDIDATE, engine=engine)
    assert out == sql.format('"_candidate_r42"')


@pytest.mark.parametrize(
    ("engine", "sql"),
    [
        # The table has an alias, so only the alias names it.
        ("trino", "with analytics as (select r as orders from raw.t) select analytics.orders.id from {0}.orders o cross join analytics"),
        ("duckdb", "select analytics.orders.id from {0}.orders analytics"),
        # Another query than the column's reads the table: a CTE, a subquery, the other side of a union.
        ("trino", "with analytics as (select r as orders from {0}.orders) select analytics.orders.id from analytics"),
        ("duckdb", "select analytics.orders.id from (select r as orders from {0}.orders) analytics"),
        ("trino", "select analytics.orders.id, (select max(id) from {0}.orders) from raw.t analytics"),
        ("trino", "select analytics.orders.id from raw.t analytics union all select id from {0}.orders"),
        # The query that a CTE belongs to reads the table, which the CTE does not see.
        ("trino", "with c as (select analytics.orders.id from raw.t analytics) select c.id from c cross join {0}.orders"),
    ],
)
def test_a_field_of_a_relation_with_the_schemas_name_stays_where_the_table_has_no_such_name(engine: str, sql: str) -> None:
    out = move_to_candidate_schema(sql.format("analytics"), [("analytics", "orders")], CANDIDATE, engine=engine)
    assert out == sql.format('"_candidate_r42"')


@pytest.mark.parametrize(
    ("engine", "sql"),
    [
        # A field of a row column of the relation named analytics: no table analytics.orders is read.
        ("trino", "select analytics.orders.id from (select r as orders from raw.t) analytics"),
        ("duckdb", "select analytics.orders.id from (select {'id': 7} as orders) analytics"),
        # A column of a table that is not on the list.
        ("postgres", "select raw.events.id from raw.events"),
        ("trino", "select system.analytics.orders.id from system.analytics.orders"),
    ],
)
def test_a_column_of_anything_else_is_never_moved(engine: str, sql: str) -> None:
    assert move_to_candidate_schema(sql, [("analytics", "orders")], CANDIDATE, engine=engine) == sql


def test_a_column_of_trinos_system_catalog_stays_beside_one_of_the_moved_table() -> None:
    sql = "select system.runtime.nodes.id, warehouse.{0}.nodes.id from system.runtime.nodes, warehouse.{0}.nodes"
    out = move_to_candidate_schema(sql.format("runtime"), [("runtime", "nodes")], CANDIDATE, engine="trino")
    assert out == sql.format('"_candidate_r42"')


def test_a_name_with_no_schema_is_never_moved() -> None:
    sql = "with stg_orders as (select 1 as id) select * from stg_orders"
    out = move_to_candidate_schema(sql, [("analytics", "stg_orders")], CANDIDATE, engine="postgres")
    assert out == sql


def test_a_read_in_trinos_system_catalog_is_never_moved() -> None:
    # The release builds warehouse.runtime.nodes. Trino's own system.runtime.nodes
    # has the same schema and table name, and has no candidate version.
    sql = "select * from system.runtime.nodes s, warehouse.runtime.nodes w"
    out = move_to_candidate_schema(sql, [("runtime", "nodes")], CANDIDATE, engine="trino")
    assert out == 'select * from system.runtime.nodes s, warehouse."_candidate_r42".nodes w'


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
    assert out == sql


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


@pytest.mark.parametrize(
    ("engine", "sql", "table", "named"),
    [
        # sqlglot gives a schema named true or null no position in a column.
        ("postgres", 'select db.true.orders.id from db."true".orders', ("true", "orders"), "true.orders"),
        # sqlglot reads the string as a name. No engine does, so production refuses it.
        ("postgres", "select * from 'analytics'.orders", ("analytics", "orders"), "analytics.orders"),
        ("trino", "select * from 'analytics'.orders", ("analytics", "orders"), "analytics.orders"),
        ("duckdb", "select * from 'analytics'.orders", ("analytics", "orders"), "analytics.orders"),
    ],
)
def test_a_name_the_sql_does_not_hold_as_a_name_is_refused_with_its_table(
    engine: str, sql: str, table: tuple[str, str], named: str
) -> None:
    with pytest.raises(CandidateSqlRefused) as refused:
        move_to_candidate_schema(sql, [table], CANDIDATE, engine=engine)
    assert str(refused.value) == (
        f"cannot read {named} from the candidate schema: the name of its schema was not found in the SQL. "
        "Write it as a plain name or in double quotes"
    )


@pytest.mark.parametrize("schema", ['"Ana""lytics"', 'U&"Ana""lytics"'])
def test_a_quoted_name_is_moved_with_its_quotes(schema: str) -> None:
    sql = "select {0}.orders.id from {0}.orders"
    out = move_to_candidate_schema(sql.format(schema), [('ana"lytics', "orders")], CANDIDATE, engine="postgres")
    assert out == sql.format('"_candidate_r42"')


def test_an_engine_with_no_rewrite_rules_is_refused() -> None:
    with pytest.raises(CandidateSqlRefused, match="snowflake"):
        move_to_candidate_schema("select 1", [], CANDIDATE, engine="snowflake")
