"""DuckLakeSession: the LakeGateway implementation over one DuckDB connection.

The local DuckDB instance is in-memory and holds nothing durable: the catalog
(Postgres) and the data (S3/MinIO Parquet) are the warehouse. Extensions are
LOADed first and only INSTALLed when missing, so an image that baked them in at
build time starts offline and as a non-root user.

SQL is never logged: the secret statement carries credentials. The catalog
password is kept out of the ATTACH conninfo in a private libpq passfile, and
every engine error is redacted on its way out of the session.
"""
from __future__ import annotations

import contextlib
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING

import duckdb
from continuo_engine_contract.port import LiveColumn  # type: ignore[import-untyped]
from continuo_engine_contract.views import ViewDefinition  # type: ignore[import-untyped]

from continuo_duckdb_adapter.application.ports import LakeConflictError, LakeGateway
from continuo_duckdb_adapter.domain.columns import ColumnDefinition
from continuo_duckdb_adapter.domain.identifiers import Identifier, QualifiedTable
from continuo_duckdb_adapter.domain.layout import TableLayout
from continuo_duckdb_adapter.infrastructure.ddl import (
    BEGIN,
    BEGIN_READ_ONLY,
    COMMIT,
    ROLLBACK,
    DdlRenderer,
    attach_statement,
    install_extension,
    load_extension,
    s3_secret_statement,
    same_identifier,
    secret_texts,
    set_extension_directory,
    set_temp_directory,
    use_catalog,
)
from continuo_duckdb_adapter.infrastructure.extensions import extensions_to_load
from continuo_duckdb_adapter.infrastructure.passfile import Passfile, open_passfile
from continuo_duckdb_adapter.infrastructure.settings import DuckLakeSettings

if TYPE_CHECKING:  # pragma: no cover
    import pyarrow as pa  # type: ignore[import-untyped]

logger = logging.getLogger("continuo_duckdb_adapter")

CATALOG_ALIAS = "lake"
# What DuckDB names the in-memory database `duckdb.connect()` opens: the
# connection's own catalog, which holds no schema of the lake.
HOME_CATALOG = "memory"

# An ATTACH is retried on a fresh connection, up to _ATTACH_ATTEMPTS in all, for
# two failures only; every other failure is raised at once.
#
# DuckLake creates its metadata tables on the first ATTACH of a fresh catalog
# and does not guard that against a concurrent first ATTACH (several Jobs of one
# run starting together): all but one fail on the duplicate CREATE. The loser
# retries and then finds the catalog initialised.
#
# A Job pod's first connection to the catalog can be refused for a few seconds
# after the pod starts, until the cluster's NetworkPolicy engine has admitted
# the pod: an engine that rejects (k3s's kube-router) refuses at once instead
# of dropping the packets. So a connection no server answered, refused or
# unroutable, is retried. A connect timeout is not: an engine that drops
# packets only delays the first connection, which TCP's own retransmissions
# carry through, so a timeout means the catalog stayed silent for the whole
# timeout and every retry would wait that long again.
_ATTACH_ATTEMPTS = 5
_ATTACH_BACKOFF_SECONDS = 0.2
_UNREACHABLE_RETRY_SECONDS = 2.0
# The ATTACH error carries libpq's text for the catalog connection: one line per
# address it tried, the reason after "failed: " (libpq 14 and later) or after
# "could not connect to server: " (libpq 13 and earlier).
_ADDRESS_FAILURE = re.compile(r"(?:failed|could not connect to server): ([^\n]*)")
_UNREACHABLE_REASONS = frozenset({"Connection refused", "No route to host", "Network is unreachable"})


def _is_first_attach_race(exc: duckdb.Error) -> bool:
    message = str(exc)
    return "Failed to initialize DuckLake" in message and (
        "duplicate" in message.lower() or "already exists" in message.lower()
    )


def _is_catalog_unreachable(exc: duckdb.Error) -> bool:
    """Whether *exc* says that every address of the catalog host refused or could not be routed to.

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


def _load_extension(con: "duckdb.DuckDBPyConnection", name: str) -> None:
    try:
        con.execute(load_extension(name))
    except duckdb.Error:
        logger.info("installing duckdb extension %s", name)
        con.execute(install_extension(name))
        con.execute(load_extension(name))


def _translate(exc: duckdb.Error, secrets: Sequence[str], *, conflicts: bool = False) -> Exception:
    """*exc* with every spelling of *secrets* masked, keeping its type.

    With *conflicts* a ``TransactionException`` becomes a ``LakeConflictError``
    (only the DDL/DML paths mean "retry" by it). Otherwise the type is kept, or
    falls back to ``duckdb.Error`` when the constructor does not take a single
    message.
    """
    message = str(exc)
    for secret in secrets:
        if secret:
            message = message.replace(secret, "***")
    if conflicts and isinstance(exc, duckdb.TransactionException):
        return LakeConflictError(message)
    try:
        return type(exc)(message)
    except Exception:  # an exception type with a non-standard constructor
        return duckdb.Error(message)


def _redact(exc: BaseException, secrets: Sequence[str]) -> str:
    """The text of *exc* with *secrets* masked, for log lines."""
    return str(_translate(exc, secrets)) if isinstance(exc, duckdb.Error) else str(exc)


class DuckLakeSession(LakeGateway):
    """Every DuckDB error leaves this class through ``_guarded``: DuckDB echoes
    the catalog conninfo (and so the password) in connection errors, and the
    runner and harness write ``str(exc)`` to the result block and the pod logs."""

    def __init__(
        self,
        connection: "duckdb.DuckDBPyConnection",
        renderer: DdlRenderer,
        *,
        secrets: Sequence[str] = (),
        passfile: Passfile | None = None,
    ) -> None:
        self._con = connection
        self._renderer = renderer
        self._secrets = tuple(secrets)
        self._passfile = passfile

    @classmethod
    def connect(
        cls, settings: DuckLakeSettings, *, sleep: Callable[[float], None] = time.sleep
    ) -> "DuckLakeSession":
        secrets = secret_texts(settings)
        passfile = open_passfile(settings.catalog_password)
        try:
            for attempt in range(1, _ATTACH_ATTEMPTS + 1):
                try:
                    con = cls._open(settings, passfile)
                except duckdb.Error as exc:
                    if attempt < _ATTACH_ATTEMPTS and _is_first_attach_race(exc):
                        logger.info("first attach of a fresh catalog raced (attempt %d); retrying", attempt)
                        sleep(_ATTACH_BACKOFF_SECONDS * attempt)
                        continue
                    if attempt < _ATTACH_ATTEMPTS and _is_catalog_unreachable(exc):
                        logger.warning(
                            "catalog not reachable yet (attempt %d of %d), retrying in %.0f s: %s",
                            attempt, _ATTACH_ATTEMPTS, _UNREACHABLE_RETRY_SECONDS,
                            _redact(exc, secrets).strip(),
                        )
                        sleep(_UNREACHABLE_RETRY_SECONDS)
                        continue
                    raise _translate(exc, secrets) from None
                return cls(con, DdlRenderer(CATALOG_ALIAS), secrets=secrets, passfile=passfile)
        except BaseException:
            if passfile:
                passfile.close()
            raise
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _open(settings: DuckLakeSettings, passfile: Passfile | None) -> "duckdb.DuckDBPyConnection":
        """One fresh connection, extensions loaded, secret created, catalog attached."""
        con = duckdb.connect()
        try:
            if settings.extension_directory:
                con.execute(set_extension_directory(settings.extension_directory))
            if settings.temp_directory:
                # In-memory DuckDB spills here; its default is under the
                # (root-owned) working directory, which a non-root uid cannot use.
                con.execute(set_temp_directory(settings.temp_directory))
            for extension in extensions_to_load(settings):
                _load_extension(con, extension)
            if settings.uses_s3:
                con.execute(s3_secret_statement(settings))
            con.execute(attach_statement(settings, CATALOG_ALIAS, passfile.path if passfile else None))
            con.execute(use_catalog(CATALOG_ALIAS))
        except BaseException:
            con.close()
            raise
        return con

    # --- plumbing -----------------------------------------------------------

    @contextlib.contextmanager
    def _guarded(self, *, conflicts: bool = True) -> Iterator[None]:
        try:
            yield
        except duckdb.Error as exc:
            raise _translate(exc, self._secrets, conflicts=conflicts) from None

    def _raw(self, sql: str, parameters: list | None = None) -> "duckdb.DuckDBPyConnection":
        if parameters is None:
            return self._con.execute(sql)
        return self._con.execute(sql, parameters)

    def _run(self, sql: str, parameters: list | None = None) -> "duckdb.DuckDBPyConnection":
        with self._guarded():
            return self._raw(sql, parameters)

    def _rollback(self) -> None:
        try:
            self._con.execute(ROLLBACK)
        except duckdb.Error as exc:
            # Never mask the failure that got us here.
            logger.warning("rollback failed: %s", _redact(exc, self._secrets))

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        self._run(BEGIN)
        try:
            yield
        except BaseException:
            self._rollback()
            raise
        # Outside the try: a COMMIT that fails has already ended the transaction
        # in DuckDB, so there is nothing to roll back.
        self._run(COMMIT)

    # --- LakeGateway --------------------------------------------------------

    @property
    def catalog_name(self) -> str:
        return self._renderer.catalog_name

    def create_schema_if_not_exists(self, schema: Identifier) -> None:
        self._run(self._renderer.create_schema_if_not_exists(schema))

    def drop_schema_cascade(self, schema: Identifier) -> None:
        # DROP SCHEMA names its schema in two parts, "lake"."s", and DuckDB 2.0
        # reads that as either catalog lake's schema s or schema lake's entry s
        # of the default catalog: once a schema named like the catalog alias
        # exists, it refuses the statement as ambiguous. From the home catalog,
        # which has no such schema, "lake" can only mean the catalog.
        self._run(use_catalog(HOME_CATALOG))
        try:
            self._run(self._renderer.drop_schema_cascade(schema))
        finally:
            self._run(use_catalog(self._renderer.catalog_name))

    def table_exists(self, table: QualifiedTable) -> bool:
        with self._guarded():
            rows = self._run(
                DdlRenderer.TABLE_EXISTS_QUERY,
                [self._renderer.catalog_name, table.schema.name, table.table.name],
            ).fetchall()
        return any(
            same_identifier(schema, table.schema.name) and same_identifier(name, table.table.name)
            for schema, name in rows
        )

    def columns(self, table: QualifiedTable) -> list[LiveColumn]:
        with self._guarded():
            rows = self._run(
                DdlRenderer.COLUMNS_QUERY,
                [self._renderer.catalog_name, table.schema.name, table.table.name],
            ).fetchall()
        return [
            LiveColumn(name=name, nullable=bool(nullable), data_type=data_type)
            for schema, table_name, name, nullable, data_type in rows
            if same_identifier(schema, table.schema.name)
            and same_identifier(table_name, table.table.name)
        ]

    def has_rows(self, table: QualifiedTable) -> bool:
        with self._guarded(conflicts=False):
            return bool(self._run(self._renderer.has_rows(table)).fetchall())

    def drop_table_if_exists(self, table: QualifiedTable) -> None:
        self._run(self._renderer.drop_table_if_exists(table))

    def create_table(
        self,
        table: QualifiedTable,
        columns: Sequence[ColumnDefinition],
        *,
        if_not_exists: bool = False,
    ) -> None:
        self._run(self._renderer.create_table(table, columns, if_not_exists=if_not_exists))

    def create_empty_table_as(self, table: QualifiedTable, select_sql: str) -> None:
        self._run(self._renderer.create_empty_table_as(table, select_sql))

    def create_empty_like(self, target: QualifiedTable, source: QualifiedTable) -> None:
        self._run(self._renderer.create_empty_like(target, source))

    def apply_layout(self, table: QualifiedTable, layout: TableLayout) -> None:
        if layout.partition_keys:
            logger.info("partitioning %s.%s", table.schema.name, table.table.name)
            self._run(self._renderer.set_partitioned_by(table, layout.partition_keys))
        if layout.sort_keys:
            logger.info("sorting %s.%s", table.schema.name, table.table.name)
            self._run(self._renderer.set_sorted_by(table, layout.sort_keys))

    def explain_read(self, sql: str) -> None:
        # EXPLAIN binds without scanning; the transaction is read-only (a backstop,
        # as in the postgres adapter) and always rolled back.
        self._run(BEGIN_READ_ONLY)
        try:
            self._run(self._renderer.explain_read(sql))
        finally:
            self._rollback()

    def fetch_arrow(self, sql: str) -> "pa.Table":
        # A read: a TransactionException keeps its type instead of meaning "retry".
        # Through a relation, not execute(): DuckDB 2.0 copies the rows once more
        # to give a DB-API result as Arrow, and warns on every such fetch.
        with self._guarded(conflicts=False):
            return self._con.sql(sql).to_arrow_table()

    def delete_all(self, table: QualifiedTable) -> None:
        self._run(self._renderer.delete_all(table))

    def insert_arrow(self, table: QualifiedTable, data: "pa.Table") -> None:
        view = f"__continuo_load_{uuid.uuid4().hex}"
        with self._guarded():
            self._con.register(view, data)
        try:
            self._run(self._renderer.insert_select(table, data.schema.names, view))
        finally:
            with contextlib.suppress(duckdb.Error):
                self._con.unregister(view)

    def merge_arrow(self, table: QualifiedTable, data: "pa.Table", key: Sequence[str]) -> None:
        view = f"__continuo_merge_{uuid.uuid4().hex}"
        with self._guarded():
            self._con.register(view, data)
        try:
            self._run(self._renderer.merge_from(table, data.schema.names, key, view))
        finally:
            with contextlib.suppress(duckdb.Error):
                self._con.unregister(view)

    def views(self) -> list[ViewDefinition]:
        with self._guarded(conflicts=False):
            rows = self._raw(DdlRenderer.VIEWS_QUERY, [self._renderer.catalog_name]).fetchall()
        return [ViewDefinition(schema, name, sql or "") for schema, name, sql in rows]

    def drop_view(self, view: QualifiedTable) -> None:
        self._run(self._renderer.drop_view(view))

    def close(self) -> None:
        try:
            self._con.close()
        finally:
            if self._passfile:
                self._passfile.close()
