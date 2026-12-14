"""The ``tables_exist`` warehouse op.

``tables_exist`` answers, for each table of ``TABLES``, whether the warehouse
holds it, as the login of the pod sees it, and creates, changes and reads no
row. It asks the adapter for the table's columns
(:meth:`~continuo_engine_contract.port.TableIntrospection.table_columns`): a
``LookupError`` means the table is not there, and a view counts as a table. A
release check runs it with the login of the project that owns the tables, before
it plans which tables it builds from their production shape and which from their
code.

``TABLES`` is a JSON array of ``"<schema>.<name>"``, split on the first dot, each
asked about once, in order. The block carries ``op`` and ``tables``, one
``{"schema", "name", "present"}`` per table. The exit codes follow
:mod:`~continuo_python_runtime.validation.warehouse_read`: exit 0 when every
table was answered; exit 1 when the warehouse cannot be reached (``reason``
``warehouse_unreachable``) or a lookup fails for any other reason than a missing
table (``reason`` ``lookup_failed``), and the block then lists no table, since a
part of the answer would read as an answer; exit 2 when the op could not run (a
bad input, no adapter, an adapter that cannot read a table's columns, missing
adapter env, an unexpected error).
"""
import logging
from collections.abc import Mapping
from typing import Any

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    TableIntrospection,
    discover_adapter,
)

from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    close_quietly,
    discover_and_check_env,
    emit,
    first_line,
    json_list,
)

logger = logging.getLogger("validation_tables_exist")

_OP = "tables_exist"


def _tables_input(env: Mapping[str, str]) -> list[tuple[str, str]]:
    """``TABLES`` as ``(schema, name)`` pairs, split on the first dot, each once, in order."""
    pairs: list[tuple[str, str]] = []
    for entry in json_list(env, "TABLES", required=True):
        schema, dot, name = entry.partition(".")
        if not dot or not schema or not name:
            raise InputError(f"TABLES entry {entry!r} is not <schema>.<name>")
        if (schema, name) not in pairs:
            pairs.append((schema, name))
    return pairs


def _finish(
    env: Mapping[str, str], code: int, message: str, reason: str, tables: list[dict[str, Any]]
) -> int:
    """Print the block of an outcome with exit *code*; any code but 0 is an ``error`` block."""
    node_id = env.get("NODE_ID") or _OP
    status = "error" if code else "success"
    if code:
        logger.error("tables_exist %s: %s", node_id, message)
    emit(status, message, node_id, reason, {"op": _OP, "tables": tables})
    return code


def run_tables_exist(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``tables_exist`` against *env*; print its one block and return the exit code."""
    try:
        return _tables_exist(env, discover)
    except Exception as exc:
        logger.exception("tables_exist failed unexpectedly")
        return _finish(env, 2, f"unexpected error: {first_line(exc)}", "", [])


def _tables_exist(env: Mapping[str, str], discover: Discover) -> int:
    try:
        pairs = _tables_input(env)
        engine, adapter_cls = discover_and_check_env(env, discover)
    except InputError as exc:
        return _finish(env, 2, str(exc), "", [])
    if not issubclass(adapter_cls, TableIntrospection):
        return _finish(
            env, 2, f"the {engine!r} adapter cannot read a table's columns (table_columns)", "", []
        )
    try:
        adapter = adapter_cls.from_env()
    except Exception as exc:
        return _finish(env, 1, f"warehouse_unreachable: {first_line(exc)}", "warehouse_unreachable", [])
    tables: list[dict[str, Any]] = []
    try:
        for schema, name in pairs:
            try:
                adapter.table_columns(schema, name)
                present = True
            except LookupError:
                present = False
            except Exception as exc:
                return _finish(
                    env, 1, f"could not look up {schema}.{name}: {first_line(exc)}", "lookup_failed", []
                )
            tables.append({"schema": schema, "name": name, "present": present})
    finally:
        close_quietly(adapter)
    missing = [f"{t['schema']}.{t['name']}" for t in tables if not t["present"]]
    message = f"{len(missing)} of {len(tables)} tables are not there: {', '.join(missing)}" if missing else ""
    if missing:
        logger.info("tables_exist: %s", message)
    return _finish(env, 0, message, "", tables)
