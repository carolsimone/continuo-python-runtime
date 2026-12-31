"""How much a column type holds, and whether every value of one type fits in another.

A release check compares the columns a dbt model's SQL gives with the ones its enforced dbt
contract declares. :func:`column_type` reads a type from the name the engine gives it, and
:meth:`ColumnType.fit_in` is the one rule for every engine.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

# The most digits a number has on Trino and DuckDB. Both give this size to a number whose
# size they do not know, such as a sum(), where Postgres gives a number with no size. A
# release check tells a team to write this size in the dbt contract of such a number, so on
# every engine a number this large counts as one with no known size.
LARGEST_DIGITS = 38


class TypeKind(Enum):
    """The kinds of type that are compared; a type is compared only with one of its own kind."""

    TEXT = "text"
    NUMBER = "number"
    INTEGER = "integer"
    FLOAT = "float"


class Fit(Enum):
    """What a column of one type does with the values of another."""

    FITS = "fits"
    """It holds every value unchanged."""
    ROUNDED = "rounded"
    """It holds every value, and rounds a number with more decimals, without an error."""
    TOO_LARGE = "too_large"
    """It refuses the largest values, which fails the load."""
    SIZE_UNKNOWN = "size_unknown"
    """It refuses a value that is too large, and the values' type does not say how large they get."""
    NOT_COMPARED = "not_compared"
    """The types are of two kinds."""


@dataclass(frozen=True)
class ColumnType:
    """A column type by how much it holds.

    *size* is the characters of a text, the digits of a number, or the bits of an integer
    or a float; None when the type names no size. *decimals* is how many of a number's
    digits come after the point, None when it names no size. ``str()`` gives the short
    name a message uses: ``varchar(50)``, ``decimal(12,2)``, ``integer``.
    """

    kind: TypeKind
    name: str
    size: int | None = None
    decimals: int | None = None

    def __str__(self) -> str:
        if self.size is None or self.kind in (TypeKind.INTEGER, TypeKind.FLOAT):
            return self.name
        decimals = "" if self.decimals is None else f",{self.decimals}"
        return f"{self.name}({self.size}{decimals})"

    @property
    def before_point(self) -> int:
        """How many of a number's digits come before the point, 0 when it names no size."""
        return (self.size or 0) - (self.decimals or 0)

    def fit_in(self, column: ColumnType) -> Fit:
        """What a column of type *column* does with the values of this type."""
        if self.kind is not column.kind:
            return Fit.NOT_COMPARED
        if column.size is None:
            return Fit.FITS
        if self.kind is TypeKind.NUMBER:
            return self._number_fit_in(column, column.size)
        if self.size is None:
            return Fit.SIZE_UNKNOWN
        return Fit.FITS if self.size <= column.size else Fit.TOO_LARGE

    def _number_fit_in(self, column: ColumnType, digits: int) -> Fit:
        """:meth:`fit_in` for a number, in a column of *digits* digits."""
        rounded = (self.decimals or 0) > (column.decimals or 0)
        if self.size is None or self.size >= LARGEST_DIGITS:
            if digits < LARGEST_DIGITS:
                return Fit.SIZE_UNKNOWN
            return Fit.ROUNDED if rounded else Fit.FITS
        # Rounding can carry one more digit before the point: 99.999 becomes 100.00.
        if self.before_point > column.before_point or (rounded and self.before_point == column.before_point):
            return Fit.TOO_LARGE
        return Fit.ROUNDED if rounded else Fit.FITS


# The names Postgres, Trino and DuckDB give the types that are compared, in lower case.
_TEXTS = {
    "character varying": "varchar", "varchar": "varchar", "text": "varchar", "name": "varchar",
    "character": "char", "char": "char", "bpchar": "char",
}
_INTEGER_BITS = {"tinyint": 8, "smallint": 16, "integer": 32, "bigint": 64, "hugeint": 128}
_FLOAT_BITS = {"real": 32, "float": 32, "double": 64, "double precision": 64}
_TYPE_NAME = re.compile(r"([a-z ]+?)(?:\((\d+)(?:, ?(-?\d+))?\))?")


def column_type(name: str) -> ColumnType | None:
    """The type the engine calls *name*, or None for one that is not compared.

    Not compared are a boolean, a date, a time, a type built of others (an array, a row) and
    every type with another name.
    """
    match = _TYPE_NAME.fullmatch(name.lower())
    if match is None:
        return None
    base, size = match[1], int(match[2]) if match[2] else None
    if base in _TEXTS:
        return ColumnType(TypeKind.TEXT, _TEXTS[base], size)
    if base in ("numeric", "decimal"):
        return ColumnType(TypeKind.NUMBER, "decimal", size, None if size is None else int(match[3] or 0))
    if base in _INTEGER_BITS:
        return ColumnType(TypeKind.INTEGER, base, _INTEGER_BITS[base])
    if base in _FLOAT_BITS:
        return ColumnType(TypeKind.FLOAT, base, _FLOAT_BITS[base])
    return None
