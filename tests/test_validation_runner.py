"""Unit tests for the runner — hand-written fakes, no live DB or S3."""
import json
import os
import tempfile

import boto3
import pytest

from continuo_engine_contract import result
from continuo_engine_contract.port import (
    AdapterDiscoveryError,
    LiveColumn,
    TypeComparison,
    UnreadableQueryError,
    WarehouseAdapter,
)
from continuo_python_runtime.validation import runner


class FakeWarehouseAdapter(WarehouseAdapter):
    """Records every adapter call; no live DB required."""

    def __init__(self):
        self.schemas_ensured = []
        self.schemas_dropped = []
        self.builds = []    # list of (schema, table, sql)
        self.prod_builds = []    # list of (candidate_schema, prod_schema, table)
        self.column_builds = []   # list of (schema, table, columns, config)
        self.checked_binds = []   # list of sql, in call order
        self.calls = []     # unified (method, args) log, in call order across methods
        self.closed = False
        self.raise_on_binds = {}  # sql -> exception to raise from check_binds
        self.raise_on_column_build = None  # exception to raise from build_empty_from_columns

    @classmethod
    def required_env(cls) -> list[str]:
        """Return required environment variables."""
        return []

    @classmethod
    def from_env(cls) -> "FakeWarehouseAdapter":
        """Create adapter from environment."""
        return cls()

    def ensure_schema(self, schema: str) -> None:
        """Record schema ensure call."""
        self.schemas_ensured.append(schema)
        self.calls.append(("ensure_schema", (schema,)))

    def drop_schema(self, schema: str) -> None:
        """Record schema drop call."""
        self.schemas_dropped.append(schema)
        self.calls.append(("drop_schema", (schema,)))

    def build_empty_from_sql(self, schema: str, table: str, compiled_sql: str) -> None:
        """Record build call."""
        self.builds.append((schema, table, compiled_sql))
        self.calls.append(("build_empty_from_sql", (schema, table, compiled_sql)))

    def build_empty_from_prod(self, candidate_schema: str, prod_schema: str, table: str) -> None:
        """Record a build from the production table."""
        self.prod_builds.append((candidate_schema, prod_schema, table))
        self.calls.append(("build_empty_from_prod", (candidate_schema, prod_schema, table)))

    def build_empty_from_columns(
        self, schema: str, table: str, columns: list[dict], config: dict
    ) -> None:
        """Record typed-column build call, including the physical-layout config."""
        self.column_builds.append((schema, table, columns, config))
        self.calls.append(("build_empty_from_columns", (schema, table, columns, config)))
        if self.raise_on_column_build is not None:
            raise self.raise_on_column_build

    def check_binds(self, sql: str) -> None:
        """Record a bind-check call, in order, and optionally raise for *sql*."""
        self.checked_binds.append(sql)
        self.calls.append(("check_binds", (sql,)))
        if sql in self.raise_on_binds:
            raise self.raise_on_binds[sql]

    # WarehouseAdapter's data-plane methods (fetch/ensure_table/load) back the
    # runtime harness's python-node I/O, not the validation runner under test
    # here — the runner never calls them. They exist only so this fake, which
    # subclasses the single merged port, is concrete enough to instantiate.
    def fetch(self, sql: str):
        raise NotImplementedError("fetch is not exercised by the validation runner")

    def ensure_table(
        self, schema: str, table: str, columns: list[dict], *, config: dict
    ) -> None:
        raise NotImplementedError("ensure_table is not exercised by the validation runner")

    def load(self, schema: str, table: str, data, *, columns, config, views=()) -> None:
        raise NotImplementedError("load is not exercised by the validation runner")

    def close(self) -> None:
        """Record close call."""
        self.closed = True


def _install_fake_adapter(monkeypatch, adapter, required=(), engine="postgres", connects=True):
    """Patch discovery to return a plugin class wrapping *adapter*. With *connects* false, a test fails when the runner connects."""

    class _Plugin:
        @staticmethod
        def required_env() -> list[str]:
            return list(required)

        @staticmethod
        def from_env() -> WarehouseAdapter:
            assert connects, "the runner connected to the warehouse"
            return adapter

    monkeypatch.setattr(runner, "discover_adapter", lambda: (engine, _Plugin))


def _only_block(out: str) -> dict:
    """The body of the one result block, which must be the last thing on stdout."""
    lines = out.splitlines()
    assert out.count(result.SENTINEL_BEGIN) == 1
    assert lines[-3] == result.SENTINEL_BEGIN and lines[-1] == result.SENTINEL_END
    return json.loads(lines[-2])


def _set_common_env(monkeypatch):
    """Set common environment variables."""
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_relA")
    monkeypatch.setenv("TABLE_NAME", "orders")
    monkeypatch.setenv("CANDIDATE_TABLES", "[]")


def _stage_spec(monkeypatch, body: bytes) -> None:
    """Stage *body* as the node's spec file, the way the Job's init container does."""
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "wb") as f:
        f.write(body)
    monkeypatch.setenv("CANDIDATE_SPEC_PATH", path)


# --------------------------------------------------------------------------
# main — build_from_sql / build_from_prod / unknown op (ported behaviors)
# --------------------------------------------------------------------------

def test_main_build_from_sql_calls_adapter_and_emits_success(monkeypatch, capsys):
    """Build from SQL and emit success block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_sql")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "SELECT 1 AS id")

    runner.main()

    assert fake.schemas_ensured == ["_candidate_relA"]
    assert fake.builds == [("_candidate_relA", "orders", "SELECT 1 AS id")]
    assert fake.prod_builds == []
    assert fake.closed is True
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"success"' in out
    assert out.strip().endswith(result.SENTINEL_END)


def test_main_uses_node_id_env_when_set(monkeypatch, capsys):
    """The structured block's unique_id echoes NODE_ID when the executor sets it."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_sql")
    monkeypatch.setenv("NODE_ID", "model.svc.orders_v2")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "SELECT 1 AS id")

    runner.main()

    out = capsys.readouterr().out
    assert '"unique_id":"model.svc.orders_v2"' in out


def test_main_falls_back_to_model_table_when_node_id_unset(monkeypatch, capsys):
    """Without NODE_ID, unique_id falls back to model.<table> for compatibility."""
    _set_common_env(monkeypatch)
    monkeypatch.delenv("NODE_ID", raising=False)
    monkeypatch.setenv("VALIDATION_OP", "build_from_sql")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "SELECT 1 AS id")

    runner.main()

    out = capsys.readouterr().out
    assert '"unique_id":"model.orders"' in out


def test_main_build_from_sql_empty_candidate_sql_errors(monkeypatch, capsys):
    """Exit 2 when candidate SQL is empty."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_sql")
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "")
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    assert '"status":"error"' in capsys.readouterr().out


# --------------------------------------------------------------------------
# main — check_binds (dbt test bind check: creates nothing)
# --------------------------------------------------------------------------

def test_main_check_binds_calls_adapter_and_emits_success(monkeypatch, capsys):
    """Bind-check a dbt test's compiled SQL and emit success, creating nothing."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "check_binds")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    sql = 'SELECT amount_eur FROM "_candidate_relA".tbind WHERE amount_eur IS NULL'
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: sql)

    runner.main()

    assert fake.schemas_ensured == ["_candidate_relA"]
    assert fake.checked_binds == [sql]
    assert fake.builds == []
    assert fake.prod_builds == []
    assert fake.column_builds == []
    assert fake.closed is True
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"success"' in out
    assert out.strip().endswith(result.SENTINEL_END)


def test_main_check_binds_bind_error_exits_1(monkeypatch, capsys):
    """A failing bind check on the test's compiled SQL emits an error block and exits 1."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "check_binds")
    sql = "SELECT missing FROM t"
    fake = FakeWarehouseAdapter()
    fake.raise_on_binds = {sql: RuntimeError('column "missing" does not exist')}
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: sql)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 1
    assert fake.checked_binds == [sql]
    assert fake.builds == [] and fake.prod_builds == [] and fake.column_builds == []
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"error"' in out
    assert 'column \\"missing\\" does not exist' in out  # JSON-escaped in the result block


def test_main_check_binds_empty_candidate_sql_errors(monkeypatch, capsys):
    """Exit 2 when candidate SQL is empty, same as build_from_sql."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "check_binds")
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "")
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    assert '"status":"error"' in capsys.readouterr().out


@pytest.mark.parametrize("engine", ["postgres", "trino", "duckdb"])
def test_main_check_binds_refuses_a_last_semicolon_before_it_connects(monkeypatch, capsys, engine):
    """dbt puts a test's SQL inside a query of its own, where every engine refuses a ``;``."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "check_binds")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake, engine=engine, connects=False)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "select ';' as s from t where id is null ;\n")

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert fake.calls == []
    assert _only_block(capsys.readouterr().out)["message"] == (
        "the SQL of a dbt test cannot end in a semicolon: dbt runs it inside a query of its own, "
        "where the warehouse refuses it. Remove the last ; from the test"
    )


def test_main_leaves_the_last_semicolon_of_a_python_read_to_the_engine(monkeypatch, capsys):
    """Production sends a read as it is written, so its engine decides."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    spec = {"reads": ["select id from t;"], "output_columns": [{"name": "id", "type": "INTEGER"}]}
    _stage_spec(monkeypatch, json.dumps(spec).encode())
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.checked_binds == ["select id from t;"]
    assert _only_block(capsys.readouterr().out)["status"] == "success"


def test_main_build_from_prod_calls_adapter(monkeypatch, capsys):
    """Build from the production table and emit a success block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.schemas_ensured == ["_candidate_relA"]
    assert fake.prod_builds == [("_candidate_relA", "analytics", "orders")]
    assert fake.builds == []
    assert fake.closed is True
    assert '"status":"success"' in capsys.readouterr().out


def test_main_build_from_prod_missing_prod_schema_exits(monkeypatch, capsys):
    """Exit 2 when PROD_SCHEMA is missing, with a structured error block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.delenv("PROD_SCHEMA", raising=False)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert "missing required env var PROD_SCHEMA" in out


def test_main_runs_the_dependents_check_and_names_its_inputs(monkeypatch, capsys):
    """VALIDATION_OP=dependents_check reads DEPENDENTS_CHECK_* and prints a dependents_check block."""
    monkeypatch.setenv("VALIDATION_OP", "dependents_check")
    monkeypatch.setenv("DEPENDENTS_CHECK_MODE", "drop")
    monkeypatch.setenv("DEPENDENTS_CHECK_ENGINE_FAMILY", "schema_bound")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")
    monkeypatch.setenv("TABLE_NAME", "seed_fx_rates_eur")
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["op"] == "dependents_check"
    assert block["message"] == "DEPENDENTS_CHECK_MODE must be one of check, report, got 'drop'"


def test_main_runs_drop_dependents_without_a_candidate_schema(monkeypatch, capsys):
    """VALIDATION_OP=drop_dependents reads DROP_DEPENDENTS_OBJECTS, not DBT_TARGET_SCHEMA."""
    monkeypatch.setenv("VALIDATION_OP", "drop_dependents")
    monkeypatch.delenv("DBT_TARGET_SCHEMA", raising=False)
    monkeypatch.setenv("PROD_SCHEMA", "analytics")
    monkeypatch.setenv("TABLE_NAME", "seed_fx_rates_eur")
    monkeypatch.setenv("DROP_DEPENDENTS_OBJECTS", '["fx_report"]')
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["op"] == "drop_dependents"
    assert block["message"] == "DROP_DEPENDENTS_OBJECTS entry 'fx_report' is not <schema>.<name>"


def test_main_runs_the_warehouse_check_without_a_candidate_schema(monkeypatch, capsys):
    """VALIDATION_OP=warehouse_check needs no DBT_TARGET_SCHEMA and prints a warehouse_check block."""
    monkeypatch.setenv("VALIDATION_OP", "warehouse_check")
    monkeypatch.delenv("DBT_TARGET_SCHEMA", raising=False)
    monkeypatch.delenv("TABLE_NAME", raising=False)
    # The test environment installs every adapter of the workspace and sets none
    # of their connection env, so the check cannot run: exit 2, one block.
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["op"] == "warehouse_check"
    assert "DBT_TARGET_SCHEMA" not in block["message"]


def test_main_runs_tables_exist_without_a_candidate_schema(monkeypatch, capsys):
    """VALIDATION_OP=tables_exist reads TABLES, not DBT_TARGET_SCHEMA, and prints a tables_exist block."""
    monkeypatch.setenv("VALIDATION_OP", "tables_exist")
    monkeypatch.delenv("DBT_TARGET_SCHEMA", raising=False)
    monkeypatch.setenv("TABLES", '["fx_rates"]')
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["op"] == "tables_exist"
    assert block["message"] == "TABLES entry 'fx_rates' is not <schema>.<name>"


@pytest.mark.parametrize("op", ["seed_preflight", "clone_from_prod"])
def test_main_refuses_an_old_op_name_as_unknown_before_reading_any_input(monkeypatch, capsys, op):
    """The ops' old names are unknown ops, refused before the inputs of any op are read."""
    monkeypatch.setenv("VALIDATION_OP", op)
    monkeypatch.delenv("DBT_TARGET_SCHEMA", raising=False)
    monkeypatch.delenv("NODE_ID", raising=False)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["status"] == "error"
    assert block["message"] == f"unknown VALIDATION_OP {op!r}"


def test_main_ensure_schema_calls_adapter_without_table(monkeypatch, capsys):
    """ensure_schema op creates the schema and needs no TABLE_NAME."""
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_relA")
    monkeypatch.delenv("TABLE_NAME", raising=False)
    monkeypatch.delenv("NODE_ID", raising=False)
    monkeypatch.setenv("VALIDATION_OP", "ensure_schema")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.schemas_ensured == ["_candidate_relA"]
    assert fake.schemas_dropped == []
    assert fake.builds == [] and fake.prod_builds == []
    assert fake.closed is True
    out = capsys.readouterr().out
    assert '"status":"success"' in out
    assert '"unique_id":"schema._candidate_relA"' in out


def test_main_drop_schema_calls_adapter_without_ensuring(monkeypatch, capsys):
    """drop_schema op drops the schema, needs no TABLE_NAME, and never ensures."""
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_relA")
    monkeypatch.delenv("TABLE_NAME", raising=False)
    monkeypatch.setenv("VALIDATION_OP", "drop_schema")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.schemas_dropped == ["_candidate_relA"]
    assert fake.schemas_ensured == []  # teardown must not recreate the schema
    assert fake.builds == [] and fake.prod_builds == []
    assert fake.closed is True
    assert '"status":"success"' in capsys.readouterr().out


def test_main_missing_dbt_target_schema_exits_2_with_block(monkeypatch, capsys):
    """Exit 2 when DBT_TARGET_SCHEMA is missing, with a structured error block."""
    monkeypatch.delenv("DBT_TARGET_SCHEMA", raising=False)
    monkeypatch.setenv("TABLE_NAME", "orders")
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert "missing required env var DBT_TARGET_SCHEMA" in out


# --------------------------------------------------------------------------
# main — the candidate schema rule: every op that creates, drops or builds
# acts only on a schema named _candidate_<letters, digits, underscores>
# --------------------------------------------------------------------------

def _refuse_discovery(monkeypatch):
    """Fail the test if the runner looks for an adapter or reads its inputs at all."""
    def _discover():
        raise AssertionError("the runner looked for an adapter")

    monkeypatch.setattr(runner, "discover_adapter", _discover)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: pytest.fail("the runner read the candidate SQL"))
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: pytest.fail("the runner read the candidate spec"))


@pytest.mark.parametrize("op", [
    "ensure_schema", "drop_schema", "build_from_sql", "build_from_prod", "build_from_columns", "check_binds",
    "write_empty_sql", "copy_if_exists", "read_columns",
])
def test_main_refuses_a_production_schema_for_every_op_that_takes_one(monkeypatch, capsys, op):
    """A schema named ``analytics`` is refused before any adapter is found: exit 2, one error block."""
    monkeypatch.setenv("VALIDATION_OP", op)
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "analytics")
    monkeypatch.setenv("TABLE_NAME", "orders")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")
    monkeypatch.delenv("NODE_ID", raising=False)
    _refuse_discovery(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["status"] == "error"
    assert block["message"] == (
        "DBT_TARGET_SCHEMA 'analytics' is not a candidate schema: validation creates, drops "
        "and builds only in a schema named _candidate_ followed by letters, digits or underscores"
    )


@pytest.mark.parametrize("schema", [
    "analytics",
    "_candidate_",
    "_CANDIDATE_r42",
    "_Candidate_r42",
    "x_candidate_r42",
    "candidate_r42",
    "_candidate_r-42",
    "_candidate_r42; DROP SCHEMA analytics CASCADE",
    '_candidate_r42"."analytics',
    "_candidate_r42\n",
    "_candidate_rél",
    " _candidate_r42",
])
def test_main_drop_schema_refuses_every_name_outside_the_rule(monkeypatch, capsys, schema):
    """drop_schema drops nothing for a name that is not _candidate_ and one or more [A-Za-z0-9_]."""
    monkeypatch.setenv("VALIDATION_OP", "drop_schema")
    monkeypatch.setenv("DBT_TARGET_SCHEMA", schema)
    _refuse_discovery(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["status"] == "error" and "is not a candidate schema" in block["message"]


@pytest.mark.parametrize("schema", ["_candidate_r42", "_candidate_rel_1", "_candidate_verify_r1_t2", "_candidate_0"])
def test_main_drop_schema_drops_a_candidate_schema(monkeypatch, capsys, schema):
    """A name the rule accepts reaches the adapter unchanged."""
    monkeypatch.setenv("VALIDATION_OP", "drop_schema")
    monkeypatch.setenv("DBT_TARGET_SCHEMA", schema)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.schemas_dropped == [schema]
    assert '"status":"success"' in capsys.readouterr().out


def test_main_unknown_validation_op_exits_2(monkeypatch, capsys):
    """Exit 2 on unknown VALIDATION_OP."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "bogus")
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"error"' in out


# --------------------------------------------------------------------------
# main — NEW behaviors: discovery failure, missing required adapter env
# --------------------------------------------------------------------------

def test_main_discovery_failure_exits_2_with_error_block(monkeypatch, capsys):
    """Exit 2 on adapter discovery failure."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")

    def _fail():
        raise AdapterDiscoveryError("no warehouse adapter installed")

    monkeypatch.setattr(runner, "discover_adapter", _fail)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert "no warehouse adapter installed" in out


def test_main_missing_required_env_exits_2_naming_vars(monkeypatch, capsys):
    """Exit 2 when adapter required env vars are missing."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake, required=["POSTGRES_HOST"])
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "POSTGRES_HOST" in out
    assert '"status":"error"' in out
    assert fake.closed is False  # never connected


# --------------------------------------------------------------------------
# main — build_from_columns (CANDIDATE_SPEC_PATH, bind-checked reads)
# --------------------------------------------------------------------------

def _spec(reads=None, columns=None, config=None):
    """Build a minimal build_from_columns spec dict for tests.

    *config* is omitted from the spec entirely when None, so the default case
    exercises the genuinely absent key rather than an explicit empty object.
    """
    spec = {
        "reads": list(reads) if reads is not None else [],
        "output_columns": list(columns) if columns is not None else [
            {"name": "id", "type": "BIGINT", "nullable": False},
        ],
    }
    if config is not None:
        spec["config"] = config
    return spec


def test_main_build_from_columns_checks_binds_then_builds_in_order(monkeypatch, capsys):
    """Happy path: ensure_schema, then check_binds per read in order, then build."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    columns = [
        {"name": "id", "type": "BIGINT", "nullable": False},
        {"name": "amount", "type": "DOUBLE PRECISION", "nullable": True},
    ]
    reads = [
        "SELECT id FROM _candidate_relA.upstream_a",
        "SELECT id FROM _candidate_relA.upstream_b",
    ]
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(reads, columns))

    runner.main()

    assert fake.calls == [
        ("ensure_schema", ("_candidate_relA",)),
        ("check_binds", (reads[0],)),
        ("check_binds", (reads[1],)),
        ("build_empty_from_columns", ("_candidate_relA", "orders", columns, {})),
    ]
    assert fake.checked_binds == reads
    assert fake.column_builds == [("_candidate_relA", "orders", columns, {})]
    assert fake.closed is True
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"success"' in out
    assert '"unique_id":"model.orders"' in out
    assert out.strip().endswith(result.SENTINEL_END)


def test_main_build_from_columns_check_binds_raises_blocks_build(monkeypatch, capsys):
    """A failing bind check emits an error block, exits 1, and never builds."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    reads = [
        "SELECT id FROM _candidate_relA.upstream_a",
        "SELECT missing_col FROM _candidate_relA.upstream_b",
    ]
    fake.raise_on_binds = {reads[1]: RuntimeError('column "missing_col" does not exist')}
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(reads))

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 1
    assert fake.checked_binds == reads  # attempted in order, up to and including the failure
    assert fake.column_builds == []     # binds gate the build: never reached
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"error"' in out
    assert "missing_col" in out


@pytest.mark.parametrize("path", [None, ""], ids=["unset", "empty"])
def test_main_build_from_columns_missing_spec_path_exits_2(monkeypatch, capsys, path):
    """Missing or empty CANDIDATE_SPEC_PATH for build_from_columns is bad config: exit 2."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    if path is None:
        monkeypatch.delenv("CANDIDATE_SPEC_PATH", raising=False)
    else:
        monkeypatch.setenv("CANDIDATE_SPEC_PATH", path)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"error"' in out
    assert "CANDIDATE_SPEC_PATH" in out


def test_main_build_from_columns_empty_output_columns_exits_2(monkeypatch, capsys):
    """A spec with no output_columns cannot be validated: exit 2, message names the field."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: {"reads": [], "output_columns": []})

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert "output_columns" in out


def test_main_build_from_columns_invalid_spec_json_exits_2(monkeypatch, capsys):
    """Spec JSON that fails json.loads is bad input from the control plane: exit 2.

    ``json.JSONDecodeError`` is a ``ValueError`` subclass, so it lands in the same
    except arm as an unset ``CANDIDATE_SPEC_PATH`` — both are deterministic bad input
    that no retry fixes (owner ruling on the brief's Step 1/Step 3 discrepancy).
    """
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    _stage_spec(monkeypatch, b"not-json")

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"error"' in out
    assert "Expecting value" in out  # json.JSONDecodeError message, proves it parsed


@pytest.mark.parametrize(
    "body",
    [b"[]", b"null", b"42", b'"x"'],
    ids=["list", "null", "int", "str"],
)
def test_main_build_from_columns_non_object_spec_json_exits_2(monkeypatch, capsys, body):
    """Spec JSON that parses but isn't a JSON object must still emit a block: exit 2.

    ``json.loads`` happily returns a list, ``None``, an int, or a str for valid
    JSON that isn't an object; ``load_candidate_spec`` must reject anything that
    isn't a dict itself, before ``main`` ever calls ``.get("output_columns")`` on
    it — otherwise a non-dict spec crashes with an uncaught AttributeError and
    prints no result block at all, breaking the wire contract the k8s-controller
    depends on.
    """
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    _stage_spec(monkeypatch, body)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert result.SENTINEL_BEGIN in out
    assert '"status":"error"' in out


def test_main_build_from_columns_empty_reads_still_builds(monkeypatch, capsys):
    """Zero declared reads is valid: no bind checks, still builds and succeeds."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    columns = [{"name": "id", "type": "BIGINT", "nullable": False}]
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec([], columns))

    runner.main()

    assert fake.checked_binds == []
    assert fake.column_builds == [("_candidate_relA", "orders", columns, {})]
    out = capsys.readouterr().out
    assert '"status":"success"' in out


def test_main_build_from_columns_passes_spec_config_to_the_adapter(monkeypatch, capsys):
    """The spec's config block reaches the adapter unchanged — the runner is engine-blind."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    config = {"indexes": [{"columns": ["id"], "unique": True}]}
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(config=config))

    runner.main()

    assert fake.column_builds[0][3] == config
    assert '"status":"success"' in capsys.readouterr().out


@pytest.mark.parametrize("config", [None, {}], ids=["absent", "explicit_null"])
def test_main_build_from_columns_absent_config_becomes_empty_dict(monkeypatch, capsys, config):
    """A spec with no config (or an explicit JSON null) builds with an empty block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    spec = _spec()
    if config is not None:
        spec["config"] = None
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)

    runner.main()

    assert fake.column_builds[0][3] == {}
    assert '"status":"success"' in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad", [[], "indexes", 3, True], ids=["list", "string", "int", "bool"]
)
def test_main_build_from_columns_non_object_config_exits_2(monkeypatch, capsys, bad):
    """A config that isn't a JSON object is bad input: exit 2, message names the field."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(config=bad))

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert fake.column_builds == []  # never reached the adapter
    out = capsys.readouterr().out
    assert '"status":"error"' in out
    assert "config" in out


def test_main_build_from_columns_adapter_config_rejection_fails_the_gate(monkeypatch, capsys):
    """An adapter rejecting an unknown key surfaces as an error block and exit 1.

    This is the whole point of applying config at validation: the engine's own
    fail-closed rejection has to reach the release check as a normal validation
    failure, not as a crash or a silent success.
    """
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    fake.raise_on_column_build = ValueError("unrecognized config key(s) 'sortkey'")
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(config={"sortkey": ["id"]}))

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert '"status":"error"' in out
    assert "sortkey" in out


# --------------------------------------------------------------------------
# main — build_from_columns beside production's table
# --------------------------------------------------------------------------

class _TypedWarehouse(FakeWarehouseAdapter, TypeComparison):
    """Keeps the columns of each table, and names a type as a data contract does."""

    cast_cuts_text = True

    def __init__(self, tables, lookup_error=None, kind="table"):
        super().__init__()
        self.kind = kind
        self.tables = {name: [LiveColumn(n, True, t) for n, t in columns.items()] for name, columns in tables.items()}
        self.looked_up = []
        self.lookup_error = lookup_error

    def build_empty_from_columns(self, schema, table, columns, config):
        super().build_empty_from_columns(schema, table, columns, config)
        self.tables[(schema, table)] = [LiveColumn(c["name"], c["nullable"], c["type"]) for c in columns]

    def table_columns(self, schema, table):
        self.looked_up.append(schema)
        if self.lookup_error is not None:
            raise self.lookup_error
        if (schema, table) not in self.tables:
            raise LookupError(f"table {schema}.{table} does not exist")
        return self.tables[(schema, table)]

    def _changes_in_place(self, old, new):
        return (str(old), str(new)) == ("varchar(2)", "varchar(10)")

    def relation_kind(self, schema, table):
        return self.kind

    def has_rows(self, schema, table):
        raise AssertionError("no op here asks whether a table holds rows")

    def query_columns(self, sql):
        raise UnreadableQueryError(f"no such table: {sql}")


def _build_beside_production(monkeypatch, capsys, adapter, prod_schema="analytics"):
    """Build the contract ``id BIGINT, code VARCHAR(10)``; return the exit code and the block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("PROD_SCHEMA", prod_schema)
    _stage_spec(monkeypatch, json.dumps({"reads": [], "output_columns": [
        {"name": "id", "type": "BIGINT", "nullable": False}, {"name": "code", "type": "VARCHAR(10)", "nullable": True},
    ]}).encode())
    _install_fake_adapter(monkeypatch, adapter)
    code = 0
    try:
        runner.main()
    except SystemExit as exc:
        code = exc.code
    return code, _only_block(capsys.readouterr().out)


def test_main_build_from_columns_lists_what_a_contract_changes_in_productions_table(monkeypatch, capsys):
    adapter = _TypedWarehouse({("analytics", "orders"): {"id": "BIGINT", "code": "VARCHAR(2)", "old": "DATE"}})
    code, block = _build_beside_production(monkeypatch, capsys, adapter)
    assert code == 0 and block["status"] == "success" and adapter.closed
    assert block["column_changes"] == [
        {"name": "code", "kind": "wider", "production_type": "varchar(2)", "release_type": "varchar(10)", "in_place": True},
        {"name": "old", "kind": "removed", "production_type": "DATE", "release_type": "", "in_place": False},
    ]


@pytest.mark.parametrize("kind", ["view", "materialized_view"])
def test_main_build_from_columns_compares_a_view_which_no_run_of_a_python_node_drops(monkeypatch, capsys, kind):
    adapter = _TypedWarehouse({("analytics", "orders"): {"id": "BIGINT", "code": "VARCHAR(2)"}}, kind=kind)
    code, block = _build_beside_production(monkeypatch, capsys, adapter)
    assert code == 0
    # and no ALTER TABLE changes a column of one
    assert [(change["name"], change["kind"], change["in_place"]) for change in block["column_changes"]] == [("code", "wider", False)]


@pytest.mark.parametrize("production", [
    {("analytics", "orders"): {"code": "VARCHAR(10)", "id": "BIGINT"}}, {},
], ids=["a table like the contract", "no table"])
def test_main_build_from_columns_lists_no_change_of(monkeypatch, capsys, production):
    code, block = _build_beside_production(monkeypatch, capsys, _TypedWarehouse(production))
    assert code == 0 and block["column_changes"] == []


def test_main_build_from_columns_looks_up_no_table_when_it_is_not_given_productions_schema(monkeypatch, capsys):
    adapter = _TypedWarehouse({("analytics", "orders"): {"id": "INTEGER"}})
    code, block = _build_beside_production(monkeypatch, capsys, adapter, prod_schema="")
    assert code == 0 and block["column_changes"] == [] and adapter.looked_up == []


def test_main_build_from_columns_fails_when_the_warehouse_does_not_answer_for_productions_table(monkeypatch, capsys):
    adapter = _TypedWarehouse({}, lookup_error=RuntimeError("connection reset\nmore"))
    code, block = _build_beside_production(monkeypatch, capsys, adapter)
    assert code == 1 and block["status"] == "error" and adapter.closed
    assert block["message"] == "could not look up analytics.orders: connection reset"


# --------------------------------------------------------------------------
# main — build_from_columns csv_source header check (python-csv-nodes A6)
# --------------------------------------------------------------------------

CSV_HEADER_WITH_EXTRA_BODY = b"order_id,amount,extra\n1,10.5,x\n2,20.0,y\n"
CSV_HEADER_MISSING_COLUMN_BODY = b"order_id,amount\n1,10.5\n2,20.0\n"


@pytest.fixture(scope="session")
def csv_source_bucket(minio_container):
    """Real minio-backed csv fixtures for the csv_source header-check tests.

    Uploads objects into a bucket dedicated to this module (kept separate
    from test_csv_readers_integration.py's own ``drops`` bucket so the two
    modules' session-scoped setup never race each other): a csv whose header
    has an extra undeclared column, one missing a declared column, and a
    0-byte object (FIX 6 — empty/no-header source). ``nope.csv`` is
    deliberately never uploaded, so a test can point csv_source at it to
    exercise the unreachable-source path against the real minio backend.
    """
    endpoint, access, secret = minio_container
    client = boto3.client(
        "s3", endpoint_url=endpoint,
        aws_access_key_id=access, aws_secret_access_key=secret,
    )
    client.create_bucket(Bucket="csv-validation")
    client.put_object(Bucket="csv-validation", Key="orders.csv", Body=CSV_HEADER_WITH_EXTRA_BODY)
    client.put_object(
        Bucket="csv-validation", Key="orders_missing_col.csv",
        Body=CSV_HEADER_MISSING_COLUMN_BODY,
    )
    client.put_object(Bucket="csv-validation", Key="empty.csv", Body=b"")
    return endpoint


@pytest.mark.integration
def test_main_build_from_columns_with_csv_source_checks_header(
    monkeypatch, capsys, caplog, csv_source_bucket
):
    """csv_source header conformance against a real minio object: declared
    columns are all present, and the csv's extra undeclared column ("extra")
    logs a structured warning but does not block the build."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("S3_ENDPOINT_URL", csv_source_bucket)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    columns = [
        {"name": "order_id", "type": "BIGINT", "nullable": False},
        {"name": "amount", "type": "DOUBLE PRECISION", "nullable": True},
    ]
    spec = _spec(columns=columns)
    spec["csv_source"] = "s3://csv-validation/orders.csv"
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)

    with caplog.at_level("WARNING"):
        runner.main()

    assert fake.column_builds == [("_candidate_relA", "orders", columns, {})]
    out = capsys.readouterr().out
    assert '"status":"success"' in out
    assert "csv_header_extra_columns" in caplog.text
    assert "extra" in caplog.text


@pytest.mark.integration
def test_main_build_from_columns_csv_header_missing_column_fails(
    monkeypatch, capsys, csv_source_bucket
):
    """A declared column absent from the real csv header fails the release
    gate: exit 1, error block names the missing column."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("S3_ENDPOINT_URL", csv_source_bucket)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    columns = [
        {"name": "order_id", "type": "BIGINT", "nullable": False},
        {"name": "customer_id", "type": "BIGINT", "nullable": False},
    ]
    spec = _spec(columns=columns)
    spec["csv_source"] = "s3://csv-validation/orders_missing_col.csv"
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 1
    assert fake.column_builds == []  # header check blocks the build
    out = capsys.readouterr().out
    assert '"status":"error"' in out
    assert "missing declared column" in out


@pytest.mark.integration
def test_main_build_from_columns_unreachable_csv_fails(monkeypatch, capsys, csv_source_bucket):
    """An unreachable csv_source blocks promotion: exit 1, error block emitted."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("S3_ENDPOINT_URL", csv_source_bucket)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    spec = _spec()
    spec["csv_source"] = "s3://csv-validation/nope.csv"
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 1
    assert fake.column_builds == []
    out = capsys.readouterr().out
    assert '"status":"error"' in out


@pytest.mark.integration
def test_main_build_from_columns_empty_csv_source_gives_legible_error(
    monkeypatch, capsys, csv_source_bucket
):
    """A 0-byte csv_source (fetch_header_line returns "") must not surface as
    an opaque StopIteration from csv.reader: exit 1, error block names the
    empty/no-header source (FIX 6)."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("S3_ENDPOINT_URL", csv_source_bucket)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    spec = _spec()
    spec["csv_source"] = "s3://csv-validation/empty.csv"
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 1
    assert fake.column_builds == []  # header check blocks the build
    out = capsys.readouterr().out
    assert '"status":"error"' in out
    assert "no header line" in out
    assert "s3://csv-validation/empty.csv" in out


def test_main_build_from_columns_without_csv_source_unchanged(monkeypatch, capsys):
    """No csv_source key in the spec: behavior is unchanged from before A6 —
    no header fetch is attempted, and the build proceeds straight through."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    columns = [{"name": "id", "type": "BIGINT", "nullable": False}]
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec([], columns))

    runner.main()

    assert fake.column_builds == [("_candidate_relA", "orders", columns, {})]
    assert '"status":"success"' in capsys.readouterr().out


@pytest.mark.parametrize("bad", [0, False, [], {}], ids=["zero", "false", "list", "dict"])
def test_main_build_from_columns_falsey_non_string_csv_source_exits_2(monkeypatch, capsys, bad):
    """A csv_source key that IS present but falsey and non-string (0, false,
    [], {}) must still be rejected as a type error: exit 2, never silently
    treated as 'no csv_source' (which would skip the header check entirely
    and let a malformed python-csv candidate pass promotion)."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    spec = _spec()
    spec["csv_source"] = bad
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert fake.column_builds == []  # never reached the adapter
    out = capsys.readouterr().out
    assert '"status":"error"' in out
    assert "csv_source" in out


# --------------------------------------------------------------------------
# main — sentinel-block invariant across every block-emitting exit path
# --------------------------------------------------------------------------

def _setup_success(monkeypatch):
    """Arrange a build_from_sql run that reaches the success block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_sql")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "SELECT 1 AS id")


def _setup_empty_candidate_sql(monkeypatch):
    """Arrange a build_from_sql run whose candidate SQL is empty."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_sql")
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "")


def _setup_unknown_op(monkeypatch):
    """Arrange a run with an unrecognized VALIDATION_OP."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "bogus")


def _setup_discovery_failure(monkeypatch):
    """Arrange a build_from_prod run whose adapter discovery fails."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")

    def _fail():
        raise AdapterDiscoveryError("no warehouse adapter installed")

    monkeypatch.setattr(runner, "discover_adapter", _fail)


def _setup_missing_required_env(monkeypatch):
    """Arrange a build_from_prod run whose adapter is missing required env."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.setenv("PROD_SCHEMA", "analytics")
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake, required=["POSTGRES_HOST"])


def _setup_missing_dbt_target_schema(monkeypatch):
    """Arrange a run missing the required DBT_TARGET_SCHEMA env var."""
    monkeypatch.delenv("DBT_TARGET_SCHEMA", raising=False)
    monkeypatch.setenv("TABLE_NAME", "orders")


def _setup_missing_prod_schema(monkeypatch):
    """Arrange a build_from_prod run missing the required PROD_SCHEMA env var."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_prod")
    monkeypatch.delenv("PROD_SCHEMA", raising=False)


def _setup_ensure_schema(monkeypatch):
    """Arrange an ensure_schema run that reaches the success block."""
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_relA")
    monkeypatch.delenv("TABLE_NAME", raising=False)
    monkeypatch.setenv("VALIDATION_OP", "ensure_schema")
    _install_fake_adapter(monkeypatch, FakeWarehouseAdapter())


def _setup_drop_schema(monkeypatch):
    """Arrange a drop_schema run that reaches the success block."""
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_relA")
    monkeypatch.delenv("TABLE_NAME", raising=False)
    monkeypatch.setenv("VALIDATION_OP", "drop_schema")
    _install_fake_adapter(monkeypatch, FakeWarehouseAdapter())


def _setup_check_binds_success(monkeypatch):
    """Arrange a check_binds run that reaches the success block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "check_binds")
    _install_fake_adapter(monkeypatch, FakeWarehouseAdapter())
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "select 1 from t")


def _setup_check_binds_bind_error(monkeypatch):
    """Arrange a check_binds run whose bind check raises."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "check_binds")
    fake = FakeWarehouseAdapter()
    fake.raise_on_binds = {"SELECT missing FROM t": RuntimeError("boom")}
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_sql", lambda: "SELECT missing FROM t")


def _setup_build_from_columns_success(monkeypatch):
    """Arrange a build_from_columns run that reaches the success block."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    _install_fake_adapter(monkeypatch, FakeWarehouseAdapter())
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec([], None))


def _setup_build_from_columns_check_binds_raises(monkeypatch):
    """Arrange a build_from_columns run whose bind check raises."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    fake = FakeWarehouseAdapter()
    fake.raise_on_binds = {"SELECT 1": RuntimeError("boom")}
    _install_fake_adapter(monkeypatch, fake)
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(["SELECT 1"]))


def _setup_build_from_columns_missing_spec_path(monkeypatch):
    """Arrange a build_from_columns run missing CANDIDATE_SPEC_PATH."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.delenv("CANDIDATE_SPEC_PATH", raising=False)


def _setup_build_from_columns_empty_output_columns(monkeypatch):
    """Arrange a build_from_columns run whose spec has no output_columns."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: {"reads": [], "output_columns": []})


def _setup_build_from_columns_non_object_config(monkeypatch):
    """Arrange a build_from_columns run whose spec config is not a JSON object."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    _install_fake_adapter(monkeypatch, FakeWarehouseAdapter())
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: _spec(config=["indexes"]))


def _setup_build_from_columns_non_string_csv_source(monkeypatch):
    """Arrange a build_from_columns run whose spec csv_source is not a string (FIX 3)."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    _install_fake_adapter(monkeypatch, FakeWarehouseAdapter())
    spec = _spec()
    spec["csv_source"] = 123
    monkeypatch.setattr(runner, "load_candidate_spec", lambda: spec)


def _setup_build_from_columns_invalid_json(monkeypatch):
    """Arrange a build_from_columns run whose spec body is not valid JSON."""
    _set_common_env(monkeypatch)
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    _stage_spec(monkeypatch, b"not-json")


def _make_setup_build_from_columns_non_object_spec(body: bytes):
    """Return a setup arranging a build_from_columns run whose spec body isn't a JSON object.

    A factory (not a single function) because each ``_SENTINEL_SCENARIOS`` row
    needs its own closure over a distinct non-object *body* (list/null/int/str).
    """

    def _setup(monkeypatch):
        _set_common_env(monkeypatch)
        monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
        _stage_spec(monkeypatch, body)

    return _setup


# (setup, expected SystemExit code, or None when main() returns normally)
_SENTINEL_SCENARIOS = [
    ("success", _setup_success, None),
    ("ensure_schema", _setup_ensure_schema, None),
    ("drop_schema", _setup_drop_schema, None),
    ("empty_candidate_sql", _setup_empty_candidate_sql, 2),
    ("unknown_op", _setup_unknown_op, 2),
    ("discovery_failure", _setup_discovery_failure, 2),
    ("missing_required_env", _setup_missing_required_env, 2),
    ("missing_dbt_target_schema", _setup_missing_dbt_target_schema, 2),
    ("missing_prod_schema", _setup_missing_prod_schema, 2),
    ("check_binds_success", _setup_check_binds_success, None),
    ("check_binds_bind_error", _setup_check_binds_bind_error, 1),
    ("build_from_columns_success", _setup_build_from_columns_success, None),
    ("build_from_columns_check_binds_raises", _setup_build_from_columns_check_binds_raises, 1),
    ("build_from_columns_missing_spec_path", _setup_build_from_columns_missing_spec_path, 2),
    ("build_from_columns_empty_output_columns", _setup_build_from_columns_empty_output_columns, 2),
    ("build_from_columns_non_object_config", _setup_build_from_columns_non_object_config, 2),
    (
        "build_from_columns_non_string_csv_source",
        _setup_build_from_columns_non_string_csv_source,
        2,
    ),
    ("build_from_columns_invalid_json", _setup_build_from_columns_invalid_json, 2),
    (
        "build_from_columns_non_object_json_list",
        _make_setup_build_from_columns_non_object_spec(b"[]"),
        2,
    ),
    (
        "build_from_columns_non_object_json_null",
        _make_setup_build_from_columns_non_object_spec(b"null"),
        2,
    ),
    (
        "build_from_columns_non_object_json_int",
        _make_setup_build_from_columns_non_object_spec(b"42"),
        2,
    ),
    (
        "build_from_columns_non_object_json_str",
        _make_setup_build_from_columns_non_object_spec(b'"x"'),
        2,
    ),
]


def test_main_emits_exactly_one_sentinel_block_as_last_stdout_line(monkeypatch, capsys):
    """Every block-emitting exit path prints exactly one sentinel block, block-last.

    The contract (see ``result.py``) is: exactly ONE sentinel-framed block, as the
    terminal non-empty stdout line, on every outcome that emits one. Exercises all
    twenty-two block-emitting paths through ``main()`` — success, ensure_schema,
    drop_schema, empty candidate SQL, unknown VALIDATION_OP, adapter
    discovery failure, missing required adapter env, missing DBT_TARGET_SCHEMA,
    missing PROD_SCHEMA, check_binds (success and a failing bind check), and the
    eleven build_from_columns paths (success, a failing bind check, missing
    CANDIDATE_SPEC_PATH, empty output_columns, a non-object config, a non-string
    csv_source, invalid spec JSON, and spec JSON that parses to a list/null/int/str
    instead of an object) — each in its own isolated monkeypatch context so
    scenarios cannot leak patches into one another.
    """
    for name, setup, expected_exit in _SENTINEL_SCENARIOS:
        with monkeypatch.context() as mp:
            setup(mp)
            capsys.readouterr()  # drain output from any prior scenario
            if expected_exit is None:
                runner.main()
            else:
                with pytest.raises(SystemExit) as exc:
                    runner.main()
                assert exc.value.code == expected_exit, name

            out = capsys.readouterr().out
            assert out.count(result.SENTINEL_BEGIN) == 1, name
            assert out.count(result.SENTINEL_END) == 1, name
            assert out.strip().splitlines()[-1] == result.SENTINEL_END, name


# --------------------------------------------------------------------------
# main — the node's SQL comes from a local file and is rewritten in the pod
# --------------------------------------------------------------------------

def _node_sql_env(monkeypatch, tmp_path, op, sql, tables):
    """Run *op* on a node whose compiled SQL is the local file the pod was given."""
    _set_common_env(monkeypatch)
    path = tmp_path / "compiled.sql"
    path.write_text(sql, encoding="utf-8")
    monkeypatch.setenv("VALIDATION_OP", op)
    monkeypatch.setenv("CANDIDATE_SQL_PATH", str(path))
    monkeypatch.setenv("CANDIDATE_TABLES", json.dumps(tables))


def test_main_builds_the_compiled_sql_with_each_listed_upstream_read_from_the_candidate_schema(
    monkeypatch, capsys, tmp_path
):
    _node_sql_env(
        monkeypatch, tmp_path, "build_from_sql",
        'select o.id from "analytics"."stg_orders" o join raw.events e on e.id = o.id',
        [["analytics", "stg_orders"]],
    )
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.builds == [(
        "_candidate_relA", "orders",
        'select o.id from "_candidate_relA"."stg_orders" o join raw.events e on e.id = o.id',
    )]
    assert _only_block(capsys.readouterr().out)["status"] == "success"


def test_main_bind_checks_a_dbt_tests_sql_read_from_the_candidate_schema(monkeypatch, capsys, tmp_path):
    _node_sql_env(
        monkeypatch, tmp_path, "check_binds",
        'select amount from "analytics"."orders" where amount is null',
        [["analytics", "orders"]],
    )
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.checked_binds == ['select amount from "_candidate_relA"."orders" where amount is null']
    assert fake.builds == []


@pytest.mark.parametrize("op", ["build_from_sql", "check_binds"])
@pytest.mark.parametrize(
    "sql",
    [
        "select 1; drop table analytics.orders",
        "with x as (delete from analytics.orders returning *) select * from x",
    ],
)
def test_main_refuses_node_sql_that_is_not_one_read_query_before_connecting(
    monkeypatch, capsys, tmp_path, op, sql
):
    _node_sql_env(monkeypatch, tmp_path, op, sql, [])
    connected = []

    class _Plugin:
        @staticmethod
        def required_env():
            return []

        @staticmethod
        def from_env():
            connected.append(True)
            return FakeWarehouseAdapter()

    monkeypatch.setattr(runner, "discover_adapter", lambda: ("postgres", _Plugin))

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert connected == []
    assert _only_block(capsys.readouterr().out)["status"] == "error"


@pytest.mark.parametrize(
    "tables",
    [None, "not json", '{"analytics": "orders"}', '[["analytics"]]', '[["analytics", 1]]', '["analytics.orders"]'],
    ids=["unset", "not-json", "object", "short-pair", "non-string", "flat-string"],
)
def test_main_refuses_a_missing_or_malformed_table_list(monkeypatch, capsys, tmp_path, tables):
    _node_sql_env(monkeypatch, tmp_path, "build_from_sql", "select 1", [])
    if tables is None:
        monkeypatch.delenv("CANDIDATE_TABLES")
    else:
        monkeypatch.setenv("CANDIDATE_TABLES", tables)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert fake.builds == []
    assert "CANDIDATE_TABLES" in _only_block(capsys.readouterr().out)["message"]


@pytest.mark.parametrize("path", [None, "", "missing"], ids=["unset", "empty", "no-such-file"])
def test_main_refuses_a_node_whose_sql_file_cannot_be_read(monkeypatch, capsys, tmp_path, path):
    _node_sql_env(monkeypatch, tmp_path, "build_from_sql", "select 1", [])
    if path is None:
        monkeypatch.delenv("CANDIDATE_SQL_PATH")
    elif path == "missing":
        monkeypatch.setenv("CANDIDATE_SQL_PATH", str(tmp_path / "missing.sql"))
    else:
        monkeypatch.setenv("CANDIDATE_SQL_PATH", path)
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert fake.builds == []
    assert "CANDIDATE_SQL_PATH" in _only_block(capsys.readouterr().out)["message"]


def test_main_bind_checks_each_python_read_from_the_candidate_schema(monkeypatch, capsys, tmp_path):
    _set_common_env(monkeypatch)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(_spec(["select id from analytics.upstream_a"])), encoding="utf-8")
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("CANDIDATE_SPEC_PATH", str(spec_path))
    monkeypatch.setenv("CANDIDATE_TABLES", json.dumps([["analytics", "upstream_a"]]))
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    runner.main()

    assert fake.checked_binds == ['select id from "_candidate_relA".upstream_a']
    assert len(fake.column_builds) == 1


def test_main_refuses_a_python_read_that_is_not_one_read_query_before_connecting(
    monkeypatch, capsys, tmp_path
):
    _set_common_env(monkeypatch)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(_spec(["select * into analytics.copy from analytics.up"])), encoding="utf-8")
    monkeypatch.setenv("VALIDATION_OP", "build_from_columns")
    monkeypatch.setenv("CANDIDATE_SPEC_PATH", str(spec_path))
    monkeypatch.setenv("CANDIDATE_TABLES", "[]")
    fake = FakeWarehouseAdapter()
    _install_fake_adapter(monkeypatch, fake)

    with pytest.raises(SystemExit) as exc:
        runner.main()

    assert exc.value.code == 2
    assert fake.checked_binds == [] and fake.column_builds == []
    assert fake.schemas_ensured == []


def test_main_runs_check_seed_in_a_candidate_schema(monkeypatch, capsys):
    """VALIDATION_OP=check_seed runs the seed check op once DBT_TARGET_SCHEMA is a candidate schema."""
    monkeypatch.setenv("VALIDATION_OP", "check_seed")
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_rel_1")
    monkeypatch.delenv("TABLE_NAME", raising=False)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["op"] == "check_seed"
    assert block["message"] == "missing required env var TABLE_NAME"


def test_main_refuses_check_seed_outside_a_candidate_schema(monkeypatch, capsys):
    """A seed check reads only a candidate schema's table: a production schema is refused before any input."""
    monkeypatch.setenv("VALIDATION_OP", "check_seed")
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "finance")
    monkeypatch.setenv("TABLE_NAME", "fx_rates")
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    assert "is not a candidate schema" in _only_block(capsys.readouterr().out)["message"]


@pytest.mark.parametrize(("op", "missing"), [
    ("write_empty_sql", "EMPTY_SQL_PATH"), ("copy_if_exists", "TABLE_NAME"), ("read_columns", "TABLE_NAME"),
])
def test_main_runs_the_steps_around_a_teams_own_dbt(monkeypatch, capsys, op, missing):
    """Each step runs once DBT_TARGET_SCHEMA is a candidate schema, and names the input it lacks."""
    monkeypatch.setenv("VALIDATION_OP", op)
    monkeypatch.setenv("DBT_TARGET_SCHEMA", "_candidate_rel_1")
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    block = _only_block(capsys.readouterr().out)
    assert block["op"] == op
    assert block["message"] == f"missing required env var {missing}"
