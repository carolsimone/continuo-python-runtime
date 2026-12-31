"""Locks that a load takes beside readers, without postgres ending one of them with a deadlock.

A reader keeps the lock of every relation it reads until its transaction ends.
When it asks for one that the load holds while the load waits for one that it
holds, neither can go on, and postgres ends one of the two: the reader, when it
has just waited for ``deadlock_timeout``. So a load waits as long as it takes only
while it holds no lock that a reader wants. From its first lock on:

- it waits for less than ``deadlock_timeout`` (:func:`limit_waits`), so no reader
  that asks for a lock during the wait has waited that long;
- before it waits, it looks for a session that waits for it already
  (:func:`somebody_waits_for_this_load`), because that one began earlier.

In both cases the load lets go of its locks and tries again (:class:`TryAgain`).
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg2  # type: ignore[import-untyped]
from psycopg2 import errors as pg_errors  # type: ignore[import-untyped]
from psycopg2 import sql as pg_sql  # type: ignore[import-untyped]

from continuo_postgres_adapter.cursor import Cursor, held_by_another

_LIMIT_SQL = """
SELECT set_config(
    'lock_timeout', LEAST(NULLIF(own.setting::int, 0), GREATEST(1, (deadlock.setting::int * %s)::int))::text, true)
FROM pg_settings own, pg_settings deadlock
WHERE own.name = 'lock_timeout' AND deadlock.name = 'deadlock_timeout'
"""

# Every session that holds one of the relations, and whatever those sessions wait for.
_WAITING_SQL = """
WITH RECURSIVE session(pid) AS (
    SELECT pid FROM pg_locks
    WHERE locktype = 'relation' AND granted AND pid <> pg_backend_pid() AND relation = ANY(%s)
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
  UNION
    SELECT unnest(pg_blocking_pids(session.pid)) FROM session
)
SELECT 1 FROM session WHERE pid = pg_backend_pid()
"""

# GRANT and REVOKE lock no relation. They write its row in pg_class, or the ones of its columns, and until
# they commit the old row carries their transaction as xmax.
_RIGHTS_CHANGING_SQL = """
SELECT 1 FROM pg_locks
WHERE locktype = 'transactionid' AND granted AND pid IS DISTINCT FROM pg_backend_pid()
  AND transactionid IN (SELECT xmax FROM pg_class WHERE oid = %(oid)s
                        UNION ALL SELECT xmax FROM pg_attribute WHERE attrelid = %(oid)s)
"""


@dataclass(frozen=True)
class Relation:
    """A table (*kind* ``TABLE``) or a view (``VIEW``) to lock. *replaced*: the load builds it new."""

    oid: int
    kind: str
    schema: str
    name: str
    replaced: bool = True

    def __str__(self) -> str:
        return f"{self.schema}.{self.name}"


class TryAgain(Exception):
    """The swap cannot go on beside another session now, for *reason*.

    *wait_for* is the relation that the other session holds, when the load can
    wait in line for it. *since* is when the load began to wait, now by default
    (``time.monotonic``).
    """

    def __init__(self, reason: str, wait_for: Relation | None = None, since: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.wait_for = wait_for
        self.since = time.monotonic() if since is None else since


def limit_waits(cur: Cursor, share: float) -> None:
    """End every later wait for a lock after *share* of ``deadlock_timeout``, one millisecond at least.

    A shorter limit that is set already, such as the login's own ``lock_timeout``, stays.
    """
    cur.ask(_LIMIT_SQL, (share,))


def somebody_waits_for_this_load(cur: Cursor, relations: Sequence[int]) -> bool:
    """Whether a session that holds one of *relations* (oids) waits for this one, also through others."""
    return bool(cur.ask(_WAITING_SQL, (list(relations),)))


def take(cur: Cursor, relation: Relation) -> None:
    """Take *relation* from every reader until the transaction ends, or raise :class:`TryAgain`.

    The statements lock the relation and write nothing, so what this waits for
    is that lock alone. ``LOCK TABLE`` would lock what a view reads as well; a
    move of the view to the schema it is in locks only the view.
    """
    statement = "LOCK TABLE ONLY {}.{} IN ACCESS EXCLUSIVE MODE"
    if relation.kind == "VIEW":
        statement = "ALTER VIEW {}.{} SET SCHEMA {}"
    names = [relation.schema, relation.name, relation.schema][:statement.count("{}")]
    began = time.monotonic()
    try:
        cur.execute(pg_sql.SQL(statement).format(*map(pg_sql.Identifier, names)))
    except pg_errors.UndefinedTable as exc:  # dropped while this waited for it
        raise TryAgain(f"{relation} is gone") from exc
    except psycopg2.Error as exc:
        if not held_by_another(exc):
            raise
        raise TryAgain(f"another session uses {relation}", relation, began) from exc


def keep_rights(cur: Cursor, relation: Relation, *, patient: bool) -> None:
    """Hold the rights of *relation*, which this load has locked, against ``GRANT`` and ``REVOKE`` too.

    Two renames, there and back, write its row in ``pg_class``, so a right on the
    whole relation cannot change before this transaction ends. (A right on one
    column can: it is not in that row.) A right that is not committed yet makes a
    *patient* load try again at once, because its session may wait for the load.
    """
    changing = TryAgain(f"another session changes the rights of {relation}")
    if patient and cur.ask(_RIGHTS_CHANGING_SQL, {"oid": relation.oid}):
        raise changing
    away = f"__continuo_lock_{uuid.uuid4().hex}"
    try:
        for old, new in ((relation.name, away), (away, relation.name)):
            cur.execute(pg_sql.SQL("ALTER {} {} RENAME TO {}").format(
                pg_sql.SQL(relation.kind), pg_sql.Identifier(relation.schema, old), pg_sql.Identifier(new)
            ))
    except psycopg2.Error as exc:
        if not held_by_another(exc):
            raise
        raise changing from exc
