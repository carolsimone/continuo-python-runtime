"""How an engine adapter reports each query it sends to the warehouse.

An adapter wraps every query in :func:`timed_query`, from the moment it is sent
until its last row is back, and names what it knows: the kind, the table and
the rows. Whoever runs the adapter hears each one through
:func:`listening_to_queries`, when it is sent and again once it ended: the
runtime writes both down as node telemetry, so a run that is killed while a
query waits leaves that query too. With no listener nothing is measured, and an
adapter that reports nothing still runs every node; its nodes only have no query
times.

A report must never hold SQL text. The kind is one of :data:`QUERY_KINDS` or
``OTHER``, whatever the adapter passes, and an error is reported as ``failed``
without its message. The table is the adapter's to get right: only a table's
name, never a piece of a query.

A listener hears the queries of every thread, not only its own, because a
node's script may read from threads of its own. Each query is heard by one
listener at most: the last to start of those listening when it was sent. One that
stops listening before the query ends has heard it sent, and never hears it end.
"""
from __future__ import annotations

import contextlib
import itertools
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


@dataclass(frozen=True, kw_only=True)
class SentQuery:
    """One query an adapter sent, at the moment it was sent.

    *id* tells the queries of this process apart: the :class:`TimedQuery` of the
    same query has it too. *system* is the engine's name in OpenTelemetry's
    database conventions (``db.system.name``), such as ``postgresql``. *table* is
    ``schema.table``, None when the query has no table or the adapter does not
    know it. *sent_at* is a Unix time in nanoseconds.
    """

    id: int
    system: str
    kind: str
    table: str | None
    sent_at: int


@dataclass(frozen=True, kw_only=True)
class TimedQuery(SentQuery):
    """The same query once its last row is back or it failed.

    *answered_at* is a Unix time in nanoseconds; its difference to *sent_at* is
    how long the query took, from a monotonic clock, so a clock correction never
    bends it. What the listener does when the query is sent is not in it, so
    *answered_at* is early by that time. *rows* is how many rows the query returned
    or wrote, None when the engine did not say.
    """

    answered_at: int
    rows: int | None
    failed: bool


@dataclass
class QueryAnswer:
    """What the body of :func:`timed_query` learns from the engine's answer."""

    rows: int | None = None


QueryListener = Callable[[TimedQuery], None]
SentQueryListener = Callable[[SentQuery], None]


@dataclass(frozen=True, eq=False)
class _Registration:
    """One running body of :func:`listening_to_queries`, equal only to itself."""

    listener: QueryListener
    when_sent: SentQueryListener | None


# The bodies running now, the last to start last. Each step on it is one list
# operation, atomic under the GIL, so it needs no lock: a process forked while
# another thread held one would inherit it locked for good.
_registrations: list[_Registration] = []

_ids = itertools.count(1)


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
    """Time the one query the body sends, and report it as the body starts and when it ends.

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
    sent = SentQuery(
        id=next(_ids),
        system=system,
        kind=kind if kind in QUERY_KINDS else OTHER,
        table=table,
        sent_at=time.time_ns(),
    )
    if sent_under.when_sent is not None:
        _report(sent_under, sent_under.when_sent, sent)
    started = time.perf_counter_ns()  # after the report, whose time is not the query's
    failed = True
    try:
        yield answer
        failed = False
    finally:
        answered_at = sent.sent_at + time.perf_counter_ns() - started
        _report(sent_under, sent_under.listener, TimedQuery(
            **vars(sent), answered_at=answered_at, rows=answer.rows, failed=failed,
        ))


def _report[Q: SentQuery](sent_under: _Registration, listener: Callable[[Q], None], query: Q) -> None:
    if sent_under not in _registrations:  # it stopped listening since the query was sent
        return
    try:
        listener(query)
    except Exception:
        logger.warning("could not record a %s query", query.kind, exc_info=True)


@contextlib.contextmanager
def listening_to_queries(
    listener: QueryListener, *, when_sent: SentQueryListener | None = None
) -> Iterator[None]:
    """Call *listener* with each query sent and ended while the body runs, on the thread that sent it.

    *when_sent* is called with each query before the adapter sends it, on the
    same thread, so what it does delays the query.

    Bodies may overlap, nested or on two threads, and end in any order. Of those
    running when a query is sent, the last to start hears it. When that body ends
    before the query, its *when_sent* has heard the query and no *listener* does. A
    query that ends on another thread at the moment the body does may be heard just
    after it.
    """
    registration = _Registration(listener, when_sent)
    _registrations.append(registration)
    try:
        yield
    finally:
        _registrations.remove(registration)
