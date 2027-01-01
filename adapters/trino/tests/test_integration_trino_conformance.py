"""The engine-contract conformance suite against Trino + Iceberg (tests/smoke/trino-stack).

Run the stack first:
    docker compose -f tests/smoke/trino-stack/docker-compose.yml up -d --wait
"""
import os
import uuid

import pytest

import trino

from continuo_engine_contract.testing.conformance import (
    ARROW,
    COLUMNS,
    TYPE_CHANGES,
    AppendConformance,
    CheckBindsConformance,
    ConformanceBase,
    DependentsConformance,
    DependentsRemovalConformance,
    EmptyBuildConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    StartupConformance,
    TypeChange,
    TypeComparisonConformance,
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


class TestTrinoTypeComparison(TypeComparisonConformance):
    def storage_of(self, adapter, schema, table):
        """Iceberg writes the rows of a table into files, and never changes one."""
        return adapter.fetch(f'SELECT file_path FROM "{schema}"."{table}$files" ORDER BY 1').to_pylist()

    @pytest.mark.parametrize("name", TYPE_CHANGES)
    def test_it_says_in_place_for_exactly_the_changes_iceberg_makes_without_writing_the_rows_again(
        self, adapter, schema, name
    ):
        nothing = {"a longer text", "a text that loses its size", "a shorter text"}  # Iceberg keeps no text size
        in_place = {"a larger number", "an integer that becomes a bigint"}
        need = "nothing" if name in nothing else "in place" if name in in_place else "a new table"
        assert self.need_of(adapter, schema, TYPE_CHANGES[name]) == need
        if name not in nothing:
            assert self.done_in_place(adapter, schema, TYPE_CHANGES[name]) is (name in in_place)

    @pytest.mark.parametrize(("old", "new", "in_place"), [
        (18, 19, False),  # from 8 bytes to 16: trino no longer finds a row by the column
        (20, 38, True),
    ])
    def test_a_larger_number_is_in_place_when_trino_holds_it_in_as_many_bytes(self, adapter, schema, old, new, in_place):
        largest = ["9" * (digits - 2) + ".99" for digits in (old, new)]
        change = TypeChange(f"DECIMAL({old},2)", f"DECIMAL({new},2)", *largest)
        assert self.need_of(adapter, schema, change) == ("in place" if in_place else "a new table")
        assert self.done_in_place(adapter, schema, change) is in_place

    @pytest.mark.parametrize(("file_format", "in_place"), [("PARQUET", False), ("ORC", True)])
    def test_an_integer_with_a_bloom_filter_gets_no_new_type_in_place_in_parquet(self, adapter, schema, file_format, in_place):
        """Trino finds no old row by such a column after the change, and raises no error."""
        adapter.ensure_schema(schema)
        table = f'"{schema}"."orders"'
        adapter.fetch(f"CREATE TABLE {table} (id integer, other integer) WITH "
                      f"(format = '{file_format}', {file_format.lower()}_bloom_filter_columns = ARRAY['id'])")
        adapter.fetch(f"INSERT INTO {table} SELECT CAST(n AS integer), CAST(n AS integer) FROM UNNEST(sequence(1, 1000)) x (n)")
        to_bigint = {name: ("integer", "bigint") for name in ("id", "other")}
        assert adapter.changes_in_place(schema, "orders", to_bigint) == ({"id", "other"} if in_place else {"other"})
        for column in to_bigint:
            adapter.fetch(f"ALTER TABLE {table} ALTER COLUMN {column} SET DATA TYPE bigint")
        assert [self.count_equal(adapter, schema, "orders", column, "BIGINT '7'") for column in to_bigint] == [
            [1, 1] if in_place else [0, 0], [1, 1]]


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
