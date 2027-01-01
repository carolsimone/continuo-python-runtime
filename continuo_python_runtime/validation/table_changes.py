"""What a release changes in an incremental table that production holds already.

An incremental table keeps its rows from run to run: the one of a dbt incremental model, of a dbt
snapshot, or of a Python node that appends or upserts. It keeps its old columns and types too, also
when the node's code changes. A release check builds the node's table empty in the candidate schema,
which is what a new table would look like. Beside production's table it shows, before any run, which
columns the next run does not find as its code wants them. continuo asks for it for every such node
but a snapshot.

The two tables are compared, and never the node's SQL: a model with an enforced dbt contract has the
types of the contract, whatever its SQL gives. What a change needs is continuo's to decide. This
module says what differs, and what the warehouse can do in place.
"""
import json
import logging
import os
import re
import string
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import StrEnum
from itertools import accumulate
from typing import Any, NamedTuple

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    LiveColumn,
    TypeComparison,
    UnreadableQueryError,
)
from sqlglot.dialects.dialect import Dialect, NormalizationStrategy

from continuo_python_runtime.validation.warehouse_read import LookupFailed, live_columns, looking_up, quoted

logger = logging.getLogger("validation_table_changes")

# The most characters the changes of one table take in a result block: about 400 changes.
# continuo's worker drops a whole block over 96 KiB.
_MAX_TEXT = 56 * 1024
# The most characters shown of a type that has no short name, such as a struct with all its
# fields, and how many of them come before the place where it differs from the other one.
_MAX_TYPE, _BEFORE_THE_DIFFERENCE = 200, 60
# DuckDB takes A to Z for a to z in a name, and keeps every other letter as it is.
_LOWER_CASE = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


class ChangeKind(StrEnum):
    """How a column of the new table differs from production's: continuo's vocabulary ``column_change_kind``."""

    ADDED = "added"
    """Production's table has no such column."""
    REMOVED = "removed"
    """The new table has no such column."""
    WIDER = "wider"
    """The new type holds every value of the old one, and more."""
    SMALLER = "smaller"
    """The old type holds every value of the new one, and more."""
    RETYPED = "retyped"
    """Every other change: to another kind of type, from or to a type that has no size to compare,
    or to a size that holds some more values and some less."""


class ColumnChange(NamedTuple):
    """One column that the new table has in another way than production's table.

    *name* is the column as production's table spells it, or the new table for an added one. A type
    is its short name (``varchar(10)``, ``decimal(12,2)``), which the warehouse takes too, or the
    warehouse's own for one that has none, cut when it is long; it is empty on the side that has no
    such column. *in_place* says whether the warehouse makes the change in production's table
    without writing a row again.
    """

    name: str
    kind: ChangeKind
    production_type: str = ""
    release_type: str = ""
    in_place: bool = False


def changes_to_production(
    adapter: object,
    engine: str,
    prod_schema: str,
    candidate_schema: str,
    table: str,
    built: Sequence[LiveColumn] | None = None,
    *,
    drops_a_view: bool = False,
) -> list[dict[str, Any]]:
    """What the empty *table* of *candidate_schema* changes in production's, as a result block lists it.

    Nothing when this login sees no table of that name in *prod_schema*. A view that has the name is
    compared as a table is, unless the node's run *drops_a_view* and creates the table new, as dbt's
    does. *built* are the columns of the empty table when the caller has read them, and *engine* is
    the name the adapter is installed under.

    Raises:
        LookupFailed: If the warehouse does not answer for one of the two tables.
    """
    if not isinstance(adapter, TypeComparison):
        logger.warning("%s cannot compare the table %s with production's: it is no TypeComparison",
                       type(adapter).__name__, table)
        return []
    production = _production_columns(adapter, prod_schema, table)
    if production is None:
        logger.info("this login sees no table %s.%s: nothing to compare", prod_schema, table)
        return []
    if built is None and (built := live_columns(adapter, candidate_schema, table)) is None:
        raise LookupFailed(f"could not look up {candidate_schema}.{table}: it does not exist")
    changes, types = _changed_columns(adapter, _Names(candidate_schema, _takes_any_letter_case(engine)), production, built)
    if not changes:
        return []
    with looking_up(prod_schema, table):
        kind = adapter.relation_kind(prod_schema, table)
        if kind == "view" and drops_a_view:
            logger.info("%s.%s is a view, which the run drops to create the table: nothing to compare", prod_schema, table)
            return []
        in_place = adapter.changes_in_place(prod_schema, table, types) if types and kind == "table" else set()
    changes = [change._replace(in_place=change.name in in_place) for change in changes]
    for change in changes:
        logger.warning("%s.%s: the column %s %s", prod_schema, table, change.name, _said_of(change))
    return _that_fit_in_a_block(f"{prod_schema}.{table}", changes)


def _production_columns(adapter: TypeComparison, schema: str, table: str) -> list[LiveColumn] | None:
    """The columns of production's table, or None when this login sees no such table.

    Trino's catalog lists no column of a table that it cannot load, as when a file of the table does
    not answer. A query of such a table fails, and one of a table that is not there is unreadable.

    Raises:
        LookupFailed: If the warehouse does not answer, or cannot load the table.
    """
    if (columns := live_columns(adapter, schema, table)) is not None:
        return columns
    with looking_up(schema, table):
        try:
            adapter.query_columns(f"SELECT * FROM {quoted(schema, table)}")
        except UnreadableQueryError:
            pass
    return None


def _said_of(change: ColumnChange) -> str:
    if change.kind is ChangeKind.ADDED:
        return f"is new in this release ({change.release_type})"
    if change.kind is ChangeKind.REMOVED:
        return f"is not in this release ({change.production_type})"
    how = ", a change in place" if change.in_place else ""
    return f"is {change.production_type}, and {change.release_type} in this release{how}"


def _that_fit_in_a_block(table: str, changes: Sequence[ColumnChange]) -> list[dict[str, Any]]:
    """*changes* as a result block lists them, or the first ones when the list is too long for a block.

    A list that leaves some out says of none that it is done in place: continuo changes the
    columns of a table only when it knows all of them.
    """
    listed = [change._asdict() for change in changes]
    ends = list(accumulate(len(json.dumps(entry)) + 2 for entry in listed))
    shown = bisect_right(ends, _MAX_TEXT)
    if shown == len(listed):
        return listed
    logger.warning("%s: %d columns change, and the result block holds the first %d, none as a change in place",
                   table, len(listed), shown)
    return [{**entry, "in_place": False} for entry in listed[:shown]]


class _Names:
    """Says which names of the release check are the names of the same things in production.

    Two engines put the schema of a table in another name. DuckDB names a column with no alias after
    its expression, ``max(lake.analytics.orders.id)``. Postgres has a type for the rows of each
    table, ``analytics.orders``, and leaves out a schema that is on the login's search path. In a
    release check the schema is the candidate one. It stands for any schema of production: the table
    can be one that the node reads through another.
    """

    _ANY_SCHEMA = r'(?:(?:"(?:[^"]|"")+"|[^\s.,()"]+)\.)?'

    def __init__(self, candidate_schema: str, any_letter_case: bool) -> None:
        self._schema = re.compile(rf'"?{re.escape(candidate_schema)}"?\.')
        self.any_letter_case = any_letter_case

    def without_schema(self, here: str) -> str:
        """*here* without the candidate schema, for a reader: what it is in production is not known."""
        return self._schema.sub("", here)

    def of_production(self, here: str, names: Iterable[str]) -> str | None:
        """The one of *names*, names of production, that *here* is, or None; *here* holds the candidate schema."""
        parts = self._schema.split(here)
        if len(parts) == 1:
            return None
        flags = re.ASCII | re.IGNORECASE if self.any_letter_case else 0
        name = re.compile(self._ANY_SCHEMA.join(map(re.escape, parts)), flags)
        return next((candidate for candidate in names if name.fullmatch(candidate)), None)


def _changed_columns(
    adapter: TypeComparison, names: _Names, production: Sequence[LiveColumn], built: Sequence[LiveColumn]
) -> tuple[list[ColumnChange], dict[str, tuple[str, str]]]:
    """How the columns *built* in the release check differ from *production*'s, and both types of each retyped one.

    The order of the columns is no difference, and neither is whether one may be empty. The types are
    in the engine's own names, by the column's name in production; no change says yet whether it is
    done in place.
    """
    changes: list[ColumnChange] = []
    types: dict[str, tuple[str, str]] = {}
    pairs, removed = _matched(production, built, names)
    for new, old in pairs:
        release_type = names.without_schema(new.data_type)
        if old is None:
            changes.append(ColumnChange(names.without_schema(new.name), ChangeKind.ADDED, release_type=_shown(adapter, release_type)))
        elif kind := _type_change(adapter, names, old.data_type, new.data_type):
            types[old.name] = (old.data_type, new.data_type)
            changes.append(ColumnChange(
                old.name, kind,
                _shown(adapter, old.data_type, beside=release_type), _shown(adapter, release_type, beside=old.data_type)))
    changes += [ColumnChange(old.name, ChangeKind.REMOVED, _shown(adapter, old.data_type)) for old in removed]
    return changes, types


def _takes_any_letter_case(engine: str) -> bool:
    """Whether two names that differ only in their letter case are one name on *engine*, in quotes too."""
    dialect = Dialect.get(engine)
    return dialect is not None and dialect.NORMALIZATION_STRATEGY is NormalizationStrategy.CASE_INSENSITIVE


def _matched(
    production: Sequence[LiveColumn], built: Sequence[LiveColumn], names: _Names
) -> tuple[list[tuple[LiveColumn, LiveColumn | None]], list[LiveColumn]]:
    """Each column *built* with production's of the same name, or None, and production's that are left.

    The exact name comes first, so two columns whose names differ only in their letter case find
    their own. Then any letter case does, where the engine takes it, and then a name that holds the
    candidate schema.
    """
    left = {column.name: column for column in production}
    found: dict[str, LiveColumn] = {}

    def match(same: Callable[[str], str | None]) -> None:
        for column in built:
            if column.name not in found and (name := same(column.name)) in left:
                found[column.name] = left.pop(name)

    match(lambda name: name)
    if names.any_letter_case:
        by_lower_case: Mapping[str, str] = {name.translate(_LOWER_CASE): name for name in left}
        match(lambda name: by_lower_case.get(name.translate(_LOWER_CASE)))
    match(lambda name: names.of_production(name, left))
    return [(column, found.get(column.name)) for column in built], list(left.values())


def _type_change(adapter: TypeComparison, names: _Names, old: str, new: str) -> ChangeKind | None:
    """How a column of production's type *old* differs from one of type *new*, or None when it does not."""
    if old == new or names.of_production(new, [old]):
        return None
    was, now = adapter.column_type(old), adapter.column_type(new)
    if was is None or now is None:
        return ChangeKind.RETYPED
    wider, smaller = now.holds(was), was.holds(now)
    if wider and smaller:
        return None
    return ChangeKind.WIDER if wider else ChangeKind.SMALLER if smaller else ChangeKind.RETYPED


def _shown(adapter: TypeComparison, data_type: str, *, beside: str = "") -> str:
    """The short name of a type, or its own name: a part of a long one, around where it differs from *beside*."""
    sized = adapter.column_type(data_type)
    if sized is not None or len(data_type) <= _MAX_TYPE:
        return str(sized or data_type)
    start = max(0, len(os.path.commonprefix([data_type, beside])) - _BEFORE_THE_DIFFERENCE)
    end = start + _MAX_TYPE
    return ("..." if start else "") + data_type[start:end] + ("..." if end < len(data_type) else "")
