"""The engine-contract conformance suite against a real DuckLake (tests/smoke/duckdb-stack).

The `adapter`, `schema` and `lake_env` fixtures come from this directory's
conftest.py. The first connection ``from_env`` opens is the catalog's, so the
startup case puts the catalog behind the refusing port.
Run the stack first:
    docker compose -f tests/smoke/duckdb-stack/docker-compose.yml up -d --wait
"""
import pytest

from continuo_engine_contract.testing.conformance import (
    TYPE_CHANGES,
    AppendConformance,
    CheckBindsConformance,
    DependentsConformance,
    DependentsRemovalConformance,
    EmptyBuildConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    StartupConformance,
    TypeComparisonConformance,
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


class TestDuckDBTypeComparison(TypeComparisonConformance):
    def storage_of(self, adapter, schema, table):
        """DuckLake writes the rows of a table into files, and never changes one."""
        lake = adapter.fetch(f"SELECT DISTINCT table_catalog AS name FROM information_schema.tables WHERE table_schema = '{schema}'")
        (row,) = lake.to_pylist()
        return adapter.fetch(
            f"SELECT data_file FROM ducklake_list_files('{row['name']}', '{table}', schema => '{schema}') ORDER BY 1"
        ).to_pylist()

    @pytest.mark.parametrize("name", TYPE_CHANGES)
    def test_it_says_in_place_for_exactly_the_changes_ducklake_makes_without_writing_the_rows_again(
        self, adapter, schema, name
    ):
        nothing = {"a longer text", "a text that loses its size", "a shorter text"}  # DuckLake keeps no text size
        in_place = {
            "a larger number", "a number of more than 18 digits", "a number with more decimals",
            "an integer that becomes a bigint", "a real that becomes a double",
        }
        need = "nothing" if name in nothing else "in place" if name in in_place else "a new table"
        assert self.need_of(adapter, schema, TYPE_CHANGES[name]) == need
        if name not in nothing:
            assert self.done_in_place(adapter, schema, TYPE_CHANGES[name]) is (name in in_place)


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
