"""Conformance tests for the engine contract.

:class:`StartupConformance` and :class:`CheckBindsConformance`, which every
adapter runs, :class:`QueryTimingConformance`, for an adapter that times its
queries, plus one test class per
capability (:class:`IntrospectionConformance`, :class:`AppendConformance`,
:class:`UpsertConformance`, :class:`DependentsConformance` and
:class:`DependentsRemovalConformance`). An adapter's integration suite subclasses
``StartupConformance``, ``CheckBindsConformance``, ``QueryTimingConformance`` when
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

``StartupConformance`` takes two others, described on the class.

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
import threading
import time
import uuid
from collections.abc import Iterable, Sequence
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
)
from continuo_engine_contract.queries import (
    OTHER,
    QUERY_KINDS,
    SentQuery,
    TimedQuery,
    listening_to_queries,
)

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
    it listens and forwards each connection to *upstream*. A port that Docker
    publishes cannot stand in for the refusal: Docker accepts the connection
    and then closes it, which a client reports as a dropped connection, not a
    refused one.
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
        self._timer.start()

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
                self._sockets.extend([client, upstream])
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


class CheckBindsConformance(ConformanceBase):
    """For every adapter: ``check_binds`` takes one read query and nothing else.

    A read query, a set operation such as ``EXCEPT`` included, binds against a
    table. A query that would write when it ran (a data-modifying CTE, ``SELECT
    ... INTO``) and two statements are refused with ``ValueError`` before any of
    the text reaches the engine (:func:`continuo_engine_contract.sql.ensure_single_read`).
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
        adapter.load(schema, table, table_of(ARROW, [(1, "a", 10), (2, "b", 20), (3, "c", None)]))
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
        queries = self.heard(lambda: adapter.load(schema, table, rows))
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
            adapter.load(schema, table, row)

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
        folded = {name: "".join(data_type.lower().split()) for name, data_type in types.items()}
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
        adapter.load(schema, table, table_of(ARROW, [(1, "a", None)]))
        if adapter.has_rows(schema, table) is not True:
            raise AssertionError("has_rows of a table that holds a row must be True")

    def test_has_rows_of_a_missing_table_raises_lookup_error(self, adapter, schema):
        self.new_table(adapter, schema, COLUMNS)  # the schema exists; only the table is missing
        with pytest.raises(LookupError):
            adapter.has_rows(schema, f"conf_missing_{uuid.uuid4().hex[:8]}")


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
