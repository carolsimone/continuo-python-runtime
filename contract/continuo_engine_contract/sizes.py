"""How much a column type holds, and whether every value of one type fits in another.

A release check asks it twice, with one rule each for every engine. :meth:`ColumnType.fit_in`
compares the columns a dbt model's SQL gives with the ones its enforced dbt contract declares.
:meth:`ColumnType.holds` compares the columns of two tables: the one a node has in production
and the one a new release would create. :func:`column_type` reads a type from the name the
engine gives it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

# The most digits a number has on Trino and DuckDB. Both give this size to a number whose
# size they do not know, such as a sum(), where Postgres gives a number with no size. A
# release check tells a team to write this size in the dbt contract of such a number. So on
# every engine ColumnType.fit_in takes a number this large, among the values of a query, for
# one with no known size. In the column of a table it is a size like any other.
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
    """It rounds a number with more decimals. It refuses only the very largest values, the ones
    that rounding gives one more digit before the point than it holds: 99.999 becomes 100.00."""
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

    def holds(self, other: ColumnType) -> bool:
        """Whether a column of this type keeps every value of a column of type *other* as it is.

        Both types are the ones of a table, so both sizes are known: 38 digits are a size like
        any other here, and not the sign of a number whose size nobody knows, as in
        :meth:`fit_in`. Two kinds of type never hold each other's values, nor do two texts that
        keep a value in another way: a ``char`` fills it up with blanks, a ``name`` cuts it.
        """
        if self.kind is not other.kind:
            return False
        if self.name != other.name and self.kind is TypeKind.TEXT and {self.name, other.name} not in _ONE_TEXT:
            return False
        if self.size is None or other.size is None:
            return self.size is None
        if self.kind is TypeKind.NUMBER:
            return other.before_point <= self.before_point and (other.decimals or 0) <= (self.decimals or 0)
        return other.size <= self.size

    def fit_in(self, column: ColumnType) -> Fit:
        """What a column of type *column* does with the values of this type, when a query gives them."""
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
        if self.before_point > column.before_point:
            return Fit.TOO_LARGE
        return Fit.ROUNDED if rounded else Fit.FITS


# The names Postgres, Trino and DuckDB give the types that are compared, in lower case.
_TEXTS = {
    "character varying": "varchar", "varchar": "varchar", "text": "text", "name": "name",
    "character": "char", "char": "char", "bpchar": "bpchar",
}
# Postgres has two names for each of these types: a text is a varchar with no size, and a bpchar
# a char with none. The word char alone is a char(1) there.
_ONE_TEXT = ({"varchar", "text"}, {"char", "bpchar"})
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
