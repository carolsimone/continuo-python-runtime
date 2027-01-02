"""The validation ops and the harness through the image's entry point, against postgres:16.

Each test starts a fresh process the way the container does (``continuo-runtime
validation-op`` and ``continuo-runtime run``) with an environment built from
scratch: PATH, HOME and the stack's settings, nothing of the developer's shell.
The development environment installs every engine's adapter, while an image
installs one, so the process restricts adapter discovery to postgres before it
hands over to ``continuo_python_runtime.cli.main``; everything after that is the
real entry point.

The stdout contract under test: the process writes exactly one sentinel-framed
JSON result block and nothing else to stdout; diagnostics go to stderr.

Run the stack first:
    docker compose -f tests/smoke/postgres-stack/docker-compose.yml up -d --wait
"""
import contextlib
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg2
import pytest

from continuo_engine_contract import result
from continuo_postgres_adapter.adapter import PostgresAdapter
from continuo_python_runtime.contract.loader import load_contract_dir
from continuo_python_runtime.hash_inputs import gather_hash_inputs
from continuo_python_runtime.hashing import hash_parts

from .test_integration_postgres_conformance import PG

pytestmark = pytest.mark.integration

# The same text is in the entry-point tests of postgres, trino and duckdb
# (tests/test_entrypoint_shims.py checks the copies agree): each adapter test
# directory is its own pytest package, so there is no helper to share. The
# development venv installs all three adapters while an image installs one, and
# discovery refuses several, so the process keeps only the engine named in
# argv[1] before it runs the real CLI.
_SHIM = (
    "import sys\n"
    "import continuo_engine_contract.port as port\n"
    "real = port.entry_points\n"
    "port.entry_points = lambda **kw: [e for e in real(**kw) if e.name == sys.argv[1]]\n"
    "from continuo_python_runtime import cli\n"
    "sys.exit(cli.main(sys.argv[2:]))\n"
)

_ENGINE_ENV = {
    "POSTGRES_HOST": "localhost", "POSTGRES_PORT": str(PG["port"]), "POSTGRES_DB": PG["dbname"],
    "POSTGRES_USER": PG["user"], "POSTGRES_PASSWORD": PG["password"],
}


# What the engine is called in a span (`db.system.name`).
SYSTEM = "postgresql"


def _entrypoint(command: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    """Run ``continuo-runtime <command>`` with *env* plus PATH and HOME only."""
    clean = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **_ENGINE_ENV, **env}
    return subprocess.run(
        [sys.executable, "-c", _SHIM, "postgres", command],
        env=clean, capture_output=True, text=True, timeout=120,
    )


def _block(proc: subprocess.CompletedProcess) -> dict:
    """The one result block on stdout; stdout holds nothing else."""
    lines = proc.stdout.splitlines()
    assert len(lines) == 3, f"stdout is not exactly one block: {proc.stdout!r}\nstderr: {proc.stderr}"
    assert lines[0] == result.SENTINEL_BEGIN and lines[2] == result.SENTINEL_END
    return json.loads(lines[1])


def _telemetry(folder: Path) -> list[tuple[str, int | None]]:
    """The name and the rows of each query and of the code start in *folder*'s one file, in the order written.

    A query is written when it is sent and again when it ended. It has its place by the second line.
    """
    (file,) = folder.iterdir()
    found = []
    sent = {}
    for line in file.read_text(encoding="utf-8").splitlines():
        (resource,) = json.loads(line)["resourceSpans"]
        (scope,) = resource["scopeSpans"]
        (span,) = scope["spans"]
        assert int(span["startTimeUnixNano"]) <= int(span["endTimeUnixNano"]) and span["status"] == {}
        values = {a["key"]: next(iter(a["value"].values())) for a in span.get("attributes", [])}
        if span["name"] == "query sent":
            sent[span["traceId"]] = values
            continue
        rows = values.pop("db.response.returned_rows", None)
        found.append((span["name"], None if rows is None else int(rows)))
        if span["name"] != "node code starts":
            kind, _, table = span["name"].partition(" ")
            target = {"db.collection.name": table} if table else {}
            assert values == {"db.system.name": SYSTEM, "db.operation.name": kind, **target}
            assert sent.pop(span["traceId"]) == {"continuo.query.kind": kind, **target}
    assert sent == {}, "a query was sent and never ended"
    return found


def _node_repo(root: Path, write_contract, schema: str) -> dict[str, str]:
    """A node that reads ``schema.src`` and writes ``schema.t``; returns the run's environment."""
    (root / "scripts").mkdir()
    (root / "scripts" / "t.py").write_text("def run(ctx):\n    return ctx.read('ids')\n")
    write_contract(
        root / "contracts",
        schema=schema, table="t", owner="m", schedule="daily",
        criticality="SECONDARY", script="scripts/t.py",
        reads={"ids": f"select id from {schema}.src"},
        output_columns=[{"name": "id", "type": "INTEGER", "nullable": False}],
    )
    folder = root / "node-telemetry"
    folder.mkdir()
    return {
        "NODE_ID": f"python-node.svc.{schema}.t", "TABLE_NAME": "t", "TARGET_SCHEMA": schema,
        "CONTRACT_DIR": str(root / "contracts"), "APP_ROOT": str(root),
        "CONTINUO_NODE_TELEMETRY_FOLDER": str(folder),
    }


def _released_content_hash(repo: Path) -> str:
    """The content_hash the release records for the repository's only node, from its files as they are now."""
    (node,) = load_contract_dir(repo / "contracts")
    inputs = gather_hash_inputs(node, repo)
    return hash_parts(node, inputs.primary, inputs.units)["content_hash"]


def _connect():
    conn = psycopg2.connect(**PG)
    conn.autocommit = True
    return conn


def _query(sql: str, *params) -> list[tuple]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())
    finally:
        conn.close()


@pytest.fixture
def estate() -> Iterator[tuple[str, str]]:
    """A seed with a continuo view in schema ``s``, and a view of another owner in schema ``b``."""
    suffix = uuid.uuid4().hex[:10]
    s, b = f"ep_{suffix}", f"epb_{suffix}"
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE ROLE "{b}" NOLOGIN')
            cur.execute(f'CREATE SCHEMA "{s}"')
            cur.execute(f'CREATE SCHEMA "{b}" AUTHORIZATION "{b}"')
            cur.execute(f'CREATE TABLE "{s}".seed (id int)')
            cur.execute(f'CREATE VIEW "{s}".v AS SELECT id FROM "{s}".seed')
            cur.execute(f'CREATE VIEW "{b}".bi_v AS SELECT id FROM "{s}".seed')
            cur.execute(f'ALTER VIEW "{b}".bi_v OWNER TO "{b}"')
        yield s, b
    finally:
        with conn.cursor() as cur:
            for schema in (s, b):
                with contextlib.suppress(psycopg2.Error):
                    cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP OWNED BY "{b}"')
            with contextlib.suppress(psycopg2.Error):
                cur.execute(f'DROP ROLE IF EXISTS "{b}"')
        conn.close()


def _seed_env(s: str, **extra: str) -> dict[str, str]:
    return {
        "VALIDATION_OP": "dependents_check", "DEPENDENTS_CHECK_MODE": "check",
        "DEPENDENTS_CHECK_ENGINE_FAMILY": "schema_bound", "PROD_SCHEMA": s, "TABLE_NAME": "seed",
        "DEPENDENTS_CHECK_ALLOWED": json.dumps([f"{s}.v"]), **extra,
    }


def test_dependents_check_stops_on_a_view_outside_the_allowed_set(estate):
    s, b = estate
    proc = _entrypoint("validation-op", _seed_env(s))
    block = _block(proc)
    assert proc.returncode == 1
    assert (block["status"], block["reason"], block["op"]) == ("error", "unowned_dependents", "dependents_check")
    assert block["failures"] == 1 and block["checked"] is True and block["completeness"] == "exact"
    assert {(d["schema"], d["name"], d["allowed"]) for d in block["dependents"]} == {(s, "v", True), (b, "bi_v", False)}
    assert "unowned_dependents" in proc.stderr


def test_dependents_check_passes_once_the_view_is_acknowledged(estate):
    s, b = estate
    proc = _entrypoint("validation-op", _seed_env(s, DEPENDENTS_CHECK_ACKNOWLEDGED=json.dumps([f"{b}.bi_v"])))
    block = _block(proc)
    assert proc.returncode == 0
    assert (block["status"], block["op"], block["failures"]) == ("success", "dependents_check", 0)
    assert "reason" not in block and all(d["allowed"] for d in block["dependents"])


def test_probe_views_reports_a_view_that_cannot_be_read_and_exits_0(estate):
    s, b = estate
    proc = _entrypoint("validation-op", {"VALIDATION_OP": "probe_views", "PROBE_VIEWS": json.dumps([f"{s}.v", f"{b}.bi_v"])})
    block = _block(proc)
    assert proc.returncode == 0
    assert (block["status"], block["op"], block["checked"]) == ("success", "probe_views", True)
    # The continuo role does not own bi_v, so reading it fails.
    assert [(v["name"], v["ok"]) for v in block["views"]] == [("v", True), ("bi_v", False)]
    assert "permission denied" in block["views"][1]["error"]
    assert "bi_v" in proc.stderr


@pytest.mark.parametrize("env,op", [
    ({"VALIDATION_OP": "dependents_check", "DEPENDENTS_CHECK_MODE": "drop"}, "dependents_check"),
    ({"VALIDATION_OP": "probe_views", "PROBE_VIEWS": '"bi.x"'}, "probe_views"),
    ({"VALIDATION_OP": "drop_dependents", "DROP_DEPENDENTS_OBJECTS": '"bi.x"'}, "drop_dependents"),
])
def test_a_bad_input_exits_2_and_the_process_does_not_ask_for_a_candidate_schema(env, op):
    proc = _entrypoint("validation-op", env)
    block = _block(proc)
    assert proc.returncode == 2
    assert (block["status"], block["op"], block["failures"]) == ("error", op, 1)
    assert "reason" not in block and block["message"]
    # The test's env has no DBT_TARGET_SCHEMA; a process that asked for it would
    # fail with a block naming the variable instead of reporting the bad input.
    assert "DBT_TARGET_SCHEMA" not in block["message"]
    assert block["message"] in proc.stderr


def test_the_harness_refuses_an_image_that_differs_from_the_release_and_writes_nothing(tmp_path: Path, write_contract):
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / "t.py"
    script.write_text("def run(ctx):\n    return ctx.read('ids')\n")
    write_contract(
        tmp_path / "contracts",
        schema="analytics", table="t", owner="m", schedule="daily",
        criticality="SECONDARY", script="scripts/t.py",
        reads={"ids": "select id from analytics.a"},
        output_columns=[{"name": "id", "type": "INTEGER", "nullable": False}],
    )
    released = _released_content_hash(tmp_path)
    script.write_text("def run(ctx):\n    return ctx.read('ids')  # edited after the release\n")
    target = f"ep_{uuid.uuid4().hex[:10]}"
    env = {
        "NODE_ID": "python-node.svc.analytics.t", "TABLE_NAME": "t", "TARGET_SCHEMA": target,
        "CONTRACT_DIR": str(tmp_path / "contracts"), "APP_ROOT": str(tmp_path), "CONTENT_HASH": released,
    }
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{target}"')
            cur.execute(f'CREATE TABLE "{target}".existing (id int)')
        proc = _entrypoint("run", env)
        block = _block(proc)
        assert proc.returncode == 1
        assert (block["status"], block["reason"], block["failures"]) == ("error", "image_contract_mismatch", 1)
        assert block["message"].startswith("ImageContractMismatch: ")
        assert "ImageContractMismatch" in proc.stderr
        # The query sees a table that exists, so its answer that `t` is absent counts.
        assert _query("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", target) == [("existing",)]
    finally:
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{target}" CASCADE')
        conn.close()


def test_a_run_writes_one_span_per_query_into_continuos_folder(tmp_path: Path, estate, write_contract):
    s, _ = estate
    with contextlib.closing(_connect()) as conn, conn.cursor() as cur:
        cur.execute(f'CREATE TABLE "{s}".src AS SELECT generate_series(1, 3) AS id')
    env = _node_repo(tmp_path, write_contract, s)
    proc = _entrypoint("run", env)
    assert _block(proc)["message"] == "rows=3", proc.stderr
    t = f"{s}.t"
    assert _telemetry(tmp_path / "node-telemetry") == [
        ("node code starts", None),
        ("SELECT", 3),
        ("SELECT pg_catalog.pg_namespace", 1),
        ("BEGIN", None), (f"CREATE {t}", None), (f"INSERT {t}", 3),
        ("SELECT", 1), (f"OTHER {t}", None), ("SELECT", 0),  # the load's lock, a savepoint, is there an old table
        (f"ALTER {t}", None), ("COMMIT", None),
    ]
    assert "select id" not in next((tmp_path / "node-telemetry").iterdir()).read_text().lower()


# A script in the two styles a team writes: whole columns, and plain Python numbers.
_SCRIPT_OF_TWO_STYLES = """import pyarrow as pa

def run(ctx):
    t = ctx.read("orders")
    return pa.table({
        "amount": t["amount"],
        "total": t.group_by("code").aggregate([("amount", "sum")])["amount_sum"],
        "twice": t["twice"],
        "twice_total": t.group_by("code").aggregate([("twice", "sum")])["twice_sum"],
        "plain": [amount * 2 for amount in t["amount"].to_pylist()],
    })
"""


def test_script_types_tells_what_a_script_gives_on_the_candidate_table(tmp_path: Path, estate, write_contract):
    """Production's column is still DECIMAL(3,0), the candidate's is DECIMAL(10,0): the script's type follows the candidate."""
    s, _ = estate
    adapter = PostgresAdapter(_connect())
    candidate = f"_candidate_{uuid.uuid4().hex[:10]}"
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "t.py").write_text(_SCRIPT_OF_TWO_STYLES)
    write_contract(
        tmp_path / "contracts",
        schema=s, table="t", owner="m", schedule="daily", criticality="SECONDARY", script="scripts/t.py",
        reads={"orders": f"select code, amount, amount * 2 as twice from {s}.orders"},
        output_columns=[{"name": name, "type": "NUMERIC(3,0)"} for name in ("amount", "total", "twice", "twice_total", "plain")],
    )
    columns = [{"name": "code", "type": "VARCHAR(5)", "nullable": True}]
    try:
        for schema, size in ((s, "DECIMAL(3,0)"), (candidate, "DECIMAL(10,0)")):
            adapter.ensure_schema(schema)
            adapter.ensure_table(schema, "orders", [*columns, {"name": "amount", "type": size, "nullable": True}], config={})
        proc = _entrypoint("validation-op", {
            "VALIDATION_OP": "script_types", "DBT_TARGET_SCHEMA": candidate, "NODE_ID": f"python-node.svc.{s}.t",
            "CANDIDATE_TABLES": json.dumps([[s, "orders"]]), "CONTRACT_DIR": str(tmp_path / "contracts"),
        })
        block = _block(proc)
        assert proc.returncode == 0, proc.stderr
        assert {c["name"]: c["data_type"] for c in block["columns"]} == {
            "amount": "NUMERIC(10,0)", "total": "NUMERIC(38,0)", "twice": None, "twice_total": None, "plain": None}
        # postgres states no size for a calculated numeric, and the sum of it is no whole number.
        assert block["columns"][3]["reason"].endswith("no type with a size for orders.twice")
        assert block["columns"][4]["reason"] == "the script gives no type with no rows"
        with pytest.raises(LookupError):
            adapter.table_columns(candidate, "t")
    finally:
        adapter.drop_schema(candidate)
        adapter.close()
