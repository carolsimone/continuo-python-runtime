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
  node ends well and builds nothing.

Each block carries ``op``; ``copy_if_exists`` adds ``copied`` and ``read_columns`` adds
``columns``, a list of ``{"name", "data_type", "nullable"}`` in the engine's own type
names. Exit 0 when the op ran to its end; 1 when the warehouse cannot be reached
(``reason`` ``warehouse_unreachable``), a lookup or the copy fails, or the table is not
there (``reason`` ``table_not_built``); 2 when the op could not run (a bad input, SQL
that is not one read query or hides the schema of a listed table, no adapter, missing adapter env, an unexpected error).
"""
import logging
import os
from collections.abc import Mapping
from typing import Any

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AdapterDiscoveryError,
    LiveColumn,
    TableIntrospection,
    discover_adapter,
)

from continuo_python_runtime.validation.candidate_inputs import candidate_tables, read_local_file
from continuo_python_runtime.validation.candidate_sql import move_to_candidate_schema, split_last_semicolon
from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    OpFailed,
    first_line,
    required,
    run_node_op,
    signed_in,
)

logger = logging.getLogger("validation_empty_run")


def run_write_empty_sql(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``write_empty_sql`` against *env*; print its one block and return the exit code."""
    return run_node_op("write_empty_sql", env, {}, lambda: _write_empty_sql(env, discover))


def _write_empty_sql(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, path = required(env, "DBT_TARGET_SCHEMA"), required(env, "EMPTY_SQL_PATH")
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
    return run_node_op("copy_if_exists", env, {"copied": False}, lambda: _copy_if_exists(env, discover))


def _copy_if_exists(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, table = required(env, "DBT_TARGET_SCHEMA"), required(env, "TABLE_NAME")
    prod_schema = required(env, "PROD_SCHEMA")

    def _copy(adapter: Any) -> dict[str, Any]:
        if _columns(adapter, prod_schema, table) is None:
            logger.info("%s.%s does not exist yet: nothing to copy", prod_schema, table)
            return {"copied": False}
        try:
            adapter.build_empty_from_prod(schema, prod_schema, table)
        except Exception as exc:
            raise OpFailed(f"could not copy {prod_schema}.{table}: {first_line(exc)}") from exc
        return {"copied": True}

    return signed_in(env, discover, TableIntrospection, _copy)


def run_read_columns(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``read_columns`` against *env*; print its one block and return the exit code."""
    return run_node_op("read_columns", env, {"columns": []}, lambda: _read_columns(env, discover))


def _read_columns(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, table = required(env, "DBT_TARGET_SCHEMA"), required(env, "TABLE_NAME")
    columns = signed_in(env, discover, TableIntrospection, lambda adapter: _columns(adapter, schema, table))
    if columns is None:
        raise OpFailed(
            f"the project's dbt command ended well but built no table or view {table} in the candidate "
            f"schema {schema}: it selected no node, or gave the table another name or place",
            "table_not_built",
        )
    return {"columns": [{"name": c.name, "data_type": c.data_type, "nullable": c.nullable} for c in columns]}


def _columns(adapter: TableIntrospection, schema: str, table: str) -> list[LiveColumn] | None:
    """The columns of a table or view, or None when the login sees none of that name."""
    try:
        return list(adapter.table_columns(schema, table))
    except LookupError:
        return None
    except Exception as exc:
        raise OpFailed(f"could not look up {schema}.{table}: {first_line(exc)}") from exc
