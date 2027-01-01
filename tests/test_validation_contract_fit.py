"""What a release check says of a column whose dbt contract and SQL differ in size: one sentence, and what to do."""
import pytest

from continuo_engine_contract.port import LiveColumn, QueryColumn, TypeComparison
from continuo_python_runtime.validation.contract_fit import compare

CAST_CUTS = " Do not cast: a cast cuts long values without an error."


def _adapter(cast_cuts):
    """An adapter that reads the shipped engines' type names, on an engine whose cast cuts a text or keeps it."""

    class _Adapter(TypeComparison):
        cast_cuts_text = cast_cuts

        def table_columns(self, schema, table):
            raise AssertionError("the columns are given")

        has_rows = query_columns = is_view = table_columns

    return _Adapter()


def _compare(sql_type, table_type, *, cast_cuts=True):
    return compare(
        _adapter(cast_cuts), "payments",
        [QueryColumn("amount", sql_type)], [LiveColumn("amount", True, table_type)],
    )


@pytest.mark.parametrize(("sql_type", "table_type", "said"), [
    ("character varying(50)", "character varying(10)",
     "the SQL gives varchar(50), the contract allows varchar(10). Make the size in the contract 50, or remove the size."
     + CAST_CUTS),
    ("character varying(50)", "character(10)",
     "the SQL gives varchar(50), the contract allows char(10). Make the contract varchar(50), or varchar with no size."
     + CAST_CUTS),
    ("numeric(12,2)", "numeric(5,2)",
     "the SQL gives decimal(12,2), the contract allows decimal(5,2). Make the contract decimal(12,2)."),
    ("decimal(13, 4)", "decimal(10,2)",
     "the SQL gives decimal(13,4), the contract allows decimal(10,2). Make the contract decimal(13,4)."),
])
def test_a_known_size_that_is_larger_is_refused(sql_type, table_type, said):
    found = _compare(sql_type, table_type)
    assert found.refused == {"amount": f"payments.amount: {said}"} and found.warnings == {}


@pytest.mark.parametrize(("sql_type", "table_type", "said"), [
    ("text", "character varying(10)",
     "the SQL gives text with no size, the contract allows varchar(10). Make the size in the contract bigger, "
     "or remove the size." + CAST_CUTS),
    ("text", "character(10)",
     "the SQL gives text with no size, the contract allows char(10). Make the contract a longer varchar, "
     "or varchar with no size." + CAST_CUTS),
    # The engine knows the decimals of a sum on Trino, and not on Postgres.
    ("numeric", "numeric(7,3)",
     "the SQL gives a number with no size, the contract allows decimal(7,3). Write decimal(38,3) in the contract."),
    ("decimal(38, 2)", "decimal(7,3)",
     "the SQL gives a number with no size, the contract allows decimal(7,3). Write decimal(38,2) in the contract."),
    ("decimal(12, 4)", "decimal(12,2)",
     "the SQL gives decimal(12,4), the contract allows decimal(12,2). Each value is rounded. "
     "Make the contract decimal(12,4), or cast the column in the SQL to decimal(12,2)."),
    # amount * 0.19 on Trino: as many digits before the point as the amount has, and two decimals more.
    ("decimal(14, 4)", "decimal(12,2)",
     "the SQL gives decimal(14,4), the contract allows decimal(12,2). Each value is rounded. "
     "Make the contract decimal(14,4), or cast the column in the SQL to decimal(12,2)."),
    # The widths dbt takes on Postgres: a CASE of 0 and 1 in a smallint, the avg() of a real in a real.
    ("integer", "smallint", "the SQL gives integer, the contract allows smallint. Make the contract integer."),
    ("double precision", "real",
     "the SQL gives double precision, the contract allows real. Make the contract double precision."),
])
def test_a_value_that_most_often_fits_only_warns(sql_type, table_type, said):
    found = _compare(sql_type, table_type)
    assert found.warnings == {"amount": f"payments.amount: {said}"} and found.refused == {}


@pytest.mark.parametrize("sql_type", ["character varying(50)", "text"])
def test_it_warns_against_a_cast_only_where_a_cast_cuts_the_text(sql_type):
    def said(cast_cuts):
        refused, warnings = _compare(sql_type, "character varying(10)", cast_cuts=cast_cuts)
        return {**refused, **warnings}["amount"]

    cut, kept = said(True), said(False)
    assert cut == kept + CAST_CUTS and "cast" not in kept


@pytest.mark.parametrize(("sql_type", "table_type"), [
    ("character varying(2)", "character varying(10)"),
    ("character varying(50)", "text"),
    ("varchar(50)", "varchar"),  # Iceberg keeps no text size
    ("numeric", "numeric(38,2)"),
    ("DECIMAL(38,2)", "DECIMAL(38,2)"),
    ("timestamp(3)", "timestamp(6)"),  # not compared
    ("integer", "timestamp(6)"),
])
def test_a_column_that_fits_or_is_not_compared_says_nothing(sql_type, table_type):
    assert _compare(sql_type, table_type) == ({}, {})


def test_each_column_is_matched_by_its_name_and_a_column_of_one_side_is_left_out():
    found = compare(
        _adapter(True), "t",
        [QueryColumn("Code", "varchar(50)"), QueryColumn("code", "varchar(5)"), QueryColumn("Total", "numeric(12,2)"),
         QueryColumn("extra", "varchar(50)")],
        [LiveColumn("total", True, "numeric(5,2)"), LiveColumn("code", True, "varchar(5)"),
         LiveColumn("Code", True, "varchar(9)"), LiveColumn("dbt_scd_id", True, "varchar(1)")],
    )
    assert list(found.refused) == ["total", "Code"] and found.warnings == {}
    assert [said.split(":")[0] for said in found.refused.values()] == ["t.total", "t.Code"]
