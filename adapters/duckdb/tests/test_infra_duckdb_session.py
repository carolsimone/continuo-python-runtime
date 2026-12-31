"""DuckLakeSession over a fake connection: the redaction choke point, the
transaction protocol and the passfile. No DuckDB instance is opened."""
import logging
import os
import stat

import duckdb
import pyarrow as pa
import pytest
from continuo_engine_contract.port import LiveColumn, UnreadableQueryError

from continuo_duckdb_adapter.application.ports import LakeConflictError
from continuo_duckdb_adapter.domain.identifiers import Identifier, QualifiedTable
from continuo_duckdb_adapter.infrastructure.ddl import DdlRenderer, attach_statement
from continuo_duckdb_adapter.infrastructure.passfile import Passfile, can_store
from continuo_duckdb_adapter.infrastructure.session import DuckLakeSession
from continuo_duckdb_adapter.infrastructure.settings import DuckLakeSettings

PASSWORD = "p w'd\\x"
# raw, libpq-quoted, SQL-literal form of the libpq-quoted value, SQL-doubled raw
SPELLINGS = [PASSWORD, "'p w\\'d\\\\x'", "''p w\\''d\\\\x''", "p w''d\\x"]
S3_SECRET = "s3-Secret-Zq"
ENV = {
    "DUCKDB_CATALOG_HOST": "localhost", "DUCKDB_CATALOG_DB": "catalog",
    "DUCKDB_CATALOG_USER": "continuo", "DUCKDB_DATA_PATH": "s3://warehouse/lake/",
    "DUCKDB_CATALOG_PASSWORD": PASSWORD,
    "DUCKDB_S3_ACCESS_KEY_ID": "key", "DUCKDB_S3_SECRET_ACCESS_KEY": S3_SECRET,
}
T = QualifiedTable.of("s", "t")


class FakeConnection:
    """Records statements; raises the error queued for a statement prefix."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.errors: dict[str, Exception] = {}
        self.rows: list[tuple] = []
        self.closed = False
        self.rowcount = -1  # as after a statement DuckDB gives no count for

    def execute(self, sql, parameters=None):
        self.statements.append(sql)
        for prefix, error in self.errors.items():
            if sql.startswith(prefix):
                raise error
        return self

    def sql(self, sql):
        # A relation: recorded and failed like execute(), then read as Arrow.
        return self.execute(sql)

    def register(self, name, data):
        self.statements.append(f"register {name}")
        for prefix, error in self.errors.items():
            if "register".startswith(prefix):
                raise error

    def unregister(self, name):
        self.statements.append(f"unregister {name}")

    def fetchone(self):
        return (1,)

    def fetchall(self):
        return self.rows

    def to_arrow_table(self):
        return pa.table({"a": [1]})

    def close(self):
        self.closed = True


def make_session(connection=None):
    settings = DuckLakeSettings.from_env(ENV)
    from continuo_duckdb_adapter.infrastructure.ddl import secret_texts

    connection = connection or FakeConnection()
    return DuckLakeSession(connection, DdlRenderer("lake"), secrets=secret_texts(settings)), connection


def leaky(kind, text):
    return kind(f'Unable to connect to Postgres at "host=h dbname=d password={text}": refused')


@pytest.mark.parametrize("spelling", SPELLINGS + [S3_SECRET])
def test_every_operation_redacts_every_spelling(spelling):
    operations = {
        "create_schema_if_not_exists": lambda s: s.create_schema_if_not_exists(Identifier("s")),
        "drop_schema_cascade": lambda s: s.drop_schema_cascade(Identifier("s")),
        "table_exists": lambda s: s.table_exists(T),
        "drop_table_if_exists": lambda s: s.drop_table_if_exists(T),
        "fetch_arrow": lambda s: s.fetch_arrow("SELECT 1"),
        "explain_read": lambda s: s.explain_read("SELECT 1"),
        "query_columns": lambda s: s.query_columns("SELECT 1"),
    }
    prefixes = {
        "create_schema_if_not_exists": "CREATE SCHEMA", "drop_schema_cascade": "DROP SCHEMA",
        "table_exists": "SELECT schema_name", "drop_table_if_exists": "DROP TABLE", "fetch_arrow": "SELECT 1",
        "explain_read": "EXPLAIN", "query_columns": "DESCRIBE",
    }
    for name, operation in operations.items():
        session, connection = make_session()
        connection.errors[prefixes[name]] = leaky(duckdb.IOException, spelling)
        with pytest.raises(UnreadableQueryError if name == "query_columns" else duckdb.IOException) as caught:
            operation(session)
        assert spelling not in str(caught.value), name
        assert "***" in str(caught.value), name
        assert "host=h dbname=d" in str(caught.value), name
        assert caught.value.__cause__ is None and caught.value.__suppress_context__, name


def test_insert_arrow_and_begin_are_redacted_too():
    session, connection = make_session()
    connection.errors["INSERT"] = leaky(duckdb.IOException, PASSWORD)
    with pytest.raises(duckdb.IOException) as caught:
        session.insert_arrow(T, pa.table({"a": [1]}))
    assert PASSWORD not in str(caught.value)
    session, connection = make_session()
    connection.errors["BEGIN"] = leaky(duckdb.IOException, PASSWORD)
    with pytest.raises(duckdb.IOException) as caught, session.transaction():
        pass
    assert PASSWORD not in str(caught.value)


def test_drop_schema_runs_from_the_home_catalog_and_returns_to_the_lake():
    session, connection = make_session()
    session.drop_schema_cascade(Identifier("s"))
    assert connection.statements == [
        'USE "memory"', 'DROP SCHEMA IF EXISTS "lake"."s" CASCADE', 'USE "lake"',
    ]


def test_a_failed_drop_schema_still_returns_to_the_lake_and_is_redacted():
    session, connection = make_session()
    connection.errors["DROP SCHEMA"] = leaky(duckdb.CatalogException, PASSWORD)
    with pytest.raises(duckdb.CatalogException) as caught:
        session.drop_schema_cascade(Identifier("s"))
    assert connection.statements[-1] == 'USE "lake"'
    assert PASSWORD not in str(caught.value)


def test_exception_type_is_preserved_with_a_duckdb_error_fallback():
    session, connection = make_session()
    connection.errors["DROP TABLE"] = leaky(duckdb.CatalogException, PASSWORD)
    with pytest.raises(duckdb.CatalogException):
        session.drop_table_if_exists(T)

    class Odd(duckdb.Error):
        def __init__(self, a, b):  # non-standard constructor
            super().__init__(f"{a}{b}")

    connection.errors["DROP TABLE"] = Odd("password=", PASSWORD)
    with pytest.raises(duckdb.Error) as caught:
        session.drop_table_if_exists(T)
    assert type(caught.value) is duckdb.Error
    assert PASSWORD not in str(caught.value)


def test_transaction_exception_maps_to_a_redacted_conflict():
    session, connection = make_session()
    connection.errors["DROP TABLE"] = leaky(duckdb.TransactionException, PASSWORD)
    with pytest.raises(LakeConflictError) as caught:
        session.drop_table_if_exists(T)
    assert PASSWORD not in str(caught.value) and "***" in str(caught.value)


def test_an_empty_secret_is_never_redacted():
    settings = DuckLakeSettings.from_env({**ENV, "DUCKDB_CATALOG_PASSWORD": ""})
    from continuo_duckdb_adapter.infrastructure.ddl import secret_texts

    connection = FakeConnection()
    session = DuckLakeSession(connection, DdlRenderer("lake"), secrets=(*secret_texts(settings), ""))
    connection.errors["DROP TABLE"] = duckdb.IOException("plain message stays intact")
    with pytest.raises(duckdb.IOException, match="plain message stays intact"):
        session.drop_table_if_exists(T)


def test_a_failed_commit_is_redacted_and_not_rolled_back():
    session, connection = make_session()
    connection.errors["COMMIT"] = leaky(duckdb.TransactionException, PASSWORD)
    with pytest.raises(LakeConflictError) as caught, session.transaction():
        pass
    assert PASSWORD not in str(caught.value)
    assert connection.statements == ["BEGIN", "COMMIT"]


def test_a_failing_body_rolls_back_exactly_once():
    session, connection = make_session()
    with pytest.raises(ValueError), session.transaction():
        raise ValueError("body")
    assert connection.statements == ["BEGIN", "ROLLBACK"]


def test_a_clean_body_commits_without_rollback():
    session, connection = make_session()
    with session.transaction():
        pass
    assert connection.statements == ["BEGIN", "COMMIT"]


def test_rollback_failure_is_logged_redacted_and_never_masks_the_body_error(caplog):
    session, connection = make_session()
    connection.errors["ROLLBACK"] = leaky(duckdb.IOException, PASSWORD)
    with caplog.at_level(logging.WARNING, logger="continuo_duckdb_adapter"):
        with pytest.raises(ValueError, match="body"), session.transaction():
            raise ValueError("body")
    messages = [r.getMessage() for r in caplog.records]
    assert any("rollback failed" in m for m in messages)
    assert all(PASSWORD not in m for m in messages)


@pytest.mark.parametrize(("statement", "ask", "raised"), [
    ("EXPLAIN", DuckLakeSession.explain_read, duckdb.BinderException),
    ("DESCRIBE", DuckLakeSession.query_columns, UnreadableQueryError),
])
def test_a_read_that_does_not_bind_is_rolled_back(statement, ask, raised):
    session, connection = make_session()
    connection.errors[statement] = duckdb.BinderException("no such column")
    with pytest.raises(raised, match="no such column"):
        ask(session, "SELECT nope")
    # read-only: a bind check can never write, whatever the read contains
    assert connection.statements[0] == "BEGIN TRANSACTION READ ONLY"
    assert connection.statements[-1] == "ROLLBACK"


def test_connect_applies_the_temp_directory_only_when_set(connect_with):
    script, _, connect = connect_with([None], env={**ENV, "DUCKDB_TEMP_DIRECTORY": "/tmp/spill"})
    connect().close()
    assert "SET temp_directory = '/tmp/spill'" in script.connections[0].statements
    script, _, connect = connect_with([None])
    connect().close()
    assert not any("temp_directory" in s for s in script.connections[0].statements)


def test_attach_statement_with_a_passfile_carries_no_password():
    settings = DuckLakeSettings.from_env(ENV)
    statement = attach_statement(settings, "lake", "/tmp/continuo pg/pass")
    assert "passfile='/tmp/continuo pg/pass'" in statement.replace("''", "'")
    assert "password" not in statement and PASSWORD not in statement


def test_passfile_is_private_holds_an_escaped_entry_and_is_removed():
    passfile = Passfile("a:b\\c")
    try:
        assert stat.S_IMODE(os.stat(passfile.path).st_mode) == 0o600
        assert open(passfile.path).read() == "*:*:*:*:a\\:b\\\\c\n"
    finally:
        passfile.close()
    assert not os.path.exists(passfile.path)
    passfile.close()  # idempotent


@pytest.mark.parametrize("password,storable", [
    ("pw", True), ("", False), ("two\nlines", False), ("cr\rhere", False),
])
def test_can_store(password, storable):
    assert can_store(password) is storable


def test_close_closes_the_connection_and_removes_the_passfile():
    passfile = Passfile("pw")
    connection = FakeConnection()
    session = DuckLakeSession(connection, DdlRenderer("lake"), passfile=passfile)
    session.close()
    assert connection.closed and not os.path.exists(passfile.path)


# --- the first-ATTACH initialisation race -----------------------------------

RACE = (
    'Failed to initialize DuckLake: Failed to execute query "CREATE TABLE '
    '"public"."ducklake_metadata"(...)": ERROR:  duplicate key value violates '
    'unique constraint "pg_type_typname_nsp_index"'
)


class ConnectScript:
    """duckdb.connect() replacement: hands out fake connections whose ATTACH
    raises the next scripted error (None = succeed)."""

    def __init__(self, attach_errors):
        self.attach_errors = list(attach_errors)
        self.connections: list[FakeConnection] = []

    def __call__(self):
        connection = FakeConnection()
        error = self.attach_errors.pop(0) if self.attach_errors else None
        if error is not None:
            connection.errors["ATTACH"] = error
        self.connections.append(connection)
        return connection


@pytest.fixture
def connect_with(monkeypatch):
    def run(attach_errors, env=ENV):
        script = ConnectScript(attach_errors)
        monkeypatch.setattr("continuo_duckdb_adapter.infrastructure.session.duckdb.connect", script)
        sleeps: list[float] = []
        settings = DuckLakeSettings.from_env({**env, "DUCKDB_EXTENSION_DIRECTORY": "/ext"})
        return script, sleeps, lambda: DuckLakeSession.connect(settings, sleep=sleeps.append)

    return run


def test_the_init_race_is_retried_on_a_fresh_connection(connect_with):
    script, sleeps, connect = connect_with([duckdb.Error(RACE), duckdb.Error(RACE), None])
    session = connect()
    assert len(script.connections) == 3
    assert [c.closed for c in script.connections] == [True, True, False]
    assert len(sleeps) == 2 and sleeps == sorted(sleeps) and all(s > 0 for s in sleeps)
    session.close()


def test_a_persistent_init_race_surfaces_after_bounded_attempts(connect_with):
    from continuo_duckdb_adapter.infrastructure import session as session_module

    script, _, connect = connect_with([duckdb.Error(RACE)] * 50)
    with pytest.raises(duckdb.Error, match="Failed to initialize DuckLake"):
        connect()
    assert len(script.connections) == session_module._ATTACH_ATTEMPTS > 1
    assert all(c.closed for c in script.connections)


# --- a catalog the pod cannot reach yet --------------------------------------
#
# A Job pod's first connection can be refused for a few seconds after the pod
# starts, while the cluster's NetworkPolicy engine has not yet admitted it. The
# ATTACH reports libpq's text for the catalog connection; these are DuckDB's
# messages as it prints them.


def _catalog_unreachable(reason: str) -> duckdb.IOException:
    conninfo = "host=catalog port=5432 dbname=catalog user=continuo"
    return duckdb.IOException(
        f'IO Error: Failed to attach DuckLake MetaData "__ducklake_metadata_lake" at path + '
        f'"postgres:{conninfo}"Unable to connect to Postgres at "{conninfo}": connection to '
        f'server at "catalog" (10.43.0.7), port 5432 failed: {reason}\n'
    )


REFUSED = "Connection refused\n\tIs the server running on that host and accepting TCP/IP connections?"


@pytest.mark.parametrize("reason", [
    REFUSED, "No route to host", "Network is unreachable",
    f'{REFUSED}\nconnection to server at "catalog" (10.43.0.8), port 5432 failed: {REFUSED}',
], ids=["refused", "no-route", "net-unreachable", "refused-twice"])
def test_an_unreachable_catalog_is_retried_on_a_fresh_connection(connect_with, reason):
    script, sleeps, connect = connect_with([_catalog_unreachable(reason)] * 2 + [None])
    session = connect()
    assert len(script.connections) == 3
    assert [c.closed for c in script.connections] == [True, True, False]
    assert sleeps == [2.0, 2.0]
    session.close()


def test_a_catalog_that_stays_unreachable_fails_after_bounded_attempts(connect_with):
    from continuo_duckdb_adapter.infrastructure import session as session_module

    script, sleeps, connect = connect_with([_catalog_unreachable(REFUSED)] * 50)
    with pytest.raises(duckdb.IOException, match="Connection refused"):
        connect()
    assert len(script.connections) == session_module._ATTACH_ATTEMPTS == 5
    assert sleeps == [2.0, 2.0, 2.0, 2.0]
    assert all(c.closed for c in script.connections)


def test_each_catalog_retry_is_logged_redacted(connect_with, caplog):
    leaking = duckdb.IOException(f"{_catalog_unreachable(REFUSED)} password={PASSWORD}")
    _, _, connect = connect_with([leaking, leaking, None])
    caplog.set_level(logging.INFO, logger="continuo_duckdb_adapter")
    connect().close()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("port 5432 failed: Connection refused" in r.getMessage() for r in warnings)
    assert PASSWORD not in caplog.text


# A catalog host with two addresses, one refused and one silent: the ATTACH
# error carries both of libpq's lines.
REFUSED_THEN_TIMED_OUT = (
    f'{REFUSED}\nconnection to server at "catalog" (10.43.0.8), port 5432 failed: timeout expired'
)


@pytest.mark.parametrize("error", [
    _catalog_unreachable('FATAL:  password authentication failed for user "continuo"'),
    _catalog_unreachable("timeout expired"),
    _catalog_unreachable(REFUSED_THEN_TIMED_OUT),
    duckdb.Error("Failed to initialize DuckLake: disk full"),
    duckdb.CatalogException("something else"),
], ids=["auth-failed", "timed-out", "refused-then-timed-out", "init-failed", "catalog-error"])
def test_every_other_attach_error_is_not_retried(connect_with, error):
    script, sleeps, connect = connect_with([error])
    with pytest.raises(type(error)):
        connect()
    assert len(script.connections) == 1 and sleeps == []


def test_a_retried_race_error_is_still_redacted(connect_with):
    from continuo_duckdb_adapter.infrastructure import session as session_module

    leaking = duckdb.Error(f"{RACE} password={PASSWORD}")
    _, _, connect = connect_with([leaking] * session_module._ATTACH_ATTEMPTS)
    with pytest.raises(duckdb.Error) as caught:
        connect()
    assert PASSWORD not in str(caught.value)


def test_a_failed_connect_removes_the_passfile(connect_with, monkeypatch):
    monkeypatch.delenv("PGPASSWORD", raising=False)
    made: list[Passfile] = []
    original = Passfile

    def recording(password):
        made.append(original(password))
        return made[-1]

    monkeypatch.setattr("continuo_duckdb_adapter.infrastructure.passfile.Passfile", recording)
    _, _, connect = connect_with([duckdb.IOException("Connection refused")])
    with pytest.raises(duckdb.IOException):
        connect()
    assert made and not any(os.path.exists(p.path) for p in made)


# --- passfile vs PGPASSWORD, fallbacks, exception types, aws on demand -------


def _attach_of(script):
    return next(s for s in script.connections[0].statements if s.startswith("ATTACH"))


def test_passfile_is_used_when_pgpassword_is_not_set(connect_with, monkeypatch):
    monkeypatch.delenv("PGPASSWORD", raising=False)
    script, _, connect = connect_with([None])
    session = connect()
    attach = _attach_of(script)
    assert "passfile=" in attach and "password=" not in attach
    assert session._passfile is not None
    session.close()


def test_inline_password_is_used_when_pgpassword_is_set(connect_with, monkeypatch):
    # libpq fills the password from PGPASSWORD before it ever reads a passfile,
    # so the passfile would be ignored and authentication would fail.
    monkeypatch.setenv("PGPASSWORD", "some-other-db-password")
    script, _, connect = connect_with([None])
    session = connect()
    attach = _attach_of(script)
    assert "password=" in attach and "passfile=" not in attach
    assert session._passfile is None
    session.close()


def test_inline_password_is_used_when_the_passfile_cannot_be_created(connect_with, monkeypatch, caplog):
    monkeypatch.delenv("PGPASSWORD", raising=False)

    def unwritable(*args, **kwargs):
        raise FileNotFoundError("no writable temp directory")

    monkeypatch.setattr("continuo_duckdb_adapter.infrastructure.passfile.tempfile.mkstemp", unwritable)
    script, _, connect = connect_with([None])
    with caplog.at_level(logging.INFO, logger="continuo_duckdb_adapter"):
        session = connect()
    assert "password=" in _attach_of(script) and session._passfile is None
    messages = [r.getMessage() for r in caplog.records]
    assert any("passfile" in m for m in messages)
    assert all(PASSWORD not in m for m in messages)
    session.close()


def test_connect_and_fetch_keep_the_engine_exception_type(connect_with):
    _, _, connect = connect_with([leaky(duckdb.TransactionException, PASSWORD)])
    with pytest.raises(duckdb.TransactionException) as caught:
        connect()
    assert not isinstance(caught.value, LakeConflictError) and PASSWORD not in str(caught.value)
    session, connection = make_session()
    connection.errors["SELECT 1"] = leaky(duckdb.TransactionException, PASSWORD)
    with pytest.raises(duckdb.TransactionException) as caught:
        session.fetch_arrow("SELECT 1")
    assert not isinstance(caught.value, LakeConflictError) and PASSWORD not in str(caught.value)


def test_ddl_and_dml_paths_still_map_to_a_conflict():
    session, connection = make_session()
    connection.errors["DROP TABLE"] = leaky(duckdb.TransactionException, PASSWORD)
    with pytest.raises(LakeConflictError):
        session.drop_table_if_exists(T)


def _loaded(script):
    return [s for s in script.connections[0].statements if s.startswith("LOAD")]


def test_aws_is_loaded_only_for_the_credential_chain(connect_with):
    chain_env = {k: v for k, v in ENV.items() if "S3_" not in k}
    script, _, connect = connect_with([None], env=chain_env)
    connect().close()
    assert 'LOAD "aws"' in _loaded(script)
    script, _, connect = connect_with([None])  # static key/secret pair
    connect().close()
    assert 'LOAD "aws"' not in _loaded(script) and 'LOAD "httpfs"' in _loaded(script)
    script, _, connect = connect_with([None], env={**chain_env, "DUCKDB_DATA_PATH": "/data/lake/"})
    connect().close()
    assert 'LOAD "aws"' not in _loaded(script)


# --- table_exists follows DuckDB's identifier semantics ---------------------
#
# DuckDB resolves schema and table names case-insensitively (quoted or not) but
# only for ASCII letters, and keeps the stored casing. The existence check must
# agree, or ensure_table on an existing "Analytics"."Orders" would fall through
# to CREATE TABLE and fail with "already exists".


@pytest.mark.parametrize("schema,table", [
    ("analytics", "orders"), ("ANALYTICS", "ORDERS"), ("Analytics", "Orders"), ("aNaLyTiCs", "oRdErS"),
])
def test_table_exists_ignores_ascii_case_like_duckdb(schema, table):
    connection = FakeConnection()
    connection.rows = [("Analytics", "Orders")]
    session, _ = make_session(connection)
    assert session.table_exists(QualifiedTable.of(schema, table))


@pytest.mark.parametrize("schema,table", [("analytics", "other"), ("other", "orders")])
def test_table_exists_is_false_for_a_different_name(schema, table):
    connection = FakeConnection()
    connection.rows = [("Analytics", "Orders")]
    session, _ = make_session(connection)
    assert not session.table_exists(QualifiedTable.of(schema, table))


def test_table_exists_does_not_fold_non_ascii_case():
    """SQL lower() is Unicode-aware but DuckDB's catalog is not: "é" is not "É"."""
    connection = FakeConnection()
    connection.rows = [("s", "É")]
    session, _ = make_session(connection)
    assert session.table_exists(QualifiedTable.of("s", "É"))
    assert not session.table_exists(QualifiedTable.of("s", "é"))


def test_table_exists_is_false_when_the_catalog_returns_nothing():
    session, _ = make_session(FakeConnection())
    assert not session.table_exists(T)


def test_columns_keeps_only_the_rows_of_the_same_table_by_duckdb_casing():
    connection = FakeConnection()
    connection.rows = [
        ("Analytics", "Orders", "id", False, "BIGINT"),
        ("Analytics", "Orders", "note", True, "VARCHAR"),
        ("analytics", "Other", "x", True, "DATE"),
    ]
    session, _ = make_session(connection)
    assert session.columns(QualifiedTable.of("analytics", "orders")) == [
        LiveColumn("id", False, "BIGINT"),
        LiveColumn("note", True, "VARCHAR"),
    ]
    assert connection.statements == [DdlRenderer.COLUMNS_QUERY]


def test_columns_of_a_missing_table_is_empty():
    session, _ = make_session(FakeConnection())
    assert session.columns(T) == []


def test_columns_errors_are_redacted():
    session, connection = make_session()
    connection.errors["SELECT schema_name, table_name, column_name"] = leaky(
        duckdb.IOException, PASSWORD
    )
    with pytest.raises(duckdb.IOException) as caught:
        session.columns(T)
    assert PASSWORD not in str(caught.value)


def test_merge_arrow_registers_merges_and_unregisters():
    session, connection = make_session()
    session.merge_arrow(T, pa.table({"id": [1], "v": ["a"]}), ["id"])
    register, merge, unregister = connection.statements
    view = register.removeprefix("register ")
    assert view.startswith("__continuo_merge_")
    assert merge == DdlRenderer("lake").merge_from(T, ["id", "v"], ["id"], view)
    assert unregister == f"unregister {view}"


def test_merge_arrow_errors_are_redacted_and_the_view_is_still_unregistered():
    session, connection = make_session()
    connection.errors["MERGE"] = leaky(duckdb.IOException, PASSWORD)
    with pytest.raises(duckdb.IOException) as caught:
        session.merge_arrow(T, pa.table({"id": [1]}), ["id"])
    assert PASSWORD not in str(caught.value)
    assert connection.statements[-1].startswith("unregister __continuo_merge_")
