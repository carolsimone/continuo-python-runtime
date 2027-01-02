"""The engine-contract conformance suite against Trino + Iceberg (tests/smoke/trino-stack).

Run the stack first:
    docker compose -f tests/smoke/trino-stack/docker-compose.yml up -d --wait
"""
import os
import uuid

import pyarrow as pa
import pytest

import trino

from continuo_engine_contract.testing.conformance import (
    ARROW,
    COLUMNS,
    AppendConformance,
    CheckBindsConformance,
    ConformanceBase,
    DependentsConformance,
    DependentsRemovalConformance,
    EmptyBuildConformance,
    EmptyReadsConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    StartupConformance,
    UpsertConformance,
    bulk_rows,
    table_of,
)
from continuo_trino_adapter.adapter import TrinoAdapter

pytestmark = pytest.mark.integration


@pytest.fixture
def adapter():
    conn = trino.dbapi.connect(
        host="localhost",
        port=int(os.environ.get("VR_IT_TRINO_PORT", "18080")),
        user="continuo",
        catalog="iceberg",
        http_scheme="http",
    )
    connected = TrinoAdapter(conn, "iceberg")
    yield connected
    connected.close()


@pytest.fixture
def schema(adapter):
    name = f"conf_{uuid.uuid4().hex[:10]}"
    yield name
    adapter.drop_schema(name)


@pytest.fixture
def warehouse_address():
    return "127.0.0.1", int(os.environ.get("VR_IT_TRINO_PORT", "18080"))


@pytest.fixture
def adapter_from_env(monkeypatch):
    def build(host, port):
        monkeypatch.setenv("TRINO_HOST", host)
        monkeypatch.setenv("TRINO_PORT", str(port))
        monkeypatch.setenv("TRINO_USER", "continuo")
        monkeypatch.setenv("TRINO_CATALOG", "iceberg")
        monkeypatch.setenv("TRINO_HTTP_SCHEME", "http")
        monkeypatch.delenv("TRINO_PASSWORD", raising=False)
        return TrinoAdapter.from_env()

    return build


class TestTrinoStartup(StartupConformance):
    pass


class TestTrinoEmptyBuild(EmptyBuildConformance):
    pass


class TestTrinoCheckBinds(CheckBindsConformance):
    pass


class TestTrinoQueryTiming(QueryTimingConformance):
    pass


class TestTrinoIntrospection(IntrospectionConformance):
    pass


class TestTrinoEmptyReads(EmptyReadsConformance):
    @pytest.mark.parametrize("value, expected", [
        ("DECIMAL '99999999.99' * 2", pa.decimal128(20, 2)),
        ("uuid()", pa.null()),
        ("json '{}'", pa.null()),
        ("ARRAY[1, 2]", pa.null()),
        ("CAST(ROW(1, 'a') AS ROW(x integer, y varchar))", pa.null()),
        ("SMALLINT '1'", pa.int16()),
        ("REAL '1'", pa.float32()),
        ("TIMESTAMP '2026-01-01 10:00:00.123456 UTC'", pa.timestamp("us", tz="UTC")),
        ("'a fixed text'", pa.string()),
    ])
    def test_a_type_of_trino_alone(self, adapter, value, expected):
        assert adapter.fetch_empty(f"SELECT {value} AS c").schema.field("c").type == expected


class TestTrinoLoad(LoadConformance):
    pass


class TestTrinoAppend(AppendConformance):
    pass


def _stage_tables(adapter, schema):
    rows = adapter._execute(f'SHOW TABLES FROM "iceberg"."{schema}"')
    return [row[0] for row in rows if row[0].startswith("__continuo_stage_")]


def test_a_failed_append_leaves_no_stage_table(adapter, schema):
    table = ConformanceBase().new_table(adapter, schema, COLUMNS)
    with pytest.raises(Exception):
        adapter.append(schema, table, table_of(ARROW, bulk_rows(1)))
    assert _stage_tables(adapter, schema) == []


class TestTrinoUpsert(UpsertConformance):
    pass


def test_a_failed_upsert_leaves_no_stage_table(adapter, schema):
    table = ConformanceBase().new_table(adapter, schema, COLUMNS, primary_key=["id"])
    with pytest.raises(Exception):
        adapter.upsert(schema, table, table_of(ARROW, bulk_rows(1)), ["id"])
    assert _stage_tables(adapter, schema) == []


class _TrinoViews:
    """Both view hooks, every name qualified with the adapter's catalog instead of the session's."""

    def create_view(self, adapter, view_schema, view, table_schema, table):
        self.create_union_view(adapter, view_schema, view, [(table_schema, table)])

    def create_union_view(self, adapter, view_schema, view, sources):
        union = " UNION ALL ".join(
            f'SELECT "id" FROM "iceberg"."{source_schema}"."{source}"' for source_schema, source in sources
        )
        adapter._execute(f'CREATE VIEW "iceberg"."{view_schema}"."{view}" AS {union}')


class TestTrinoDependents(_TrinoViews, DependentsConformance):
    pass


class TestTrinoDependentsRemoval(_TrinoViews, DependentsRemovalConformance):
    pass
