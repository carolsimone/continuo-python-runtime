"""Postgres implementation of the WarehouseAdapter port.

One class covers both roles Continuo asks of an engine:

* **Validation DDL** — ``ensure_schema``/``drop_schema`` manage the candidate
  schema; empty builds go through ``CREATE TABLE … AS (…) WITH NO DATA``, an
  empty build shaped like a production table through ``CTAS … WHERE 1=0``, and
  ``check_binds`` EXPLAINs a read without scanning data. Schema creation is serialized on a session advisory
  lock because parallel root validation nodes race on ``CREATE SCHEMA``.
* **Python node data-plane I/O** — ``fetch`` executes one declared read and
  returns an Arrow table; ``load`` builds a ``replace`` node's table again from
  its contract and puts it in the place of the old one (:mod:`.swap`);
  ``ensure_table`` creates the table of a node that keeps its rows (an upsert
  key as its ``PRIMARY KEY``), ``append`` adds rows and ``_upsert`` inserts or
  overwrites by key. All write through one insert helper; ``table_columns``
  reads a table's shape, and ``query_columns`` the columns a query gives.
* **What a change of a column needs** — ``_changes_in_place`` says which type a
  column gets with no row written again, and ``relation_kind`` tells a table from a view.
* **Drop impact** — ``dependents`` lists every object a drop of a table would
  cascade to, from ``pg_depend`` (:mod:`.dependents`).

The connection runs with ``autocommit = True``: every method owns its
transaction explicitly rather than relying on psycopg2's implicit
per-connection transaction. A single-statement method (``drop_schema``,
``build_empty_from_sql``, ``build_empty_from_prod``) needs nothing further —
under autocommit each statement commits as it runs. A method that must apply
several statements atomically (``build_empty_from_columns``, ``check_binds``,
``ensure_table``, ``load``, ``append``, ``_upsert``) wraps them in its own explicit
``BEGIN``/``COMMIT``, with a ``ROLLBACK`` on the error path so a mid-sequence
failure leaves no partial change and no aborted transaction behind for the
next call on the same connection.

Every query is reported through the contract's ``timed_query``, by the
``execute`` of the cursor every method takes from ``_cursor``, so a new
statement sent that way is timed without asking for it.
"""
import contextlib
import hashlib
import logging
import os
import re
import time
import uuid

from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import psycopg2  # type: ignore[import-untyped]
import pyarrow as pa  # type: ignore[import-untyped]

from continuo_engine_contract.config import ensure_known_keys  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AppendCapable,
    DependentsIntrospection,
    Dependents,
    LiveColumn,
    QueryColumn,
    RelationKind,
    TypeComparison,
    UnreadableQueryError,
    UpsertCapable,
    WarehouseAdapter,
)
from continuo_engine_contract.queries import (  # type: ignore[import-untyped]
    query_kind,
    timed_query,
)
from continuo_engine_contract.sizes import ColumnType, TypeKind  # type: ignore[import-untyped]
from continuo_engine_contract.sql import ensure_single_read  # type: ignore[import-untyped]
from continuo_engine_contract.types import validate_column_type  # type: ignore[import-untyped]
from continuo_engine_contract.views import (  # type: ignore[import-untyped]
    ViewDefinition,
    ensure_view_queries,
)
from psycopg2 import errors as pg_errors  # type: ignore[import-untyped]
from psycopg2 import sql as pg_sql  # type: ignore[import-untyped]
from psycopg2.extras import execute_values  # type: ignore[import-untyped]

from continuo_postgres_adapter.dependents import dependents_named
from continuo_postgres_adapter.swap import NewTable, swap_in

logger = logging.getLogger("continuo_postgres_adapter")

# The postgres physical-layout vocabulary, mirroring dbt-postgres's own `indexes`
# config so the graph reads a python node's layout the way it reads a dbt model's.
# This adapter is the sole owner and enforcer of the vocabulary — the contract
# loader validates `config` as shape only and stays engine-blind (see
# continuo_python_runtime/contract/loader.py).
_KNOWN_CONFIG_KEYS: tuple[str, ...] = ("indexes",)
_KNOWN_INDEX_KEYS: tuple[str, ...] = ("columns", "unique", "type", "name")
# Access methods that can back a plain CREATE INDEX. The chosen value is
# interpolated into DDL, so this allowlist is an injection guard as much as a
# spelling check — the same discipline types.validate_column_type applies to types.
_INDEX_TYPES: tuple[str, ...] = ("brin", "btree", "gin", "gist", "hash", "spgist")
# Structural restrictions postgres places on the allowlisted access methods.
# Both were confirmed against postgres:16: btree is the only one that can enforce
# uniqueness, and hash is the only one that refuses a multicolumn index (brin,
# gin, gist and spgist all accept several columns). Checking them here turns a
# raw psycopg2 error into a message naming the config key at fault.
_UNIQUE_INDEX_TYPE = "btree"
_SINGLE_COLUMN_INDEX_TYPES = frozenset({"hash"})
# Postgres's own default access method, spelled out so the emitted DDL always
# carries an explicit USING clause. `USING btree` and a bare CREATE INDEX build
# the identical index, so naming it changes nothing at the warehouse while
# keeping one code path for every access method.
_DEFAULT_INDEX_TYPE = "btree"
# NAMEDATALEN - 1. Postgres silently truncates longer identifiers, so any
# index name over this limit -- derived default or explicit -- must be
# truncated here too, or the emitted DDL's name would not match the name
# postgres actually stores.
_MAX_IDENTIFIER_BYTES = 63

# A Job pod's first connection can be refused for a few seconds after the pod
# starts, until the cluster's NetworkPolicy engine has admitted the pod: an
# engine that rejects (k3s's kube-router) refuses at once instead of dropping
# the packets. So a connection the server never answered, refused or
# unroutable, is tried again. A connect timeout is not: an engine that drops
# packets only delays the first connection, which TCP's own retransmissions
# carry through, so a timeout means the server stayed silent for the whole
# timeout and every retry would wait that long again.
_CONNECT_ATTEMPTS = 5
_CONNECT_RETRY_SECONDS = 2.0
# libpq writes one line per address it tried, the reason after "failed: "
# (libpq 14 and later) or after "could not connect to server: " (libpq 13 and
# earlier); pgcode is None for every connection failure, so the text is all
# there is.
_ADDRESS_FAILURE = re.compile(r"(?:failed|could not connect to server): ([^\n]*)")
_UNREACHABLE_REASONS = frozenset({"Connection refused", "No route to host", "Network is unreachable"})


def _refuses_the_query(exc: "psycopg2.Error") -> bool:
    """Whether *exc* says that this session cannot run the query, and not that the server could not answer.

    A function that the query calls raises the code its author chose, so no list of codes holds
    every refusal. The errors that say nothing of the query are the ones to name: one that the
    server did not send or that ended the session (its severity is not ``ERROR``), a timeout, a
    lock or no room for the query (``OperationalError``), and an internal error of the server
    (class ``XX``).
    """
    return (
        exc.diag.severity_nonlocalized == "ERROR"
        and not isinstance(exc, psycopg2.OperationalError)
        and not exc.pgcode.startswith("XX")
    )


def _is_unreachable(exc: "psycopg2.OperationalError") -> bool:
    """Whether *exc* says that every address of the host refused or could not be routed to.

    A host name can have several addresses, and libpq reports each one it
    tried. One that timed out means a retry would wait out its timeout again;
    a FATAL line came from a server that answered (a failed authentication, an
    unknown database). libpq 13 and earlier print a timeout as a bare
    "timeout expired" line, with no prefix.
    """
    message = str(exc)
    reasons = [reason.strip() for reason in _ADDRESS_FAILURE.findall(message)]
    return (
        bool(reasons)
        and all(reason in _UNREACHABLE_REASONS for reason in reasons)
        and "FATAL:" not in message
        and "timeout expired" not in message
    )


def _truncate_explicit_identifier(name: str) -> str:
    """Truncate an explicit, author-given identifier to at most 63 bytes.

    Truncates on encoded UTF-8 bytes, not characters: postgres's limit is
    bytes, and a multibyte identifier would slip past a character-wise
    slice. This is a *plain* byte-for-byte cut -- no digest suffix -- so it
    matches postgres's own NAMEDATALEN truncation exactly: the normalized
    name this function returns is always what postgres will actually store,
    never something it silently truncates further behind our back.

    Unlike :func:`_index_name`'s derived defaults, an explicit ``name:`` is
    something the author chose, so this deliberately does NOT inject a
    disambiguating digest the way ``_index_name`` does. Two different
    explicit names that happen to truncate to the same 63-byte prefix
    collide here on purpose: the caller's duplicate-name check (over these
    already-truncated names) surfaces that as a rejection instead of the two
    entries silently colliding at the warehouse, where ``CREATE INDEX IF NOT
    EXISTS`` would skip every index but the first that resolves to the same
    stored identifier.
    """
    encoded = name.encode("utf-8")
    if len(encoded) <= _MAX_IDENTIFIER_BYTES:
        return name
    return encoded[:_MAX_IDENTIFIER_BYTES].decode("utf-8", "ignore")


def _index_name(table: str, columns: list[str]) -> str:
    """Return the default index name for *columns* on *table*, within 63 bytes.

    Truncates on encoded UTF-8 bytes, not characters: postgres's limit is
    bytes, and a multibyte identifier would slip past a character-wise slice.

    A name that overflows the limit keeps a uniqueness-preserving suffix --
    ``"_"`` plus the leading 8 hex characters of
    ``sha256(<full untruncated name>)`` -- rather than a bare truncation: a
    long enough table name leaves ``ix_<table>_`` alone at or past 63 bytes,
    so every index on it would otherwise truncate to the *same* default name,
    and ``CREATE INDEX IF NOT EXISTS`` would then silently skip every index
    after the first. The digest is taken over the full name, so two
    different column lists that truncate to the same prefix still get
    different suffixes. Unlike :func:`_truncate_explicit_identifier`, nobody
    chose this literal string, so injecting a digest to keep it collision-free
    is a service rather than a surprise.

    The name deliberately covers only the table and the column list, NOT the
    access method or uniqueness. It names indexes on PRODUCTION tables under
    ``CREATE INDEX IF NOT EXISTS``, so folding more of the definition into it
    would rename every index that already exists and build a second copy
    alongside each one. Two entries over the same columns therefore resolve to
    one name and are rejected as duplicates by :func:`_validated_indexes`; an
    author who genuinely wants two access methods over one column set gives
    one of them an explicit ``name:``.
    """
    name = f"ix_{table}_{'_'.join(columns)}"
    encoded = name.encode("utf-8")
    if len(encoded) <= _MAX_IDENTIFIER_BYTES:
        return name
    digest = hashlib.sha256(encoded).hexdigest()[:8]
    truncated = encoded[: _MAX_IDENTIFIER_BYTES - 9].decode("utf-8", "ignore")
    return f"{truncated}_{digest}"


def _validated_indexes(
    config: dict[str, Any] | None, table: str, column_names: list[str]
) -> list[dict[str, Any]]:
    """Validate *config* against the postgres 'indexes' vocabulary; return normalized entries.

    Every key — top level and per index entry — is checked before the caller
    emits a single statement, so a malformed config never leaves a half-built
    table behind (fail closed). A ``None`` *config* returns ``[]``. Each
    returned entry carries ``columns`` (list[str]), ``unique`` (bool), ``type``
    (str, the access method, defaulting to ``btree``), and ``name`` (str,
    defaulted via :func:`_index_name` when not given explicitly).

    Index columns are checked against the node's own declared output columns:
    an index on a column the node does not produce is an authoring error, and
    pre-checking also keeps every identifier that reaches DDL to a name the
    spec itself declared.

    The structural access-method restrictions (``_UNIQUE_INDEX_TYPE``,
    ``_SINGLE_COLUMN_INDEX_TYPES``) are checked for the error message rather
    than for safety — postgres rejects those combinations itself — so the
    author reads "index 'unique' requires type 'btree'" instead of a raw
    psycopg2 traceback.

    Raises:
        ValueError: Naming the offending key, for any of: an unrecognized
            top-level key; ``indexes`` not a list, or a non-mapping element;
            an unrecognized index key; ``columns`` missing, not a list, empty,
            or containing a non-string or an empty string; an index column not
            present in *column_names*; ``unique`` present and not a bool;
            ``type`` outside :data:`_INDEX_TYPES`, or structurally incompatible
            with ``unique``/several columns; ``name`` present and not a
            non-empty string; or two entries resolving to the same index name
            -- letting that through would silently drop every colliding index
            but the first under ``CREATE INDEX IF NOT EXISTS``. An explicit
            ``name`` over 63 bytes is truncated the same way postgres itself
            would truncate it (:func:`_truncate_explicit_identifier`) *before*
            this comparison runs, so two over-long explicit names that share
            only their first 63 bytes are caught here too, not just exact
            duplicates.
    """
    if config is None:
        return []
    ensure_known_keys(config, _KNOWN_CONFIG_KEYS, "postgres")

    # .get, not a bare subscript: this function's whole job is failing closed
    # with a named message, and `indexes` is only guaranteed present while
    # _KNOWN_CONFIG_KEYS has exactly one member. A second postgres key would
    # otherwise turn `{"newkey": ...}` into a bare KeyError right here.
    raw_indexes = config.get("indexes", [])
    if not isinstance(raw_indexes, list):
        raise ValueError(f"config 'indexes' must be a list, got {type(raw_indexes).__name__}")

    declared = set(column_names)
    normalized: list[dict[str, Any]] = []
    for entry in raw_indexes:
        ensure_known_keys(
            entry, _KNOWN_INDEX_KEYS, "postgres", where="config 'indexes' entry"
        )

        columns = entry.get("columns")
        if (
            not isinstance(columns, list)
            or not columns
            or not all(isinstance(c, str) and c for c in columns)
        ):
            raise ValueError(
                f"index 'columns' must be a non-empty list of column names, got {columns!r}"
            )
        missing = [c for c in columns if c not in declared]
        if missing:
            raise ValueError(
                f"index on undeclared column(s) {missing!r}; "
                f"declared columns: {sorted(declared)!r}"
            )

        unique = entry.get("unique", False)
        if not isinstance(unique, bool):
            raise ValueError(f"index 'unique' must be a boolean, got {unique!r}")

        index_type = entry.get("type", _DEFAULT_INDEX_TYPE)
        if index_type not in _INDEX_TYPES:
            raise ValueError(
                f"unsupported index 'type' {index_type!r}; supported: {', '.join(_INDEX_TYPES)}"
            )
        if unique and index_type != _UNIQUE_INDEX_TYPE:
            raise ValueError(
                f"index 'unique' requires type {_UNIQUE_INDEX_TYPE!r}; postgres cannot "
                f"enforce uniqueness with access method {index_type!r}"
            )
        if index_type in _SINGLE_COLUMN_INDEX_TYPES and len(columns) > 1:
            raise ValueError(
                f"index 'type' {index_type!r} indexes a single column; "
                f"got {len(columns)}: {', '.join(repr(c) for c in columns)}"
            )

        name = entry.get("name")
        if name is not None and (not isinstance(name, str) or not name):
            raise ValueError(f"index 'name' must be a non-empty string, got {name!r}")

        normalized.append({
            "columns": list(columns),
            "unique": unique,
            "type": index_type,
            "name": (
                _truncate_explicit_identifier(name)
                if name is not None
                else _index_name(table, columns)
            ),
        })

    # Reject before returning -- this is the fail-closed gate that runs
    # before any DDL is emitted, so a collision (explicit `name` vs. another
    # explicit `name`, or vs. a derived default) must surface here rather
    # than let CREATE INDEX IF NOT EXISTS silently skip every index but the
    # first that resolves to the same name.
    seen_names: set[str] = set()
    for index in normalized:
        index_name = index["name"]
        if index_name in seen_names:
            raise ValueError(f"duplicate index name: {index_name!r}")
        seen_names.add(index_name)

    return normalized


def _index_ddl(
    schema: str, table: str, index: dict[str, Any], *, if_not_exists: bool
) -> "pg_sql.Composed":
    """Build one ``CREATE [UNIQUE] INDEX`` statement for a validated *index*.

    Every identifier — index name, schema, table, access method and each
    column — goes through ``pg_sql.Identifier``; never raw interpolation. The
    ``UNIQUE`` keyword and the ``IF NOT EXISTS`` clause are constants from this
    module, and the access method comes from this module's own allowlist, not
    from author input.

    *if_not_exists* is True on the ``ensure_table`` path, which creates a table
    that may already exist and already carry its indexes, and False on the
    ``build_empty_from_columns`` and ``load`` paths, which index a table they
    have just created, so no index of that name can exist.
    """
    return pg_sql.SQL("CREATE {}INDEX {}{} ON {}.{} USING {} ({})").format(
        pg_sql.SQL("UNIQUE ") if index["unique"] else pg_sql.SQL(""),
        pg_sql.SQL("IF NOT EXISTS " if if_not_exists else ""),
        pg_sql.Identifier(index["name"]),
        pg_sql.Identifier(schema),
        pg_sql.Identifier(table),
        pg_sql.Identifier(index["type"]),
        pg_sql.SQL(", ").join(pg_sql.Identifier(c) for c in index["columns"]),
    )


def _column_ddl(columns: list[dict[str, Any]]) -> "pg_sql.Composed":
    """Compile declared typed *columns* into a CREATE TABLE column list.

    The single typed-DDL compiler behind every build path — the validation
    rebuild (:meth:`PostgresAdapter.build_empty_from_columns`), a load
    (:meth:`PostgresAdapter.load`) and :meth:`PostgresAdapter.ensure_table` — so
    they cannot drift into emitting different shapes for the same declared columns. Callers must have
    run :func:`~continuo_engine_contract.types.validate_column_type` over every
    ``type`` first: the type text is interpolated as SQL, only the name is
    identifier-quoted. ``nullable`` absent means True, i.e. no constraint.
    """
    col_defs = []
    for col in columns:
        parts = [pg_sql.Identifier(col["name"]), pg_sql.SQL(col["type"])]
        if not col.get("nullable", True):
            parts.append(pg_sql.SQL("NOT NULL"))
        col_defs.append(pg_sql.SQL(" ").join(parts))
    return pg_sql.SQL(", ").join(col_defs)


def _primary_key_ddl(primary_key: Sequence[str]) -> "pg_sql.Composed":
    """``PRIMARY KEY (...)`` for an upsert node's table: enforced and indexed by postgres."""
    return pg_sql.SQL("PRIMARY KEY ({})").format(
        pg_sql.SQL(", ").join(pg_sql.Identifier(name) for name in primary_key)
    )


# Rows per INSERT statement on every write path (execute_values' page_size).
_INSERT_PAGE_SIZE = 1000


def _insert_rows(
    cur: Any,
    schema: str,
    table: str,
    data: "pa.Table",
    suffix: "pg_sql.Composable | None" = None,
) -> None:
    """Insert every row of *data* into ``schema.table`` inside the caller's transaction.

    Batched INSERTs (``execute_values``, ``_INSERT_PAGE_SIZE`` rows per
    statement) that name *data*'s columns, so the table's own column order
    does not matter. *suffix* (an ``ON CONFLICT`` clause) follows the VALUES
    list. ``execute_values`` reparses every percent token after the composable
    identifiers have rendered, so literal percents in identifiers are escaped
    and only its one values-list token is left unescaped. The single insert
    path behind ``load``, ``append`` and ``_upsert``.
    """
    columns = data.schema.names
    values = [tuple(row[c] for c in columns) for row in data.to_pylist()]
    prefix = pg_sql.SQL("INSERT INTO {}.{} ({})").format(
        pg_sql.Identifier(schema),
        pg_sql.Identifier(table),
        pg_sql.SQL(", ").join(pg_sql.Identifier(c) for c in columns),
    )
    statement = prefix.as_string(cur.connection).replace("%", "%%") + " VALUES %s"
    if suffix is not None:
        statement += " " + suffix.as_string(cur.connection).replace("%", "%%")
    execute_values(cur, statement, values, page_size=_INSERT_PAGE_SIZE)


def _on_conflict(columns: Sequence[str], primary_key: Sequence[str]) -> "pg_sql.Composed":
    """The upsert's ``ON CONFLICT`` clause.

    Overwrites every non-key column from ``EXCLUDED``; with every column in
    the key there is nothing to overwrite, so ``DO NOTHING``.
    """
    key = set(primary_key)
    target = pg_sql.SQL(", ").join(pg_sql.Identifier(name) for name in primary_key)
    updates = [name for name in columns if name not in key]
    if not updates:
        return pg_sql.SQL("ON CONFLICT ({}) DO NOTHING").format(target)
    assignments = pg_sql.SQL(", ").join(
        pg_sql.SQL("{} = EXCLUDED.{}").format(pg_sql.Identifier(name), pg_sql.Identifier(name))
        for name in updates
    )
    return pg_sql.SQL("ON CONFLICT ({}) DO UPDATE SET {}").format(target, assignments)


def _arrow_table_from_rows(colnames: list[str], rows: list[tuple[Any, ...]]) -> "pa.Table":
    """Build a column-wise Arrow table from cursor description names and fetched rows.

    Type inference is left to pyarrow over the Python values psycopg2 yields
    (Decimal -> decimal128, date -> date32, datetime -> timestamp, bool, int,
    float, str). An empty result produces a 0-row table whose columns are typed
    ``null`` (``pa.nulls(0)`` per column) rather than inferred — the script and
    ``conform()`` define the output shape, so this is acceptable.

    Raises
    ------
    ValueError
        If *colnames* contains duplicates (e.g. ``SELECT 1 AS id, 2 AS id``):
        building a dict column-wise would otherwise silently drop all but the
        last occurrence, corrupting the result instead of surfacing an error.
    """
    seen: set[str] = set()
    duplicates: set[str] = set()
    for name in colnames:
        if name in seen:
            duplicates.add(name)
        seen.add(name)
    if duplicates:
        raise ValueError(
            f"duplicate column name(s) in SELECT result: {sorted(duplicates)!r}"
        )
    if not rows:
        return pa.table({name: pa.nulls(0) for name in colnames})
    by_column = list(zip(*rows))
    return pa.table({name: pa.array(values) for name, values in zip(colnames, by_column)})


_BPCHAR_OID, _VARCHAR_OID, _NUMERIC_OID = 1042, 1043, 1700
# What the driver gives as the precision of a numeric with no size.
_NO_PRECISION = 0xFFFF


def _typmod(column: Any) -> int:
    """The size of a query's *column* as postgres keeps it (``atttypmod``); -1 for none.

    The driver takes it apart: a text's length is in ``internal_size``, a number's digits and
    decimals in ``precision`` and ``scale``. Only these two are read, since no other type is
    compared by its size.
    """
    if column.type_code in (_BPCHAR_OID, _VARCHAR_OID) and column.internal_size >= 0:
        return int(column.internal_size) + 4
    if column.type_code == _NUMERIC_OID and column.precision != _NO_PRECISION:
        return (int(column.precision) << 16 | int(column.scale)) + 4
    return -1


# Statements about the transaction, never about a table.
_TRANSACTION_KINDS = frozenset({"BEGIN", "COMMIT", "ROLLBACK"})


def _own_kind(query: Any) -> str:
    """The kind of one of the adapter's own statements.

    A composed statement starts with literal SQL, and a page of
    ``execute_values`` is bytes that hold every row, so neither is rendered or
    decoded whole.
    """
    while isinstance(query, pg_sql.Composed):
        query = query.seq[0]
    if isinstance(query, pg_sql.SQL):
        query = query.string
    if isinstance(query, bytes):
        query = query[:32].decode("ascii", "replace")
    return str(query_kind(query))


class _TimedCursor:
    """A cursor of the connection, with each query it sends reported (``continuo_engine_contract.queries``).

    It wraps the cursor instead of giving the connection a cursor class,
    because the connection may have one already: OpenTelemetry's psycopg2
    instrumentation installs its own when a team turns it on.

    ``execute`` returns once the client holds every row of the answer, so it
    spans the query from sent to last row back. ``execute_values`` sends each
    of its pages through here too: a page is one query. ``rowcount`` is the
    number of rows the query returned or wrote, -1 for a statement that does
    neither.
    """

    def __init__(self, cursor: Any, table: str | None, declared_read: bool) -> None:
        self._cursor = cursor
        # The ``schema.table`` the statements are about.
        self.table = table
        # Whether they are a declared read, whose text can begin with a
        # comment, a WITH or a parenthesis, and is always one SELECT.
        self._declared_read = declared_read

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def execute(self, query: Any, *params: Any) -> None:
        # *params* is psycopg2's one optional argument, forwarded only when given.
        kind = "SELECT" if self._declared_read else _own_kind(query)
        table = None if kind in _TRANSACTION_KINDS else self.table
        with timed_query(kind, system="postgresql", table=table) as answer:
            self._cursor.execute(query, *params)
            rows = self._cursor.rowcount
            if rows >= 0:
                answer.rows = rows

    def ask(self, query: Any, *params: Any) -> list[tuple[Any, ...]]:
        """The rows of a question to the engine itself (its catalog, a lock), reported under no table."""
        table, self.table = self.table, None
        try:
            self.execute(query, *params)
            return list(self._cursor.fetchall())
        finally:
            self.table = table


class PostgresAdapter(WarehouseAdapter, AppendCapable, UpsertCapable, TypeComparison, DependentsIntrospection):
    """WarehouseAdapter speaking postgres over a psycopg2 connection."""

    drop_semantics = "cascade"
    cast_cuts_text = True

    def __init__(self, conn: "psycopg2.extensions.connection") -> None:
        self._conn = conn
        self._conn.autocommit = True

    @contextlib.contextmanager
    def _cursor(self, table: str | None = None, *, declared_read: bool = False) -> Iterator[Any]:
        """A cursor whose queries are reported as being about *table* (``schema.table``)."""
        with self._conn.cursor() as cur:
            yield _TimedCursor(cur, table, declared_read)

    @contextlib.contextmanager
    def _read_only(self) -> Iterator[Any]:
        """A cursor in a read-only transaction, which always ends in a rollback.

        A failed statement leaves the session in an aborted transaction, and without the rollback
        every later read in the same Job would fail on it. A rollback that fails only logs: the
        statement's own error, if any, is the one worth raising.
        """
        with self._cursor() as cur:
            cur.execute("BEGIN READ ONLY")
            try:
                yield cur
            finally:
                try:
                    cur.execute("ROLLBACK")
                except psycopg2.Error as exc:
                    logger.error("rollback of a read-only transaction failed: %s", exc)

    @classmethod
    def required_env(cls) -> list[str]:
        """Vars that must be non-empty before connecting."""
        return ["POSTGRES_HOST", "POSTGRES_DB", "POSTGRES_USER"]

    @classmethod
    def from_env(cls, *, sleep: Callable[[float], None] = time.sleep) -> "PostgresAdapter":
        """Connect from POSTGRES_* env (port defaults 5432, password empty).

        A connection no server answered (refused, no route, network
        unreachable) is tried again, up to ``_CONNECT_ATTEMPTS`` times in all,
        ``_CONNECT_RETRY_SECONDS`` apart, each retry logged; the last failure
        is raised. Every other failure is raised at once.
        """
        params = {
            "host": os.environ["POSTGRES_HOST"],
            "port": os.environ.get("POSTGRES_PORT", "5432"),
            "dbname": os.environ["POSTGRES_DB"],
            "user": os.environ["POSTGRES_USER"],
            "password": os.environ.get("POSTGRES_PASSWORD", ""),
        }
        for attempt in range(1, _CONNECT_ATTEMPTS + 1):
            try:
                conn = psycopg2.connect(**params)
            except psycopg2.OperationalError as exc:
                if attempt == _CONNECT_ATTEMPTS or not _is_unreachable(exc):
                    raise
                logger.warning(
                    "postgres not reachable yet (attempt %d of %d), retrying in %.0f s: %s",
                    attempt, _CONNECT_ATTEMPTS, _CONNECT_RETRY_SECONDS, str(exc).strip(),
                )
                sleep(_CONNECT_RETRY_SECONDS)
                continue
            return cls(conn)
        raise AssertionError("unreachable")  # pragma: no cover

    # --- Schema lifecycle ---------------------------------------------------

    def ensure_schema(self, schema: str) -> None:
        """Create *schema* when it is missing; safe under concurrent callers.

        A schema that is already there is left alone, with no CREATE SCHEMA:
        Postgres checks the right to create schemas in the database before it
        looks for the schema, so ``CREATE SCHEMA IF NOT EXISTS`` fails for a
        login that may only create tables in the schema (a project's verify
        login in a fix's release check) even when the schema exists. A login
        with no CREATE on the database still fails on a missing schema.

        Race-safe: root validation nodes dispatch in parallel and can collide
        on CREATE SCHEMA. Serialize on a session advisory lock keyed by schema
        name; tolerate DuplicateSchema/UniqueViolation as a second line of
        defense. The session advisory lock is held independently of any
        transaction, and under ``autocommit = True`` each statement here runs
        (and commits, or aborts on failure) as its own single-statement
        transaction, so no statement ever finds the connection sitting in a
        transaction left open by a previous call.

        The explicit ``self._conn.commit()``/``self._conn.rollback()`` calls
        below are therefore no-ops against the server — there is never an
        open multi-statement transaction for them to act on under autocommit
        — but they are kept as a defensive no-op rather than removed: they
        cost nothing, and they keep this method's shape identical whether or
        not a future caller ever constructs this adapter over a
        non-autocommit connection.
        """
        with self._cursor("pg_catalog.pg_namespace") as cur:
            cur.execute("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s", (schema,))
            present = cur.fetchone() is not None
            self._conn.commit()
            if present:
                logger.info("schema %s exists", schema)
                return
            cur.table = None  # the lock and the CREATE SCHEMA are about no table
            cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (schema,))
            self._conn.commit()
            try:
                stmt = pg_sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                    pg_sql.Identifier(schema)
                )
                logger.info("ensuring schema %s exists", schema)
                try:
                    cur.execute(stmt)
                    self._conn.commit()
                except (pg_errors.DuplicateSchema, pg_errors.UniqueViolation):
                    self._conn.rollback()
                    logger.info(
                        "schema %s already exists (concurrent create); continuing", schema
                    )
                except Exception:
                    self._conn.rollback()
                    raise
            finally:
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (schema,))
                self._conn.commit()

    def drop_schema(self, schema: str) -> None:
        """Idempotently drop *schema* and everything in it; no-op if absent."""
        with self._cursor() as cur:
            stmt = pg_sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                pg_sql.Identifier(schema)
            )
            logger.info("dropping candidate schema %s", schema)
            cur.execute(stmt)

    # --- Validation builds --------------------------------------------------

    def build_empty_from_sql(self, schema: str, table: str, compiled_sql: str) -> None:
        """Create ``schema.table`` empty, shaped by the compiled SELECT."""
        # Strip any trailing terminator so the SELECT nests cleanly inside AS ( ... ).
        inner = compiled_sql.strip().rstrip(";").strip()
        with self._cursor(f"{schema}.{table}") as cur:
            cur.execute(
                pg_sql.SQL("DROP TABLE IF EXISTS {}.{}").format(
                    pg_sql.Identifier(schema), pg_sql.Identifier(table)
                )
            )
            cur.execute(
                # The bracket closes on its own line: a comment that ends the SQL would hide it.
                pg_sql.SQL("CREATE TABLE {}.{} AS (\n{}\n) WITH NO DATA").format(
                    pg_sql.Identifier(schema),
                    pg_sql.Identifier(table),
                    pg_sql.SQL(inner),
                )
            )

    def build_empty_from_prod(self, candidate_schema: str, prod_schema: str, table: str) -> None:
        """Create ``candidate_schema.table`` empty, shaped like ``prod_schema.table``."""
        with self._cursor(f"{candidate_schema}.{table}") as cur:
            cur.execute(
                pg_sql.SQL("DROP TABLE IF EXISTS {}.{}").format(
                    pg_sql.Identifier(candidate_schema), pg_sql.Identifier(table)
                )
            )
            cur.execute(
                pg_sql.SQL(
                    "CREATE TABLE {}.{} AS SELECT * FROM {}.{} WHERE 1=0"
                ).format(
                    pg_sql.Identifier(candidate_schema),
                    pg_sql.Identifier(table),
                    pg_sql.Identifier(prod_schema),
                    pg_sql.Identifier(table),
                )
            )

    def build_empty_from_columns(
        self, schema: str, table: str, columns: list[dict], config: dict
    ) -> None:
        """Create ``schema.table`` empty from declared typed columns (drop-then-create).

        *config* carries this engine's physical-layout vocabulary: ``indexes``,
        a list of ``{"columns": [...], "unique": bool, "type": str, "name":
        str}`` mirroring dbt-postgres's own config. Every key — top level and
        per entry — is validated before the first statement runs, and the
        rebuild itself runs in one transaction, so a bad block fails the
        release check without leaving a half-built table behind. An empty
        *config* emits exactly the statements contract 0.4.0 emitted, plus the
        transaction around them.
        """
        for col in columns:
            validate_column_type(col["type"])
        col_ddl = _column_ddl(columns)
        indexes = _validated_indexes(config, table, [col["name"] for col in columns])
        with self._cursor(f"{schema}.{table}") as cur:
            # Postgres DDL is transactional, so the drop, the create and every
            # index either all land or none do. Without this, an index postgres
            # refuses — a missing operator class for the column's type, say,
            # which no allowlist here can predict — would leave the table
            # rebuilt and partially indexed. BEGIN it explicitly for the same
            # reason check_binds does.
            cur.execute("BEGIN")
            try:
                cur.execute(
                    pg_sql.SQL("DROP TABLE IF EXISTS {}.{}").format(
                        pg_sql.Identifier(schema), pg_sql.Identifier(table)
                    )
                )
                cur.execute(
                    pg_sql.SQL("CREATE TABLE {}.{} ({})").format(
                        pg_sql.Identifier(schema),
                        pg_sql.Identifier(table),
                        col_ddl,
                    )
                )
                for index in indexes:
                    logger.info(
                        "creating %sindex on %s.%s (%s) using %s",
                        "unique " if index["unique"] else "",
                        schema, table, ", ".join(index["columns"]), index["type"],
                    )
                    cur.execute(_index_ddl(schema, table, index, if_not_exists=False))
            except Exception:
                # The failure itself is what the caller must see, so a rollback
                # that also fails only logs. Skipping it would strand the
                # session in an aborted transaction and fail every later
                # statement in the same Job on a poisoned connection.
                try:
                    cur.execute("ROLLBACK")
                except psycopg2.Error as rollback_exc:
                    logger.error("build rollback failed: %s", rollback_exc)
                raise
            cur.execute("COMMIT")

    def check_binds(self, sql: str) -> None:
        """Verify *sql* binds against current schema state; EXPLAIN scans no data.

        *sql* must be a single read query, and that is decided by parsing it —
        see :func:`continuo_engine_contract.sql.ensure_single_read` — before
        any of it reaches the server. Three defences, in order: the parse gate,
        an explicit read-only transaction, and the subquery wrap.
        """
        # Layer 1. psycopg2 sends a parameterless statement over the
        # simple-query protocol, which executes EVERY ``;``-separated statement
        # in the batch. The wrap below is not enough on its own: a read that
        # closes the wrap's paren and reopens it after an injected statement
        # (``select 1) AS x; DELETE FROM t; SELECT * FROM (SELECT 1``) leaves
        # the wrapped text balanced, and the DELETE runs for real. So decide the
        # shape by parsing first.
        ensure_single_read(sql, dialect="postgres")
        inner = sql.strip().rstrip(";").strip()
        logger.info("bind-checking read via EXPLAIN")
        # Layer 2. Backstop: even if the gate is ever bypassed, the engine
        # itself refuses to mutate.
        with self._read_only() as cur:
            # Layer 3. A ``;`` inside the parentheses is a syntax error, so a
            # naively stacked statement cannot survive even the server's own
            # parse, and a non-query statement is not a legal subquery — do
            # not "simplify" this back to `EXPLAIN {inner}`.
            cur.execute(
                pg_sql.SQL("EXPLAIN SELECT * FROM (\n{}\n) AS __check_binds__").format(
                    pg_sql.SQL(inner)
                )
            )

    # --- Python-node data plane ---------------------------------------------

    def fetch(self, sql: str) -> "pa.Table":
        """Execute one declared read and return the result as an Arrow table."""
        with self._cursor(declared_read=True) as cur:
            try:
                cur.execute(sql)
                colnames = [d.name for d in cur.description] if cur.description else []
                rows = list(cur.fetchall()) if cur.description else []
                table = _arrow_table_from_rows(colnames, rows)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return table

    def table_columns(self, schema: str, table: str) -> list[LiveColumn]:
        """Names, nullability and types of ``schema.table``, as this role sees them.

        *table* is a table, a view, a materialized view or a foreign table. The
        columns come from ``pg_attribute`` and are those this role owns or holds
        a right on, the rule of ``information_schema.columns``, which lists no
        materialized view. Each type has its length, precision and scale
        (``character varying(3)``, ``numeric(10,2)``). Names are matched
        exactly: this adapter creates every schema, table and column with
        quoted identifiers, so the catalog holds them as written.

        Raises:
            LookupError: If the table does not exist (or this role cannot see it).
        """
        with self._cursor("pg_attribute") as cur:
            cur.execute(
                "SELECT a.attname, NOT (a.attnotnull OR (t.typtype = 'd' AND t.typnotnull)), "
                "format_type(a.atttypid, a.atttypmod) "
                "FROM pg_catalog.pg_attribute a "
                "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_catalog.pg_type t ON t.oid = a.atttypid "
                "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
                "AND a.attnum > 0 AND NOT a.attisdropped "
                "AND (pg_has_role(c.relowner, 'USAGE') "
                "OR has_column_privilege(c.oid, a.attnum, 'SELECT, INSERT, UPDATE, REFERENCES')) "
                "ORDER BY a.attnum",
                (schema, table),
            )
            rows = cur.fetchall()
        if not rows:
            raise LookupError(f"table {schema}.{table} does not exist")
        return [LiveColumn(name=name, nullable=nullable, data_type=data_type) for name, nullable, data_type in rows]

    def query_columns(self, sql: str) -> list[QueryColumn]:
        """The columns *sql* gives, with the types :meth:`table_columns` gives a table built from it.

        Guarded as :meth:`check_binds` is. The driver tells each column's type and size, and
        postgres writes the two as one name. Only a text and a number are named with their size:
        ``timestamp(3)`` is given as ``timestamp without time zone``.
        """
        ensure_single_read(sql, dialect="postgres")
        with self._read_only() as cur:
            try:
                cur.execute(
                    pg_sql.SQL("SELECT * FROM (\n{}\n) AS __query_columns__ LIMIT 0").format(pg_sql.SQL(sql))
                )
            except psycopg2.Error as exc:
                if _refuses_the_query(exc):
                    raise UnreadableQueryError(str(exc)) from exc
                raise
            columns = cur.description
            types = cur.ask(
                "SELECT format_type(oid, typmod) FROM unnest(%s::oid[], %s::int[]) WITH ORDINALITY "
                "AS described(oid, typmod, position) ORDER BY position",
                ([column.type_code for column in columns], [_typmod(column) for column in columns]),
            )
        return [QueryColumn(column.name, name) for column, (name,) in zip(columns, types, strict=True)]

    def changes_in_place(self, schema: str, table: str, changes: Mapping[str, tuple[str, str]]) -> set[str]:
        """As the port says, without each text that has a collation of its own, and each column the table is partitioned by.

        The statement gives a text the collation of its new type. So a column with another one
        compares and sorts in another way after it: a query can miss a row, and a unique index can
        take one twice. And postgres refuses to change a column of the partition key.
        """
        in_place = super().changes_in_place(schema, table, changes)
        if not in_place:
            return in_place
        with self._cursor("pg_attribute") as cur:
            cur.execute(
                "SELECT a.attname FROM pg_catalog.pg_attribute a "
                "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_catalog.pg_type t ON t.oid = a.atttypid "
                "LEFT JOIN pg_catalog.pg_partitioned_table p ON p.partrelid = c.oid "
                "WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 "
                "AND (a.attcollation <> t.typcollation OR a.attnum = ANY (p.partattrs))",
                (schema, table),
            )
            return in_place - {name for (name,) in cur.fetchall()}

    def _changes_in_place(self, old: ColumnType, new: ColumnType) -> bool:
        """A longer text, and a larger number with the same decimals: only the catalog changes.

        For every other change postgres writes all rows again and locks the table meanwhile. A
        number is stored with its decimals, and an integer, a float and a ``char`` in the bytes
        of their own type.
        """
        if old.kind is TypeKind.TEXT:
            return old.name in ("varchar", "text")
        return old.kind is TypeKind.NUMBER and (new.size is None or new.decimals == old.decimals)

    def relation_kind(self, schema: str, table: str) -> RelationKind:
        """What ``schema.table`` is; a foreign table and a partitioned one are tables."""
        with self._cursor("pg_class") as cur:
            cur.execute(
                "SELECT c.relkind FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('v', 'm')",
                (schema, table),
            )
            row = cur.fetchone()
        if row is None:
            return "table"
        return "view" if row[0] == "v" else "materialized_view"

    def has_rows(self, schema: str, table: str) -> bool:
        """Whether ``schema.table`` holds a row, reading at most one.

        Raises:
            LookupError: If the table or its schema does not exist. A table this
                role may not read raises the driver's own error.
        """
        query = pg_sql.SQL("SELECT EXISTS (SELECT 1 FROM {}.{})").format(
            pg_sql.Identifier(schema), pg_sql.Identifier(table)
        )
        with self._cursor(f"{schema}.{table}") as cur:
            try:
                cur.execute(query)
            except (pg_errors.UndefinedTable, pg_errors.InvalidSchemaName) as exc:
                raise LookupError(f"table {schema}.{table} does not exist") from exc
            (holds,) = cur.fetchone()
        return bool(holds)

    def dependents(self, schema: str, table: str) -> Dependents:
        """Every object a ``DROP TABLE schema.table CASCADE`` destroys or changes, exactly.

        Lists views, materialized views, SQL-standard functions and procedures,
        foreign keys and policies on other tables, rules, inheriting tables,
        tables with a column of this table's row type, or of an array of it,
        and the types built on it (a domain, a range, a composite type, and a
        domain over an array of it), each once at its shallowest depth, with
        what reads them: a column of an array or multirange type of such a
        type, a generated column over a dropped column, and what reads a
        partition of the table or a sequence of it (owned or identity). A table
        that only loses a column is listed, and only what reads that column is
        walked on from it. The table's own indexes, constraints (a
        self-referencing foreign key included), policies, rules, column
        defaults, sequences, partitions and triggers, and what a type owns
        internally (its array and multirange types, constructor functions and
        casts), are parts of their owner and are not listed.

        The walk follows at most 32 dependency levels: an object deeper than
        that is not listed.

        The table is found case-insensitively, so a seed loaded under another
        letter case still has its dependents listed, and the walk never
        under-reports; a schema holding two tables that differ only by case
        lists the dependents of both. A missing table or schema gives no objects.
        """
        with self._cursor() as cur:
            found = dependents_named(cur, schema, table)
        return Dependents(objects=tuple(entry.dependent for entry in found), completeness="exact")

    @classmethod
    def validate_config(
        cls, config: dict[str, Any] | None, column_names: list[str]
    ) -> None:
        """Validate *config* against this engine's vocabulary, without connecting.

        The harness calls this immediately after selecting the node, so a
        malformed ``config`` — a singular ``index:`` typo, an index on an
        undeclared column — fails in the first second of the run instead of
        after the script has already computed its whole result. It is a
        tripwire, not the enforcement point: ``load`` and ``ensure_table`` run
        the very same check again, unchanged, and remain the thing that
        guarantees no DDL is emitted for a bad config. All go through
        :func:`_validated_indexes`, so they cannot drift apart.

        The index name derived here is thrown away, so a placeholder table
        name is passed: nothing about naming is being validated (any string
        is accepted), and no name reaches an error message.

        Like ``config`` on ``ensure_table``, this method is not declared by
        the abstract ``WarehouseAdapter`` in ``continuo-engine-contract``;
        this repo ships both adapters and the harness as one coordinated
        release. The harness skips the call for an adapter that does not
        provide it (see ``docs/boundary-contract.md`` §13.4), which costs that
        adapter only earliness, never enforcement.

        Raises:
            ValueError: Exactly as :func:`_validated_indexes` does.
        """
        _validated_indexes(config, "_", column_names)

    def ensure_table(
        self,
        schema: str,
        table: str,
        columns: list[dict[str, Any]],
        *,
        config: dict[str, Any],
        primary_key: Sequence[str] = (),
    ) -> None:
        """CREATE TABLE IF NOT EXISTS with typed DDL compiled from *columns*.

        Each column dict carries ``name``, ``type`` (validated against the
        contract's SQL type grammar), ``nullable`` (bool). *config* carries
        this engine's physical-layout vocabulary — ``indexes`` — validated by
        :func:`_validated_indexes` before any DDL runs, so a malformed config
        never leaves a half-built table behind (fail closed). Required and
        keyword-only, matching the contract 0.8.0 port signature. The create
        and every index either all land or none do, in the same explicit
        BEGIN/COMMIT/ROLLBACK shape build_empty_from_columns uses.

        *primary_key* (an upsert node's key, in the declared column spelling)
        becomes the created table's ``PRIMARY KEY``, which ``_upsert``'s
        ``ON CONFLICT`` needs. Like the indexes it applies only when this call
        creates the table: an existing table without the constraint makes the
        upsert fail at ``ON CONFLICT`` rather than collect duplicate keys.
        """
        declared = [col["name"] for col in columns]
        indexes = _validated_indexes(config, table, declared)
        for col in columns:
            validate_column_type(col["type"])
        undeclared = [name for name in primary_key if name not in declared]
        if undeclared:
            raise ValueError(
                f"primary key on undeclared column(s) {undeclared!r}; "
                f"declared columns: {declared!r}"
            )

        self.ensure_schema(schema)

        elements = _column_ddl(columns)
        if primary_key:
            elements = pg_sql.SQL(", ").join([elements, _primary_key_ddl(primary_key)])
        stmt = pg_sql.SQL("CREATE TABLE IF NOT EXISTS {}.{} ({})").format(
            pg_sql.Identifier(schema),
            pg_sql.Identifier(table),
            elements,
        )
        with self._cursor(f"{schema}.{table}") as cur:
            cur.execute("BEGIN")
            try:
                logger.info("ensuring table %s.%s exists", schema, table)
                cur.execute(stmt)
                for index in indexes:
                    logger.info(
                        "ensuring index %s on %s.%s exists", index["name"], schema, table
                    )
                    cur.execute(_index_ddl(schema, table, index, if_not_exists=True))
                cur.execute("COMMIT")
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except psycopg2.Error as rollback_exc:
                    logger.error("ensure_table rollback failed: %s", rollback_exc)
                raise

    @contextlib.contextmanager
    def _transaction(self, operation: str, table: str, *, begin: str = "BEGIN") -> Iterator[Any]:
        """Run the body, about *table*, on one cursor between *begin* and ``COMMIT``.

        Any error rolls back and re-raises. A rollback that fails as well is
        only logged, so the caller sees the original error and the session is
        never left in an aborted transaction.
        """
        with self._cursor(table) as cur:
            cur.execute(begin)
            try:
                yield cur
                cur.execute("COMMIT")
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except psycopg2.Error as rollback_exc:
                    logger.error("%s rollback failed: %s", operation, rollback_exc)
                raise

    def load(
        self,
        schema: str,
        table: str,
        data: "pa.Table",
        *,
        columns: list[dict[str, Any]],
        config: dict[str, Any],
        views: Sequence[ViewDefinition] = (),
    ) -> None:
        """Build ``schema.table`` from *columns* and *config* with exactly *data*'s rows.

        One explicit transaction: create the table under a temporary name,
        insert the rows (``_insert_rows``, page size 1000), create the indexes,
        then swap it in (:func:`continuo_postgres_adapter.swap.swap_in`). So a
        load that stops leaves nothing behind, and readers use the old table
        until the swap. The indexes are built after the rows, which is twice as
        fast, and under temporary names, because the old table still holds
        theirs.

        The old table goes with ``DROP TABLE ... CASCADE``. The *views* below it
        and the policies of other tables that read it are created again, the
        views with their rights. Every other object that reads the table, and
        what somebody added to it, is deleted for good, except a table with a
        column of this table's row type, which loses that column. A WARNING names
        each one (a comment has no name, and gets none). The new table gets the old
        one's owner, grants and row-level security policies, and a load that
        cannot give it one of them fails with the old table in place.

        The login must own the table and the *views*, or be a member of the
        role that does, and may create tables in the schema.
        """
        indexes = _validated_indexes(config, table, [col["name"] for col in columns])
        for col in columns:
            validate_column_type(col["type"])
        ensure_view_queries(views, dialect="postgres")
        self.ensure_schema(schema)

        token = uuid.uuid4().hex
        new = NewTable(
            name=f"__continuo_new_{token}",
            indexes=tuple((f"__continuo_ix_{token}_{n}", index["name"]) for n, index in enumerate(indexes)),
        )
        # Each statement sees what others committed before it, whatever the login's
        # default is: the swap reads again what changed while it waited.
        with self._transaction(
            "load", f"{schema}.{table}", begin="BEGIN ISOLATION LEVEL READ COMMITTED"
        ) as cur:
            cur.execute(pg_sql.SQL("CREATE TABLE {}.{} ({})").format(
                pg_sql.Identifier(schema), pg_sql.Identifier(new.name), _column_ddl(columns)
            ))
            if data.num_rows:
                logger.info("loading %d row(s) into a new table for %s.%s", data.num_rows, schema, table)
                _insert_rows(cur, schema, new.name, data)
            for index, (temporary, name) in zip(indexes, new.indexes):
                logger.info("creating index %s on %s.%s", name, schema, table)
                cur.execute(_index_ddl(schema, new.name, {**index, "name": temporary}, if_not_exists=False))
            deleted = swap_in(cur, schema, table, new, views)
        for described in deleted:
            logger.warning(
                "deleted %s, and did not create it again: a load of %s.%s builds a new table",
                described, schema, table,
            )

    def append(self, schema: str, table: str, data: "pa.Table") -> None:
        """Atomically insert every row of *data* into ``schema.table``; earlier rows stay.

        One explicit transaction of batched inserts that name *data*'s columns
        (the same insert path as ``load``). A 0-row *data* opens no transaction
        at all.
        """
        if not data.num_rows:
            logger.info("append of 0 rows into %s.%s: nothing to write", schema, table)
            return
        with self._transaction("append", f"{schema}.{table}") as cur:
            logger.info("appending %d row(s) into %s.%s", data.num_rows, schema, table)
            _insert_rows(cur, schema, table, data)

    def _upsert(
        self, schema: str, table: str, data: "pa.Table", primary_key: Sequence[str]
    ) -> None:
        """Insert new keys and overwrite existing ones in one transaction.

        Batched ``INSERT ... ON CONFLICT (key) DO UPDATE`` (``DO NOTHING`` when
        every column is in the key) through the shared insert path. Needs the
        table's ``PRIMARY KEY`` (see ``ensure_table``): postgres rejects
        ``ON CONFLICT`` on columns without a matching constraint, so a table
        created without it fails here instead of collecting duplicates. Keys
        arrive unique (``UpsertCapable.upsert``), which also keeps one
        statement from touching a row twice. A 0-row *data* opens no
        transaction.
        """
        if not data.num_rows:
            logger.info("upsert of 0 rows into %s.%s: nothing to write", schema, table)
            return
        with self._transaction("upsert", f"{schema}.{table}") as cur:
            logger.info(
                "upserting %d row(s) into %s.%s on (%s)",
                data.num_rows, schema, table, ", ".join(primary_key),
            )
            _insert_rows(
                cur, schema, table, data, suffix=_on_conflict(data.schema.names, primary_key)
            )

    def close(self) -> None:
        """Release the underlying connection."""
        self._conn.close()
