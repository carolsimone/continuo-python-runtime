"""A ``replace`` node on a real DuckLake ends every run with exactly the table its contract describes.

The runs go through the harness (``run_contract``). The shared conformance class
``LoadConformance`` holds the cases that are the same on every engine; here are
the layout, the readers and a run that stops, as DuckLake has them.

Run the stack first:
    docker compose -f tests/smoke/duckdb-stack/docker-compose.yml up -d --wait
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import duckdb
import pyarrow as pa
import pytest

from continuo_engine_contract.testing.conformance import CONTRACT_CHANGES, LoadConformance
from continuo_engine_contract.views import ViewDefinition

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

_LAYOUT = """
SELECT 'partition', c.column_name, pc.transform
FROM ducklake_partition_column pc
JOIN ducklake_partition_info pi ON pi.partition_id = pc.partition_id AND pi.table_id = pc.table_id
JOIN ducklake_column c ON c.table_id = pc.table_id AND c.column_id = pc.column_id
WHERE pc.table_id = %(id)s AND pi.end_snapshot IS NULL AND c.end_snapshot IS NULL
UNION ALL
SELECT 'sort', trim('"' from se.expression), se.sort_direction
FROM ducklake_sort_expression se
JOIN ducklake_sort_info si ON si.sort_id = se.sort_id AND si.table_id = se.table_id
WHERE se.table_id = %(id)s AND si.end_snapshot IS NULL
"""


@pytest.fixture
def load(adapter, schema, run_contract):
    """Run the ``replace`` node ``<schema>.t`` with *data*; fails the test unless the run succeeds."""
    def run(data=SECOND, columns=COLUMNS, **options):
        code, message = run_contract(adapter, schema, "t", columns, data, **options)
        assert code == 0, message

    return run


@pytest.fixture
def table_id(catalog_db):
    """The id the DuckLake catalog keeps for a live table: a new table has a new one."""
    def run(schema, table):
        catalog_db.execute(
            "SELECT t.table_id FROM ducklake_table t JOIN ducklake_schema s ON s.schema_id = t.schema_id "
            "WHERE s.schema_name = %s AND t.table_name = %s AND t.end_snapshot IS NULL", (schema, table)
        )
        ((found,),) = catalog_db.fetchall()
        return found

    return run


@pytest.fixture
def layout_of(catalog_db, table_id):
    """The partition keys and sort keys of a live table, as the DuckLake catalog holds them."""
    def run(schema, table):
        catalog_db.execute(_LAYOUT, {"id": table_id(schema, table)})
        return sorted(catalog_db.fetchall())

    return run


def _ids(adapter, schema, relation="t"):
    return [row["id"] for row in adapter.fetch(f'SELECT id FROM "{schema}"."{relation}" ORDER BY id').to_pylist()]


# --- the table the contract describes ---------------------------------------


@pytest.mark.parametrize("kind", ["python-node", "python-api", "python-csv"])
@pytest.mark.parametrize("change", CONTRACT_CHANGES.values(), ids=CONTRACT_CHANGES)
def test_a_run_after_a_contract_change_ends_with_the_table_of_the_contract(
    adapter, schema, run_contract, change, kind
):
    for columns, rows in ((change.before, change.old), (change.after, change.new)):
        data = pa.table(rows)
        code, message = run_contract(adapter, schema, "t", columns, data, kind=kind)
        assert code == 0, message
        LoadConformance().expect_shape(adapter, schema, "t", columns)
        names = [column["name"] for column in columns]
        # A csv file cannot tell a missing text from an empty one.
        missing = {c["name"]: "" if kind == "python-csv" and c["type"].startswith("VARCHAR") else None for c in columns}
        LoadConformance().expect_rows(
            adapter, schema, "t", names,
            [tuple(missing[n] if row[n] is None else row[n] for n in names) for row in data.to_pylist()],
        )


@pytest.mark.parametrize("before, after, expected", [
    ({"partitioned_by": ["region"]}, {"partitioned_by": [{"column": "id", "transform": "bucket", "buckets": 4}]},
     [("partition", "id", "bucket(4)")]),
    ({"sorted_by": ["id"]}, {"sorted_by": [{"column": "amount", "direction": "desc"}]},
     [("sort", "amount", "DESC")]),
    ({"partitioned_by": ["region"], "sorted_by": ["id"]}, {}, []),
    ({}, {"partitioned_by": ["region"], "sorted_by": ["id"]},
     [("partition", "region", "identity"), ("sort", "id", "ASC")]),
])
def test_a_changed_layout_is_that_of_the_contract(adapter, schema, load, layout_of, before, after, expected):
    load(FIRST, config=before)
    load(SECOND, config=after)
    assert layout_of(schema, "t") == expected
    adapter.ensure_table(schema, "empty", COLUMNS, config=after)
    assert layout_of(schema, "empty") == expected
    assert _ids(adapter, schema) == [3, 4]


def test_three_runs_leave_the_same_columns_and_layout_and_no_other_table(adapter, schema, load, layout_of, tables_in):
    config = {"partitioned_by": ["region"], "sorted_by": ["id"]}
    load(FIRST, config=config)
    before = layout_of(schema, "t")
    for data in (FIRST, SECOND, SECOND):
        load(data, config=config)
        assert (layout_of(schema, "t"), tables_in(schema)) == (before, ["t"])
    LoadConformance().expect_shape(adapter, schema, "t", COLUMNS)


def test_a_table_written_with_another_casing_is_the_one_replaced(adapter, schema, load, tables_in):
    adapter.ensure_table(schema.upper(), "T", WITH_NOTE, config={})
    load(SECOND)
    assert tables_in(schema.upper()) == ["t"]
    assert _ids(adapter, schema) == [3, 4]


def test_a_view_that_holds_the_name_of_the_table_is_not_replaced(adapter, schema, run_contract):
    adapter.ensure_schema(schema)
    adapter.fetch(f'CREATE VIEW "{schema}"."t" AS SELECT 1 AS id')
    code, message = run_contract(adapter, schema, "t", COLUMNS, FIRST)
    assert code == 1 and message.startswith("LoadError: failed to write"), message
    assert _ids(adapter, schema) == [1]


def test_an_append_table_keeps_its_rows_and_is_never_built_again(adapter, schema, run_contract, table_id):
    def append(columns, data):
        return run_contract(adapter, schema, "log", columns, data, mode_type="append")

    assert append(COLUMNS, FIRST)[0] == 0
    first = table_id(schema, "log")
    assert append(COLUMNS, SECOND)[0] == 0
    code, message = append(WITH_NOTE, _rows((5, "x", 1, "n"), names=("id", "region", "amount", "note")))
    assert code == 1 and "missing column(s) ['note']" in message
    assert table_id(schema, "log") == first
    assert _ids(adapter, schema, "log") == [1, 2, 3, 4]


# --- views --------------------------------------------------------------------


def test_the_callers_views_show_the_new_columns_and_a_view_made_by_hand_stays(adapter, schema, load, caplog):
    load(FIRST)
    owned = [
        ViewDefinition(schema, "on_view", f'SELECT * FROM "{schema}".on_table WHERE id > 0 -- every row'),
        ViewDefinition(schema, "On_Table", f'SELECT * FROM "{schema}".t;'),  # the live one, in another casing
    ]
    # DuckLake expands the * of a view on every read, so only a view with other SQL shows that it was created again.
    adapter.fetch(f'CREATE VIEW "{schema}".on_table AS SELECT id FROM "{schema}".t')
    adapter.fetch(f'CREATE VIEW "{schema}".on_view AS SELECT * FROM "{schema}".on_table')
    adapter.fetch(f'CREATE VIEW "{schema}".by_hand AS SELECT id, amount * 2 AS twice FROM "{schema}".t')
    data = _rows((7, "north", 70, "new"), names=("id", "region", "amount", "note"))
    for _ in range(2):
        with caplog.at_level(logging.INFO):
            load(data, columns=WITH_NOTE, views=owned)
        for view in owned:
            assert adapter.fetch(f'SELECT note, id FROM "{schema}".{view.name}').to_pylist() == [{"note": "new", "id": 7}]
        assert adapter.fetch(f'SELECT * FROM "{schema}".by_hand').to_pylist() == [{"id": 7, "twice": 140}]
    assert not [
        r.getMessage() for r in caplog.records
        if r.name == "continuo_duckdb_adapter" and (r.levelno > logging.INFO or "delet" in r.getMessage())
    ]


# --- a run that stops, and runs at once ----------------------------------------


def test_a_run_that_dies_just_before_its_commit_leaves_the_old_table_and_its_views(
    adapter, adapter_factory, schema, load, tables_in
):
    load(FIRST)
    view = ViewDefinition(schema, "v", f'SELECT * FROM "{schema}".t')
    adapter.fetch(f'CREATE VIEW "{schema}".v AS {view.sql}')
    victim = adapter_factory()
    last_step = victim._gateway.create_or_replace_view

    def last_step_then_die(*args):
        last_step(*args)
        victim._gateway._con.close()  # what the end of the process does to the open transaction

    victim._gateway.create_or_replace_view = last_step_then_die
    with pytest.raises(duckdb.ConnectionException, match="already closed"):
        victim.load(schema, "t", SECOND, columns=WITH_NOTE, config={"partitioned_by": ["region"]}, views=[view])
    assert _ids(adapter, schema) == _ids(adapter, schema, "v") == [1, 2]
    LoadConformance().expect_shape(adapter, schema, "t", COLUMNS)
    load(SECOND, columns=COLUMNS, views=[view])
    assert _ids(adapter, schema) == _ids(adapter, schema, "v") == [3, 4]
    assert [name for name in tables_in(schema) if not name.startswith("conf_")] == ["t", "v"]


def test_loads_at_once_of_one_table_and_of_two_all_succeed(adapter, adapter_factory, schema, tables_in):
    """Six loaders start together: three write ``same``, each of the others its own table."""
    names = ["same", "same", "same", "a", "b", "c"]
    loaders = [adapter_factory() for _ in names]

    def run(loader, table):
        for _ in range(3):
            loader.load(schema, table, SECOND, columns=COLUMNS, config={})

    with ThreadPoolExecutor(len(names)) as pool:
        for done in [pool.submit(run, *pair) for pair in zip(loaders, names)]:
            done.result()
    assert tables_in(schema) == ["a", "b", "c", "same"]
    assert _ids(adapter, schema, "same") == [3, 4]


def test_a_reader_sees_the_whole_old_table_or_the_whole_new_one(adapter, adapter_factory, schema, load):
    """Each load writes its own number into every row, so a mixed or partial read shows."""
    size = 3000

    def data(run):
        return pa.table({"id": list(range(size)), "region": ["north"] * size, "amount": [run] * size})

    views = [
        ViewDefinition(schema, "v", f'SELECT * FROM "{schema}".t'),
        ViewDefinition(schema, "w", f'SELECT * FROM "{schema}".v'),
    ]
    load(data(0))
    for view in views:
        adapter.fetch(f'CREATE VIEW "{schema}".{view.name} AS {view.sql}')
    stop, seen, errors = threading.Event(), {name: [] for name in "tvw"}, []
    connections = {name: adapter_factory() for name in seen}

    def read(name):
        try:
            while not stop.is_set():
                seen[name] += connections[name].fetch(
                    f'SELECT count(*) AS n, min(amount) AS low, max(amount) AS high FROM "{schema}".{name}'
                ).to_pylist()
        except Exception as exc:
            errors.append((name, exc))

    readers = [threading.Thread(target=read, args=(name,)) for name in seen]
    for thread in readers:
        thread.start()
    try:
        for run in range(1, 16):
            load(data(run), config={"sorted_by": ["id"]} if run % 2 else {}, views=views)
    finally:
        stop.set()
        for thread in readers:
            thread.join(10)
    assert errors == []
    for reads in seen.values():
        assert {(r["n"], r["low"] == r["high"]) for r in reads} == {(size, True)}
        assert len({r["low"] for r in reads}) > 3  # it read while the loads ran
        assert [r["low"] for r in reads] == sorted(r["low"] for r in reads)
