"""The one rule that says whether every value of a column type fits in another, by the names the engines report."""
import pytest

from continuo_engine_contract.sizes import Fit, TypeKind, column_type


@pytest.mark.parametrize(("name", "kind", "size", "decimals", "shown"), [
    # postgres, as format_type writes them
    ("character varying(50)", TypeKind.TEXT, 50, None, "varchar(50)"),
    ("character varying", TypeKind.TEXT, None, None, "varchar"),
    ("text", TypeKind.TEXT, None, None, "varchar"),
    ("name", TypeKind.TEXT, None, None, "varchar"),
    ("character(5)", TypeKind.TEXT, 5, None, "char(5)"),
    ("bpchar", TypeKind.TEXT, None, None, "char"),
    ("numeric(12,2)", TypeKind.NUMBER, 12, 2, "decimal(12,2)"),
    ("numeric(3,-2)", TypeKind.NUMBER, 3, -2, "decimal(3,-2)"),
    ("numeric", TypeKind.NUMBER, None, None, "decimal"),
    ("smallint", TypeKind.INTEGER, 16, None, "smallint"),
    ("double precision", TypeKind.FLOAT, 64, None, "double precision"),
    # trino, as a query's columns and information_schema write them
    ("varchar(50)", TypeKind.TEXT, 50, None, "varchar(50)"),
    ("char(5)", TypeKind.TEXT, 5, None, "char(5)"),
    ("decimal(38, 2)", TypeKind.NUMBER, 38, 2, "decimal(38,2)"),
    ("decimal(38,2)", TypeKind.NUMBER, 38, 2, "decimal(38,2)"),
    ("real", TypeKind.FLOAT, 32, None, "real"),
    # duckdb
    ("VARCHAR", TypeKind.TEXT, None, None, "varchar"),
    ("DECIMAL(12,2)", TypeKind.NUMBER, 12, 2, "decimal(12,2)"),
    ("HUGEINT", TypeKind.INTEGER, 128, None, "hugeint"),
    ("FLOAT", TypeKind.FLOAT, 32, None, "float"),
])
def test_it_reads_the_size_from_the_name_the_engine_gives(name, kind, size, decimals, shown):
    read = column_type(name)
    assert (read.kind, read.size, read.decimals, str(read)) == (kind, size, decimals, shown)


@pytest.mark.parametrize("name", [
    "", "boolean", "date", "uuid", "timestamp(6) with time zone", "UBIGINT", "mood",
    "character varying(10)[]", "DECIMAL(12,2)[]", "array(decimal(12, 2))", "row(a varchar(3))", "STRUCT(a DECIMAL(12,2))",
])
def test_a_type_with_no_size_it_compares_is_not_read(name):
    assert column_type(name) is None


@pytest.mark.parametrize(("given", "allowed", "fit"), [
    # text: a longer one is too large, and one with no size can be
    ("varchar(2)", "varchar(10)", Fit.FITS),
    ("varchar(10)", "varchar(10)", Fit.FITS),
    ("varchar(50)", "varchar(10)", Fit.TOO_LARGE),
    ("varchar(50)", "varchar", Fit.FITS),
    ("text", "varchar", Fit.FITS),
    ("text", "varchar(10)", Fit.SIZE_UNKNOWN),
    ("char(20)", "varchar(10)", Fit.TOO_LARGE),
    # numbers: the digits before the point decide, then the decimals
    ("numeric(12,2)", "numeric(12,2)", Fit.FITS),
    ("numeric(5,2)", "numeric(12,2)", Fit.FITS),
    ("numeric(5,2)", "numeric(14,4)", Fit.FITS),
    ("numeric(12,2)", "numeric(5,2)", Fit.TOO_LARGE),
    ("numeric(12,2)", "numeric(12,4)", Fit.TOO_LARGE),
    ("numeric(12,4)", "numeric(12,2)", Fit.ROUNDED),
    ("numeric(5,3)", "numeric(4,2)", Fit.TOO_LARGE),  # 99.999 rounds to 100.00
    ("numeric(5,0)", "numeric(3,-2)", Fit.TOO_LARGE),  # 99999 rounds to 100000
    ("numeric(12,2)", "numeric", Fit.FITS),
    # numbers with no known size: none at all, or the largest one, which a sum() gives
    ("numeric", "numeric", Fit.FITS),
    ("numeric", "numeric(12,2)", Fit.SIZE_UNKNOWN),
    ("numeric", "numeric(38,2)", Fit.FITS),
    ("decimal(38,2)", "decimal(12,2)", Fit.SIZE_UNKNOWN),
    ("decimal(38,2)", "decimal(12,4)", Fit.SIZE_UNKNOWN),
    ("decimal(38,2)", "decimal(38,2)", Fit.FITS),
    ("decimal(38,0)", "decimal(38,2)", Fit.FITS),
    ("decimal(38,4)", "decimal(38,2)", Fit.ROUNDED),
    # a known number in the largest one can still have too many digits before the point
    ("decimal(20,0)", "decimal(38,30)", Fit.TOO_LARGE),
    # integers and floats
    ("integer", "bigint", Fit.FITS),
    ("integer", "smallint", Fit.TOO_LARGE),
    ("real", "double precision", Fit.FITS),
    ("double precision", "real", Fit.TOO_LARGE),
    # another kind of type is never compared
    ("integer", "numeric(12,2)", Fit.NOT_COMPARED),
    ("integer", "varchar(10)", Fit.NOT_COMPARED),
])
def test_a_type_fits_when_every_value_does(given, allowed, fit):
    assert column_type(given).fit_in(column_type(allowed)) is fit
