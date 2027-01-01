"""What a release changes in an incremental table: one entry for each column that differs."""
import pytest

from continuo_engine_contract.port import LiveColumn, TypeComparison
from continuo_python_runtime.validation.table_changes import ColumnChange, changes_to_production

CANDIDATE = "_candidate_rel_1"


class _Engine(TypeComparison):
    """Holds the table ``report`` of production and of the release check; each maps a column's name to its type.

    It changes a longer text in place, and nothing else, and no column of *pinned*.
    """

    cast_cuts_text = True

    def __init__(self, production, built, pinned=()):
        self._columns = {"analytics": production, CANDIDATE: built}
        self._pinned = set(pinned)
        self.asked = []

    def table_columns(self, schema, table):
        assert table == "report"
        return [LiveColumn(name, True, data_type) for name, data_type in self._columns[schema].items()]

    def has_rows(self, schema, table):
        raise AssertionError("nobody asks whether the table holds rows")

    def query_columns(self, sql):
        raise AssertionError("production has the table, so no query has to look for it")

    def changes_in_place(self, schema, table, changes):
        self.asked.append((schema, table, dict(changes)))
        return super().changes_in_place(schema, table, changes) - self._pinned

    def _changes_in_place(self, old, new):
        return (str(old), str(new)) == ("varchar(2)", "varchar(10)")


def _changed(production, built, engine="postgres", **options):
    """Each side maps a column's name to the type the engine gives it."""
    adapter = _Engine(production, built, **options)
    return [ColumnChange(**change) for change in changes_to_production(adapter, engine, "analytics", CANDIDATE, "report")]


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


def test_a_name_in_another_letter_case_is_another_column_on_postgres():
    # A run writes the column "code" there, and the table with the column "Code" refuses it.
    assert _changed({"id": "bigint", "Code": "integer"}, {"id": "bigint", "code": "integer"}) == [
        ColumnChange("code", "added", "", "integer"), ColumnChange("Code", "removed", "integer", ""),
    ]


def test_a_name_in_another_letter_case_is_the_same_column_on_duckdb():
    assert _changed({"Code": "INTEGER", "total": "DECIMAL(5,2)"}, {"code": "BIGINT", "Total": "DECIMAL(5,2)"}, "duckdb") == [
        ColumnChange("Code", "wider", "integer", "bigint")
    ]


def test_duckdb_keeps_two_names_apart_that_differ_in_the_case_of_another_letter_than_a_to_z():
    # an insert into "Größe" does not find "GRÖSSE" there, nor "GRÖßE"
    assert [(change.name, change.kind) for change in _changed(
        {"Größe": "INTEGER", "id": "INTEGER"}, {"GRÖßE": "INTEGER", "ID": "INTEGER"}, "duckdb",
    )] == [("GRÖßE", "added"), ("Größe", "removed")]


def test_duckdbs_name_of_an_unnamed_column_is_read_in_the_schema_of_production():
    # duckdb names a column with no alias after its expression, with the full name of each table in it
    assert _changed(
        {"max(lake.analytics.orders.id)": "BIGINT", 'min(lake."My-Sales".refunds.id)': "BIGINT", "count_star()": "BIGINT"},
        {
            f"max(lake.{CANDIDATE}.orders.id)": "BIGINT", f"min(lake.{CANDIDATE}.refunds.id)": "HUGEINT",
            "count_star()": "BIGINT", f"sum(lake.{CANDIDATE}.orders.amount)": "DECIMAL(38,2)",
        },
        "duckdb",
    ) == [
        ColumnChange('min(lake."My-Sales".refunds.id)', "wider", "bigint", "hugeint"),
        # the schema the table has in production is not known here, so the name goes without one
        ColumnChange("sum(lake.orders.amount)", "added", "", "decimal(38,2)"),
    ]


@pytest.mark.parametrize("names", [
    ["max(lake.{}.Orders.id)", 'max(lake.{}."Daily Orders".id)'],
    ["max(lake.{}.orders.id)", "max(lake.{}.orders_daily.id)", 'max(lake.{}."orders-new".id)'],
    ["(lake.{}.orders.id + lake.{}.refunds.id)"],
])
def test_duckdbs_names_of_unnamed_columns_differ_in_the_schema_alone(names):
    production = {name.replace("{}", "analytics"): "BIGINT" for name in names}
    assert _changed(production, {name.replace("{}", CANDIDATE): "BIGINT" for name in names}, "duckdb") == []


def test_an_unnamed_column_of_another_table_is_another_column():
    assert [(change.name, change.kind) for change in _changed(
        {"max(lake.analytics.orders.id)": "BIGINT"}, {f"max(lake.{CANDIDATE}.refunds.id)": "BIGINT"}, "duckdb",
    )] == [("max(lake.refunds.id)", "added"), ("max(lake.analytics.orders.id)", "removed")]


def test_a_quote_in_a_name_is_a_part_of_it():
    assert _changed({'a"b': "INTEGER"}, {"ab": "INTEGER"}, "duckdb") == [
        ColumnChange("ab", "added", "", "integer"), ColumnChange('a"b', "removed", "integer", ""),
    ]


@pytest.mark.parametrize(("production", "built"), [
    ("analytics.orders", f"{CANDIDATE}.orders"),
    ("analytics.orders[]", f"{CANDIDATE}.orders[]"),
    ('"My-Sales"."Refunds"', f'{CANDIDATE}."Refunds"'),
    ("orders", f"{CANDIDATE}.orders"),  # the schema is on the login's search path
])
def test_the_row_of_a_table_is_one_type_in_both_schemas(production, built):
    # postgres has a type for the rows of each table, so `select o as whole_order from orders o` has one
    assert _changed({"whole_order": production}, {"whole_order": built}) == []


def test_the_type_of_another_tables_row_is_shown_without_the_candidate_schema():
    assert _changed({"o": "analytics.orders"}, {"o": f"{CANDIDATE}.refunds"}) == [
        ColumnChange("o", "retyped", "analytics.orders", "refunds")
    ]


def test_an_adapter_is_asked_once_which_changes_of_a_table_are_in_place():
    texts = {"code": "character varying(2)", "label": "character varying(2)"}
    adapter = _Engine({"id": "bigint", **texts}, {"id": "bigint", **dict.fromkeys(texts, "character varying(10)"), "new": "date"}, ["label"])
    changes = changes_to_production(adapter, "postgres", "analytics", CANDIDATE, "report")
    assert [(change["name"], change["in_place"]) for change in changes] == [("code", True), ("label", False), ("new", False)]
    longer = ("character varying(2)", "character varying(10)")
    assert adapter.asked == [("analytics", "report", {"code": longer, "label": longer})]


def test_an_adapter_is_not_asked_when_no_column_gets_another_type():
    adapter = _Engine({"id": "bigint", "old": "date"}, {"id": "bigint", "new": "date"})
    assert len(changes_to_production(adapter, "postgres", "analytics", CANDIDATE, "report")) == 2
    assert adapter.asked == []


def test_a_long_type_is_shown_around_the_place_where_it_differs():
    def payload(type_of_the_last):
        fields = [f"field_{i} INTEGER" for i in range(900)] + [f"last {type_of_the_last}", *(f"more_{i} DATE" for i in range(90))]
        return f"STRUCT({', '.join(fields)})"

    change, added = _changed(
        {"payload": payload("INTEGER")}, {"payload": payload("VARCHAR"), "other": payload("DATE")}, "duckdb"
    )
    assert change.kind == "retyped" and "last INTEGER, more_0 DATE" in change.production_type
    assert "last VARCHAR, more_0 DATE" in change.release_type
    assert added.release_type.startswith("STRUCT(field_0 INTEGER, field_1 INTEGER")
    for shown in (change.production_type, change.release_type, added.release_type):
        assert len(shown) < 250 and shown.endswith("...")
