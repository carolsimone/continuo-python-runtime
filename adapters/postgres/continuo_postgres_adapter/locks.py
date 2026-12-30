"""Locks that a load takes beside readers, without postgres ending one of them with a deadlock.

A reader keeps the lock of every relation it reads until its transaction ends.
When it asks for one that the load holds while the load waits for one that it
holds, postgres ends the session that has waited longest: the reader. Two things
prevent that:

- A wait that begins while the load holds a lock is shorter than
  ``deadlock_timeout`` (:func:`limit_waits`).
- A reader can have waited in line behind the load already when the load gets the
  lock, so before the next wait the load looks for one
  (:func:`a_reader_waits_for_this_load`).

In both cases the load lets go of its locks and tries again (:class:`TryAgain`).
"""
from __future__ import annotations

import uuid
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

# Every session that holds the relation, and whatever those sessions wait for.
_WAITING_READER_SQL = """
WITH RECURSIVE session(pid) AS (
    SELECT pid FROM pg_locks
    WHERE locktype = 'relation' AND granted AND pid <> pg_backend_pid() AND relation = %s
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
  UNION
    SELECT unnest(pg_blocking_pids(session.pid)) FROM session
)
SELECT 1 FROM session WHERE pid = pg_backend_pid()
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
    wait for it.
    """

    def __init__(self, reason: str, wait_for: Relation | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.wait_for = wait_for


def limit_waits(cur: Cursor, share: float) -> None:
    """End every later wait for a lock after *share* of ``deadlock_timeout``, one millisecond at least.

    A shorter limit that is set already, such as the login's own ``lock_timeout``, stays.
    """
    cur.ask(_LIMIT_SQL, (share,))


def a_reader_waits_for_this_load(cur: Cursor, relation: Relation) -> bool:
    """Whether a session that holds *relation* waits for this one, also through others."""
    return bool(cur.ask(_WAITING_READER_SQL, (relation.oid,)))


def lock(cur: Cursor, relation: Relation) -> None:
    """Take *relation* from every reader until the transaction ends, or raise :class:`TryAgain`.

    A relation that is *replaced* is held against ``GRANT`` and ``REVOKE`` too.
    Those take no lock on it, they only write its row in ``pg_class``. A rename
    locks the relation and writes that row, so one that is not committed yet is
    waited for, and one that comes later waits for this transaction. A second
    rename gives the name back.
    """
    if relation.replaced:
        away = f"__continuo_lock_{uuid.uuid4().hex}"
        statements = [
            pg_sql.SQL("ALTER {} {} RENAME TO {}").format(
                pg_sql.SQL(relation.kind), pg_sql.Identifier(relation.schema, old), pg_sql.Identifier(name)
            )
            for old, name in ((relation.name, away), (away, relation.name))
        ]
    else:
        statements = [pg_sql.SQL("LOCK TABLE ONLY {} IN ACCESS EXCLUSIVE MODE").format(
            pg_sql.Identifier(relation.schema, relation.name)
        )]
    try:
        for statement in statements:
            cur.execute(statement)
    except pg_errors.UndefinedTable as exc:  # dropped while this waited for it
        raise TryAgain(f"{relation} is gone") from exc
    except psycopg2.Error as exc:
        if not held_by_another(exc):
            raise
        raise TryAgain(f"another session uses {relation}", relation) from exc
