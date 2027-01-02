"""The engine-contract conformance suite against postgres:16 (tests/smoke/postgres-stack).

Run the stack first:
    docker compose -f tests/smoke/postgres-stack/docker-compose.yml up -d --wait
"""
import datetime
import os
import uuid

import psycopg2
import pyarrow as pa
import pytest

from continuo_engine_contract.testing.conformance import (
    ARROW,
    COLUMNS,
    FX_COLUMNS,
    NAMES,
    AppendConformance,
    CheckBindsConformance,
    ConformanceBase,
    DependentsConformance,
    EmptyBuildConformance,
    EmptyReadsConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    StartupConformance,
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


class TestPostgresEmptyReads(EmptyReadsConformance):
    @pytest.mark.parametrize("value, expected", [
        ("1::numeric(10,2) * 2", pa.null()),  # a calculated number has no size, which means no limit
        ("1::numeric(1000,2)", pa.null()),
        ("gen_random_uuid()", pa.null()),
        ("'{}'::jsonb", pa.null()),
        ("ARRAY[1, 2]", pa.null()),
        ("1::smallint", pa.int16()),
        ("1::real", pa.float32()),
        ("now()", pa.timestamp("us", tz="UTC")),
        ("'x'::information_schema.sql_identifier", pa.string()),  # a domain is the type it is made of
    ])
    def test_a_type_of_postgres_alone(self, adapter, value, expected):
        assert adapter.fetch_empty(f"SELECT {value} AS c").schema.field("c").type == expected

    def test_a_column_that_rounds_to_hundreds_has_no_arrow_type(self, adapter, schema):
        adapter.ensure_schema(schema)
        with adapter._conn.cursor() as cur:
            cur.execute(f'CREATE TABLE "{schema}".rounded (c numeric(3,-2))')
        assert adapter.fetch_empty(f'SELECT c FROM "{schema}".rounded').schema.field("c").type == pa.null()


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
