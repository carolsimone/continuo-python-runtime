"""The op ``script_types``: the columns and types a ``python-node``'s script gives, asked without any data.

The table of a Python node is always created from its contract, so the table
says nothing about the script. This op asks the script itself:

1. It reads the node's contract and script from the image, as a run does
   (``NODE_ID``, ``CONTRACT_DIR``, ``APP_ROOT``, ``CONTENT_HASH``).
2. It points each declared read at the candidate tables of ``CANDIDATE_TABLES`` in
   ``DBT_TARGET_SCHEMA`` and asks the warehouse for the read's columns and types,
   without a row (``EmptyReads.fetch_empty``).
3. It runs the script **twice** on that: with no rows (:func:`no_rows`), and with one
   made-up row (:func:`made_up_row`). A type counts only when both results agree on
   it. One run is not enough: ``sum([])`` is the whole number 0 in Python, whatever
   the column holds.

Both runs can agree and still be wrong, when neither type comes from the column.
Such a type is "not known" too:

* A column the warehouse states no type for has another type in each run, so nothing
  calculated from it agrees.
* A plain ``Decimal`` gets its size from its own value: 0 and 1 are both
  ``NUMERIC(1,0)``, and a real sum is larger.
* A number that the made-up row does not change can be what the script starts with:
  the 0 of a sum over the paid orders, when the made-up order is not paid.

The op tells facts only. It does not compare them with the contract, and it
writes nothing: the connection is closed before the script runs, and the
warehouse's login is out of the environment while it does, so a script that
signs in by itself cannot either.

A script that fails on no rows or on the made-up row is no failure of the op:
many a right script divides by the number of its rows. Its columns are then
"not known", with the error's first line.

The block carries ``op`` and ``columns``, a list of ``{"name", "data_type", "reason"}``:
first the contract's columns in their order, then any other the script gives.
``data_type`` is the type as a contract names it (``NUMERIC(38,2)``), or null when it
is not known, and ``reason`` says why. A text is ``TEXT``: Arrow keeps no length.
Exit 0 when the op ran to its end; 1 when the warehouse cannot be reached
(``reason`` ``warehouse_unreachable``), a read fails (``read_failed``) or the image does
not hold the release's content (``image_contract_mismatch``); 2 when the op could not
run (a bad input, a node of another kind, a read that is not one read query, no
adapter, an adapter that is no ``EmptyReads``, missing adapter env, an unexpected error).
"""
import contextlib
import datetime
import logging
import os
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    EmptyReads,
    discover_adapter,
    login_variables,
)

from continuo_python_runtime.content_check import check_image_contract
from continuo_python_runtime.context import RunContext
from continuo_python_runtime.contract.loader import load_contract_dir
from continuo_python_runtime.contract.model import Node
from continuo_python_runtime.errors import ContractError, ImageContractMismatch
from continuo_python_runtime.harness import execute_script, load_script, select_node
from continuo_python_runtime.types import contract_type
from continuo_python_runtime.validation.candidate_inputs import candidate_tables
from continuo_python_runtime.validation.candidate_sql import move_to_candidate_schema, split_last_semicolon
from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    OpFailed,
    discover_and_check_env,
    first_line,
    required,
    run_node_op,
    signed_in,
)

logger = logging.getLogger("validation_script_types")

_OP = "script_types"
# The two runs, in the words of a reason.
_NO_ROWS, _ONE_ROW = "with no rows", "with one made-up row"

# What a column of no known type is in the run with no rows. Most often it is a
# calculated number, and nearly all its digits are after the point, so a sum or a
# product with a column of a known size still gets a size that shows it.
_STAND_IN = pa.decimal128(10, 9)

_DAY = datetime.date(2026, 1, 1)
_TEN_O_CLOCK = datetime.time(10)
# One value for each kind of Arrow type, the same for every warehouse. A decimal
# gets the largest value of its size, so that a script that calculates with plain
# Python numbers gives a result with that many digits.
_VALUES: tuple[tuple[Callable[[pa.DataType], bool], Callable[[pa.DataType], Any]], ...] = (
    (pa.types.is_decimal, lambda t: Decimal("9" * (t.precision - t.scale) + "." + "9" * t.scale)),
    (pa.types.is_boolean, lambda t: True),
    (pa.types.is_integer, lambda t: 1),
    (pa.types.is_floating, lambda t: 0.5),
    (pa.types.is_string, lambda t: "x"),
    (pa.types.is_large_string, lambda t: "x"),
    (pa.types.is_binary, lambda t: b"x"),
    (pa.types.is_date, lambda t: _DAY),
    (pa.types.is_time, lambda t: _TEN_O_CLOCK),
    (
        pa.types.is_timestamp,
        lambda t: datetime.datetime.combine(_DAY, _TEN_O_CLOCK, datetime.timezone.utc if t.tz else None),
    ),
)


def no_rows(columns: pa.Table) -> pa.Table:
    """A table of the same columns with no rows, where a column of no known type is a number.

    In :func:`made_up_row` such a column has no type, and Arrow and polars then
    calculate with it as with a whole number. In the same shape in both runs, twice
    a calculated ``numeric`` of postgres would be a ``BIGINT``.
    """
    return pa.table({f.name: pa.nulls(0, _STAND_IN if pa.types.is_null(f.type) else f.type) for f in columns.schema})


def made_up_row(columns: pa.Table) -> pa.Table:
    """A table of the same columns with one row, made from their types alone.

    A column of a type with no value here (a list, a type the warehouse gave no
    size for) is empty in that row.
    """

    def one(t: pa.DataType) -> pa.Array:
        for is_kind, make in _VALUES:
            if is_kind(t):
                return pa.array([make(t)], t)
        # Not pa.array([None], t), which some types (a union) have no way to build.
        return pa.nulls(1, t)

    return pa.table({f.name: one(f.type) for f in columns.schema})


def run_script_types(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``script_types`` against *env*; print its one block and return the exit code."""
    return run_node_op(_OP, env, {"columns": []}, lambda: _script_types(env, discover))


def _script_types(env: Mapping[str, str], discover: Discover) -> dict[str, Any]:
    schema, tables = required(env, "DBT_TARGET_SCHEMA"), candidate_tables(env)
    node, app_root = _node(env)
    engine, adapter_cls = discover_and_check_env(env, discover)
    reads = {
        name: split_last_semicolon(move_to_candidate_schema(sql, tables, schema, engine=engine), engine=engine)[0]
        for name, sql in node.reads.items()
    }
    empty = signed_in(
        env, discover, EmptyReads, lambda adapter: {name: _columns_of(adapter, name, sql) for name, sql in reads.items()}
    )
    with _without_login(adapter_cls.required_env()):
        none = _ask(node, app_root, {name: no_rows(table) for name, table in empty.items()}, _NO_ROWS)
        one = _ask(node, app_root, {name: made_up_row(table) for name, table in empty.items()}, _ONE_ROW)
    declared = [column.name for column in node.output_columns]
    given = dict.fromkeys([*none.table.column_names, *one.table.column_names])
    untyped = [f"{name}.{f.name}" for name, table in empty.items() for f in table.schema if pa.types.is_null(f.type)]
    return {"columns": [
        _agreed(name, none, one, untyped) for name in [*declared, *(name for name in given if name not in declared)]
    ]}


def _node(env: Mapping[str, str]) -> tuple[Node, Path]:
    """The node *env* names, read from the image as a run reads it, and the root of its repository."""
    node_id = required(env, "NODE_ID")
    contract_dir = Path(env.get("CONTRACT_DIR") or "/app/contracts")
    app_root = Path(env["APP_ROOT"]) if env.get("APP_ROOT") else contract_dir.parent
    try:
        node = select_node(load_contract_dir(contract_dir, check_reads=False), node_id)
        if node.kind != "python-node":
            raise InputError(
                f"{node.relation} is a {node.kind} node: only the script of a python-node, which reads "
                "nothing but the warehouse, runs without data"
            )
        check_image_contract(node, app_root, env)
    except ImageContractMismatch as exc:
        raise OpFailed(exc.sentinel_message(), exc.reason) from exc
    except ContractError as exc:
        raise InputError(exc.sentinel_message()) from exc
    return node, app_root


def _columns_of(adapter: EmptyReads, name: str, sql: str) -> pa.Table:
    try:
        return adapter.fetch_empty(sql)
    except Exception as exc:
        raise OpFailed(f"the read {name!r} failed: {first_line(exc)}", "read_failed") from exc


@dataclass(frozen=True)
class _Given:
    """Stands in for the adapter of a run: answers each declared read with a table that is there already."""

    tables: Mapping[str, pa.Table]

    def fetch(self, sql: str) -> pa.Table:
        return self.tables[sql]


@dataclass(frozen=True)
class _Answer:
    """What the script gave in one run: its result, or why there is none."""

    run: str
    table: pa.Table = field(default_factory=lambda: pa.table({}))
    error: str = ""

    def unknown(self, name: str) -> str:
        """Why this run alone leaves the type of *name* open, or ``""`` when it names one."""
        if self.error:
            return f"the script failed {self.run}: {self.error}"
        times = self.table.column_names.count(name)
        if times == 0:
            return f"the script does not give this column {self.run}"
        if times > 1:  # a run with data refuses such a result
            return f"the script gives this column {times} times {self.run}"
        given = self.table.schema.field(name).type
        if pa.types.is_null(given):
            return f"the script gives no type {self.run}"
        if contract_type(given) is None:
            return f"a contract has no type for {given}"
        return ""


def _ask(node: Node, app_root: Path, inputs: Mapping[str, pa.Table], run: str) -> _Answer:
    """Run the node's script on *inputs*, one table per declared read, and return what it gives.

    The team's modules are imported anew, so nothing one run left in them
    reaches the other.
    """
    logger.info("running the script of %s %s", node.relation, run)
    context = RunContext(node, _Given({node.reads[name]: table for name, table in inputs.items()}))
    with _fresh_modules(app_root):
        try:
            with contextlib.redirect_stdout(sys.stderr):
                module = load_script(node, app_root)
            return _Answer(run, table=execute_script(module, context))
        except ContractError as exc:
            raise InputError(exc.sentinel_message()) from exc
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # sys.exit and a panic of polars are no Exception
            logger.info("the script of %s failed %s", node.relation, run, exc_info=True)
            line = first_line(exc)
            return _Answer(run, error=line if isinstance(exc, Exception) else f"{type(exc).__name__}: {line}")


def _agreed(name: str, none: _Answer, one: _Answer, untyped: list[str]) -> dict[str, Any]:
    """One entry of the block: the type both runs give, or why it is not known.

    *untyped* names the input columns of no known type. They can be the cause
    when the runs differ or one of them fails.
    """
    cause = f"; it can be because the warehouse states no type with a size for {', '.join(untyped)}" if untyped else ""
    data_type, reason = None, none.unknown(name) or one.unknown(name)
    if none.error or one.error:
        reason += cause
    elif not reason:
        empty, filled = none.table.column(name), one.table.column(name)
        data_type, other = contract_type(empty.type), contract_type(filled.type)
        reason = f"{data_type} {_NO_ROWS}, {other} {_ONE_ROW}{cause}" if data_type != other else _doubt(empty, filled)
    return {"name": name, "data_type": None if reason else data_type, "reason": reason}


def _doubt(empty: pa.ChunkedArray, filled: pa.ChunkedArray) -> str:
    """Why a number's type can be wrong although both runs give it, or ``""``.

    *empty* is the column with no rows in the input, *filled* with the made-up row.
    Only a value that is there without any input can mislead: it is the script's own.
    """
    values, t = empty.to_pylist(), empty.type
    if pa.types.is_decimal(t) and pa.array(values).type == t:
        return f"the size of {contract_type(t)} is only the one of the value the script gives {_NO_ROWS}"
    # pandas writes "no average" as a float without a value, whatever the column is.
    own = bool(values) if pa.types.is_floating(t) else any(value is not None for value in values)
    is_number = pa.types.is_integer(t) or pa.types.is_floating(t) or pa.types.is_decimal(t)
    # Compared as text, where a NaN equals a NaN.
    if is_number and own and str(values) == str(filled.to_pylist()):
        return "the made-up row does not change this number, which may be only what the script starts with"
    return ""


@contextlib.contextmanager
def _without_login(required_names: list[str]) -> Iterator[None]:
    """Take the variables the adapter signs in with out of the process's environment."""
    taken = {name: os.environ.pop(name) for name in login_variables(required_names, list(os.environ))}
    try:
        yield
    finally:
        os.environ.update(taken)


@contextlib.contextmanager
def _fresh_modules(app_root: Path) -> Iterator[None]:
    """Forget, at the end, the team's own modules that were imported inside.

    Installed packages stay, also in a virtual environment below *app_root*:
    some (numpy) cannot be imported twice in one process.
    """
    before, root = set(sys.modules), app_root.resolve()

    def is_the_teams(module: Any) -> bool:
        # A folder with no __init__.py is a package with no file, and it holds the
        # modules imported from it: left behind, it would hand them out again.
        file = getattr(module, "__file__", None)
        places = [Path(place) for place in ([file] if file else getattr(module, "__path__", ()))]
        return any("site-packages" not in p.parts and p.resolve().is_relative_to(root) for p in places)

    try:
        yield
    finally:
        # All are found before one goes: such a package asks its parent for its place.
        for name in [name for name in set(sys.modules) - before if is_the_teams(sys.modules[name])]:
            del sys.modules[name]
