"""Unit tests for the seed value rules: a changed seed's CSV values against their column types."""
import pytest

from continuo_python_runtime.validation.seed_values import refusals, rule_for


def test_a_value_longer_than_its_declared_varchar_is_refused_naming_the_column_line_and_value():
    csv_text = "code,rate\nUSD,1.0\nEURO,1.1\n"

    found = refusals(csv_text, ",", declared={"code": "varchar(3)"}, table_types={"code": "varchar", "rate": "double"})

    assert [str(r) for r in found] == [
        "column code, line 3: 'EURO' is 4 characters long, longer than varchar(3) allows"
    ]


def _one_column(values, declared=None, table_type=None):
    """The refusals of a one-column CSV ``v`` holding *values*, as strings."""
    csv_text = "v\n" + "".join(f"{value}\n" for value in values)
    return [str(r) for r in refusals(csv_text, ",", {"v": declared} if declared else {}, {"v": table_type} if table_type else {})]


def test_a_number_with_too_many_digits_for_its_decimal_is_refused():
    assert _one_column(["1234.56", "12345.6", "9999.999"], declared="decimal(6,2)") == [
        "column v, line 3: '12345.6' has 5 digits before the point, more than decimal(6,2) holds (4)",
        "column v, line 4: '9999.999' has 5 digits before the point, more than decimal(6,2) holds (4)",
    ]


def test_a_value_out_of_range_of_the_tables_integer_type_is_refused_when_the_seed_declares_none():
    # On Postgres dbt types a column of whole numbers integer; production's load would fail.
    assert _one_column(["2147483647", "9999999999"], table_type="integer") == [
        "column v, line 3: '9999999999' is out of the range of integer (-2147483648 to 2147483647)"
    ]


def test_a_value_that_is_not_an_integer_is_refused_in_an_integer_column():
    assert _one_column(["3", "-7", "3.5", "abc"], declared="int") == [
        "column v, line 4: '3.5' is not an integer, as int needs",
        "column v, line 5: 'abc' is not an integer, as int needs",
    ]


def test_a_value_that_is_not_an_iso_date_is_refused_in_a_date_column():
    assert _one_column(["2024-01-31", "2024-01-31 10:00:00", "2024/02/01", "2024-02-30", "yesterday"], declared="date") == [
        "column v, line 4: '2024/02/01' is not a date, as date needs",
        "column v, line 5: '2024-02-30' is not a date, as date needs",
        "column v, line 6: 'yesterday' is not a date, as date needs",
    ]


def test_a_value_that_is_not_a_timestamp_is_refused_in_a_timestamp_column():
    ok = ["2024-01-31 10:00:00", "2024-01-31T10:00:00.123456", "2024-01-31 10:00:00+02:00", "2024-01-31"]
    assert _one_column([*ok, "10 o'clock"], declared="timestamp without time zone") == [
        "column v, line 6: \"10 o'clock\" is not a timestamp, as timestamp without time zone needs"
    ]


def test_a_value_that_is_not_a_boolean_is_refused_in_a_boolean_column():
    assert _one_column(["true", "False", "t", "0", "yes", "maybe"], declared="boolean") == [
        "column v, line 7: 'maybe' is not a boolean, as boolean needs"
    ]


def test_a_value_that_is_not_a_number_is_refused_in_a_floating_point_column():
    assert _one_column(["1.5", "2e10", "-0.25", "NaN", '"1,5"'], declared="float8") == [
        "column v, line 6: '1,5' is not a number, as float8 needs"
    ]


def test_an_undeclared_column_is_read_as_dbt_reads_it_and_only_its_range_is_checked():
    # dbt types an undeclared column from its values and drops "," group separators,
    # so every value fits the type it chose; only a number too big for it is refused.
    assert _one_column(['"1,500"', '"9,999,999,999"'], table_type="integer") == [
        "column v, line 3: '9,999,999,999' is out of the range of integer (-2147483648 to 2147483647)"
    ]


def test_a_seed_whose_values_fit_passes():
    csv_text = (
        "id,code,amount,day,at,flag,note\n"
        "1,EUR,10.50,2024-01-31,2024-01-31 10:00:00,true,free text of any length\n"
        "2,USD,-3,2024-02-01,2024-02-01 00:00:00,false,\n"
    )
    declared = {"code": "varchar(3)", "amount": "numeric(10,2)"}
    table = {"id": "integer", "code": "character varying(3)", "amount": "numeric(10,2)", "day": "date",
             "at": "timestamp without time zone", "flag": "boolean", "note": "text"}

    assert refusals(csv_text, ",", declared, table) == []


def test_an_empty_cell_and_null_are_null_and_fit_every_type():
    assert _one_column(['""', "null"], declared="integer", table_type="date") == []


def test_the_seeds_delimiter_and_quoting_are_read_as_dbt_reads_them():
    csv_text = 'code;name\n"EU;R";"a; b"\nUSD;plain\n'

    found = refusals(csv_text, ";", {"code": "varchar(3)"}, {})

    assert [str(r) for r in found] == ["column code, line 2: 'EU;R' is 4 characters long, longer than varchar(3) allows"]


def test_a_value_spanning_lines_is_named_by_the_line_its_row_starts_on():
    csv_text = 'code,note\nUSD,"two\nlines"\nEURO,x\n'

    assert [r.line for r in refusals(csv_text, ",", {"code": "char(3)"}, {})] == [4]


def test_a_leading_byte_order_mark_is_not_part_of_the_first_column_name():
    assert len(refusals("\ufeffcode\nEURO\n", ",", {"code": "varchar(3)"}, {})) == 1


def test_a_table_column_is_matched_to_the_csv_column_by_name_in_any_case():
    assert len(refusals("Code\nEURO\n", ",", {}, {"code": "varchar(3)"})) == 1


def test_a_type_no_rule_knows_is_not_checked():
    assert _one_column(["{not json", "anything"], declared="json", table_type="uuid") == []


def test_both_types_apply_and_the_declared_length_survives_a_table_type_without_one():
    # DuckDB reports VARCHAR and Iceberg varchar for a column the seed declares varchar(3).
    assert _one_column(["EUR", "EURO"], declared="varchar(3)", table_type="VARCHAR") == [
        "column v, line 3: 'EURO' is 4 characters long, longer than varchar(3) allows"
    ]


# (type name as an engine reports or a seed declares it, a value that fits, a value that does not)
SPELLINGS = [
    # Postgres (format_type) and Redshift
    ("character varying(3)", "EUR", "EURO"),
    ("character(3)", "EUR", "EURO"),
    ("numeric(6,2)", "1234.56", "12345.6"),
    ("smallint", "32767", "32768"),
    ("integer", "2147483647", "2147483648"),
    ("bigint", "9223372036854775807", "9223372036854775808"),
    ("double precision", "1e308", "1e309"),
    ("real", "3.4e38", "3.5e38"),
    ("timestamp without time zone", "2024-01-31 10:00:00", "2024/01/31 10:00:00"),
    ("timestamp with time zone", "2024-01-31 10:00:00+02:00", "noon"),
    ("time without time zone", "10:00:00", "25:00:00"),
    # Trino (Iceberg)
    ("varchar(3)", "EUR", "EURO"),
    ("decimal(6,2)", "-1234.56", "-12345.6"),
    ("tinyint", "127", "128"),
    ("timestamp(6)", "2024-01-31 10:00:00.123456", "2024-13-01 00:00:00"),
    ("timestamp(6) with time zone", "2024-01-31 10:00:00+00:00", "x"),
    # DuckDB
    ("VARCHAR(3)", "EUR", "EURO"),
    ("DECIMAL(6,2)", "0.5", "123456"),
    ("HUGEINT", "170141183460469231731687303715884105727", "170141183460469231731687303715884105728"),
    ("UTINYINT", "255", "-1"),
    ("TIMESTAMP WITH TIME ZONE", "2024-01-31T10:00:00Z", "2024-01-31 25:00:00"),
    ("BOOLEAN", "true", "maybe"),
    # Snowflake
    ("NUMBER(38,0)", "12345678901234567890", "1.5e40"),
    ("TIMESTAMP_NTZ(9)", "2024-01-31 10:00:00", "soon"),
    # BigQuery
    ("STRING(3)", "EUR", "EURO"),
    ("INT64", "-9223372036854775808", "-9223372036854775809"),
    ("FLOAT64", "1.5", "one"),
    ("BIGNUMERIC(10,2)", "12345678.90", "123456789.00"),
    ("BOOL", "false", "nope"),
    ("DATETIME", "2024-01-31 10:00:00", "2024-01-31 10:00:61"),
    ("DATE", "2024-01-31", "2024-01-32"),
]


@pytest.mark.parametrize(("type_name", "fits", "does_not_fit"), SPELLINGS)
def test_every_engines_spelling_of_a_type_has_its_rule(type_name, fits, does_not_fit):
    rule = rule_for(type_name)

    assert rule is not None, f"no rule for {type_name}"
    assert rule(fits) is None
    assert rule(does_not_fit) is not None


@pytest.mark.parametrize("type_name", ["text", "varchar", "VARCHAR", "STRING", "json", "uuid", "numeric", "integer[]"])
def test_a_type_without_a_bound_or_a_rule_checks_only_what_it_can(type_name):
    rule = rule_for(type_name)

    assert rule is None or rule("12") is None


def test_null_in_any_case_and_with_blanks_around_it_is_null_as_dbt_reads_it():
    assert _one_column(["NULL", " null ", "Null", "  "], declared="integer", table_type="integer") == []


def test_a_decimal_too_large_to_round_is_refused_not_crashed():
    assert _one_column(["1e2000"], declared="decimal(10,2)", table_type="decimal(10,2)") == [
        "column v, line 2: '1e2000' has more digits before the point than decimal(10,2) holds (8)"
    ]


def test_a_declared_integer_column_takes_only_whole_numbers_written_as_digits():
    # The engine reads a declared column's text: Postgres refuses '3.0' and '1e3' for an integer.
    assert _one_column(["3", " -7 ", "3.0", "1e3"], declared="integer", table_type="integer") == [
        "column v, line 4: '3.0' is not an integer, as integer needs",
        "column v, line 5: '1e3' is not an integer, as integer needs",
    ]


@pytest.mark.parametrize("table_type", ["bigint", "NUMBER(38,0)", "INT64"])
def test_the_tables_type_decides_the_range_whatever_the_seed_declared(table_type):
    # A seed may declare "integer" on an engine whose integer is 64 bits wide (BigQuery's INT64,
    # Snowflake's NUMBER(38,0)): the type the warehouse reports for the column decides the range.
    assert _one_column(["9999999999"], declared="integer", table_type=table_type) == []


def test_without_a_table_type_the_declared_type_decides():
    assert _one_column(["9999999999"], declared="integer") == [
        "column v, line 2: '9999999999' is out of the range of integer (-2147483648 to 2147483647)"
    ]


@pytest.mark.parametrize(("declared", "table_type"), [
    ("decimal(10,2)", "decimal(10,2)"), ("integer", "integer"), ("double precision", "double precision"),
])
def test_a_number_too_large_to_read_is_refused_not_crashed(declared, table_type):
    assert len(_one_column(["1e9999999999999999999"], declared=declared, table_type=table_type)) == 1


@pytest.mark.parametrize("value", ["\u0663", "\u00a07", "\uff17"])
def test_a_declared_number_takes_ascii_digits_and_blanks_only(value):
    # Arabic-Indic three, a no-break space before 7, a full-width 7: no engine reads them.
    assert len(_one_column([value], declared="integer", table_type="integer")) == 1
    assert len(_one_column([value], declared="decimal(6,2)", table_type="decimal(6,2)")) == 1


def test_a_declared_single_precision_float_keeps_its_bound_where_the_engine_names_it_float():
    # DuckDB reports its 4-byte float as FLOAT, the name Snowflake gives its 8-byte one.
    assert _one_column(["3.4e38", "1e39"], declared="real", table_type="FLOAT") == [
        "column v, line 3: '1e39' is out of the range of real"
    ]


def test_an_undeclared_column_keeps_dbts_reading_of_its_values_for_its_bound():
    # dbt read these values itself and typed the column integer; only the range refuses one.
    value = "\u00a030000000000"
    assert _one_column([value], table_type="integer") == [
        f"column v, line 2: {value!r} is out of the range of integer (-2147483648 to 2147483647)"
    ]


@pytest.mark.parametrize("value", ["1e-9999999999999999999", "0e9999999999999999999", "-0e9999999999999999999"])
def test_a_tiny_or_zero_number_with_a_huge_exponent_fits(value):
    assert _one_column([value], declared="decimal(10,2)", table_type="decimal(10,2)") == []
    assert _one_column([value], declared="double precision", table_type="double precision") == []


@pytest.mark.parametrize("value", ["20240131", "2024-W05-3", "2024-031"])
def test_a_date_is_written_year_month_day_with_dashes(value):
    assert len(_one_column([value], declared="date", table_type="date")) == 1
    assert len(_one_column([value], declared="timestamp", table_type="timestamp")) == 1


def test_a_timestamp_takes_the_common_iso_forms_every_engine_reads():
    ok = ["2024-01-31 10:00", "2024-01-31T10:00:00", "2024-01-31 10:00:00.5", "2024-01-31 10:00:00+02",
          "2024-01-31 10:00:00+0200", "2024-01-31 10:00:00Z", "2024-01-31"]
    assert _one_column([*ok, "2024-01-31T10"], declared="timestamp", table_type="timestamp") == [
        "column v, line 9: '2024-01-31T10' is not a timestamp, as timestamp needs"
    ]

