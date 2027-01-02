"""The engine-contract conformance suite against a real DuckLake (tests/smoke/duckdb-stack).

The `adapter`, `schema` and `lake_env` fixtures come from this directory's
conftest.py. The first connection ``from_env`` opens is the catalog's, so the
startup case puts the catalog behind the refusing port.
Run the stack first:
    docker compose -f tests/smoke/duckdb-stack/docker-compose.yml up -d --wait
"""
import pyarrow as pa
import pytest

from continuo_engine_contract.testing.conformance import (
    AppendConformance,
    CheckBindsConformance,
    DependentsConformance,
    DependentsRemovalConformance,
    EmptyBuildConformance,
    EmptyReadsConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    StartupConformance,
    UpsertConformance,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def warehouse_address(lake_env):
    return "127.0.0.1", int(lake_env["DUCKDB_CATALOG_PORT"])


@pytest.fixture
def adapter_from_env(lake_env, monkeypatch):
    from continuo_duckdb_adapter.adapter import DuckDBAdapter

    def build(host, port):
        for key, value in {**lake_env, "DUCKDB_CATALOG_HOST": host, "DUCKDB_CATALOG_PORT": str(port)}.items():
            monkeypatch.setenv(key, value)
        return DuckDBAdapter.from_env()

    return build


class TestDuckDBStartup(StartupConformance):
    pass


class TestDuckDBEmptyBuild(EmptyBuildConformance):
    pass


class TestDuckDBCheckBinds(CheckBindsConformance):
    pass


class TestDuckDBQueryTiming(QueryTimingConformance):
    pass


class TestDuckDBIntrospection(IntrospectionConformance):
    pass


class TestDuckDBEmptyReads(EmptyReadsConformance):
    @pytest.mark.parametrize("value, expected", [
        ("1::DECIMAL(10,2) * 2", pa.decimal128(18, 2)),
        ("sum(1)", pa.decimal128(38, 0)),  # DuckDB sums whole numbers as HUGEINT
        ("1::SMALLINT", pa.int16()),
        ("1::FLOAT", pa.float32()),
        ("union_value(i := 3)", pa.sparse_union([pa.field("i", pa.int32())])),
        ("[1, 2]", pa.list_(pa.field("l", pa.int32()))),
    ])
    def test_a_type_of_duckdb_alone(self, adapter, value, expected):
        assert adapter.fetch_empty(f"SELECT {value} AS c").schema.field("c").type == expected


class TestDuckDBLoad(LoadConformance):
    pass


class TestDuckDBAppend(AppendConformance):
    pass


class TestDuckDBUpsert(UpsertConformance):
    pass


class TestDuckDBDependents(DependentsConformance):
    pass


class TestDuckDBDependentsRemoval(DependentsRemovalConformance):
    pass
