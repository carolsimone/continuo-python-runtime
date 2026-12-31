"""Tier-2 live tests against postgres:16 (tests/smoke/postgres-stack/docker-compose.yml).

Run the stack first:
    docker compose -f tests/smoke/postgres-stack/docker-compose.yml up -d --wait
"""
import datetime
import decimal
import os
import uuid

import boto3
import psycopg2
import pyarrow as pa
import pytest

from continuo_engine_contract.queries import listening_to_queries
from continuo_python_runtime.harness import run_node
from continuo_postgres_adapter.adapter import PostgresAdapter

PG = dict(
    host="localhost",
    port=os.environ.get("VR_IT_PG_PORT", "15499"),
    dbname="warehouse",
    user="continuo",
    password="continuo",
)


def _conn():
    return psycopg2.connect(**PG)


def _adapter():
    return PostgresAdapter(_conn())


@pytest.fixture()
def clean_schema():
    """Drop a fresh, uniquely-named schema before and after each test."""
    schema = "runtime_it"
    conn = _conn()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    conn.close()
    yield schema
    conn = _conn()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    conn.close()


def _columns(schema: str, table: str) -> list[tuple]:
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
            (schema, table),
        )
        cols = cur.fetchall()
    conn.close()
    return cols


def _count(schema: str, table: str) -> int:
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(f'SELECT count(*) FROM "{schema}"."{table}"')
        n = cur.fetchone()[0]
    conn.close()
    return n


def _seed(schema: str, table: str, ddl: str, rows_sql: str) -> None:
    conn = _conn()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        cur.execute(f'DROP TABLE IF EXISTS "{schema}"."{table}"')
        cur.execute(f'CREATE TABLE "{schema}"."{table}" ({ddl})')
        if rows_sql:
            cur.execute(rows_sql)
    conn.close()


@pytest.fixture()
def pg_env(monkeypatch):
    monkeypatch.setenv("POSTGRES_HOST", PG["host"])
    monkeypatch.setenv("POSTGRES_PORT", str(PG["port"]))
    monkeypatch.setenv("POSTGRES_DB", PG["dbname"])
    monkeypatch.setenv("POSTGRES_USER", PG["user"])
    monkeypatch.setenv("POSTGRES_PASSWORD", PG["password"])


@pytest.mark.integration
def test_from_env_connects_on_the_first_try(pg_env):
    sleeps: list[float] = []
    a = PostgresAdapter.from_env(sleep=sleeps.append)
    try:
        assert a.fetch("SELECT 1 AS one").to_pylist() == [{"one": 1}]
    finally:
        a.close()
    assert sleeps == []


@pytest.mark.integration
def test_from_env_raises_a_failed_authentication_at_once(pg_env, monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "not-the-password")
    sleeps: list[float] = []
    with pytest.raises(psycopg2.OperationalError, match="password authentication failed"):
        PostgresAdapter.from_env(sleep=sleeps.append)
    assert sleeps == []


@pytest.mark.integration
def test_ensure_table_creates_typed_table_with_not_null(clean_schema):
    """ensure_table creates a typed table; NOT NULL columns show up in the DDL."""
    a = _adapter()
    a.ensure_table(
        clean_schema,
        "typed",
        [
            {"name": "id", "type": "BIGINT", "nullable": False},
            {"name": "label", "type": "VARCHAR(10)", "nullable": True},
            {"name": "amount", "type": "NUMERIC(10,2)", "nullable": False},
        ],
        config={},
    )
    a.close()
    cols = _columns(clean_schema, "typed")
    assert cols == [
        ("id", "bigint", "NO"),
        ("label", "character varying", "YES"),
        ("amount", "numeric", "NO"),
    ]


@pytest.mark.integration
def test_ensure_table_is_idempotent(clean_schema):
    """Calling ensure_table twice for the same table does not fail."""
    a = _adapter()
    cols = [{"name": "id", "type": "INT", "nullable": True}]
    a.ensure_table(clean_schema, "again", cols, config={})
    a.ensure_table(clean_schema, "again", cols, config={})
    a.close()
    assert _columns(clean_schema, "again") == [("id", "integer", "YES")]


@pytest.mark.integration
def test_fetch_round_trips_rows_into_arrow(clean_schema):
    """fetch() maps postgres row values to the expected Arrow types."""
    _seed(
        clean_schema,
        "src",
        "id int, name text, amount numeric(10,2), d date, ok boolean",
        f'INSERT INTO "{clean_schema}"."src" VALUES '
        f"(1, 'a', 12.50, '2024-01-15', true), (2, 'b', 3.00, '2024-02-20', false)",
    )
    a = _adapter()
    table = a.fetch(f'SELECT id, name, amount, d, ok FROM "{clean_schema}"."src" ORDER BY id')
    a.close()

    assert table.num_rows == 2
    assert table.column("id").to_pylist() == [1, 2]
    assert table.column("id").type == "int64"
    assert table.column("name").to_pylist() == ["a", "b"]
    assert table.column("amount").to_pylist() == [decimal.Decimal("12.50"), decimal.Decimal("3.00")]
    assert str(table.column("amount").type).startswith("decimal128")
    assert str(table.column("d").type) == "date32[day]"
    assert table.column("ok").to_pylist() == [True, False]


@pytest.mark.integration
def test_load_replaces_contents_atomically(clean_schema):
    """load() ends with exactly the new rows."""
    _seed(
        clean_schema,
        "tgt",
        "id int, name text",
        f'INSERT INTO "{clean_schema}"."tgt" VALUES (9, \'junk1\'), (10, \'junk2\'), (11, \'junk3\')',
    )
    a = _adapter()
    data = pa.table({"id": pa.array([1, 2], type=pa.int64()), "name": pa.array(["x", "y"])})
    columns = [{"name": "id", "type": "INTEGER"}, {"name": "name", "type": "TEXT"}]
    a.load(clean_schema, "tgt", data, columns=columns, config={})
    a.close()

    assert _count(clean_schema, "tgt") == 2
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(f'SELECT id, name FROM "{clean_schema}"."tgt" ORDER BY id')
        rows = cur.fetchall()
    conn.close()
    assert rows == [(1, "x"), (2, "y")]


@pytest.mark.integration
def test_load_accepts_percent_in_quoted_identifier(clean_schema):
    """A percent sign in a quoted column name is data, not formatting syntax."""
    _seed(clean_schema, "rates", '"rate%" integer', "")
    a = _adapter()
    a.load(
        clean_schema,
        "rates",
        pa.table({"rate%": pa.array([7], type=pa.int32())}),
        columns=[{"name": "rate%", "type": "INTEGER"}],
        config={},
    )
    a.close()

    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(f'SELECT "rate%" FROM "{clean_schema}"."rates"')
        rows = cur.fetchall()
    conn.close()
    assert rows == [(7,)]


@pytest.mark.integration
def test_load_rollback_on_failure_leaves_prior_contents_intact(clean_schema):
    """A failing insert (VARCHAR overflow) leaves the old table, its columns included."""
    _seed(
        clean_schema,
        "tgt2",
        "id int, label varchar(1)",
        f'INSERT INTO "{clean_schema}"."tgt2" VALUES (1, \'a\')',
    )
    a = _adapter()
    data = pa.table({"id": pa.array([2], type=pa.int64()), "label": pa.array(["too-long"])})
    columns = [{"name": "id", "type": "INTEGER"}, {"name": "label", "type": "VARCHAR(2)"}]
    with pytest.raises(psycopg2.errors.StringDataRightTruncation):
        a.load(clean_schema, "tgt2", data, columns=columns, config={})
    a.close()

    assert _count(clean_schema, "tgt2") == 1
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(f'SELECT id, label FROM "{clean_schema}"."tgt2"')
        rows = cur.fetchall()
    conn.close()
    assert rows == [(1, "a")]


@pytest.mark.integration
def test_failed_load_leaves_prior_contents_intact(clean_schema):
    """load is ONE explicit transaction: a mid-load failure must not leave an
    empty table.

    Distinct from test_load_rollback_on_failure_leaves_prior_contents_intact
    above (which fails on a VARCHAR overflow): this drives the failure
    through a NOT NULL violation, per the plan's atomicity test.
    """
    _seed(
        clean_schema,
        "tgt4",
        "id int not null, amount int",
        f'INSERT INTO "{clean_schema}"."tgt4" VALUES (1, 100), (2, 200)',
    )
    a = _adapter()
    bad = pa.table({
        "id": pa.array([None], type=pa.int64()),
        "amount": pa.array([None], type=pa.int64()),
    })
    columns = [{"name": "id", "type": "INTEGER", "nullable": False}, {"name": "amount", "type": "INTEGER"}]
    with pytest.raises(psycopg2.errors.NotNullViolation):
        a.load(clean_schema, "tgt4", bad, columns=columns, config={})
    a.close()

    assert _count(clean_schema, "tgt4") == 2


@pytest.mark.integration
def test_load_of_zero_rows_leaves_an_empty_table(clean_schema):
    """load() with a 0-row Arrow table builds the table without attempting an insert."""
    _seed(
        clean_schema,
        "tgt3",
        "id int",
        f'INSERT INTO "{clean_schema}"."tgt3" VALUES (1), (2)',
    )
    a = _adapter()
    empty = pa.table({"id": pa.array([], type=pa.int64())})
    a.load(clean_schema, "tgt3", empty, columns=[{"name": "id", "type": "INTEGER"}], config={})
    a.close()

    assert _count(clean_schema, "tgt3") == 0


@pytest.mark.integration
def test_fetch_rejects_duplicate_select_columns(clean_schema):
    """fetch() raises rather than silently keeping only the last of two same-named columns."""
    a = _adapter()
    with pytest.raises(ValueError, match="id"):
        a.fetch("SELECT 1 AS id, 2 AS id")
    a.close()


class _RewritingCreateSchemaCursor(psycopg2.extensions.cursor):
    """Live cursor that rewrites CREATE SCHEMA into a guaranteed server-side failure.

    Appends ``AUTHORIZATION nonexistent_role_xyz`` to reproduce a generic
    (non-Duplicate/UniqueViolation) CREATE SCHEMA failure against an otherwise-real
    connection. Every other statement — the advisory lock/unlock calls, commits,
    rollbacks — runs unmodified against the live database, so this exercises the
    adapter's real transaction handling.
    """

    def execute(self, query, vars=None):  # noqa: A002 - matches psycopg2's signature
        text = query.as_string(self) if hasattr(query, "as_string") else query
        if isinstance(text, str) and text.strip().upper().startswith("CREATE SCHEMA"):
            text = text.rstrip() + " AUTHORIZATION nonexistent_role_xyz"
        return super().execute(text, vars)


@pytest.mark.integration
def test_ensure_schema_generic_failure_rolls_back_and_releases_advisory_lock():
    """A non-Duplicate CREATE SCHEMA failure must not leak the session advisory lock.

    Before the fix, only DuplicateSchema/UniqueViolation triggered a rollback; any
    other CREATE SCHEMA error left the transaction aborted, so the finally block's
    pg_advisory_unlock raised InFailedSqlTransaction — masking the real error and
    leaking the lock (other callers on the same schema would hang forever).
    """
    schema = f"lock_leak_it_{uuid.uuid4().hex[:8]}"
    bad_conn = psycopg2.connect(cursor_factory=_RewritingCreateSchemaCursor, **PG)
    a = PostgresAdapter(bad_conn)

    with pytest.raises(psycopg2.Error):
        a.ensure_table(schema, "t", [{"name": "id", "type": "INT", "nullable": True}], config={})
    a.close()

    # Proof the session advisory lock was released: a second connection can
    # acquire it immediately (pg_try_advisory_lock does not block/wait).
    second = _conn()
    with second.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (schema,))
        acquired = cur.fetchone()[0]
        cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (schema,))
    second.commit()
    second.close()
    assert acquired is True


class _TeamCursor(psycopg2.extensions.cursor):
    """A cursor class of the team's, as OpenTelemetry's psycopg2 instrumentation installs one."""

    seen: list[tuple] = []

    def execute(self, *args):
        self.seen.append(args)
        return super().execute(*args)


@pytest.mark.integration
@pytest.mark.parametrize("cursor_class", [psycopg2.extensions.cursor, _TeamCursor])
def test_a_connection_with_its_own_cursor_class_still_reports_its_queries(cursor_class, monkeypatch):
    monkeypatch.setattr(_TeamCursor, "seen", [])
    adapter = PostgresAdapter(psycopg2.connect(cursor_factory=cursor_class, **PG))
    heard = []
    try:
        with listening_to_queries(heard.append):
            assert adapter.fetch("SELECT generate_series(1, 3) AS n").num_rows == 3
    finally:
        adapter.close()
    assert [(q.kind, q.rows) for q in heard] == [("SELECT", 3)]
    if cursor_class is _TeamCursor:
        # Exactly what the adapter passed: no parameters is not the parameter None.
        assert _TeamCursor.seen == [("SELECT generate_series(1, 3) AS n",)]


# --- python-csv node end-to-end: real minio -> run_node -> real postgres ---
#
# minio_container is declared in adapters/postgres/tests/conftest.py (this
# package cannot see the root tests/conftest.py fixture of the same name --
# see that conftest's module docstring).

CSV_BODY = b"order_id,amount\n1,10.5\n2,20.0\n3,5.25\n"


@pytest.fixture(scope="session")
def csv_minio(minio_container):
    """Seed a real minio bucket with the csv this test's node reads."""
    endpoint, access, secret = minio_container
    client = boto3.client(
        "s3", endpoint_url=endpoint,
        aws_access_key_id=access, aws_secret_access_key=secret,
    )
    client.create_bucket(Bucket="pg-drops")
    client.put_object(Bucket="pg-drops", Key="orders.csv", Body=CSV_BODY)
    return endpoint


def _csv_contract_dir(write_contract, tmp_path, schema):
    """A contract dir with a single python-csv node reading s3://pg-drops/orders.csv."""
    write_contract(
        tmp_path / "contracts",
        schema=schema, table="orders_csv", owner="m", schedule="daily",
        criticality="SECONDARY", kind="python-csv",
        reads={"csv": "s3://pg-drops/orders.csv"},
        output_columns=[
            {"name": "order_id", "type": "INTEGER", "nullable": False},
            {"name": "amount", "type": "DOUBLE PRECISION"},
        ],
    )
    return tmp_path


@pytest.mark.integration
def test_run_node_csv_kind_loads_minio_csv_into_postgres(clean_schema, csv_minio, monkeypatch, tmp_path, write_contract):
    """run_node on a python-csv node fetches from real minio and writes to real postgres.

    Exercises the full production path added in this task: harness.run_node
    dispatches on node.kind to csv_loader.produce_csv (no reader/adapter test
    doubles here -- the S3CsvSourceReader from csv_readers.reader_for talks
    to the real minio container, and PostgresAdapter writes to the real
    postgres stack), then conform()/load() proceed exactly as
    for a python-node node.
    """
    monkeypatch.setenv("S3_ENDPOINT_URL", csv_minio)
    repo = _csv_contract_dir(write_contract, tmp_path, clean_schema)
    env = {
        "NODE_ID": f"python-csv.svc.{clean_schema}.orders_csv",
        "TABLE_NAME": "orders_csv",
        "TARGET_SCHEMA": clean_schema,
        "CONTRACT_DIR": str(repo / "contracts"),
        "APP_ROOT": str(repo),
    }
    a = _adapter()

    assert run_node(env, adapter=a) == 0

    assert _columns(clean_schema, "orders_csv") == [
        ("order_id", "integer", "NO"),
        ("amount", "double precision", "YES"),
    ]
    assert _count(clean_schema, "orders_csv") == 3
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(
            f'SELECT order_id, amount FROM "{clean_schema}"."orders_csv" ORDER BY order_id'
        )
        rows = cur.fetchall()
    conn.close()
    assert rows == [(1, 10.5), (2, 20.0), (3, 5.25)]


# --- write modes end to end ----------------------------------------------------

_FX_COLUMNS = [
    {"name": "rate_date", "type": "DATE", "nullable": False},
    {"name": "base", "type": "VARCHAR(3)", "nullable": False},
    {"name": "rate", "type": "DECIMAL(12,6)", "nullable": True},
]

_FX_SCRIPT = (
    "import datetime\n"
    "from decimal import Decimal\n\n"
    "import pyarrow as pa\n\n"
    "ROWS = {rows!r}\n\n\n"
    "def run(ctx):\n"
    "    return pa.table({{\n"
    "        'rate_date': pa.array([datetime.date.fromisoformat(r[0]) for r in ROWS], pa.date32()),\n"
    "        'base': pa.array([r[1] for r in ROWS], pa.string()),\n"
    "        'rate': pa.array([Decimal(r[2]) for r in ROWS], pa.decimal128(12, 6)),\n"
    "    }})\n"
)


@pytest.fixture()
def fx_run_env(write_contract):
    """Build the env of a python-api fx node returning *rows*, with a script file unique to *run*.

    One file per run: rewriting the same file within a second at the same size
    would let Python reuse its cached bytecode and return the previous rows.
    """
    def build(repo, schema, run, rows, **mode):
        (repo / "scripts").mkdir(exist_ok=True)
        script = f"scripts/fx_{run}.py"
        (repo / script).write_text(_FX_SCRIPT.format(rows=rows))
        write_contract(
            repo / "contracts",
            schema=schema, table="fx_rates", owner="m", schedule="hourly",
            criticality="SECONDARY", kind="python-api", script=script,
            output_columns=_FX_COLUMNS, **mode,
        )
        return {
            "NODE_ID": f"python-api.svc.{schema}.fx_rates", "TABLE_NAME": "fx_rates",
            "TARGET_SCHEMA": schema, "CONTRACT_DIR": str(repo / "contracts"), "APP_ROOT": str(repo),
        }

    return build


@pytest.mark.integration
def test_run_node_append_keeps_the_rows_of_earlier_runs(clean_schema, tmp_path, fx_run_env):
    env = fx_run_env(tmp_path, clean_schema, "run1", [("2026-10-08", "EUR", "1.081200")], mode_type="append")
    assert run_node(env, adapter=_adapter()) == 0
    env = fx_run_env(
        tmp_path, clean_schema, "run2",
        [("2026-10-08", "EUR", "1.081200"), ("2026-10-09", "EUR", "1.090000")],
        mode_type="append",
    )
    assert run_node(env, adapter=_adapter()) == 0
    assert _count(clean_schema, "fx_rates") == 3


@pytest.mark.integration
def test_run_node_upsert_overwrites_by_key_and_keeps_the_constraint(clean_schema, tmp_path, fx_run_env):
    """Review Focus 4 and 5 through the whole harness."""
    key = {"mode_type": "upsert", "primary_key": ["rate_date", "base"]}
    env = fx_run_env(
        tmp_path, clean_schema, "run1",
        [("2026-10-08", "EUR", "1.081200"), ("2026-10-08", "GBP", "0.861000")], **key,
    )
    assert run_node(env, adapter=_adapter()) == 0
    env = fx_run_env(
        tmp_path, clean_schema, "run2",
        [("2026-10-08", "EUR", "1.090000"), ("2026-10-09", "EUR", "1.100000")], **key,
    )
    assert run_node(env, adapter=_adapter()) == 0
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(
            f'SELECT rate_date, base, rate FROM "{clean_schema}"."fx_rates" ORDER BY rate_date, base'
        )
        rows = cur.fetchall()
        cur.execute(
            "SELECT kcu.column_name FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "ON kcu.constraint_name = tc.constraint_name AND kcu.table_schema = tc.table_schema "
            "AND kcu.table_name = tc.table_name "
            "WHERE tc.table_schema = %s AND tc.table_name = %s "
            "AND tc.constraint_type = 'PRIMARY KEY' ORDER BY kcu.ordinal_position",
            (clean_schema, "fx_rates"),
        )
        key_columns = [row[0] for row in cur.fetchall()]
    conn.close()
    assert rows == [
        (datetime.date(2026, 10, 8), "EUR", decimal.Decimal("1.090000")),
        (datetime.date(2026, 10, 8), "GBP", decimal.Decimal("0.861000")),
        (datetime.date(2026, 10, 9), "EUR", decimal.Decimal("1.100000")),
    ]
    assert key_columns == ["rate_date", "base"]


@pytest.mark.integration
def test_run_node_append_into_a_drifted_table_fails_naming_the_column(clean_schema, tmp_path, capsys, fx_run_env):
    _seed(clean_schema, "fx_rates", "rate_date date NOT NULL, base varchar(3) NOT NULL", "")
    env = fx_run_env(tmp_path, clean_schema, "run1", [("2026-10-08", "EUR", "1.081200")], mode_type="append")
    assert run_node(env, adapter=_adapter()) == 1
    out = capsys.readouterr().out
    assert '"message":"LoadError: table runtime_it.fx_rates does not match' in out
    assert "missing column(s) ['rate']" in out
    assert _count(clean_schema, "fx_rates") == 0
