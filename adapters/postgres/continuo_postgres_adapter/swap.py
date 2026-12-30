"""Give a new, filled table the name of the one it replaces, inside the load's transaction.

A view and a table are bound to each other in postgres, so the old table goes
with ``DROP TABLE ... CASCADE``, as dbt's does, and takes every object that
reads it along, also one of another login in a schema this one does not own.
Then the caller's views are created again on the new table, and the rights and
policies of the old table and views are set on the new ones. Everything is one
transaction: a reader sees the old table or the new one.
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from continuo_engine_contract.views import (  # type: ignore[import-untyped]
    ViewDefinition,
    views_to_create_again,
)
from psycopg2 import errors as pg_errors  # type: ignore[import-untyped]
from psycopg2 import sql as pg_sql  # type: ignore[import-untyped]

from continuo_postgres_adapter.dependents import CatalogDependent, dependents_of
from continuo_postgres_adapter.rights import (
    Rights,
    carrying,
    create_policy,
    read_policies,
    read_rights,
    restore_rights,
)

logger = logging.getLogger("continuo_postgres_adapter")

_RELATION_KINDS = {
    "v": "a view", "m": "a materialized view", "f": "a foreign table", "S": "a sequence", "i": "an index",
    "I": "an index", "c": "a composite type",
}

_FIND_SQL = """
SELECT c.oid, c.relkind::text, pg_get_userbyid(c.relowner)
FROM pg_class c WHERE c.oid = to_regclass(format('%%I.%%I', %s::text, %s::text))
"""

# What is part of the table itself, so no dependent of it, and goes with it all the same.
_ON_THE_TABLE_SQL = """
SELECT 'index', i.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid WHERE x.indrelid = %(oid)s
UNION ALL
SELECT 'trigger', tgname FROM pg_trigger WHERE tgrelid = %(oid)s AND NOT tgisinternal
ORDER BY 1, 2
"""

# A reader that holds a view or a materialized view and then asks for the table
# waits for the swap, which waits for the reader. Postgres ends one of the two.
# The rows are in the new table already, so only the swap is done again.
_SWAP_ATTEMPTS = 5


@dataclass(frozen=True)
class NewTable:
    """A filled table under its temporary *name*, and its indexes as ``(temporary name, name)``."""

    name: str
    indexes: tuple[tuple[str, str], ...]


def swap_in(
    cur: Any, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition]
) -> list[str]:
    """Give *new* the name ``schema.table`` and drop the table that has it now.

    Returns what was deleted and not created again, each as ``kind schema.name
    (owner login)``. Another load of the same table waits here until this one's
    transaction ends, so two loads never swap at once.
    """
    cur.ask("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"continuo load {schema}.{table}",))
    for attempt in range(1, _SWAP_ATTEMPTS + 1):
        cur.execute("SAVEPOINT continuo_swap")
        try:
            return _swap(cur, schema, table, new, views)
        except pg_errors.DeadlockDetected:
            if attempt == _SWAP_ATTEMPTS:
                raise
            logger.warning(
                "swapping in the new table %s.%s met a deadlock with a reader (attempt %d of %d); trying again",
                schema, table, attempt, _SWAP_ATTEMPTS,
            )
            cur.execute("ROLLBACK TO SAVEPOINT continuo_swap")
    raise AssertionError("unreachable")  # pragma: no cover


def _swap(
    cur: Any, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition]
) -> list[str]:
    found = cur.ask(_FIND_SQL, (schema, table))
    if not found:
        _rename(cur, schema, table, new)
        return []
    ((oid, relkind, owner),) = found
    if relkind not in ("r", "p"):
        raise ValueError(
            f"{schema}.{table} is {_RELATION_KINDS.get(relkind, 'something else')}, not a table: "
            "drop it, or give the node another name"
        )

    # Everything is read before the first drop, which is what readers wait for.
    below = dependents_of(cur, oid)
    again = views_to_create_again(
        views, [entry.dependent for entry in below], catalog="", dialect="postgres"
    )
    kept = {(view.schema, view.name): read_rights(cur, view.schema, view.name) for view in again}
    rights = read_rights(cur, schema, table)
    policies = read_policies(cur, oid, [entry.oid for entry in below if entry.catalog == "pg_policy"])
    deleted = _deleted(below, kept) + _parts_deleted(cur, schema, oid, owner, new)

    # The caller's views first, each before the ones it reads: a reader of a
    # view locks it, then what it reads, so taking the locks in the same order
    # cannot deadlock with it.
    longest = {(e.dependent.schema, e.dependent.name): e.longest for e in below if e.catalog == "pg_class"}
    for view in sorted(kept, key=lambda key: -longest[key]):
        cur.execute(pg_sql.SQL("DROP VIEW IF EXISTS {} CASCADE").format(pg_sql.Identifier(*view)))
    cur.execute(pg_sql.SQL("DROP TABLE {} CASCADE").format(pg_sql.Identifier(schema, table)))
    _rename(cur, schema, table, new)
    restore_rights(cur, schema, table, rights)
    for view in again:
        _create_view(cur, view, kept[(view.schema, view.name)])
    for policy in policies:  # after the views: a policy can read one
        create_policy(cur, policy)
    return deleted


def _rename(cur: Any, schema: str, table: str, new: NewTable) -> None:
    cur.execute(pg_sql.SQL("ALTER TABLE {} RENAME TO {}").format(
        pg_sql.Identifier(schema, new.name), pg_sql.Identifier(table)
    ))
    for temporary, name in new.indexes:
        cur.execute(pg_sql.SQL("ALTER INDEX {} RENAME TO {}").format(
            pg_sql.Identifier(schema, temporary), pg_sql.Identifier(name)
        ))


def _create_view(cur: Any, view: ViewDefinition, rights: Rights) -> None:
    """Create *view* from the caller's SQL, checked to be one read, with the old view's options and rights."""
    options = [option.partition("=") for option in rights.options]
    clause = pg_sql.SQL("")
    if options:
        clause = pg_sql.SQL(" WITH ({})").format(pg_sql.SQL(", ").join(
            pg_sql.SQL("{} = {}").format(pg_sql.Identifier(name), pg_sql.Literal(value))
            for name, _, value in options
        ))
    statement = pg_sql.SQL("CREATE VIEW {}{} AS\n").format(
        pg_sql.Identifier(view.schema, view.name), clause
    ) + pg_sql.SQL(view.sql.strip().rstrip(";"))
    with carrying(f"the view {view.schema}.{view.name}"):
        cur.execute(statement)
    restore_rights(cur, view.schema, view.name, rights, view=True)


def _deleted(below: Sequence[CatalogDependent], kept: dict[tuple[str, str], Rights]) -> list[str]:
    """The dependents that go with the old table for good: neither a caller's view nor a policy."""
    return [
        _described(entry.dependent.kind, entry.dependent.schema, entry.dependent.name, entry.dependent.owner)
        for entry in below
        if entry.catalog != "pg_policy"
        and not (entry.catalog == "pg_class" and (entry.dependent.schema, entry.dependent.name) in kept)
    ]


def _parts_deleted(cur: Any, schema: str, oid: int, owner: str, new: NewTable) -> list[str]:
    """The old table's own indexes and triggers that the contract does not name."""
    named = {name for _, name in new.indexes}
    return [
        _described(kind, schema, name, owner)
        for kind, name in cur.ask(_ON_THE_TABLE_SQL, {"oid": oid})
        if not (kind == "index" and name in named)
    ]


def _described(kind: str, schema: str, name: str, owner: str) -> str:
    return f"{kind.replace('_', ' ')} {schema}.{name} (owner {owner})"
