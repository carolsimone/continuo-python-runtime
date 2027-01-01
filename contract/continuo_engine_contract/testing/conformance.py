"""Conformance tests for the engine contract.

:class:`StartupConformance`, :class:`EmptyBuildConformance`,
:class:`CheckBindsConformance` and :class:`LoadConformance`, which every adapter runs,
:class:`QueryTimingConformance`, for an adapter that times its
queries, plus one test class per
capability (:class:`IntrospectionConformance`, :class:`TypeComparisonConformance`,
:class:`AppendConformance`, :class:`UpsertConformance`, :class:`DependentsConformance` and
:class:`DependentsRemovalConformance`). An adapter's integration suite subclasses
``StartupConformance``, ``EmptyBuildConformance``, ``CheckBindsConformance``, ``LoadConformance``,
``QueryTimingConformance`` when
it reports its queries through :func:`continuo_engine_contract.queries.timed_query`,
and the classes for exactly the capabilities it declares,
and runs them against its real engine; a bring-your-own adapter can do the same::

    from continuo_engine_contract.testing.conformance import AppendConformance

    class TestMyEngineAppend(AppendConformance):
        pass

The subclass's module (or a conftest.py above it) provides two fixtures for every
class but ``StartupConformance``:

``adapter``
    A connected adapter instance that declares the capability under test.
``schema``
    A schema name the tests may create tables in (``ensure_table`` creates
    it). The fixture drops it after the test.

``StartupConformance`` takes two others, described on the class, and
``TypeComparisonConformance`` takes all four.

Rows are read back through ``adapter.fetch`` with ANSI double-quoted
identifiers; an engine that quotes differently overrides
:meth:`ConformanceBase.read_rows`. Comparisons raise ``AssertionError`` with
both sides in the message, so no pytest assertion rewriting is needed.

Needs the ``testing`` extra: ``pip install "continuo-engine-contract[testing]"``.
"""
from __future__ import annotations

import contextlib
import datetime
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from continuo_engine_contract.keys import DuplicateKeyError
from continuo_engine_contract.port import (
    COMPLETENESS,
    DEPENDENT_KINDS,
    DROP_SEMANTICS,
    Dependents,
    DependentsIntrospection,
    TypeComparison,
    UnreadableQueryError,
)
from continuo_engine_contract.queries import (
    OTHER,
    QUERY_KINDS,
    SentQuery,
    TimedQuery,
    listening_to_queries,
)
from continuo_engine_contract.sizes import Fit, TypeKind
from continuo_engine_contract.views import ViewDefinition

# More rows than one insert statement carries in any shipped adapter (postgres
# pages 1000 rows, trino batches 500), so an atomicity case spans statements.
BULK_ROWS = 1200

COLUMNS = [
    {"name": "id", "type": "BIGINT", "nullable": False},
    {"name": "name", "type": "VARCHAR(20)", "nullable": False},
    {"name": "score", "type": "BIGINT", "nullable": True},
]
NAMES = ("id", "name", "score")
ARROW = pa.schema([("id", pa.int64()), ("name", pa.string()), ("score", pa.int64())])

# Every column in the key: an upsert has nothing to overwrite.
KEY_ONLY_COLUMNS = [
    {"name": "a", "type": "BIGINT", "nullable": False},
    {"name": "b", "type": "VARCHAR(20)", "nullable": False},
]
KEY_ONLY_ARROW = pa.schema([("a", pa.int64()), ("b", pa.string())])

# Names that need quoting: a reserved word, mixed case, a percent sign.
AWKWARD_COLUMNS = [
    {"name": "order", "type": "BIGINT", "nullable": False},
    {"name": "Rate", "type": "VARCHAR(20)", "nullable": False},
    {"name": "pct%", "type": "BIGINT", "nullable": True},
]
AWKWARD_NAMES = ("order", "Rate", "pct%")
AWKWARD_ARROW = pa.schema([("order", pa.int64()), ("Rate", pa.string()), ("pct%", pa.int64())])

# The shape of the first upsert node (daily FX rates).
FX_COLUMNS = [
    {"name": "rate_date", "type": "DATE", "nullable": False},
    {"name": "base", "type": "VARCHAR(3)", "nullable": False},
    {"name": "rate", "type": "DECIMAL(12,6)", "nullable": True},
]
FX_NAMES = ("rate_date", "base", "rate")
FX_ARROW = pa.schema(
    [("rate_date", pa.date32()), ("base", pa.string()), ("rate", pa.decimal128(12, 6))]
)


def quote(name: str) -> str:
    """*name* as an ANSI double-quoted identifier."""
    return '"' + name.replace('"', '""') + '"'


def table_of(schema: Any, rows: Sequence[Sequence[Any]]) -> Any:
    """An Arrow table of *rows* (tuples in *schema*'s column order)."""
    return pa.Table.from_pylist([dict(zip(schema.names, row)) for row in rows], schema=schema)


def bulk_rows(start: int) -> list[tuple[Any, ...]]:
    """BULK_ROWS valid ``ARROW`` rows with ids from *start*, then one whose NOT NULL name is NULL."""
    rows: list[tuple[Any, ...]] = [(i, f"n{i}", i) for i in range(start, start + BULK_ROWS)]
    rows.append((start + BULK_ROWS, None, 0))
    return rows


def canonical(rows: Iterable[Sequence[Any]]) -> list[tuple[Any, ...]]:
    """*rows* as tuples in a deterministic order, for comparing a table's contents."""
    return sorted((tuple(row) for row in rows), key=repr)


# A Job pod's first connections can be refused for a few seconds after the pod
# starts, until the cluster's NetworkPolicy engine has admitted the pod: an
# engine that rejects (k3s's kube-router) refuses at once instead of dropping
# the packets. ``from_env`` must wait out a refusal this long.
REFUSAL_SECONDS = 3.0


class LateOpeningPort:
    """A loopback port that refuses connections for a while, then forwards them.

    For *refuse_for* seconds no socket holds the port, so the kernel refuses
    every connection to it, as a NetworkPolicy engine that rejects does; then
    it listens and forwards each connection to *upstream*. With 0 seconds it is
    open at once. A port that Docker publishes cannot stand in for the refusal:
    Docker accepts the connection and then closes it, which a client reports as
    a dropped connection, not a refused one.
    """

    def __init__(self, upstream: tuple[str, int], refuse_for: float) -> None:
        self._upstream = upstream
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port: int = probe.getsockname()[1]
        self._lock = threading.Lock()
        self._closed = False
        self._listener: socket.socket | None = None
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(refuse_for, self._open)
        self._timer.daemon = True
        if refuse_for:
            self._timer.start()
        else:
            self._open()

    def __enter__(self) -> LateOpeningPort:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _open(self) -> None:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(16)
        with self._lock:
            if self._closed:
                listener.close()
                return
            self._listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(self._upstream)
            except OSError:
                client.close()
                continue
            with self._lock:
                closed = self._closed
                self._sockets.extend([client, upstream])
            if closed:  # close() has not seen this connection
                client.close()
                upstream.close()
                return
            threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()

    def close(self) -> None:
        """Stop listening and drop every forwarded connection."""
        self._timer.cancel()
        with self._lock:
            self._closed = True
            listener, sockets = self._listener, list(self._sockets)
        # shutdown() before close(): on Linux, close() alone does not wake a
        # thread blocked in accept() on the listener.
        for sock in ([listener] if listener else []) + sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()


def _pipe(source: socket.socket, sink: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, sink):
            with contextlib.suppress(OSError):
                sock.close()


class StartupConformance:
    """``from_env`` returns a working adapter when the warehouse refuses connections at first.

    Every adapter runs this class. Its fixtures:

    ``warehouse_address``
        The ``(host, port)`` of the real engine endpoint the adapter connects
        to first (for an engine whose catalog lives elsewhere, the endpoint
        ``from_env`` opens a connection to).
    ``adapter_from_env``
        A callable ``(host, port) -> adapter`` that points the engine's
        connection env at *host*:*port* and returns ``from_env()``.
    """

    def test_from_env_waits_out_a_warehouse_that_refuses_at_first(
        self, warehouse_address, adapter_from_env
    ):
        with LateOpeningPort(warehouse_address, refuse_for=REFUSAL_SECONDS) as port:
            adapter = adapter_from_env("127.0.0.1", port.port)
            try:
                rows = adapter.fetch("SELECT 1 AS one").to_pylist()
            finally:
                adapter.close()
        if rows != [{"one": 1}]:
            raise AssertionError(f"SELECT 1 AS one returned {rows}, expected [{{'one': 1}}]")

    def test_declares_a_drop_semantics(self, warehouse_address, adapter_from_env):
        adapter = adapter_from_env(*warehouse_address)
        try:
            declared = getattr(type(adapter), "drop_semantics", None)
        finally:
            adapter.close()
        if declared not in DROP_SEMANTICS:
            raise AssertionError(
                f"{type(adapter).__name__}.drop_semantics is {declared!r}, "
                f"expected one of {sorted(DROP_SEMANTICS)}"
            )


class ConformanceBase:
    """Helpers shared by the capability classes (fixtures: see the module docstring)."""

    def new_table(
        self,
        adapter: Any,
        schema: str,
        columns: list[dict[str, Any]],
        primary_key: Sequence[str] = (),
    ) -> str:
        """Create a fresh table through ``ensure_table`` and return its name."""
        table = f"conf_{uuid.uuid4().hex[:12]}"
        if primary_key:
            adapter.ensure_table(schema, table, columns, config={}, primary_key=primary_key)
        else:
            adapter.ensure_table(schema, table, columns, config={})
        return table

    def read_rows(
        self, adapter: Any, schema: str, table: str, names: Sequence[str]
    ) -> list[tuple[Any, ...]]:
        """Every row of ``schema.table`` as a tuple in *names* order, canonically sorted."""
        select = ", ".join(f"{quote(name)} AS c{index}" for index, name in enumerate(names))
        data = adapter.fetch(f"SELECT {select} FROM {quote(schema)}.{quote(table)}")
        return canonical(
            tuple(row[f"c{index}"] for index in range(len(names))) for row in data.to_pylist()
        )

    def create_view_from(self, adapter: Any, view: ViewDefinition) -> None:
        """Create *view* from its own SQL."""
        adapter.fetch(f"CREATE VIEW {quote(view.schema)}.{quote(view.name)} AS {view.sql}")

    def expect_rows(
        self,
        adapter: Any,
        schema: str,
        table: str,
        names: Sequence[str],
        expected: Iterable[Sequence[Any]],
    ) -> None:
        """Fail unless ``schema.table`` holds exactly *expected*, in any order."""
        actual = self.read_rows(adapter, schema, table, names)
        wanted = canonical(expected)
        if actual != wanted:
            raise AssertionError(f"{schema}.{table} holds {actual}, expected {wanted}")


class EmptyBuildConformance(ConformanceBase):
    """For every adapter: ``build_empty_from_sql`` builds from the SQL as its author wrote it.

    A release check runs a team's own text, so what the adapter puts after the
    SQL must not become a part of a comment that ends it.
    """

    def test_build_empty_from_sql_takes_sql_that_ends_in_a_line_comment(self, adapter, schema):
        rows = [(1, "Zürich", 10)]
        adapter.load(schema, "conf_source", table_of(ARROW, rows), columns=COLUMNS, config={})
        ref = f"{quote(schema)}.{quote('conf_source')}"
        adapter.build_empty_from_sql(
            schema, "conf_built", f"SELECT {quote('id')}, {quote('name')}\nFROM {ref} -- the last line"
        )
        self.expect_rows(adapter, schema, "conf_built", ("id", "name"), [])
        self.expect_rows(adapter, schema, "conf_source", NAMES, rows)


class CheckBindsConformance(ConformanceBase):
    """For every adapter: ``check_binds`` takes one read query and nothing else.

    A read query, a set operation such as ``EXCEPT`` included, binds against a
    table. A query that would write when it ran (a data-modifying CTE, ``SELECT
    ... INTO``) and two statements are refused with ``ValueError`` before any of
    the text reaches the engine (:func:`continuo_engine_contract.sql.ensure_single_read`).
    A read that ends in a ``;`` is taken where ``fetch`` takes it, and refused where
    ``fetch`` refuses it.
    """

    def _table_ref(self, adapter: Any, schema: str) -> str:
        table = self.new_table(adapter, schema, COLUMNS)
        return f"{quote(schema)}.{quote(table)}"

    def test_check_binds_accepts_a_read_of_a_table(self, adapter, schema):
        ref = self._table_ref(adapter, schema)
        adapter.check_binds(f"SELECT {quote('id')} FROM {ref}")

    def test_check_binds_accepts_a_set_operation(self, adapter, schema):
        ref = self._table_ref(adapter, schema)
        adapter.check_binds(f"SELECT {quote('id')} FROM {ref} EXCEPT SELECT {quote('id')} FROM {ref}")

    def test_check_binds_takes_a_last_semicolon_only_where_fetch_does(self, adapter, schema):
        read = f"SELECT {quote('id')} FROM {self._table_ref(adapter, schema)}"
        adapter.check_binds(read)
        adapter.fetch(read)

        def takes(run) -> bool:
            try:
                run(f"{read} ;")
            except Exception:  # each driver raises its own error
                return False
            return True

        assert takes(adapter.check_binds) == takes(adapter.fetch)

    def test_check_binds_refuses_a_query_that_deletes_in_a_cte(self, adapter, schema):
        ref = self._table_ref(adapter, schema)
        with pytest.raises(ValueError):
            adapter.check_binds(f"WITH x AS (DELETE FROM {ref} RETURNING *) SELECT * FROM x")

    def test_check_binds_refuses_select_into(self, adapter, schema):
        ref = self._table_ref(adapter, schema)
        with pytest.raises(ValueError):
            adapter.check_binds(f"SELECT * INTO {quote(schema)}.{quote('conf_copy')} FROM {ref}")

    def test_check_binds_refuses_two_statements(self, adapter, schema):
        ref = self._table_ref(adapter, schema)
        with pytest.raises(ValueError):
            adapter.check_binds(f"SELECT {quote('id')} FROM {ref}; DELETE FROM {ref}")


class QueryTimingConformance(ConformanceBase):
    """For an adapter that reports its queries (:func:`continuo_engine_contract.queries.timed_query`).

    An adapter reports every query it sends twice: when it sends it, and when its
    last row is back or it failed. These cases check it on a declared read, which
    is one ``SELECT`` with its row count and no table, and on ``load``, which
    reports its table (``schema.table``) and the rows it wrote; and that no report
    of either holds SQL text.
    """

    def heard(self, operation: Any) -> list[TimedQuery]:
        """The queries reported while ``operation()`` runs, in the order they ended."""
        sent: list[SentQuery] = []
        queries: list[TimedQuery] = []
        with listening_to_queries(queries.append, when_sent=sent.append):
            operation()
        if sorted(query.id for query in sent) != sorted(query.id for query in queries):
            raise AssertionError(f"the queries reported when they were sent are {sent}, and when they ended {queries}")
        for query in queries:
            if query.kind not in QUERY_KINDS | {OTHER} or not query.system:
                raise AssertionError(f"{query} names no kind of the closed list, or no engine")
        return queries

    def _loaded_table(self, adapter: Any, schema: str) -> str:
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.load(
            schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", 20), (3, "c", None)]),
            columns=COLUMNS, config={},
        )
        return table

    def test_a_read_is_one_select_timed_from_sent_to_last_row_back(self, adapter, schema):
        table = self._loaded_table(adapter, schema)
        read = f"SELECT {quote('id')} FROM {quote(schema)}.{quote(table)}"
        before, started = time.time_ns(), time.perf_counter_ns()
        queries = self.heard(lambda: adapter.fetch(read))
        elapsed = time.perf_counter_ns() - started
        told = [(q.kind, q.table, q.rows, q.failed) for q in queries]
        if told != [("SELECT", None, 3, False)]:
            raise AssertionError(f"a read of 3 rows was reported as {told}")
        (query,) = queries
        if query.sent_at < before or not 0 < query.answered_at - query.sent_at <= elapsed:
            raise AssertionError(f"{query} does not lie inside the {elapsed} ns the read took")

    def test_a_write_names_its_table_and_the_rows_it_wrote(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        rows = table_of(ARROW, [(1, "a", 10), (2, "b", 20), (3, "c", None)])
        queries = self.heard(lambda: adapter.load(schema, table, rows, columns=COLUMNS, config={}))
        written = [q for q in queries if q.table == f"{schema}.{table}" and q.rows == 3]
        if not written or any(q.failed for q in queries):
            raise AssertionError(f"no query on {schema}.{table} reports the 3 rows written: {queries}")

    def test_a_read_that_fails_is_reported_as_failed(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        missing = f"SELECT {quote('id')} FROM {quote(schema)}.{quote(table + '_missing')}"

        def failing_read() -> None:
            with pytest.raises(Exception):
                adapter.fetch(missing)

        told = [(q.kind, q.rows, q.failed) for q in self.heard(failing_read)]
        if told != [("SELECT", None, True)]:
            raise AssertionError(f"a read that failed was reported as {told}")

    def test_no_report_holds_sql_text(self, adapter, schema):
        table = self._loaded_table(adapter, schema)
        source = f"{quote(schema)}.{quote(table)}"
        read = f"SELECT 'conf-secret' AS c, {quote('id')} FROM {source} WHERE {quote('name')} <> 'conf-secret'"
        failing = f"SELECT {quote('conf-secret')} FROM {source}"
        row = table_of(ARROW, [(4, "conf-secret", 40)])

        def operations() -> None:
            adapter.fetch(read)
            with pytest.raises(Exception):
                adapter.fetch(failing)
            adapter.load(schema, table, row, columns=COLUMNS, config={})

        queries = self.heard(operations)
        leaked = [q for q in queries if "conf-secret" in repr(q)]
        if not queries:
            raise AssertionError("two reads and a write reported no query")
        if leaked:
            raise AssertionError(f"these reports hold a piece of the SQL they time: {leaked}")


class IntrospectionConformance(ConformanceBase):
    """For an adapter that is a ``TableIntrospection`` (every write capability is)."""

    def test_table_columns_reports_names_and_nullability(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        reported = sorted(
            ((column.name, column.nullable) for column in adapter.table_columns(schema, table))
        )
        expected = [("id", False), ("name", False), ("score", True)]
        if reported != expected:
            raise AssertionError(f"table_columns reported {reported}, expected {expected}")

    def test_table_columns_reports_each_columns_type_as_the_engine_names_it(self, adapter, schema):
        table = self.new_table(adapter, schema, FX_COLUMNS)
        types = {column.name: column.data_type for column in adapter.table_columns(schema, table)}
        folded = {name: _folded(data_type) for name, data_type in types.items()}
        if not folded.get("rate", "").endswith("(12,6)"):
            raise AssertionError(f"the type of a DECIMAL(12,6) column is {types.get('rate')!r}: "
                                 "it must name its precision and scale, as (12,6)")
        if "date" not in folded.get("rate_date", ""):
            raise AssertionError(f"the type of a DATE column is {types.get('rate_date')!r}")
        if not any(word in folded.get("base", "") for word in ("char", "string", "text")):
            raise AssertionError(f"the type of a VARCHAR(3) column is {types.get('base')!r}")

    def test_table_columns_of_a_missing_table_raises_lookup_error(self, adapter, schema):
        self.new_table(adapter, schema, COLUMNS)  # the schema exists; only the table is missing
        with pytest.raises(LookupError):
            adapter.table_columns(schema, f"conf_missing_{uuid.uuid4().hex[:8]}")

    def test_has_rows_of_an_empty_table_is_false(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        if adapter.has_rows(schema, table) is not False:
            raise AssertionError("has_rows of an empty table must be False")

    def test_has_rows_of_a_table_that_holds_a_row_is_true(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.load(schema, table, table_of(ARROW, [(1, "a", None)]), columns=COLUMNS, config={})
        if adapter.has_rows(schema, table) is not True:
            raise AssertionError("has_rows of a table that holds a row must be True")

    def test_has_rows_of_a_missing_table_raises_lookup_error(self, adapter, schema):
        self.new_table(adapter, schema, COLUMNS)  # the schema exists; only the table is missing
        with pytest.raises(LookupError):
            adapter.has_rows(schema, f"conf_missing_{uuid.uuid4().hex[:8]}")


@dataclass(frozen=True)
class TypePair:
    """The largest value of a type, as SQL, and what a column of another type does with it.

    *fit* is the answer where the column keeps the size its contract gives it.
    """

    value: str
    column: str
    fit: Fit


_LONG_TEXT = "a" * 50
_LARGE_NUMBER = "CAST(9999999999.99 AS DECIMAL(12,2))"
TYPE_PAIRS: dict[str, TypePair] = {
    "a shorter text": TypePair("CAST('ab' AS VARCHAR(2))", "VARCHAR(10)", Fit.FITS),
    "a longer text": TypePair(f"CAST('{_LONG_TEXT}' AS VARCHAR(50))", "VARCHAR(10)", Fit.TOO_LARGE),
    "a longer text, in a column with no size": TypePair(f"CAST('{_LONG_TEXT}' AS VARCHAR(50))", "TEXT", Fit.FITS),
    "a text with no size": TypePair(f"CAST('{_LONG_TEXT}' AS VARCHAR)", "VARCHAR(10)", Fit.SIZE_UNKNOWN),
    "a smaller number": TypePair("CAST(999.99 AS DECIMAL(5,2))", "DECIMAL(12,2)", Fit.FITS),
    "a larger number": TypePair(_LARGE_NUMBER, "DECIMAL(5,2)", Fit.TOO_LARGE),
    "a number with more decimals": TypePair("CAST(99.999 AS DECIMAL(5,3))", "DECIMAL(5,2)", Fit.ROUNDED),
    "a sum": TypePair(f"SUM({_LARGE_NUMBER})", "DECIMAL(7,2)", Fit.SIZE_UNKNOWN),
    "a sum, in the largest number": TypePair(f"SUM({_LARGE_NUMBER})", "DECIMAL(38,2)", Fit.FITS),
    "a shorter integer": TypePair("CAST(2147483647 AS INTEGER)", "BIGINT", Fit.FITS),
    "a longer integer": TypePair("CAST(9223372036854775807 AS BIGINT)", "INTEGER", Fit.TOO_LARGE),
    "a shorter float": TypePair("CAST(3.4028235e38 AS REAL)", "DOUBLE PRECISION", Fit.FITS),
}
# What the engine does with the value of a pair, by the answer it must give for it.
_STORED = {
    Fit.FITS: "stored unchanged", Fit.ROUNDED: "stored rounded",
    Fit.TOO_LARGE: "refused", Fit.SIZE_UNKNOWN: "refused",
}


@dataclass(frozen=True)
class TypeChange:
    """A column's type before and after a change, as SQL names both.

    *value* is one that the old type holds. *wanted* is one that only the new type holds, and None
    where the new type holds no more than the old one.
    """

    old: str
    new: str
    value: str
    wanted: str | None = None


TYPE_CHANGES: dict[str, TypeChange] = {
    "a longer text": TypeChange("VARCHAR(2)", "VARCHAR(10)", "'ab'", "'abcdefghij'"),
    "a text that loses its size": TypeChange("VARCHAR(2)", "VARCHAR", "'ab'", f"'{_LONG_TEXT}'"),
    "a larger number": TypeChange("DECIMAL(5,2)", "DECIMAL(12,2)", "999.99", "9999999999.99"),
    "a number of more than 18 digits": TypeChange(
        "DECIMAL(12,2)", "DECIMAL(38,2)", "9999999999.99", "999999999999999999999999999999999999.99"
    ),
    "a number with more decimals": TypeChange("DECIMAL(5,2)", "DECIMAL(14,4)", "999.99", "9999999999.9999"),
    "an integer that becomes a bigint": TypeChange("INTEGER", "BIGINT", "2147483647", "9223372036854775807"),
    "a real that becomes a double": TypeChange("REAL", "DOUBLE PRECISION", "1.5", "1.7976931348623157e308"),
    "a shorter text": TypeChange("VARCHAR(10)", "VARCHAR(2)", "'abcdefghij'"),
    "a smaller number": TypeChange("DECIMAL(12,2)", "DECIMAL(5,2)", "9999999999.99"),
    "more decimals in as many digits": TypeChange("DECIMAL(12,2)", "DECIMAL(12,4)", "9999999999.99"),
    "a bigint that becomes an integer": TypeChange("BIGINT", "INTEGER", "9223372036854775807"),
    "a number that becomes a text": TypeChange("INTEGER", "VARCHAR(20)", "7"),
}


class TypeComparisonConformance(ConformanceBase):
    """For an adapter that is a ``TypeComparison``.

    ``query_columns`` gives the columns a table built from the query has, reads no row,
    takes one read query and nothing else, and tells a query that only another session can
    read from a warehouse that is gone. A type fits in a column exactly when the engine
    stores the type's largest value there unchanged, and ``cast_cuts_text`` says what a cast
    does. A change that ``changes_in_place`` names is made in a table with rows: it keeps them,
    writes none of them again, and a query still finds them by the changed column. The engine
    takes the short name of each type for the type. ``relation_kind`` tells a view from a table.
    The class also takes the fixtures of :class:`StartupConformance`.

    An adapter's suite supplies :meth:`storage_of`, and overrides :meth:`insert_row`,
    :meth:`change_type` and :meth:`count_equal` when its engine writes those statements in
    another way.
    """

    def storage_of(self, adapter: Any, schema: str, table: str) -> Any:
        """What the engine gives a new value when it writes the rows of a table again, such as the names of its files."""
        raise NotImplementedError(f"{type(self).__name__} must say where {schema}.{table} keeps its rows")

    def insert_row(self, adapter: Any, schema: str, table: str, select: str, times: int = 1) -> None:
        """Add the row that *select* gives to ``schema.table``, *times* times in one statement."""
        adapter.fetch(f"INSERT INTO {quote(schema)}.{quote(table)} {' UNION ALL '.join([select] * times)}")

    def change_type(self, adapter: Any, schema: str, table: str, column: str, new: str) -> None:
        """Give a column of ``schema.table`` the type *new*."""
        adapter.fetch(f"ALTER TABLE {quote(schema)}.{quote(table)} ALTER COLUMN {quote(column)} SET DATA TYPE {new}")

    def count_equal(self, adapter: Any, schema: str, table: str, column: str, value: str) -> list[int]:
        """How many rows of ``schema.table`` hold *value*, as SQL, in *column*: by a filter and by a join."""
        source = f"{quote(schema)}.{quote(table)} t"
        return [adapter.fetch(f"SELECT COUNT(*) AS {quote('n')} FROM {source} {found_by}").to_pylist()[0]["n"] for found_by in (
            f"WHERE t.{quote(column)} = {value}",
            f"JOIN (SELECT {value} AS {quote('w')}) o ON t.{quote(column)} = o.{quote('w')}",
        )]

    def test_query_columns_gives_the_columns_of_a_table_built_from_the_query(self, adapter, schema):
        sql = (
            f"SELECT CAST('a' AS VARCHAR(20)) AS {quote('code')}, CAST(1.5 AS DECIMAL(12,6)) AS {quote('rate')}, "
            f"SUM(CAST(1.5 AS DECIMAL(12,2))) AS {quote('total')}, CAST(1 AS INTEGER) AS {quote('n')}, "
            f"CAST('2026-10-08' AS DATE) AS {quote('day')} -- the last line"
        )
        adapter.ensure_schema(schema)
        adapter.build_empty_from_sql(schema, "conf_built", sql)
        given, built = adapter.query_columns(sql), adapter.table_columns(schema, "conf_built")
        if [column.name for column in given] != ["code", "rate", "total", "n", "day"]:
            raise AssertionError(f"query_columns gave {given}, expected the columns in the query's order")
        types = {column.name: column.data_type for column in built}
        for column in given:
            if _folded(column.data_type) == _folded(types[column.name]):
                continue
            held = adapter.column_type(types[column.name])
            if held is None or held.kind is not TypeKind.TEXT or held.size is not None:
                raise AssertionError(f"{column.name} is {column.data_type!r} in the query and "
                                     f"{types[column.name]!r} in a table built from it")

    def test_query_columns_reads_no_row(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.load(schema, table, table_of(ARROW, [(1, "a", None)]), columns=COLUMNS, config={})
        fails_on_the_row = (
            f"SELECT CAST({quote('name')} AS INTEGER) AS {quote('n')} FROM {quote(schema)}.{quote(table)}"
        )
        with pytest.raises(Exception):
            adapter.fetch(fails_on_the_row)
        if [column.name for column in adapter.query_columns(fails_on_the_row)] != ["n"]:
            raise AssertionError("query_columns did not give the one column n")

    @pytest.mark.parametrize("sql", [
        "WITH x AS (DELETE FROM {table} RETURNING *) SELECT * FROM x",
        "SELECT * INTO {copy} FROM {table}",
        "SELECT {id} FROM {table}; DELETE FROM {table}",
    ])
    def test_query_columns_refuses_what_is_not_one_read_query(self, adapter, schema, sql):
        table = f"{quote(schema)}.{quote(self.new_table(adapter, schema, COLUMNS))}"
        copy = f"{quote(schema)}.{quote('conf_copy')}"
        with pytest.raises(ValueError):
            adapter.query_columns(sql.format(table=table, copy=copy, id=quote("id")))

    @pytest.mark.parametrize("sql", ["SELECT {a} FROM {schema}.{missing}", "SELECT conf_missing(1) AS {a}"])
    def test_query_columns_tells_a_query_that_only_another_session_can_read(self, adapter, schema, sql):
        adapter.ensure_schema(schema)
        with pytest.raises(UnreadableQueryError):
            adapter.query_columns(sql.format(a=quote("a"), schema=quote(schema), missing=quote("conf_missing")))
        if [column.name for column in adapter.query_columns(f"SELECT 1 AS {quote('n')}")] != ["n"]:
            raise AssertionError("query_columns no longer answers after a query that it could not read")

    def test_query_columns_keeps_the_drivers_error_when_the_warehouse_is_gone(
        self, warehouse_address, adapter_from_env
    ):
        with LateOpeningPort(warehouse_address, refuse_for=0) as port:
            adapter = adapter_from_env("127.0.0.1", port.port)
        # The port is closed now, so nothing of the warehouse answers.
        try:
            with pytest.raises(Exception) as caught:  # each driver raises its own error
                adapter.query_columns("SELECT * FROM information_schema.tables")
        finally:
            adapter.close()
        if isinstance(caught.value, UnreadableQueryError):
            raise AssertionError(f"query_columns says that a warehouse which is gone refused the query: {caught.value}")

    @pytest.mark.parametrize("pair", TYPE_PAIRS.values(), ids=TYPE_PAIRS)
    def test_a_type_fits_in_a_column_when_its_largest_value_does(self, adapter, schema, pair):
        columns = [_column("v", pair.column)]
        table = self.new_table(adapter, schema, columns)
        read = f"SELECT {pair.value} AS {quote('v')}"
        (given,), (held,) = adapter.query_columns(read), adapter.table_columns(schema, table)
        kept = adapter.column_type(held.data_type)
        fit = Fit.FITS if kept is not None and kept.size is None else pair.fit
        _require_fit(adapter, given.data_type, held.data_type, fit)
        data = adapter.fetch(read)
        value = data.to_pylist()[0]["v"]
        try:
            adapter.load(schema, table, data, columns=columns, config={})
        except Exception:  # each driver raises its own error
            done = "refused"
        else:
            unchanged = self.read_rows(adapter, schema, table, ["v"]) == [(value,)]
            done = "stored unchanged" if unchanged else "stored rounded"
        if done != _STORED[fit]:
            raise AssertionError(f"{given.data_type} in {held.data_type} is {fit}, "
                                 f"but the value {value!r} was {done}")

    def test_rounding_refuses_only_the_values_that_get_one_more_digit(self, adapter, schema):
        columns = [_column("v", "DECIMAL(4,2)")]
        table = self.new_table(adapter, schema, columns)
        (given,) = adapter.query_columns(f"SELECT CAST(1.5 AS DECIMAL(5,3)) AS {quote('v')}")
        (held,) = adapter.table_columns(schema, table)
        _require_fit(adapter, given.data_type, held.data_type, Fit.ROUNDED)
        largest_kept = adapter.fetch(f"SELECT CAST(99.994 AS DECIMAL(5,3)) AS {quote('v')}")
        adapter.load(schema, table, largest_kept, columns=columns, config={})
        if (rows := self.read_rows(adapter, schema, table, ["v"])) != [(Decimal("99.99"),)]:
            raise AssertionError(f"99.994 was stored as {rows}, expected 99.99")
        with pytest.raises(Exception):  # rounded, it is 100.00
            adapter.load(schema, table, adapter.fetch(f"SELECT CAST(99.995 AS DECIMAL(5,3)) AS {quote('v')}"),
                         columns=columns, config={})

    def test_a_longer_float_does_not_fit_in_a_shorter_one(self, adapter, schema):
        # A data contract has no REAL, so no load can write one: the type comes from a query,
        # and a cast shows that a real does not hold the value.
        largest = "CAST(1.7976931348623157e308 AS DOUBLE PRECISION)"
        longer, shorter = adapter.query_columns(f"SELECT {largest} AS a, CAST(1.5 AS REAL) AS b")
        _require_fit(adapter, longer.data_type, shorter.data_type, Fit.TOO_LARGE)
        try:
            (row,) = adapter.fetch(f"SELECT CAST({largest} AS REAL) AS v").to_pylist()
        except Exception:  # each driver raises its own error
            return
        if row["v"] == sys.float_info.max:
            raise AssertionError(f"{shorter.data_type} holds the largest value of {longer.data_type}")

    def test_cast_cuts_text_says_what_a_cast_does_with_a_text_that_is_too_long(self, adapter, schema):
        try:
            (row,) = adapter.fetch("SELECT CAST('abcdef' AS VARCHAR(3)) AS v").to_pylist()
            cuts = row["v"] != "abcdef"
        except Exception:  # a cast that fails loses nothing without an error
            cuts = False
        declared = getattr(type(adapter), "cast_cuts_text", None)
        if declared is not cuts:
            raise AssertionError(f"{type(adapter).__name__}.cast_cuts_text is {declared!r}, "
                                 f"and a cast of a text that is too long {'cuts it' if cuts else 'does not cut it'}")


    def need_of(self, adapter: Any, schema: str, change: TypeChange) -> str:
        """What the adapter answers for *change*: ``nothing``, ``in place`` or ``a new table``."""
        (table, old), (_, new) = (self._table_of(adapter, schema, type_) for type_ in (change.old, change.new))
        if old == new:
            return "nothing"
        return "in place" if adapter.changes_in_place(schema, table, {"v": (old, new)}) == {"v"} else "a new table"

    def _table_of(self, adapter: Any, schema: str, type_: str) -> tuple[str, str]:
        """An empty table with one column ``v`` of *type_*, as SQL names it, and the name the engine gives the type."""
        adapter.ensure_schema(schema)
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.build_empty_from_sql(schema, table, f"SELECT CAST(NULL AS {type_}) AS {quote('v')}")
        return table, adapter.table_columns(schema, table)[0].data_type

    def done_in_place(self, adapter: Any, schema: str, change: TypeChange) -> bool:
        """Whether the engine makes *change* in a table with rows, keeps and still finds them, and writes none of them again.

        An engine notes the smallest and the largest value of a column beside the rows, and reads
        them to find a row. A change that leaves those notes unreadable breaks every query that
        filters or joins on the column, and a query of all rows does not show it.
        """
        _, new = self._table_of(adapter, schema, change.new)
        table = f"conf_{uuid.uuid4().hex[:12]}"
        row = f"SELECT CAST({change.value} AS {change.old}) AS {quote('v')}"
        adapter.build_empty_from_sql(schema, table, row)
        # More rows than an engine keeps beside its files.
        self.insert_row(adapter, schema, table, row, times=20)
        rows, stored = self.read_rows(adapter, schema, table, ["v"]), self.storage_of(adapter, schema, table)
        if not stored:
            raise AssertionError(f"storage_of says nothing of {schema}.{table}, which holds {len(rows)} rows")
        # The short name of the new type, which continuo gives an ALTER TABLE.
        try:
            self.change_type(adapter, schema, table, "v", str(adapter.column_type(new)))
        except Exception:  # each driver raises its own error
            return False
        if adapter.table_columns(schema, table)[0].data_type != new:
            raise AssertionError(f"the column is {adapter.table_columns(schema, table)[0].data_type!r} and not {new!r}")
        if self.storage_of(adapter, schema, table) != stored or self.read_rows(adapter, schema, table, ["v"]) != rows:
            return False

        def finds_the_rows() -> bool:
            value = f"CAST(CAST({change.value} AS {change.old}) AS {change.new})"
            try:
                return set(self.count_equal(adapter, schema, table, "v", value)) == {len(rows)}
            except Exception:  # each driver raises its own error
                return False

        if not finds_the_rows():
            return False
        if change.wanted is not None:
            self.insert_row(adapter, schema, table, f"SELECT CAST({change.wanted} AS {change.new}) AS {quote('v')}")
            held = self.read_rows(adapter, schema, table, ["v"])
            if len(held) != len(rows) + 1 or len(set(held)) != 2:
                raise AssertionError(f"the changed column holds {set(held)} after {change.wanted} was added")
        return finds_the_rows()

    @pytest.mark.parametrize("change", TYPE_CHANGES.values(), ids=TYPE_CHANGES)
    def test_a_change_in_place_keeps_the_rows_and_writes_none_again(self, adapter, schema, change):
        """An adapter may always answer no: continuo then builds a new table."""
        if self.need_of(adapter, schema, change) == "in place" and not self.done_in_place(adapter, schema, change):
            raise AssertionError(f"changes_in_place says yes to {change.old} -> {change.new}, "
                                 "and the engine refuses it, loses a value, writes the rows again "
                                 "or no longer finds them by the column")

    @pytest.mark.parametrize("name", sorted({name for change in TYPE_CHANGES.values() for name in (change.old, change.new)}))
    def test_the_engine_takes_the_short_name_of_a_type_for_the_type(self, adapter, schema, name):
        """continuo shows a type by this name, and gives it to an ``ALTER TABLE``."""
        self.expect_the_short_name_taken(adapter, schema, name)

    def expect_the_short_name_taken(self, adapter: Any, schema: str, name: str) -> None:
        """AssertionError unless the engine reads ``str(column_type(...))`` of the type *name* as the same type."""
        _, given = self._table_of(adapter, schema, name)
        short = str(adapter.column_type(given))
        _, read = self._table_of(adapter, schema, short)
        if read != given:
            raise AssertionError(f"the short name of {given!r} is {short!r}, which the engine reads as {read!r}")

    def test_relation_kind_tells_a_view_from_a_table(self, adapter, schema):
        """An adapter that keeps the default takes both for a table."""
        table = self.new_table(adapter, schema, COLUMNS)
        view = ViewDefinition(schema, f"{table}_view", f"SELECT * FROM {quote(schema)}.{quote(table)}")
        self.create_view_from(adapter, view)
        kinds = [adapter.relation_kind(schema, name) for name in (table, view.name)]
        keeps_the_default = type(adapter).relation_kind is TypeComparison.relation_kind
        if kinds != ["table", "table" if keeps_the_default else "view"]:
            raise AssertionError(f"relation_kind says {kinds} of a table and a view")
        columns = sorted(column.name for column in adapter.table_columns(schema, view.name))
        if columns != sorted(column["name"] for column in COLUMNS):
            raise AssertionError(f"table_columns reports {columns} of a view of the table {table}")

    def test_relation_kind_takes_no_materialized_view_for_a_view(self, adapter, schema):
        """dbt drops a view in the place of an incremental table, and leaves a materialized one there."""
        table = self.new_table(adapter, schema, COLUMNS)
        stored = f"{quote(schema)}.{quote(f'{table}_stored')}"
        try:
            adapter.fetch(f"CREATE MATERIALIZED VIEW {stored} AS SELECT * FROM {quote(schema)}.{quote(table)}")
        except Exception:  # each driver raises its own error
            pytest.skip("the engine creates no materialized view here")
        kind = adapter.relation_kind(schema, f"{table}_stored")
        adapter.fetch(f"DROP MATERIALIZED VIEW {stored}")
        if kind == "view":
            raise AssertionError("relation_kind takes a materialized view for a view")


def _require_fit(adapter: Any, given: str, held: str, fit: Fit) -> None:
    """AssertionError unless the adapter answers *fit* for a value of type *given* in a column of type *held*."""
    value_type, column_type = adapter.column_type(given), adapter.column_type(held)
    if value_type is None or column_type is None:
        raise AssertionError(f"the adapter reads no size in {given!r} or {held!r}")
    if (answer := value_type.fit_in(column_type)) is not fit:
        raise AssertionError(f"{given} in {held} is {answer}, expected {fit}")


def _folded(data_type: str) -> str:
    return "".join(data_type.lower().split())


def _column(name: str, type_: str, nullable: bool = True) -> dict[str, Any]:
    return {"name": name, "type": type_, "nullable": nullable}


def _money(precision: int, scale: int, *values: str | None) -> Any:
    return pa.array(
        [None if value is None else Decimal(value) for value in values], pa.decimal128(precision, scale)
    )


_ID = _column("id", "BIGINT", nullable=False)


@dataclass(frozen=True)
class ContractChange:
    """A table's columns and rows before a contract change, and after it. Each side has ``id`` 1 (and 2)."""

    before: list[dict[str, Any]]
    old: dict[str, Any]
    after: list[dict[str, Any]]
    new: dict[str, Any]


# Every way a contract's columns can change, each with rows only the new table can hold where there are any.
CONTRACT_CHANGES: dict[str, ContractChange] = {
    "a bigger number size, and a value that needs it": ContractChange(
        [_ID, _column("v", "DECIMAL(6,2)")], {"id": [1], "v": _money(6, 2, "1.25")},
        [_ID, _column("v", "DECIMAL(12,2)")], {"id": [1], "v": _money(12, 2, "1234567.89")},
    ),
    "a bigger number size, and small values": ContractChange(
        [_ID, _column("v", "DECIMAL(6,2)")], {"id": [1], "v": _money(6, 2, "1.25")},
        [_ID, _column("v", "DECIMAL(12,2)")], {"id": [1], "v": _money(12, 2, "2.50")},
    ),
    "a smaller number size": ContractChange(
        [_ID, _column("v", "DECIMAL(12,2)")], {"id": [1], "v": _money(12, 2, "1234567.89")},
        [_ID, _column("v", "DECIMAL(6,2)")], {"id": [1], "v": _money(6, 2, "2.50")},
    ),
    "a new column": ContractChange(
        [_ID], {"id": [1]},
        [_ID, _column("v", "VARCHAR(20)")], {"id": [1, 2], "v": ["a", None]},
    ),
    "a removed column": ContractChange(
        [_ID, _column("v", "VARCHAR(20)")], {"id": [1], "v": ["a"]},
        [_ID], {"id": [1, 2]},
    ),
    "a removed required column": ContractChange(
        [_ID, _column("v", "VARCHAR(20)", nullable=False)], {"id": [1], "v": ["a"]},
        [_ID], {"id": [1, 2]},
    ),
    "a number that becomes text": ContractChange(
        [_ID, _column("v", "BIGINT")], {"id": [1], "v": [10]},
        [_ID, _column("v", "VARCHAR(20)")], {"id": [1], "v": ["ten"]},
    ),
    "a text that becomes a number": ContractChange(
        [_ID, _column("v", "VARCHAR(20)")], {"id": [1], "v": ["ten"]},
        [_ID, _column("v", "BIGINT")], {"id": [1], "v": [10]},
    ),
    "a column that becomes required": ContractChange(
        [_ID, _column("v", "BIGINT")], {"id": [1], "v": pa.array([None], pa.int64())},
        [_ID, _column("v", "BIGINT", nullable=False)], {"id": [1], "v": [10]},
    ),
    "a column that becomes optional, and a missing value": ContractChange(
        [_ID, _column("v", "BIGINT", nullable=False)], {"id": [1], "v": [10]},
        [_ID, _column("v", "BIGINT")], {"id": [1], "v": pa.array([None], pa.int64())},
    ),
}


class LoadConformance(ConformanceBase):
    """For every adapter: ``load`` ends with exactly the table its columns describe, holding exactly its rows.

    The shape of a table is read by :meth:`shape_of`, from ``table_columns``; an
    adapter that is no ``TableIntrospection`` overrides it. The tables of a
    schema are read by :meth:`relations_of`, from ``information_schema.tables``.
    Views are created through :meth:`create_view_from`, and :meth:`catalog_of`
    gives the first part of a three-part name.

    What differs between engines is not checked here and belongs in the
    adapter's own suite: the layout ``config`` gives the table, and what a
    reader sees while a load runs.
    """

    def shape_of(self, adapter: Any, schema: str, table: str) -> list[tuple[str, bool, str]]:
        """``(name, nullable, type)`` of each column of ``schema.table``, in name order."""
        return sorted(
            (column.name, column.nullable, column.data_type)
            for column in adapter.table_columns(schema, table)
        )

    def relations_of(self, adapter: Any, schema: str) -> list[str]:
        """The name of every table and view in *schema*, in name order."""
        listed = adapter.fetch(
            "SELECT table_name AS name FROM information_schema.tables "
            f"WHERE table_schema = '{schema}'"
        )
        return sorted(row["name"] for row in listed.to_pylist())

    def catalog_of(self, adapter: Any, schema: str) -> str:
        """The catalog, or database, that holds *schema*, as a three-part name spells it."""
        listed = adapter.fetch(
            f"SELECT DISTINCT table_catalog AS name FROM information_schema.tables WHERE table_schema = '{schema}'"
        )
        (row,) = listed.to_pylist()
        return row["name"]

    def expect_shape(
        self, adapter: Any, schema: str, table: str, columns: list[dict[str, Any]]
    ) -> None:
        """Fail unless ``schema.table`` has the columns, types and required columns of an empty table built from *columns*."""
        empty = self.new_table(adapter, schema, columns)
        actual, wanted = self.shape_of(adapter, schema, table), self.shape_of(adapter, schema, empty)
        if actual != wanted:
            raise AssertionError(
                f"{schema}.{table} has the columns {actual} after load, "
                f"and an empty table of the same contract has {wanted}"
            )

    def _view(self, schema: str, name: str, source_schema: str, source: str) -> ViewDefinition:
        """A view of every column its source has when the view is created."""
        return ViewDefinition(schema, name, f"SELECT * FROM {quote(source_schema)}.{quote(source)}")

    def test_the_first_load_creates_the_table_and_its_schema(self, adapter, schema):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(
            schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", None)]), columns=COLUMNS, config={}
        )
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10), (2, "b", None)])
        self.expect_shape(adapter, schema, table, COLUMNS)

    def test_a_load_replaces_every_row(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", 20)]), columns=COLUMNS, config={})
        adapter.load(schema, table, table_of(ARROW, [(3, "c", 30)]), columns=COLUMNS, config={})
        self.expect_rows(adapter, schema, table, NAMES, [(3, "c", 30)])
        adapter.load(schema, table, table_of(ARROW, []), columns=COLUMNS, config={})
        self.expect_rows(adapter, schema, table, NAMES, [])

    @pytest.mark.parametrize("change", CONTRACT_CHANGES.values(), ids=CONTRACT_CHANGES)
    def test_a_load_after_a_contract_change_builds_the_new_table(self, adapter, schema, change):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(schema, table, pa.table(change.old), columns=change.before, config={})
        data = pa.table(change.new)
        adapter.load(schema, table, data, columns=change.after, config={})
        self.expect_shape(adapter, schema, table, change.after)
        names = [column["name"] for column in change.after]
        rows = [tuple(row[name] for name in names) for row in data.to_pylist()]
        self.expect_rows(adapter, schema, table, names, rows)

    def test_repeated_loads_leave_the_same_columns_and_no_other_table(self, adapter, schema):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        for run in range(3):
            adapter.load(schema, table, table_of(ARROW, [(run, "a", 10)]), columns=COLUMNS, config={})
        if self.relations_of(adapter, schema) != [table]:
            raise AssertionError(
                f"three loads of {schema}.{table} left {self.relations_of(adapter, schema)}"
            )
        self.expect_shape(adapter, schema, table, COLUMNS)

    def test_a_load_that_fails_leaves_the_old_table_and_the_next_one_succeeds(self, adapter, schema):
        """More rows than one insert statement carries, into new columns; the last violates NOT NULL."""
        table = f"conf_{uuid.uuid4().hex[:12]}"
        before = [_ID, _column("score", "BIGINT")]
        adapter.load(schema, table, pa.table({"id": [1], "score": [10]}), columns=before, config={})
        with pytest.raises(Exception):
            adapter.load(schema, table, table_of(ARROW, bulk_rows(100)), columns=COLUMNS, config={})
        self.expect_rows(adapter, schema, table, ("id", "score"), [(1, 10)])
        self.expect_shape(adapter, schema, table, before)
        adapter.load(schema, table, table_of(ARROW, [(2, "b", 20)]), columns=COLUMNS, config={})
        self.expect_rows(adapter, schema, table, NAMES, [(2, "b", 20)])
        left = [name for name in self.relations_of(adapter, schema) if not name.startswith("conf_")]
        if left:
            raise AssertionError(f"a failed load and the next one left {left} in {schema}")

    def test_a_load_names_its_columns(self, adapter, schema):
        """The data's column order need not match the contract's."""
        table = f"conf_{uuid.uuid4().hex[:12]}"
        reordered = pa.table({"score": [10], "name": ["a"], "id": [1]})
        adapter.load(schema, table, reordered, columns=COLUMNS, config={})
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])

    def test_a_load_quotes_awkward_identifiers(self, adapter, schema):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        for row in [(1, "x", 5), (2, "y", None)]:
            adapter.load(schema, table, table_of(AWKWARD_ARROW, [row]), columns=AWKWARD_COLUMNS, config={})
            self.expect_rows(adapter, schema, table, AWKWARD_NAMES, [row])

    def test_an_owned_view_shows_the_new_columns_and_so_does_a_view_on_it(self, adapter, schema):
        """The views are given outermost first, and one is in another schema."""
        table = f"conf_{uuid.uuid4().hex[:12]}"
        other = f"conf_other_{uuid.uuid4().hex[:8]}"
        inner = self._view(schema, f"{table}_inner", schema, table)
        outer = self._view(other, f"{table}_outer", schema, inner.name)
        adapter.load(schema, table, pa.table({"id": [1], "v": [10]}), columns=[_ID, _column("v", "BIGINT")], config={})
        adapter.ensure_schema(other)
        try:
            self.create_view_from(adapter, inner)
            self.create_view_from(adapter, outer)
            adapter.load(
                schema, table, pa.table({"id": [2], "v": ["two"], "added": [20]}),
                columns=[_ID, _column("v", "VARCHAR(20)"), _column("added", "BIGINT")],
                config={}, views=[outer, inner],
            )
            for view in (inner, outer):
                self.expect_rows(adapter, view.schema, view.name, ("id", "v", "added"), [(2, "two", 20)])
        finally:
            adapter.drop_schema(other)

    def test_owned_views_that_name_the_catalog_are_created_in_their_order(self, adapter, schema):
        """dbt writes every name with its catalog; the views are given outermost first."""
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10)]), columns=COLUMNS, config={})
        within = f"{quote(self.catalog_of(adapter, schema))}.{quote(schema)}"
        sources = [table, *(f"{table}_{n}" for n in range(3))]
        views = [
            ViewDefinition(schema, name, f"SELECT * FROM {within}.{quote(source)}")
            for source, name in zip(sources, sources[1:])
        ]
        for view in views:
            self.create_view_from(adapter, view)
        adapter.load(
            schema, table, table_of(ARROW, [(2, "b", 20)]), columns=COLUMNS, config={}, views=views[::-1]
        )
        for view in views:
            self.expect_rows(adapter, schema, view.name, NAMES, [(2, "b", 20)])

    def test_an_owned_view_that_is_not_below_the_table_is_left_alone(self, adapter, schema):
        """One reads another table, and one does not exist: neither is created."""
        table, elsewhere = f"conf_{uuid.uuid4().hex[:12]}", self.new_table(adapter, schema, COLUMNS)
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10)]), columns=COLUMNS, config={})
        unrelated = self._view(schema, f"{table}_unrelated", schema, elsewhere)
        self.create_view_from(adapter, unrelated)
        adapter.load(
            schema, table, table_of(ARROW, [(2, "b", 20)]), columns=COLUMNS, config={},
            views=[
                self._view(schema, unrelated.name, schema, table),
                self._view(schema, f"{table}_absent", schema, table),
            ],
        )
        self.expect_rows(adapter, schema, unrelated.name, NAMES, [])
        if f"{table}_absent" in self.relations_of(adapter, schema):
            raise AssertionError(f"load created {schema}.{table}_absent, which did not exist")

    def test_a_view_that_is_not_owned_goes_with_the_table_only_where_a_drop_cascades(
        self, adapter, schema, caplog
    ):
        """And where it goes, the log says so: whoever made it learns it from nothing else."""
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10)]), columns=COLUMNS, config={})
        view = self._view(schema, f"{table}_hand", schema, table)
        self.create_view_from(adapter, view)
        owners = [found.owner for found in adapter.dependents(schema, table).objects] if isinstance(
            adapter, DependentsIntrospection) else []
        with caplog.at_level("INFO"):
            adapter.load(schema, table, table_of(ARROW, [(2, "b", 20)]), columns=COLUMNS, config={})
        if type(adapter).drop_semantics == "late_binding":
            self.expect_rows(adapter, schema, view.name, NAMES, [(2, "b", 20)])
            return
        if view.name in self.relations_of(adapter, schema):
            raise AssertionError(f"{schema}.{view.name} is still there after the table it reads was dropped")
        logged = [record.getMessage() for record in caplog.records]
        said = ("view", schema, view.name, *owners)
        if not any(all(word in line for word in said) for line in logged):
            raise AssertionError(f"load deleted {schema}.{view.name}, and no log line holds all of {said}: {logged}")

    @pytest.mark.parametrize("column_type,config", [
        ("BIGINT) --", {}), ("NOSUCHTYPE", {}), ("BIGINT", {"no_such_key": 1}),
    ])
    def test_a_type_or_config_the_engine_does_not_know_is_refused_before_anything_changes(
        self, adapter, schema, column_type, config
    ):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10)]), columns=COLUMNS, config={})
        with pytest.raises(ValueError):
            adapter.load(
                schema, table, pa.table({"id": [2]}),
                columns=[{**_ID, "type": column_type}], config=config,
            )
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])
        if self.relations_of(adapter, schema) != [table]:
            raise AssertionError(f"a refused load left {self.relations_of(adapter, schema)} in {schema}")

    def test_an_owned_view_that_cannot_be_created_fails_the_load_by_name(self, adapter, schema):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(schema, table, pa.table({"id": [1], "v": [10]}), columns=[_ID, _column("v", "BIGINT")], config={})
        view = ViewDefinition(
            schema, f"{table}_view", f"SELECT {quote('v')} FROM {quote(schema)}.{quote(table)}"
        )
        self.create_view_from(adapter, view)
        with pytest.raises(Exception, match=view.name):
            adapter.load(schema, table, pa.table({"id": [2]}), columns=[_ID], config={}, views=[view])

    def test_an_owned_view_that_is_not_one_read_is_refused_before_anything_changes(self, adapter, schema):
        table = f"conf_{uuid.uuid4().hex[:12]}"
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10)]), columns=COLUMNS, config={})
        ref = f"{quote(schema)}.{quote(table)}"
        view = self._view(schema, f"{table}_view", schema, table)
        self.create_view_from(adapter, view)
        stacked = ViewDefinition(schema, view.name, f"SELECT * FROM {ref}; DROP TABLE {ref}")
        with pytest.raises(ValueError, match=view.name):
            adapter.load(
                schema, table, table_of(ARROW, [(2, "b", 20)]), columns=COLUMNS, config={}, views=[stacked]
            )
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])


class AppendConformance(ConformanceBase):
    """For an adapter that is an ``AppendCapable``."""

    def test_append_into_an_empty_table(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.append(schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", None)]))
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10), (2, "b", None)])

    def test_two_appends_accumulate(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.append(schema, table, table_of(ARROW, [(1, "a", 10)]))
        adapter.append(schema, table, table_of(ARROW, [(2, "b", 20), (3, "c", 30)]))
        self.expect_rows(
            adapter, schema, table, NAMES, [(1, "a", 10), (2, "b", 20), (3, "c", 30)]
        )

    def test_append_of_zero_rows_writes_nothing(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.append(schema, table, table_of(ARROW, [(1, "a", 10)]))
        adapter.append(schema, table, table_of(ARROW, []))
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])

    def test_append_is_all_rows_or_none(self, adapter, schema):
        """More rows than one insert statement carries; the last violates NOT NULL."""
        table = self.new_table(adapter, schema, COLUMNS)
        adapter.append(schema, table, table_of(ARROW, [(1, "a", 10)]))
        with pytest.raises(Exception):
            adapter.append(schema, table, table_of(ARROW, bulk_rows(100)))
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])

    def test_append_names_its_columns(self, adapter, schema):
        """The data's column order need not match the table's."""
        table = self.new_table(adapter, schema, COLUMNS)
        reordered = pa.table({
            "score": pa.array([10], pa.int64()),
            "name": pa.array(["a"], pa.string()),
            "id": pa.array([1], pa.int64()),
        })
        adapter.append(schema, table, reordered)
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])

    def test_append_quotes_awkward_identifiers(self, adapter, schema):
        table = self.new_table(adapter, schema, AWKWARD_COLUMNS)
        adapter.append(schema, table, table_of(AWKWARD_ARROW, [(1, "x", 5), (2, "y", None)]))
        self.expect_rows(adapter, schema, table, AWKWARD_NAMES, [(1, "x", 5), (2, "y", None)])


class UpsertConformance(ConformanceBase):
    """For an adapter that is an ``UpsertCapable``. Tables are made by ``ensure_table`` with the key."""

    def test_upsert_inserts_new_keys_into_a_table_created_in_the_same_run(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        adapter.upsert(schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", None)]), ["id"])
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10), (2, "b", None)])

    def test_upsert_overwrites_existing_keys_and_leaves_other_rows_untouched(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        adapter.upsert(
            schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", 20), (3, "c", 30)]), ["id"]
        )
        adapter.upsert(schema, table, table_of(ARROW, [(2, "B", None), (4, "d", 40)]), ["id"])
        self.expect_rows(
            adapter, schema, table, NAMES,
            [(1, "a", 10), (2, "B", None), (3, "c", 30), (4, "d", 40)],
        )

    def test_upsert_rerun_is_idempotent(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        rows = [(1, "a", 10), (2, "b", 20)]
        adapter.upsert(schema, table, table_of(ARROW, rows), ["id"])
        adapter.upsert(schema, table, table_of(ARROW, rows), ["id"])
        self.expect_rows(adapter, schema, table, NAMES, rows)

    def test_upsert_with_a_repeated_key_raises_and_writes_nothing(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        adapter.upsert(schema, table, table_of(ARROW, [(1, "a", 10)]), ["id"])
        with pytest.raises(DuplicateKeyError):
            adapter.upsert(
                schema, table, table_of(ARROW, [(1, "x", 1), (5, "y", 1), (5, "z", 2)]), ["id"]
            )
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])

    def test_upsert_when_every_column_is_in_the_key(self, adapter, schema):
        table = self.new_table(adapter, schema, KEY_ONLY_COLUMNS, primary_key=["a", "b"])
        adapter.upsert(schema, table, table_of(KEY_ONLY_ARROW, [(1, "x"), (1, "y")]), ["a", "b"])
        adapter.upsert(schema, table, table_of(KEY_ONLY_ARROW, [(1, "x"), (2, "x")]), ["a", "b"])
        self.expect_rows(adapter, schema, table, ("a", "b"), [(1, "x"), (1, "y"), (2, "x")])

    def test_upsert_is_all_rows_or_none(self, adapter, schema):
        """Updates of existing keys plus more rows than one statement; the last violates NOT NULL."""
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        adapter.upsert(schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", 20)]), ["id"])
        rows = [(1, "changed", 1), (2, "changed", 2)] + bulk_rows(100)
        with pytest.raises(Exception):
            adapter.upsert(schema, table, table_of(ARROW, rows), ["id"])
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10), (2, "b", 20)])

    def test_upsert_of_zero_rows_writes_nothing(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        adapter.upsert(schema, table, table_of(ARROW, [(1, "a", 10)]), ["id"])
        adapter.upsert(schema, table, table_of(ARROW, []), ["id"])
        self.expect_rows(adapter, schema, table, NAMES, [(1, "a", 10)])

    def test_upsert_names_its_columns(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS, primary_key=["id"])
        adapter.upsert(schema, table, table_of(ARROW, [(1, "a", 10)]), ["id"])
        reordered = pa.table({
            "score": pa.array([11, 20], pa.int64()),
            "name": pa.array(["A", "b"], pa.string()),
            "id": pa.array([1, 2], pa.int64()),
        })
        adapter.upsert(schema, table, reordered, ["id"])
        self.expect_rows(adapter, schema, table, NAMES, [(1, "A", 11), (2, "b", 20)])

    def test_upsert_quotes_awkward_identifiers(self, adapter, schema):
        key = ["order", "Rate"]
        table = self.new_table(adapter, schema, AWKWARD_COLUMNS, primary_key=key)
        adapter.upsert(schema, table, table_of(AWKWARD_ARROW, [(1, "x", 5), (1, "y", 6)]), key)
        adapter.upsert(schema, table, table_of(AWKWARD_ARROW, [(1, "x", 50), (2, "x", None)]), key)
        self.expect_rows(
            adapter, schema, table, AWKWARD_NAMES, [(1, "x", 50), (1, "y", 6), (2, "x", None)]
        )

    def test_upsert_with_a_date_and_text_key_and_a_decimal_value(self, adapter, schema):
        key = ["rate_date", "base"]
        day1, day2 = datetime.date(2026, 10, 8), datetime.date(2026, 10, 9)
        table = self.new_table(adapter, schema, FX_COLUMNS, primary_key=key)
        adapter.upsert(
            schema, table,
            table_of(FX_ARROW, [(day1, "EUR", Decimal("1.081200")), (day1, "GBP", Decimal("0.861000"))]),
            key,
        )
        adapter.upsert(
            schema, table,
            table_of(FX_ARROW, [(day1, "EUR", Decimal("1.090000")), (day2, "EUR", None)]),
            key,
        )
        self.expect_rows(
            adapter, schema, table, FX_NAMES,
            [
                (day1, "EUR", Decimal("1.090000")),
                (day1, "GBP", Decimal("0.861000")),
                (day2, "EUR", None),
            ],
        )


class ViewsConformanceBase(ConformanceBase):
    """Helpers for the classes whose cases build views on a table.

    Views are created through :meth:`create_view` and :meth:`create_union_view`;
    an engine whose view syntax differs from ANSI overrides them. Tables are made
    by ``ensure_table`` with an ``id`` column, and every view and schema a case
    makes is dropped with the ``schema`` fixture or in the case's own ``finally``.
    """

    def create_view(
        self, adapter: Any, view_schema: str, view: str, table_schema: str, table: str
    ) -> None:
        """Create ``view_schema.view`` as a read of ``table_schema.table``'s ``id`` column."""
        adapter.fetch(
            f"CREATE VIEW {quote(view_schema)}.{quote(view)} AS "
            f"SELECT {quote('id')} FROM {quote(table_schema)}.{quote(table)}"
        )

    def create_union_view(
        self, adapter: Any, view_schema: str, view: str, sources: Sequence[tuple[str, str]]
    ) -> None:
        """Create ``view_schema.view`` as the ``UNION ALL`` of the ``id`` column of each ``(schema, name)``."""
        union = " UNION ALL ".join(
            f"SELECT {quote('id')} FROM {quote(source_schema)}.{quote(source)}"
            for source_schema, source in sources
        )
        adapter.fetch(f"CREATE VIEW {quote(view_schema)}.{quote(view)} AS {union}")

    def expect_dependents(
        self,
        adapter: Any,
        schema: str,
        table: str,
        expected: Iterable[tuple[str, str, str, int]],
    ) -> None:
        """Fail unless a drop of ``schema.table`` lists exactly *expected*, in any order.

        Each entry is ``(schema, name, kind, depth)``; names compare in lower case.
        """
        result: Dependents = adapter.dependents(schema, table)
        if result.completeness not in COMPLETENESS:
            raise AssertionError(
                f"dependents({schema}.{table}) reports completeness {result.completeness!r}, "
                f"expected one of {sorted(COMPLETENESS)}"
            )
        for found in result.objects:
            if found.kind not in DEPENDENT_KINDS:
                raise AssertionError(
                    f"dependents({schema}.{table}) lists {found.schema}.{found.name} "
                    f"of kind {found.kind!r}, expected one of {sorted(DEPENDENT_KINDS)}"
                )
            if found.depth < 1:
                raise AssertionError(
                    f"dependents({schema}.{table}) lists {found.schema}.{found.name} "
                    f"at depth {found.depth}, expected 1 or more"
                )
        actual = sorted(
            (found.schema.lower(), found.name.lower(), found.kind, found.depth)
            for found in result.objects
        )
        wanted = sorted(
            (entry[0].lower(), entry[1].lower(), entry[2], entry[3]) for entry in expected
        )
        if actual != wanted:
            raise AssertionError(f"dependents({schema}.{table}) lists {actual}, expected {wanted}")


class DependentsConformance(ViewsConformanceBase):
    """For an adapter that is a ``DependentsIntrospection`` (view hooks: see :class:`ViewsConformanceBase`)."""

    def test_dependents_of_a_table_nothing_reads_is_empty(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        self.expect_dependents(adapter, schema, table, [])

    def test_dependents_of_a_missing_table_or_schema_is_empty(self, adapter, schema):
        self.new_table(adapter, schema, COLUMNS)  # the schema exists; only the table is missing
        suffix = uuid.uuid4().hex[:8]
        self.expect_dependents(adapter, schema, f"conf_missing_{suffix}", [])
        self.expect_dependents(adapter, f"conf_noschema_{suffix}", "seed", [])

    def test_dependents_lists_a_view_that_reads_the_table(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        view = f"conf_view_{uuid.uuid4().hex[:8]}"
        self.create_view(adapter, schema, view, schema, table)
        self.expect_dependents(adapter, schema, table, [(schema, view, "view", 1)])

    def test_dependents_lists_a_view_in_another_schema(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        other = f"conf_other_{uuid.uuid4().hex[:8]}"
        view = f"conf_view_{uuid.uuid4().hex[:8]}"
        adapter.ensure_schema(other)
        try:
            self.create_view(adapter, other, view, schema, table)
            self.expect_dependents(adapter, schema, table, [(other, view, "view", 1)])
        finally:
            adapter.drop_schema(other)

    def test_dependents_ignores_a_view_of_a_table_whose_name_extends_this_one(
        self, adapter, schema
    ):
        table = self.new_table(adapter, schema, COLUMNS)
        extended = f"{table}_ext"
        adapter.ensure_table(schema, extended, COLUMNS, config={})
        view = f"conf_view_{uuid.uuid4().hex[:8]}"
        self.create_view(adapter, schema, view, schema, extended)
        result = adapter.dependents(schema, table)
        listed = [(found.schema, found.name) for found in result.objects]
        if listed:
            raise AssertionError(
                f"dependents({schema}.{table}) lists {listed}, which read {schema}.{extended}: "
                f"a table whose name extends {table!r} is not {table!r}"
            )

    def test_dependents_lists_a_view_on_a_view_at_depth_two_and_not_an_unrelated_view(
        self, adapter, schema
    ):
        table = self.new_table(adapter, schema, COLUMNS)
        other = self.new_table(adapter, schema, COLUMNS)
        suffix = uuid.uuid4().hex[:8]
        first, second, unrelated = f"conf_v1_{suffix}", f"conf_v2_{suffix}", f"conf_un_{suffix}"
        self.create_view(adapter, schema, first, schema, table)
        self.create_view(adapter, schema, second, schema, first)
        self.create_view(adapter, schema, unrelated, schema, other)
        self.expect_dependents(
            adapter, schema, table, [(schema, first, "view", 1), (schema, second, "view", 2)]
        )

    def test_dependents_lists_each_view_of_a_diamond_once(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        suffix = uuid.uuid4().hex[:8]
        left, right, both = f"conf_l_{suffix}", f"conf_r_{suffix}", f"conf_b_{suffix}"
        self.create_view(adapter, schema, left, schema, table)
        self.create_view(adapter, schema, right, schema, table)
        self.create_union_view(adapter, schema, both, [(schema, left), (schema, right)])
        self.expect_dependents(
            adapter, schema, table,
            [(schema, left, "view", 1), (schema, right, "view", 1), (schema, both, "view", 2)],
        )


def _names_of(dependents: Iterable[Any]) -> list[tuple[str, str, int]]:
    """``(schema, name, depth)`` of each dependent, in lower case, in its order."""
    return [(found.schema.lower(), found.name.lower(), found.depth) for found in dependents]


class DependentsRemovalConformance(ViewsConformanceBase):
    """For an adapter that is a ``DependentsRemoval`` (view hooks: see :class:`ViewsConformanceBase`).

    Each case asks ``drop_dependents`` to drop views, checks what it reports,
    and checks through ``dependents`` which views are left.
    """

    def expect_drop(
        self,
        result: Any,
        dropped: Sequence[tuple[str, str, int]],
        skipped: Sequence[str] = (),
    ) -> None:
        """Fail unless *result* dropped exactly *dropped* in that order, failed nothing, and skipped *skipped*."""
        actual = _names_of(result.dropped)
        wanted = [(schema.lower(), name.lower(), depth) for schema, name, depth in dropped]
        failed = [(f.dependent.schema, f.dependent.name, str(f.error)) for f in result.failed]
        if actual != wanted or failed or list(result.skipped) != list(skipped):
            raise AssertionError(
                f"drop_dependents dropped {actual}, failed {failed}, skipped {list(result.skipped)}; "
                f"expected dropped {wanted}, failed [], skipped {list(skipped)}"
            )

    def test_drop_dependents_drops_the_requested_views_deepest_first(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        suffix = uuid.uuid4().hex[:8]
        first, second = f"conf_v1_{suffix}", f"conf_v2_{suffix}"
        self.create_view(adapter, schema, first, schema, table)
        self.create_view(adapter, schema, second, schema, first)
        result = adapter.drop_dependents(schema, table, [f"{schema}.{first}", f"{schema}.{second}"])
        self.expect_drop(result, [(schema, second, 2), (schema, first, 1)])
        self.expect_dependents(adapter, schema, table, [])

    def test_drop_dependents_skips_a_view_that_does_not_read_the_table_and_leaves_it(
        self, adapter, schema
    ):
        table = self.new_table(adapter, schema, COLUMNS)
        other = self.new_table(adapter, schema, COLUMNS)
        suffix = uuid.uuid4().hex[:8]
        on_table, unrelated = f"conf_v_{suffix}", f"conf_un_{suffix}"
        self.create_view(adapter, schema, on_table, schema, table)
        self.create_view(adapter, schema, unrelated, schema, other)
        result = adapter.drop_dependents(
            schema, table, [f"{schema}.{unrelated}", f"{schema}.{on_table}"]
        )
        self.expect_drop(result, [(schema, on_table, 1)], skipped=[f"{schema}.{unrelated}"])
        self.expect_dependents(adapter, schema, other, [(schema, unrelated, "view", 1)])

    def test_drop_dependents_leaves_a_view_nobody_asked_for(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        suffix = uuid.uuid4().hex[:8]
        asked, kept = f"conf_a_{suffix}", f"conf_k_{suffix}"
        self.create_view(adapter, schema, asked, schema, table)
        self.create_view(adapter, schema, kept, schema, table)
        result = adapter.drop_dependents(schema, table, [f"{schema}.{asked}"])
        self.expect_drop(result, [(schema, asked, 1)])
        self.expect_dependents(adapter, schema, table, [(schema, kept, "view", 1)])

    def test_drop_dependents_leaves_a_view_on_the_view_it_drops(self, adapter, schema):
        """A drop takes only the object asked for: the view on it stays, and reads it again once re-created."""
        table = self.new_table(adapter, schema, COLUMNS)
        suffix = uuid.uuid4().hex[:8]
        first, second = f"conf_v1_{suffix}", f"conf_v2_{suffix}"
        self.create_view(adapter, schema, first, schema, table)
        self.create_view(adapter, schema, second, schema, first)
        result = adapter.drop_dependents(schema, table, [f"{schema}.{first}"])
        self.expect_drop(result, [(schema, first, 1)])
        self.create_view(adapter, schema, first, schema, table)
        self.expect_dependents(
            adapter, schema, table, [(schema, first, "view", 1), (schema, second, "view", 2)]
        )

    def test_drop_dependents_matches_an_entry_in_another_letter_case(self, adapter, schema):
        table = self.new_table(adapter, schema, COLUMNS)
        view = f"conf_v_{uuid.uuid4().hex[:8]}"
        self.create_view(adapter, schema, view, schema, table)
        result = adapter.drop_dependents(schema, table, [f"{schema}.{view}".upper()])
        self.expect_drop(result, [(schema, view, 1)])
        self.expect_dependents(adapter, schema, table, [])
