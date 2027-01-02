"""What the warehouse ops share: their inputs, their one block and their adapter.

The ops ``warehouse_check`` (:mod:`~continuo_python_runtime.validation.warehouse_check`),
``tables_exist`` (:mod:`~continuo_python_runtime.validation.tables_exist`),
``check_seed`` (:mod:`~continuo_python_runtime.validation.check_seed`),
``read_columns`` (:mod:`~continuo_python_runtime.validation.empty_run`),
``dependents_check`` (:mod:`~continuo_python_runtime.validation.dependents_check`)
and ``probe_views`` (:mod:`~continuo_python_runtime.validation.probe_views`) read the
warehouse and change nothing; ``copy_if_exists``, of the same module as
``read_columns``, creates one empty table in a candidate schema; ``drop_dependents``
(:mod:`~continuo_python_runtime.validation.drop_dependents`) drops the objects an
operator acknowledged; ``write_empty_sql``, beside ``read_columns`` too, never signs in;
``script_types`` (:mod:`~continuo_python_runtime.validation.script_types`) reads only the
types of a Python node's queries, and runs the node's script on them. Each prints exactly one structured result block as the
last line on stdout (``continuo_engine_contract.result``) and returns the process
exit code: 0 when the op ran to its conclusion, 1 when the warehouse check fails,
a ``check`` stops, a seed check refuses or a drop fails, 2 when the op could not run (a bad input, no
adapter, missing adapter env, an unexpected error). The block's ``status`` is
``error`` in those two cases. A ``report``-mode ``dependents_check`` is the one
exception to the exit code: it exits 0 whatever happened, and its block still says
what did. Diagnostics go to stderr through ``logging``; stdout carries only the block.
"""
import json
import logging
from collections.abc import Callable, Mapping
from typing import Any, cast

from continuo_engine_contract import result  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AdapterDiscoveryError,
    EmptyReads,
    TableIntrospection,
    WarehouseAdapter,
)

logger = logging.getLogger("validation_warehouse_read")

Discover = Callable[[], tuple[str, type[WarehouseAdapter]]]

# Longest driver text kept in a block; the first line only, so a block stays small.
MAX_TEXT = 500


class InputError(Exception):
    """An input of the op is missing or malformed."""


class OpFailed(Exception):
    """The op ran and failed: *message*, with the block's *reason*."""

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


def required(env: Mapping[str, str], name: str) -> str:
    """The env var *name*; ``InputError`` naming it when it is unset or empty."""
    if not env.get(name):
        raise InputError(f"missing required env var {name}")
    return env[name]


def run_node_op(
    op: str, env: Mapping[str, str], nothing: dict[str, Any], do: Callable[[], dict[str, Any]]
) -> int:
    """Run *do*, which returns the op's own keys; print the op's one block and return its exit code.

    A failed op's block carries *nothing*, the keys of an op that answered nothing.
    """
    node_id = env.get("NODE_ID") or f"{env.get('DBT_TARGET_SCHEMA', '')}.{env.get('TABLE_NAME', '')}"
    try:
        fields = do()
    except (OpFailed, InputError, ValueError) as exc:
        code, message, reason = (1, str(exc), exc.reason) if isinstance(exc, OpFailed) else (2, str(exc), "")
    except Exception as exc:
        logger.exception("%s failed unexpectedly", op)
        code, message, reason = 2, f"unexpected error: {first_line(exc)}", ""
    else:
        emit("success", "", node_id, "", {"op": op, **fields})
        return 0
    logger.error("%s %s: %s", op, node_id, message)
    emit("error", message, node_id, reason, {"op": op, **nothing})
    return code


def seed_node_id(env: Mapping[str, str]) -> str:
    """``NODE_ID``, else ``<PROD_SCHEMA>.<TABLE_NAME>`` when both are set, else ``""``."""
    schema, table = env.get("PROD_SCHEMA", ""), env.get("TABLE_NAME", "")
    return env.get("NODE_ID") or (f"{schema}.{table}" if schema and table else "")


def seed_relation(env: Mapping[str, str]) -> tuple[str, str]:
    """The seed's production relation, ``(PROD_SCHEMA, TABLE_NAME)``; both are required."""
    for name in ("PROD_SCHEMA", "TABLE_NAME"):
        if not env.get(name):
            raise InputError(f"missing required env var {name}")
    return env["PROD_SCHEMA"], env["TABLE_NAME"]


def declared_drop_semantics(adapter_cls: type) -> str:
    """The adapter class's ``drop_semantics``, or ``""`` when it declares none (or not a string)."""
    declared = getattr(adapter_cls, "drop_semantics", "")
    return declared if isinstance(declared, str) else ""


def first_line(exc: BaseException) -> str:
    """The first line of an exception's text, at most ``MAX_TEXT`` characters, never empty."""
    text = str(exc).strip()
    line = text.splitlines()[0] if text else ""
    return (line or type(exc).__name__)[:MAX_TEXT]


def json_list(env: Mapping[str, str], name: str, *, required: bool) -> list[str]:
    """The env var *name* as a JSON array of strings; unset or empty is ``[]`` unless *required*."""
    raw = env.get(name, "")
    if not raw.strip():
        if required:
            raise InputError(f"missing required env var {name}")
        return []
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InputError(f"{name} is not valid JSON: {exc}") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InputError(f"{name} must be a JSON array of strings")
    return cast(list[str], value)


def emit(
    status: str, message: str, unique_id: str, reason: str, fields: dict[str, Any]
) -> None:
    """Print the op's one result block, the last line on stdout."""
    print(
        result.result_block(
            status, message, 1 if status == "error" else 0, unique_id, reason=reason, fields=fields
        ),
        flush=True,
    )


def discover_and_check_env(
    env: Mapping[str, str], discover: Discover
) -> tuple[str, type[WarehouseAdapter]]:
    """The installed adapter, after checking its required env is present in *env*."""
    try:
        engine, adapter_cls = discover()
    except AdapterDiscoveryError as exc:
        raise InputError(str(exc)) from exc
    missing = [name for name in adapter_cls.required_env() if not env.get(name)]
    if missing:
        raise InputError(f"missing required env for engine {engine!r}: {', '.join(missing)}")
    return engine, adapter_cls


# What an adapter must declare for an op that needs it, in the words of a refusal.
_CAPABILITIES: dict[type, str] = {
    TableIntrospection: "read a table's columns (table_columns)",
    EmptyReads: "tell the types of a read without a row (fetch_empty)",
}


def signed_in[T](
    env: Mapping[str, str], discover: Discover, capability: type, do: Callable[[Any], T]
) -> T:
    """What *do* returns for an adapter signed in to the warehouse, which is closed after it."""
    engine, adapter_cls = discover_and_check_env(env, discover)
    declares: bool = issubclass(adapter_cls, capability)
    if not declares:
        raise InputError(f"the {engine!r} adapter cannot {_CAPABILITIES[capability]}")
    try:
        adapter = adapter_cls.from_env()
    except Exception as exc:
        raise OpFailed(f"warehouse_unreachable: {first_line(exc)}", "warehouse_unreachable") from exc
    try:
        return do(adapter)
    finally:
        close_quietly(adapter)


def close_quietly(adapter: Any) -> None:
    """Close the adapter; a failure only logs, so it never masks the op's outcome."""
    try:
        adapter.close()
    except Exception as exc:
        logger.error("adapter close failed: %s", exc)
