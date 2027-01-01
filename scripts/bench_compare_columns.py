"""Time the two ops that give a release check the empty table of a node that keeps its rows.

``read_columns`` reads the table a team's own dbt built, and ``build_from_columns``
builds the one of a Python node. Each sample runs one op as its Job does, with a
connection of its own, beside a production table of the same name and columns. Two
table widths, and the number of statements one op sends to the warehouse.

Start the engine's stack (tests/smoke/<engine>-stack), then:

    python scripts/bench_compare_columns.py postgres --port 15499 --out before.txt
    python scripts/bench_compare_columns.py trino --port 18080 --out before.txt
    python scripts/bench_compare_columns.py duckdb --port 15599 --out before.txt

Run it alone on the machine, on the old code and then on the new code, with the
same arguments. --out holds the commit of the current folder, the command, the
file the ops were imported from (which says whose code was timed) and every
sample.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bench_load import connect

from continuo_engine_contract.queries import listening_to_queries
from continuo_python_runtime.validation import empty_run, runner

logger = logging.getLogger("bench_compare_columns")

# Columns per table, twenty times apart.
WIDTHS = (10, 200)
TYPES = ("BIGINT", "NUMERIC(12,2)", "VARCHAR(20)")
TABLE = "wide"


def columns_of(width: int) -> list[dict[str, Any]]:
    return [{"name": f"column_{i}", "type": TYPES[i % len(TYPES)], "nullable": True} for i in range(width)]


def ops_of(engine: str, adapter: Any, prod: str, candidate: str, folder: Path, width: int) -> dict[str, Callable[[], None]]:
    """Both ops on a table of *width* columns, which production holds with the same columns."""
    columns = columns_of(width)
    for schema in (prod, candidate):
        adapter.ensure_schema(schema)
        adapter.build_empty_from_columns(schema, TABLE, columns, {})
    sql, spec = folder / f"{width}.sql", folder / f"{width}.json"
    casts = ", ".join(f'CAST(NULL AS {column["type"]}) AS "{column["name"]}"' for column in columns)
    sql.write_text(f"select * from (\nselect {casts}\n) as continuo_no_rows where 1 = 0\n", encoding="utf-8")
    spec.write_text(json.dumps({"reads": [], "output_columns": columns}), encoding="utf-8")
    shared = {"NODE_ID": "bench", "TABLE_NAME": TABLE, "DBT_TARGET_SCHEMA": candidate, "PROD_SCHEMA": prod,
              "CANDIDATE_TABLES": "[]"}
    # The workspace installs three adapters, and an image one.
    runner.discover_adapter = lambda: (engine, type(adapter))

    def read_columns() -> None:
        env = {**os.environ, **shared, "VALIDATION_OP": "read_columns", "EMPTY_SQL_PATH": str(sql)}
        if code := empty_run.run_read_columns(env, discover=runner.discover_adapter):
            raise RuntimeError(f"read_columns ended with {code}")

    def build_from_columns() -> None:
        os.environ.update(shared, VALIDATION_OP="build_from_columns", CANDIDATE_SPEC_PATH=str(spec))
        runner.main()

    return {"read_columns": read_columns, "build_from_columns": build_from_columns}


def samples_of(count: int, op: Callable[[], None]) -> tuple[list[float], int]:
    """How long each of *count* runs of *op* took, and how many statements one sent."""
    sent: list[Any] = []
    with contextlib.redirect_stdout(io.StringIO()):
        with listening_to_queries(sent.append):
            op()  # warm-up
        times = []
        for _ in range(count):
            started = time.perf_counter()
            op()
            times.append(time.perf_counter() - started)
    return times, len(sent)


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.ERROR, format="%(message)s")
    logger.setLevel(logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("engine", choices=("duckdb", "postgres", "trino"))
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    lines = [f"commit {commit}", f"command python {shlex.join(sys.argv)}", f"code {empty_run.__file__}"]
    adapter, name = connect(args.engine, args.port), f"bench_{uuid.uuid4().hex[:8]}"
    prod, candidate = name, f"_candidate_{name}"
    try:
        with tempfile.TemporaryDirectory() as folder:
            for width in WIDTHS:
                for op, run in ops_of(args.engine, adapter, prod, candidate, Path(folder), width).items():
                    times, statements = samples_of(args.samples, run)
                    millis = [value * 1000 for value in times]
                    lines.append(
                        f"{args.engine} {op}, {width} columns: median {statistics.median(millis):.1f} ms, "
                        f"min {min(millis):.1f}, max {max(millis):.1f}; statements {statements}; "
                        f"samples {' '.join(f'{value:.1f}' for value in millis)}"
                    )
    finally:
        adapter.drop_schema(prod)
        adapter.drop_schema(candidate)
        adapter.close()
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("%s", "\n".join(lines))


if __name__ == "__main__":
    main()
