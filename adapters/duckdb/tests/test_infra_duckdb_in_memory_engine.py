"""DuckLakeSession against a real in-memory DuckDB, for what depends on the
engine's own behaviour: how it resolves the catalog alias, and how it hands a
read to Arrow. A plain attached in-memory database stands in for the DuckLake,
which behaves the same way here, so these run without the integration stack."""
import warnings

import duckdb
import pytest
from continuo_engine_contract.port import UnreadableQueryError

from continuo_duckdb_adapter.domain.identifiers import Identifier
from continuo_duckdb_adapter.infrastructure.ddl import DdlRenderer, use_catalog
from continuo_duckdb_adapter.infrastructure.session import CATALOG_ALIAS, HOME_CATALOG, DuckLakeSession

_LAKE_SCHEMAS = (
    "SELECT schema_name FROM duckdb_schemas() WHERE database_name = ? ORDER BY schema_name"
)


def _lake_session() -> tuple[DuckLakeSession, "duckdb.DuckDBPyConnection"]:
    """A session shaped like a connected one: the lake attached and made the default."""
    con = duckdb.connect()
    con.execute(f"ATTACH ':memory:' AS {CATALOG_ALIAS}")
    con.execute(use_catalog(CATALOG_ALIAS))
    return DuckLakeSession(con, DdlRenderer(CATALOG_ALIAS)), con


def test_the_home_catalog_is_the_name_duckdb_gives_its_in_memory_database():
    assert duckdb.connect().execute("SELECT current_database()").fetchone() == (HOME_CATALOG,)


def test_any_schema_drops_while_one_is_named_like_the_catalog_alias():
    # DuckDB 2.0 reads the two-part "lake"."s" of DROP SCHEMA as either catalog
    # lake's schema s or schema lake's entry s, and refuses it as ambiguous once
    # a schema named "lake" exists in the default catalog.
    session, con = _lake_session()
    for schema in (CATALOG_ALIAS, "s"):
        session.create_schema_if_not_exists(Identifier(schema))
    con.execute(f'CREATE TABLE "{CATALOG_ALIAS}"."{CATALOG_ALIAS}"."{CATALOG_ALIAS}" (id INT)')

    session.drop_schema_cascade(Identifier("s"))
    session.drop_schema_cascade(Identifier(CATALOG_ALIAS))

    assert con.execute(_LAKE_SCHEMAS, [CATALOG_ALIAS]).fetchall() == [("main",)]


def test_the_lake_is_the_default_catalog_again_after_a_drop():
    session, con = _lake_session()
    session.create_schema_if_not_exists(Identifier("s"))

    session.drop_schema_cascade(Identifier("s"))

    assert con.execute("SELECT current_database()").fetchone() == (CATALOG_ALIAS,)


def test_a_read_comes_back_as_arrow_without_a_warning():
    session, _ = _lake_session()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        table = session.fetch_arrow("SELECT 1 AS id, 'a' AS name")
    assert table.to_pylist() == [{"id": 1, "name": "a"}]


def test_a_read_that_does_not_bind_keeps_the_engine_error_type():
    session, _ = _lake_session()
    with pytest.raises(duckdb.CatalogException):
        session.fetch_arrow('SELECT * FROM "lake"."s"."absent"')


@pytest.mark.parametrize("sql", ["SELECT fx_rate(1) AS rate", "SELECT * FROM read_csv('data/shops.csv')"])
def test_a_function_or_a_file_that_only_another_session_has_is_told(sql):
    session, _ = _lake_session()
    with pytest.raises(UnreadableQueryError):
        session.query_columns(sql)
    assert [c.name for c in session.query_columns("SELECT 1 AS id")] == ["id"]


def test_an_extension_that_only_another_session_has_is_told(tmp_path):
    session, con = _lake_session()
    con.execute(f"SET extension_directory = '{tmp_path}'")
    con.execute("SET autoinstall_known_extensions = false")  # the test downloads nothing
    # DuckDB gives this error no type of its own.
    with pytest.raises(UnreadableQueryError, match="excel"):
        session.query_columns("SELECT * FROM read_xlsx('data/shops.xlsx')")


def test_a_reads_columns_come_with_their_names_and_the_engines_types():
    session, _ = _lake_session()
    columns = session.query_columns("SELECT 'a' AS \"Mixed\", sum(1.5::DECIMAL(12,2)) AS total, [1] AS list -- c")
    assert [(c.name, c.data_type) for c in columns] == [
        ("Mixed", "VARCHAR"), ("total", "DECIMAL(38,2)"), ("list", "INTEGER[]"),
    ]
