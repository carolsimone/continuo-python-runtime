"""Unit tests for the drop_dependents op: fake adapters, no warehouse."""
import contextlib
import io
import logging

import pytest

from continuo_engine_contract import result
from continuo_engine_contract.port import Dependent, Dependents
from continuo_python_runtime.validation import drop_dependents
from tests.warehouse_read_fakes import UNSET, adapter_class, run_op, with_env

DROP = {
    "VALIDATION_OP": "drop_dependents", "PROD_SCHEMA": "analytics",
    "TABLE_NAME": "seed_fx_rates_eur", "NODE_ID": "analytics.seed_fx_rates_eur",
    "DROP_DEPENDENTS_OBJECTS": '["bi.fx_report", "bi.fx_dashboard", "bi.gone"]',
}
# A BI view on the seed and a BI view on that view.
LISTING = Dependents((
    Dependent("bi", "fx_report", "view", "", 1),
    Dependent("bi", "fx_dashboard", "view", "", 2),
), "best_effort")


def _drop(env, cls):
    return run_op(drop_dependents.run_drop_dependents, env, cls)


def test_drops_the_listed_objects_deepest_first_and_skips_the_rest():
    cls = adapter_class("late_binding", listing=LISTING, removal=True)
    code, block = _drop(DROP, cls)
    assert code == 0
    assert cls.state.dropped == ["bi.fx_dashboard", "bi.fx_report"]
    assert cls.state.listing_calls == [("analytics", "seed_fx_rates_eur")]
    assert cls.state.closed == 1
    assert {k: v for k, v in block.items() if k != "message"} == {
        "schema_version": 1, "status": "success", "failures": 0,
        "unique_id": "analytics.seed_fx_rates_eur", "op": "drop_dependents",
        "drop_semantics": "late_binding",
        "dropped": [
            {"schema": "bi", "name": "fx_dashboard", "kind": "view", "depth": 2},
            {"schema": "bi", "name": "fx_report", "kind": "view", "depth": 1},
        ],
        "skipped": ["bi.gone"],
        "failed": [],
    }
    assert "bi.gone" in block["message"]


def test_a_failed_drop_exits_1_and_every_other_object_is_still_dropped():
    cls = adapter_class(
        "late_binding", listing=LISTING, removal=True,
        drop_errors={"fx_dashboard": RuntimeError("Access Denied: Cannot drop view\nmore detail")},
    )
    code, block = _drop(DROP, cls)
    assert code == 1
    assert cls.state.dropped == ["bi.fx_dashboard", "bi.fx_report"]
    assert block["status"] == "error" and block["failures"] == 1
    assert block["reason"] == "drop_failed"
    assert block["dropped"] == [{"schema": "bi", "name": "fx_report", "kind": "view", "depth": 1}]
    assert block["failed"] == [{
        "schema": "bi", "name": "fx_dashboard", "kind": "view", "depth": 2,
        "error": "Access Denied: Cannot drop view",
    }]
    assert block["message"].startswith("drop_failed: could not drop bi.fx_dashboard")


def test_a_cascade_engine_drops_nothing_and_does_not_connect():
    cls = adapter_class("cascade", listing=LISTING)
    code, block = _drop(DROP, cls)
    assert code == 0
    assert cls.state.from_env_calls == 0
    assert block["status"] == "success"
    assert (block["dropped"], block["skipped"], block["failed"]) == ([], [], [])
    assert block["drop_semantics"] == "cascade"
    assert "CASCADE" in block["message"]
    assert "analytics.seed_fx_rates_eur" in block["message"]


def test_a_late_binding_engine_that_cannot_drop_dependents_exits_2_without_connecting():
    cls = adapter_class("late_binding", listing=LISTING)
    code, block = _drop(DROP, cls)
    assert code == 2
    assert cls.state.from_env_calls == 0
    assert "cannot drop" in block["message"]


def test_an_engine_without_a_known_drop_semantics_exits_2():
    code, block = _drop(DROP, adapter_class(UNSET, listing=LISTING, removal=True))
    assert code == 2
    assert "drop_semantics" in block["message"]


def test_no_objects_drops_nothing_and_does_not_connect():
    cls = adapter_class("late_binding", listing=LISTING, removal=True)
    code, block = _drop(with_env(DROP, DROP_DEPENDENTS_OBJECTS="[]"), cls)
    assert code == 0
    assert cls.state.from_env_calls == 0
    assert (block["dropped"], block["skipped"], block["failed"]) == ([], [], [])


def test_an_unreachable_warehouse_exits_1_and_drops_nothing():
    cls = adapter_class(
        "late_binding", removal=True, connect_error=ConnectionError("connection refused")
    )
    code, block = _drop(DROP, cls)
    assert code == 1
    assert block["reason"] == "warehouse_unreachable"
    assert block["message"] == "warehouse_unreachable: connection refused"


def test_a_listing_failure_exits_1_drops_nothing_and_closes_the_adapter():
    cls = adapter_class("late_binding", removal=True, listing_error=RuntimeError("catalog down"))
    code, block = _drop(DROP, cls)
    assert code == 1
    assert cls.state.dropped == []
    assert cls.state.closed == 1
    assert block["message"] == (
        "listing the objects that read analytics.seed_fx_rates_eur failed: catalog down"
    )


@pytest.mark.parametrize("changes", [
    {"PROD_SCHEMA": None},
    {"TABLE_NAME": ""},
    {"DROP_DEPENDENTS_OBJECTS": None},
    {"DROP_DEPENDENTS_OBJECTS": "not json"},
    {"DROP_DEPENDENTS_OBJECTS": '{"bi": "fx_report"}'},
    {"DROP_DEPENDENTS_OBJECTS": '["fx_report"]'},
    {"DROP_DEPENDENTS_OBJECTS": '["bi."]'},
])
def test_bad_inputs_exit_2_without_connecting(changes):
    cls = adapter_class("late_binding", listing=LISTING, removal=True)
    code, block = _drop(with_env(DROP, **changes), cls)
    assert code == 2
    assert block["status"] == "error"
    assert cls.state.from_env_calls == 0


def test_missing_adapter_env_exits_2_before_connecting():
    cls = adapter_class("late_binding", listing=LISTING, removal=True, required_env=("TRINO_HOST",))
    code, block = _drop(DROP, cls)
    assert code == 2
    assert "TRINO_HOST" in block["message"]
    assert cls.state.from_env_calls == 0


def test_the_node_id_defaults_to_the_production_relation():
    cls = adapter_class("late_binding", listing=LISTING, removal=True)
    _, block = _drop(with_env(DROP, NODE_ID=None), cls)
    assert block["unique_id"] == "analytics.seed_fx_rates_eur"


def test_an_unexpected_exception_still_prints_one_error_block(caplog):
    def discover():
        raise ZeroDivisionError("boom")

    out = io.StringIO()
    with contextlib.redirect_stdout(out), caplog.at_level(logging.ERROR):
        code = drop_dependents.run_drop_dependents(DROP, discover=discover)
    assert code == 2
    assert out.getvalue().count(result.SENTINEL_BEGIN) == 1
    assert "unexpected error: boom" in out.getvalue()


def test_each_drop_failure_is_logged(caplog):
    cls = adapter_class(
        "late_binding", listing=LISTING, removal=True,
        drop_errors={"fx_report": RuntimeError("denied")},
    )
    with caplog.at_level(logging.INFO, logger="validation_drop_dependents"):
        _drop(DROP, cls)
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "dropped bi.fx_dashboard" in logged
    assert "bi.fx_report (denied)" in logged
