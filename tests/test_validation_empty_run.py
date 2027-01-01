"""Unit tests for the ops around a team's own dbt run on no rows: a small working adapter, no warehouse."""
import json
import stat

import pytest
import sqlglot

from continuo_engine_contract.port import (
    AdapterDiscoveryError,
    LiveColumn,
    QueryColumn,
    TableIntrospection,
    TypeComparison,
    UnreadableQueryError,
)
from continuo_python_runtime.validation import empty_run
from tests.warehouse_read_fakes import run_op, with_env

SCHEMA = "_candidate_rel_1"
ORDERS = [
    LiveColumn(name="id", nullable=False, data_type="bigint"),
    LiveColumn(name="country", nullable=True, data_type="character varying(2)"),
]


def _warehouse(tables=None, *, connect_error=None, lookup_error=None, build_error=None, required_env=()):
    """An adapter class over *tables*, ``{(schema, table): columns}``, which its builds change.

    ``cls.connected`` counts the connections. *lookup_error* and *build_error*, when
    set, are raised by every lookup and every build.
    """

    class _Warehouse(TableIntrospection):
        connected = 0
        closed = 0

        @classmethod
        def required_env(cls):
            return list(required_env)

        @classmethod
        def from_env(cls):
            cls.connected += 1
            if connect_error is not None:
                raise connect_error
            return cls()

        def table_columns(self, schema, table):
            if lookup_error is not None:
                raise lookup_error
            if (schema, table) not in type(self).tables:
                raise LookupError(f"table {schema}.{table} does not exist")
            return type(self).tables[(schema, table)]

        def has_rows(self, schema, table):
            raise AssertionError("no op here asks whether a table holds rows")

        def build_empty_from_prod(self, candidate_schema, prod_schema, table):
            if build_error is not None:
                raise build_error
            type(self).tables[(candidate_schema, table)] = type(self).tables[(prod_schema, table)]

        def close(self):
            type(self).closed += 1

    _Warehouse.tables = dict(tables or {})
    return _Warehouse


# --------------------------------------------------------------------------
# write_empty_sql
# --------------------------------------------------------------------------

@pytest.fixture
def sql_env(tmp_path):
    """The env of a write_empty_sql Job step, its SQL staged as the node's compiled SQL."""
    def _env(sql, tables=(), **changes):
        staged = tmp_path / "compiled.sql"
        staged.write_text(sql, encoding="utf-8")
        return with_env({
            "VALIDATION_OP": "write_empty_sql", "DBT_TARGET_SCHEMA": SCHEMA, "TABLE_NAME": "orders",
            "CANDIDATE_SQL_PATH": str(staged), "CANDIDATE_TABLES": json.dumps(list(tables)),
            "EMPTY_SQL_PATH": str(tmp_path / "empty.sql"),
        }, **changes)
    return _env


def _write(env, engine="postgres", cls=None):
    # The adapter names an env var no Job step without a login has.
    cls = cls or _warehouse(required_env=("POSTGRES_PASSWORD",))
    code, block = run_op(empty_run.run_write_empty_sql, env, discover=lambda: (engine, cls))
    assert cls.connected == 0
    return code, block


@pytest.mark.parametrize("engine", ["postgres", "trino", "duckdb"])
def test_it_writes_the_sql_on_the_candidate_tables_and_with_no_rows(sql_env, tmp_path, engine):
    env = sql_env('select o.id, s.name from "analytics"."stg_orders" o join "raw"."shops" s on s.id = o.shop_id',
                  [["analytics", "stg_orders"]])
    code, block = _write(env, engine)
    assert code == 0 and block["status"] == "success" and block["op"] == "write_empty_sql"
    written = (tmp_path / "empty.sql").read_text(encoding="utf-8")
    parsed = sqlglot.parse_one(written, dialect=engine)
    read = {f"{t.db}.{t.name}" for t in parsed.find_all(sqlglot.exp.Table)}
    # The upstream the release check built is read there, and a source where it is.
    assert read == {f"{SCHEMA}.stg_orders", "raw.shops"}
    # No engine reads a row to answer it.
    assert parsed.args["where"].this.sql() == "1 = 0"


def test_the_sql_keeps_its_ctes_its_union_its_order_and_a_last_comment(sql_env, tmp_path):
    code, _ = _write(sql_env("with a as (select 1 as id)\nselect id from a union all select 2 order by id -- the end"))
    assert code == 0
    parsed = sqlglot.parse_one((tmp_path / "empty.sql").read_text(encoding="utf-8"), dialect="postgres")
    assert parsed.find(sqlglot.exp.Union) and parsed.find(sqlglot.exp.CTE) and parsed.find(sqlglot.exp.Order)
    assert parsed.args["where"].this.sql() == "1 = 0"


@pytest.mark.parametrize("engine", ["postgres", "trino", "duckdb"])
def test_a_last_semicolon_moves_to_the_end_of_the_query(sql_env, tmp_path, engine):
    # dbt's own macro then does with it what it does with the team's in production.
    code, _ = _write(sql_env("select ';' as s -- a;\nfrom raw.shops ; \n"), engine)
    assert code == 0
    assert (tmp_path / "empty.sql").read_text(encoding="utf-8") == (
        "select * from (\nselect ';' as s -- a;\nfrom raw.shops  \n\n) as continuo_no_rows where 1 = 0;\n"
    )


def test_every_character_of_the_team_reaches_the_file(sql_env, tmp_path):
    staged = "select 'a\r\nb' as s,\r\n\t1 as id -- the end;"
    env = sql_env("")
    (tmp_path / "compiled.sql").write_bytes(staged.encode())
    code, _ = _write(env)
    assert code == 0
    assert (tmp_path / "empty.sql").read_bytes().decode() == (
        f"select * from (\n{staged}\n) as continuo_no_rows where 1 = 0\n"
    )


def test_the_team_image_user_can_read_the_file(sql_env, tmp_path):
    _write(sql_env("select 1 as id"))
    assert stat.S_IMODE((tmp_path / "empty.sql").stat().st_mode) == 0o644


def test_text_outside_ascii_stays_as_it_is(sql_env, tmp_path):
    _write(sql_env("select 'Zürich 🚀' as city"))
    assert "'Zürich 🚀'" in (tmp_path / "empty.sql").read_text(encoding="utf-8")


@pytest.mark.parametrize(("sql", "said"), [
    ("delete from analytics.orders", "DELETE"),
    ("select 1; select 2", "2 statements"),
    ("def model(dbt, session):\n    return 1", "does not parse"),
])
def test_sql_that_is_not_one_read_query_is_refused(sql_env, tmp_path, sql, said):
    code, block = _write(sql_env(sql))
    assert code == 2 and block["status"] == "error" and said in block["message"]
    assert not (tmp_path / "empty.sql").exists()


@pytest.mark.parametrize("name", ["CANDIDATE_SQL_PATH", "CANDIDATE_TABLES", "EMPTY_SQL_PATH"])
def test_a_missing_input_of_the_sql_step_is_named(sql_env, name):
    code, block = _write(sql_env("select 1 as id", **{name: None}))
    assert code == 2 and block["status"] == "error" and name in block["message"]


def test_a_folder_it_cannot_write_is_named(sql_env, tmp_path):
    code, block = _write(sql_env("select 1 as id", EMPTY_SQL_PATH=str(tmp_path / "missing" / "empty.sql")))
    assert code == 2 and block["status"] == "error" and "EMPTY_SQL_PATH" in block["message"]


def test_an_image_with_no_adapter_is_named(sql_env):
    def _none():
        raise AdapterDiscoveryError("no engine adapter installed")
    code, block = run_op(empty_run.run_write_empty_sql, sql_env("select 1 as id"), discover=_none)
    assert code == 2 and block["message"] == "no engine adapter installed"


# --------------------------------------------------------------------------
# copy_if_exists
# --------------------------------------------------------------------------

COPY = {"VALIDATION_OP": "copy_if_exists", "DBT_TARGET_SCHEMA": SCHEMA, "PROD_SCHEMA": "analytics", "TABLE_NAME": "orders_snapshot"}


def _copy(cls, **changes):
    return run_op(empty_run.run_copy_if_exists, with_env(COPY, **changes), cls)


def test_a_table_production_holds_is_copied_empty():
    cls = _warehouse({("analytics", "orders_snapshot"): ORDERS})
    code, block = _copy(cls)
    assert code == 0 and block["status"] == "success" and block["copied"] is True
    assert cls.tables[(SCHEMA, "orders_snapshot")] == ORDERS and cls.closed == 1


def test_a_table_production_never_built_is_not_copied():
    cls = _warehouse()
    code, block = _copy(cls)
    assert code == 0 and block["status"] == "success" and block["copied"] is False
    assert cls.tables == {} and cls.closed == 1


def test_a_copy_that_fails_fails_the_op():
    cls = _warehouse({("analytics", "orders_snapshot"): ORDERS}, build_error=RuntimeError("permission denied\nmore"))
    code, block = _copy(cls)
    assert code == 1 and block["status"] == "error" and cls.closed == 1
    assert block["message"] == "could not copy analytics.orders_snapshot: permission denied"


def test_a_lookup_that_fails_is_no_missing_table():
    code, block = _copy(_warehouse(lookup_error=RuntimeError("permission denied for schema analytics")))
    assert code == 1 and block["status"] == "error" and block["copied"] is False
    assert block["message"] == "could not look up analytics.orders_snapshot: permission denied for schema analytics"


@pytest.mark.parametrize("name", ["PROD_SCHEMA", "TABLE_NAME"])
def test_a_missing_input_of_the_copy_is_named(name):
    code, block = _copy(_warehouse(), **{name: None})
    assert code == 2 and block["message"] == f"missing required env var {name}"


# --------------------------------------------------------------------------
# read_columns
# --------------------------------------------------------------------------

READ = {"VALIDATION_OP": "read_columns", "DBT_TARGET_SCHEMA": SCHEMA, "TABLE_NAME": "orders", "NODE_ID": "analytics.orders"}


def _read(cls, **changes):
    return run_op(empty_run.run_read_columns, with_env(READ, **changes), cls)


def test_it_reports_the_columns_of_the_table_dbt_built():
    cls = _warehouse({(SCHEMA, "orders"): ORDERS})
    code, block = _read(cls)
    assert code == 0 and block["status"] == "success" and block["message"] == ""
    assert block["op"] == "read_columns" and block["unique_id"] == "analytics.orders"
    assert block["columns"] == [
        {"name": "id", "data_type": "bigint", "nullable": False},
        {"name": "country", "data_type": "character varying(2)", "nullable": True},
    ]
    assert cls.closed == 1


def test_a_table_dbt_did_not_build_fails_the_op():
    code, block = _read(_warehouse())
    assert code == 1 and block["status"] == "error" and block["reason"] == "table_not_built"
    assert block["message"] == (
        "the project's dbt command ended well but built no table or view orders in the candidate schema "
        f"{SCHEMA}: it selected no node, or gave the table another name or place"
    )
    assert block["columns"] == []


def _comparing(
    built, given=None, *, production=None, view=False, query_error=None, production_error=None, missing_error=None
):
    """The warehouse holds the table with the columns *built*, and a query gives the columns *given*.

    *production*, when given, holds the columns of production's table of the same name, or of the
    *view* that has it. Each maps a column's name to its type. ``cls.asked`` holds each query as it
    was asked, and ``cls.looked_up`` the schema of each table it was asked for. A lookup in
    production raises *production_error* when it is set, and a query of a table that the catalog
    does not list there *missing_error*.
    """
    tables = {SCHEMA: built, **({} if production is None else {"analytics": production})}
    held = {(schema, "orders"): [LiveColumn(n, True, t) for n, t in columns.items()] for schema, columns in tables.items()}

    class _Comparing(_warehouse(held), TypeComparison):
        cast_cuts_text = True
        asked = []
        looked_up = []

        def table_columns(self, schema, table):
            type(self).looked_up.append(schema)
            if production_error is not None and schema == "analytics":
                raise production_error
            return super().table_columns(schema, table)

        def query_columns(self, sql):
            type(self).asked.append(sql)
            if sql == 'SELECT * FROM "analytics"."orders"' and production is None:
                raise missing_error or UnreadableQueryError('relation "analytics.orders" does not exist')
            if query_error is not None:
                raise query_error
            return [QueryColumn(n, t) for n, t in given.items()]

        def _changes_in_place(self, old, new):
            return (str(old), str(new)) == ("varchar(2)", "varchar(10)")

        def is_view(self, schema, table):
            return view and schema == "analytics"

    return _Comparing


@pytest.fixture
def read_with_sql(tmp_path):
    """Runs read_columns with the SQL write_empty_sql wrote, ending in *end*."""
    def _read_with_sql(cls, *, end=""):
        path = tmp_path / "node.sql"
        path.write_text(f"select * from (\nselect 1 as id -- ;\n) as continuo_no_rows where 1 = 0{end}\n", encoding="utf-8")
        return _read(cls, EMPTY_SQL_PATH=str(path))
    return _read_with_sql


def test_a_column_too_small_for_its_sql_fails_the_op_and_names_the_others_that_can_fail(read_with_sql):
    cls = _comparing(
        built={"code": "character varying(10)", "amount": "numeric(5,2)", "total": "numeric(7,2)", "id": "bigint"},
        given={"code": "character varying(50)", "amount": "numeric(12,2)", "total": "numeric", "id": "bigint"},
    )
    code, block = read_with_sql(cls)
    assert code == 1 and block["status"] == "error" and block["reason"] == "contract_too_small"
    assert block["message"].splitlines() == [
        "orders.code: the SQL gives varchar(50), the contract allows varchar(10). Make the size in the contract 50, "
        "or remove the size. Do not cast: a cast cuts long values without an error.",
        "orders.amount: the SQL gives decimal(12,2), the contract allows decimal(5,2). Make the contract decimal(12,2).",
    ]
    assert block["warnings"] == [
        "orders.total: the SQL gives a number with no size, the contract allows decimal(7,2). "
        "Write decimal(38,2) in the contract."
    ]
    assert [c["name"] for c in block["columns"]] == ["code", "amount", "total", "id"] and cls.closed == 1


def test_a_size_that_is_not_known_only_warns(read_with_sql, caplog):
    code, block = read_with_sql(_comparing(built={"code": "character varying(10)"}, given={"code": "text"}))
    assert code == 0 and block["status"] == "success" and block["message"] == ""
    (warning,) = block["warnings"]
    assert warning.startswith("orders.code: the SQL gives text with no size, the contract allows varchar(10).")
    assert warning in caplog.text


@pytest.mark.parametrize("end", ["", ";"])
def test_the_adapter_gets_the_sql_as_one_query_with_no_semicolon_at_its_end(read_with_sql, end):
    # A last semicolon of the team's SQL reaches this op for a view on Trino, which refuses one.
    cls = _comparing(built={"id": "bigint"}, given={"id": "bigint"})
    code, block = read_with_sql(cls, end=end)
    assert code == 0 and block["warnings"] == []
    assert cls.asked == ["select * from (\nselect 1 as id -- ;\n) as continuo_no_rows where 1 = 0"]


def test_without_the_sql_nothing_is_compared():
    cls = _comparing(built={"code": "varchar(1)"}, given={"code": "varchar(5)"})
    code, block = _read(cls)
    assert code == 0 and block["warnings"] == [] and cls.asked == []


def test_an_adapter_that_cannot_compare_says_so_in_the_log(read_with_sql, caplog):
    code, block = read_with_sql(_warehouse({(SCHEMA, "orders"): ORDERS}))
    assert code == 0 and block["warnings"] == []
    assert "cannot compare the table orders with its SQL" in caplog.text


@pytest.mark.parametrize(("built", "given"), [("varchar(1)", "varchar(5)"), ("varchar(1)", "varchar")])
def test_of_many_columns_the_block_names_all_and_has_the_sentences_of_the_first(read_with_sql, caplog, built, given):
    def said_of(names):
        caplog.clear()
        _, block = read_with_sql(_comparing(built=dict.fromkeys(names, built), given=dict.fromkeys(names, given)))
        assert all(caplog.text.count(f"orders.{name}: ") == 1 for name in names)
        return block["message"].splitlines() or block["warnings"]

    names = [f"c{i}" for i in range(1, 13)]
    assert [sentence.split(": ")[0] for sentence in said_of(names[:10])] == [f"orders.{name}" for name in names[:10]]
    *first, last = said_of(names)
    assert [sentence.split(": ")[0] for sentence in first] == [f"orders.{name}" for name in names[:9]]
    assert last == "orders: 3 more columns like these: c10, c11, c12"


def test_the_columns_of_a_very_wide_table_stay_out_of_the_block_and_its_sentences_stay_in(read_with_sql, caplog):
    def block_of(width):
        names = [f"a_column_of_a_wide_table_{i}" for i in range(width)]
        _, block = read_with_sql(_comparing(
            built=dict.fromkeys(names, "character varying(10)"),
            given={name: ("character varying(50)", "text")[i % 2] for i, name in enumerate(names)},
        ))
        for said in (block["message"].splitlines(), block["warnings"]):
            assert len(said) == 10
            assert said[-1].startswith(f"orders: {width // 2 - 9} more columns like these: a_column_of_a_wide_table_")
            assert said[-1].count("a_column") == 50 and said[-1].endswith(", ...")
        # continuo's worker drops a whole block over 96 KiB, and it counts a quote as two bytes.
        assert len(json.dumps(json.dumps(block))) < 96 * 1024
        return block

    assert len(block_of(500)["columns"]) == 500 and "the result block" not in caplog.text
    assert block_of(2000)["columns"] == []
    assert "orders: the result block holds none of its 2000 columns, because the list is too long for it" in caplog.text


def test_sql_that_only_dbts_own_session_can_read_is_not_compared(read_with_sql, caplog):
    # dbt has just built the model from this SQL, so the model is right. The session of the op
    # has no search_path of the profile, no sql_header and no database that the profile attaches.
    refused = UnreadableQueryError("function fx_rate() does not exist\nmore")
    cls = _comparing(built={"id": "bigint"}, given={}, query_error=refused)
    code, block = read_with_sql(cls)
    assert code == 0 and block["status"] == "success" and block["warnings"] == []
    assert [c["name"] for c in block["columns"]] == ["id"] and cls.closed == 1
    assert "orders: its table is not compared with its SQL, because only dbt's own session can read that SQL" in caplog.text
    assert "function fx_rate() does not exist" in caplog.text


def test_a_warehouse_that_gives_no_answer_about_the_sql_fails_the_read(read_with_sql):
    cls = _comparing(built={"code": "varchar(1)"}, given={}, query_error=RuntimeError("connection reset\nmore"))
    code, block = read_with_sql(cls)
    assert code == 1 and block["status"] == "error" and block["warnings"] == [] and cls.closed == 1
    assert block["message"] == "could not read the columns the SQL of orders gives: connection reset"


def test_a_sql_file_that_holds_no_read_query_is_a_bad_input(read_with_sql):
    cls = _comparing(built={"id": "bigint"}, given={}, query_error=ValueError("expected one read query, got nothing"))
    code, block = read_with_sql(cls)
    assert code == 2 and block["status"] == "error" and cls.closed == 1
    assert block["message"] == "EMPTY_SQL_PATH holds no read query: expected one read query, got nothing"


def test_a_missing_sql_file_is_named(tmp_path):
    cls = _comparing(built={"id": "bigint"}, given={"id": "bigint"})
    code, block = _read(cls, EMPTY_SQL_PATH=str(tmp_path / "missing.sql"))
    assert code == 2 and "EMPTY_SQL_PATH" in block["message"] and cls.connected == 0


# --------------------------------------------------------------------------
# read_columns beside production's table
# --------------------------------------------------------------------------

def _read_beside_production(cls, **changes):
    return _read(cls, **{"PROD_SCHEMA": "analytics", "CANDIDATE_TABLES": "[]", **changes})


def test_each_column_that_differs_from_productions_table_is_listed_and_fails_nothing(caplog):
    cls = _comparing(
        production={"id": "bigint", "code": "character varying(2)", "total": "integer", "old": "date"},
        built={"id": "bigint", "code": "character varying(10)", "total": "bigint", "amount": "numeric(12,2)"},
    )
    with caplog.at_level("INFO"):
        code, block = _read_beside_production(cls)
    assert code == 0 and block["status"] == "success" and block["warnings"] == [] and cls.closed == 1
    assert block["column_changes"] == [
        {"name": "code", "kind": "wider", "production_type": "varchar(2)", "release_type": "varchar(10)", "in_place": True},
        {"name": "total", "kind": "wider", "production_type": "integer", "release_type": "bigint", "in_place": False},
        {"name": "amount", "kind": "added", "production_type": "", "release_type": "decimal(12,2)", "in_place": False},
        {"name": "old", "kind": "removed", "production_type": "date", "release_type": "", "in_place": False},
    ]
    assert "analytics.orders: the column code is varchar(2), and varchar(10) in this release" in caplog.text
    assert "analytics.orders: the column amount is new in this release" in caplog.text
    assert "analytics.orders: the column old is not in this release" in caplog.text


def test_a_table_like_productions_lists_no_change():
    columns = {"id": "bigint", "code": "character varying(2)"}
    code, block = _read_beside_production(_comparing(production=dict(reversed(columns.items())), built=columns))
    assert code == 0 and block["column_changes"] == []


def test_a_table_that_production_does_not_hold_lists_no_change():
    code, block = _read_beside_production(_comparing(built={"id": "bigint"}))
    assert code == 0 and block["column_changes"] == []


def test_a_table_that_the_warehouse_cannot_load_is_no_missing_table():
    # trino lists no column of such a table, as if it was not there
    cls = _comparing(built={"id": "bigint"}, missing_error=RuntimeError("Metadata not found in metadata location\nmore"))
    code, block = _read_beside_production(cls)
    assert code == 1 and block["status"] == "error" and block["column_changes"] == [] and cls.closed == 1
    assert block["message"] == "could not look up analytics.orders: Metadata not found in metadata location"


def test_a_view_in_the_place_of_productions_table_lists_no_change():
    # dbt drops such a view and creates the table new.
    cls = _comparing(production={"id": "integer"}, built={"id": "bigint"}, view=True)
    code, block = _read_beside_production(cls)
    assert code == 0 and block["column_changes"] == []


def test_without_productions_schema_its_table_is_not_looked_up():
    cls = _comparing(production={"id": "integer"}, built={"id": "bigint"})
    code, block = _read(cls)
    assert code == 0 and block["column_changes"] == [] and cls.looked_up == [SCHEMA]


def test_a_name_duckdb_made_from_the_candidate_schema_is_no_change():
    cls = _comparing(
        production={"max(lake.analytics.stg_orders.id)": "BIGINT"}, built={f"max(lake.{SCHEMA}.stg_orders.id)": "BIGINT"},
    )
    code, block = _read_beside_production(cls, CANDIDATE_TABLES='[["analytics", "stg_orders"]]')
    assert code == 0 and block["column_changes"] == []


def test_a_contract_that_is_too_small_still_lists_what_changes_in_production(read_with_sql, monkeypatch):
    cls = _comparing(
        production={"code": "character varying(2)"}, built={"code": "character varying(10)"},
        given={"code": "character varying(50)"},
    )
    monkeypatch.setitem(READ, "PROD_SCHEMA", "analytics")
    monkeypatch.setitem(READ, "CANDIDATE_TABLES", "[]")
    code, block = read_with_sql(cls)
    assert code == 1 and block["reason"] == "contract_too_small"
    assert [change["name"] for change in block["column_changes"]] == ["code"]


def test_an_adapter_that_cannot_compare_says_so_and_lists_no_change(caplog):
    cls = _warehouse({(SCHEMA, "orders"): ORDERS, ("analytics", "orders"): ORDERS[:1]})
    code, block = _read_beside_production(cls)
    assert code == 0 and block["column_changes"] == []
    assert "cannot compare the table orders with production's" in caplog.text


def test_a_warehouse_that_does_not_answer_for_productions_table_fails_the_read():
    cls = _comparing(production={}, built={"id": "bigint"}, production_error=RuntimeError("connection reset\nmore"))
    code, block = _read_beside_production(cls)
    assert code == 1 and block["status"] == "error" and block["column_changes"] == [] and cls.closed == 1
    assert block["message"] == "could not look up analytics.orders: connection reset"


def test_a_missing_list_of_candidate_tables_is_named():
    cls = _comparing(production={"id": "bigint"}, built={"id": "bigint"})
    code, block = _read_beside_production(cls, CANDIDATE_TABLES=None)
    assert code == 2 and "CANDIDATE_TABLES" in block["message"] and cls.connected == 0


def test_the_changes_of_a_very_wide_table_fit_in_the_block(read_with_sql, monkeypatch, caplog):
    monkeypatch.setitem(READ, "PROD_SCHEMA", "analytics")
    monkeypatch.setitem(READ, "CANDIDATE_TABLES", "[]")

    def block_of(width):
        names = [f"a_column_of_a_wide_table_{i}" for i in range(width)]
        _, block = read_with_sql(_comparing(
            production=dict.fromkeys(names, "character varying(2)"), built=dict.fromkeys(names, "character varying(10)"),
            given={name: ("character varying(50)", "text")[i % 2] for i, name in enumerate(names)},
        ))
        # continuo's worker drops a whole block over 96 KiB, and it counts a quote as two bytes.
        assert len(json.dumps(json.dumps(block))) < 96 * 1024
        assert block["message"] and block["warnings"]
        return block

    block = block_of(200)
    assert len(block["columns"]) == len(block["column_changes"]) == 200
    assert all(change["in_place"] for change in block["column_changes"])

    # A list that leaves some out says of none that it is done in place: continuo must know them all.
    block = block_of(2000)
    assert block["columns"] == [] and 300 < len(block["column_changes"]) < 2000
    assert not any(change["in_place"] for change in block["column_changes"])
    assert "analytics.orders: 2000 columns change, and the result block holds" in caplog.text


def test_a_lookup_that_fails_fails_the_read():
    code, block = _read(_warehouse(lookup_error=RuntimeError("connection reset")))
    assert code == 1 and block["message"] == f"could not look up {SCHEMA}.orders: connection reset"


def test_a_missing_table_name_is_named():
    code, block = _read(_warehouse(), TABLE_NAME=None)
    assert code == 2 and block["message"] == "missing required env var TABLE_NAME"


# --------------------------------------------------------------------------
# both ops that sign in
# --------------------------------------------------------------------------

@pytest.mark.parametrize(("run", "env"), [(empty_run.run_copy_if_exists, COPY), (empty_run.run_read_columns, READ)])
def test_a_warehouse_it_cannot_reach_fails_the_op(run, env):
    code, block = run_op(run, env, _warehouse(connect_error=RuntimeError("connection refused\nmore")))
    assert code == 1 and block["status"] == "error" and block["reason"] == "warehouse_unreachable"
    assert block["message"] == "warehouse_unreachable: connection refused"


@pytest.mark.parametrize(("run", "env"), [(empty_run.run_copy_if_exists, COPY), (empty_run.run_read_columns, READ)])
def test_a_missing_login_and_an_adapter_that_reads_no_columns_are_input_errors(run, env):
    code, block = run_op(run, env, _warehouse(required_env=("POSTGRES_HOST",)))
    assert code == 2 and "POSTGRES_HOST" in block["message"]

    class _NoIntrospection:
        @staticmethod
        def required_env():
            return []

    code, block = run_op(run, env, _NoIntrospection)
    assert code == 2 and block["message"] == "the 'fake' adapter cannot read a table's columns (table_columns)"
