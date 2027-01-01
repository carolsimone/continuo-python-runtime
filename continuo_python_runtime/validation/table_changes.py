"""What a release changes in the table of a node that keeps its rows.

The table of a dbt incremental model, and the one of a Python node that appends or upserts,
keeps its rows from run to run, and its old columns and types with them, also when the node's
code changes. A release check builds the node's table empty in the candidate schema, which is
what a new table would look like. Beside production's table it shows, before any run, which
columns the next run does not find as its code wants them.

The two tables are compared, and never the node's SQL: a model with an enforced dbt contract
has the types of the contract, whatever its SQL gives. What a change needs is continuo's to
decide. This module says what differs, and what the warehouse can do in place.
"""
import json
import logging
from bisect import bisect_right
from collections.abc import Callable, Iterable, Sequence
from itertools import accumulate
from typing import Any, NamedTuple

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    LiveColumn,
    TypeComparison,
)

from continuo_python_runtime.validation.warehouse_read import LookupFailed, first_line, live_columns

logger = logging.getLogger("validation_table_changes")

# The most characters the changes of one table take in a result block: about 400 changes.
# continuo's worker drops a whole block over 96 KiB.
_MAX_TEXT = 56 * 1024


class ColumnChange(NamedTuple):
    """One column that the new table has in another way than production's table.

    *name* is the column as production's table spells it, or the new table for an added one.
    *change* is ``added``, ``removed``, ``wider`` (the new type holds every value of the old
    one), ``smaller`` (the other way round) or ``retyped`` (neither). A type is its short name
    (``varchar(10)``, ``decimal(12,2)``), which the warehouse takes too, or the warehouse's own
    for one with no size; it is empty on the side that has no such column. *in_place* says
    whether the warehouse makes the change in production's table without writing a row again.
    """

    name: str
    change: str
    production_type: str = ""
    release_type: str = ""
    in_place: bool = False


def changes_to_production(
    adapter: object,
    prod_schema: str,
    candidate_schema: str,
    table: str,
    tables: Iterable[tuple[str, str]],
    built: Sequence[LiveColumn] | None = None,
) -> list[dict[str, Any]]:
    """What the empty *table* in *candidate_schema* changes in production's, as a result block lists it.

    Nothing when *prod_schema* holds no table of that name, and when a view has the name: dbt drops
    such a view and creates the table as built. *built* are the columns of the empty table when the
    caller has read them, and *tables* the ones of :func:`changed_columns`.

    Raises:
        LookupFailed: If the warehouse does not answer for one of the two tables.
    """
    if not isinstance(adapter, TypeComparison):
        logger.warning("%s cannot compare the table %s with production's: it is no TypeComparison",
                       type(adapter).__name__, table)
        return []
    production = live_columns(adapter, prod_schema, table)
    if production is None:
        logger.info("%s.%s does not exist yet: nothing to compare", prod_schema, table)
        return []
    if built is None and (built := live_columns(adapter, candidate_schema, table)) is None:
        raise LookupFailed(f"could not look up {candidate_schema}.{table}: it does not exist")
    changes = changed_columns(adapter, production, built, candidate_schema, tables)
    if changes and _is_view(adapter, prod_schema, table):
        logger.info("%s.%s is a view, which makes place for the new table: nothing to compare", prod_schema, table)
        return []
    for change in changes:
        logger.warning("%s.%s: the column %s %s", prod_schema, table, change.name, _said_of(change))
    return _that_fit_in_a_block(f"{prod_schema}.{table}", changes)


def _is_view(adapter: TypeComparison, schema: str, table: str) -> bool:
    try:
        return bool(adapter.is_view(schema, table))
    except Exception as exc:
        raise LookupFailed(f"could not look up {schema}.{table}: {first_line(exc)}") from exc


def _said_of(change: ColumnChange) -> str:
    if change.change == "added":
        return f"is new in this release ({change.release_type})"
    if change.change == "removed":
        return f"is not in this release ({change.production_type})"
    how = ", a change in place" if change.in_place else ""
    return f"is {change.production_type}, and {change.release_type} in this release{how}"


def _that_fit_in_a_block(table: str, changes: Sequence[ColumnChange]) -> list[dict[str, Any]]:
    """*changes* as a result block lists them, or the first ones when the list is too long for a block.

    A list that leaves some out says of none that it is done in place: continuo changes the
    columns of a table only when it knows all of them.
    """
    listed = [change._asdict() for change in changes]
    fit = bisect_right(list(accumulate(len(json.dumps(entry)) + 2 for entry in listed)), _MAX_TEXT)
    if fit == len(listed):
        return listed
    logger.warning("%s: %d columns change, and the result block holds the first %d, none as a change in place",
                   table, len(listed), fit)
    return [{**entry, "in_place": False} for entry in listed[:fit]]


def changed_columns(
    adapter: TypeComparison,
    production: Sequence[LiveColumn],
    built: Sequence[LiveColumn],
    candidate_schema: str,
    tables: Iterable[tuple[str, str]],
) -> list[ColumnChange]:
    """How the columns *built* in *candidate_schema* differ from the ones of *production*'s table.

    The order of the columns is no difference, and neither is whether one may be empty. *tables*
    are the ``(schema, table)`` pairs the release check built too, as in ``CANDIDATE_TABLES``.
    """
    moved = sorted(tables, key=lambda pair: len(pair[1]), reverse=True)
    pairs, left = _matched(production, built, lambda name: _as_in_production(name, candidate_schema, moved))
    found = []
    for new, old in pairs:
        if old is None:
            name = _as_in_production(new.name, candidate_schema, moved)
            found.append(ColumnChange(name, "added", release_type=_shown(adapter, new.data_type)))
        elif change := _type_change(adapter, old.data_type, new.data_type):
            found.append(ColumnChange(
                old.name, change, _shown(adapter, old.data_type), _shown(adapter, new.data_type),
                adapter.changes_in_place(old.data_type, new.data_type),
            ))
    return found + [ColumnChange(old.name, "removed", _shown(adapter, old.data_type)) for old in left]


def _matched(
    production: Sequence[LiveColumn], built: Sequence[LiveColumn], as_in_production: Callable[[str], str]
) -> tuple[list[tuple[LiveColumn, LiveColumn | None]], list[LiveColumn]]:
    """Each column *built* with production's of the same name, or None, and production's that are left.

    The exact name comes first, so that two names that differ only in their letter case find
    their own column. Then any letter case does. The name DuckDB gives a column with no alias
    is matched without its quotes, which depend on the schema it holds.
    """
    left = {column.name: column for column in production}
    found: dict[str, LiveColumn] = {}

    def match(columns: Iterable[LiveColumn], key: Callable[[str], str]) -> None:
        by_key = {key(name): column for name, column in left.items()}
        for column in columns:
            if column.name not in found and (same := by_key.pop(key(as_in_production(column.name)), None)) is not None:
                found[column.name] = left.pop(same.name)

    match(built, str)
    match(built, str.casefold)
    match(
        [column for column in built if as_in_production(column.name) != column.name],
        lambda name: name.replace('"', "").casefold(),
    )
    return [(column, found.get(column.name)) for column in built], list(left.values())


def _as_in_production(name: str, candidate_schema: str, tables: Sequence[tuple[str, str]]) -> str:
    """*name* as a run in production gives it.

    DuckDB names a column with no alias after its expression, with the full name of each table in
    it: ``max(lake.analytics.orders.id)``. In a release check the schema is the candidate one.
    """
    if candidate_schema not in name:
        return name
    name = name.replace('"', "")
    for schema, table in tables:
        name = name.replace(f"{candidate_schema}.{table}", f"{schema}.{table}")
    return name


def _type_change(adapter: TypeComparison, old: str, new: str) -> str:
    """How a column of type *old* differs from one of type *new*, or ``""`` when it does not."""
    if old == new:
        return ""
    was, now = adapter.column_type(old), adapter.column_type(new)
    if was is None or now is None:
        return "retyped"
    wider, smaller = now.holds(was), was.holds(now)
    if wider and smaller:
        return ""
    return "wider" if wider else "smaller" if smaller else "retyped"


def _shown(adapter: TypeComparison, data_type: str) -> str:
    return str(adapter.column_type(data_type) or data_type)
