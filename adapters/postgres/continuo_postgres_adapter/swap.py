"""Give a new, filled table the name of the one it replaces, inside the load's transaction.

A view and a table are bound to each other in postgres, so the old table goes
with ``DROP TABLE ... CASCADE``, as dbt's does, and takes every object that
reads it along, also one of another login in a schema this one does not own.
Then the owned views are created again on the new table, and the rights and
policies of the old table and views are set on the new ones. Everything is one
transaction: a reader sees the old table or the new one.

Two rules keep the swap safe beside other sessions:

- What the swap copies or logs is read after the old table and the owned views
  are locked, so a right revoked, a policy set or a view made while the load
  waited for a reader counts.
- While the swap holds a lock it waits for another one only for a short time,
  then lets go of all and tries again. A reader that has the table and asks for
  a view, or the other way round, would otherwise be ended by postgres with a
  deadlock.
"""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg2  # type: ignore[import-untyped]
from continuo_engine_contract.views import (  # type: ignore[import-untyped]
    ViewDefinition,
    views_to_create_again,
)
from psycopg2 import errors as pg_errors  # type: ignore[import-untyped]
from psycopg2 import sql as pg_sql  # type: ignore[import-untyped]

from continuo_postgres_adapter.cursor import Cursor, held_by_another
from continuo_postgres_adapter.dependents import CatalogDependent, dependents_of
from continuo_postgres_adapter.rights import (
    Rights,
    create_policy,
    naming,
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
SELECT c.oid, c.relkind::text, current_database()::text
FROM pg_class c WHERE c.oid = to_regclass(format('%%I.%%I', %s::text, %s::text))
"""

# What is part of the table or of an owned view, so no dependent of it, and goes with it all the same:
# its indexes, constraints, triggers, rules, defaults and statistics, and its place in a publication or
# a parent table. A policy is carried over; an internal trigger is part of its foreign key.
_PARTS_SQL = """
SELECT part.type, part.identity, pg_get_userbyid(COALESCE(st.stxowner, pub.pubowner, part.relowner)), i.relname::text
FROM (SELECT dep.classid, dep.objid, c.relowner, named.type, named.identity
      FROM (SELECT DISTINCT classid, objid, refobjid FROM pg_depend
            WHERE refclassid = 'pg_class'::regclass AND refobjid = ANY(%(oids)s) AND deptype = 'a') dep
      JOIN pg_class c ON c.oid = dep.refobjid
      CROSS JOIN LATERAL pg_identify_object(dep.classid, dep.objid, 0) named) part
LEFT JOIN pg_class i ON part.classid = 'pg_class'::regclass AND i.oid = part.objid AND i.relkind IN ('i', 'I')
LEFT JOIN pg_trigger tg ON part.classid = 'pg_trigger'::regclass AND tg.oid = part.objid
LEFT JOIN pg_constraint k ON part.classid = 'pg_constraint'::regclass AND k.oid = part.objid
LEFT JOIN pg_statistic_ext st ON part.classid = 'pg_statistic_ext'::regclass AND st.oid = part.objid
LEFT JOIN pg_publication_rel pr ON part.classid = 'pg_publication_rel'::regclass AND pr.oid = part.objid
LEFT JOIN pg_publication pub ON pub.oid = pr.prpubid
WHERE part.classid <> 'pg_policy'::regclass AND tg.tgisinternal IS NOT TRUE AND k.contype IS DISTINCT FROM 'n'
UNION ALL
SELECT 'membership', format('of %%s in the table %%s', child.identity, parent.identity),
       pg_get_userbyid(c.relowner), NULL
FROM pg_inherits inh JOIN pg_class c ON c.oid = inh.inhparent
CROSS JOIN LATERAL pg_identify_object('pg_class'::regclass, inh.inhrelid, 0) child
CROSS JOIN LATERAL pg_identify_object('pg_class'::regclass, inh.inhparent, 0) parent
WHERE inh.inhrelid = ANY(%(oids)s)
ORDER BY 1, 2
"""

# After deadlock_timeout, in milliseconds, postgres looks for a deadlock and ends
# the session that looks, which would be the reader. All waits of one try that
# begin while it holds a lock share half of that.
_LIMIT_WAITS_SQL = """
SELECT set_config('lock_timeout', GREATEST(1, setting::int / 2 / %s)::text, true)
FROM pg_settings WHERE name = 'deadlock_timeout'
"""
_LONGEST_PAUSE = 5.0


@dataclass(frozen=True)
class NewTable:
    """A filled table under its temporary *name*, and its indexes as ``(temporary name, name)``."""

    name: str
    indexes: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _Relation:
    """The table of a load, or an owned view."""

    kind: str
    schema: str
    name: str

    def __str__(self) -> str:
        return f"{self.schema}.{self.name}"


class _Busy(Exception):
    """Another session holds *relation*, while this one holds a lock. None: what the swap read has changed since."""

    def __init__(self, relation: _Relation | None = None) -> None:
        super().__init__(relation)
        self.relation = relation


def swap_in(
    cur: Cursor, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition]
) -> list[str]:
    """Give *new* the name ``schema.table`` and drop the table that has it now.

    Returns what was deleted and not created again, each as ``kind schema.name
    (owner login)``. Another load of the same table waits here until this one's
    transaction ends, so two loads never swap at once.

    Waits for readers as long as they take, as ``TRUNCATE`` does; the rows are
    in the new table already, so only the swap is done again.
    """
    cur.ask("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"continuo load {schema}.{table}",))
    cur.execute("SAVEPOINT continuo_swap")
    first, attempt = None, 0
    while True:
        attempt += 1
        try:
            return _swap(cur, schema, table, new, views, first)
        except _Busy as busy:
            first = busy.relation
        except psycopg2.Error as exc:
            if not held_by_another(exc):
                raise
            first = None
        cur.execute("ROLLBACK TO SAVEPOINT continuo_swap")
        logger.warning(
            "another session uses %s, so the swap of the new table %s.%s waits for it (attempt %d)",
            first or f"what depends on {schema}.{table}", schema, table, attempt,
        )
        if first is None:  # nothing to wait on, so leave the readers alone for a while
            time.sleep(min(0.1 * 2 ** min(attempt, 10), _LONGEST_PAUSE))


def _swap(
    cur: Cursor, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition],
    first: _Relation | None,
) -> list[str]:
    """Try the swap once; *first* is the relation to wait for before any other is locked."""
    found = cur.ask(_FIND_SQL, (schema, table))
    if not found:
        _rename(cur, schema, table, new)
        return []
    ((oid, relkind, database),) = found
    if relkind not in ("r", "p"):
        raise ValueError(
            f"{schema}.{table} is {_RELATION_KINDS.get(relkind, 'something else')}, not a table: "
            "drop it, or give the node another name"
        )

    owned = _owned_below(dependents_of(cur, oid), views, database) if views else ()
    order = [_Relation("VIEW", view.schema, view.name) for view in reversed(owned)]
    order.append(_Relation("TABLE", schema, table))
    order.sort(key=lambda relation: relation != first)
    _lock(cur, order)

    # Nothing changes any more, and readers wait from here to the commit.
    below = dependents_of(cur, oid)
    if cur.ask(_FIND_SQL, (schema, table)) != found or _owned_below(below, views, database) != owned:
        raise _Busy
    kept = {(view.schema, view.name): read_rights(cur, view.schema, view.name) for view in owned}
    policies = read_policies(cur, oid, [entry.oid for entry in below if entry.catalog == "pg_policy"])
    deleted = _deleted(below, kept) + _parts_deleted(
        cur, [oid, *(entry.oid for entry in below if entry.catalog == "pg_class" and entry.key in kept)], new
    )
    # Last, right before the drop: a REVOKE of a column right writes no row that _lock holds.
    rights = read_rights(cur, schema, table)
    cur.execute(pg_sql.SQL("DROP TABLE {} CASCADE").format(pg_sql.Identifier(schema, table)))
    _rename(cur, schema, table, new)
    restore_rights(cur, schema, table, rights)
    for view in owned:
        _create_view(cur, view, kept[(view.schema, view.name)])
    for policy in policies:  # after the views: a policy can read one
        create_policy(cur, policy)
    return deleted


def _owned_below(
    below: Sequence[CatalogDependent], views: Sequence[ViewDefinition], database: str
) -> tuple[ViewDefinition, ...]:
    """The owned *views* that are among *below*, in the order to create them."""
    return tuple(views_to_create_again(
        views, [entry.dependent for entry in below], catalog=database, dialect="postgres"
    ))


def _lock(cur: Cursor, relations: Sequence[_Relation]) -> None:
    """Lock every one of *relations* against readers, and against ``GRANT`` and ``REVOKE``.

    Those two take no lock on a relation, they only write its row in
    ``pg_class``. A rename locks the relation and writes that row too, so one
    that is not committed yet is waited for, and one that comes later waits for
    this transaction. A second rename gives the name back.

    The first of *relations* is waited for without a limit, because nothing is
    locked yet. Every later wait of the transaction, for another relation or
    for what the drop needs, is short.
    """
    away = f"__continuo_lock_{uuid.uuid4().hex}"
    for position, relation in enumerate(relations):
        try:
            for old, name in ((relation.name, away), (away, relation.name)):
                cur.execute(pg_sql.SQL("ALTER {} {} RENAME TO {}").format(
                    pg_sql.SQL(relation.kind), pg_sql.Identifier(relation.schema, old), pg_sql.Identifier(name)
                ))
        except pg_errors.UndefinedTable as exc:  # dropped while this waited for it
            raise _Busy from exc
        except psycopg2.Error as exc:
            if not held_by_another(exc):
                raise
            if position == 0 and isinstance(exc, pg_errors.LockNotAvailable):  # the login's own lock_timeout
                raise TimeoutError(f"{relation} stayed in use by another session: {str(exc).strip()}") from exc
            raise _Busy(relation) from exc
        if position == 0:
            cur.ask(_LIMIT_WAITS_SQL, (len(relations) + 1,))


def _rename(cur: Cursor, schema: str, table: str, new: NewTable) -> None:
    cur.execute(pg_sql.SQL("ALTER TABLE {} RENAME TO {}").format(
        pg_sql.Identifier(schema, new.name), pg_sql.Identifier(table)
    ))
    for temporary, name in new.indexes:
        with naming(f"the index {name} of {schema}.{table} cannot get its name"):
            cur.execute(pg_sql.SQL("ALTER INDEX {} RENAME TO {}").format(
                pg_sql.Identifier(schema, temporary), pg_sql.Identifier(name)
            ))


def _create_view(cur: Cursor, view: ViewDefinition, rights: Rights) -> None:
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
    ) + pg_sql.SQL(view.query)
    with naming(f"the view {view.schema}.{view.name} cannot be created on the new table"):
        cur.execute(statement)
    restore_rights(cur, view.schema, view.name, rights, view=True)


def _deleted(below: Sequence[CatalogDependent], kept: dict[tuple[str, str], Rights]) -> list[str]:
    """What goes with the old table for good: every dependent but an owned view and a policy."""
    deleted = []
    for entry in below:
        if entry.catalog == "pg_policy" or (entry.catalog == "pg_class" and entry.key in kept):
            continue
        kind, owner = entry.dependent.kind, entry.dependent.owner
        if entry.lost_columns and kind == "other":
            kind = "composite type"  # the one relation that is no table and has columns of its own
        whole = _described(kind, *entry.key, owner)
        deleted += [f"column {column} of {whole}" for column in entry.lost_columns] or [whole]
    return deleted


def _parts_deleted(cur: Cursor, oids: Sequence[int], new: NewTable) -> list[str]:
    """The parts of the relations *oids*, the old table and the owned views, that the contract does not name."""
    named = {name for _, name in new.indexes}
    return [
        f"{kind} {identity} (owner {owner})"
        for kind, identity, owner, index in cur.ask(_PARTS_SQL, {"oids": list(oids)})
        if index not in named
    ]


def _described(kind: str, schema: str, name: str, owner: str) -> str:
    return f"{kind.replace('_', ' ')} {schema}.{name} (owner {owner})"
