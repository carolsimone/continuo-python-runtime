"""How an engine adapter reports each query it sends to the warehouse.

An adapter wraps every query in :func:`timed_query`, from the moment it is sent
until its last row is back, and names what it knows: the kind, the table and
the rows. Whoever runs the adapter hears each one, once it ended, through
:func:`listening_to_queries`: the runtime writes them as node telemetry. With
no listener nothing is measured, and an adapter that reports nothing still runs
every node; its nodes only have no query times.

A report must never hold SQL text. The kind is one of :data:`QUERY_KINDS` or
``OTHER``, whatever the adapter passes, and an error is reported as ``failed``
without its message. The table is the adapter's to get right: only a table's
name, never a piece of a query.

A listener hears the queries of every thread, not only its own, because a
node's script may read from threads of its own. Each query is heard by one
listener at most: the last to start of those listening when it was sent, if it
still listens when the query ends.
"""
from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

logger = logging.getLogger(__name__)

OTHER = "OTHER"

QUERY_KINDS: frozenset[str] = frozenset({
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "COPY", "WITH",
    "CREATE", "ALTER", "DROP", "TRUNCATE",
    "BEGIN", "COMMIT", "ROLLBACK",
    "SHOW", "EXPLAIN", "SET", "USE", "ATTACH", "LOAD", "INSTALL",
})

_FIRST_WORD = re.compile(r"\s*(\w+)")


@dataclass(frozen=True)
class TimedQuery:
    """One query an adapter sent, once its last row is back or it failed.

    *system* is the engine's name in OpenTelemetry's database conventions
    (``db.system.name``), such as ``postgresql``. *table* is ``schema.table``,
    None when the query has no table or the adapter does not know it. *rows* is
    how many rows the query returned or wrote, None when the engine did not say.
    *sent_at* and *answered_at* are Unix times in nanoseconds; their difference
    comes from a monotonic clock, so a clock correction never bends it.
    """

    system: str
    kind: str
    table: str | None
    sent_at: int
    answered_at: int
    rows: int | None
    failed: bool


@dataclass
class QueryAnswer:
    """What the body of :func:`timed_query` learns from the engine's answer."""

    rows: int | None = None


QueryListener = Callable[[TimedQuery], None]


@dataclass(frozen=True, eq=False)
class _Registration:
    """One running body of :func:`listening_to_queries`, equal only to itself."""

    listener: QueryListener


# The bodies running now, the last to start last. Each step on it is one list
# operation, atomic under the GIL, so it needs no lock: a process forked while
# another thread held one would inherit it locked for good.
_registrations: list[_Registration] = []


def query_kind(statement: str) -> str:
    """The first word of *statement* in upper case when :data:`QUERY_KINDS` holds it, else ``OTHER``.

    For a statement the adapter wrote itself. A declared read can begin with a
    comment, a ``WITH`` or a parenthesis, and is always a ``SELECT``.
    """
    first = _FIRST_WORD.match(statement)
    kind = first.group(1).upper() if first else OTHER
    return kind if kind in QUERY_KINDS else OTHER


@contextlib.contextmanager
def timed_query(kind: str, *, system: str, table: str | None = None) -> Iterator[QueryAnswer]:
    """Time the one query the body sends, and report it when the body ends.

    The body sends the query, fetches every row the engine returns, and sets
    ``rows`` on the yielded :class:`QueryAnswer` when the engine reports a
    count. Its exception is reported as ``failed`` and raised unchanged. A
    listener that raises is logged and never reaches the caller.
    """
    answer = QueryAnswer()
    newest = _registrations[-1:]
    if not newest:
        yield answer
        return
    (sent_under,) = newest
    sent_at = time.time_ns()
    started = time.perf_counter_ns()
    failed = True
    try:
        yield answer
        failed = False
    finally:
        answered_at = sent_at + time.perf_counter_ns() - started
        _report(sent_under, TimedQuery(
            system=system,
            kind=kind if kind in QUERY_KINDS else OTHER,
            table=table,
            sent_at=sent_at,
            answered_at=answered_at,
            rows=answer.rows,
            failed=failed,
        ))


def _report(sent_under: _Registration, query: TimedQuery) -> None:
    if sent_under not in _registrations:  # it stopped listening while the query ran
        return
    try:
        sent_under.listener(query)
    except Exception:
        logger.warning("could not record a %s query", query.kind, exc_info=True)


@contextlib.contextmanager
def listening_to_queries(listener: QueryListener) -> Iterator[None]:
    """Call *listener* with each query sent and ended while the body runs, on the thread that sent it.

    Bodies may overlap, nested or on two threads, and end in any order. Of those
    running when a query is sent, the last to start hears it, or none does when
    that one ended before the query. A query that ends on another thread at the
    moment the body does may be heard just after it.
    """
    registration = _Registration(listener)
    _registrations.append(registration)
    try:
        yield
    finally:
        _registrations.remove(registration)
