"""The engine-contract conformance suite against postgres:16 (tests/smoke/postgres-stack).

Run the stack first:
    docker compose -f tests/smoke/postgres-stack/docker-compose.yml up -d --wait
"""
import datetime
import os
import uuid

import psycopg2
import pytest

from continuo_engine_contract.testing.conformance import (
    ARROW,
    COLUMNS,
    FX_COLUMNS,
    NAMES,
    TYPE_CHANGES,
    AppendConformance,
    CheckBindsConformance,
    ConformanceBase,
    DependentsConformance,
    EmptyBuildConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    StartupConformance,
    TypeChange,
    TypeComparisonConformance,
    UpsertConformance,
    table_of,
)
from continuo_postgres_adapter.adapter import PostgresAdapter

pytestmark = pytest.mark.integration

PG = dict(
    host="localhost",
    port=os.environ.get("VR_IT_PG_PORT", "15499"),
    dbname="warehouse",
    user="continuo",
    password="continuo",
)


@pytest.fixture
def adapter():
    connected = PostgresAdapter(psycopg2.connect(**PG))
    yield connected
    connected.close()


@pytest.fixture
def schema(adapter):
    name = f"conf_{uuid.uuid4().hex[:10]}"
    yield name
    adapter.drop_schema(name)


@pytest.fixture
def warehouse_address():
    return "127.0.0.1", int(PG["port"])


@pytest.fixture
def adapter_from_env(monkeypatch):
    def build(host, port):
        monkeypatch.setenv("POSTGRES_HOST", host)
        monkeypatch.setenv("POSTGRES_PORT", str(port))
        monkeypatch.setenv("POSTGRES_DB", PG["dbname"])
        monkeypatch.setenv("POSTGRES_USER", PG["user"])
        monkeypatch.setenv("POSTGRES_PASSWORD", PG["password"])
        return PostgresAdapter.from_env()

    return build


class TestPostgresStartup(StartupConformance):
    pass


class TestPostgresEmptyBuild(EmptyBuildConformance):
    pass


class TestPostgresCheckBinds(CheckBindsConformance):
    pass


class TestPostgresQueryTiming(QueryTimingConformance):
    pass


class TestPostgresIntrospection(IntrospectionConformance):
    pass


class TestPostgresTypeComparison(TypeComparisonConformance):
    def storage_of(self, adapter, schema, table):
        """postgres writes every row of a changed table into a new file."""
        return adapter.fetch(f"SELECT pg_relation_filenode('\"{schema}\".\"{table}\"') AS node").to_pylist()

    @pytest.mark.parametrize("name", TYPE_CHANGES)
    def test_it_says_in_place_for_exactly_the_changes_postgres_makes_without_writing_the_rows_again(
        self, adapter, schema, name
    ):
        in_place = {
            "a longer text", "a text that loses its size", "a larger number", "a number of more than 18 digits",
        }
        assert self.need_of(adapter, schema, TYPE_CHANGES[name]) == ("in place" if name in in_place else "a new table")
        assert self.done_in_place(adapter, schema, TYPE_CHANGES[name]) is (name in in_place)

    @pytest.mark.parametrize(("change", "in_place"), [
        (TypeChange("NUMERIC(5,2)", "NUMERIC", "999.99", "9999999999.9999"), True),
        (TypeChange("VARCHAR(2)", "TEXT", "'ab'", "'abcdefghij'"), True),
        (TypeChange("NUMERIC", "NUMERIC(12,2)", "1.50"), False),
        (TypeChange("CHAR(2)", "CHAR(10)", "'ab'", "'abcdefghij'"), False),  # stored with its blanks
        (TypeChange("CHAR(2)", "VARCHAR(10)", "'ab'", "'abcdefghij'"), False),
        (TypeChange("TIMESTAMP(3)", "TIMESTAMP(6)", "'2026-10-08 10:00:00.123'"), False),  # not compared
    ], ids=lambda value: f"{value.old} to {value.new}" if isinstance(value, TypeChange) else None)
    def test_the_changes_only_postgres_knows(self, adapter, schema, change, in_place):
        assert self.need_of(adapter, schema, change) == ("in place" if in_place else "a new table")
        if in_place:
            assert self.done_in_place(adapter, schema, change)

    @pytest.mark.parametrize("name", ["BPCHAR", "CHAR(3)", "TEXT", "NAME", "SMALLINT", "NUMERIC(3,-2)"])
    def test_the_short_names_only_postgres_has(self, adapter, schema, name):
        self.expect_the_short_name_taken(adapter, schema, name)

    def test_a_text_with_a_collation_of_its_own_gets_no_new_size_in_place(self, adapter, schema):
        """The ALTER TABLE gives a text the collation of its type, and then the column compares and sorts otherwise."""
        adapter.ensure_schema(schema)
        adapter.fetch(f'CREATE COLLATION "{schema}"."any_case" (provider = icu, locale = \'und-u-ks-level2\', deterministic = false)')
        adapter.fetch(f'CREATE TABLE "{schema}"."codes" (code varchar(2) COLLATE "{schema}"."any_case", other varchar(2))')
        adapter.fetch(f"INSERT INTO \"{schema}\".\"codes\" VALUES ('AB', 'AB')")
        longer = {name: ("character varying(2)", "character varying(10)") for name in ("code", "other")}
        assert adapter.changes_in_place(schema, "codes", longer) == {"other"}
        assert self.count_equal(adapter, schema, "codes", "code", "'ab'") == [1, 1]
        self.change_type(adapter, schema, "codes", "code", "varchar(10)")
        assert self.count_equal(adapter, schema, "codes", "code", "'ab'") == [0, 0]

    def test_a_column_that_the_table_is_partitioned_by_gets_no_new_type_in_place(self, adapter, schema):
        adapter.ensure_schema(schema)
        adapter.fetch(f'CREATE TABLE "{schema}"."sales" (country varchar(2), note varchar(2)) PARTITION BY LIST (country)')
        longer = {name: ("character varying(2)", "character varying(10)") for name in ("country", "note")}
        assert adapter.changes_in_place(schema, "sales", longer) == {"note"}
        self.change_type(adapter, schema, "sales", "note", "varchar(10)")
        with pytest.raises(Exception, match="partition key"):
            self.change_type(adapter, schema, "sales", "country", "varchar(10)")

    def test_a_materialized_view_has_a_kind_of_its_own(self, adapter, schema):
        adapter.ensure_schema(schema)
        adapter.fetch(f'CREATE MATERIALIZED VIEW "{schema}"."stored" AS SELECT 1 AS id')
        assert adapter.relation_kind(schema, "stored") == "materialized_view"
        assert [column.name for column in adapter.table_columns(schema, "stored")] == ["id"]


class TestPostgresLoad(LoadConformance):
    pass


class TestPostgresAppend(AppendConformance):
    pass


class TestPostgresUpsert(UpsertConformance):
    pass


class TestPostgresDependents(DependentsConformance):
    pass


def _primary_key_columns(schema: str, table: str) -> list[str]:
    conn = psycopg2.connect(**PG)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT kcu.column_name FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON kcu.constraint_name = tc.constraint_name "
                "AND kcu.table_schema = tc.table_schema AND kcu.table_name = tc.table_name "
                "WHERE tc.table_schema = %s AND tc.table_name = %s "
                "AND tc.constraint_type = 'PRIMARY KEY' ORDER BY kcu.ordinal_position",
                (schema, table),
            )
            return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


def test_ensure_table_with_a_primary_key_creates_an_enforced_constraint(adapter, schema):
    """Review Focus 4: the key exists as soon as the first run created the table."""
    adapter.ensure_table(schema, "keyed", FX_COLUMNS, config={}, primary_key=["rate_date", "base"])
    assert _primary_key_columns(schema, "keyed") == ["rate_date", "base"]
    conn = psycopg2.connect(**PG)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            insert = f'INSERT INTO "{schema}"."keyed" VALUES (%s, %s, %s)'
            cur.execute(insert, (datetime.date(2026, 10, 8), "EUR", None))
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cur.execute(insert, (datetime.date(2026, 10, 8), "EUR", None))
    finally:
        conn.close()


def test_upsert_into_a_table_without_its_primary_key_fails_and_writes_nothing(adapter, schema):
    """ON CONFLICT needs the constraint; postgres refuses instead of collecting duplicates."""
    adapter.ensure_table(schema, "unkeyed", COLUMNS, config={})
    adapter.append(schema, "unkeyed", table_of(ARROW, [(1, "a", 10)]))
    with pytest.raises(psycopg2.errors.InvalidColumnReference):
        adapter.upsert(schema, "unkeyed", table_of(ARROW, [(1, "b", 20)]), ["id"])
    ConformanceBase().expect_rows(adapter, schema, "unkeyed", NAMES, [(1, "a", 10)])
