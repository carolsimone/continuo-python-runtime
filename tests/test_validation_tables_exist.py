"""Unit tests for the tables_exist op: a small working adapter, no warehouse."""
import contextlib
import io
import json
import logging

from continuo_engine_contract import result
from continuo_engine_contract.port import LiveColumn, TableIntrospection
from continuo_python_runtime.validation import tables_exist
from tests.warehouse_read_fakes import run_op, with_env

ASK = {"VALIDATION_OP": "tables_exist", "TABLES": '["finance.fx_rates", "finance.fx_rates_latest"]'}


def _warehouse(tables, *, connect_error=None, lookup_error=None, required_env=()):
    """An adapter class over the set *tables* of ``"<schema>.<name>"``; ``cls.asked`` records each lookup.

    Its ``table_columns`` answers one column for a table of the set and raises
    ``LookupError`` for any other, as every engine adapter does; *lookup_error*,
    when set, is raised by every lookup instead.
    """

    class _Warehouse(TableIntrospection):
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

        def table_columns(self, schema, table):
            type(self).asked.append(f"{schema}.{table}")
            if lookup_error is not None:
                raise lookup_error
            if f"{schema}.{table}" not in tables:
                raise LookupError(f"table {schema}.{table} does not exist")
            return [LiveColumn(name="id", nullable=True, data_type="bigint")]

        def has_rows(self, schema, table):
            raise AssertionError("tables_exist never asks whether a table holds rows")

        def close(self):
            type(self).closed += 1

    _Warehouse.asked = []
    return _Warehouse


def _ask(env, cls):
    return run_op(tables_exist.run_tables_exist, env, cls)


def test_it_answers_each_table_present_or_not():
    cls = _warehouse({"finance.fx_rates"})
    code, block = _ask(ASK, cls)
    assert code == 0 and block["status"] == "success" and block["failures"] == 0
    assert block["op"] == "tables_exist" and block["unique_id"] == "tables_exist"
    assert block["tables"] == [
        {"schema": "finance", "name": "fx_rates", "present": True},
        {"schema": "finance", "name": "fx_rates_latest", "present": False},
    ]
    assert block["message"] == "1 of 2 tables are not there: finance.fx_rates_latest"
    assert cls.asked == ["finance.fx_rates", "finance.fx_rates_latest"] and cls.closed == 1


def test_every_table_present_has_no_message():
    code, block = _ask(ASK, _warehouse({"finance.fx_rates", "finance.fx_rates_latest"}))
    assert code == 0 and block["message"] == "" and all(t["present"] for t in block["tables"])


def test_a_table_named_twice_is_asked_about_once():
    cls = _warehouse(set())
    _, block = _ask(with_env(ASK, TABLES='["a.t", "a.t", "b.u"]'), cls)
    assert [f"{t['schema']}.{t['name']}" for t in block["tables"]] == ["a.t", "b.u"]
    assert cls.asked == ["a.t", "b.u"]


def test_a_name_is_split_on_its_first_dot():
    _, block = _ask(with_env(ASK, TABLES='["finance.fx.rates"]'), _warehouse(set()))
    assert block["tables"] == [{"schema": "finance", "name": "fx.rates", "present": False}]


def test_it_uses_the_node_id_when_given():
    _, block = _ask(with_env(ASK, NODE_ID="finance"), _warehouse(set()))
    assert block["unique_id"] == "finance"


def test_an_empty_list_answers_nothing():
    code, block = _ask(with_env(ASK, TABLES="[]"), _warehouse(set()))
    assert code == 0 and block["tables"] == []


def test_a_warehouse_it_cannot_reach_fails_the_op():
    cls = _warehouse(set(), connect_error=RuntimeError("connection refused\nmore"))
    code, block = _ask(ASK, cls)
    assert code == 1 and block["status"] == "error" and block["reason"] == "warehouse_unreachable"
    assert block["message"] == "warehouse_unreachable: connection refused"
    assert block["tables"] == []


def test_a_lookup_that_fails_for_another_reason_fails_the_op():
    cls = _warehouse(set(), lookup_error=RuntimeError("permission denied for schema finance"))
    code, block = _ask(ASK, cls)
    assert code == 1 and block["status"] == "error" and block["reason"] == "lookup_failed"
    assert block["message"] == "could not look up finance.fx_rates: permission denied for schema finance"
    assert block["tables"] == [] and cls.closed == 1


def test_a_missing_list_is_an_input_error():
    code, block = _ask(with_env(ASK, TABLES=None), _warehouse(set()))
    assert code == 2 and block["status"] == "error" and "TABLES" in block["message"]


def test_a_name_with_no_dot_is_an_input_error():
    code, block = _ask(with_env(ASK, TABLES='["fx_rates"]'), _warehouse(set()))
    assert code == 2 and "fx_rates" in block["message"]


def test_an_adapter_that_cannot_read_a_table_is_an_input_error():
    class _NoIntrospection:
        @classmethod
        def required_env(cls):
            return []

    code, block = _ask(ASK, _NoIntrospection)
    assert code == 2 and block["status"] == "error" and "table_columns" in block["message"]


def test_missing_adapter_env_is_an_input_error():
    code, block = _ask(ASK, _warehouse(set(), required_env=("POSTGRES_HOST",)))
    assert code == 2 and "POSTGRES_HOST" in block["message"]


def test_an_unexpected_exception_still_prints_one_error_block(caplog):
    def discover():
        raise RuntimeError("boom")

    out = io.StringIO()
    with caplog.at_level(logging.ERROR, logger="validation_tables_exist"), contextlib.redirect_stdout(out):
        code = tables_exist.run_tables_exist(dict(ASK), discover=discover)
    block = json.loads(out.getvalue().splitlines()[-2])
    assert out.getvalue().count(result.SENTINEL_BEGIN) == 1
    assert code == 2 and block["status"] == "error" and "boom" in block["message"]
    assert any(r.exc_info for r in caplog.records)
