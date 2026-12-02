"""Unit tests for the warehouse_check op: fake adapters, no warehouse."""
import contextlib
import io
import json
import logging

import pytest

from continuo_engine_contract import result
from continuo_engine_contract.port import AdapterDiscoveryError
from continuo_python_runtime.validation import warehouse_check
from tests.warehouse_read_fakes import adapter_class, run_op

CHECK = {"VALIDATION_OP": "warehouse_check"}


def _check(env, cls):
    return run_op(warehouse_check.run_warehouse_check, env, cls)


def test_a_warehouse_that_answers_passes_and_the_adapter_is_closed():
    cls = adapter_class("cascade")
    code, block = _check(CHECK, cls)
    assert code == 0
    assert block["status"] == "success" and block["failures"] == 0 and "reason" not in block
    assert block["op"] == "warehouse_check" and block["engine"] == "fake"
    assert block["unique_id"] == "warehouse_check" and block["message"] == ""
    assert cls.state.fetched == ["SELECT 1"]
    assert cls.state.closed == 1


def test_the_node_id_names_the_block_when_set():
    _, block = _check({**CHECK, "NODE_ID": "worker-check-warehouse"}, adapter_class("cascade"))
    assert block["unique_id"] == "worker-check-warehouse"


def test_a_warehouse_that_refuses_the_connection_fails_with_a_clear_message():
    cls = adapter_class("cascade", connect_error=OSError(
        'connection to server at "db.acme.internal" (10.0.0.7), port 5432 failed: Connection refused\n'
        "\tIs the server running on that host and accepting TCP/IP connections?"))
    code, block = _check(CHECK, cls)
    assert code == 1
    assert block["status"] == "error" and block["failures"] == 1
    assert block["reason"] == "warehouse_unreachable"
    assert block["message"] == (
        "cannot connect to the warehouse (engine 'fake'): connection to server at "
        '"db.acme.internal" (10.0.0.7), port 5432 failed: Connection refused'
    )
    assert block["op"] == "warehouse_check" and block["engine"] == "fake"
    assert cls.state.fetched == [] and cls.state.closed == 0


def test_a_warehouse_that_does_not_answer_the_query_fails_with_a_clear_message():
    cls = adapter_class("late_binding", fetch_error=RuntimeError(
        "HTTPConnectionPool(host='trino', port=8080): Max retries exceeded"))
    code, block = _check(CHECK, cls)
    assert code == 1
    assert block["status"] == "error" and block["reason"] == "warehouse_unreachable"
    assert block["message"] == (
        "the warehouse did not answer a trivial query (engine 'fake'): "
        "HTTPConnectionPool(host='trino', port=8080): Max retries exceeded"
    )
    assert cls.state.closed == 1


def test_missing_adapter_env_exits_2_before_connecting():
    cls = adapter_class("cascade", required_env=("POSTGRES_HOST", "POSTGRES_PASSWORD"))
    code, block = _check({**CHECK, "POSTGRES_HOST": "db"}, cls)
    assert code == 2
    assert block["status"] == "error" and "reason" not in block
    assert block["message"] == "missing required env for engine 'fake': POSTGRES_PASSWORD"
    assert block["op"] == "warehouse_check"
    assert cls.state.from_env_calls == 0


def test_a_discovery_failure_exits_2():
    def discover():
        raise AdapterDiscoveryError("no engine adapter installed")

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = warehouse_check.run_warehouse_check(dict(CHECK), discover=discover)
    block = json.loads(out.getvalue().splitlines()[-2])
    assert code == 2 and block["status"] == "error" and "reason" not in block
    assert block["message"] == "no engine adapter installed" and block["engine"] == ""


def test_an_unexpected_exception_still_prints_one_error_block(caplog):
    def discover():
        raise RuntimeError("boom")

    out = io.StringIO()
    with caplog.at_level(logging.ERROR, logger="validation_warehouse_check"), contextlib.redirect_stdout(out):
        code = warehouse_check.run_warehouse_check(dict(CHECK), discover=discover)
    block = json.loads(out.getvalue().splitlines()[-2])
    assert out.getvalue().count(result.SENTINEL_BEGIN) == 1
    assert code == 2 and block["status"] == "error" and block["message"] == "unexpected error: boom"
    assert any(r.exc_info for r in caplog.records)


@pytest.mark.parametrize("cls", [
    adapter_class("cascade", connect_error=OSError("refused")),
    adapter_class("cascade", fetch_error=OSError("reset")),
])
def test_a_failed_check_is_logged_at_error(caplog, cls):
    with caplog.at_level(logging.ERROR, logger="validation_warehouse_check"):
        _check(CHECK, cls)
    assert any("warehouse" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)
