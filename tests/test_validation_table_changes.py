"""What a release changes in the table of a node that keeps its rows: one entry for each column that differs."""
import pytest

from continuo_engine_contract.port import LiveColumn, TypeComparison
from continuo_python_runtime.validation.table_changes import ColumnChange, changed_columns

CANDIDATE = "_candidate_rel_1"


class _Engine(TypeComparison):
    """An engine that changes a longer text in place, and nothing else."""

    cast_cuts_text = True

    def table_columns(self, schema, table):
        raise AssertionError("the columns are given")

    has_rows = query_columns = is_view = table_columns

    def changes_in_place(self, old, new):
        return (old, new) == ("character varying(2)", "character varying(10)")


def _columns(types):
    return [LiveColumn(name, True, data_type) for name, data_type in types.items()]


def _changed(production, built, tables=()):
    """Each side maps a column's name to the type the engine gives it."""
    return changed_columns(_Engine(), _columns(production), _columns(built), CANDIDATE, tables)


@pytest.mark.parametrize(("production", "built", "expected"), [
    # postgres
    ("character varying(2)", "character varying(10)", ("wider", "varchar(2)", "varchar(10)", True)),
    ("numeric(5,2)", "numeric(12,2)", ("wider", "decimal(5,2)", "decimal(12,2)", False)),
    ("numeric(5,2)", "numeric(14,4)", ("wider", "decimal(5,2)", "decimal(14,4)", False)),
    ("numeric(38,2)", "numeric", ("wider", "decimal(38,2)", "decimal", False)),
    ("integer", "bigint", ("wider", "integer", "bigint", False)),
    ("real", "double precision", ("wider", "real", "double precision", False)),
    ("character varying(10)", "character varying(2)", ("smaller", "varchar(10)", "varchar(2)", False)),
    ("text", "character varying(10)", ("smaller", "text", "varchar(10)", False)),
    ("numeric(12,2)", "numeric(5,2)", ("smaller", "decimal(12,2)", "decimal(5,2)", False)),
    ("bigint", "integer", ("smaller", "bigint", "integer", False)),
    # each side holds values the other does not
    ("numeric(12,2)", "numeric(12,4)", ("retyped", "decimal(12,2)", "decimal(12,4)", False)),
    ("character(10)", "character varying(10)", ("retyped", "char(10)", "varchar(10)", False)),
    # another kind of type, or one with no size
    ("integer", "character varying(20)", ("retyped", "integer", "varchar(20)", False)),
    ("integer", "numeric(12,0)", ("retyped", "integer", "decimal(12,0)", False)),
    ("date", "timestamp without time zone", ("retyped", "date", "timestamp without time zone", False)),
    ("integer[]", "bigint[]", ("retyped", "integer[]", "bigint[]", False)),
    # trino and duckdb
    ("decimal(5,2)", "decimal(12,2)", ("wider", "decimal(5,2)", "decimal(12,2)", False)),
    ("FLOAT", "DOUBLE", ("wider", "float", "double", False)),
    ("TIMESTAMP", "TIMESTAMP WITH TIME ZONE", ("retyped", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE", False)),
])
def test_a_column_of_another_type_is_named_with_both_types(production, built, expected):
    assert _changed({"id": "bigint", "code": production}, {"id": "bigint", "code": built}) == [
        ColumnChange("code", *expected)
    ]


def test_a_table_with_the_same_columns_has_no_change_whatever_their_order():
    table = {"id": "bigint", "code": "character varying(2)", "day": "date", "tags": "text[]"}
    assert _changed(table, dict(reversed(table.items()))) == []


def test_two_names_of_one_type_are_no_change():
    assert _changed({"note": "text"}, {"note": "character varying"}) == []


def test_new_and_removed_columns_are_named():
    assert _changed(
        {"id": "bigint", "old": "integer", "country": "character varying(2)"},
        {"id": "bigint", "country": "character varying(2)", "amount": "numeric(12,2)", "day": "date"},
    ) == [
        ColumnChange("amount", "added", "", "decimal(12,2)"),
        ColumnChange("day", "added", "", "date"),
        ColumnChange("old", "removed", "integer", ""),
    ]


def test_a_column_is_matched_by_its_exact_name_first_and_then_whatever_its_letter_case():
    # trino gives every name in lower case, and postgres can hold two names that differ only in case
    assert _changed(
        {"CODE": "integer", "Code": "bigint", "total": "numeric(5,2)"},
        {"Total": "numeric(5,2)", "Code": "bigint", "code": "date"},
    ) == [ColumnChange("CODE", "retyped", "integer", "date")]


def test_a_column_of_each_side_is_matched_once():
    assert _changed({"code": "integer"}, {"Code": "integer", "CODE": "integer"}) == [
        ColumnChange("CODE", "added", "", "integer")
    ]


def test_duckdbs_name_of_an_unnamed_column_is_read_in_the_schema_of_production():
    # duckdb names a column with no alias after its expression, with the full name of each table in it
    assert _changed(
        {"max(lake.analytics.orders.id)": "BIGINT", 'min(lake."My-Sales".refunds.id)': "BIGINT", "count_star()": "BIGINT"},
        {
            f"max(lake.{CANDIDATE}.orders.id)": "BIGINT", f"min(lake.{CANDIDATE}.refunds.id)": "HUGEINT",
            "count_star()": "BIGINT", f"sum(lake.{CANDIDATE}.orders.amount)": "DECIMAL(38,2)",
        },
        [("analytics", "orders"), ("My-Sales", "refunds")],
    ) == [
        ColumnChange('min(lake."My-Sales".refunds.id)', "wider", "bigint", "hugeint"),
        ColumnChange("sum(lake.analytics.orders.amount)", "added", "", "decimal(38,2)"),
    ]


def test_a_table_whose_name_starts_with_anothers_keeps_its_own_schema():
    assert _changed(
        {"max(lake.sales.orders_daily.id)": "BIGINT"}, {f"max(lake.{CANDIDATE}.orders_daily.id)": "BIGINT"},
        [("analytics", "orders"), ("sales", "orders_daily")],
    ) == []


def test_a_quote_in_a_name_is_a_part_of_it():
    assert _changed({'a"b': "integer"}, {"ab": "integer"}) == [
        ColumnChange("ab", "added", "", "integer"), ColumnChange('a"b', "removed", "integer", ""),
    ]
