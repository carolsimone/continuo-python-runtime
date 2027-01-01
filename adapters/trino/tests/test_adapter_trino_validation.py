"""Unit tests for the trino adapter — mock-free.

DDL behavior (ensure_schema, drop_schema, build_empty_from_sql, build_empty_from_prod,
the connection built by from_env, and DDL validity) is verified against a live Trino +
Iceberg stack in test_integration_trino.py, not with mocked cursors/connections here. One fake
connection stands for a server that ends a query, which the live stack cannot show.
"""
from typing import Any

import pytest
from trino.exceptions import TrinoExternalError, TrinoQueryError, TrinoUserError

from continuo_trino_adapter.adapter import (
    TrinoAdapter,
    _quote,
    _sql_string,
    _table_properties,
    _trino_type,
)


def test_required_env_names_host_and_catalog():
    """Test that required_env lists exactly the two mandatory TRINO_* vars."""
    assert TrinoAdapter.required_env() == ["TRINO_HOST", "TRINO_CATALOG"]


class _FailingConnection:
    """Each query on it ends in *error*: no live server can be made to end one that reads no row."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def cursor(self) -> "_FailingConnection":
        return self

    def execute(self, statement: str, params: Any = None) -> None:
        raise self._error

    def close(self) -> None:
        pass


@pytest.mark.parametrize("error", [
    TrinoUserError({"errorType": "USER_ERROR", "errorName": "ADMINISTRATIVELY_KILLED", "message": "Query killed"}),
    TrinoUserError({"errorType": "USER_ERROR", "errorName": "QUERY_REJECTED", "message": "No resource group"}),
    TrinoUserError({"errorType": "USER_ERROR", "errorName": "CATALOG_UNAVAILABLE", "message": "Catalog is down"}),
    TrinoQueryError({"errorType": "INSUFFICIENT_RESOURCES", "errorName": "QUERY_QUEUE_FULL", "message": "Too many"}),
    TrinoExternalError({"errorType": "EXTERNAL", "errorName": "ICEBERG_CATALOG_ERROR", "message": "Failed to load table"}),
], ids=["killed", "rejected", "no catalog", "not started", "a table it cannot load"])
def test_query_columns_keeps_the_drivers_error_of_a_query_trino_did_not_answer(error) -> None:
    with pytest.raises(type(error)) as caught:
        TrinoAdapter(_FailingConnection(error), "iceberg").query_columns("select 1 as id")
    assert caught.value is error


def test_an_integer_is_not_changed_in_place_when_the_login_may_not_read_the_tables_settings() -> None:
    denied = TrinoUserError({"errorType": "USER_ERROR", "errorName": "PERMISSION_DENIED", "message": "Access Denied"})
    changes = {"id": ("integer", "bigint"), "amount": ("decimal(5,2)", "decimal(12,2)")}
    assert TrinoAdapter(_FailingConnection(denied), "iceberg").changes_in_place("analytics", "orders", changes) == {"amount"}


def test_a_warehouse_that_does_not_answer_for_the_tables_settings_keeps_the_drivers_error() -> None:
    gone = TrinoExternalError({"errorType": "EXTERNAL", "errorName": "ICEBERG_CATALOG_ERROR", "message": "Failed to load table"})
    with pytest.raises(TrinoExternalError):
        TrinoAdapter(_FailingConnection(gone), "iceberg").changes_in_place("analytics", "orders", {"id": ("integer", "bigint")})


def test_dropping_a_table_leaves_its_dependents_reading_a_missing_table():
    assert TrinoAdapter.drop_semantics == "late_binding"


def test_quote_rejects_empty_identifier() -> None:
    """Test that an empty identifier raises instead of quoting to an empty pair of quotes."""
    with pytest.raises(ValueError):
        _quote("")


def test_build_empty_from_columns_rejects_bad_type_before_touching_db() -> None:
    """Test that a malformed type string is rejected before any DB access."""
    adapter = TrinoAdapter.__new__(TrinoAdapter)  # no connection needed
    with pytest.raises(ValueError):
        adapter.build_empty_from_columns(
            "s", "t", [{"name": "id", "type": "INTEGER; DROP TABLE x"}], {}
        )


@pytest.mark.parametrize(
    ("type_str", "expected"),
    [
        ("TEXT", "VARCHAR"),
        ("text", "VARCHAR"),
        ("DOUBLE PRECISION", "DOUBLE"),
        ("double precision", "DOUBLE"),
        ("NUMERIC(10,2)", "DECIMAL(10,2)"),
        ("numeric(10,2)", "DECIMAL(10,2)"),
        ("BIGINT", "BIGINT"),
        ("VARCHAR(255)", "VARCHAR(255)"),
    ],
)
def test_trino_type_maps_grammar_spellings_to_trino_ddl(type_str: str, expected: str) -> None:
    """Test that each contract-grammar spelling maps to its Trino DDL spelling."""
    assert _trino_type(type_str) == expected


def test_empty_config_renders_no_with_clause():
    """Back-compat pin: no config means the bare 0.4.0 CREATE TABLE, byte for byte."""
    assert _table_properties({}) == ""


def test_properties_render_in_a_fixed_order_regardless_of_input_order():
    """DDL must be deterministic: spec JSON key order must not change the statement."""
    forward = _table_properties(
        {"partitioning": ["ts"], "sorted_by": ["id"], "format": "PARQUET", "format_version": 2}
    )
    reversed_ = _table_properties(
        {"format_version": 2, "format": "PARQUET", "sorted_by": ["id"], "partitioning": ["ts"]}
    )
    assert forward == reversed_
    assert forward == (
        " WITH (partitioning = ARRAY['ts'], sorted_by = ARRAY['id'], "
        "format = 'PARQUET', format_version = 2)"
    )


def test_only_the_declared_keys_are_emitted():
    """A partial config emits only what it declared — no defaults invented here."""
    assert _table_properties({"sorted_by": ["id"]}) == " WITH (sorted_by = ARRAY['id'])"


def test_unknown_config_key_is_rejected():
    """A key outside the trino vocabulary is an authoring error, never ignored."""
    with pytest.raises(ValueError, match="sortkey"):
        _table_properties({"sortkey": ["id"]})


def test_location_is_not_in_the_vocabulary():
    """An explicit location would aim the candidate build at the prod data path."""
    with pytest.raises(ValueError, match="location"):
        _table_properties({"location": "s3://warehouse/prod/orders"})


def test_sql_string_doubles_embedded_quotes():
    """Property values are escaped, not trusted — they carry author input into DDL."""
    assert _sql_string("a'b") == "'a''b'"
    assert _sql_string("x') ; DROP TABLE t --") == "'x'') ; DROP TABLE t --'"


@pytest.mark.parametrize("key", ["partitioning", "sorted_by"])
@pytest.mark.parametrize(
    "value", [[], "id", ["id", ""], ["id", 3], None], ids=["empty", "str", "blank", "int", "null"]
)
def test_array_properties_reject_anything_but_a_non_empty_string_list(key, value):
    """A malformed array must raise rather than render a broken or partial clause."""
    with pytest.raises(ValueError, match=key):
        _table_properties({key: value})


@pytest.mark.parametrize("value", ["", 2, None], ids=["empty", "int", "null"])
def test_format_must_be_one_of_the_allowed_values(value):
    """Format is a string literal; a number would render as an unquoted token."""
    with pytest.raises(ValueError, match="format"):
        _table_properties({"format": value})


@pytest.mark.parametrize("value", [True, "2", 2.0, None], ids=["bool", "str", "float", "null"])
def test_format_version_must_be_a_plain_integer(value):
    """Bool is an int subclass in python: `True` would silently render as `1`."""
    with pytest.raises(ValueError, match="format_version"):
        _table_properties({"format_version": value})
