"""The ``check_seed`` warehouse op: a changed seed's candidate table is empty, and its values fit.

A release check builds a changed seed's candidate table with no rows: the
project's own dbt creates it, with production's types, and loads nothing. This
op runs next, as the seed's validation Job, with the login of the seed's project,
which owns the table. It creates, changes and writes nothing, in this order:

1. It reads the seed check file at ``SEED_CHECK_PATH``, which the release's
   compile wrote and the worker staged: a JSON object of ``version`` (1),
   ``csv`` (the seed's CSV text), ``delimiter`` and ``column_types`` (the
   seed's declared types, by CSV column). A seed of a project the release check
   did not compile has none, and ``SEED_CHECK_PATH`` is unset: the op then
   only confirms that its table is empty.
2. It confirms that the candidate table ``DBT_TARGET_SCHEMA``.``TABLE_NAME``
   holds no row (:meth:`~continuo_engine_contract.port.TableIntrospection.has_rows`).
   Every project's login may read every candidate schema, so a row there could
   be read by a project that may not read the seed in production; a table that
   holds one fails the op, naming the seed, whatever put it there.
3. It reads the table's column types
   (:meth:`~continuo_engine_contract.port.TableIntrospection.table_columns`) and
   checks every CSV value against its table type and its declared type
   (:mod:`~continuo_python_runtime.validation.seed_values`), since no engine
   sees the values in an empty table.

The block carries ``op`` and ``refused`` (how many values do not fit). Exit 0
when the table is empty and every value fits; exit 1 when the warehouse cannot
be reached (``reason`` ``warehouse_unreachable``), the table is missing
(``seed_table_missing``), it holds rows (``seed_table_not_empty``), a lookup
fails (``lookup_failed``) or a value does not fit (``seed_value_refused``, the
message counting them and naming the first by its column, CSV line and value,
the one value of the seed the release check keeps); exit 2
when the op could not run (a bad input, no adapter, an adapter that cannot read
a table's columns and rows, missing adapter env, an unexpected error).
"""
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    TableIntrospection,
    discover_adapter,
)

from continuo_python_runtime.validation.seed_values import refusals
from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    close_quietly,
    discover_and_check_env,
    emit,
    first_line,
)

logger = logging.getLogger("validation_check_seed")

_OP = "check_seed"
_SEED_CHECK_VERSION = 1


@dataclass(frozen=True)
class SeedCheckFile:
    """What the release's compile copied of one seed: its CSV text, its
    delimiter and its declared column types, by CSV column."""

    csv: str
    delimiter: str
    column_types: dict[str, str]


def _seed_check_file(env: Mapping[str, str]) -> SeedCheckFile | None:
    """The seed check file at ``SEED_CHECK_PATH``, or None when the env var is unset or empty."""
    path = env.get("SEED_CHECK_PATH", "")
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InputError(f"the seed check file {path!r} cannot be read: {exc}") from exc
    if not isinstance(doc, dict):
        raise InputError("the seed check file must be a JSON object")
    if doc.get("version") != _SEED_CHECK_VERSION:
        raise InputError(
            f"the seed check file has version {doc.get('version')!r}, and this runtime reads version "
            f"{_SEED_CHECK_VERSION}"
        )
    csv_text, delimiter, column_types = doc.get("csv"), doc.get("delimiter"), doc.get("column_types")
    if not isinstance(csv_text, str):
        raise InputError("the seed check file's csv must be a string")
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise InputError("the seed check file's delimiter must be one character")
    if not isinstance(column_types, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in column_types.items()
    ):
        raise InputError("the seed check file's column_types must map column names to type names")
    return SeedCheckFile(csv_text, delimiter, column_types)


def _finish(env: Mapping[str, str], code: int, message: str, reason: str, refused: int) -> int:
    """Print the block of an outcome with exit *code*; any code but 0 is an ``error`` block."""
    node_id = env.get("NODE_ID") or env.get("TABLE_NAME") or _OP
    status = "error" if code else "success"
    if code:
        logger.error("check_seed %s: %s", node_id, message)
    emit(status, message, node_id, reason, {"op": _OP, "refused": refused})
    return code


def run_check_seed(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``check_seed`` against *env*; print its one block and return the exit code.

    The runner has checked that ``DBT_TARGET_SCHEMA`` names a candidate schema.
    """
    try:
        return _check_seed(env, discover)
    except Exception as exc:
        logger.exception("check_seed failed unexpectedly")
        return _finish(env, 2, f"unexpected error: {first_line(exc)}", "", 0)


def _check_seed(env: Mapping[str, str], discover: Discover) -> int:
    try:
        for name in ("DBT_TARGET_SCHEMA", "TABLE_NAME"):
            if not env.get(name):
                raise InputError(f"missing required env var {name}")
        seed_file = _seed_check_file(env)
        engine, adapter_cls = discover_and_check_env(env, discover)
    except InputError as exc:
        return _finish(env, 2, str(exc), "", 0)
    if not issubclass(adapter_cls, TableIntrospection):
        return _finish(
            env, 2, f"the {engine!r} adapter cannot read a table's columns and rows (table_columns, has_rows)", "", 0
        )
    schema, table = env["DBT_TARGET_SCHEMA"], env["TABLE_NAME"]
    seed = env.get("NODE_ID") or table
    try:
        adapter = adapter_cls.from_env()
    except Exception as exc:
        return _finish(env, 1, f"warehouse_unreachable: {first_line(exc)}", "warehouse_unreachable", 0)
    try:
        try:
            holds_rows = adapter.has_rows(schema, table)
            table_types = {column.name: column.data_type for column in adapter.table_columns(schema, table)}
        except LookupError:
            return _finish(
                env, 1,
                f"seed {seed}: its candidate table {schema}.{table} does not exist, so its seed build did not "
                "create it",
                "seed_table_missing", 0,
            )
        except Exception as exc:
            return _finish(
                env, 1, f"could not look up {schema}.{table}: {first_line(exc)}", "lookup_failed", 0
            )
    finally:
        close_quietly(adapter)
    if holds_rows:
        return _finish(
            env, 1,
            f"seed {seed}: its candidate table {schema}.{table} holds rows, and a release check keeps every "
            "candidate table empty; the seed's load inserted them: the project's own load_csv_rows macro, a "
            "post-hook of the seed or its seed command",
            "seed_table_not_empty", 0,
        )
    if seed_file is None:
        logger.info("check_seed %s: the candidate table is empty; no seed check file, so no value is checked", seed)
        return _finish(env, 0, "", "", 0)
    found = refusals(seed_file.csv, seed_file.delimiter, seed_file.column_types, table_types)
    if found:
        # The message names one value only: it stays in the release's result
        # after the check, which keeps no other row of the seed.
        if len(found) == 1:
            message = f"seed {seed}: a value does not fit its column's type: {found[0]}"
        else:
            message = f"seed {seed}: {len(found)} values do not fit their column's type; the first: {found[0]}"
        return _finish(env, 1, message, "seed_value_refused", len(found))
    logger.info("check_seed %s: the candidate table is empty and every value fits", seed)
    return _finish(env, 0, "", "", 0)
