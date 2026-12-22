"""Unit tests for ``TrinoAdapter.dependents`` and its drop of one dependent.

``dependents`` runs one query over ``information_schema.views`` and hands every
row to the contract's view walk (``continuo_engine_contract.views``), whose own
tests cover how a view's SQL is resolved. The cases below use a scripted
cursor, so no Trino is needed. The live behaviour is checked by the conformance
classes in ``test_integration_trino_conformance.py``.
"""
import logging

import pytest

from continuo_engine_contract.port import Dependent, DependentsRemoval
from continuo_trino_adapter.adapter import TrinoAdapter


class _Cursor:
    # As on a trino cursor whose query returned rows, or gave no count.
    description = None
    update_type = None
    rowcount = -1

    def __init__(self, rows, log):
        self._rows = rows
        self._log = log

    def execute(self, statement, params=None):
        self._log.append(statement)

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _Connection:
    def __init__(self, rows):
        self.statements: list[str] = []
        self._rows = rows

    def cursor(self):
        return _Cursor(self._rows, self.statements)


def test_dependents_runs_one_query_and_lists_the_views_that_read_the_table_through_views(caplog):
    conn = _Connection(
        [
            ("reports", "by_seed", 'SELECT id FROM "iceberg"."analytics"."seed"'),
            ("reports", "by_orders", "SELECT id FROM analytics.orders"),
            ("analytics", "local", "SELECT id FROM seed"),
            ("reports", "no_definition", None),
            ("reports", "broken", "SELECT id FROM analytics.seed WHERE (("),
            ("reports", "on_local", "SELECT id FROM analytics.local"),
        ]
    )
    adapter = TrinoAdapter(conn, "iceberg")

    with caplog.at_level(logging.WARNING):
        result = adapter.dependents("analytics", "seed")

    assert conn.statements == [
        'SELECT table_schema, table_name, view_definition FROM "iceberg".information_schema.views'
    ]
    assert result.completeness == "best_effort"
    assert [(d.schema, d.name, d.kind, d.owner, d.depth) for d in result.objects] == [
        ("reports", "by_seed", "view", "", 1),
        ("analytics", "local", "view", "", 1),
        ("reports", "broken", "view", "", 1),
        ("reports", "on_local", "view", "", 2),
    ]
    warned = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "reports.broken" in warned
    assert "reports.no_definition" in warned


def test_dependents_quotes_the_catalog_name():
    conn = _Connection([])
    TrinoAdapter(conn, 'we"ird').dependents("analytics", "seed")
    assert conn.statements == [
        'SELECT table_schema, table_name, view_definition FROM "we""ird".information_schema.views'
    ]


def test_dependents_of_a_schema_with_no_views_is_empty():
    result = TrinoAdapter(_Connection([]), "iceberg").dependents("nowhere", "seed")
    assert result.objects == ()
    assert result.completeness == "best_effort"


def test_dropping_a_dependent_view_runs_one_quoted_drop_view():
    conn = _Connection([])
    TrinoAdapter(conn, "iceberg")._drop_dependent(Dependent('re"ports', "By_Seed", "view", "", 2))
    assert conn.statements == ['DROP VIEW "iceberg"."re""ports"."By_Seed"']


def test_dropping_a_dependent_of_another_kind_raises_and_runs_nothing():
    conn = _Connection([])
    with pytest.raises(ValueError, match="materialized_view"):
        TrinoAdapter(conn, "iceberg")._drop_dependent(
            Dependent("reports", "mv", "materialized_view", "", 1)
        )
    assert conn.statements == []


def test_trino_declares_dependents_removal():
    assert issubclass(TrinoAdapter, DependentsRemoval)
