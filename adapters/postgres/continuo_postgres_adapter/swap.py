"""Give a new, filled table the name of the one it replaces, inside the load's transaction.

A view and a table are bound to each other in postgres, so the old table goes
with ``DROP TABLE ... CASCADE``, as dbt's does, and takes every object that
reads it along, also one of another login in a schema this one does not own.
Then the owned views are created again on the new table, and the rights and
policies of the old table and views are set on the new ones. Everything is one
transaction: a reader sees the old table or the new one.

What the swap copies or logs is read once the old table, the owned views and the
other tables with a policy that reads the old one are locked, so a right
revoked, a policy set or a view made while the load waited for a reader counts.
What a person made by hand is locked by the drop itself.
:mod:`continuo_postgres_adapter.locks` says how the load lets a reader go first.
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
    keep_rights,
    limit_waits,
    somebody_waits_for_this_load,
    take,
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

# A load gives way to every reader for so many seconds after it did so first, and for so many tries.
# Then each try waits twice as long as the one before while it holds a lock, so the load gets its turn
# among readers that never pause, and postgres may end one of them.
_PATIENCE = 60.0
_PATIENT_TRIES = 10
# How long a patient load that holds a lock waits for the next one, as shares of deadlock_timeout. The
# drop locks what this login may not lock before, and that can change unseen while it waits, so the drop
# gets its locks almost at once or gives way.
_LOCK_SHARE = 0.8
_DROP_SHARE = 0.01
_LONGEST_SHARE = 1000.0  # lock_timeout is a 32-bit number of milliseconds
_SHORTEST_PAUSE, _LONGEST_PAUSE = 0.1, 5.0  # seconds

_BUSY_DEPENDENT = "another session uses what depends on {}"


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
        """What the swap locks: tables with *policies*, *owned* views, *table*; each before what it reads."""
        oids = {entry.key: entry.oid for entry in self.below if entry.catalog == "pg_class"}
        views = [Relation(oids[view.schema, view.name], "VIEW", view.schema, view.name) for view in self.owned]
        secured = {
            policy.table_oid: Relation(policy.table_oid, "TABLE", policy.schema, policy.table, replaced=False)
            for policy in self.policies
        }
        return [*secured.values(), *reversed(views), table]

    def locked_by_the_drop(self, locked: set[int]) -> list[int]:
        """The oids of the relations below the table that are not among *locked*."""
        return [entry.relation for entry in self.below if entry.relation and entry.relation not in locked]


def swap_in(
    cur: Cursor, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition]
) -> list[str]:
    """Give *new* the name ``schema.table`` and drop the table that has it now.

    Returns what was deleted and not created again, each as ``kind schema.name
    (owner login)``. Another load of the same table waits here until this one's
    transaction ends, so two loads never swap at once.

    Waits for readers as long as they take, as ``TRUNCATE`` does; a login with a
    ``lock_timeout`` of its own waits that long for one thing, then gives up. The
    rows are in the new table already, so only the swap is done again.
    """
    cur.ask("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"continuo load {schema}.{table}",))
    cur.execute("SAVEPOINT continuo_swap")
    share, first = _LOCK_SHARE, None
    reason, waits_since, pause, gave_way_first = "", 0.0, 0.0, 0.0
    for attempt in itertools.count(1):
        try:
            return _swap(cur, schema, table, new, views, share, first)
        except TryAgain as exc:
            again = exc
        except psycopg2.Error as exc:
            if not held_by_another(exc):
                raise
            again = TryAgain(_BUSY_DEPENDENT.format(f"{schema}.{table}"))
        cur.execute("ROLLBACK TO SAVEPOINT continuo_swap")
        gave_way_first = gave_way_first or time.monotonic()
        if again.reason != reason:
            reason, waits_since, pause = again.reason, again.since, _SHORTEST_PAUSE
        ((own_limit,),) = cur.ask("SELECT setting::int FROM pg_settings WHERE name = 'lock_timeout'")
        if own_limit and time.monotonic() - waits_since >= own_limit / 1000:
            raise TimeoutError(f"{reason}, for longer than the login's lock_timeout of {own_limit} ms")
        logger.warning("%s, so the swap of the new table %s.%s waits (attempt %d)", reason, schema, table, attempt)
        if again.wait_for is None:
            time.sleep(pause)
            pause = min(2 * pause, _LONGEST_PAUSE)
        if attempt >= _PATIENT_TRIES and time.monotonic() - gave_way_first >= _PATIENCE:
            share = min(2 * share, _LONGEST_SHARE)
        # The next try holds nothing when it waits for its first lock, so it can wait in line for the busy one.
        first = again.wait_for if share < 1 else None
    raise AssertionError("unreachable")  # pragma: no cover


def _swap(
    cur: Cursor, schema: str, table: str, new: NewTable, views: Sequence[ViewDefinition],
    share: float, first: Relation | None,
) -> list[str]:
    """Do the swap once, or raise :class:`TryAgain` when another session is in the way.

    Locks *first*, when given, before the others. Waits for its first lock as long
    as it takes, and for each later one for *share* of ``deadlock_timeout``. With a
    share below 1 it gives way to every reader.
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
    patient = share < 1

    around = _around(cur, oid, views, database)
    relations = sorted(around.relations(target), key=lambda relation: relation != first)
    for position, relation in enumerate(relations):
        if position and patient and somebody_waits_for_this_load(cur, [relation.oid]):
            raise TryAgain(f"a reader of {relation} waits for the load", relation)
        kept_with = f"the policies of {relation} that read {target} cannot be kept"
        with contextlib.nullcontext() if relation.replaced else naming(kept_with):
            take(cur, relation)
        if not position:
            limit_waits(cur, share)
        if relation.replaced:
            keep_rights(cur, relation, patient=patient)

    # From here to the commit, readers of the table and of the owned views wait.
    if cur.ask(_FIND_SQL, (schema, table)) != found or _around(cur, oid, views, database) != around:
        raise TryAgain(f"what depends on {target} has changed")
    kept = {(view.schema, view.name): read_rights(cur, view.schema, view.name) for view in around.owned}
    policies = [*read_policies(cur, table=oid), *around.policies]
    deleted = _deleted(around.below, kept) + _parts_deleted(
        cur, [relation.oid for relation in relations if relation.replaced], new
    )
    by_hand = around.locked_by_the_drop({relation.oid for relation in relations})
    if patient:
        if by_hand and somebody_waits_for_this_load(cur, by_hand):
            raise TryAgain(_BUSY_DEPENDENT.format(target))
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
