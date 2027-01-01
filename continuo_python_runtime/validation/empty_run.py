"""The ops around a team's own dbt run on no rows: ``write_empty_sql``, ``copy_if_exists`` and ``read_columns``.

In a release check the team's own dbt builds each changed dbt model and snapshot
in the candidate schema, from the SQL that was compiled against production. These
ops run before and after it in the same Job:

- ``write_empty_sql`` reads the node's compiled SQL (``CANDIDATE_SQL_PATH``), points
  each upstream of ``CANDIDATE_TABLES`` at the candidate schema as ``build_from_sql``
  does (:mod:`~continuo_python_runtime.validation.candidate_sql`), puts it inside a
  query that returns no row, and writes the result to ``EMPTY_SQL_PATH``. A ``;`` that
  ends the node's SQL ends that query, so dbt's own macro does with it what it does in
  production: a table fails, a view on Trino is built. A table the
  release check did not build, a source above all, is read where it is, so without
  that query dbt would load its rows. The op needs no login: it finds the engine
  from the installed adapter and never connects.
- ``copy_if_exists`` builds ``DBT_TARGET_SCHEMA``.``TABLE_NAME`` empty, with the columns of
  ``PROD_SCHEMA``.``TABLE_NAME``, when the login sees that table, and nothing when it
  does not. dbt never creates a snapshot's table again, so a snapshot starts from
  this copy.
- ``read_columns`` reports the columns of ``DBT_TARGET_SCHEMA``.``TABLE_NAME``, the table or
  view dbt built, and fails when it is not there: a dbt command that selects no
  node ends well and builds nothing. Given ``EMPTY_SQL_PATH``, the file ``write_empty_sql``
  wrote, it also reads the columns that SQL gives and compares them with the table's
  (:mod:`~continuo_python_runtime.validation.contract_fit`): it fails when a column of the
  model's enforced dbt contract is too small for its SQL, and warns when it can be. That
  file is for a model alone: a snapshot's table has production's columns, from no dbt contract.
  The op has a session of its own. SQL that needs dbt's (a ``sql_header``, the profile's
  ``search_path``, a database the profile attaches, a file of the project) is not compared
  when the warehouse answers that it cannot be read there, and the log says why. A table that
  the SQL names without its schema, and that both sessions find in different schemas, is read
  where this session finds it, so its sizes can be other ones than dbt's.
  Given ``PROD_SCHEMA``, which continuo sets for an incremental model, it also compares the
  table with production's of the same name
  (:mod:`~continuo_python_runtime.validation.table_changes`), and needs ``CANDIDATE_TABLES``, the
  upstreams the release check built too. A difference fails nothing.

Each block carries ``op``; ``copy_if_exists`` adds ``copied`` and ``read_columns`` adds
``columns``, a list of ``{"name", "data_type", "nullable"}`` in the engine's own type
names, ``warnings``, a list of sentences, and ``column_changes``, one entry for each column that
differs from production's table. ``columns`` is empty when the list is too long
for the block, which the log then says. Exit 0 when the op ran to its end; 1 when the
warehouse cannot be reached (``reason`` ``warehouse_unreachable``), when it fails a lookup, the
copy or the read of the SQL's columns, and when the table is not there (``reason``
``table_not_built``) or one of its columns is too small (``reason`` ``contract_too_small``); 2
when the op could not run (a bad input, SQL ``write_empty_sql`` refuses because it is not one
read query or hides the schema of a listed table, no adapter, missing adapter env, an
unexpected error).
"""
import json
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AdapterDiscoveryError,
    LiveColumn,
    TableIntrospection,
    TypeComparison,
    UnreadableQueryError,
    discover_adapter,
)

from continuo_python_runtime.validation.candidate_inputs import candidate_tables, read_local_file
from continuo_python_runtime.validation.candidate_sql import move_to_candidate_schema, split_last_semicolon
from continuo_python_runtime.validation.contract_fit import Comparison, compare
from continuo_python_runtime.validation.table_changes import CandidateSchema, changes_to_production
from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    LookupFailed,
    close_quietly,
    discover_and_check_env,
    emit,
    first_line,
    live_columns,
)

logger = logging.getLogger("validation_empty_run")

# The most lines a block has on one table's columns in a list. continuo cuts a node's message at
# 4,096 bytes, and the release page shows each warning.
_MAX_LINES = 10
# The most other columns that the last of those lines names.
_MAX_OTHERS = 50

# The most characters a block's list of a table's columns takes, with its list of changes: 500 to 1,100
# columns that do not change, by the length of their names. continuo's worker drops a whole block over
# 96 KiB, and its sentences with it.
_MAX_COLUMNS_TEXT = 64 * 1024


class _Failed(Exception):
    """The op ran and failed: *message*, with the block's *reason* and the *fields* the op still answers."""

    def __init__(self, message: str, reason: str = "", fields: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.fields = fields or {}


def _required(env: Mapping[str, str], name: str) -> str:
    if not env.get(name):
        raise InputError(f"missing required env var {name}")
    return env[name]


def _run(op: str, env: Mapping[str, str], nothing: dict[str, Any], do: Callable[[], dict[str, Any]]) -> int:
    """Run *do*, which returns the op's own keys; print the op's one block and return its exit code.

    A failed op's block carries *nothing*, the keys of an op that answered nothing, or what the
    op answered before it failed.
    """
    node_id = env.get("NODE_ID") or f"{env.get('DBT_TARGET_SCHEMA', '')}.{env.get('TABLE_NAME', '')}"
    answered = nothing
    try:
        fields = do()
    except _Failed as exc:
        code, message, reason, answered = 1, str(exc), exc.reason, {**nothing, **exc.fields}
    except LookupFailed as exc:
        code, message, reason = 1, str(exc), ""
    except (InputError, ValueError) as exc:
        code, message, reason = 2, str(exc), ""
    except Exception as exc:
        logger.exception("%s failed unexpectedly", op)
        code, message, reason = 2, f"unexpected error: {first_line(exc)}", ""
    else:
        emit("success", "", node_id, "", {"op": op, **fields})
        return 0
    logger.error("%s %s: %s", op, node_id, message)
    emit("error", message, node_id, reason, {"op": op, **answered})
    return code


def run_write_empty_sql(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``write_empty_sql`` against *env*; print its one block and return the exit code."""
    return _run("write_empty_sql", env, {}, lambda: _write_empty_sql(env, discover))


def _write_empty_sql(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, path = _required(env, "DBT_TARGET_SCHEMA"), _required(env, "EMPTY_SQL_PATH")
    sql, tables = read_local_file(env, "CANDIDATE_SQL_PATH"), candidate_tables(env)
    try:
        engine, _ = discover()
    except AdapterDiscoveryError as exc:
        raise InputError(str(exc)) from exc
    moved = move_to_candidate_schema(sql, tables, schema, engine=engine)
    query, semicolon = split_last_semicolon(moved, engine=engine)
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(f"select * from (\n{query}\n) as continuo_no_rows where 1 = 0{semicolon}\n")
        # The team's image reads the file as another user.
        os.chmod(path, 0o644)
    except OSError as exc:
        raise InputError(f"EMPTY_SQL_PATH {path!r} cannot be written: {exc}") from exc
    return {}


def run_copy_if_exists(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``copy_if_exists`` against *env*; print its one block and return the exit code."""
    return _run("copy_if_exists", env, {"copied": False}, lambda: _copy_if_exists(env, discover))


def _copy_if_exists(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, table = _required(env, "DBT_TARGET_SCHEMA"), _required(env, "TABLE_NAME")
    prod_schema = _required(env, "PROD_SCHEMA")

    def _copy(_engine: str, adapter: Any) -> dict[str, Any]:
        if live_columns(adapter, prod_schema, table) is None:
            logger.info("%s.%s does not exist yet: nothing to copy", prod_schema, table)
            return {"copied": False}
        try:
            adapter.build_empty_from_prod(schema, prod_schema, table)
        except Exception as exc:
            raise _Failed(f"could not copy {prod_schema}.{table}: {first_line(exc)}") from exc
        return {"copied": True}

    return _signed_in(env, discover, _copy)


def run_read_columns(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``read_columns`` against *env*; print its one block and return the exit code."""
    nothing: dict[str, Any] = {"columns": [], "warnings": [], "column_changes": []}
    return _run("read_columns", env, nothing, lambda: _read_columns(env, discover))


def _read_columns(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, table = _required(env, "DBT_TARGET_SCHEMA"), _required(env, "TABLE_NAME")
    sql = read_local_file(env, "EMPTY_SQL_PATH") if env.get("EMPTY_SQL_PATH") else None
    prod_schema = env.get("PROD_SCHEMA", "")
    candidate = CandidateSchema(schema, candidate_tables(env) if prod_schema else [])

    def _read(engine: str, adapter: Any) -> tuple[list[LiveColumn], Comparison, list[dict[str, Any]]]:
        columns = live_columns(adapter, schema, table)
        if columns is None:
            raise _Failed(
                f"the project's dbt command ended well but built no table or view {table} in the candidate "
                f"schema {schema}: it selected no node, or gave the table another name or place",
                "table_not_built",
            )
        found = Comparison({}, {}) if sql is None else _compared(adapter, table, sql, columns)
        if not prod_schema:
            return columns, found, []
        changes = changes_to_production(adapter, engine, prod_schema, candidate, table, columns, drops_a_view=True)
        return columns, found, changes

    columns, found, changes = _signed_in(env, discover, _read)
    warnings = _limit_and_log_the_rest(table, found.warnings)
    for warning in warnings:
        logger.warning("%s", warning)
    fields = {"columns": _listed(table, columns, changes), "warnings": warnings, "column_changes": changes}
    if found.refused:
        raise _Failed("\n".join(_limit_and_log_the_rest(table, found.refused)), "contract_too_small", fields)
    return fields


def _listed(table: str, columns: list[LiveColumn], changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*table*'s *columns* as its block lists them, or none when they and *changes* are too long for a block."""
    listed = [{"name": c.name, "data_type": c.data_type, "nullable": c.nullable} for c in columns]
    if len(json.dumps(listed)) + len(json.dumps(changes)) <= _MAX_COLUMNS_TEXT:
        return listed
    logger.warning("%s: the result block holds none of its %d columns, because the list is too long for it",
                   table, len(columns))
    return []


def _compared(adapter: TableIntrospection, table: str, sql: str, columns: list[LiveColumn]) -> Comparison:
    """What to say of *table*'s *columns* beside the ones its *sql*, as ``write_empty_sql`` wrote it, gives."""
    if not isinstance(adapter, TypeComparison):
        logger.warning("%s cannot compare the table %s with its SQL: it is no TypeComparison", type(adapter).__name__, table)
        return Comparison({}, {})
    try:
        given = adapter.query_columns(sql.rstrip().removesuffix(";"))
    except UnreadableQueryError as exc:
        # dbt has just built the table from this SQL, so the model is right, and what is missing
        # here is a part of dbt's own session.
        logger.warning("%s: its table is not compared with its SQL, because only dbt's own session can read that SQL: %s",
                       table, first_line(exc))
        return Comparison({}, {})
    except ValueError as exc:
        raise InputError(f"EMPTY_SQL_PATH holds no read query: {first_line(exc)}") from exc
    except Exception as exc:
        raise _Failed(f"could not read the columns the SQL of {table} gives: {first_line(exc)}") from exc
    return compare(adapter, table, given, columns)


def _limit_and_log_the_rest(table: str, said: Mapping[str, str]) -> list[str]:
    """What a block holds of *said*, a sentence for each of some columns of *table*.

    That is all of them, or the first ones and a line that names the other columns, whose
    sentences go to the log.
    """
    if len(said) <= _MAX_LINES:
        return list(said.values())
    shown, others = list(said.values())[:_MAX_LINES - 1], list(said)[_MAX_LINES - 1:]
    for column in others:
        logger.warning("%s", said[column])
    names = ", ".join(others[:_MAX_OTHERS]) + (", ..." if len(others) > _MAX_OTHERS else "")
    return [*shown, f"{table}: {len(others)} more columns like these: {names}"]


def _signed_in[T](env: Mapping[str, str], discover: Discover, do: Callable[[str, Any], T]) -> T:
    """What *do* returns for the engine's name and its adapter, signed in to the warehouse and closed after it."""
    engine, adapter_cls = discover_and_check_env(env, discover)
    if not issubclass(adapter_cls, TableIntrospection):
        raise InputError(f"the {engine!r} adapter cannot read a table's columns (table_columns)")
    try:
        adapter = adapter_cls.from_env()
    except Exception as exc:
        raise _Failed(f"warehouse_unreachable: {first_line(exc)}", "warehouse_unreachable") from exc
    try:
        return do(engine, adapter)
    finally:
        close_quietly(adapter)
