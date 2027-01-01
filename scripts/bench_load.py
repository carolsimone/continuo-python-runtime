"""Time a `replace` load on a real warehouse, at two table sizes.

Each sample replaces every row of a table that already holds as many. For
postgres a second round of samples follows, in which another connection reads the
table all the while and the longest time one read took is reported.

Start the engine's stack (tests/smoke/<engine>-stack), then:

    python scripts/bench_load.py postgres --port 15499 --out before.txt
    python scripts/bench_load.py trino --port 18080 --out before.txt
    python scripts/bench_load.py duckdb --port 15599 --out before.txt

Run it alone on the machine, on the old code and then on the new code, with the
same arguments. --out holds the commit of the current folder, the command, the
file the adapter was imported from (which says whose code was timed) and every
sample.
"""
from __future__ import annotations

import argparse
import inspect
import logging
import os
import shlex
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa

logger = logging.getLogger("bench_load")

COLUMNS = [
    {"name": "id", "type": "BIGINT", "nullable": False},
    {"name": "amount", "type": "NUMERIC(12,2)", "nullable": True},
    {"name": "note", "type": "VARCHAR(20)", "nullable": True},
]
TWO_INDEXES = {"indexes": [{"columns": ["id"], "unique": True}, {"columns": ["note"]}]}
# Rows per table: ten times apart, small enough that ten samples take seconds.
SIZES = {"postgres": (5_000, 50_000), "trino": (500, 5_000), "duckdb": (20_000, 200_000)}


def rows_of(count: int) -> pa.Table:
    return pa.table({
        "id": pa.array(range(count), pa.int64()),
        "amount": pa.array([Decimal(i % 9973) / 100 for i in range(count)], pa.decimal128(12, 2)),
        "note": pa.array([f"note {i % 1000}" for i in range(count)], pa.string()),
    })


def connect(engine: str, port: int) -> Any:
    """The engine's adapter, connected to the smoke stack on *port*."""
    if engine == "postgres":
        from continuo_postgres_adapter.adapter import PostgresAdapter as Adapter

        env = {"POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": str(port), "POSTGRES_DB": "warehouse",
               "POSTGRES_USER": "continuo", "POSTGRES_PASSWORD": "continuo"}
    elif engine == "trino":
        from continuo_trino_adapter.adapter import TrinoAdapter as Adapter

        env = {"TRINO_HOST": "127.0.0.1", "TRINO_PORT": str(port), "TRINO_CATALOG": "iceberg"}
    else:
        from continuo_duckdb_adapter.adapter import DuckDBAdapter as Adapter

        env = {"DUCKDB_CATALOG_HOST": "127.0.0.1", "DUCKDB_CATALOG_PORT": str(port),
               "DUCKDB_CATALOG_DB": "catalog", "DUCKDB_CATALOG_USER": "continuo",
               "DUCKDB_CATALOG_PASSWORD": "continuo", "DUCKDB_DATA_PATH": "s3://warehouse/lake/",
               "DUCKDB_S3_ENDPOINT": "127.0.0.1:19100", "DUCKDB_S3_USE_SSL": "false",
               "DUCKDB_S3_URL_STYLE": "path",
               "DUCKDB_S3_ACCESS_KEY_ID": "minioadmin", "DUCKDB_S3_SECRET_ACCESS_KEY": "minioadmin"}
    os.environ.update(env)
    return Adapter.from_env()


def replace(adapter: Any, schema: str, table: str, data: pa.Table, config: dict[str, Any]) -> None:
    """One replace run's write, as the harness asks for it: before contract 0.17.0 in two calls."""
    if "columns" in inspect.signature(adapter.load).parameters:
        adapter.load(schema, table, data, columns=COLUMNS, config=config)
    else:
        adapter.ensure_table(schema, table, COLUMNS, config=config)
        adapter.load(schema, table, data)


class Reader:
    """Reads the table over its own connection until it is stopped; keeps the longest read."""

    def __init__(self, adapter: Any, schema: str, table: str) -> None:
        self._adapter, self._sql = adapter, f'SELECT count(*) AS n FROM "{schema}"."{table}"'
        self._stop, self.longest = threading.Event(), 0.0
        self._thread = threading.Thread(target=self._read)

    def _read(self) -> None:
        while not self._stop.is_set():
            started = time.perf_counter()
            self._adapter.fetch(self._sql)
            self.longest = max(self.longest, time.perf_counter() - started)

    def __enter__(self) -> Reader:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join()


def samples_of(count: int, one: Callable[[], None]) -> list[float]:
    one()  # warm-up: the table exists and holds its rows
    times = []
    for _ in range(count):
        started = time.perf_counter()
        one()
        times.append(time.perf_counter() - started)
    return times


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(message)s")
    logger.setLevel(logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("engine", choices=sorted(SIZES))
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    adapter, schema = connect(args.engine, args.port), f"bench_{uuid.uuid4().hex[:8]}"
    lines = [
        f"commit {commit}", f"command python {shlex.join(sys.argv)}", f"code {inspect.getfile(type(adapter))}",
    ]
    layouts = {"no index": {}, "two indexes": TWO_INDEXES} if args.engine == "postgres" else {"no layout": {}}
    try:
        for rows in SIZES[args.engine]:
            data = rows_of(rows)
            for name, config in layouts.items():
                table = f"t_{rows}_{name.replace(' ', '_')}"
                times = samples_of(args.samples, lambda: replace(adapter, schema, table, data, config))
                lines.append(line_of(f"{args.engine} load, {rows} rows, {name}", times))
                if args.engine == "postgres":
                    other, waits = connect(args.engine, args.port), []
                    for _ in range(args.samples):
                        with Reader(other, schema, table) as reader:
                            replace(adapter, schema, table, data, config)
                        waits.append(reader.longest)
                    other.close()
                    lines.append(line_of(f"{args.engine} longest read during a load, {rows} rows, {name}", waits))
    finally:
        adapter.drop_schema(schema)
        adapter.close()
    args.out.write_text("\n".join(lines) + "\n")
    logger.info("%s", "\n".join(lines))


def line_of(name: str, seconds: list[float]) -> str:
    millis = [value * 1000 for value in seconds]
    return (f"{name}: median {statistics.median(millis):.1f} ms, min {min(millis):.1f}, max {max(millis):.1f}; "
            f"samples {' '.join(f'{value:.1f}' for value in millis)}")


if __name__ == "__main__":
    main()
