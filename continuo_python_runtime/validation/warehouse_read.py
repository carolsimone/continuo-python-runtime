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
operator acknowledged; ``write_empty_sql``, beside ``read_columns`` too, never signs in. Each prints exactly one structured result block as the
last line on stdout (``continuo_engine_contract.result``) and returns the process
exit code: 0 when the op ran to its conclusion, 1 when the warehouse check fails,
a ``check`` stops, a seed check refuses or a drop fails, 2 when the op could not run (a bad input, no
adapter, missing adapter env, an unexpected error). The block's ``status`` is
``error`` in those two cases. A ``report``-mode ``dependents_check`` is the one
exception to the exit code: it exits 0 whatever happened, and its block still says
what did. Diagnostics go to stderr through ``logging``; stdout carries only the block.
"""
import contextlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from typing import Any, cast

from continuo_engine_contract import result  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AdapterDiscoveryError,
    LiveColumn,
    TableIntrospection,
    WarehouseAdapter,
)

logger = logging.getLogger("validation_warehouse_read")

Discover = Callable[[], tuple[str, type[WarehouseAdapter]]]

# Longest driver text kept in a block; the first line only, so a block stays small.
MAX_TEXT = 500


class InputError(Exception):
    """An input of the op is missing or malformed."""


class LookupFailed(Exception):
    """The warehouse did not answer a question about a table, which the message names."""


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


def quoted(schema: str, table: str) -> str:
    """``schema.table`` with both names in quotes, as Postgres, Trino and DuckDB read them."""
    return ".".join('"' + name.replace('"', '""') + '"' for name in (schema, table))


def live_columns(adapter: TableIntrospection, schema: str, table: str) -> list[LiveColumn] | None:
    """The columns of a table or view, or None when the login sees none of that name.

    Raises:
        LookupFailed: If the lookup fails for any other reason.
    """
    with looking_up(schema, table):
        try:
            return list(adapter.table_columns(schema, table))
        except LookupError:
            return None


@contextlib.contextmanager
def looking_up(schema: str, table: str) -> Iterator[None]:
    """Around a question to the adapter about ``schema.table``: each error of it becomes a :class:`LookupFailed`."""
    try:
        yield
    except Exception as exc:
        raise LookupFailed(f"could not look up {schema}.{table}: {first_line(exc)}") from exc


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


def close_quietly(adapter: Any) -> None:
    """Close the adapter; a failure only logs, so it never masks the op's outcome."""
    try:
        adapter.close()
    except Exception as exc:
        logger.error("adapter close failed: %s", exc)
