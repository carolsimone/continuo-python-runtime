"""Fixtures for every suite of the repository: the root tests and the adapters' tests.

Each adapter's tests directory is its own `tests` package, so the root helper
`tests/odcs_builder.py` cannot be imported by name from there, and a relative
import between an adapter's modules resolves only for the first adapter pytest
collects in a session. The adapters' integration tests reach the helper through
the `write_contract` fixture, which loads it from its file, and run a node on
their real engine through `run_contract`.
"""
import contextlib
import importlib.util
import io
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.csv
import pyarrow.parquet
import pytest

from continuo_python_runtime.csv_source import CsvSourceReader
from continuo_python_runtime.harness import run_node

_ODCS_BUILDER = Path(__file__).resolve().parent / "tests" / "odcs_builder.py"


@pytest.fixture(scope="session")
def write_contract() -> Callable[..., Path]:
    """`tests/odcs_builder.write_contract`: write `<table>.odcs.yaml` for the node its fields describe.

    `write_contract(contracts_dir, **fields)` takes the fields of the runtime's
    `Node` (`schema`, `table`, `owner`, `reads`, `output_columns`, `mode_type`,
    `primary_key`, ...), creates the folder when it does not exist and returns
    the file's path.
    """
    spec = importlib.util.spec_from_file_location("odcs_builder", _ODCS_BUILDER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    writer: Callable[..., Path] = module.write_contract
    return writer


class _LocalCsv(CsvSourceReader):
    """The csv source of a node whose file is already on this disk."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def fetch_header_line(self, uri: str) -> str:
        return self._path.read_text().splitlines()[0]

    def fetch(self, uri: str, dest: Path) -> Path:
        dest.write_bytes(self._path.read_bytes())
        return dest


@pytest.fixture
def run_contract(write_contract, tmp_path) -> Callable[..., tuple[int, str]]:
    """Run one node through the harness on a real adapter; returns its exit code and result message.

    `run_contract(adapter, schema, table, columns, data)` writes the ODCS
    contract of a node with *columns*, whose rows are the Arrow table *data*,
    and runs it as its image would. *kind* is the node kind: a script node's
    script returns *data*, a csv node reads it from a csv file. *views* are the
    views the caller owns, handed over as the file `OWNED_VIEWS_PATH` names, and
    *fields* are further fields of the contract (`config`, `mode_type`, ...).
    """
    def run(adapter, schema, table, columns, data, *, kind="python-api", views=(), **fields):
        repo = tmp_path / uuid.uuid4().hex  # a new script file per run: Python caches bytecode per path
        (repo / "scripts").mkdir(parents=True)
        reader = None
        if kind == "python-csv":
            pa.csv.write_csv(data, repo / "rows.csv")
            reader = _LocalCsv(repo / "rows.csv")
            fields["reads"] = {"csv": "s3://bucket/rows.csv"}
        else:
            pa.parquet.write_table(data, repo / "rows.parquet")
            (repo / "scripts" / "node.py").write_text(
                "import pyarrow.parquet\n\n\n"
                f"def run(ctx):\n    return pyarrow.parquet.read_table({str(repo / 'rows.parquet')!r})\n"
            )
            fields["script"] = "scripts/node.py"
            if kind == "python-node":
                fields["reads"] = {"one": "select 1 as one"}
        write_contract(
            repo / "contracts", schema=schema, table=table, owner="m", schedule="daily",
            criticality="SECONDARY", kind=kind, output_columns=columns, **fields,
        )
        env = {
            "NODE_ID": f"{kind}.svc.{schema}.{table}", "TABLE_NAME": table, "TARGET_SCHEMA": schema,
            "CONTRACT_DIR": str(repo / "contracts"), "APP_ROOT": str(repo),
        }
        if views:
            owned: list[dict[str, Any]] = [{"schema": v.schema, "name": v.name, "sql": v.sql} for v in views]
            (repo / "views.json").write_text(json.dumps(owned))
            env["OWNED_VIEWS_PATH"] = str(repo / "views.json")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), _kept_open(adapter):
            code = run_node(env, adapter=adapter, reader=reader)
        block = out.getvalue().split("BEGIN===\n")[1].split("\n===CONTINUO")[0]
        return code, json.loads(block)["message"]

    return run


@contextlib.contextmanager
def _kept_open(adapter):
    """The harness closes the adapter it ran on; a test goes on with it."""
    adapter.close = lambda: None
    try:
        yield
    finally:
        del adapter.close
