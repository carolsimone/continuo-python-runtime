"""The warehouse use cases: one class for both roles the port serves.

Validation DDL and Python node data-plane I/O share one connection, so they are
one implementation, as in the postgres and trino adapters. The class depends only on the LakeGateway port; ``required_env`` and
``from_env`` stay abstract and are supplied by the composition root
(``continuo_duckdb_adapter.adapter.DuckDBAdapter``).
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AppendCapable,
    Dependent,
    Dependents,
    DependentsRemoval,
    LiveColumn,
    QueryColumn,
    TypeComparison,
    UpsertCapable,
    WarehouseAdapter,
)
from continuo_engine_contract.sql import ensure_single_read  # type: ignore[import-untyped]
from continuo_engine_contract.views import (  # type: ignore[import-untyped]
    ViewDefinition,
    dependent_views,
    ensure_view_queries,
    views_to_create_again,
)

from continuo_duckdb_adapter.domain.columns import ColumnDefinition, column_types
from continuo_duckdb_adapter.domain.identifiers import Identifier, QualifiedTable
from continuo_duckdb_adapter.domain.layout import TableLayout
from continuo_duckdb_adapter.application.ports import LakeConflictError, LakeGateway

if TYPE_CHECKING:  # pragma: no cover
    import pyarrow as pa  # type: ignore[import-untyped]

logger = logging.getLogger("continuo_duckdb_adapter")

# DuckLake has no advisory lock. Parallel validation nodes race on creation and
# the loser fails its COMMIT with a snapshot conflict; the retry then finds the
# object exists. Bounded so a genuine, persistent conflict still surfaces.
_CONFLICT_ATTEMPTS = 5
_CONFLICT_BACKOFF_SECONDS = 0.05

# The schema DuckDB looks a name up in when the view's own schema has no such
# relation, and the schema a ``<catalog>.<name>`` reference means.
_FALLBACK_SCHEMA = "main"


def _bare_read(sql: str) -> str:
    """*sql* without surrounding whitespace or one trailing terminator."""
    return sql.strip().rstrip(";").strip()


def _columns(raw: list[dict]) -> list[ColumnDefinition]:
    return [ColumnDefinition.from_mapping(entry) for entry in raw]


class LakeWarehouse(WarehouseAdapter, AppendCapable, UpsertCapable, TypeComparison, DependentsRemoval):
    """WarehouseAdapter implemented over a LakeGateway."""

    drop_semantics = "late_binding"
    # DuckDB reads VARCHAR(3) as VARCHAR, so a cast keeps the whole text.
    cast_cuts_text = False

    def __init__(
        self, gateway: LakeGateway, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._gateway = gateway
        self._sleep = sleep

    def _retrying(self, operation: Callable[[], None]) -> None:
        for attempt in range(1, _CONFLICT_ATTEMPTS + 1):
            try:
                operation()
                return
            except LakeConflictError:
                if attempt == _CONFLICT_ATTEMPTS:
                    raise
                logger.info("concurrent change conflicted (attempt %d); retrying", attempt)
                self._sleep(_CONFLICT_BACKOFF_SECONDS * attempt)

    # --- Schema lifecycle ---------------------------------------------------

    def ensure_schema(self, schema: str) -> None:
        """Idempotently create *schema*; safe under concurrent callers."""
        target = Identifier(schema)
        logger.info("ensuring schema %s exists", schema)
        self._retrying(lambda: self._gateway.create_schema_if_not_exists(target))

    def drop_schema(self, schema: str) -> None:
        """Idempotently drop *schema* and everything in it; no-op if absent."""
        logger.info("dropping candidate schema %s", schema)
        self._gateway.drop_schema_cascade(Identifier(schema))

    # --- Validation builds --------------------------------------------------

    def build_empty_from_sql(self, schema: str, table: str, compiled_sql: str) -> None:
        """Create ``schema.table`` empty, shaped by the compiled SELECT.

        The parse gate runs first: DuckDB executes every ``;``-separated
        statement handed to it, so a stacked statement would run for real.
        """
        ensure_single_read(compiled_sql, dialect="duckdb")
        inner = _bare_read(compiled_sql)
        target = QualifiedTable.of(schema, table)
        with self._gateway.transaction():
            self._gateway.drop_table_if_exists(target)
            self._gateway.create_empty_table_as(target, inner)

    def build_empty_from_prod(self, candidate_schema: str, prod_schema: str, table: str) -> None:
        """Create ``candidate_schema.table`` empty, shaped like ``prod_schema.table``."""
        target = QualifiedTable.of(candidate_schema, table)
        source = QualifiedTable.of(prod_schema, table)
        with self._gateway.transaction():
            self._gateway.drop_table_if_exists(target)
            self._gateway.create_empty_like(target, source)

    def build_empty_from_columns(
        self, schema: str, table: str, columns: list[dict], config: dict
    ) -> None:
        """Create ``schema.table`` empty from declared typed columns (drop-then-create).

        Types and layout are validated before the first statement; the rebuild is
        one transaction, so a failure leaves the prior table in place.
        """
        defs = _columns(columns)
        layout = TableLayout.from_config(config, column_types(defs))
        target = QualifiedTable.of(schema, table)
        with self._gateway.transaction():
            self._gateway.drop_table_if_exists(target)
            self._create(target, defs, layout)

    def _create(
        self, target: QualifiedTable, defs: list[ColumnDefinition], layout: TableLayout
    ) -> None:
        """Create *target* empty with its layout, inside the caller's transaction."""
        self._gateway.create_table(target, defs)
        if not layout.is_empty:
            self._gateway.apply_layout(target, layout)

    def check_binds(self, sql: str) -> None:
        """Verify *sql* binds against current schema state; scans no data.

        The parse gate runs first: DuckDB executes every ``;``-separated
        statement handed to it, so a stacked statement would run for real.
        """
        ensure_single_read(sql, dialect="duckdb")
        inner = _bare_read(sql)
        logger.info("bind-checking read via EXPLAIN")
        self._gateway.explain_read(inner)

    # --- Python-node data plane ---------------------------------------------

    def fetch(self, sql: str) -> "pa.Table":
        """Execute one declared read and return the result as an Arrow table.

        Not re-gated here, matching the postgres adapter: the harness loads the
        contract with ``check_reads=False``, so ``check_binds`` is the gated path
        (single-read parse gate, then a bind check).
        """
        data = self._gateway.fetch_arrow(sql)
        seen: set[str] = set()
        duplicates: set[str] = set()
        for name in data.schema.names:
            if name in seen:
                duplicates.add(name)
            seen.add(name)
        if duplicates:
            raise ValueError(f"duplicate column name(s) in SELECT result: {sorted(duplicates)!r}")
        return data

    @classmethod
    def validate_config(cls, config: dict[str, Any] | None, column_names: list[str]) -> None:
        """Validate *config* against this engine's vocabulary, without connecting.

        The harness calls this right after selecting the node so a malformed
        ``config`` fails in the first second, not after the script has run. It
        only knows column names, so the DATE/TIMESTAMP check for time transforms
        is deferred; ``load`` and ``ensure_table`` run the complete check and
        remain the enforcement point (the harness skips adapters without this method; see
        docs/boundary-contract.md section 13.4).
        """
        TableLayout.from_config(config, {name: None for name in column_names})

    def table_columns(self, schema: str, table: str) -> list[LiveColumn]:
        """Columns of ``schema.table`` as the DuckLake catalog reports them.

        Raises:
            LookupError: If the table does not exist.
        """
        columns = self._gateway.columns(QualifiedTable.of(schema, table))
        if not columns:
            raise LookupError(f"table {schema}.{table} does not exist")
        return columns

    def query_columns(self, sql: str) -> list[QueryColumn]:
        """The columns *sql* gives, with the types :meth:`table_columns` gives a table built from it.

        The parse gate runs first, as in :meth:`check_binds`.
        """
        ensure_single_read(sql, dialect="duckdb")
        return self._gateway.query_columns(sql)

    def changes_in_place(self, old: str, new: str) -> bool:
        """A larger number, with more decimals too, a larger integer, and float to double.

        Only DuckLake's catalog changes: a file written before is read with the new type. DuckLake
        also makes an integer a decimal and a date a timestamp. The answer for those is no: another
        kind of type is another column for a release check, on every engine.
        """
        was, now = self.column_type(old), self.column_type(new)
        return was is not None and now is not None and now.holds(was)

    def is_view(self, schema: str, table: str) -> bool:
        """Whether ``schema.table`` is a view: it has columns, and is no table."""
        relation = QualifiedTable.of(schema, table)
        return not self._gateway.table_exists(relation) and bool(self._gateway.columns(relation))

    def has_rows(self, schema: str, table: str) -> bool:
        """Whether ``schema.table`` holds a row, reading at most one.

        Raises:
            LookupError: If the table does not exist.
        """
        qualified = QualifiedTable.of(schema, table)
        if not self._gateway.table_exists(qualified):
            raise LookupError(f"table {schema}.{table} does not exist")
        return self._gateway.has_rows(qualified)

    def ensure_table(
        self,
        schema: str,
        table: str,
        columns: list[dict[str, Any]],
        *,
        config: dict[str, Any],
        primary_key: Sequence[str] = (),
    ) -> None:
        """Create the table if absent; layout is applied only when this call creates it.

        Validation comes first, so a bad config or type emits no statement. The
        existence check and the create share one transaction; a concurrent
        creator makes one side fail with a conflict, and the retry then finds
        the table and returns.

        *primary_key* is accepted and ignored: DuckLake rejects PRIMARY KEY and
        UNIQUE constraints, so an upsert node's key is guaranteed by ``upsert``
        (the port's duplicate check, then MERGE), not by the table.
        """
        del primary_key
        defs = _columns(columns)
        layout = TableLayout.from_config(config, column_types(defs))
        self.ensure_schema(schema)
        target = QualifiedTable.of(schema, table)
        self._retrying(lambda: self._create_if_absent(target, defs, layout))

    def _create_if_absent(
        self, target: QualifiedTable, defs: list[ColumnDefinition], layout: TableLayout
    ) -> None:
        with self._gateway.transaction():
            if self._gateway.table_exists(target):
                return
            logger.info("creating table %s.%s", target.schema.name, target.table.name)
            self._create(target, defs, layout)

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

        One transaction drops the table that has the name, creates the new one
        with its layout, inserts the rows and creates the *views* below it
        again. Readers keep the old table until the commit, and a load that
        stops leaves nothing behind. A concurrent load of the same table makes
        one side fail with a conflict; it then runs its transaction again.

        DuckLake keeps no dependency between a view and what it reads, so the
        drop deletes no view: one that is not in *views* stays as it is.
        """
        defs = _columns(columns)
        layout = TableLayout.from_config(config, column_types(defs))
        ensure_view_queries(views, dialect="duckdb")
        self.ensure_schema(schema)
        target = QualifiedTable.of(schema, table)
        self._retrying(lambda: self._replace(target, defs, layout, data, views))

    def _replace(
        self,
        target: QualifiedTable,
        defs: list[ColumnDefinition],
        layout: TableLayout,
        data: "pa.Table",
        views: Sequence[ViewDefinition],
    ) -> None:
        with self._gateway.transaction():
            again = self._views_below(target, views) if views else ()
            self._gateway.drop_table_if_exists(target)
            self._create(target, defs, layout)
            if data.num_rows:
                logger.info(
                    "loading %d row(s) into a new table for %s.%s",
                    data.num_rows, target.schema.name, target.table.name,
                )
                self._gateway.insert_arrow(target, data)
            for view in again:
                self._create_view(view)

    def _views_below(
        self, target: QualifiedTable, views: Sequence[ViewDefinition]
    ) -> tuple[ViewDefinition, ...]:
        """The owned *views* that read *target* now, in the order to create them."""
        return tuple(views_to_create_again(
            views,
            self.dependents(target.schema.name, target.table.name).objects,
            catalog=self._gateway.catalog_name,
            dialect="duckdb",
            fold_case=True,
            fallback_schema=_FALLBACK_SCHEMA,
        ))

    def _create_view(self, view: ViewDefinition) -> None:
        logger.info("creating view %s.%s again", view.schema, view.name)
        try:
            self._gateway.create_or_replace_view(
                QualifiedTable.of(view.schema, view.name), view.query
            )
        except LakeConflictError:
            raise
        except Exception as exc:
            raise RuntimeError(f"cannot create the view {view.schema}.{view.name}: {exc}") from exc

    def append(self, schema: str, table: str, data: "pa.Table") -> None:
        """Atomically insert every row of *data*; earlier rows stay (one transaction).

        The insert names *data*'s columns. A 0-row *data* opens no transaction,
        so DuckLake records no snapshot for it.
        """
        if not data.num_rows:
            logger.info("append of 0 rows into %s.%s: nothing to write", schema, table)
            return
        target = QualifiedTable.of(schema, table)
        with self._gateway.transaction():
            logger.info("appending %d row(s) into %s.%s", data.num_rows, schema, table)
            self._gateway.insert_arrow(target, data)

    def _upsert(
        self, schema: str, table: str, data: "pa.Table", primary_key: Sequence[str]
    ) -> None:
        """MERGE *data* into ``schema.table`` on *primary_key*, in one transaction.

        DuckLake's MERGE does not detect a key repeated within *data* (it
        inserts both rows of a new key and keeps the last of an existing one);
        the port's ``upsert`` has already rejected that. A 0-row *data* opens
        no transaction.
        """
        if not data.num_rows:
            logger.info("upsert of 0 rows into %s.%s: nothing to write", schema, table)
            return
        target = QualifiedTable.of(schema, table)
        with self._gateway.transaction():
            logger.info(
                "upserting %d row(s) into %s.%s on (%s)",
                data.num_rows, schema, table, ", ".join(primary_key),
            )
            self._gateway.merge_arrow(target, data, list(primary_key))

    # --- Dependents -----------------------------------------------------------

    def dependents(self, schema: str, table: str) -> Dependents:
        """The views that read ``schema.table``, directly or through other views.

        The lake's views are read from ``duckdb_views()`` and handed to the
        contract's view walk (:func:`continuo_engine_contract.views.dependent_views`),
        which parses each as DuckDB SQL and lists every view that reads the table
        at its depth, with no owner (DuckLake records none). Names resolve the
        way DuckDB binds a view: a bare name in the view's own schema or in
        ``main``, and ``x.name`` as schema ``x`` or as catalog ``x``'s ``main``;
        every candidate counts, so a view can be listed for a same-named table
        it does not read. DuckDB keeps no dependency between a view and what it
        reads, so the listing is ``best_effort``: it misses a view that builds
        its SQL dynamically and a view in another catalog. A missing table or
        schema gives no objects.
        """
        seed = QualifiedTable.of(schema, table)
        return Dependents(
            objects=dependent_views(
                self._gateway.views(),
                catalog=self._gateway.catalog_name,
                schema=seed.schema.name,
                table=seed.table.name,
                dialect="duckdb",
                fallback_schema=_FALLBACK_SCHEMA,
            ),
            completeness="best_effort",
        )

    def _drop_dependent(self, dependent: Dependent) -> None:
        """Drop the view *dependent*; a drop of a view destroys nothing else on DuckLake.

        ``dependents`` lists only views, so any other kind raises ``ValueError``
        before anything is dropped.
        """
        if dependent.kind != "view":
            raise ValueError(
                f"duckdb drops only views, not {dependent.schema}.{dependent.name} "
                f"of kind {dependent.kind!r}"
            )
        logger.info("dropping view %s.%s", dependent.schema, dependent.name)
        self._gateway.drop_view(QualifiedTable.of(dependent.schema, dependent.name))

    def close(self) -> None:
        """Release the underlying connection."""
        self._gateway.close()
