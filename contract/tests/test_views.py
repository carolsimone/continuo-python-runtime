"""The view walk late-binding adapters list a table's dependents with.

``dependent_views`` takes every view of a catalog with its SQL and returns the
views that read a table directly or through other views, each once at its
smallest depth. The cases use SQL strings alone; the conformance suite checks
the same behaviour against each real engine.

``ensure_view_queries`` and ``views_to_create_again`` serve ``load``: they check
the views a caller gives and pick, in order, the ones to create again.
"""
import logging

import pytest

from continuo_engine_contract.port import Dependent
from continuo_engine_contract.views import (
    ViewDefinition,
    dependent_views,
    ensure_view_queries,
    views_to_create_again,
)


def listed(
    views, *, schema="analytics", table="seed", catalog="iceberg", dialect="trino",
    fallback_schema=None,
):
    """``(schema, name, depth)`` of each view ``dependent_views`` lists, in its order."""
    return [
        (found.schema, found.name, found.depth)
        for found in dependent_views(
            views, catalog=catalog, schema=schema, table=table, dialect=dialect,
            fallback_schema=fallback_schema,
        )
    ]


def test_a_view_on_a_view_is_listed_at_depth_two_and_an_unrelated_view_is_not():
    views = [
        ViewDefinition("reports", "by_view", "SELECT id FROM analytics.on_seed"),
        ViewDefinition("analytics", "on_seed", "SELECT id FROM analytics.seed"),
        ViewDefinition("reports", "unrelated", "SELECT id FROM analytics.orders"),
    ]
    assert listed(views) == [("analytics", "on_seed", 1), ("reports", "by_view", 2)]


def test_a_diamond_lists_each_view_once():
    views = [
        ViewDefinition("analytics", "both", "SELECT l.id FROM left_side l JOIN right_side r ON l.id = r.id"),
        ViewDefinition("analytics", "left_side", "SELECT id FROM seed"),
        ViewDefinition("analytics", "right_side", "SELECT id FROM seed"),
    ]
    assert listed(views) == [
        ("analytics", "left_side", 1), ("analytics", "right_side", 1), ("analytics", "both", 2),
    ]


def test_a_cycle_lists_each_view_once_at_its_smallest_depth():
    views = [
        ViewDefinition("analytics", "first", "SELECT id FROM seed UNION ALL SELECT id FROM second"),
        ViewDefinition("analytics", "second", "SELECT id FROM first"),
        ViewDefinition("analytics", "loop_a", "SELECT id FROM loop_b"),
        ViewDefinition("analytics", "loop_b", "SELECT id FROM loop_a"),
    ]
    assert listed(views) == [("analytics", "first", 1), ("analytics", "second", 2)]


def test_a_view_is_reached_through_a_view_of_another_schema():
    views = [
        ViewDefinition("reports", "outside", "SELECT id FROM staging.mid"),
        ViewDefinition("staging", "mid", "SELECT id FROM mid_seed"),  # staging.mid_seed, not the table
        ViewDefinition("staging", "on_seed", 'SELECT id FROM "iceberg"."analytics"."seed"'),
        ViewDefinition("reports", "deep", "SELECT id FROM staging.on_seed"),
    ]
    assert listed(views) == [("staging", "on_seed", 1), ("reports", "deep", 2)]


def test_a_create_view_statement_is_read_as_its_query():
    """DuckDB reports a view's SQL as the statement that created it."""
    views = [
        ViewDefinition("analytics", "v1", "CREATE VIEW v1 AS SELECT id FROM seed;"),
        ViewDefinition(
            "reports", "V2", "CREATE VIEW V2 AS WITH x AS (SELECT id FROM analytics.v1)SELECT * FROM x;"
        ),
        # The view's own name in the statement is not something it reads.
        ViewDefinition("analytics", "seed_copy", "CREATE VIEW seed AS SELECT 1 AS id;"),
    ]
    assert listed(views, catalog="lake", dialect="duckdb") == [
        ("analytics", "v1", 1), ("reports", "V2", 2),
    ]


def reads(definition, *, view_schema="analytics", catalog="iceberg", schema="analytics", table="seed"):
    """Whether one view ``view_schema.v`` with *definition* is listed as reading the table."""
    view = ViewDefinition(view_schema, "v", definition)
    return bool(listed([view], schema=schema, table=table, catalog=catalog))


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        ('SELECT id FROM "iceberg"."analytics"."seed"', True),
        ("SELECT id FROM analytics.seed", True),
        ("SELECT id FROM seed", True),  # unqualified: the view's own schema
        ("SELECT id FROM other.seed", False),
        ("SELECT id FROM analytics.seed_ext", False),
        ("SELECT id FROM lake.analytics.seed", False),  # another catalog
        ("WITH seed AS (SELECT 1 AS id) SELECT id FROM seed", False),  # a CTE, not the table
        ("SELECT a.id FROM analytics.orders a JOIN analytics.SEED s ON a.id = s.id", True),
        ("SELECT id FROM (SELECT id FROM analytics.seed) x", True),
        ("SELECT id FROM analytics.seed WHERE ((", True),  # unparsable, name present
        ("SELECT id FROM analytics.orders WHERE ((", False),  # unparsable, name absent
        ('SELECT id FROM "Analytics"."SEED"', True),  # quoted, mixed case
        ('SELECT id FROM "ICEBERG"."Analytics"."Seed"', True),
        ("SELECT a.id FROM analytics.seed a JOIN analytics.seed b ON a.id = b.id", True),
        ("SELECT id FROM analytics.orders WHERE id IN (SELECT id FROM analytics.seed)", True),
        ("SELECT id FROM analytics.orders UNION ALL SELECT id FROM analytics.seed", True),
        ("SELECT id FROM analytics.orders UNION ALL SELECT id FROM analytics.other", False),
        # A view that is itself named like the seed, in another schema: reading it
        # is not reading the seed.
        ("SELECT * FROM other.seed", False),
        ("SELECT * FROM lake.other.seed", False),
        ("SELECT id FROM analytics.seed_ext WHERE ((", False),  # unparsable, only a longer name
        ("SELECT id FROM analytics.my_seed WHERE ((", False),
        ('SELECT id FROM "seed" WHERE ((', True),  # unparsable, quoted name
        ("", False),
        ("   ", False),
        ("CREATE TABLE analytics.seed (id BIGINT)", False),  # parses, but is not a read
        ("SELECT 1", False),
    ],
)
def test_a_reference_is_the_table_only_when_it_resolves_to_it(definition, expected):
    assert reads(definition) is expected


@pytest.mark.parametrize(
    ("definition", "table", "expected"),
    [
        # The body of a CTE named like the table reads the real table.
        ("WITH seed AS (SELECT * FROM seed) SELECT * FROM seed", "seed", True),
        ("WITH seed AS (SELECT 1 AS id) SELECT id FROM seed", "seed", False),
        # A recursive CTE sees itself.
        (
            "WITH RECURSIVE seed(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seed WHERE n < 3) "
            "SELECT n FROM seed",
            "seed",
            False,
        ),
        # Without RECURSIVE a CTE does not see itself.
        (
            "WITH seed(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seed WHERE n < 3) "
            "SELECT n FROM seed",
            "seed",
            True,
        ),
        # A CTE sees the CTEs defined before it.
        ("WITH a AS (SELECT * FROM seed), b AS (SELECT * FROM a) SELECT * FROM b", "seed", True),
        ("WITH seed AS (SELECT 1 AS id), b AS (SELECT * FROM seed) SELECT * FROM b", "seed", False),
        # A CTE defined later than a reference does not hide it.
        ("WITH a AS (SELECT * FROM b), b AS (SELECT 1 AS id) SELECT * FROM a", "b", True),
        # The main query sees every CTE of its WITH, and a subquery of it too.
        ("WITH seed AS (SELECT 1 AS id) SELECT id FROM (SELECT id FROM seed) x", "seed", False),
        # A WITH inside a subquery hides the name only inside that subquery.
        ("SELECT id FROM (WITH seed AS (SELECT 1 AS id) SELECT id FROM seed) x", "seed", False),
        (
            "SELECT x.id FROM (WITH seed AS (SELECT 1 AS id) SELECT id FROM seed) x "
            "JOIN seed ON true",
            "seed",
            True,
        ),
        (
            "SELECT x.id FROM (WITH seed AS (SELECT 1 AS id) SELECT id FROM seed) x "
            "JOIN other ON true WHERE x.id IN (SELECT id FROM seed)",
            "seed",
            True,
        ),
        # A WITH on one side of a UNION hides the name only on that side.
        (
            "SELECT id FROM analytics.orders UNION ALL "
            "(WITH seed AS (SELECT 1 AS id) SELECT id FROM seed)",
            "seed",
            False,
        ),
        # A qualified reference is never a CTE.
        ("WITH seed AS (SELECT 1 AS id) SELECT id FROM analytics.seed", "seed", True),
        ("WITH seed AS (SELECT 1 AS id) SELECT id FROM seed JOIN analytics.seed s ON true", "seed", True),
    ],
)
def test_cte_scope_decides_whether_a_name_is_the_table(definition, table, expected):
    assert reads(definition, table=table) is expected


def test_an_unqualified_reference_resolves_in_the_views_own_schema():
    assert reads("SELECT id FROM seed", view_schema="other") is False
    assert reads("SELECT id FROM seed", view_schema="other", schema="other") is True


def test_a_two_part_reference_resolves_in_the_given_catalog():
    assert reads("SELECT id FROM analytics.seed", view_schema="views", catalog="lake") is True
    assert reads("SELECT id FROM analytics.seed", view_schema="views", schema="other") is False


def test_an_unparsable_view_is_matched_by_name_through_other_views():
    views = [
        ViewDefinition("analytics", "on_seed", "SELECT id FROM seed"),
        ViewDefinition("reports", "broken", "SELECT id FROM analytics.on_seed WHERE (("),
    ]
    assert listed(views) == [("analytics", "on_seed", 1), ("reports", "broken", 2)]


def test_an_unparsable_view_logs_one_warning_naming_it(caplog):
    views = [
        ViewDefinition("reports", "broken_view", "SELECT id FROM analytics.seed WHERE (("),
        ViewDefinition("reports", "fine", "SELECT id FROM analytics.seed"),
    ]
    with caplog.at_level(logging.WARNING, logger="continuo_engine_contract.views"):
        listed(views)
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(messages) == 1
    assert "reports.broken_view" in messages[0]


# DuckDB looks an unqualified name up in the view's own schema, then in the
# catalog's ``main`` schema, and reads a two-part ``x.name`` as schema ``x``,
# then as catalog ``x``'s ``main`` schema (checked on DuckDB 1.5.6 and 2.0.1).
FALLBACK_VIEWS = [
    ViewDefinition("s2", "unqualified", "CREATE VIEW s2.unqualified AS SELECT src FROM u;"),
    ViewDefinition("main", "catalog_dot_name", "CREATE VIEW catalog_dot_name AS SELECT src FROM lake.u;"),
    ViewDefinition("s2", "other_schema", "CREATE VIEW s2.other_schema AS SELECT src FROM lake.s3.u;"),
]


def test_a_fallback_schema_also_reads_unqualified_and_catalog_dot_name_references_there():
    assert listed(
        FALLBACK_VIEWS, catalog="lake", schema="main", table="u", dialect="duckdb",
        fallback_schema="main",
    ) == [("s2", "unqualified", 1), ("main", "catalog_dot_name", 1)]


def test_without_a_fallback_schema_those_references_stay_where_they_point():
    assert listed(FALLBACK_VIEWS, catalog="lake", schema="main", table="u", dialect="duckdb") == []


def test_a_fallback_schema_keeps_the_views_own_schema_for_an_unqualified_reference():
    views = [ViewDefinition("s3", "own", "CREATE VIEW s3.own AS SELECT src FROM u;")]
    assert listed(
        views, catalog="lake", schema="s3", table="u", dialect="duckdb", fallback_schema="main"
    ) == [("s3", "own", 1)]


def below(*names, kind="view"):
    """Live dependents ``schema.name`` of a table, all at depth 1: the order must come from the SQL."""
    return [Dependent(*name.split("."), kind, "", 1) for name in names]


def again(views, live, **options):
    options = {"catalog": "db", "dialect": "postgres", **options}
    return [(view.schema, view.name) for view in views_to_create_again(views, live, **options)]


def test_each_view_to_create_again_follows_the_views_its_sql_reads():
    """``c`` reads the table and ``b``, so its shortest path to the table says nothing about its place."""
    views = [
        ViewDefinition("s", "c", "SELECT * FROM s.t JOIN s.b USING (id)"),
        ViewDefinition("s", "b", "SELECT * FROM s.a"),
        ViewDefinition("s", "a", "SELECT * FROM s.t"),
    ]
    assert again(views, below("s.a", "s.b", "s.c")) == [("s", "a"), ("s", "b"), ("s", "c")]


def test_only_a_given_view_that_is_a_view_below_the_table_now_is_created_again():
    views = [ViewDefinition("s", name, "SELECT 1 AS id") for name in ("here", "absent", "stored")]
    live = below("s.here", "s.by_hand") + below("s.stored", kind="materialized_view")
    assert again(views, live) == [("s", "here")]


def test_a_view_name_matches_exactly_unless_the_engine_folds_case():
    views = [ViewDefinition("S", "Orders", "SELECT 1 AS id")]
    assert again(views, below("s.orders")) == []
    assert again(views, below("s.orders"), fold_case=True) == [("s", "orders")]


def test_a_view_given_twice_is_refused():
    views = [ViewDefinition("s", "a", "SELECT 1 AS id"), ViewDefinition("s", "A", "SELECT 2 AS id")]
    with pytest.raises(ValueError, match="s.a is given twice"):
        again(views, below("s.a"), fold_case=True)


def test_views_whose_sql_seems_to_read_in_a_circle_keep_the_order_given():
    views = [
        ViewDefinition("s", "on_both", "SELECT * FROM s.a"),
        ViewDefinition("s", "a", "SELECT * FROM s.b"),
        ViewDefinition("s", "b", "SELECT * FROM s.a"),
    ]
    assert again(views, below("s.a", "s.b", "s.on_both")) == [("s", "on_both"), ("s", "a"), ("s", "b")]


@pytest.mark.parametrize("sql", [
    "SELECT 1; DROP TABLE s.t",
    "CREATE VIEW s.v AS SELECT 1",
    "WITH gone AS (DELETE FROM s.t RETURNING *) SELECT * FROM gone",
    "",
])
def test_a_given_view_must_be_one_read_and_the_error_names_it(sql):
    with pytest.raises(ValueError, match=r"view s\.v"):
        ensure_view_queries([ViewDefinition("s", "v", sql)], dialect="postgres")


def test_views_that_are_each_one_read_pass():
    views = [
        ViewDefinition("s", "a", "SELECT * FROM s.t;"),
        ViewDefinition("s", "b", "WITH x AS (SELECT 1 AS id) SELECT * FROM x -- done"),
    ]
    assert ensure_view_queries(views, dialect="postgres") is None
