"""The ``warehouse_check`` validation op.

``warehouse_check`` proves that a pod reaches the warehouse with the login it was
given: it connects through the installed adapter and runs one trivial query,
``SELECT 1``, and creates, changes and reads nothing else. It needs no candidate
schema and no input but the adapter's own connection env. A worker's start-up
check runs it in a short probe Job.

The block and the exit codes follow
:mod:`~continuo_python_runtime.validation.warehouse_read`: exit 0 when the
warehouse answered; exit 1, with ``reason`` ``warehouse_unreachable`` and the
driver's first line in the message, when the connection or the query failed;
exit 2 when the op could not run (no adapter, missing adapter env, an unexpected
error). The block carries ``op`` and ``engine``.
"""
import logging
from collections.abc import Mapping

from continuo_engine_contract.port import discover_adapter  # type: ignore[import-untyped]

from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    close_quietly,
    discover_and_check_env,
    emit,
    first_line,
)

logger = logging.getLogger("validation_warehouse_check")

# The query the check runs: every supported engine answers it, it reads no table
# and needs no schema.
TRIVIAL_QUERY = "SELECT 1"
_UNREACHABLE = "warehouse_unreachable"


def _finish(env: Mapping[str, str], engine: str, code: int, message: str = "", reason: str = "") -> int:
    """Print the block of an outcome with exit *code*; any code but 0 is an ``error`` block."""
    node_id = env.get("NODE_ID") or "warehouse_check"
    status = "error" if code else "success"
    if code:
        logger.error("warehouse_check %s: %s", node_id, message)
    emit(status, message, node_id, reason, {"op": "warehouse_check", "engine": engine})
    return code


def run_warehouse_check(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``warehouse_check`` against *env*; print its one block and return the exit code.

    Reads the adapter's ``required_env()`` from *env* (adapters connect from
    ``os.environ``, so the runner passes that). An unexpected error still
    prints one ``error`` block and returns 2.
    """
    try:
        return _warehouse_check(env, discover)
    except Exception as exc:
        logger.exception("warehouse_check failed unexpectedly")
        return _finish(env, "", 2, f"unexpected error: {first_line(exc)}")


def _warehouse_check(env: Mapping[str, str], discover: Discover) -> int:
    try:
        engine, adapter_cls = discover_and_check_env(env, discover)
    except InputError as exc:
        return _finish(env, "", 2, str(exc))
    try:
        adapter = adapter_cls.from_env()
    except Exception as exc:
        message = f"cannot connect to the warehouse (engine {engine!r}): {first_line(exc)}"
        return _finish(env, engine, 1, message, _UNREACHABLE)
    try:
        adapter.fetch(TRIVIAL_QUERY)
    except Exception as exc:
        message = f"the warehouse did not answer a trivial query (engine {engine!r}): {first_line(exc)}"
        return _finish(env, engine, 1, message, _UNREACHABLE)
    finally:
        close_quietly(adapter)
    return _finish(env, engine, 0)
