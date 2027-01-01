"""What a release changes in an incremental table, the one of a dbt incremental model or of a Python
node that appends or upserts.

Such a table keeps its rows from run to run, and its old columns and types with them, also when the
node's code changes. A release check builds the node's table empty in the candidate schema, which is
what a new table would look like. Beside production's table it shows, before any run, which columns
the next run does not find as its code wants them.

The two tables are compared, and never the node's SQL: a model with an enforced dbt contract has the
types of the contract, whatever its SQL gives. What a change needs is continuo's to decide. This
module says what differs, and what the warehouse can do in place.
"""
import json
import logging
import os
import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import accumulate
from typing import Any, NamedTuple

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    LiveColumn,
    TypeComparison,
    UnreadableQueryError,
)
from sqlglot.dialects.dialect import Dialect, NormalizationStrategy

from continuo_python_runtime.validation.warehouse_read import LookupFailed, first_line, live_columns, quoted

logger = logging.getLogger("validation_table_changes")

# The most characters the changes of one table take in a result block: about 400 changes.
# continuo's worker drops a whole block over 96 KiB.
_MAX_TEXT = 56 * 1024
# The most characters shown of a type that has no short name, such as a struct with all its
# fields, and how many of them come before the place where it differs from the other one.
_MAX_TYPE, _BEFORE_THE_DIFFERENCE = 200, 60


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


@dataclass(frozen=True)
class CandidateSchema:
    """The schema a release check builds in, and the ``(schema, table)`` in production of each table it built there.

    *tables* are the pairs of ``CANDIDATE_TABLES``, in which continuo gives both names in lower case.
    """

    name: str
    tables: Sequence[tuple[str, str]] = ()

    def in_production(self, text: str) -> str:
        """*text*, the name of a column or of a type in this schema, as production gives it.

        Two engines put the schema of a table in such a name. DuckDB names a column with no alias
        after its expression, ``max(lake.analytics.orders.id)``. Postgres has a type for the rows
        of each table, ``analytics.orders``.
        """
        if self.name not in text:
            return text
        # The longest name first, because the name of one table can start with the name of another.
        for schema, table in sorted(self.tables, key=lambda pair: len(pair[1]), reverse=True):
            place = rf'"?{re.escape(self.name)}"?(?=\."?{re.escape(table)})'
            text = re.sub(place, schema.replace("\\", r"\\"), text, flags=re.IGNORECASE)
        return text

    def is_productions(self, here: str, production: str) -> bool:
        """Whether *here*, the name of a type in this schema, is the type that production names *production*."""
        moved = self.in_production(here)
        if moved == here:
            return here == production
        moved, production = moved.replace('"', ""), production.replace('"', "")
        # Postgres leaves out a schema that is on the login's search path.
        return moved == production or moved.endswith(f".{production}")


def changes_to_production(
    adapter: object,
    engine: str,
    prod_schema: str,
    candidate: CandidateSchema,
    table: str,
    built: Sequence[LiveColumn] | None = None,
    *,
    drops_a_view: bool = False,
) -> list[dict[str, Any]]:
    """What the empty *table* of *candidate* changes in production's, as a result block lists it.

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
    if built is None and (built := live_columns(adapter, candidate.name, table)) is None:
        raise LookupFailed(f"could not look up {candidate.name}.{table}: it does not exist")
    changes = changed_columns(adapter, engine, production, built, candidate)
    if changes and drops_a_view and _is_view(adapter, prod_schema, table):
        logger.info("%s.%s is a view, which the run drops to create the table: nothing to compare", prod_schema, table)
        return []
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
    try:
        adapter.query_columns(f"SELECT * FROM {quoted(schema, table)}")
    except UnreadableQueryError:
        pass
    except Exception as exc:
        raise LookupFailed(f"could not look up {schema}.{table}: {first_line(exc)}") from exc
    return None


def _is_view(adapter: TypeComparison, schema: str, table: str) -> bool:
    try:
        return bool(adapter.is_view(schema, table))
    except Exception as exc:
        raise LookupFailed(f"could not look up {schema}.{table}: {first_line(exc)}") from exc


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


def changed_columns(
    adapter: TypeComparison,
    engine: str,
    production: Sequence[LiveColumn],
    built: Sequence[LiveColumn],
    candidate: CandidateSchema,
) -> list[ColumnChange]:
    """How the columns *built* in the *candidate* schema differ from the ones of *production*'s table.

    The order of the columns is no difference, and neither is whether one may be empty.
    """
    pairs, left = _matched(production, built, candidate, _takes_any_letter_case(engine))
    found = []
    for new, old in pairs:
        release_type = candidate.in_production(new.data_type)
        if old is None:
            shown = _shown(adapter, release_type)
            found.append(ColumnChange(candidate.in_production(new.name), ChangeKind.ADDED, release_type=shown))
        elif not candidate.is_productions(new.data_type, old.data_type) and (
            kind := _type_change(adapter, old.data_type, release_type)
        ):
            found.append(ColumnChange(
                old.name, kind,
                _shown(adapter, old.data_type, beside=release_type), _shown(adapter, release_type, beside=old.data_type),
                adapter.changes_in_place(old.data_type, release_type),
            ))
    return found + [ColumnChange(old.name, ChangeKind.REMOVED, _shown(adapter, old.data_type)) for old in left]


def _takes_any_letter_case(engine: str) -> bool:
    """Whether two names that differ only in their letter case are one name on *engine*, in quotes too."""
    dialect = Dialect.get(engine)
    return dialect is not None and dialect.NORMALIZATION_STRATEGY is NormalizationStrategy.CASE_INSENSITIVE


def _matched(
    production: Sequence[LiveColumn], built: Sequence[LiveColumn], candidate: CandidateSchema, any_letter_case: bool
) -> tuple[list[tuple[LiveColumn, LiveColumn | None]], list[LiveColumn]]:
    """Each column *built* with production's of the same name, or None, and production's that are left.

    The exact name comes first, so two columns whose names differ only in their letter case find
    their own. Then *any_letter_case* does, where the engine takes it. A name that holds the
    candidate schema is matched without its quotes, which depend on the schema in it.
    """
    names = {column.name: candidate.in_production(column.name) for column in built}
    left = {column.name: column for column in production}
    found: dict[str, LiveColumn] = {}

    def match(columns: Iterable[str], key: Callable[[str], str]) -> None:
        by_key = {key(name): column for name, column in left.items()}
        for name in columns:
            if name not in found and (same := by_key.pop(key(names[name]), None)) is not None:
                found[name] = left.pop(same.name)

    match(names, str)
    if any_letter_case:
        match(names, str.casefold)
        match((name for name in names if names[name] != name), lambda name: name.replace('"', "").casefold())
    return [(column, found.get(column.name)) for column in built], list(left.values())


def _type_change(adapter: TypeComparison, old: str, new: str) -> ChangeKind | None:
    """How a column of type *old* differs from one of type *new*, or None when it does not."""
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
