"""Give a new, filled table the name of the one it replaces, inside the load's transaction.

A view and a table are bound to each other in postgres, so the old table goes
with ``DROP TABLE ... CASCADE``, as dbt's does, and takes every object that
reads it along, also one of another login in a schema this one does not own.
Then the owned views are created again on the new table, and the rights and
policies of the old table and views are set on the new ones. Everything is one
transaction: a reader sees the old table or the new one.

What the swap copies or logs is read after everything it depends on is locked,
so a right revoked, a policy set or a view made while the load waited for a
reader counts. The locks are taken in the order in which a reader takes them, a
view before what it reads, and :mod:`continuo_postgres_adapter.locks` says how the
load lets a reader go first when that is not enough.
"""
from __future__ import annotations

import contextlib
import itertools
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg2  # type: ignore[import-untyped]
from continuo_engine_contract.views import (  # type: ignore[import-untyped]
    ViewDefinition,
    views_to_create_again,
)
from psycopg2 import sql as pg_sql  # type: ignore[import-untyped]

from continuo_postgres_adapter.cursor import Cursor, held_by_another
from continuo_postgres_adapter.dependents import CatalogDependent, dependents_of
from continuo_postgres_adapter.locks import (
    Relation,
    TryAgain,
    a_reader_waits_for_this_load,
    limit_waits,
    lock,
)
from continuo_postgres_adapter.rights import (
    Policy,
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

# For so many seconds of tries and pauses a load gives way to every reader. Later
# tries wait twice as long each time, so it gets its turn among readers that never
# pause, and postgres may end one of them then.
_PATIENCE = 60.0
# How long a patient try waits for a lock, as shares of deadlock_timeout. The drop
# locks what this login may not lock before, and that can change unseen while it
# waits, so the drop gets its locks almost at once or gives way.
_LOCK_SHARE = 0.8
_DROP_SHARE = 0.01
_LONGEST_PAUSE = 5.0  # seconds


@dataclass(frozen=True)
class NewTable:
    """A filled table under its temporary *name*, and its indexes as ``(temporary name, name)``."""

    name: str
    indexes: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _Around:
    """What stands around the old table: every dependent, the *owned* views, and other tables' *policies* that read it."""

    below: list[CatalogDependent]
    owned: tuple[ViewDefinition, ...]
    policies: list[Policy]

    def relations(self, table: Relation) -> list[Relation]:
        """What the swap locks, in the order in which a reader locks it, *table* last."""
        oids = {entry.key: entry.oid for entry in self.below if entry.catalog == "pg_class"}
        views = [Relation(oids[view.schema, view.name], "VIEW", view.schema, view.name) for view in self.owned]
        secured = {
            policy.table_oid: Relation(policy.table_oid, "TABLE", policy.schema, policy.table, replaced=False)
            for policy in self.policies
        }
        return [*secured.values(), *reversed(views), table]


def swap_in(
    cur: Cursor, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition]
) -> list[str]:
    """Give *new* the name ``schema.table`` and drop the table that has it now.

    Returns what was deleted and not created again, each as ``kind schema.name
    (owner login)``. Another load of the same table waits here until this one's
    transaction ends, so two loads never swap at once.

    Waits for readers as long as they take, as ``TRUNCATE`` does, or until the
    login's own ``lock_timeout``. The rows are in the new table already, so only
    the swap is done again.
    """
    cur.ask("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"continuo load {schema}.{table}",))
    cur.execute("SAVEPOINT continuo_swap")
    started = time.monotonic()
    tried, growth = 0.0, 0
    for attempt in itertools.count(1):
        began = time.monotonic()
        if tried >= _PATIENCE:
            growth = 2 * growth or 1
        try:
            return _swap(cur, schema, table, new, views, growth)
        except TryAgain as exc:
            again = exc
        except psycopg2.Error as exc:
            if not held_by_another(exc):
                raise
            again = TryAgain(f"another session uses what depends on {schema}.{table}")
        cur.execute("ROLLBACK TO SAVEPOINT continuo_swap")
        ((own_limit,),) = cur.ask("SELECT setting::int FROM pg_settings WHERE name = 'lock_timeout'")
        if own_limit and time.monotonic() - started >= own_limit / 1000:
            raise TimeoutError(f"{again.reason}, for longer than the login's lock_timeout of {own_limit} ms")
        logger.warning(
            "%s, so the swap of the new table %s.%s waits (attempt %d)", again.reason, schema, table, attempt
        )
        if again.wait_for is None:
            time.sleep(min(0.05 * 2 ** attempt, _LONGEST_PAUSE))
        tried += time.monotonic() - began
        if again.wait_for is not None:
            _wait_for(cur, again.wait_for)
    raise AssertionError("unreachable")  # pragma: no cover


def _wait_for(cur: Cursor, relation: Relation) -> None:
    """Wait until no session uses *relation*, holding nothing meanwhile, and let go of it at once."""
    with contextlib.suppress(TryAgain):
        lock(cur, relation)
    cur.execute("ROLLBACK TO SAVEPOINT continuo_swap")


def _swap(
    cur: Cursor, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition], growth: int
) -> list[str]:
    """Do the swap once, or raise :class:`TryAgain` when another session is in the way.

    With a *growth* of 0 it gives way to every reader; otherwise it waits so
    many times ``deadlock_timeout`` for each lock.
    """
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
    target = Relation(oid, "TABLE", schema, table)
    patient = growth == 0

    around = _around(cur, oid, views, database)
    limit_waits(cur, growth or _LOCK_SHARE)
    for position, relation in enumerate(around.relations(target)):
        if position and patient and a_reader_waits_for_this_load(cur, relation):
            raise TryAgain(f"a reader of {relation} waits for the load", relation)
        if relation.replaced:
            lock(cur, relation)
        else:
            with naming(f"the policies of {relation} that read {target} cannot be kept"):
                lock(cur, relation)

    # From here to the commit, readers of the table and of the owned views wait.
    if cur.ask(_FIND_SQL, (schema, table)) != found or _around(cur, oid, views, database) != around:
        raise TryAgain(f"what depends on {target} has changed")
    kept = {(view.schema, view.name): read_rights(cur, view.schema, view.name) for view in around.owned}
    policies = [*read_policies(cur, table=oid), *around.policies]
    deleted = _deleted(around.below, kept) + _parts_deleted(
        cur, [relation.oid for relation in around.relations(target) if relation.replaced], new
    )
    if patient:
        limit_waits(cur, _DROP_SHARE)
    # Last, right before the drop: a REVOKE of a column right writes no row that a lock holds.
    rights = read_rights(cur, schema, table)
    cur.execute(pg_sql.SQL("DROP TABLE {} CASCADE").format(pg_sql.Identifier(schema, table)))
    _rename(cur, schema, table, new)
    restore_rights(cur, schema, table, rights)
    for view in around.owned:
        _create_view(cur, view, kept[(view.schema, view.name)])
    for policy in policies:  # after the views: a policy can read one
        create_policy(cur, policy)
    return deleted


def _around(cur: Cursor, oid: int, views: Sequence[ViewDefinition], database: str) -> _Around:
    below = dependents_of(cur, oid)
    others = [entry.oid for entry in below if entry.catalog == "pg_policy"]
    return _Around(
        below=below,
        owned=_owned_below(below, views, database) if views else (),
        policies=read_policies(cur, policies=others) if others else [],
    )


def _owned_below(
    below: Sequence[CatalogDependent], views: Sequence[ViewDefinition], database: str
) -> tuple[ViewDefinition, ...]:
    """The owned *views* that are among *below*, in the order to create them."""
    return tuple(views_to_create_again(
        views, [entry.dependent for entry in below], catalog=database, dialect="postgres"
    ))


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
