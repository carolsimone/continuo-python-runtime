"""Unit tests for the check_seed op: a small working adapter over in-memory tables, no warehouse."""
import json

import pytest

from continuo_engine_contract.port import LiveColumn, TableIntrospection
from continuo_engine_contract.testing.conformance import IntrospectionConformance
from continuo_python_runtime.validation import check_seed
from tests.warehouse_read_fakes import run_op, with_env

SCHEMA = "_candidate_rel_1"


class _MemoryTables(TableIntrospection):
    """Tables held in memory: what each one's columns are and how many rows it holds.

    ``TestTheTestAdapterIsHeldToTheRealOnes`` runs the conformance suite's
    ``IntrospectionConformance`` against it, the assertions every engine
    adapter's integration suite runs against its real engine.
    """

    def __init__(self, tables=None):
        # "<schema>.<table>" -> {"columns": [(name, nullable, data_type)], "rows": int}
        self.tables = dict(tables or {})
        self.closed = 0

    def _table(self, schema, table):
        key = f"{schema}.{table}"
        if key not in self.tables:
            raise LookupError(f"table {key} does not exist")
        return self.tables[key]

    def ensure_table(self, schema, table, columns, *, config, primary_key=()):
        self.tables.setdefault(f"{schema}.{table}", {
            "columns": [(c["name"], c.get("nullable", True), c["type"]) for c in columns], "rows": 0,
        })

    def load(self, schema, table, data, *, columns, config, views=()):
        self.tables.pop(f"{schema}.{table}", None)
        self.ensure_table(schema, table, columns, config=config)
        self._table(schema, table)["rows"] = data.num_rows

    def drop_schema(self, schema):
        self.tables = {key: value for key, value in self.tables.items() if not key.startswith(f"{schema}.")}

    def table_columns(self, schema, table):
        return [LiveColumn(name, nullable, data_type) for name, nullable, data_type in self._table(schema, table)["columns"]]

    def has_rows(self, schema, table):
        return self._table(schema, table)["rows"] > 0

    def close(self):
        self.closed += 1


class TestTheTestAdapterIsHeldToTheRealOnes(IntrospectionConformance):
    @pytest.fixture
    def adapter(self):
        return _MemoryTables()

    @pytest.fixture
    def schema(self, adapter):
        yield "conf"
        adapter.drop_schema("conf")


def _warehouse(tables, *, connect_error=None):
    """The discovered adapter class over *tables*: ``"<schema>.<name>"`` to ``(columns, rows)``.

    *columns* is a list of ``(name, data_type)``; *rows* how many rows the table
    holds. ``cls.memory`` is the one connection every ``from_env`` returns.
    """
    memory = _MemoryTables({
        key: {"columns": [(name, True, data_type) for name, data_type in columns], "rows": rows}
        for key, (columns, rows) in tables.items()
    })

    class _Discovered(_MemoryTables):
        @classmethod
        def required_env(cls):
            return []

        @classmethod
        def from_env(cls):
            if connect_error is not None:
                raise connect_error
            return memory

    _Discovered.memory = memory
    return _Discovered


FX_COLUMNS = [("code", "VARCHAR"), ("rate", "DECIMAL(10,4)"), ("since", "DATE")]


def _seed_file(tmp_path, csv_text, column_types=None, delimiter=","):
    path = tmp_path / "seed.json"
    path.write_text(json.dumps({
        "version": 1, "csv": csv_text, "delimiter": delimiter, "column_types": column_types or {},
    }))
    return str(path)


def _env(tmp_path, csv_text, column_types=None, **changes):
    env = {
        "VALIDATION_OP": "check_seed",
        "DBT_TARGET_SCHEMA": SCHEMA,
        "TABLE_NAME": "fx_rates",
        "NODE_ID": "finance.fx_rates",
        "SEED_CHECK_PATH": _seed_file(tmp_path, csv_text, column_types),
    }
    return with_env(env, **changes)


def _check(env, cls):
    return run_op(check_seed.run_check_seed, env, cls)


def test_an_empty_table_whose_seed_values_fit_passes(tmp_path):
    cls = _warehouse({f"{SCHEMA}.fx_rates": (FX_COLUMNS, 0)})

    code, block = _check(_env(tmp_path, "code,rate,since\nEUR,1.0832,2024-01-31\n", {"code": "varchar(3)"}), cls)

    assert code == 0 and block["status"] == "success"
    assert block["unique_id"] == "finance.fx_rates" and block["op"] == "check_seed"
    assert cls.memory.closed == 1


def test_a_table_that_holds_a_row_fails_naming_the_seed(tmp_path):
    cls = _warehouse({f"{SCHEMA}.fx_rates": (FX_COLUMNS, 1)})

    code, block = _check(_env(tmp_path, "code,rate,since\nEUR,1.0832,2024-01-31\n"), cls)

    assert code == 1 and block["status"] == "error"
    assert block["reason"] == "seed_table_not_empty"
    assert block["message"] == (
        f"seed finance.fx_rates: its candidate table {SCHEMA}.fx_rates holds rows, and a release check keeps "
        "every candidate table empty; the seed's load inserted them: the project's own load_csv_rows macro, "
        "a post-hook of the seed or its seed command"
    )


def test_a_value_that_does_not_fit_fails_naming_the_column_line_and_value(tmp_path):
    cls = _warehouse({f"{SCHEMA}.fx_rates": (FX_COLUMNS, 0)})
    csv_text = "code,rate,since\nEUR,1.0832,2024-01-31\nEURO,1.1,2024-02-30\n"

    code, block = _check(_env(tmp_path, csv_text, {"code": "varchar(3)", "since": "date"}), cls)

    assert code == 1 and block["reason"] == "seed_value_refused"
    assert block["message"] == (
        "seed finance.fx_rates: 2 values do not fit their column's type; the first: "
        "column code, line 3: 'EURO' is 4 characters long, longer than varchar(3) allows"
    )
    assert block["refused"] == 2


def test_the_table_type_checks_a_column_the_seed_does_not_declare(tmp_path):
    cls = _warehouse({f"{SCHEMA}.fx_rates": ([("units", "integer")], 0)})

    code, block = _check(_env(tmp_path, "units\n9999999999\n"), cls)

    assert code == 1
    assert block["message"] == (
        "seed finance.fx_rates: a value does not fit its column's type: column units, line 2: '9999999999' is out "
        "of the range of integer (-2147483648 to 2147483647)"
    )


def test_the_message_counts_the_refused_values_and_names_only_the_first(tmp_path):
    # The message stays in the release's result after the check, which keeps no other row of the seed.
    cls = _warehouse({f"{SCHEMA}.fx_rates": ([("code", "varchar")], 0)})
    csv_text = "code\n" + "".join(f"TOO{i}\n" for i in range(8))

    code, block = _check(_env(tmp_path, csv_text, {"code": "char(3)"}), cls)

    assert code == 1 and block["refused"] == 8
    assert block["message"] == (
        "seed finance.fx_rates: 8 values do not fit their column's type; the first: "
        "column code, line 2: 'TOO0' is 4 characters long, longer than char(3) allows"
    )


def test_a_missing_candidate_table_fails_naming_the_seed(tmp_path):
    code, block = _check(_env(tmp_path, "code\nEUR\n"), _warehouse({}))

    assert code == 1 and block["reason"] == "seed_table_missing"
    assert block["message"] == (
        f"seed finance.fx_rates: its candidate table {SCHEMA}.fx_rates does not exist, so its seed build "
        "did not create it"
    )


def test_an_unreachable_warehouse_fails_with_its_reason(tmp_path):
    cls = _warehouse({}, connect_error=ConnectionError("connection refused\nmore"))

    code, block = _check(_env(tmp_path, "code\nEUR\n"), cls)

    assert code == 1 and block["reason"] == "warehouse_unreachable"
    assert block["message"] == "warehouse_unreachable: connection refused"


def test_a_missing_or_malformed_seed_check_file_exits_2_before_the_warehouse(tmp_path):
    cls = _warehouse({}, connect_error=AssertionError("must not connect"))
    bad = tmp_path / "bad.json"
    bad.write_text('{"version": 1, "csv": 3}')

    for changes, message in [
        ({"SEED_CHECK_PATH": str(tmp_path / "nowhere.json")}, "cannot be read"),
        ({"SEED_CHECK_PATH": str(bad)}, "the seed check file's csv must be a string"),
        ({"TABLE_NAME": None}, "missing required env var TABLE_NAME"),
    ]:
        code, block = _check(_env(tmp_path, "code\nEUR\n", **changes), cls)
        assert code == 2, changes
        assert message in block["message"], (changes, block["message"])


def test_a_seed_check_file_of_another_version_is_refused(tmp_path):
    path = tmp_path / "v2.json"
    path.write_text(json.dumps({"version": 2, "csv": "code\n", "delimiter": ",", "column_types": {}}))

    code, block = _check(_env(tmp_path, "code\n", SEED_CHECK_PATH=str(path)), _warehouse({}))

    assert code == 2
    assert block["message"] == "the seed check file has version 2, and this runtime reads version 1"


def test_an_adapter_that_cannot_read_a_tables_columns_exits_2(tmp_path):
    class _Plain:
        @classmethod
        def required_env(cls):
            return []

    code, block = _check(_env(tmp_path, "code\nEUR\n"), _Plain)

    assert code == 2
    assert block["message"] == "the 'fake' adapter cannot read a table's columns and rows (table_columns, has_rows)"


def test_without_a_seed_check_file_it_only_confirms_the_table_is_empty(tmp_path):
    # A seed of a project the release check did not compile has no seed check file.
    empty = _warehouse({f"{SCHEMA}.fx_rates": (FX_COLUMNS, 0)})
    code, block = _check(_env(tmp_path, "unused", SEED_CHECK_PATH=None), empty)
    assert code == 0 and block["status"] == "success"
    assert block["message"] == ""

    holding = _warehouse({f"{SCHEMA}.fx_rates": (FX_COLUMNS, 3)})
    code, block = _check(_env(tmp_path, "unused", SEED_CHECK_PATH=None), holding)
    assert code == 1 and block["reason"] == "seed_table_not_empty"

