"""The warehouse-engine adapter port, its opt-in write capabilities, and discovery.

One port covers both roles an engine plays in Continuo:

* **validation DDL** — a release check builds each node as an EMPTY table in the
  candidate schema and bind-checks its compiled SQL (``ensure_schema``,
  ``drop_schema``, ``build_empty_from_sql``, ``build_empty_from_columns``,
  ``build_empty_from_prod``, ``check_binds``);
* **Python node data-plane I/O** — the runtime harness reads declared inputs and
  writes a node's result (``fetch``, ``load``, ``ensure_table``).

A ``replace`` node's table is built from its contract on every run, by ``load``;
``ensure_table`` creates the table of a node that keeps its rows, once.

Writing modes beyond replace are opt-in capabilities an adapter declares by
inheritance (``TableIntrospection``, ``AppendCapable``, ``UpsertCapable``): an
adapter that declares none still runs every ``replace`` node, and one that
declares a capability must implement all of it to be instantiated.
``DependentsIntrospection`` is a further opt-in capability: it lists the objects
a drop of a table would destroy or leave reading a missing table.
``DependentsRemoval`` extends it for a ``late_binding`` engine: it drops the
listed objects an operator acknowledged, which such an engine's drop leaves.
``TypeComparison`` tells which columns a query gives, whether the values of one
type fit in a column of another, and which type an existing column can be given
without writing its rows again: through it a release check compares a dbt
model's SQL with the model's enforced dbt contract, and the table a release
would create with the one production has.

Every adapter also declares ``drop_semantics``: what dropping a table does to
the objects that read it. It decides the rules continuo applies to a seed's
full refresh: a drop that destroys the dependents (``cascade``), or one that leaves them reading
a missing table (``late_binding``).

Both roles are served by the same connection to the same warehouse, so they are
one implementation per engine rather than two. Engine packages register a single
``continuo_engine.adapters`` entry point; each image installs exactly one, so
discovery — not configuration — selects the adapter.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, ClassVar, Literal

from continuo_engine_contract.keys import ensure_unique_key
from continuo_engine_contract.sizes import ColumnType, column_type

ENTRY_POINT_GROUP = "continuo_engine.adapters"

DropSemantics = Literal["cascade", "late_binding"]
DROP_SEMANTICS: frozenset[str] = frozenset({"cascade", "late_binding"})

# How far a dependents listing can be trusted: ``exact`` lists every object a
# drop would affect, ``best_effort`` may miss some the engine cannot report.
COMPLETENESS: frozenset[str] = frozenset({"exact", "best_effort"})

DEPENDENT_KINDS: frozenset[str] = frozenset({
    "view", "materialized_view", "table", "function", "procedure",
    "constraint", "policy", "rule", "other",
})

if TYPE_CHECKING:  # pragma: no cover
    import pyarrow  # type: ignore[import-untyped]

    from continuo_engine_contract.views import ViewDefinition


class AdapterDiscoveryError(Exception):
    """Installed adapter plugins do not resolve to exactly one usable engine."""


class WarehouseAdapter(ABC):
    """Port for everything Continuo asks of one warehouse engine.

    stdout is a parsed channel: the caller prints one sentinel-framed result
    block (see ``result.py``) as its last stdout line. Adapters must log
    diagnostics via the stdlib ``logging`` module (captured from the pod log)
    rather than printing them, must never write to stdout, and must never emit
    the ``===CONTINUO_VALIDATION_RESULT_BEGIN/END===`` marker strings
    themselves.

    ``drop_semantics`` is declared by every concrete adapter (there is no
    default): ``"cascade"`` when dropping a table also destroys the objects that
    read it, ``"late_binding"`` when they survive and fail on their next read.
    """

    drop_semantics: ClassVar[DropSemantics]

    @classmethod
    @abstractmethod
    def required_env(cls) -> list[str]:
        """Names of env vars that must be non-empty before connecting."""

    @classmethod
    @abstractmethod
    def from_env(cls) -> "WarehouseAdapter":
        """Construct a connected adapter from environment variables.

        A warehouse that refuses connections for the first few seconds does not
        fail it: a Job pod's first connections can be refused until the
        cluster's NetworkPolicy engine has admitted the pod. A connection that
        timed out is not waited out again. ``StartupConformance`` in
        ``continuo_engine_contract.testing.conformance`` checks this against the
        real engine.
        """

    @abstractmethod
    def ensure_schema(self, schema: str) -> None:
        """Idempotently create *schema*; safe under concurrent callers."""

    @abstractmethod
    def drop_schema(self, schema: str) -> None:
        """Idempotently drop *schema* and everything in it; no-op if absent.

        Symmetric teardown for :meth:`ensure_schema`. The executor schedules this
        as a one-shot engine-image op once a validation reaches its terminal result,
        so the control plane never connects to the warehouse itself. *schema* is
        opaque and mapped to the engine's own dialect.
        """

    @abstractmethod
    def build_empty_from_sql(self, schema: str, table: str, compiled_sql: str) -> None:
        """Create ``schema.table`` empty, shaped by the compiled SELECT.

        *compiled_sql* is the text a team wrote, so it can end in a ``--``
        comment: whatever an implementation puts after it starts on a new line.
        """

    @abstractmethod
    def build_empty_from_prod(self, candidate_schema: str, prod_schema: str, table: str) -> None:
        """Create ``candidate_schema.table`` empty, shaped like ``prod_schema.table``."""

    @abstractmethod
    def build_empty_from_columns(
        self, schema: str, table: str, columns: list[dict], config: dict
    ) -> None:
        """Create ``schema.table`` empty from declared typed columns.

        Rebuild semantics (drop-then-create), matching the other build ops.
        Each column dict carries ``name`` (an identifier — implementations
        MUST quote it with their engine's identifier escaping, never
        interpolate it raw), ``type`` (a string from the contract's type
        grammar — see :mod:`continuo_engine_contract.types`;
        implementations MUST validate before interpolating into DDL), and
        optional ``nullable`` (default True). Bare typed CREATE TABLE is
        engine-portable by design — no dialect families.

        *config* is the node's physical-layout block — indexes, sort keys,
        partitioning — written in THIS engine's own vocabulary and applied to
        the created table (postgres: ``indexes``; trino: ``partitioning``,
        ``sorted_by``, ``format``, ``format_version``). It is deliberately not
        engine-namespaced, so implementations MUST fail closed on any key they
        do not recognize: call
        :func:`continuo_engine_contract.config.ensure_known_keys` with
        this engine's known-key set, and validate every value, BEFORE emitting
        any DDL — a malformed config must never leave a half-built table
        behind. Identifiers and property values taken from *config* MUST be
        escaped or allowlisted before interpolation, exactly as the column
        path already does. An empty *config* MUST emit the same bare
        ``CREATE TABLE`` as contract 0.4.0 — no trailing clause, no property
        list, no index statements.
        """

    @abstractmethod
    def check_binds(self, sql: str) -> None:
        """Verify *sql* binds against the current schema state without scanning data.

        EXPLAIN/prepare-class mechanism per engine. Raises on missing
        tables/columns or type errors; returns None when the query binds.

        A read that ends in a ``;`` is taken only where :meth:`fetch` takes it,
        so a read that binds here also runs there.

        *sql* is a single read query, and implementations MUST establish that
        by calling :func:`continuo_engine_contract.sql.ensure_single_read`
        with their engine's dialect **before** building anything to send.
        Wrapping the read in a subquery is not a substitute: a read that closes
        the wrap's own parenthesis and reopens it after an injected statement
        leaves the wrap balanced, and a driver that batches ``;``-separated
        statements then executes the injected statement for real.
        """

    @abstractmethod
    def fetch(self, sql: str) -> "pyarrow.Table":
        """Execute one declared read and return the result as Arrow."""

    @abstractmethod
    def ensure_table(
        self,
        schema: str,
        table: str,
        columns: list[dict],
        *,
        config: dict,
        primary_key: Sequence[str] = (),
    ) -> None:
        """CREATE TABLE IF NOT EXISTS with the typed DDL compiled from columns.

        Each column dict carries ``name`` (an identifier — implementations
        MUST quote it with their engine's identifier escaping, never
        interpolate it raw), ``type`` (a string from the contract's type
        grammar — see :mod:`continuo_engine_contract.types`;
        implementations MUST validate before interpolating into DDL), and
        ``nullable`` (bool).

        *config* is the node's physical-layout block in this engine's own
        vocabulary (e.g. ``indexes``), applied when the table is created;
        callers pass ``{}`` for none. It is keyword-only: the harness passes
        it as ``config=`` unconditionally, and a positional-friendly
        signature would let a caller regress to positional passing unnoticed.
        Implementations MUST fail closed on any config key they do not
        recognize, and MUST validate config values before interpolating
        anything into DDL — the same discipline
        :meth:`build_empty_from_columns` follows.

        *primary_key* names an upsert node's key columns, spelled exactly as in
        *columns*. The harness passes it only for ``upsert`` nodes, so an
        adapter that is not :class:`UpsertCapable` never receives it. An engine
        that can enforce a key declares it on the table it creates (postgres:
        ``PRIMARY KEY``); an engine without constraints ignores it. Like
        *config*, it applies only when this call creates the table.
        """

    @abstractmethod
    def load(
        self,
        schema: str,
        table: str,
        data: "pyarrow.Table",
        *,
        columns: list[dict],
        config: dict,
        views: "Sequence[ViewDefinition]" = (),
    ) -> None:
        """Build ``schema.table`` from *columns* and *config*, holding exactly *data*'s rows.

        The table that has the name now is never changed, only replaced: the
        new table is created from the contract, filled with every row, and only
        then given the name, so its columns, types, sizes, required columns and
        layout are always those of an empty table built from the same contract.
        The schema and the table need not exist.

        *columns* and *config* are the node's, as :meth:`ensure_table` takes
        them, and are validated the same way before anything is sent. The insert
        names *data*'s columns, so their order need not match. A 0-row *data*
        leaves an empty table.

        A load that fails before the new table has the name leaves the old
        table, its rows and the views on it as they were, and what it leaves
        behind is removed by the next load. An engine that needs two statements
        to swap the tables (trino: two renames) can be killed between them,
        with no table of that name left; its next load puts the old one back
        first. An engine with multi-statement
        transactions swaps the tables, drops the old one and creates the views
        in one of them, so a reader sees the old table or the new one, never an
        error, an empty table or part of the rows.

        *views* are the owned views: the ones the caller manages, each with the
        SQL to create it from (one read query; see
        :func:`continuo_engine_contract.views.ensure_view_queries`), in any
        order. An owned view that is below the table now, directly or through
        other views, is created again from that SQL and so shows the new
        columns; one that is not is ignored
        (:func:`continuo_engine_contract.views.views_to_create_again`). An owned
        view that cannot be created fails the load, and the error names it.

        On a ``cascade`` engine every other object that reads the table is
        deleted with the old table, and the load logs the kind, schema, name
        and owner of each one. Two kinds stay: what the adapter can create
        again by itself (postgres: a policy of another table), and what loses
        only a column (postgres: a table with a column of this table's row
        type), which the load logs. On a ``late_binding`` engine nothing is deleted.
        Where the engine keeps rights on a table or view itself (postgres:
        grants, column grants, row-level security), the new table and the owned
        views get those of the old ones; when one cannot be carried over, the
        load fails and the old table stays.
        """

    @abstractmethod
    def close(self) -> None:
        """Release the underlying connection."""


@dataclass(frozen=True)
class LiveColumn:
    """One column of an existing table, as the engine reports it.

    ``data_type`` is the column's type as the engine names it in its own
    catalog, with its length, precision and scale when it has them
    (``character varying(3)``, ``decimal(10,2)``, ``timestamp(6) with time
    zone``). The runtime reads it engine-neutrally
    (``continuo_python_runtime.validation.seed_values``), so an adapter reports
    the engine's own name and never translates it.
    """

    name: str
    nullable: bool
    data_type: str


class TableIntrospection(ABC):
    """Reads the shape of an existing table, and whether it holds rows.

    The base of every write capability: before an append or upsert the
    harness compares the live table with the node's declared columns. A
    release check's seed check reads a changed seed's candidate table through
    it: that the table holds no row, and each column's type.
    """

    @abstractmethod
    def table_columns(self, schema: str, table: str) -> list[LiveColumn]:
        """Columns of an existing table. Raises if the table does not exist.

        Raises ``LookupError`` naming ``schema.table`` when it does not exist.
        Column order is not part of the contract; callers compare by name.
        """

    @abstractmethod
    def has_rows(self, schema: str, table: str) -> bool:
        """Whether the existing table holds at least one row; reads at most one.

        Raises ``LookupError`` naming ``schema.table`` when it does not exist.
        """


@dataclass(frozen=True)
class QueryColumn:
    """One column a query gives; ``data_type`` is the engine's own name, as :class:`LiveColumn`'s is."""

    name: str
    data_type: str


class UnreadableQueryError(Exception):
    """The warehouse answers that this session cannot read a query, which another session may read.

    The query names a table, a function or a file that this session does not know or may not
    read, or it needs a setting that this session does not have.
    """


RelationKind = Literal["table", "view", "materialized_view"]
"""What a name of the warehouse is, as :meth:`TypeComparison.relation_kind` says it."""


class TypeComparison(TableIntrospection):
    """Compares the columns of a query and of tables: their types, their sizes, and what a change of them needs.

    dbt creates the table of a model with an enforced dbt contract with the types it declares,
    then loads the rows of the model's SQL into it. A release check builds that table with no
    row, so it asks the adapter whether a row could be too large. And an incremental table, one
    that keeps its rows from run to run, keeps its old columns and types too when the node's code
    changes, so the check asks what production's table needs before it takes the new rows.
    Declare it by inheritance. An adapter answers three questions:

    * Which columns, types and sizes does this SQL give? :meth:`query_columns`.
    * Does every value of type A fit in type B? :meth:`column_type` reads each engine name, and
      one rule holds for every engine (:mod:`continuo_engine_contract.sizes`): ``a.fit_in(b)``
      for the values of a query, ``b.holds(a)`` for the columns of two tables.
    * What happens to a text that is too long when it is cast? ``cast_cuts_text``: the check
      warns a team against a cast only where a cast loses a part of the text.

    It may answer two more. Without the first no column changes in place, and without the second
    the check takes each name for a table:

    * Which columns of this table can get their new type in place? :meth:`changes_in_place`,
      through :meth:`_changes_in_place` when the types alone decide it.
    * Is this a table, a view or a materialized view? :meth:`relation_kind`.
    """

    cast_cuts_text: ClassVar[bool]
    """Whether a cast of a text to a shorter size cuts it, without an error."""

    @abstractmethod
    def query_columns(self, sql: str) -> list[QueryColumn]:
        """The columns *sql* gives, in their order, without reading a row.

        *sql* is a single read query, established as in :meth:`WarehouseAdapter.check_binds`,
        and may end in a comment. No ``;`` ends it. Each type has the size it has in the query
        (``character varying(50)``, ``decimal(38, 2)``). A table built from the query has the same
        types, except that a table format which keeps no text size, as Iceberg does, drops it.

        Raises:
            UnreadableQueryError: If the warehouse answers that this session cannot read *sql*.
                Every other failure, such as a lost connection or a timeout, says nothing of
                *sql* and keeps the driver's own error. The adapter stays usable after either,
                as far as the connection does.
        """

    def column_type(self, data_type: str) -> ColumnType | None:
        """The type the engine calls *data_type*; None for one that is not compared.

        Reads the names Postgres, Trino and DuckDB use. An adapter whose engine names a type
        otherwise, or gives one of these names to another type, overrides it. ``str()`` of the
        type is a name the engine takes too.
        """
        return column_type(data_type)

    def changes_in_place(self, schema: str, table: str, changes: Mapping[str, tuple[str, str]]) -> set[str]:
        """The columns of ``schema.table`` that get their new type with no row written again.

        *changes* holds the type of each column and its new one, both in the engine's own names,
        as :meth:`table_columns` gives them. A column in the answer is a promise:
        ``ALTER TABLE ... ALTER COLUMN ... SET DATA TYPE`` with ``str(column_type(new))`` works
        while nothing else, such as a view, reads the column. It leaves every value as it is, and
        every query that filters or joins on the column still finds each row by its value. To
        leave a column out is always safe: continuo then needs a new table with all the rows.

        This default asks :meth:`_changes_in_place` for each column. An adapter overrides it when
        something of the table itself decides too.
        """
        return {name for name, (old, new) in changes.items() if self._is_changed_in_place(old, new)}

    def _is_changed_in_place(self, old: str, new: str) -> bool:
        was, now = self.column_type(old), self.column_type(new)
        return was is not None and now is not None and now.holds(was) and self._changes_in_place(was, now)

    def _changes_in_place(self, old: ColumnType, new: ColumnType) -> bool:
        """Whether a column of type *old* gets the type *new* in place, as :meth:`changes_in_place` promises it.

        Asked only for two types of one kind where *new* holds every value of *old*. No, which is
        this default, is always a safe answer.
        """
        return False

    def relation_kind(self, schema: str, table: str) -> RelationKind:
        """What ``schema.table`` is, for a name that :meth:`table_columns` answers for.

        A model that was a view until now has one in production. dbt drops it when the model
        becomes incremental, so a release check lists no change of it. And no column of a view or
        of a materialized view changes in place. With this default, ``"table"``, the check takes
        each for a table.
        """
        return "table"


class AppendCapable(TableIntrospection):
    """An engine that can add rows to a table and keep the rows already there.

    Declare it by inheritance, e.g. ``class MyAdapter(WarehouseAdapter,
    AppendCapable)``; the harness runs a ``mode_type: append`` node only on an
    adapter that is an instance of this class.
    """

    @abstractmethod
    def append(self, schema: str, table: str, data: "pyarrow.Table") -> None:
        """Atomically insert every row of data. All rows or none.

        The insert names *data*'s columns, so their order need not match the
        table's. A 0-row *data* writes nothing.
        """


class UpsertCapable(TableIntrospection):
    """An engine that can insert new keys and overwrite existing ones in one write.

    Declare it by inheritance. :meth:`upsert` is a template method: the key
    invariant is checked here, once for every engine, and the rows then go to
    the engine's :meth:`_upsert`.
    """

    def upsert(
        self, schema: str, table: str, data: "pyarrow.Table", primary_key: Sequence[str]
    ) -> None:
        """Atomically insert rows with a new key and overwrite rows whose key exists.

        Rows whose key is not in data are untouched. *primary_key* names
        columns of *data* exactly as spelled there.

        Raises:
            DuplicateKeyError: If *data* repeats a key; nothing is written.
        """
        ensure_unique_key(data, primary_key)
        self._upsert(schema, table, data, primary_key)

    @abstractmethod
    def _upsert(
        self, schema: str, table: str, data: "pyarrow.Table", primary_key: Sequence[str]
    ) -> None:
        """Engine-specific write. Keys in data are already unique.

        All rows or none; a 0-row *data* writes nothing. When every column is
        in the key there is nothing to overwrite: insert only the new keys.
        """


@dataclass(frozen=True)
class Dependent:
    """One object that reads a table: *schema*.*name* of *kind*, *owner* its engine owner.

    *depth* is 1 for an object that reads the table directly, 2 for one that
    reads a depth-1 object, and so on.
    """

    schema: str
    name: str
    kind: str
    owner: str
    depth: int


@dataclass(frozen=True)
class Dependents:
    """The objects a drop would affect, with how far the listing can be trusted.

    *kind* values come from ``DEPENDENT_KINDS`` and *completeness* from
    ``COMPLETENESS``.
    """

    objects: tuple[Dependent, ...]
    completeness: str


class DependentsIntrospection(ABC):
    """Lists the objects that read a table.

    Declare it by inheritance, e.g. ``class MyAdapter(WarehouseAdapter,
    DependentsIntrospection)``.
    """

    @abstractmethod
    def dependents(self, schema: str, table: str) -> Dependents:
        """Every object a drop of ``schema.table`` would destroy or leave reading a missing table.

        Only objects that read exactly this table are listed, never one that
        reads a table whose name merely starts with it. A missing table or
        schema gives no objects and never raises.
        """


@dataclass(frozen=True)
class FailedDrop:
    """A dependent whose drop raised *error*."""

    dependent: Dependent
    error: Exception


@dataclass(frozen=True)
class DroppedDependents:
    """What :meth:`DependentsRemoval.drop_dependents` did with the objects it was asked to drop.

    *dropped* holds the objects it dropped, in the order dropped (deepest
    first); *failed* the ones whose drop raised, in the order tried; *skipped*
    each requested entry the listing did not tie to the table, as it was given.
    """

    dropped: tuple[Dependent, ...]
    failed: tuple[FailedDrop, ...]
    skipped: tuple[str, ...]


class DependentsRemoval(DependentsIntrospection):
    """Drops the objects that read a table, on an engine whose drop of the table leaves them.

    Declare it by inheritance on a ``late_binding`` adapter, e.g. ``class
    MyAdapter(WarehouseAdapter, DependentsRemoval)``: a ``cascade`` engine's
    ``DROP ... CASCADE`` already removes them. :meth:`drop_dependents` is a
    template method: the rule that only an object the listing ties to the table
    is ever dropped is applied here, once for every engine, and each drop then
    goes to the engine's :meth:`_drop_dependent`.
    """

    def drop_dependents(
        self, schema: str, table: str, objects: Sequence[str]
    ) -> DroppedDependents:
        """Drop each of *objects* that ``dependents(schema, table)`` lists, deepest first.

        *objects* are ``"<schema>.<name>"`` entries. An entry matches a listed
        object when, trimmed and in lower case, it equals the object's
        ``<schema>.<name>`` in lower case; an entry given twice counts once.
        The listing is read once, before the first drop, so dropping a view does
        not hide the views on it. An entry the listing does not hold is skipped
        and never dropped. Every matched object is tried: a drop that raises is
        recorded in ``failed`` and the next one is tried. A listing that raises
        propagates and nothing is dropped. Given no entries, nothing is listed.
        """
        wanted: dict[str, str] = {}
        for entry in objects:
            wanted.setdefault(entry.strip().lower(), entry)
        if not wanted:
            return DroppedDependents((), (), ())
        matched: dict[str, Dependent] = {}
        for found in self.dependents(schema, table).objects:
            key = f"{found.schema}.{found.name}".lower()
            if key in wanted:
                matched.setdefault(key, found)
        dropped: list[Dependent] = []
        failed: list[FailedDrop] = []
        for dependent in sorted(matched.values(), key=lambda found: -found.depth):
            try:
                self._drop_dependent(dependent)
            except Exception as exc:
                failed.append(FailedDrop(dependent, exc))
            else:
                dropped.append(dependent)
        skipped = tuple(entry for key, entry in wanted.items() if key not in matched)
        return DroppedDependents(tuple(dropped), tuple(failed), skipped)

    @abstractmethod
    def _drop_dependent(self, dependent: Dependent) -> None:
        """Drop the one object *dependent*, as ``dependents`` listed it.

        Engine-specific. Raises when the object cannot be dropped, including an
        object of a kind this engine does not drop. Drops nothing else.
        """


def discover_adapter() -> tuple[str, type[WarehouseAdapter]]:
    """Return ``(engine_name, adapter_class)`` from the single installed plugin.

    Raises
    ------
    AdapterDiscoveryError
        If zero or multiple adapters are installed, if the entry point fails to
        import, or if it does not resolve to a WarehouseAdapter subclass.
    """
    eps = list(entry_points(group=ENTRY_POINT_GROUP))
    if not eps:
        raise AdapterDiscoveryError(
            f"no engine adapter installed (entry-point group {ENTRY_POINT_GROUP!r} is "
            f"empty); install exactly one engine package"
        )
    if len(eps) > 1:
        names = ", ".join(sorted(ep.name for ep in eps))
        raise AdapterDiscoveryError(
            f"multiple engine adapters installed ({names}); an image must install exactly one"
        )
    ep = eps[0]
    try:
        cls = ep.load()
    except Exception as exc:
        raise AdapterDiscoveryError(f"failed to load adapter entry point {ep.name!r}: {exc}") from exc
    if not (isinstance(cls, type) and issubclass(cls, WarehouseAdapter)):
        raise AdapterDiscoveryError(
            f"entry point {ep.name!r} does not resolve to a WarehouseAdapter subclass"
        )
    return ep.name, cls
