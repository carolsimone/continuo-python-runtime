"""A ``replace`` node on Trino + Iceberg ends every run with exactly the table its contract describes.

The runs go through the harness (``run_contract``). The shared conformance class
``LoadConformance`` holds the cases that are the same on every engine; here are
the table properties, what a run that dies leaves behind, and what a reader sees.

Run the stack first:
    docker compose -f tests/smoke/trino-stack/docker-compose.yml up -d --wait
"""
import logging
import os
import re
import uuid

import pyarrow as pa
import pytest

import trino

from continuo_engine_contract.testing.conformance import CONTRACT_CHANGES, LoadConformance
from continuo_engine_contract.views import ViewDefinition
from continuo_trino_adapter.adapter import TrinoAdapter

pytestmark = pytest.mark.integration

COLUMNS = [
    {"name": "id", "type": "BIGINT", "nullable": False},
    {"name": "region", "type": "VARCHAR(10)", "nullable": True},
    {"name": "amount", "type": "BIGINT", "nullable": True},
]
WITH_NOTE = [*COLUMNS, {"name": "note", "type": "VARCHAR(20)", "nullable": True}]


def _rows(*rows, names=("id", "region", "amount")):
    return pa.table({name: [row[i] for row in rows] for i, name in enumerate(names)})


FIRST = _rows((1, "north", 10), (2, "south", 20))
SECOND = _rows((3, "north", 30), (4, "south", 40))
BAD = pa.table({"id": pa.array([5, None], pa.int64()), "region": ["x", "y"], "amount": [1, 2]})


def _connection():
    return trino.dbapi.connect(
        host="localhost", port=int(os.environ.get("VR_IT_TRINO_PORT", "18080")),
        user="continuo", catalog="iceberg", http_scheme="http",
    )


@pytest.fixture
def adapter():
    connected = TrinoAdapter(_connection(), "iceberg")
    yield connected
    connected.close()


@pytest.fixture
def schema(adapter):
    name = f"rep_{uuid.uuid4().hex[:10]}"
    yield name
    adapter.drop_schema(name)


@pytest.fixture
def load(adapter, schema, run_contract):
    """Run the ``replace`` node ``<schema>.t`` with *data*; fails the test unless the run succeeds."""
    def run(data=SECOND, columns=COLUMNS, **options):
        code, message = run_contract(adapter, schema, "t", columns, data, **options)
        assert code == 0, message

    return run


def _ids(adapter, schema, relation="t"):
    return [row["id"] for row in adapter.fetch(f'SELECT id FROM "{schema}"."{relation}" ORDER BY id').to_pylist()]


def _relations(adapter, schema):
    return sorted(row[0] for row in adapter._execute(f'SHOW TABLES FROM "{schema}"'))


def _definition(adapter, schema, table):
    """``SHOW CREATE TABLE`` without the table's own name and location: its columns and properties."""
    ((ddl,),) = adapter._execute(f'SHOW CREATE TABLE "{schema}"."{table}"')
    return re.sub(r"\n   location = '[^']*',?", "", ddl.split("(", 1)[1])


# --- the table the contract describes ---------------------------------------


@pytest.mark.parametrize(
    "kind, change",
    [(("python-node", "python-api", "python-csv")[n % 3], change) for n, change in enumerate(CONTRACT_CHANGES.values())],
    ids=CONTRACT_CHANGES,
)
def test_a_run_after_a_contract_change_ends_with_the_table_of_the_contract(adapter, schema, run_contract, change, kind):
    """The node kinds take turns: a run differs by kind only before the write, and Trino is slow."""
    for columns, rows in ((change.before, change.old), (change.after, change.new)):
        data = pa.table(rows)
        code, message = run_contract(adapter, schema, "t", columns, data, kind=kind)
        assert code == 0, message
    LoadConformance().expect_shape(adapter, schema, "t", change.after)
    names = [column["name"] for column in change.after]
    # A csv file cannot tell a missing text from an empty one.
    missing = {c["name"]: "" if kind == "python-csv" and c["type"].startswith("VARCHAR") else None for c in change.after}
    LoadConformance().expect_rows(
        adapter, schema, "t", names,
        [tuple(missing[n] if row[n] is None else row[n] for n in names) for row in data.to_pylist()],
    )


def test_changed_table_properties_are_those_of_the_contract(adapter, schema, load):
    load(FIRST, config={"partitioning": ["region"], "format": "ORC", "format_version": 1})
    configs = [{"partitioning": ["bucket(id, 4)"], "sorted_by": ["amount DESC NULLS LAST"]}, {}]
    for n, config in enumerate(configs):
        load(SECOND, config=config)
        adapter.ensure_table(schema, f"empty_{n}", COLUMNS, config=config)
        assert _definition(adapter, schema, "t") == _definition(adapter, schema, f"empty_{n}")
    assert _definition(adapter, schema, "empty_0") != _definition(adapter, schema, "empty_1")
    assert _ids(adapter, schema) == [3, 4]


def test_three_runs_leave_the_same_columns_and_properties_and_no_other_table(adapter, schema, load):
    config = {"partitioning": ["region"], "sorted_by": ["id"]}
    load(FIRST, config=config)
    before = _definition(adapter, schema, "t")
    for data in (FIRST, SECOND, SECOND):
        load(data, config=config)
        assert (_definition(adapter, schema, "t"), _relations(adapter, schema)) == (before, ["t"])


def test_a_table_named_in_mixed_case_is_replaced_too(adapter, schema):
    for data in (FIRST, SECOND):
        adapter.load(schema.upper(), "Orders", data, columns=COLUMNS, config={})
    assert _relations(adapter, schema) == ["orders"]
    assert _ids(adapter, schema, "orders") == [3, 4]


def test_a_view_that_holds_the_name_of_the_table_is_not_replaced(adapter, schema, run_contract):
    adapter.ensure_schema(schema)
    adapter._execute(f'CREATE VIEW "{schema}"."t" AS SELECT 1 AS id')
    code, message = run_contract(adapter, schema, "t", COLUMNS, FIRST)
    assert code == 1 and f"{schema}.t is a view, not a table" in message
    assert _relations(adapter, schema) == ["t"] and _ids(adapter, schema) == [1]


def test_an_append_table_keeps_its_rows_and_is_never_built_again(adapter, schema, run_contract):
    def append(columns, data):
        return run_contract(adapter, schema, "log", columns, data, mode_type="append")

    assert append(COLUMNS, FIRST)[0] == 0
    location = adapter._table_location(schema, "log")
    assert append(COLUMNS, SECOND)[0] == 0
    code, message = append(WITH_NOTE, _rows((5, "x", 1, "n"), names=("id", "region", "amount", "note")))
    assert code == 1 and "missing column(s) ['note']" in message
    assert adapter._table_location(schema, "log") == location
    assert _ids(adapter, schema, "log") == [1, 2, 3, 4]


# --- views --------------------------------------------------------------------


def test_the_callers_views_show_the_new_columns_and_keep_who_may_read_them(adapter, schema, load, caplog):
    load(FIRST)
    owned = [
        ViewDefinition(schema, "on_view", f'SELECT * FROM "{schema}".on_table WHERE id > 0 -- every row'),
        ViewDefinition(schema, "On_Table", f'SELECT * FROM "{schema}".t;'),  # the live one, in another casing
    ]
    comment = "it''s SECURITY DEFINER\nAS "
    adapter._execute(f"CREATE VIEW \"{schema}\".on_table COMMENT '{comment}' SECURITY INVOKER AS SELECT * FROM \"{schema}\".t")
    adapter._execute(f'CREATE VIEW "{schema}".on_view AS SELECT * FROM "{schema}".on_table')
    adapter._execute(f'CREATE VIEW "{schema}".by_hand AS SELECT id, amount * 2 AS twice FROM "{schema}".t')
    with caplog.at_level(logging.INFO):
        load(_rows((7, "north", 70, "new"), names=("id", "region", "amount", "note")), columns=WITH_NOTE, views=owned)
    for view in owned:
        assert adapter.fetch(f'SELECT note, id FROM "{schema}".{view.name}').to_pylist() == [{"note": "new", "id": 7}]
    assert adapter.fetch(f'SELECT * FROM "{schema}".by_hand').to_pylist() == [{"id": 7, "twice": 140}]
    ((inner,),) = adapter._execute(f'SHOW CREATE VIEW "{schema}".on_table')
    ((outer,),) = adapter._execute(f'SHOW CREATE VIEW "{schema}".on_view')
    assert f"COMMENT '{comment}' SECURITY INVOKER" in inner and "SECURITY DEFINER" in outer
    assert not [
        r.getMessage() for r in caplog.records
        if r.name == "continuo_trino_adapter" and r.levelno > logging.INFO
    ]


def test_a_view_that_cannot_be_created_fails_the_run_after_the_swap(adapter, schema, load, run_contract):
    """Trino has no transaction: the table holds the new rows, and the error says which view to repair."""
    load(FIRST)
    adapter._execute(f'CREATE VIEW "{schema}".v AS SELECT region FROM "{schema}".t')
    view = ViewDefinition(schema, "v", f'SELECT region FROM "{schema}".t')
    code, message = run_contract(
        adapter, schema, "t", [COLUMNS[0]], pa.table({"id": [9]}), views=[view],
    )
    assert code == 1 and f"cannot create the view {schema}.v" in message
    assert _ids(adapter, schema) == [9] and _relations(adapter, schema) == ["t", "v"]


# --- a run that dies ----------------------------------------------------------


class _Died(BaseException):
    """The end of the process: no handler of the adapter treats it as an engine error."""


class _DyingAdapter(TrinoAdapter):
    """Sends its statements like the real one, and from the first that matches *at* on sends nothing."""

    def __init__(self, at):
        super().__init__(_connection(), "iceberg")
        self._at, self._dead = at, False

    def _query(self, kind, statement, params=None, *, table=None):
        self._dead = self._dead or re.search(self._at, statement) is not None
        if self._dead:
            raise _Died(statement)
        return super()._query(kind, statement, params, table=table)


def _die(schema, at, table="t"):
    victim = _DyingAdapter(at)
    with pytest.raises(_Died):
        victim.load(schema, table, SECOND, columns=COLUMNS, config={})
    victim.close()


BEFORE_THE_SWAP = r'\."t" RENAME TO'
BETWEEN_THE_RENAMES = r'RENAME TO .*\."t"$'
AFTER_THE_SWAP = r"^DROP TABLE"


def test_a_run_that_dies_before_the_swap_leaves_the_old_table_and_its_views(adapter, schema, load):
    load(FIRST)
    adapter._execute(f'CREATE VIEW "{schema}".v AS SELECT * FROM "{schema}".t')
    _die(schema, BEFORE_THE_SWAP)
    assert _ids(adapter, schema) == _ids(adapter, schema, "v") == [1, 2]
    assert len(_relations(adapter, schema)) == 3  # t, v and the stage nobody dropped
    load(SECOND)
    assert _ids(adapter, schema, "v") == [3, 4]
    assert _relations(adapter, schema) == ["t", "v"]


def test_after_a_run_that_dies_between_the_renames_the_next_load_first_puts_the_old_table_back(adapter, schema, load):
    load(FIRST)
    _die(schema, BETWEEN_THE_RENAMES)
    assert "t" not in _relations(adapter, schema)
    with pytest.raises(trino.exceptions.TrinoUserError, match="NULL"):
        adapter.load(schema, "t", BAD, columns=COLUMNS, config={})
    assert _ids(adapter, schema) == [1, 2] and _relations(adapter, schema) == ["t"]
    _die(schema, BETWEEN_THE_RENAMES)
    load(SECOND)
    assert _ids(adapter, schema) == [3, 4] and _relations(adapter, schema) == ["t"]


def test_a_run_that_dies_after_the_swap_leaves_the_new_table_and_the_next_run_drops_the_old_one(adapter, schema, load):
    load(FIRST)
    _die(schema, AFTER_THE_SWAP)
    assert _ids(adapter, schema) == [3, 4] and len(_relations(adapter, schema)) == 2
    load(FIRST)
    assert _ids(adapter, schema) == [1, 2] and _relations(adapter, schema) == ["t"]


def test_two_old_tables_and_none_with_the_name_is_left_to_a_person(adapter, schema, load, run_contract):
    """No run makes this by itself; choosing one could lose the other's rows."""
    load(FIRST)
    _die(schema, BETWEEN_THE_RENAMES)
    (old,) = [name for name in _relations(adapter, schema) if "_old_" in name]
    adapter._execute(f'CREATE TABLE "{schema}"."{old[:-4]}beef" AS SELECT * FROM "{schema}"."{old}"')
    before = _relations(adapter, schema)
    code, message = run_contract(adapter, schema, "t", COLUMNS, SECOND)
    assert code == 1 and old in message and f"{old[:-4]}beef" in message
    assert _relations(adapter, schema) == before


def test_what_other_tables_left_behind_is_not_touched(adapter, schema, load):
    """The private names carry the table they stand in for."""
    adapter.load(schema, "other", FIRST, columns=COLUMNS, config={})
    _die(schema, r'RENAME TO .*\."other"$', table="other")
    before = _relations(adapter, schema)
    load(FIRST)
    assert _relations(adapter, schema) == sorted([*before, "t"])
    adapter.load(schema, "other", SECOND, columns=COLUMNS, config={})
    assert _relations(adapter, schema) == ["other", "t"]


# --- readers while a load runs ----------------------------------------------


class _WatchedAdapter(TrinoAdapter):
    """After each statement of its own, reads *relation* through another connection."""

    def __init__(self, reader, relation):
        super().__init__(_connection(), "iceberg")
        self._reader, self._relation, self.seen = reader, relation, []

    def _query(self, kind, statement, params=None, *, table=None):
        answer = super()._query(kind, statement, params, table=table)
        try:
            (row,) = self._reader.fetch(
                f"SELECT count(*) AS n, min(amount) AS low, max(amount) AS high FROM {self._relation}"
            ).to_pylist()
            self.seen.append((row["n"], row["low"], row["high"]))
        except trino.exceptions.TrinoUserError as exc:
            self.seen.append(exc.error_name)
        return answer


@pytest.mark.parametrize("relation, gap", [("t", "TABLE_NOT_FOUND"), ("v", "INVALID_VIEW")])
def test_a_reader_sees_every_old_row_then_every_new_one_with_one_gap_between_the_renames(
    adapter, schema, load, relation, gap
):
    size = 600  # more than one insert statement carries

    def data(run):
        return pa.table({"id": list(range(size)), "region": ["north"] * size, "amount": [run] * size})

    load(data(1))
    view = ViewDefinition(schema, "v", f'SELECT * FROM "{schema}".t')
    adapter._execute(f'CREATE VIEW "{schema}".v AS {view.sql}')
    watched = _WatchedAdapter(adapter, f'"{schema}".{relation}')
    watched.load(schema, "t", data(2), columns=COLUMNS, config={}, views=[view])
    watched.close()
    changes = [seen for n, seen in enumerate(watched.seen) if n == 0 or seen != watched.seen[n - 1]]
    assert changes == [(size, 1, 1), gap, (size, 2, 2)]
    assert watched.seen.count(gap) == 1
