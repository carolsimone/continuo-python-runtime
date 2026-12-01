"""How DuckDB resolves a view's names, as ``dependents`` follows it, against a real DuckLake.

DuckDB looks a bare name up in the view's own schema, then in the lake's
``main`` schema, and reads a two-part ``lake.name`` as ``lake.main.name``. The
shared conformance suite covers what every engine must do; this module covers
that DuckDB-specific resolution. The ``adapter`` and ``schema`` fixtures come
from this directory's conftest.py.
Run the stack first:
    docker compose -f tests/smoke/duckdb-stack/docker-compose.yml up -d --wait
"""
import uuid

import pytest

pytestmark = pytest.mark.integration


def test_dependents_lists_views_that_reach_a_main_table_through_duckdbs_fallback(adapter, schema):
    seed = f"seed_{uuid.uuid4().hex[:10]}"
    adapter.ensure_schema(schema)
    adapter.ensure_table("main", seed, [{"name": "id", "type": "INTEGER", "nullable": True}], config={})
    try:
        adapter.fetch(f'CREATE VIEW "{schema}"."bare" AS SELECT id FROM "{seed}"')
        adapter.fetch(f'CREATE VIEW "{schema}"."via_catalog" AS SELECT id FROM lake."{seed}"')
        adapter.fetch(f'CREATE VIEW "{schema}"."on_bare" AS SELECT id FROM "{schema}"."bare"')
        # DuckDB itself binds both names to lake.main.<seed>.
        assert adapter.fetch(f'SELECT count(*) AS n FROM "{schema}"."bare"').to_pylist() == [{"n": 0}]
        listed = sorted((d.name, d.depth) for d in adapter.dependents("main", seed).objects)
        assert listed == [("bare", 1), ("on_bare", 2), ("via_catalog", 1)]
    finally:
        adapter.fetch(f'DROP TABLE IF EXISTS lake.main."{seed}"')
