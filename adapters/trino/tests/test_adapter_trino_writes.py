"""Write paths of the trino adapter over a scripted connection: statements in order.

The live behavior (Iceberg commits, NOT NULL in the stage, MERGE semantics) is
covered by the integration suites; this file pins which statements run, in
what order, and what happens when one of them fails.
"""
import logging
import re

import pyarrow as pa
import pytest

from continuo_engine_contract.keys import DuplicateKeyError
from continuo_engine_contract.port import LiveColumn
from continuo_engine_contract.views import ViewDefinition
import continuo_trino_adapter.adapter as adapter_module
from continuo_trino_adapter.adapter import TrinoAdapter


class _ScriptedCursor:
    # As on a trino cursor whose query returned rows, or gave no count.
    description = None
    update_type = None
    rowcount = -1

    def __init__(self, conn: "_ScriptedConnection") -> None:
        self._conn = conn
        self._rows: list = []

    def execute(self, statement, params=None):
        self._conn.statements.append(statement)
        self._conn.params.append(params)
        for marker, error in self._conn.fail_on.items():
            if marker in statement:
                raise error
        self._rows = next(
            (rows for marker, rows in self._conn.rows_for.items() if marker in statement), []
        )

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class _ScriptedConnection:
    """Records statements; answers and fails by substring of the statement."""

    def __init__(self, rows_for=None, fail_on=None):
        self.statements: list[str] = []
        self.params: list = []
        self.rows_for = {"$properties": [["s3://warehouse/s/t-0abc"]], **(rows_for or {})}
        self.fail_on = dict(fail_on or {})

    def cursor(self):
        return _ScriptedCursor(self)


def _adapter(conn):
    return TrinoAdapter(conn, "iceberg")


def _ref(statement, kind):
    """The quoted reference of the __continuo_<kind>_<hex> table in *statement*."""
    return re.search(rf'"iceberg"\."s"\."__continuo_{kind}_(?:[0-9a-f]{{16}}_)?[0-9a-f]{{32}}"', statement).group(0)


def _name(ref):
    return ref.rsplit(".", 1)[1].strip('"')


LOCATION_QUERY = 'SELECT value FROM "iceberg"."s"."t$properties" WHERE key = \'location\''


CONTRACT = {
    "columns": [{"name": "id", "type": "BIGINT", "nullable": False}], "config": {"partitioning": ["id"]},
}
EXISTS = {"information_schema.tables": [["t", "BASE TABLE"]]}


def test_a_first_load_builds_the_stage_from_the_contract_and_renames_it_once():
    conn = _ScriptedConnection()
    _adapter(conn).load("s", "t", pa.table({"id": [1, 2]}), **CONTRACT)
    schema, leftovers, *s = conn.statements
    stage = _ref(s[0], "stage")
    assert schema == 'CREATE SCHEMA IF NOT EXISTS "iceberg"."s"'
    assert leftovers.startswith('SELECT table_name, table_type FROM "iceberg".information_schema.tables ')
    assert s == [
        f"CREATE TABLE {stage} (\"id\" BIGINT NOT NULL) WITH (partitioning = ARRAY['id'])",
        f'INSERT INTO {stage} ("id") VALUES (?), (?)',
        f'ALTER TABLE {stage} RENAME TO "iceberg"."s"."t"',
    ]


def test_a_later_load_renames_the_old_table_away_and_drops_it():
    conn = _ScriptedConnection(rows_for=EXISTS)
    _adapter(conn).load("s", "t", pa.table({"id": pa.array([], pa.int64())}), **CONTRACT)
    s = conn.statements[2:]
    stage, old = _ref(s[0], "stage"), _ref(s[1], "old")
    assert s[1:] == [
        f'ALTER TABLE "iceberg"."s"."t" RENAME TO {old}',
        f'ALTER TABLE {stage} RENAME TO "iceberg"."s"."t"',
        f"DROP TABLE {old}",
    ]


@pytest.mark.parametrize("bad", [
    {"columns": [{"name": "id", "type": "INT; DROP"}]},
    {"config": {"partitioned_by": ["id"]}},
    {"views": [ViewDefinition("s", "v", "SELECT 1; DROP TABLE t")]},
])
def test_a_load_with_a_bad_contract_or_view_sends_nothing(bad):
    conn = _ScriptedConnection()
    with pytest.raises(ValueError):
        _adapter(conn).load("s", "t", pa.table({"id": [1]}), **{**CONTRACT, **bad})
    assert conn.statements == []


def test_a_failed_stage_insert_on_load_drops_the_stage_and_never_swaps():
    conn = _ScriptedConnection(rows_for=EXISTS, fail_on={"VALUES (?": RuntimeError("NOT NULL violated")})
    with pytest.raises(RuntimeError, match="NOT NULL"):
        _adapter(conn).load("s", "t", pa.table({"id": [1]}), **CONTRACT)
    stage = _ref(conn.statements[2], "stage")
    assert conn.statements[-1] == f"DROP TABLE {stage}"
    assert not any("RENAME" in statement for statement in conn.statements)


def test_a_failed_second_rename_puts_the_old_table_back_and_drops_the_stage():
    conn = _ScriptedConnection(rows_for=EXISTS, fail_on={
        'ALTER TABLE "iceberg"."s"."__continuo_stage_': RuntimeError("catalog hiccup"),
    })
    with pytest.raises(RuntimeError, match="catalog hiccup"):
        _adapter(conn).load("s", "t", pa.table({"id": [1]}), **CONTRACT)
    stage, old = _ref(conn.statements[2], "stage"), _ref(conn.statements[4], "old")
    assert conn.statements[-2:] == [f'ALTER TABLE {old} RENAME TO "iceberg"."s"."t"', f"DROP TABLE {stage}"]


def test_an_old_table_that_cannot_be_dropped_does_not_fail_a_load_that_is_done(caplog):
    conn = _ScriptedConnection(rows_for=EXISTS, fail_on={
        'DROP TABLE "iceberg"."s"."__continuo_old_': RuntimeError("catalog hiccup"),
    })
    with caplog.at_level(logging.WARNING, logger="continuo_trino_adapter"):
        _adapter(conn).load("s", "t", pa.table({"id": [1]}), **CONTRACT)
    assert "best-effort cleanup of table" in caplog.text


def test_table_columns_reads_information_schema_with_lowercased_names():
    conn = _ScriptedConnection(rows_for={"information_schema.columns": [["id", "NO", "bigint"], ["label", "YES", "varchar"]]})
    columns = _adapter(conn).table_columns("MixedSchema", "MixedTable")
    assert columns == [LiveColumn("id", False, "bigint"), LiveColumn("label", True, "varchar")]
    assert conn.statements == [
        'SELECT column_name, is_nullable, data_type FROM "iceberg".information_schema.columns '
        "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position"
    ]
    assert conn.params == [["mixedschema", "mixedtable"]]


def test_table_columns_of_a_missing_table_raises_lookup_error():
    with pytest.raises(LookupError, match=r"s\.t"):
        _adapter(_ScriptedConnection()).table_columns("s", "t")


def test_append_statement_names_and_quotes_every_column():
    assert adapter_module._append_statement(
        '"iceberg"."s"."t"', '"iceberg"."s"."st"', ["order", "Rate", "pct%"]
    ) == (
        'INSERT INTO "iceberg"."s"."t" ("order", "Rate", "pct%") '
        'SELECT "order", "Rate", "pct%" FROM "iceberg"."s"."st"'
    )


def test_append_stages_then_inserts_once_then_drops_the_stage():
    conn = _ScriptedConnection()
    _adapter(conn).append("s", "t", pa.table({"id": [1, 2]}))
    s = conn.statements
    stage = _ref(s[1], "stage")
    assert s == [
        LOCATION_QUERY,
        f'CREATE TABLE {stage} (LIKE "iceberg"."s"."t" INCLUDING PROPERTIES) '
        f"WITH (location = 's3://warehouse/s/{_name(stage)}')",
        f'INSERT INTO {stage} ("id") VALUES (?), (?)',
        f'INSERT INTO "iceberg"."s"."t" ("id") SELECT "id" FROM {stage}',
        f"DROP TABLE {stage}",
    ]


def test_append_of_zero_rows_creates_no_stage():
    conn = _ScriptedConnection()
    _adapter(conn).append("s", "t", pa.table({"id": pa.array([], pa.int64())}))
    assert conn.statements == []


def test_a_failed_stage_insert_never_touches_the_target_and_drops_the_stage():
    conn = _ScriptedConnection(fail_on={"VALUES (?": RuntimeError("NOT NULL violated")})
    with pytest.raises(RuntimeError, match="NOT NULL"):
        _adapter(conn).append("s", "t", pa.table({"id": [1]}))
    stage = _ref(conn.statements[1], "stage")
    assert not any(st.startswith('INSERT INTO "iceberg"."s"."t"') for st in conn.statements)
    assert conn.statements[-1] == f"DROP TABLE {stage}"


def test_a_failed_stage_drop_after_the_commit_is_only_logged(caplog):
    conn = _ScriptedConnection(
        fail_on={'DROP TABLE "iceberg"."s"."__continuo_stage_': RuntimeError("catalog hiccup")}
    )
    with caplog.at_level(logging.WARNING, logger="continuo_trino_adapter"):
        _adapter(conn).append("s", "t", pa.table({"id": [1]}))
    assert any(st.startswith('INSERT INTO "iceberg"."s"."t"') for st in conn.statements)
    assert "best-effort cleanup of table" in caplog.text


_FX = [
    {"name": "rate_date", "type": "DATE", "nullable": False},
    {"name": "base", "type": "VARCHAR(3)", "nullable": False},
]


def test_ensure_table_with_a_key_emits_the_same_ddl_as_without():
    keyed, plain = _ScriptedConnection(), _ScriptedConnection()
    _adapter(keyed).ensure_table("s", "t", _FX, config={}, primary_key=("rate_date", "base"))
    _adapter(plain).ensure_table("s", "t", _FX, config={})
    assert keyed.statements == plain.statements


def test_an_upsert_key_on_a_format_version_1_table_is_rejected_before_any_ddl():
    conn = _ScriptedConnection()
    with pytest.raises(ValueError, match="format_version"):
        _adapter(conn).ensure_table(
            "s", "t", _FX, config={"format_version": 1}, primary_key=("rate_date", "base")
        )
    assert conn.statements == []


def test_format_version_1_without_a_key_is_still_allowed():
    conn = _ScriptedConnection()
    _adapter(conn).ensure_table("s", "t", _FX, config={"format_version": 1})
    assert conn.statements[-1].endswith("WITH (format_version = 1)")


def test_merge_statement_overwrites_non_key_columns_and_inserts_the_rest():
    assert adapter_module._merge_statement(
        '"iceberg"."s"."t"', '"iceberg"."s"."st"', ["order", "Rate", "pct%"], ["order", "Rate"]
    ) == (
        'MERGE INTO "iceberg"."s"."t" AS t USING "iceberg"."s"."st" AS s '
        'ON (t."order" = s."order" AND t."Rate" = s."Rate") '
        'WHEN MATCHED THEN UPDATE SET "pct%" = s."pct%" '
        'WHEN NOT MATCHED THEN INSERT ("order", "Rate", "pct%") '
        'VALUES (s."order", s."Rate", s."pct%")'
    )


def test_merge_statement_with_every_column_in_the_key_has_no_matched_branch():
    assert adapter_module._merge_statement(
        '"iceberg"."s"."t"', '"iceberg"."s"."st"', ["a", "b"], ["a", "b"]
    ) == (
        'MERGE INTO "iceberg"."s"."t" AS t USING "iceberg"."s"."st" AS s '
        'ON (t."a" = s."a" AND t."b" = s."b") '
        'WHEN NOT MATCHED THEN INSERT ("a", "b") VALUES (s."a", s."b")'
    )


def test_upsert_stages_then_merges_once_then_drops_the_stage():
    conn = _ScriptedConnection()
    _adapter(conn).upsert("s", "t", pa.table({"id": [1, 2], "v": ["a", "b"]}), ["id"])
    s = conn.statements
    stage = _ref(s[1], "stage")
    assert s[2] == f'INSERT INTO {stage} ("id", "v") VALUES (?, ?), (?, ?)'
    assert s[3] == adapter_module._merge_statement('"iceberg"."s"."t"', stage, ["id", "v"], ["id"])
    assert s[4] == f"DROP TABLE {stage}"
    assert len(s) == 5


def test_upsert_of_zero_rows_creates_no_stage():
    conn = _ScriptedConnection()
    _adapter(conn).upsert("s", "t", pa.table({"id": pa.array([], pa.int64())}), ["id"])
    assert conn.statements == []


def test_upsert_with_a_repeated_key_runs_no_statement():
    conn = _ScriptedConnection()
    with pytest.raises(DuplicateKeyError):
        _adapter(conn).upsert("s", "t", pa.table({"id": [1, 1]}), ["id"])
    assert conn.statements == []


def test_has_rows_looks_the_table_up_then_reads_at_most_one_row():
    conn = _ScriptedConnection(rows_for={
        "information_schema.columns": [["id", "NO", "bigint"]], "LIMIT 1": [[1]],
    })
    assert _adapter(conn).has_rows("MixedSchema", "MixedTable") is True
    assert conn.statements[-1] == 'SELECT 1 FROM "iceberg"."mixedschema"."mixedtable" LIMIT 1'


def test_has_rows_of_a_missing_table_raises_lookup_error_and_reads_nothing():
    conn = _ScriptedConnection()
    with pytest.raises(LookupError):
        _adapter(conn).has_rows("s", "t")
    assert not any("LIMIT 1" in statement for statement in conn.statements)

