"""The port the use cases need from a DuckLake. Implemented by infrastructure."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

from continuo_engine_contract.port import LiveColumn, QueryColumn  # type: ignore[import-untyped]
from continuo_engine_contract.views import ViewDefinition  # type: ignore[import-untyped]

from continuo_duckdb_adapter.domain.columns import ColumnDefinition
from continuo_duckdb_adapter.domain.identifiers import Identifier, QualifiedTable
from continuo_duckdb_adapter.domain.layout import TableLayout

if TYPE_CHECKING:  # pragma: no cover
    import pyarrow  # type: ignore[import-untyped]


class LakeConflictError(Exception):
    """A concurrent DuckLake transaction won a snapshot conflict; safe to retry."""


class LakeGateway(ABC):
    """Everything the warehouse use cases ask of one DuckLake connection."""

    @property
    @abstractmethod
    def catalog_name(self) -> str:
        """The name the lake is attached under; every table and view lives in it."""

    @abstractmethod
    def transaction(self) -> AbstractContextManager[None]:
        """BEGIN ... COMMIT; ROLLBACK (logged, never masking) if the body raises."""

    @abstractmethod
    def create_schema_if_not_exists(self, schema: Identifier) -> None: ...

    @abstractmethod
    def drop_schema_cascade(self, schema: Identifier) -> None:
        """Drop the schema and everything in it; a no-op when absent."""

    @abstractmethod
    def table_exists(self, table: QualifiedTable) -> bool: ...

    @abstractmethod
    def columns(self, table: QualifiedTable) -> "list[LiveColumn]":
        """Name, nullability and type of every column of *table*, in table order; [] when absent.

        The type is DuckDB's ``data_type`` (``DECIMAL(12,6)``, ``VARCHAR``,
        ``TIMESTAMP WITH TIME ZONE``); DuckDB keeps no ``varchar`` length.
        """

    @abstractmethod
    def has_rows(self, table: QualifiedTable) -> bool:
        """Whether the existing *table* holds a row, reading at most one."""

    @abstractmethod
    def drop_table_if_exists(self, table: QualifiedTable) -> None: ...

    @abstractmethod
    def create_table(
        self,
        table: QualifiedTable,
        columns: Sequence[ColumnDefinition],
        *,
        if_not_exists: bool = False,
    ) -> None: ...

    @abstractmethod
    def create_empty_table_as(self, table: QualifiedTable, select_sql: str) -> None:
        """Create *table* empty, shaped by the SELECT (no terminator, single read)."""

    @abstractmethod
    def create_empty_like(self, target: QualifiedTable, source: QualifiedTable) -> None:
        """Create *target* empty with *source*'s shape."""

    @abstractmethod
    def apply_layout(self, table: QualifiedTable, layout: TableLayout) -> None:
        """Apply partitioning and sort order to an existing table."""

    @abstractmethod
    def explain_read(self, sql: str) -> None:
        """Bind-check one read without scanning data; raise if it does not bind."""

    @abstractmethod
    def query_columns(self, sql: str) -> "list[QueryColumn]":
        """Name and type of every column one read gives, in its order, without scanning data.

        The type is DuckDB's, as :meth:`columns` gives it. Raise ``UnreadableQueryError`` for a
        read that this session cannot bind, and the engine's own error when the lake is gone.
        """

    @abstractmethod
    def fetch_arrow(self, sql: str) -> "pyarrow.Table": ...

    @abstractmethod
    def insert_arrow(self, table: QualifiedTable, data: "pyarrow.Table") -> None:
        """Append *data* in its own column order."""

    @abstractmethod
    def merge_arrow(
        self, table: QualifiedTable, data: "pyarrow.Table", key: Sequence[str]
    ) -> None:
        """Insert *data*'s rows with a new *key*, overwrite rows whose key exists."""

    @abstractmethod
    def views(self) -> "list[ViewDefinition]":
        """Every view of the lake's catalog with its SQL, in schema and name order."""

    @abstractmethod
    def create_or_replace_view(self, view: QualifiedTable, select_sql: str) -> None:
        """Give *view* the SELECT as its definition (no terminator, single read); it need not exist."""

    @abstractmethod
    def drop_view(self, view: QualifiedTable) -> None:
        """Drop the view *view*; raise if it does not exist."""

    @abstractmethod
    def close(self) -> None: ...
