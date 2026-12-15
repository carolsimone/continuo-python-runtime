"""The rules a changed seed's CSV values must meet: each value fits its column's type.

A release check builds a changed seed's candidate table with no rows, so no
engine ever sees the seed's values there; the ``check_seed`` op
(:mod:`~continuo_python_runtime.validation.check_seed`) reads them with these
rules instead, before production loads them.

Each value is checked against the type of its column in the seed's candidate
table, as the warehouse names it: the engine's own type decides the value's
kind and its bounds, so a type name that means another size on another engine
(``integer`` is BigQuery's ``INT64``) is never read with the wrong one. The type
the seed declares (its ``column_types`` in the compile's manifest) adds the
bounds the table's type name can lose: a string's length (DuckDB ignores
``varchar(n)`` and Iceberg has no ``varchar(n)``), and a 4-byte float's range
(DuckDB names its 4-byte float ``FLOAT``, Snowflake its 8-byte one). A column the table does not
report is checked against its declared type alone. A column the seed does not
declare has the type dbt chose from its values.

Type names are read without regard to the engine: the common SQL spellings of
Postgres, Trino, DuckDB, Snowflake, BigQuery and Redshift map to one rule each
(:func:`rule_for`). A type no rule knows (``json``, ``uuid``, an array, ...) is
not checked.

The CSV is read as dbt reads a seed: UTF-8 with a leading BOM dropped, its
first row the header, the seed's delimiter, and a cell that is empty, blank or
``null`` in any case a NULL, which every type takes. A value of a declared
column reaches the engine as text, so it must be written in the standard form
of its type, which every engine reads: an integer as digits, a decimal or a
float as a number, a date as YYYY-MM-DD, with a time and a zone after it for
a timestamp, a time as hh:mm[:ss[.f]]. A looser form one
engine alone takes (Postgres's month-first date, a string whose extra length is
trailing blanks) is refused.
"""
from __future__ import annotations

import csv
import datetime
import decimal
import io
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

# Longest stretch of a value a refusal quotes.
_MAX_QUOTED = 100


@dataclass(frozen=True)
class Refusal:
    """One value that does not fit its column's type."""

    column: str
    line: int
    value: str
    reason: str

    def __str__(self) -> str:
        shown = self.value if len(self.value) <= _MAX_QUOTED else self.value[:_MAX_QUOTED] + "..."
        return f"column {self.column}, line {self.line}: {shown!r} {self.reason}"


# A rule returns why a (non-NULL) value does not fit the type it was made for,
# or None when it fits.
Rule = Callable[[str], str | None]

_STRING = re.compile(
    r"(character varying|char varying|varchar|nvarchar|character|char|nchar|bpchar|string|text)"
    r"(?:\s*\(\s*(\d+)\s*\))?"
)
_DECIMAL = re.compile(r"(decimal|numeric|number|dec|bignumeric|bigdecimal)(?:\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?")
_FLOAT = re.compile(r"(real|float4|float32|float8|float64|float|double precision|double)(?:\s*\(\s*\d+\s*\))?")
_SINGLE_FLOATS = {"real", "float4", "float32"}
_BOOLEAN = {"boolean", "bool"}
_DATE = {"date"}
_TIMESTAMP = re.compile(
    r"(timestamp|datetime|timestamptz|timestamp_ntz|timestamp_ltz|timestamp_tz|timestamp_s|timestamp_ms|timestamp_ns)"
    r"(?:\s*\(\s*\d+\s*\))?(?: (?:with|without) (?:local )?time zone)?"
)
_TIME = re.compile(r"(time|timetz)(?:\s*\(\s*\d+\s*\))?(?: (?:with|without) time zone)?")

# The whole numbers each integer type holds, by every spelling the supported and
# expected engines report.
_INTEGERS: dict[str, tuple[int, int]] = {}
for _names, _bits in (
    (("tinyint", "int1", "byteint"), 8),
    (("smallint", "int2", "int16", "short"), 16),
    (("integer", "int", "int4", "int32", "signed"), 32),
    (("bigint", "int8", "int64", "long"), 64),
    (("hugeint", "int128"), 128),
):
    for _name in _names:
        _INTEGERS[_name] = (-(2 ** (_bits - 1)), 2 ** (_bits - 1) - 1)
for _names, _bits in (
    (("utinyint", "uint8"), 8),
    (("usmallint", "uint16"), 16),
    (("uinteger", "uint32"), 32),
    (("ubigint", "uint64"), 64),
    (("uhugeint", "uint128"), 128),
):
    for _name in _names:
        _INTEGERS[_name] = (0, 2**_bits - 1)

_NUMBER_PATTERN = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
# A declared column's text: ASCII only, since no engine reads another script's
# digits or a no-break space.
_NUMBER = re.compile(_NUMBER_PATTERN, re.ASCII)
# An undeclared column's value as dbt reads it, with Python's Decimal: any
# script's digits.
_DBT_NUMBER = re.compile(_NUMBER_PATTERN)
# The date and time forms every engine reads: YYYY-MM-DD, then optionally a
# time (hh:mm, seconds and a fraction optional) and a zone (Z or +hh[[:]mm]).
_TIME_PATTERN = r"\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?"
_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]" + _TIME_PATTERN + ")?", re.ASCII)
_TIME_TEXT = re.compile(_TIME_PATTERN, re.ASCII)
_INTEGER_TEXT = re.compile(r"\s*[+-]?\d+\s*", re.ASCII)
# The blanks an engine skips around a value: ASCII ones only.
_ASCII_BLANKS = " \t\n\r\f\v"
# Float values that are not numerals, which engines take as text.
_FLOAT_WORDS = {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
_BOOLEAN_WORDS = {"t", "true", "y", "yes", "on", "1", "f", "false", "n", "no", "off", "0"}
_MAX_SINGLE = 3.4028234663852886e38
# A context wide enough for any decimal a CSV holds, so rounding never loses digits.
_WIDE = decimal.Context(prec=1000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _normalize(type_name: str) -> str:
    """*type_name* in lower case, its blanks folded to one space, trimmed."""
    return " ".join(type_name.lower().split())


def rule_for(type_name: str, *, declared: bool = True) -> Rule | None:
    """The rule of *type_name*, or None when no rule knows the type or it bounds nothing.

    *declared* says how the value reaches the engine. True for a column the
    seed declares: dbt passes the CSV's text, which the engine reads strictly,
    so a value not written in the standard form of the type is refused. False
    for a column dbt typed itself from the CSV's values: every value already
    reads as that type, the way dbt reads it (a number may hold "," group
    separators), so only a bound (a length, a precision, a range) can refuse it.
    """
    name = _normalize(type_name)
    if m := _STRING.fullmatch(name):
        return None if m.group(2) is None else _max_length(int(m.group(2)), name)
    if name in _INTEGERS:
        low, high = _INTEGERS[name]
        return _integer(low, high, name, declared)
    if m := _DECIMAL.fullmatch(name):
        precision = int(m.group(2)) if m.group(2) else None
        return _decimal(precision, int(m.group(3) or 0), name, declared)
    if m := _FLOAT.fullmatch(name):
        return _float(m.group(1) in _SINGLE_FLOATS, name, declared)
    if not declared:
        return None
    if name in _BOOLEAN:
        return _parsed(_is_boolean, "a boolean", name)
    if name in _DATE:
        return _parsed(_is_date, "a date", name)
    if _TIMESTAMP.fullmatch(name):
        return _parsed(_is_timestamp, "a timestamp", name)
    if _TIME.fullmatch(name):
        return _parsed(_is_time, "a time", name)
    return None


def string_length(type_name: str) -> int | None:
    """The length of *type_name* when it is a string type that bounds one, else None."""
    m = _STRING.fullmatch(_normalize(type_name))
    return int(m.group(2)) if m and m.group(2) is not None else None


def _not_a_number(name: str, declared: bool) -> str | None:
    """Why a value that does not read as a number does not fit *name*; None for an undeclared column."""
    return f"is not a number, as {name} needs" if declared else None


def _max_length(n: int, name: str) -> Rule:
    def rule(value: str) -> str | None:
        if len(value) > n:
            return f"is {len(value)} characters long, longer than {name} allows"
        return None

    return rule


def _number(value: str, declared: bool) -> decimal.Decimal | None:
    """*value* as a number, or None when it is not one.

    A declared column's value is read as the engine reads its text: ASCII digits
    with ASCII blanks around them. An undeclared column's value is read as dbt
    read it: Python's blanks stripped, "," separators dropped, any script's
    digits. A number whose exponent no decimal holds is zero when it is zero or
    tiny, else an infinity of its sign.
    """
    if declared:
        text = value.strip(_ASCII_BLANKS)
        if not _NUMBER.fullmatch(text):
            return None
    else:
        text = value.strip().replace(",", "")
        if not _DBT_NUMBER.fullmatch(text):
            return None
    try:
        return decimal.Decimal(text)
    except decimal.InvalidOperation:
        mantissa, _, exponent = text.lower().partition("e")
        if all(c in "+-.0" for c in mantissa) or exponent.startswith("-"):
            return decimal.Decimal(0)
        return decimal.Decimal("-Infinity" if mantissa.startswith("-") else "Infinity")


def _integer(low: int, high: int, name: str, declared: bool) -> Rule:
    def rule(value: str) -> str | None:
        if declared and not _INTEGER_TEXT.fullmatch(value):
            return f"is not an integer, as {name} needs"
        number = _number(value, declared)
        if number is None or number != number.to_integral_value(context=_WIDE):
            return None
        if not low <= number <= high:
            return f"is out of the range of {name} ({low} to {high})"
        return None

    return rule


def _decimal(precision: int | None, scale: int, name: str, declared: bool) -> Rule:
    def rule(value: str) -> str | None:
        number = _number(value, declared)
        if number is None:
            return _not_a_number(name, declared)
        if precision is None:
            return None
        # The engine rounds to the scale first, half away from zero, then counts.
        try:
            rounded = number.quantize(
                decimal.Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP, context=_WIDE
            )
        except decimal.InvalidOperation:
            return f"has more digits before the point than {name} holds ({precision - scale})"
        digits = rounded.copy_abs().adjusted() + 1 if rounded.copy_abs() >= 1 else 0
        if digits > precision - scale:
            return f"has {digits} digits before the point, more than {name} holds ({precision - scale})"
        return None

    return rule


def _float(single: bool, name: str, declared: bool) -> Rule:
    def rule(value: str) -> str | None:
        if value.strip(_ASCII_BLANKS).lower() in _FLOAT_WORDS:
            return None
        number = _number(value, declared)
        if number is None:
            return _not_a_number(name, declared)
        if not number.is_finite():
            return f"is out of the range of {name}"
        limit = _MAX_SINGLE if single else float("inf")
        magnitude = abs(float(number))
        if magnitude > limit or magnitude == float("inf"):
            return f"is out of the range of {name}"
        return None

    return rule


def _parsed(reads: Callable[[str], bool], what: str, name: str) -> Rule:
    def rule(value: str) -> str | None:
        return None if reads(value.strip(_ASCII_BLANKS)) else f"is not {what}, as {name} needs"

    return rule


def _is_boolean(value: str) -> bool:
    return value.lower() in _BOOLEAN_WORDS


def _is_date(value: str) -> bool:
    """Whether *value* is a date as YYYY-MM-DD, a time after it allowed."""
    return _is_timestamp(value)


def _is_timestamp(value: str) -> bool:
    """Whether *value* is a date as YYYY-MM-DD, optionally with a time and a zone, that exists."""
    if not _DATE_TIME.fullmatch(value):
        return False
    try:
        datetime.datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


def _is_time(value: str) -> bool:
    if not _TIME_TEXT.fullmatch(value):
        return False
    try:
        datetime.time.fromisoformat(value)
        return True
    except ValueError:
        return False


def _is_null(value: str) -> bool:
    """Whether dbt reads *value* as NULL: a cell that is empty, blank or ``null`` in any case."""
    return value.strip().lower() in ("", "null")


def refusals(
    csv_text: str,
    delimiter: str,
    declared: Mapping[str, str],
    table_types: Mapping[str, str],
) -> list[Refusal]:
    """Every value of the CSV that does not fit its declared type or its table type, in file order.

    *declared* maps a CSV column to the type the seed declares for it;
    *table_types* maps a column of the candidate table to the type the warehouse
    names, matched to a CSV column by its exact name, else by its name in lower
    case. The table's type decides a value's kind and bounds, and a bound of
    the declared type that the table's type name can lose applies too (a
    string's length; a declared 4-byte float's range, whatever float the table
    reports); a column the table does not report is checked against its
    declared type. A line is the CSV's line
    where the value's row starts, the header being line 1.
    """
    reader = csv.reader(io.StringIO(csv_text.removeprefix("\ufeff"), newline=""), delimiter=delimiter)
    header = next(reader, [])
    by_lower = {name.lower(): type_name for name, type_name in table_types.items()}
    rules = [_column_rules(declared.get(column), table_types.get(column, by_lower.get(column.lower())))
             for column in header]

    found: list[Refusal] = []
    line = reader.line_num + 1
    for row in reader:
        for column, column_rules, value in zip(header, rules, row, strict=False):
            if _is_null(value):
                continue
            for rule in column_rules:
                reason = rule(value)
                if reason is not None:
                    found.append(Refusal(column, line, value, reason))
                    break
        line = reader.line_num + 1
    return found


def _is_single_float(type_name: str) -> bool:
    """Whether *type_name* is a 4-byte float."""
    m = _FLOAT.fullmatch(_normalize(type_name))
    return m is not None and m.group(1) in _SINGLE_FLOATS


def _column_rules(declared_type: str | None, table_type: str | None) -> list[Rule]:
    """The rules of one column, the declared length first: see :func:`refusals`."""
    if not table_type:
        rule = rule_for(declared_type) if declared_type else None
        return [rule] if rule is not None else []
    rules: list[Rule] = []
    length = string_length(declared_type) if declared_type else None
    if length is not None and string_length(table_type) is None:
        rules.append(_max_length(length, _normalize(declared_type or "")))
    if declared_type and _is_single_float(declared_type) and _FLOAT.fullmatch(_normalize(table_type)):
        # DuckDB names its 4-byte float FLOAT, Snowflake its 8-byte one.
        rules.append(_float(True, _normalize(declared_type), True))
    rule = rule_for(table_type, declared=declared_type is not None)
    if rule is not None:
        rules.append(rule)
    return rules
