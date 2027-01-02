"""Unit tests for ``script_types``: real scripts on the types of a read, no warehouse."""
import datetime
import os
from decimal import Decimal

import pyarrow as pa
import pytest

from continuo_engine_contract.port import EmptyReads
from continuo_python_runtime.types import contract_type
from continuo_python_runtime.validation import script_types
from continuo_python_runtime.validation.script_types import made_up_row
from tests.odcs_builder import write_contract
from tests.warehouse_read_fakes import run_op

SCHEMA = "_candidate_rel_1"
ORDERS = pa.schema([
    ("id", pa.int32()),
    ("amount", pa.decimal128(10, 2)),
    ("code", pa.string()),
    ("created_at", pa.timestamp("us")),
])
UNSIZED = pa.schema([*ORDERS, ("unsized", pa.null())])  # with a calculated numeric on postgres


def _no_rows(columns):
    """A table of 0 rows; ``Schema.empty_table`` cannot build every type."""
    return pa.table({column.name: pa.nulls(0, column.type) for column in columns})


def _warehouse(columns=ORDERS, *, read_error=None, connect_error=None, required_env=("WH_HOST",)):
    """An adapter class whose every read has *columns*; ``cls.asked`` holds the SQL of each."""

    class _Warehouse(EmptyReads):
        asked: list[str] = []
        closed = 0

        @classmethod
        def required_env(cls):
            return list(required_env)

        @classmethod
        def from_env(cls):
            if connect_error is not None:
                raise connect_error
            return cls()

        def fetch_empty(self, sql):
            type(self).asked.append(sql)
            if read_error is not None:
                raise read_error
            return _no_rows(columns)

        def close(self):
            type(self).closed += 1

    _Warehouse.asked = []
    return _Warehouse


@pytest.fixture
def ask(tmp_path, monkeypatch):
    """Run the op on a node with the script *body*; return ``(exit_code, {column: entry}, block)``."""
    monkeypatch.setenv("WH_HOST", "warehouse")
    monkeypatch.setenv("WH_PASSWORD", "secret")

    def _ask(body, *, cls=None, columns=("total",), files=None, tables='[["analytics", "orders"]]', env=None, **node):
        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / "scripts" / "node.py").write_text(body)
        for name, text in (files or {}).items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text)
        write_contract(tmp_path / "contracts", **{
            "schema": "analytics", "table": "node", "owner": "t", "schedule": "daily", "criticality": "SECONDARY",
            "kind": "python-node", "script": "scripts/node.py",
            "reads": {"orders": "select * from analytics.orders"},
            "output_columns": [{"name": name, "type": "NUMERIC(12,2)"} for name in columns], **node,
        })
        code, block = run_op(script_types.run_script_types, {
            "DBT_TARGET_SCHEMA": SCHEMA, "NODE_ID": "analytics.node", "CANDIDATE_TABLES": tables,
            "CONTRACT_DIR": str(tmp_path / "contracts"), "WH_HOST": "warehouse", **(env or {}),
        }, discover=lambda: ("postgres", cls or _warehouse()))
        return code, {entry["name"]: entry for entry in block["columns"]}, block

    return _ask


ARROW = "import pyarrow as pa\nimport pyarrow.compute as pc\n\ndef run(ctx):\n    t = ctx.read('orders')\n"


@pytest.mark.parametrize("expression, expected", [
    ("t['amount']", "NUMERIC(10,2)"),
    ("t.group_by('code').aggregate([('amount', 'sum')])['amount_sum']", "NUMERIC(38,2)"),
    ("t.group_by('code').aggregate([('id', 'count')])['id_count']", "BIGINT"),
    ("t['id']", "INTEGER"),
    ("t['code']", "TEXT"),
    ("t['created_at']", "TIMESTAMP"),
    ("pc.cast(t['created_at'], pa.date32())", "DATE"),
    ("pc.multiply(pc.cast(t['amount'], pa.float64()), 0.5)", "DOUBLE PRECISION"),
    ("pc.greater(t['amount'], 1)", "BOOLEAN"),
    ("pa.array([float(v) for v in t['amount'].to_pylist()], pa.float32())", "DOUBLE PRECISION"),
])
def test_a_type_both_runs_agree_on_is_known(ask, expression, expected):
    code, columns, _ = ask(f"{ARROW}    return pa.table({{'total': {expression}}})\n")
    assert code == 0
    assert columns["total"] == {"name": "total", "data_type": expected, "reason": ""}


def test_a_sum_in_plain_python_is_not_known_because_the_runs_disagree(ask):
    code, columns, _ = ask(f"{ARROW}    return pa.table({{'total': [sum(t['amount'].to_pylist())]}})\n")
    assert code == 0
    assert columns["total"]["data_type"] is None
    assert columns["total"]["reason"] == "BIGINT with no rows, NUMERIC(10,2) with one made-up row"


@pytest.mark.parametrize("expression, reason", [
    ("[v * 2 for v in t['amount'].to_pylist()]", "the script gives no type with no rows"),
    ("[sum(t['amount'].to_pylist()) / len(t)]", "the script failed with no rows: run() raised"),
    ("[max(t['amount'].to_pylist())]", "the script failed with no rows: run() raised ValueError"),
    ("[t['amount'].to_pylist()[0]]", "the script failed with no rows: run() raised IndexError"),
    ("pa.array([[1]] * len(t), pa.list_(pa.int64()))", "a contract has no type for list"),
])
def test_what_a_script_cannot_say_is_not_known_and_no_failure(ask, expression, reason):
    code, columns, block = ask(f"{ARROW}    return pa.table({{'total': {expression}}})\n")
    assert (code, block["status"]) == (0, "success")
    assert columns["total"]["data_type"] is None
    assert columns["total"]["reason"].startswith(reason)


PAID = "(r['amount'] for r in t.to_pylist() if r['code'] == 'paid')"  # the made-up row's code is x


@pytest.mark.parametrize("expression", [
    "[Decimal(sum(t['id'].to_pylist()))]",
    "[sum((Decimal(v) for v in t['id'].to_pylist()), Decimal(0))]",
    "[Decimal(len(t))]",
    f"[sum({PAID}, Decimal('0.00'))]",
    "[Decimal(sum(t['id'].to_pylist())), Decimal('12.5')]",
])
def test_a_size_arrow_took_from_a_plain_decimal_is_not_known(ask, expression):
    # Arrow makes the column as wide as its values: 0 and 1 are both NUMERIC(1,0), and 91200 is not.
    _, columns, _ = ask(f"from decimal import Decimal\n{ARROW}    return pa.table({{'total': {expression}}})\n")
    assert columns["total"]["data_type"] is None
    assert columns["total"]["reason"].startswith("the size of NUMERIC(")
    assert columns["total"]["reason"].endswith("is only the one of the value the script gives with no rows")


@pytest.mark.parametrize("result", [
    f"pa.table({{'total': [sum({PAID})]}})",
    f"pa.table({{'total': [max({PAID}, default=0.0)]}})",
    f"pl.DataFrame({{'total': [sum({PAID}, Decimal(0))]}})",
    "pd.DataFrame({'total': [t.to_pandas().query(\"code == 'paid'\")['amount'].sum()]})",
    "pd.DataFrame({'total': [t.to_pandas().query(\"code == 'paid'\")['amount'].mean()]})",  # NaN
    f"pa.table({{'total': [float('nan') if not list({PAID}) else 1.5]}})",
    "pd.DataFrame({'total': [t.to_pandas()['unsized'].sum()]})",  # the made-up row has no value there
])
def test_a_number_the_made_up_row_does_not_reach_is_not_known(ask, result):
    # With a paid order the total is a NUMERIC; both runs give only what the script starts with.
    body = f"from decimal import Decimal\nimport pandas as pd\nimport polars as pl\n{ARROW}    return {result}\n"
    _, columns, _ = ask(body, cls=_warehouse(UNSIZED))
    assert columns["total"] == {"name": "total", "data_type": None, "reason": (
        "the made-up row does not change this number, which may be only what the script starts with")}


@pytest.mark.parametrize("expression, expected", [
    ("[len(t)]", "BIGINT"),
    ("[sum(t['id'].to_pylist())]", "BIGINT"),
    ("['all orders']", "TEXT"),
    ("[any(v > 5 for v in t['id'].to_pylist())]", "BOOLEAN"),
    ("pa.array([sum(t['amount'].to_pylist())], pa.decimal128(14, 2))", "NUMERIC(14,2)"),
    ("pa.array([pc.sum(t.filter(pc.equal(t['code'], 'paid'))['amount'])])", "NUMERIC(38,2)"),
])
def test_one_row_of_totals_has_the_types_the_script_really_gives(ask, expression, expected):
    _, columns, _ = ask(f"{ARROW}    return pa.table({{'total': {expression}}})\n")
    assert columns["total"] == {"name": "total", "data_type": expected, "reason": ""}


@pytest.mark.parametrize("result", [
    "pa.table({'total': pc.multiply(t['unsized'], 2)})",
    "pa.table({'total': pc.add(t['unsized'], t['amount'])})",
    "pa.table({'total': pc.if_else(pc.equal(t['code'], 'x'), t['unsized'], 0)})",
    "pa.table({'total': t.group_by('code').aggregate([('unsized', 'sum')])['unsized_sum']})",
    "pa.table({'total': t.group_by('code').aggregate([('unsized', 'mean')])['unsized_mean']})",
    "pl.from_arrow(t).select((pl.col('unsized') * 2).alias('total'))",
    "pl.from_arrow(t).select(pl.col('unsized').fill_null(0).alias('total'))",
    "pd.DataFrame({'total': t.to_pandas(types_mapper=pd.ArrowDtype)['unsized'] * 2})",
    "pa.table({'total': [sum(t['unsized'].to_pylist()), 0]})",  # fails on the made-up row: 0 + None
])
def test_a_type_calculated_from_a_column_of_no_known_type_is_not_known(ask, result):
    # Arrow and polars take a column without a type for a whole number: twice a numeric would be a BIGINT.
    body = f"import pandas as pd\nimport polars as pl\n{ARROW}    return {result}\n"
    code, columns, _ = ask(body, cls=_warehouse(UNSIZED))
    assert (code, columns["total"]["data_type"]) == (0, None)
    assert columns["total"]["reason"].endswith(
        "; it can be because the warehouse states no type with a size for orders.unsized")


@pytest.mark.parametrize("expression, expected", [
    ("t['amount']", "NUMERIC(10,2)"),
    ("pc.cast(t['unsized'], pa.decimal128(12, 2))", "NUMERIC(12,2)"),
    ("pc.cast(t['unsized'], pa.float64())", "DOUBLE PRECISION"),
    ("pc.is_null(t['unsized'])", "BOOLEAN"),
])
def test_a_column_of_no_known_type_leaves_the_others_known(ask, expression, expected):
    body = f"{ARROW}    return pa.table({{'total': {expression}, 'unsized': t['unsized']}})\n"
    _, columns, _ = ask(body, cls=_warehouse(UNSIZED))
    assert columns["total"] == {"name": "total", "data_type": expected, "reason": ""}
    assert columns["unsized"]["reason"] == "the script gives no type with one made-up row"


@pytest.mark.parametrize("result", [
    "pl.from_arrow(t).group_by('code').agg(pl.col('amount').sum().alias('total'), pl.col('id').max().alias('most'))",
    "t.to_pandas(types_mapper=pd.ArrowDtype).groupby('code', as_index=False)[['amount', 'id']].agg({'amount': 'sum', 'id': 'max'})"
    ".rename(columns={'amount': 'total', 'id': 'most'})",
])
def test_polars_and_pandas_with_arrow_types_give_their_types(ask, result):
    _, columns, _ = ask(f"import pandas as pd\nimport polars as pl\n{ARROW}    return {result}\n", columns=("total", "most", "code"))
    assert {name: entry["data_type"] for name, entry in columns.items()} == {
        "total": "NUMERIC(38,2)", "most": "INTEGER", "code": "TEXT"}


def test_a_script_that_fails_on_the_made_up_row_alone_is_not_known(ask):
    body = f"{ARROW}    if len(t): raise RuntimeError('no such code: x')\n    return pa.table({{'total': t['amount']}})\n"
    _, columns, _ = ask(body)
    assert columns["total"]["reason"] == (
        "the script failed with one made-up row: run() raised RuntimeError: no such code: x"
    )


@pytest.mark.parametrize("body, error", [
    ("import sys\n\ndef run(ctx):\n    sys.exit(3)\n", "SystemExit: 3"),
    ("import nothing_of_that_name\n\ndef run(ctx):\n    return None\n", "script import failed: No module named"),
    ("def run(ctx):\n    return 'no table'\n", "run() returned str"),
    # A panic of polars is no Exception, in run and at the import alike.
    ("import polars as pl\n\ndef run(ctx):\n    raise pl.exceptions.PanicException('index out of bounds')\n",
     "PanicException: index out of bounds"),
    ("import polars as pl\n\nraise pl.exceptions.PanicException('at import')\n", "PanicException: at import"),
])
def test_a_script_that_ends_the_process_or_gives_no_table_still_ends_in_a_block(ask, body, error):
    code, columns, _ = ask(body)
    assert code == 0
    assert columns["total"]["reason"].startswith(f"the script failed with no rows: {error}")


def test_an_operator_who_interrupts_the_op_stops_it(ask):
    with pytest.raises(KeyboardInterrupt):
        ask("def run(ctx):\n    raise KeyboardInterrupt\n")


def test_the_contracts_columns_come_first_then_the_ones_it_lacks(ask):
    body = f"{ARROW}    return pa.table({{'extra': t['id'], 'total': t['amount']}})\n"
    _, _, block = ask(body, columns=("total", "gone"))
    assert [(c["name"], c["data_type"]) for c in block["columns"]] == [
        ("total", "NUMERIC(10,2)"), ("gone", None), ("extra", "INTEGER")]
    assert block["columns"][1]["reason"] == "the script does not give this column with no rows"


def test_each_read_is_asked_once_on_the_candidate_tables(ask):
    cls = _warehouse()
    ask(f"{ARROW}    return pa.table({{'total': t['amount']}})\n", cls=cls,
        reads={"orders": "select id, amount from analytics.orders;", "rates": "select * from raw.rates"})
    assert len(cls.asked) == 2 and cls.closed == 1
    assert f'"{SCHEMA}".orders' in cls.asked[0] and ";" not in cls.asked[0]
    assert cls.asked[1] == "select * from raw.rates"


@pytest.mark.parametrize("required", [("WH_HOST",), ("WHHOST", "WHPASSWORD")])
def test_the_script_runs_without_the_warehouses_login(ask, monkeypatch, required):
    # WH_PASSWORD is optional to the first adapter, so it does not name it as required.
    monkeypatch.setenv("WHHOST", "warehouse")
    monkeypatch.setenv("WHPASSWORD", "secret")
    monkeypatch.setenv("WHO_ELSE", "the team's own")
    body = ("import os\nimport pyarrow as pa\n\ndef run(ctx):\n"
            "    return pa.table({name: pa.array(['x']) for name in os.environ if name.startswith('WH')})\n")
    _, columns, _ = ask(body, cls=_warehouse(required_env=required), env={"WHHOST": "warehouse", "WHPASSWORD": "secret"})
    left = {"WHHOST", "WHPASSWORD"} if required == ("WH_HOST",) else {"WH_HOST", "WH_PASSWORD"}
    assert set(columns) == {"total", "WHO_ELSE", *left}
    assert (os.environ["WH_PASSWORD"], os.environ["WHPASSWORD"]) == ("secret", "secret")


@pytest.mark.parametrize("files, imported", [
    ({"scripts/helper.py": "", "scripts/__init__.py": ""}, "from scripts import helper"),
    ({"scripts/helper.py": ""}, "from scripts import helper"),  # a folder with no __init__.py is a package too
    ({"lib/deep/helper.py": ""}, "from lib.deep import helper"),
    ({"scripts/helper.py": ""}, "import helper"),
])
def test_the_second_run_sees_nothing_the_first_one_left_in_a_module(ask, files, imported):
    # A helper that keeps the first input it saw would give no row's types twice.
    helper = "seen = []\n\ndef first(t):\n    seen.append(t)\n    return seen[0]\n"
    body = (f"import pyarrow as pa\n{imported}\n\ndef run(ctx):\n"
            "    t = helper.first(ctx.read('orders'))\n    return pa.table({'total': [sum(t['amount'].to_pylist())]})\n")
    _, columns, _ = ask(body, files={name: text or (helper if name.endswith("helper.py") else "") for name, text in files.items()})
    assert columns["total"]["reason"] == "BIGINT with no rows, NUMERIC(10,2) with one made-up row"


def test_a_column_of_a_type_with_no_made_up_value_stops_nothing(ask):
    one_of = pa.sparse_union([pa.field("i", pa.int32()), pa.field("s", pa.string())])
    cls = _warehouse(pa.schema([*ORDERS, ("one_of", one_of)]))
    code, columns, _ = ask(f"{ARROW}    return pa.table({{'total': t['amount']}})\n", cls=cls)
    assert (code, columns["total"]["data_type"]) == (0, "NUMERIC(10,2)")


def test_a_column_the_script_gives_twice_is_not_known(ask):
    # A run refuses such a result, whatever its types are.
    body = (f"{ARROW}    return pa.Table.from_arrays([t['id'], t['amount'], t['code']], names=['total', 'total', 'code'])\n")
    _, columns, block = ask(body)
    assert columns["total"]["data_type"] is None
    assert columns["total"]["reason"] == "the script gives this column 2 times with no rows"
    assert [c["name"] for c in block["columns"]] == ["total", "code"] and columns["code"]["data_type"] == "TEXT"


def test_what_the_script_prints_stays_off_stdout(ask):
    # run_op fails unless stdout holds the block alone. The result may be the script's own
    # object, whose code runs when it is turned into Arrow.
    body = (f"print('at import')\n{ARROW}    print('in run')\n    return Lazy(pa.table({{'total': t['amount']}}))\n\n"
            "class Lazy:\n    def __init__(self, table):\n        self.table = table\n"
            "    def __arrow_c_stream__(self, requested_schema=None):\n"
            "        print('in the conversion')\n        return self.table.__arrow_c_stream__(requested_schema)\n")
    code, columns, _ = ask(body)
    assert code == 0 and columns["total"]["data_type"] == "NUMERIC(10,2)"


@pytest.mark.parametrize("node", [
    {"kind": "python-api", "reads": None},
    {"kind": "python-csv", "script": None, "reads": {"csv": "s3://bucket/rows.csv"}},
])
def test_a_node_of_another_kind_is_refused_and_nothing_runs(ask, node):
    cls = _warehouse()
    code, _, block = ask("raise SystemExit('must not run')\n", cls=cls, **node)
    assert code == 2 and "only the script of a python-node" in block["message"]
    assert cls.asked == []


def test_a_read_that_fails_names_the_read(ask):
    code, _, block = ask(ARROW, cls=_warehouse(read_error=RuntimeError('column "amount" does not exist\nLINE 1')))
    assert (code, block["reason"]) == (1, "read_failed")
    assert block["message"] == "the read 'orders' failed: column \"amount\" does not exist"


def test_a_warehouse_that_cannot_be_reached_fails_the_op(ask):
    code, _, block = ask(ARROW, cls=_warehouse(connect_error=OSError("refused")))
    assert (code, block["reason"]) == (1, "warehouse_unreachable")


def test_an_image_without_the_releases_content_fails_the_op(ask):
    code, _, block = ask(ARROW, env={"CONTENT_HASH": "sha256:of-another-release"})
    assert (code, block["reason"]) == (1, "image_contract_mismatch")


def test_an_adapter_that_cannot_tell_types_is_refused(ask):
    class _Older:
        @classmethod
        def required_env(cls):
            return []

    code, _, block = ask(ARROW, cls=_Older)
    assert code == 2 and "cannot tell the types of a read without a row (fetch_empty)" in block["message"]


@pytest.mark.parametrize("env, message", [
    ({"NODE_ID": ""}, "missing required env var NODE_ID"),
    ({"NODE_ID": "analytics.other"}, "no node matches 'analytics.other'"),
    ({"CANDIDATE_TABLES": "nothing"}, "CANDIDATE_TABLES is not JSON"),
])
def test_a_bad_input_is_refused(ask, env, message):
    code, _, block = ask(ARROW, env=env)
    assert code == 2 and message in block["message"]


def test_the_made_up_row_has_the_largest_decimal_and_one_value_of_every_kind():
    columns = pa.schema([
        ("d", pa.decimal128(10, 2)), ("whole", pa.decimal128(3, 0)), ("below", pa.decimal128(2, 2)),
        ("wide", pa.decimal128(38, 10)), ("i", pa.int64()), ("f", pa.float32()), ("b", pa.bool_()), ("s", pa.string()),
        ("day", pa.date32()), ("at", pa.timestamp("us")), ("zoned", pa.timestamp("us", tz="Europe/Berlin")),
        ("clock", pa.time64("us")), ("raw", pa.binary()), ("unsized", pa.null()), ("list", pa.list_(pa.int64())),
        ("one_of", pa.sparse_union([pa.field("i", pa.int32()), pa.field("s", pa.string())])),
        ("span", pa.month_day_nano_interval()), ("pair", pa.struct([("x", pa.int32())])), ("map", pa.map_(pa.string(), pa.int32())),
    ])
    row = made_up_row(_no_rows(columns))
    assert row.schema == columns
    (values,) = row.to_pylist()
    assert values["d"] == Decimal("99999999.99") and values["whole"] == 999 and values["below"] == Decimal("0.99")
    assert str(values["wide"]) == "9" * 28 + "." + "9" * 10
    assert values["at"] == datetime.datetime(2026, 1, 1, 10)
    assert [name for name, value in values.items() if value is None] == ["unsized", "list", "one_of", "span", "pair", "map"]


@pytest.mark.parametrize("arrow, expected", [
    (pa.int8(), "INTEGER"), (pa.uint16(), "INTEGER"), (pa.uint32(), "BIGINT"), (pa.uint64(), None),
    (pa.dictionary(pa.int32(), pa.string()), "TEXT"), (pa.large_string(), "TEXT"), (pa.date64(), "DATE"),
    (pa.timestamp("ns"), "TIMESTAMP"), (pa.timestamp("us", tz="UTC"), None), (pa.decimal256(50, 2), None),
    (pa.decimal128(5, -2), None), (pa.null(), None), (pa.binary(), None),
])
def test_an_arrow_type_in_a_contracts_words(arrow, expected):
    assert contract_type(arrow) == expected
