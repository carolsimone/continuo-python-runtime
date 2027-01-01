"""The conformance suite, run against an in-memory reference adapter.

Proves the suite's own cases agree with each other before any engine runs them,
shows a bring-your-own adapter how to use it, and checks with broken adapters
that the suite really catches what it is there for: an empty build that a last
comment breaks, a load that keeps the old columns, a non-atomic append, an upsert that loses rows,
a type that is said to fit where its largest value does not, a change that is said to write no row
again and does.
"""
import contextlib
import dataclasses
import logging
import socket
from decimal import ROUND_HALF_UP, Context, Decimal

import pyarrow as pa
import pytest
import sqlglot
from sqlglot import exp

from continuo_engine_contract.config import ensure_known_keys
from continuo_engine_contract.port import (
    AppendCapable,
    Dependent,
    Dependents,
    DependentsRemoval,
    LiveColumn,
    QueryColumn,
    TypeComparison,
    UnreadableQueryError,
    UpsertCapable,
    WarehouseAdapter,
)
from continuo_engine_contract.queries import timed_query
from continuo_engine_contract.sizes import TypeKind, column_type
from continuo_engine_contract.sql import ensure_single_read
from continuo_engine_contract.testing.conformance import (
    CONTRACT_CHANGES,
    TYPE_CHANGES,
    TYPE_PAIRS,
    AppendConformance,
    CheckBindsConformance,
    DependentsConformance,
    DependentsRemovalConformance,
    EmptyBuildConformance,
    IntrospectionConformance,
    LoadConformance,
    QueryTimingConformance,
    TypeComparisonConformance,
    UpsertConformance,
    canonical,
)
from continuo_engine_contract.types import validate_column_type
from continuo_engine_contract.views import ensure_view_queries, views_to_create_again


class _MemoryWarehouse(WarehouseAdapter, AppendCapable, UpsertCapable, DependentsRemoval):
    """A reference adapter over Python lists: NOT NULL enforced, every write all-or-nothing."""

    drop_semantics = "late_binding"

    def __init__(self):
        self.tables: dict[tuple[str, str], dict] = {}
        # view (schema, name) -> the relations (schema, name) it reads
        self.views: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
        # view (schema, name) -> the columns it had when it was created from its SQL
        self.view_columns: dict[tuple[str, str], list[str]] = {}

    @classmethod
    def required_env(cls):
        return []

    @classmethod
    def from_env(cls):
        return cls()

    def ensure_schema(self, schema):
        ...

    def drop_schema(self, schema):
        for key in [key for key in self.tables if key[0] == schema]:
            del self.tables[key]
        for key in [key for key in self.views if key[0] == schema]:
            del self.views[key]
            self.view_columns.pop(key, None)

    def dependents(self, schema, table):
        """Every view that reads the table directly or through views, once, at its smallest depth."""
        found, frontier, depth = {}, {(schema, table)}, 0
        while frontier:
            depth += 1
            reached = {
                view for view, sources in self.views.items()
                if view not in found and frontier.intersection(sources)
            }
            found.update((view, depth) for view in reached)
            frontier = reached
        return Dependents(
            tuple(Dependent(vs, v, "view", "memory", d) for (vs, v), d in found.items()), "exact"
        )

    def _drop_dependent(self, dependent):
        del self.views[(dependent.schema, dependent.name)]

    def build_empty_from_sql(self, schema, table, compiled_sql):
        """Build from a ``SELECT`` of columns of one table, the only one the suite sends."""
        query = sqlglot.parse_one(compiled_sql, read="postgres")
        ref = query.find(exp.Table)
        source = {column["name"]: column for column in self.tables[(ref.db, ref.name)]["columns"]}
        self.tables[(schema, table)] = {"columns": [dict(source[c.name]) for c in query.selects], "rows": []}

    def build_empty_from_prod(self, candidate_schema, prod_schema, table):
        ...

    def build_empty_from_columns(self, schema, table, columns, config):
        ...

    def check_binds(self, sql):
        ensure_single_read(sql)

    def fetch(self, sql):
        raise AssertionError("the memory adapter is read through read_rows, never fetch")

    def ensure_table(self, schema, table, columns, *, config, primary_key=()):
        self.tables.setdefault(
            (schema, table), {"columns": [dict(c) for c in columns], "rows": []}
        )

    def load(self, schema, table, data, *, columns, config, views=()):
        ensure_known_keys(config, (), "memory")
        for column in columns:
            validate_column_type(column["type"])
        ensure_view_queries(views, dialect="postgres")
        new = {"columns": [dict(c) for c in columns]}
        new["rows"] = self._rows_of(new["columns"], data.to_pylist())
        below = self.dependents(schema, table).objects
        self.tables[(schema, table)] = new
        for view in views_to_create_again(views, below, catalog="memory", dialect="postgres"):
            self.create_view_from(view)

    def columns_of(self, relation):
        """The column names of a table, or the ones a view was created with."""
        if relation in self.view_columns:
            return self.view_columns[relation]
        return [column["name"] for column in self.tables[relation]["columns"]]

    def create_view_from(self, view):
        """Create *view*, a ``SELECT`` of ``*`` or of columns from one relation, with that relation's columns now."""
        query = sqlglot.parse_one(view.sql, read="postgres")
        ref = query.find(exp.Table)
        source = (ref.db, ref.name)
        wanted = self.columns_of(source) if query.is_star else [column.name for column in query.selects]
        missing = set(wanted) - set(self.columns_of(source))
        if missing:
            raise ValueError(f"view {view.schema}.{view.name} reads missing columns {sorted(missing)}")
        self.views[(view.schema, view.name)] = (source,)
        self.view_columns[(view.schema, view.name)] = wanted

    def rows_of(self, relation):
        """The rows of a table, or of the table below a view, with the view's own columns."""
        if relation in self.tables:
            return self.tables[relation]["rows"]
        (source,) = self.views[relation]
        return [{name: row[name] for name in self.view_columns[relation]} for row in self.rows_of(source)]

    def close(self):
        ...

    def table_columns(self, schema, table):
        if (schema, table) not in self.tables:
            raise LookupError(f"table {schema}.{table} does not exist")
        return [
            LiveColumn(c["name"], c.get("nullable", True), c["type"])
            for c in self.tables[(schema, table)]["columns"]
        ]

    def has_rows(self, schema, table):
        if (schema, table) not in self.tables:
            raise LookupError(f"table {schema}.{table} does not exist")
        return bool(self.tables[(schema, table)]["rows"])

    def _rows(self, schema, table, rows):
        return self._rows_of(self.tables[(schema, table)]["columns"], rows)

    def _rows_of(self, columns, rows):
        """*rows* projected onto *columns*; ValueError on a NULL in a NOT NULL column."""
        for row in rows:
            for column in columns:
                if not column.get("nullable", True) and row.get(column["name"]) is None:
                    raise ValueError(f"NOT NULL violated: {column['name']}")
        return [{c["name"]: row.get(c["name"]) for c in columns} for row in rows]

    def append(self, schema, table, data):
        rows = self._rows(schema, table, data.to_pylist())  # validate everything first
        self.tables[(schema, table)]["rows"].extend(rows)

    def _upsert(self, schema, table, data, primary_key):
        rows = self._rows(schema, table, data.to_pylist())
        stored = self.tables[(schema, table)]["rows"]
        index = {tuple(row[k] for k in primary_key): i for i, row in enumerate(stored)}
        for row in rows:
            key = tuple(row[k] for k in primary_key)
            if key in index:
                stored[index[key]] = row
            else:
                index[key] = len(stored)
                stored.append(row)


class _LeakyAppendWarehouse(_MemoryWarehouse):
    """Appends row by row, so a failing row leaves the earlier ones behind."""

    def append(self, schema, table, data):
        for row in data.to_pylist():
            self.tables[(schema, table)]["rows"].extend(self._rows(schema, table, [row]))


class _ReplacingUpsertWarehouse(_MemoryWarehouse):
    """Upserts by replacing the whole table, losing rows whose key is not in the data."""

    def _upsert(self, schema, table, data, primary_key):
        self.tables[(schema, table)]["rows"] = self._rows(schema, table, data.to_pylist())


class _ReadsMemory:
    """Reads the memory adapter's rows directly instead of through fetch."""

    def read_rows(self, adapter, schema, table, names):
        return canonical(tuple(row[name] for name in names) for row in adapter.rows_of((schema, table)))

    def relations_of(self, adapter, schema):
        return sorted(name for owner, name in [*adapter.tables, *adapter.views] if owner == schema)

    def catalog_of(self, adapter, schema):
        return "memory"

    def create_view_from(self, adapter, view):
        adapter.create_view_from(view)

    def create_view(self, adapter, view_schema, view, table_schema, table):
        adapter.views[(view_schema, view)] = ((table_schema, table),)

    def create_union_view(self, adapter, view_schema, view, sources):
        adapter.views[(view_schema, view)] = tuple(sources)


@pytest.fixture
def adapter():
    return _MemoryWarehouse()


@pytest.fixture
def schema(adapter):
    yield "conf"
    adapter.drop_schema("conf")


class TestMemoryEmptyBuild(_ReadsMemory, EmptyBuildConformance):
    pass


class TestMemoryIntrospection(_ReadsMemory, IntrospectionConformance):
    pass


class TestMemoryLoad(_ReadsMemory, LoadConformance):
    pass


class TestMemoryAppend(_ReadsMemory, AppendConformance):
    pass


class TestMemoryUpsert(_ReadsMemory, UpsertConformance):
    pass


class TestMemoryDependents(_ReadsMemory, DependentsConformance):
    pass


class TestMemoryDependentsRemoval(_ReadsMemory, DependentsRemovalConformance):
    pass


class _SizedWarehouse(_MemoryWarehouse, TypeComparison):
    """Answers the suite's reads of one row, and keeps each text and number size, as postgres does."""

    cast_cuts_text = True

    def query_columns(self, sql):
        ensure_single_read(sql)
        query = sqlglot.parse_one(sql)
        ref = query.find(exp.Table)
        if query.find(exp.Anonymous) or (ref and (ref.db, ref.name) not in self.tables):
            raise UnreadableQueryError(f"a name of the query is not known: {sql}")
        return [QueryColumn(c.alias, self.type_of(c.unalias())) for c in query.selects]

    def type_of(self, value):
        """The type of a ``CAST``, or a number with no size for a ``SUM`` of one."""
        if isinstance(value, exp.Sum):
            return "numeric"
        name = value.to.sql() if isinstance(value, exp.Cast) else "INT"
        return "integer" if name == "INT" else name

    def fetch(self, sql):
        query = sqlglot.parse_one(sql)
        ref = query.find(exp.Table)
        row = self.tables[(ref.db, ref.name)]["rows"][0] if ref else {}
        return pa.table({c.alias: [self.value_of(c.unalias(), row)] for c in query.selects})

    def value_of(self, value, row):
        if isinstance(value, exp.Sum):
            value = value.this
        if isinstance(value.this, exp.Cast):
            value.this.replace(exp.Literal.string(str(self.value_of(value.this, row))))
        text = row[value.name] if isinstance(value.this, exp.Column) else value.this.name
        wanted = column_type(self.type_of(value))
        if wanted.kind is TypeKind.INTEGER:
            return int(text)
        if wanted.kind is TypeKind.FLOAT:
            return self.stored(float(text), wanted)
        return Decimal(text) if wanted.kind is TypeKind.NUMBER else text[:wanted.size]

    def build_empty_from_sql(self, schema, table, compiled_sql):
        columns = [{"name": c.name, "type": c.data_type} for c in self.query_columns(compiled_sql)]
        self.tables[(schema, table)] = {"columns": columns, "rows": []}

    def _rows_of(self, columns, rows):
        return [
            {column["name"]: self.stored(row[column["name"]], column_type(column["type"])) for column in columns}
            for row in super()._rows_of(columns, rows)
        ]

    def stored(self, value, held):
        """*value* as a column of type *held* keeps it; ValueError when it is too large."""
        if value is None or held.size is None:
            return value
        if held.kind is TypeKind.NUMBER:
            value = value.quantize(Decimal(1).scaleb(-held.decimals), ROUND_HALF_UP, Context(prec=held.size + 1))
            fits = value.copy_abs() < Decimal(10) ** (held.size - held.decimals)  # abs() rounds to 28 digits
        elif held.kind is TypeKind.FLOAT:
            fits = held.size == 64 or abs(value) < 2.0 ** 128
        else:
            fits = (len(value) if held.kind is TypeKind.TEXT else value.bit_length() + 1) <= held.size
        if not fits:
            raise ValueError(f"{value} is too large for {held}")
        return value

    def relation_kind(self, schema, table):
        return "view" if (schema, table) in self.views else "table"

    def table_columns(self, schema, table):
        if (schema, table) in self.view_columns:
            return [LiveColumn(name, True, "text") for name in self.view_columns[(schema, table)]]
        return super().table_columns(schema, table)

    def _changes_in_place(self, old, new):
        return old.kind in (TypeKind.TEXT, TypeKind.NUMBER) and old.decimals == new.decimals

    def change_type(self, schema, table, column, new):
        """Change the type in the catalog alone where that is enough, else write every row again."""
        new = sqlglot.parse_one(f"CAST(NULL AS {new})").to.sql()  # as build_empty_from_sql names it
        held = self.tables[(schema, table)]
        columns = [{**c, "type": new} if c["name"] == column else c for c in held["columns"]]
        (old,) = (c["type"] for c in held["columns"] if c["name"] == column)
        if not TypeComparison.changes_in_place(self, schema, table, {column: (old, new)}):
            held["rows"] = self._rows_of(columns, held["rows"])
        held["columns"] = columns

    def count_equal(self, schema, table, column, value):
        (wanted,) = self.fetch(f"SELECT {value} AS v").to_pylist()
        return sum(row[column] == wanted["v"] for row in self.tables[(schema, table)]["rows"])


class _RemoteWarehouse(_SizedWarehouse):
    """Asks its server before it answers for a query, as an engine's driver does."""

    def __init__(self, host, port):
        super().__init__()
        self._server = socket.create_connection((host, port), timeout=5)

    def query_columns(self, sql):
        with contextlib.suppress(OSError):
            self._server.sendall(b"ping")
            if self._server.recv(4) == b"pong":
                return super().query_columns(sql)
        raise ConnectionError("the server closed the connection")

    def close(self):
        self._server.close()


class TestMemoryTypeComparison(_ReadsMemory, TypeComparisonConformance):
    def storage_of(self, adapter, schema, table):
        """The list that holds the rows: rows that are written again are in another one."""
        return id(adapter.tables[(schema, table)]["rows"])

    def insert_row(self, adapter, schema, table, select, times=1):
        adapter.append(schema, table, pa.concat_tables([adapter.fetch(select)] * times))

    def change_type(self, adapter, schema, table, column, new):
        adapter.change_type(schema, table, column, new)

    def count_equal(self, adapter, schema, table, column, value):
        return [adapter.count_equal(schema, table, column, value)]

    @pytest.fixture
    def adapter(self):
        return _SizedWarehouse()

    @pytest.fixture
    def adapter_from_env(self):
        return _RemoteWarehouse


class _SizeLosingWarehouse(_SizedWarehouse):
    """Reads every type without its size."""

    def column_type(self, data_type):
        read = super().column_type(data_type)
        return read and dataclasses.replace(read, size=None, decimals=None)


class _WrongRuleWarehouse(_SizedWarehouse):
    """Says that a sum has a size, and a small one."""

    def type_of(self, value):
        return "numeric(5,2)" if isinstance(value, exp.Sum) else super().type_of(value)


@pytest.mark.parametrize(("broken", "pair", "message"), [
    (_SizeLosingWarehouse, "a longer text", "was refused"),
    (_WrongRuleWarehouse, "a sum", "expected Fit.SIZE_UNKNOWN"),
])
def test_the_suite_catches_a_type_that_is_said_to_fit_and_does_not(broken, pair, message):
    case = TestMemoryTypeComparison().test_a_type_fits_in_a_column_when_its_largest_value_does
    with pytest.raises(AssertionError, match=message):
        case(broken(), "conf", TYPE_PAIRS[pair])


def test_the_suite_catches_a_float_that_is_said_to_fit_in_a_shorter_one():
    with pytest.raises(AssertionError, match="expected Fit.TOO_LARGE"):
        TestMemoryTypeComparison().test_a_longer_float_does_not_fit_in_a_shorter_one(_SizeLosingWarehouse(), "conf")


class _YesSayingWarehouse(_SizedWarehouse):
    """Says of every change that it writes no row again."""

    def changes_in_place(self, schema, table, changes):
        return set(changes)


class _NoSayingWarehouse(_SizedWarehouse):
    """Gives the answer that an adapter may always give."""

    def changes_in_place(self, schema, table, changes):
        return set()


def test_the_suite_catches_a_change_that_is_said_to_write_no_row_again_and_does():
    case = TestMemoryTypeComparison().test_a_change_in_place_keeps_the_rows_and_writes_none_again
    caught = set()
    for name, change in TYPE_CHANGES.items():
        case(_NoSayingWarehouse(), "conf", change)
        try:
            case(_YesSayingWarehouse(), "conf", change)
        except AssertionError as exc:
            assert "changes_in_place says yes" in str(exc)
            caught.add(name)
    assert set(TYPE_CHANGES) - caught == {
        "a longer text", "a text that loses its size", "a larger number", "a number of more than 18 digits",
    }


class _RowLosingWarehouse(_SizedWarehouse):
    """Reads the type of a column from the notes it made of the rows, and no change updates those."""

    def change_type(self, schema, table, column, new):
        super().change_type(schema, table, column, new)
        self.changed = (schema, table)

    def count_equal(self, schema, table, column, value):
        if (schema, table) == self.changed:
            raise TypeError("the smallest value of a file is no longer of the column's type")
        return super().count_equal(schema, table, column, value)


def test_the_suite_catches_a_change_in_place_after_which_no_query_finds_a_row_by_the_column():
    case = TestMemoryTypeComparison().test_a_change_in_place_keeps_the_rows_and_writes_none_again
    with pytest.raises(AssertionError, match="no longer finds them by the column"):
        case(_RowLosingWarehouse(), "conf", TYPE_CHANGES["a larger number"])


class _ViewBlindWarehouse(_SizedWarehouse):
    """Takes a view for a table."""

    def relation_kind(self, schema, table):
        return "table"


def test_the_suite_catches_an_adapter_that_takes_a_view_for_a_table():
    with pytest.raises(AssertionError, match="relation_kind says"):
        TestMemoryTypeComparison().test_relation_kind_tells_a_view_from_a_table(_ViewBlindWarehouse(), "conf")


class _StoringWarehouse(_SizedWarehouse):
    """Creates a materialized view too, and calls it *kind*."""

    def __init__(self, kind):
        super().__init__()
        self.kind = kind

    def fetch(self, sql):
        return None if "MATERIALIZED VIEW" in sql else super().fetch(sql)

    def relation_kind(self, schema, table):
        return self.kind if table.endswith("_stored") else super().relation_kind(schema, table)


def test_the_suite_catches_an_adapter_that_takes_a_materialized_view_for_a_view():
    case = TestMemoryTypeComparison().test_relation_kind_takes_no_materialized_view_for_a_view
    for kind in ("materialized_view", "table"):
        case(_StoringWarehouse(kind), "conf")
    with pytest.raises(AssertionError, match="takes a materialized view for a view"):
        case(_StoringWarehouse("view"), "conf")


class _SilentWarehouse(_SizedWarehouse):
    """Answers neither of the two questions an adapter may leave to the port."""

    relation_kind = TypeComparison.relation_kind
    _changes_in_place = TypeComparison._changes_in_place


def test_the_suite_passes_an_adapter_that_leaves_both_questions_to_the_port():
    suite = TestMemoryTypeComparison()
    suite.test_relation_kind_tells_a_view_from_a_table(_SilentWarehouse(), "conf")
    for change in TYPE_CHANGES.values():
        suite.test_a_change_in_place_keeps_the_rows_and_writes_none_again(_SilentWarehouse(), "conf", change)


def test_the_suite_names_an_adapters_tests_that_do_not_say_where_a_table_keeps_its_rows():
    with pytest.raises(NotImplementedError, match="must say where"):
        TypeComparisonConformance().storage_of(_SizedWarehouse(), "conf", "t")


class _RowReadingWarehouse(_SizedWarehouse):
    """Runs the query to learn its columns."""

    def query_columns(self, sql):
        self.fetch(sql)
        return super().query_columns(sql)


def test_the_suite_catches_query_columns_that_reads_a_row():
    with pytest.raises(ValueError, match="invalid literal"):
        TestMemoryTypeComparison().test_query_columns_reads_no_row(_RowReadingWarehouse(), "conf")


class _DriversErrorWarehouse(_SizedWarehouse):
    """Raises the driver's own error for a query it cannot read, as for a lost connection."""

    def query_columns(self, sql):
        try:
            return super().query_columns(sql)
        except UnreadableQueryError as exc:
            raise RuntimeError(str(exc)) from exc


def test_the_suite_catches_an_unreadable_query_that_looks_like_a_lost_connection():
    case = TestMemoryTypeComparison().test_query_columns_tells_a_query_that_only_another_session_can_read
    with pytest.raises(RuntimeError, match="not known"):
        case(_DriversErrorWarehouse(), "conf", "SELECT conf_missing(1) AS {a}")


class _AllUnreadableWarehouse(_RemoteWarehouse):
    """Says of every failure that only another session can read the query."""

    def query_columns(self, sql):
        try:
            return super().query_columns(sql)
        except Exception as exc:
            raise UnreadableQueryError(str(exc)) from exc


def test_the_suite_catches_a_lost_connection_that_looks_like_an_unreadable_query(warehouse_address):
    case = TestMemoryTypeComparison().test_query_columns_keeps_the_drivers_error_when_the_warehouse_is_gone
    with pytest.raises(AssertionError, match="the server closed the connection"):
        case(warehouse_address, _AllUnreadableWarehouse)


class _KeepsTextWarehouse(_SizedWarehouse):
    """Cuts a text in a cast and says that it does not."""

    cast_cuts_text = False


def test_the_suite_catches_a_wrong_answer_about_a_cast():
    case = TestMemoryTypeComparison().test_cast_cuts_text_says_what_a_cast_does_with_a_text_that_is_too_long
    with pytest.raises(AssertionError, match="cuts it"):
        case(_KeepsTextWarehouse(), "conf")


class _TimedWarehouse(_MemoryWarehouse):
    """Answers the suite's plain reads and reports every query it stands for."""

    def _read(self, sql):
        ref = sqlglot.parse_one(sql).find(exp.Table)
        rows = self.tables[(ref.db, ref.name)]["rows"]
        names = [column.name for column in sqlglot.parse_one(sql).selects if isinstance(column, exp.Column)]
        return pa.table({name: [row[name] for row in rows] for name in names})

    def fetch(self, sql):
        with timed_query("SELECT", system="memory") as answer:
            data = self._read(sql)
            answer.rows = data.num_rows
        return data

    def load(self, schema, table, data, **contract):
        with timed_query("INSERT", system="memory", table=f"{schema}.{table}") as answer:
            super().load(schema, table, data, **contract)
            answer.rows = data.num_rows


class TestMemoryQueryTiming(QueryTimingConformance):
    @pytest.fixture
    def adapter(self):
        return _TimedWarehouse()


class TestMemoryCheckBinds(_ReadsMemory, CheckBindsConformance):
    @pytest.fixture
    def adapter(self):
        return _TimedWarehouse()


class _SemicolonCuttingWarehouse(_TimedWarehouse):
    """An engine that refuses a last semicolon, whose adapter cuts it before the bind check."""

    def fetch(self, sql):
        if sql.endswith(";"):
            raise RuntimeError("mismatched input ';'")
        return super().fetch(sql)


def test_the_suite_catches_a_bind_check_that_takes_a_semicolon_the_engine_refuses():
    with pytest.raises(AssertionError):
        CheckBindsConformance().test_check_binds_takes_a_last_semicolon_only_where_fetch_does(
            _SemicolonCuttingWarehouse(), "conf"
        )


class _LazyTimingWarehouse(_TimedWarehouse):
    """Stops the clock before the rows are back, so it reports no row count."""

    def fetch(self, sql):
        with timed_query("SELECT", system="memory"):
            pass
        return self._read(sql)


class _TableLeakingWarehouse(_TimedWarehouse):
    """Reports the read itself as the table."""

    def fetch(self, sql):
        with timed_query("SELECT", system="memory", table=sql) as answer:
            data = self._read(sql)
            answer.rows = data.num_rows
        return data


class _NeverEndingWarehouse(_TimedWarehouse):
    """Reports a read when it is sent, and never when it ends."""

    def __init__(self):
        super().__init__()
        self.open = []  # a timed_query that nothing holds would end as it is collected

    def fetch(self, sql):
        query = timed_query("SELECT", system="memory")
        query.__enter__()
        self.open.append(query)
        return self._read(sql)


@pytest.mark.parametrize("broken,case,message", [
    (_NeverEndingWarehouse, "test_a_read_is_one_select_timed_from_sent_to_last_row_back", "when they ended"),
    (_LazyTimingWarehouse, "test_a_read_is_one_select_timed_from_sent_to_last_row_back", "reported as"),
    (_LazyTimingWarehouse, "test_a_read_that_fails_is_reported_as_failed", "reported as"),
    (_TableLeakingWarehouse, "test_no_report_holds_sql_text", "hold a piece of the SQL"),
])
def test_the_suite_catches_a_query_reported_wrongly(broken, case, message):
    with pytest.raises(AssertionError, match=message):
        getattr(QueryTimingConformance(), case)(broken(), "conf")


class _PrefixMatchingWarehouse(_MemoryWarehouse):
    """Lists a view whose table name merely starts with the one asked."""

    def dependents(self, schema, table):
        return Dependents(tuple(
            Dependent(vs, v, "view", "memory", 1)
            for (vs, v), sources in self.views.items()
            if any(ts == schema and t.startswith(table) for ts, t in sources)
        ), "exact")


class _DirectReadersOnlyWarehouse(_MemoryWarehouse):
    """Lists only the views that read the table directly, all at depth 1."""

    def dependents(self, schema, table):
        return Dependents(tuple(
            Dependent(vs, v, "view", "memory", 1)
            for (vs, v), sources in self.views.items() if (schema, table) in sources
        ), "best_effort")


class _MemoryDependentsCase(_ReadsMemory, DependentsConformance):
    pass


class _NoopDropWarehouse(_MemoryWarehouse):
    """Reports every drop as done and drops nothing."""

    def _drop_dependent(self, dependent):
        pass


class _CascadingDropWarehouse(_MemoryWarehouse):
    """Drops a view together with every view that reads it."""

    def _drop_dependent(self, dependent):
        doomed = {(dependent.schema, dependent.name)}
        while True:
            more = {v for v, sources in self.views.items() if doomed.intersection(sources)} - doomed
            if not more:
                break
            doomed |= more
        for view in doomed:
            self.views.pop(view, None)


class _MemoryRemovalCase(_ReadsMemory, DependentsRemovalConformance):
    pass


class _RowsOnlyLoadWarehouse(_MemoryWarehouse):
    """Replaces the rows inside the columns the table already has."""

    def load(self, schema, table, data, *, columns, config, views=()):
        self.ensure_table(schema, table, columns, config=config)
        self.tables[(schema, table)]["rows"] = self._rows(schema, table, data.to_pylist())


class _EmptyFirstLoadWarehouse(_MemoryWarehouse):
    """Drops the old table before the rows of the new one are known to fit it."""

    def load(self, schema, table, data, **contract):
        self.tables.pop((schema, table), None)
        super().load(schema, table, data, **contract)


class _StageLeavingLoadWarehouse(_MemoryWarehouse):
    """Leaves the table it staged the rows in."""

    def load(self, schema, table, data, **contract):
        super().load(schema, table, data, **contract)
        self.tables[(schema, f"stage_{table}")] = self.tables[(schema, table)]


class _ViewForgettingLoadWarehouse(_MemoryWarehouse):
    """Builds the new table and says nothing about the views it was given."""

    def load(self, schema, table, data, *, columns, config, views=()):
        super().load(schema, table, data, columns=columns, config=config)


class _CascadeWarehouse(_MemoryWarehouse):
    """Deletes the views on the old table with it, as postgres does, and logs each one."""

    drop_semantics = "cascade"

    def load(self, schema, table, data, **contract):
        below = self.dependents(schema, table).objects
        super().load(schema, table, data, **contract)
        for view in below:
            del self.views[(view.schema, view.name)]
            self.log_deleted(view)

    def log_deleted(self, view):
        logging.getLogger("memory").warning("deleted %s %s.%s (owner %s)", view.kind, view.schema, view.name, view.owner)


class _SilentCascadeWarehouse(_CascadeWarehouse):
    """Deletes the views and tells nobody."""

    def log_deleted(self, view):
        pass


class _MemoryLoadCase(_ReadsMemory, LoadConformance):
    pass


class _MemoryAppendCase(_ReadsMemory, AppendConformance):
    pass


class _MemoryUpsertCase(_ReadsMemory, UpsertConformance):
    pass


class _BracketOnTheLastLineWarehouse(_MemoryWarehouse):
    """Closes its bracket on the last line of the SQL, where a comment hides it."""

    def build_empty_from_sql(self, schema, table, compiled_sql):
        super().build_empty_from_sql(schema, table, f"({compiled_sql})")


def test_the_suite_catches_a_bracket_that_a_last_comment_hides():
    with pytest.raises(sqlglot.ParseError):
        TestMemoryEmptyBuild().test_build_empty_from_sql_takes_sql_that_ends_in_a_line_comment(
            _BracketOnTheLastLineWarehouse(), "conf"
        )


class _UncheckedReadWarehouse(_MemoryWarehouse):
    """Accepts every read, never asking whether it is a single read query."""

    def check_binds(self, sql):
        pass


@pytest.mark.parametrize(
    "case",
    [
        "test_check_binds_refuses_a_query_that_deletes_in_a_cte",
        "test_check_binds_refuses_select_into",
        "test_check_binds_refuses_two_statements",
    ],
)
def test_the_suite_catches_a_bind_check_that_lets_a_write_through(case):
    with pytest.raises(pytest.fail.Exception):
        getattr(TestMemoryCheckBinds(), case)(_UncheckedReadWarehouse(), "conf")


def test_the_suite_catches_a_non_atomic_append():
    with pytest.raises(AssertionError, match="holds"):
        _MemoryAppendCase().test_append_is_all_rows_or_none(_LeakyAppendWarehouse(), "conf")


def test_the_suite_catches_an_upsert_that_loses_other_rows():
    with pytest.raises(AssertionError, match="holds"):
        _MemoryUpsertCase().test_upsert_overwrites_existing_keys_and_leaves_other_rows_untouched(
            _ReplacingUpsertWarehouse(), "conf"
        )


def test_the_suite_catches_a_scan_that_matches_name_prefixes():
    with pytest.raises(AssertionError, match="extends"):
        _MemoryDependentsCase().test_dependents_ignores_a_view_of_a_table_whose_name_extends_this_one(
            _PrefixMatchingWarehouse(), "conf")


def test_the_suite_catches_a_listing_that_stops_at_depth_one():
    with pytest.raises(AssertionError, match="lists"):
        _MemoryDependentsCase().test_dependents_lists_a_view_on_a_view_at_depth_two_and_not_an_unrelated_view(
            _DirectReadersOnlyWarehouse(), "conf")


def test_the_suite_catches_a_drop_that_leaves_the_view():
    with pytest.raises(AssertionError, match="lists"):
        _MemoryRemovalCase().test_drop_dependents_drops_the_requested_views_deepest_first(
            _NoopDropWarehouse(), "conf")


def test_the_suite_catches_a_drop_that_takes_the_views_on_it():
    with pytest.raises(AssertionError, match="lists"):
        _MemoryRemovalCase().test_drop_dependents_leaves_a_view_on_the_view_it_drops(
            _CascadingDropWarehouse(), "conf")


@pytest.mark.parametrize("change", CONTRACT_CHANGES.values(), ids=CONTRACT_CHANGES)
def test_the_suite_catches_a_load_that_keeps_the_old_columns(change):
    with pytest.raises((AssertionError, ValueError, KeyError)):
        _MemoryLoadCase().test_a_load_after_a_contract_change_builds_the_new_table(
            _RowsOnlyLoadWarehouse(), "conf", change
        )


@pytest.mark.parametrize("broken,case", [
    (_EmptyFirstLoadWarehouse, "test_a_load_that_fails_leaves_the_old_table_and_the_next_one_succeeds"),
    (_StageLeavingLoadWarehouse, "test_repeated_loads_leave_the_same_columns_and_no_other_table"),
    (_ViewForgettingLoadWarehouse, "test_an_owned_view_shows_the_new_columns_and_so_does_a_view_on_it"),
])
def test_the_suite_catches_a_load_that_breaks_the_contract(broken, case):
    with pytest.raises((AssertionError, KeyError)):
        getattr(_MemoryLoadCase(), case)(broken(), "conf")


def test_the_suite_catches_a_load_that_deletes_a_view_and_does_not_log_it(caplog):
    case = _MemoryLoadCase().test_a_view_that_is_not_owned_goes_with_the_table_only_where_a_drop_cascades
    case(_CascadeWarehouse(), "conf", caplog)
    caplog.clear()
    with pytest.raises(AssertionError, match="no log line"):
        case(_SilentCascadeWarehouse(), "conf", caplog)


@pytest.mark.parametrize("column_type,config", [("NOSUCHTYPE", {}), ("BIGINT", {"no_such_key": 1})])
def test_the_suite_catches_a_load_that_does_not_check_the_contract(monkeypatch, column_type, config):
    monkeypatch.setattr(f"{__name__}.validate_column_type", lambda type_str: None)
    monkeypatch.setattr(f"{__name__}.ensure_known_keys", lambda *args: None)
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        _MemoryLoadCase().test_a_type_or_config_the_engine_does_not_know_is_refused_before_anything_changes(
            _MemoryWarehouse(), "conf", column_type, config
        )
