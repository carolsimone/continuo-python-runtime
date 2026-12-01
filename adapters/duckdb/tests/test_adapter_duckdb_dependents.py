"""The dependents use cases, against the recording FakeLakeGateway (no engine).

``dependents`` hands the lake's views to the contract's view walk
(``continuo_engine_contract.views``), whose own tests cover how a view's SQL is
resolved; ``_drop_dependent`` drops one view. The live behaviour is checked by
the conformance classes in ``test_integration_duckdb_conformance.py``.
"""
import pytest

from continuo_duckdb_adapter.domain.identifiers import QualifiedTable
from continuo_engine_contract.port import Dependent, DependentsRemoval
from continuo_engine_contract.views import ViewDefinition


def test_dependents_lists_the_views_that_read_the_table_through_views(warehouse, gateway):
    gateway.catalog_name = "lake"
    gateway.lake_views = [
        ViewDefinition("analytics", "v1", "CREATE VIEW v1 AS SELECT id FROM seed;"),
        ViewDefinition("reports", "v2", "CREATE VIEW v2 AS SELECT id FROM analytics.v1;"),
        ViewDefinition("reports", "other", "CREATE VIEW other AS SELECT id FROM analytics.orders;"),
    ]
    result = warehouse.dependents("analytics", "seed")
    assert gateway.names() == ["views"]
    assert result.completeness == "best_effort"
    assert [(d.schema, d.name, d.kind, d.owner, d.depth) for d in result.objects] == [
        ("analytics", "v1", "view", "", 1),
        ("reports", "v2", "view", "", 2),
    ]


def test_dependents_resolves_a_three_part_reference_in_the_lakes_catalog(warehouse, gateway):
    gateway.catalog_name = "lake"
    gateway.lake_views = [
        ViewDefinition("r", "in_lake", "CREATE VIEW in_lake AS SELECT id FROM lake.analytics.seed;"),
        ViewDefinition("r", "elsewhere", "CREATE VIEW elsewhere AS SELECT id FROM other.analytics.seed;"),
    ]
    assert [d.name for d in warehouse.dependents("analytics", "seed").objects] == ["in_lake"]


def test_dropping_a_dependent_view_drops_that_view(warehouse, gateway):
    warehouse._drop_dependent(Dependent("reports", "v2", "view", "", 2))
    assert gateway.calls == [("drop_view", QualifiedTable.of("reports", "v2"))]


def test_dropping_a_dependent_of_another_kind_raises_and_drops_nothing(warehouse, gateway):
    with pytest.raises(ValueError, match="'table'"):
        warehouse._drop_dependent(Dependent("reports", "t", "table", "", 1))
    assert gateway.calls == []


def test_the_lake_warehouse_declares_dependents_removal(warehouse):
    assert isinstance(warehouse, DependentsRemoval)


def test_dependents_validates_its_names_before_reading_the_views(warehouse, gateway):
    with pytest.raises(ValueError, match="identifier"):
        warehouse.dependents("", "seed")
    assert gateway.calls == []


def test_dependents_follows_duckdbs_fallback_to_the_main_schema(warehouse, gateway):
    """DuckDB reads a bare ``seed`` in a view of ``reports`` as ``main.seed`` when ``reports`` has none."""
    gateway.lake_views = [
        ViewDefinition("reports", "bare", "CREATE VIEW reports.bare AS SELECT id FROM seed;"),
        ViewDefinition("reports", "via_catalog", "CREATE VIEW via_catalog AS SELECT id FROM lake.seed;"),
    ]
    assert [d.name for d in warehouse.dependents("main", "seed").objects] == ["bare", "via_catalog"]
