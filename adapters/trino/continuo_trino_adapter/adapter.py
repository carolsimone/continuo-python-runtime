"""Trino implementation of the WarehouseAdapter port.

One class covers both roles Continuo asks of an engine: validation DDL
(``ensure_schema``/``drop_schema``, the empty builds, ``check_binds``)
and Python node data-plane I/O (``fetch`` executes one declared read and returns
an Arrow table; ``ensure_table``/``load`` build and replace a table's contents;
``append`` and ``_upsert`` add or merge rows; ``table_columns`` reads a table's shape),
plus the views that read a table: ``dependents`` lists them and
``_drop_dependent`` drops one.

Trino's namespace is catalog.schema: the catalog comes from TRINO_CATALOG and
every statement is fully qualified, so the contract's ``schema`` argument stays
an opaque bare name. Trino has no advisory locks, so ``ensure_schema`` relies on
``IF NOT EXISTS`` plus tolerating a concurrent creation.

Trino/Iceberg has no multi-statement transactions, so ``load`` cannot be a single
atomic TRUNCATE+INSERT the way the postgres adapter's is. Two atomic-replace
primitives were verified live against Trino 483 + the Iceberg REST catalog before
choosing one:

- ``CREATE OR REPLACE TABLE t AS SELECT * FROM stage`` is a single statement (one
  Iceberg metadata commit), but it **silently drops NOT NULL constraints** on the
  replaced table: replacing a table declared ``id BIGINT NOT NULL`` leaves the
  post-replace column nullable, and a subsequent ``ALTER TABLE ... ALTER COLUMN
  ... SET NOT NULL`` is not supported by this connector/version (syntax error).
  Verified live: an INSERT of NULL into the "NOT NULL" column succeeds after a
  CREATE OR REPLACE. Using this primitive would silently weaken every table's
  contract-typed nullability on its first ``load()`` after ``ensure_table()``.
- ``CREATE TABLE stage (LIKE target INCLUDING PROPERTIES) WITH (location =
  <fresh sibling>)`` + populate + two private-name renames preserves the target's
  exact columns, NOT NULL constraints, partitioning, format, and other exposed
  Iceberg properties. The explicit fresh location overrides the copied target
  location, avoiding Iceberg's "non-empty location" rejection. Verified live:
  nullability and table properties survive the swap.

``load`` therefore uses the RENAME-based swap. Its exact atomicity guarantee,
verified against the live stack: **each individual ALTER TABLE RENAME is one
atomic Iceberg metadata commit, but the two-statement swap as a whole is not**.
Nothing under `<schema>.<table>` is touched until every row has been inserted into
the staging table, so a failure before the swap begins leaves the prior contents
of the target completely untouched (verified with a NOT-NULL-violating row: the
insert into staging fails and the target table is unchanged). Once the swap
begins there is a brief window, between the two RENAME statements, during which
the target name refers to neither table; if the process dies in that window the
data survives under the logged private old-table name and requires manual
recovery. If the *second* rename raises (rather than the process dying), ``load``
makes a best-effort attempt to rename that private old relation back before
re-raising. A staging relation created by this load is dropped best-effort in
``finally``. If recovery fails, the private old relation is deliberately retained
because it contains the original target data.

``append`` and ``_upsert`` write through the same kind of stage (created LIKE
the target, batch-inserted) and then touch the target with exactly one
statement — ``INSERT ... SELECT`` or ``MERGE INTO ... USING stage`` — so each
write is one Iceberg commit: all of its rows or none. The stage is dropped
afterwards, best-effort and only logged, so a committed write never reports
failure. A 0-row write creates no stage. ``MERGE`` needs Iceberg format
version 2 (Trino's default).

``load`` assumes a single writer per table: Continuo's scheduler runs at most
one Job per node at a time. Concurrent ``load()`` calls against the same table
are unsupported because their target renames would race. Swap relations use a
per-load UUID, so distinct targets cannot collide with each other's temporary
names or with legitimate user tables.

The contract's SQL-type grammar (``continuo_engine_contract.types``, shared
with the postgres adapter) admits type spellings Trino does not recognize as
type names (``TEXT``, ``DOUBLE PRECISION``, ``NUMERIC(p,s)``); ``_trino_type``
maps those three to Trino's own spellings (``VARCHAR``, ``DOUBLE``,
``DECIMAL(p,s)``) after the grammar guard has already rejected anything
injection-shaped. Every other grammar token (``BIGINT``, ``INT``, ``INTEGER``,
``BOOLEAN``, ``TIMESTAMP``, ``DATE``, ``VARCHAR(n)``, ``CHAR(n)``,
``DECIMAL(p,s)``) is valid Trino DDL unchanged (verified live).
"""
import errno
import logging
import os
import time
import uuid

from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pyarrow as pa  # type: ignore[import-untyped]

from continuo_engine_contract.config import ensure_known_keys  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AppendCapable,
    Dependent,
    Dependents,
    DependentsRemoval,
    LiveColumn,
    UpsertCapable,
    WarehouseAdapter,
)
from continuo_engine_contract.queries import (  # type: ignore[import-untyped]
    query_kind,
    timed_query,
)
from continuo_engine_contract.sql import ensure_single_read  # type: ignore[import-untyped]
from continuo_engine_contract.types import validate_column_type  # type: ignore[import-untyped]
from continuo_engine_contract.views import (  # type: ignore[import-untyped]
    ViewDefinition,
    dependent_views,
)

import trino

from trino.auth import BasicAuthentication

logger = logging.getLogger("continuo_trino_adapter")

# The engine's name in OpenTelemetry's database conventions (`db.system.name`).
_SYSTEM = "trino"

# Grammar spellings that are not valid Trino type names, mapped to the Trino
# spelling with equivalent semantics. Matching is case-insensitive; lookup keys
# are uppercase.
_TRINO_TYPE_ALIASES = {
    "TEXT": "VARCHAR",
    "DOUBLE PRECISION": "DOUBLE",
}


def _trino_type(type_str: str) -> str:
    """Map a validated contract type string to its Trino DDL spelling.

    Must only be called after :func:`~continuo_engine_contract.types.
    validate_column_type` has accepted *type_str*. ``NUMERIC(p,s)`` maps to
    ``DECIMAL(p,s)``; ``TEXT`` and ``DOUBLE PRECISION`` map via
    ``_TRINO_TYPE_ALIASES``; everything else in the grammar is already valid
    Trino DDL and passes through unchanged.
    """
    upper = type_str.upper()
    if upper.startswith("NUMERIC("):
        return "DECIMAL(" + upper[len("NUMERIC("):]
    return _TRINO_TYPE_ALIASES.get(upper, type_str)


def _quote(identifier: str) -> str:
    """Double-quote a non-empty Trino identifier, escaping embedded quotes."""
    if not identifier:
        raise ValueError("identifier must not be empty")
    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


def _sql_string(value: str) -> str:
    """Return *value* as one single-quoted Trino string literal."""
    return "'" + value.replace("'", "''") + "'"


# The Iceberg connector's own physical-layout property names — not the Hive
# connector's `partitioned_by`. This adapter targets Iceberg, so `partitioning`
# is correct here; this is a deliberate decision of record, not something to
# "correct" toward the Hive spelling. This tuple's order is the emission
# order, so the DDL does not depend on the config mapping's own key order.
#
# `location` is deliberately absent. An explicit table location in a validation
# build would aim this drop-then-create at the production table's own data path;
# supporting it needs candidate/prod path rewriting, not just an allowlist entry.
# `extra_properties` is absent for the same reason: it re-opens the identical
# hazard via Iceberg's `write.data.path` / `write.metadata.path`.
_KNOWN_CONFIG_KEYS: tuple[str, ...] = (
    "partitioning", "sorted_by", "format", "format_version",
)
_ARRAY_CONFIG_KEYS = frozenset({"partitioning", "sorted_by"})
_ALLOWED_FORMATS = frozenset({"PARQUET", "ORC", "AVRO"})


def _table_properties(config: dict[str, Any] | None) -> str:
    """Validate *config* against the Iceberg vocabulary; render its ``WITH (...)`` clause.

    Returns a leading-space ``WITH (...)`` string, or ``""`` when *config* is
    absent, empty, or carries no recognized key. Property NAMES come from
    :data:`_KNOWN_CONFIG_KEYS`, this module's own allowlist, so only the values
    can carry author input into the statement — and every value is escaped or
    type-checked here. Partition transforms like ``day(event_ts)`` are
    expressions Trino parses out of a string literal, so array values are
    rendered through :func:`_sql_string` rather than identifier-quoted.

    Values are not cross-checked against the node's declared columns the way
    postgres's index columns are: ``partitioning`` takes transform expressions
    (``day(ts)``, ``bucket(id, 16)``) and ``sorted_by`` takes optional ordering
    suffixes (``id DESC NULLS LAST``), so a name check would reject valid
    layouts. Trino rejects an unknown column itself, which fails the release
    gate the same way.

    Raises:
        ValueError: Naming the offending key, for any of: an unrecognized
            config key; ``partitioning``/``sorted_by`` not a non-empty list of
            non-empty strings; ``format`` not a string, or not one of
            ``PARQUET``/``ORC``/``AVRO`` after ``.upper()``; ``format_version``
            not a plain integer.
    """
    if config is None:
        return ""
    ensure_known_keys(config, _KNOWN_CONFIG_KEYS, "trino")

    rendered = []
    for key in _KNOWN_CONFIG_KEYS:
        if key not in config:
            continue
        value = config[key]
        if key in _ARRAY_CONFIG_KEYS:
            if (
                not isinstance(value, list)
                or not value
                or not all(isinstance(v, str) and v for v in value)
            ):
                raise ValueError(
                    f"config {key!r} must be a non-empty list of non-empty strings, "
                    f"got {value!r}"
                )
            rendered.append(f"{key} = ARRAY[{', '.join(_sql_string(v) for v in value)}]")
        elif key == "format":
            if not isinstance(value, str) or value.upper() not in _ALLOWED_FORMATS:
                raise ValueError(
                    f"config 'format' must be one of {sorted(_ALLOWED_FORMATS)}, got {value!r}"
                )
            rendered.append(f"{key} = {_sql_string(value.upper())}")
        elif key == "format_version":
            # bool is a subclass of int in python: `True` would render as `1`.
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(
                    f"config 'format_version' must be an integer, got {value!r}"
                )
            rendered.append(f"{key} = {value}")
        else:  # pragma: no cover — unreachable: every _KNOWN_CONFIG_KEYS entry has a branch
            raise AssertionError(f"unhandled config key {key!r}")

    if not rendered:
        return ""
    return " WITH (" + ", ".join(rendered) + ")"


def _column_def(col: dict[str, Any]) -> str:
    """Render one declared column as Trino DDL: quoted name, type, nullability.

    ``nullable`` absent means True, i.e. no constraint — matching the postgres
    adapter and the contract's documented default.
    """
    definition = f"{_quote(col['name'])} {_trino_type(col['type'])}"
    if not col.get("nullable", True):
        definition += " NOT NULL"
    return definition


def _column_ddl(columns: list[dict[str, Any]]) -> str:
    """Compile declared typed *columns* into a CREATE TABLE column list.

    The single typed-DDL compiler behind both build paths — the validation
    rebuild (:meth:`TrinoAdapter.build_empty_from_columns`) and the runtime
    create (:meth:`TrinoAdapter.ensure_table`) — so the two cannot drift into
    emitting different shapes for the same declared columns. Callers must have
    run :func:`~continuo_engine_contract.types.validate_column_type` over every
    ``type`` first.
    """
    return ", ".join(_column_def(col) for col in columns)


def _sibling_location(location: str, name: str) -> str:
    """Return a URI beside *location* whose final path component is *name*."""
    if not location:
        raise ValueError("table location must not be empty")

    parsed = urlsplit(location)
    path = parsed.path.rstrip("/")
    parent, separator, _ = path.rpartition("/")
    if separator:
        sibling_path = f"{parent}/{name}"
    elif parsed.netloc or parsed.path.startswith("/"):
        sibling_path = f"/{name}"
    else:
        sibling_path = name
    return urlunsplit(
        (parsed.scheme, parsed.netloc, sibling_path, parsed.query, parsed.fragment)
    )


def _append_statement(target_ref: str, stage_ref: str, columns: Sequence[str]) -> str:
    """The append's one write to the target: ``INSERT ... SELECT`` every staged row."""
    col_list = ", ".join(_quote(name) for name in columns)
    return f"INSERT INTO {target_ref} ({col_list}) SELECT {col_list} FROM {stage_ref}"


def _merge_statement(
    target_ref: str, stage_ref: str, columns: Sequence[str], primary_key: Sequence[str]
) -> str:
    """The upsert's one write to the target: ``MERGE INTO target USING stage`` on the key.

    A matched row gets every non-key column from the stage; unmatched stage
    rows are inserted. With every column in the key there is nothing to
    overwrite, so there is no ``WHEN MATCHED`` branch.
    """
    key = set(primary_key)
    on = " AND ".join(f"t.{_quote(name)} = s.{_quote(name)}" for name in primary_key)
    statement = f"MERGE INTO {target_ref} AS t USING {stage_ref} AS s ON ({on})"
    updates = [name for name in columns if name not in key]
    if updates:
        statement += " WHEN MATCHED THEN UPDATE SET " + ", ".join(
            f"{_quote(name)} = s.{_quote(name)}" for name in updates
        )
    col_list = ", ".join(_quote(name) for name in columns)
    values = ", ".join(f"s.{_quote(name)}" for name in columns)
    return statement + f" WHEN NOT MATCHED THEN INSERT ({col_list}) VALUES ({values})"


def _arrow_table_from_rows(colnames: list[str], rows: list[Any]) -> "pa.Table":
    """Build a column-wise Arrow table from cursor description names and fetched rows.

    Type inference is left to pyarrow over the Python values the trino client
    yields (Decimal -> decimal128, date -> date32, datetime -> timestamp, bool,
    int, float, str). An empty result produces a 0-row table whose columns are
    typed ``null`` (``pa.nulls(0)`` per column) rather than inferred — the script
    and ``conform()`` define the output shape, so this is acceptable.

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
    return pa.table({name: pa.array(list(values)) for name, values in zip(colnames, by_column)})


# Batch size for multi-row INSERT VALUES statements in load().
_INSERT_BATCH_SIZE = 500

# Name prefix of the stage tables every write path stages its rows in.
_STAGE_PREFIX = "__continuo_stage_"

# A Job pod's first connection can be refused for a few seconds after the pod
# starts, until the cluster's NetworkPolicy engine has admitted the pod: an
# engine that rejects (k3s's kube-router) refuses at once instead of dropping
# the packets. The client's own retry of a refused request (three attempts,
# under a second in all) is too short for that, so from_env's first request is
# tried again when the coordinator never answered it, refused or unroutable. A
# connect timeout is not: an engine that drops packets only delays the first
# connection, which TCP's own retransmissions carry through, so a timeout means
# the coordinator stayed silent for the whole timeout and every retry would
# wait that long again.
_CONNECT_ATTEMPTS = 5
_CONNECT_RETRY_SECONDS = 2.0
_UNREACHABLE_ERRNOS = frozenset({errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH})
# urllib3 tries every address of the host and raises only the last one's error,
# so a refusal can hide an address that timed out before it. A refused request
# fails well under a second, the client's own three tries included; one that
# waited out a timeout took the client's request timeout (30 s by default). A
# failure slower than this is not retried.
_FAST_FAILURE_SECONDS = 5.0


def _is_unreachable(exc: BaseException) -> bool:
    """Whether *exc* comes from a connection the coordinator never answered.

    The client wraps the socket error several times (``TrinoConnectionError``,
    raised while handling ``requests``' ``ConnectionError``, raised from
    urllib3's errors, raised from the ``OSError``), so the chain is walked down
    to the ``OSError`` and its errno decides.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in _UNREACHABLE_ERRNOS:
            return True
        current = current.__cause__ or current.__context__
    return False


class TrinoAdapter(WarehouseAdapter, AppendCapable, UpsertCapable, DependentsRemoval):
    """WarehouseAdapter speaking Trino (Iceberg connector) over the trino DBAPI."""

    drop_semantics = "late_binding"

    def __init__(self, conn: "trino.dbapi.Connection", catalog: str) -> None:
        self._conn = conn
        self._catalog = catalog

    @classmethod
    def required_env(cls) -> list[str]:
        """Vars that must be non-empty before connecting."""
        return ["TRINO_HOST", "TRINO_CATALOG"]

    @classmethod
    def from_env(
        cls,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> "TrinoAdapter":
        """Connect from TRINO_* env (port 8080, user continuo, http; password optional).

        The trino DBAPI opens no connection until the first request, so this
        sends one (``SELECT 1``) and returns a connected adapter. A request the
        coordinator never answered (refused, no route, network unreachable)
        and that failed within ``_FAST_FAILURE_SECONDS`` is tried again, up to
        ``_CONNECT_ATTEMPTS`` times in all, ``_CONNECT_RETRY_SECONDS`` apart,
        each retry logged; the last failure is raised. Every other failure is
        raised at once.
        """
        adapter = cls._from_env_unconnected()
        try:
            for attempt in range(1, _CONNECT_ATTEMPTS + 1):
                started = clock()
                try:
                    adapter._execute("SELECT 1")
                except Exception as exc:
                    if (
                        attempt == _CONNECT_ATTEMPTS
                        or not _is_unreachable(exc)
                        or clock() - started > _FAST_FAILURE_SECONDS
                    ):
                        raise
                    logger.warning(
                        "trino not reachable yet (attempt %d of %d), retrying in %.0f s: %s",
                        attempt, _CONNECT_ATTEMPTS, _CONNECT_RETRY_SECONDS, exc,
                    )
                    sleep(_CONNECT_RETRY_SECONDS)
                    continue
                return adapter
        except BaseException:
            adapter.close()
            raise
        raise AssertionError("unreachable")  # pragma: no cover

    @classmethod
    def _from_env_unconnected(cls) -> "TrinoAdapter":
        """The adapter over a trino DBAPI connection that has sent no request yet."""
        catalog = os.environ["TRINO_CATALOG"]
        user = os.environ.get("TRINO_USER", "continuo")
        http_scheme = os.environ.get("TRINO_HTTP_SCHEME", "http")
        password = os.environ.get("TRINO_PASSWORD", "")
        if password and http_scheme != "https":
            raise ValueError(
                "TRINO_PASSWORD is set but TRINO_HTTP_SCHEME is not 'https'; "
                "Trino refuses basic auth over plaintext"
            )
        conn = trino.dbapi.connect(
            host=os.environ["TRINO_HOST"],
            port=int(os.environ.get("TRINO_PORT", "8080")),
            user=user,
            catalog=catalog,
            http_scheme=http_scheme,
            auth=BasicAuthentication(user, password) if password else None,
        )
        return cls(conn, catalog)

    def _schema_ref(self, schema: str) -> str:
        return f"{_quote(self._catalog)}.{_quote(schema)}"

    def _table_ref(self, schema: str, table: str) -> str:
        return f"{self._schema_ref(schema)}.{_quote(table)}"

    def _table_location(self, schema: str, table: str) -> str:
        """Return the Iceberg storage location registered for a target table."""
        properties_ref = self._table_ref(schema, f"{table}$properties")
        rows = self._execute(
            f"SELECT value FROM {properties_ref} WHERE key = 'location'",
            table=f"{schema}.{table}$properties",
        )
        if len(rows) != 1 or not rows[0] or not isinstance(rows[0][0], str):
            raise RuntimeError(f"could not determine Iceberg location for {schema}.{table}")
        location = rows[0][0]
        if not location:
            raise RuntimeError(f"Iceberg location is empty for {schema}.{table}")
        return location

    def _execute(
        self,
        statement: str,
        params: "list[Any] | None" = None,
        *,
        table: str | None = None,
    ) -> list[Any]:
        """Run one statement of the adapter's own to completion and return its rows.

        *table* is the ``schema.table`` the query is reported under. A statement
        on a stage or a swapped-out old table passes the node's table it stands
        in for, because the private name is new on every write.
        """
        rows, _ = self._query(query_kind(statement), statement, params, table=table)
        return rows

    def _query(
        self,
        kind: str,
        statement: str,
        params: "list[Any] | None" = None,
        *,
        table: str | None = None,
    ) -> tuple[list[Any], list[str]]:
        """Run one statement, report it as one timed query, and return its rows and column names.

        The trino DBAPI is lazy: execute() only starts the query, so the results
        must be consumed for DDL/DML to actually take effect, and the query's
        time ends when the last row is back. Trino gives a write an update type
        and a row count; a query that returns rows has neither, so its rows are
        counted.
        """
        cur = self._conn.cursor()
        try:
            with timed_query(kind, system=_SYSTEM, table=table) as answer:
                if params is not None:
                    cur.execute(statement, params)
                else:
                    cur.execute(statement)
                rows = list(cur.fetchall())
                if cur.update_type is None:
                    answer.rows = len(rows)
                elif cur.rowcount >= 0:
                    answer.rows = cur.rowcount
            return rows, [column.name for column in cur.description or ()]
        finally:
            cur.close()

    def dependents(self, schema: str, table: str) -> Dependents:
        """The views that read ``schema.table``, directly or through other views.

        One query reads ``information_schema.views`` of the adapter's catalog,
        and the contract's view walk
        (:func:`continuo_engine_contract.views.dependent_views`) parses each
        definition as Trino SQL and lists every view that reads the table at its
        depth (1 for a view that names the table, 2 for a view on that view, and
        so on), with no owner, since Trino records none there. The listing is
        ``best_effort``: it misses a view that builds its SQL dynamically and a
        view in another catalog. A missing table or schema gives no objects.
        """
        rows = self._execute(
            "SELECT table_schema, table_name, view_definition "
            f"FROM {_quote(self._catalog)}.information_schema.views",
            table="information_schema.views",
        )
        views = [
            ViewDefinition(view_schema, view_name, definition or "")
            for view_schema, view_name, definition in rows
        ]
        return Dependents(
            objects=dependent_views(
                views, catalog=self._catalog, schema=schema, table=table, dialect="trino"
            ),
            completeness="best_effort",
        )

    def _drop_dependent(self, dependent: Dependent) -> None:
        """``DROP VIEW`` the view *dependent* in the adapter's catalog.

        ``dependents`` lists only views, so any other kind raises ``ValueError``
        before a statement is sent. On Trino a drop of a view destroys nothing
        else: a view on it stays and fails on its next read.
        """
        if dependent.kind != "view":
            raise ValueError(
                f"trino drops only views, not {dependent.schema}.{dependent.name} "
                f"of kind {dependent.kind!r}"
            )
        logger.info("dropping view %s.%s", dependent.schema, dependent.name)
        self._execute(
            f"DROP VIEW {self._table_ref(dependent.schema, dependent.name)}",
            table=f"{dependent.schema}.{dependent.name}",
        )

    def _schema_exists(self, schema: str) -> bool:
        rows = self._execute(f"SHOW SCHEMAS FROM {_quote(self._catalog)}")
        return any(row[0] == schema for row in rows)

    def ensure_schema(self, schema: str) -> None:
        """Idempotently create *schema*; safe under concurrent callers.

        Trino has no advisory locks, so ``IF NOT EXISTS`` does not close the race:
        a concurrent creator can win between Trino's existence check and the
        metastore write. The loser surfaces as a user error or — on the Iceberg
        REST catalog — as an INTERNAL_ERROR query failure, so the error's shape
        cannot be trusted; only the end state can. Re-raise only if the schema is
        genuinely absent.
        """
        logger.info("ensuring schema %s.%s exists", self._catalog, schema)
        try:
            self._execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema_ref(schema)}")
        except trino.exceptions.TrinoQueryError:
            if not self._schema_exists(schema):
                raise
            logger.info("schema %s already exists (concurrent create); continuing", schema)

    def drop_schema(self, schema: str) -> None:
        """Idempotently drop *schema* and everything in it; no-op if absent.

        DROP SCHEMA ... CASCADE removes the schema's tables and views in one
        statement (the catalog's connector must support CASCADE — Iceberg and
        Hive do).
        """
        logger.info("dropping candidate schema %s.%s", self._catalog, schema)
        self._execute(f"DROP SCHEMA IF EXISTS {self._schema_ref(schema)} CASCADE")

    def build_empty_from_sql(self, schema: str, table: str, compiled_sql: str) -> None:
        """Create ``schema.table`` empty, shaped by the compiled SELECT."""
        logger.info("building empty table: %s", table)
        # Strip any trailing terminator so the SELECT nests cleanly inside AS ( ... ).
        inner = compiled_sql.strip().rstrip(";").strip()
        ref = self._table_ref(schema, table)
        qualified_name = f"{schema}.{table}"
        self._execute(f"DROP TABLE IF EXISTS {ref}", table=qualified_name)
        self._execute(f"CREATE TABLE {ref} AS ({inner}) WITH NO DATA", table=qualified_name)

    def build_empty_from_prod(self, candidate_schema: str, prod_schema: str, table: str) -> None:
        """Create ``candidate_schema.table`` empty, shaped like ``prod_schema.table``."""
        logger.info(
            "building %s.%s empty, shaped like production table %s.%s",
            candidate_schema, table, prod_schema, table,
        )
        ref = self._table_ref(candidate_schema, table)
        qualified_name = f"{candidate_schema}.{table}"
        self._execute(f"DROP TABLE IF EXISTS {ref}", table=qualified_name)
        self._execute(
            f"CREATE TABLE {ref} AS "
            f"SELECT * FROM {self._table_ref(prod_schema, table)} WITH NO DATA",
            table=qualified_name,
        )

    def build_empty_from_columns(
        self, schema: str, table: str, columns: list[dict], config: dict
    ) -> None:
        """Create ``schema.table`` empty from declared typed columns (drop-then-create).

        *config* carries this engine's physical-layout vocabulary — the Iceberg
        connector's own table properties (``partitioning``, ``sorted_by``,
        ``format``, ``format_version``) — rendered into the CREATE TABLE's
        ``WITH`` clause. Every key and value is validated before the first
        statement runs, so a bad block fails the release check without leaving a
        half-built table behind. An empty *config* emits exactly the statement
        contract 0.4.0 emitted.
        """
        for col in columns:
            validate_column_type(col["type"])
        # Trino/Iceberg accepts NOT NULL in CREATE TABLE and enforces it on write
        # (verified live against Trino 483: inserting NULL into such a column
        # fails with CONSTRAINT_VIOLATION), so `nullable: false` must reach the
        # DDL exactly as it does on postgres — dropping it would build a
        # validation table that diverges from the declared output contract.
        # Build col_defs and the property clause (and let a malformed column dict
        # or config raise) before dropping the existing table, so a bad request
        # never leaves the table absent.
        col_defs = _column_ddl(columns)
        properties = _table_properties(config)
        ref = self._table_ref(schema, table)
        qualified_name = f"{schema}.{table}"
        self._execute(f"DROP TABLE IF EXISTS {ref}", table=qualified_name)
        self._execute(f"CREATE TABLE {ref} ({col_defs}){properties}", table=qualified_name)

    def check_binds(self, sql: str) -> None:
        """Verify *sql* binds against current schema state; EXPLAIN scans no data.

        *sql* must be a single read query, and that is decided by parsing it —
        see :func:`continuo_engine_contract.sql.ensure_single_read` — before
        any of it reaches the server, so both adapters share one definition of
        "a single read" rather than inheriting whatever their driver's protocol
        happens to allow. Trino's protocol does refuse multi-statement input on
        its own (unlike psycopg2's simple-query protocol), but relying on that
        would make the guarantee a property of the driver rather than of the
        contract. The subquery wrap stays as the second line of defence: it is
        what makes a non-query statement fail the server's own parse.
        """
        ensure_single_read(sql, dialect="trino")
        inner = sql.strip().rstrip(";").strip()
        logger.info("bind-checking read via EXPLAIN (TYPE VALIDATE)")
        self._execute(
            f"EXPLAIN (TYPE VALIDATE) SELECT * FROM (\n{inner}\n) AS __check_binds__"
        )

    def fetch(self, sql: str) -> "pa.Table":
        """Execute one declared read and return the result as an Arrow table."""
        rows, colnames = self._query("SELECT", sql)
        return _arrow_table_from_rows(colnames, rows)

    def table_columns(self, schema: str, table: str) -> list[LiveColumn]:
        """Names, nullability and types of ``schema.table`` from ``information_schema.columns``.

        Trino stores schema, table and column names lowercased, so the lookup
        lowercases *schema* and *table*; callers compare column names
        case-insensitively. Each type is Trino's ``data_type``, with its
        length, precision and scale (``varchar(3)``, ``decimal(10,2)``,
        ``timestamp(6) with time zone``); Iceberg has no bounded ``varchar``.

        Raises:
            LookupError: If the table does not exist.
        """
        rows = self._execute(
            f"SELECT column_name, is_nullable, data_type FROM {_quote(self._catalog)}.information_schema.columns "
            "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
            [schema.lower(), table.lower()],
            table="information_schema.columns",
        )
        if not rows:
            raise LookupError(f"table {schema}.{table} does not exist in catalog {self._catalog}")
        return [LiveColumn(name=row[0], nullable=row[1] == "YES", data_type=row[2]) for row in rows]

    def has_rows(self, schema: str, table: str) -> bool:
        """Whether ``schema.table`` holds a row, reading at most one.

        Raises:
            LookupError: If the table does not exist.
        """
        self.table_columns(schema, table)
        rows = self._execute(
            f"SELECT 1 FROM {_quote(self._catalog)}.{_quote(schema.lower())}.{_quote(table.lower())} LIMIT 1",
            table=f"{schema}.{table}",
        )
        return bool(rows)

    @classmethod
    def validate_config(
        cls, config: dict[str, Any] | None, column_names: list[str]
    ) -> None:
        """Validate *config* against this engine's vocabulary, without connecting.

        The harness calls this immediately after selecting the node, so a
        malformed ``config`` — an unrecognized key, the Hive ``partitioned_by``
        spelling, a ``format`` outside the allowlist — fails in the first
        second of the run instead of after the script has already computed its
        whole result. It is a tripwire, not the enforcement point:
        ``ensure_table`` runs the very same check again, unchanged, and remains
        the thing that guarantees no DDL is emitted for a bad config. Both go
        through :func:`_table_properties`, so the two cannot drift apart.

        ``column_names`` is part of the signature the harness calls uniformly
        across engines (postgres needs it to reject an index on an undeclared
        column) and is deliberately unused here: Iceberg's ``partitioning`` and
        ``sorted_by`` values are partition-transform *expressions*
        (``day(event_ts)``, ``bucket(customer_id, 16)``), not bare column names.

        Like ``config`` on ``ensure_table``, this method is not declared by the
        abstract ``WarehouseAdapter`` in
        ``continuo-engine-contract``; this repo ships both adapters and the
        harness as one coordinated release. The harness skips the call for an
        adapter that does not provide it (see ``docs/boundary-contract.md``
        §13.4), which costs that adapter only earliness, never enforcement.

        Raises:
            ValueError: Exactly as :func:`_table_properties` does.
        """
        del column_names
        _table_properties(config)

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
        contract's SQL type grammar, then mapped to its Trino spelling),
        ``nullable`` (bool). NOT NULL is supported by this connector/version and
        is emitted for ``nullable=False`` columns (verified live). *config*
        carries this engine's physical-layout vocabulary — the Iceberg
        connector's own table properties (``partitioning``, ``sorted_by``,
        ``format``, ``format_version``) — validated by :func:`_table_properties`
        before any DDL runs, so a malformed config never leaves a half-built
        table behind (fail closed), then rendered into the CREATE TABLE's
        ``WITH`` clause. Required and keyword-only, matching the contract 0.6.0
        port signature.

        *primary_key* declares nothing: Trino has no constraint syntax, so an
        upsert node's key is guaranteed by ``upsert`` (the port's duplicate
        check, then one MERGE). It does gate one config value: Trino's MERGE
        needs Iceberg format version 2, so a key with ``format_version`` below
        2 is rejected before any DDL.
        """
        properties = _table_properties(config)
        format_version = (config or {}).get("format_version")
        if primary_key and isinstance(format_version, int) and format_version < 2:
            raise ValueError(
                f"config 'format_version' {format_version} cannot hold an upsert table: "
                "Trino's MERGE needs Iceberg format version 2 or later"
            )
        for col in columns:
            validate_column_type(col["type"])

        self.ensure_schema(schema)

        col_defs = _column_ddl(columns)
        ref = self._table_ref(schema, table)
        logger.info("ensuring table %s exists", ref)
        self._execute(
            f"CREATE TABLE IF NOT EXISTS {ref} ({col_defs}){properties}", table=f"{schema}.{table}"
        )

    def _create_stage(self, schema: str, table: str, token: str) -> str:
        """Create an empty stage table shaped exactly like ``schema.table``; return its reference.

        ``LIKE ... INCLUDING PROPERTIES`` copies the target's columns, NOT NULL
        constraints and Iceberg properties, so a row the target would refuse
        fails here, before the target is touched. The explicit location, a
        fresh sibling of the target's, avoids Iceberg's "non-empty location"
        rejection. The target must exist.
        """
        target_ref = self._table_ref(schema, table)
        stage_table = f"{_STAGE_PREFIX}{token}"
        stage_ref = self._table_ref(schema, stage_table)
        stage_location = _sibling_location(self._table_location(schema, table), stage_table)
        logger.info("creating staging table %s like %s", stage_ref, target_ref)
        self._execute(
            f"CREATE TABLE {stage_ref} "
            f"(LIKE {target_ref} INCLUDING PROPERTIES) "
            f"WITH (location = {_sql_string(stage_location)})",
            table=f"{schema}.{table}",
        )
        return stage_ref

    def _drop_stage(self, stage_ref: str, qualified_name: str) -> None:
        """Drop the stage of the table *qualified_name* best-effort: a failure is logged, never raised.

        Callers drop the stage after their write; a write that already
        committed must not report failure because its cleanup did not.
        """
        try:
            self._execute(f"DROP TABLE {stage_ref}", table=qualified_name)
        except Exception:
            logger.warning(
                "best-effort cleanup of staging table %s failed", stage_ref, exc_info=True
            )

    def _insert_batches(
        self, stage_ref: str, qualified_name: str, columns: list[str], data: "pa.Table"
    ) -> None:
        """Insert *data*'s rows into the stage of the table *qualified_name*, ``_INSERT_BATCH_SIZE`` at a time."""
        rows = data.to_pylist()
        col_list = ", ".join(_quote(c) for c in columns)
        for start in range(0, len(rows), _INSERT_BATCH_SIZE):
            batch = rows[start:start + _INSERT_BATCH_SIZE]
            placeholders = ", ".join(
                "(" + ", ".join(["?"] * len(columns)) + ")" for _ in batch
            )
            params = [row[c] for row in batch for c in columns]
            self._execute(
                f"INSERT INTO {stage_ref} ({col_list}) VALUES {placeholders}", params, table=qualified_name
            )

    def load(self, schema: str, table: str, data: "pa.Table") -> None:
        """Replace ``schema.table``'s contents with *data* via a staged swap.

        See the module docstring for the atomicity guarantee this provides and
        the alternative primitive (``CREATE OR REPLACE TABLE ... AS SELECT``)
        that was verified and rejected for silently dropping NOT NULL. Nothing
        under the target name is touched until every batch has been inserted
        into the staging table, so a failure before the swap begins (e.g. a
        NOT-NULL-violating row) leaves the prior target contents untouched.
        """
        columns = data.schema.names
        target_ref = self._table_ref(schema, table)
        qualified_name = f"{schema}.{table}"
        token = uuid.uuid4().hex
        old_ref = self._table_ref(schema, f"__continuo_old_{token}")
        stage_ref: str | None = None
        try:
            stage_ref = self._create_stage(schema, table, token)
            if data.num_rows:
                logger.info("loading %d row(s) into staging table %s", data.num_rows, stage_ref)
                self._insert_batches(stage_ref, qualified_name, columns, data)

            logger.info("swapping %s into place for %s", stage_ref, target_ref)
            self._execute(f"ALTER TABLE {target_ref} RENAME TO {old_ref}", table=qualified_name)
            try:
                self._execute(f"ALTER TABLE {stage_ref} RENAME TO {target_ref}", table=qualified_name)
            except Exception:
                logger.exception(
                    "swap-in of %s failed after renaming %s away; attempting recovery",
                    stage_ref, target_ref,
                )
                try:
                    self._execute(f"ALTER TABLE {old_ref} RENAME TO {target_ref}", table=qualified_name)
                except Exception:
                    logger.exception(
                        "recovery rename of %s back to %s failed; manual recovery required",
                        old_ref, target_ref,
                    )
                raise
            else:
                stage_ref = None  # it is the target now
                self._execute(f"DROP TABLE {old_ref}", table=qualified_name)
        finally:
            if stage_ref is not None:
                self._drop_stage(stage_ref, qualified_name)

    def _write_via_stage(
        self, schema: str, table: str, data: "pa.Table", final_statement: Callable[[str], str]
    ) -> None:
        """Stage *data* beside ``schema.table``, then write the target in one statement.

        Trino/Iceberg has no multi-statement transaction, but each statement is
        one Iceberg commit: the rows are batch-inserted into a stage shaped
        like the target (a refused row fails there, before the target is
        touched), then ``final_statement(stage_ref)`` moves them all in one
        commit. The stage is dropped afterwards, best-effort, so a committed
        write never reports failure because of its cleanup.
        """
        qualified_name = f"{schema}.{table}"
        stage_ref = self._create_stage(schema, table, uuid.uuid4().hex)
        try:
            logger.info("loading %d row(s) into staging table %s", data.num_rows, stage_ref)
            self._insert_batches(stage_ref, qualified_name, data.schema.names, data)
            self._execute(final_statement(stage_ref), table=qualified_name)
        finally:
            self._drop_stage(stage_ref, qualified_name)

    def append(self, schema: str, table: str, data: "pa.Table") -> None:
        """Insert every row of *data* into ``schema.table`` as one Iceberg commit.

        Stage, then one ``INSERT ... SELECT`` (see ``_write_via_stage``). A
        0-row *data* creates no stage and writes nothing.
        """
        if not data.num_rows:
            logger.info("append of 0 rows into %s.%s: nothing to write", schema, table)
            return
        target_ref = self._table_ref(schema, table)
        columns = data.schema.names
        logger.info("appending %d row(s) into %s", data.num_rows, target_ref)
        self._write_via_stage(
            schema, table, data, lambda stage_ref: _append_statement(target_ref, stage_ref, columns)
        )

    def _upsert(
        self, schema: str, table: str, data: "pa.Table", primary_key: Sequence[str]
    ) -> None:
        """Insert new keys and overwrite existing ones as one Iceberg commit.

        Stage, then one ``MERGE INTO target USING stage`` (see
        ``_write_via_stage``). Keys arrive unique (``UpsertCapable.upsert``);
        Trino itself fails only when two stage rows match one existing row. A
        0-row *data* creates no stage.
        """
        if not data.num_rows:
            logger.info("upsert of 0 rows into %s.%s: nothing to write", schema, table)
            return
        target_ref = self._table_ref(schema, table)
        columns = data.schema.names
        logger.info(
            "upserting %d row(s) into %s on (%s)", data.num_rows, target_ref, ", ".join(primary_key)
        )
        self._write_via_stage(
            schema,
            table,
            data,
            lambda stage_ref: _merge_statement(target_ref, stage_ref, columns, primary_key),
        )

    def close(self) -> None:
        """Release the underlying connection."""
        self._conn.close()
