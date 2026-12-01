"""The views that read a table, on an engine whose views bind late.

A ``late_binding`` engine (trino, duckdb) keeps a view as SQL text and records
no dependency between the view and what it reads, so the only way to find a
table's dependents is to read every view's SQL. :func:`dependent_views` parses
each view once, collects the relations it names, and walks out from the table
breadth-first: depth 1 is every view that names the table, depth 2 every view
that names a depth-1 view, and so on. A view is listed once, at the depth it is
first reached, so a cycle ends the walk and a diamond lists the shared view once.

This lives in the contract because the walk is engine-independent; an adapter
supplies its catalog's views, its sqlglot dialect and, for an engine that looks
a name up in a second schema (duckdb: ``main``), that schema. It reads SQL text,
so a listing built on it is ``best_effort``: it misses a view that builds its
SQL dynamically and a view in another catalog.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

import sqlglot
import sqlglot.errors
from sqlglot import exp

from continuo_engine_contract.port import Dependent

logger = logging.getLogger(__name__)

# A relation as (catalog, schema, name), in lower case.
_Relation = tuple[str, str, str]


@dataclass(frozen=True)
class ViewDefinition:
    """The view *schema*.*name* and its *sql*.

    *sql* is the view's query, or a ``CREATE VIEW ... AS <query>`` statement
    that holds it (DuckDB reports the statement).
    """

    schema: str
    name: str
    sql: str


@dataclass(frozen=True)
class _ViewReads:
    """One view and the relations its SQL names; ``None`` when the SQL does not parse."""

    view: ViewDefinition
    relations: frozenset[_Relation] | None

    def reads(self, relation: _Relation) -> bool:
        """Whether this view reads *relation*.

        A view whose SQL did not parse is searched for the relation's name as a
        whole identifier, case-insensitively, ignoring its schema and catalog,
        so an unreadable view is never missed.
        """
        if self.relations is not None:
            return relation in self.relations
        pattern = rf"(?<![\w$]){re.escape(relation[2])}(?![\w$])"
        return re.search(pattern, self.view.sql, re.IGNORECASE) is not None


def dependent_views(
    views: Iterable[ViewDefinition],
    *,
    catalog: str,
    schema: str,
    table: str,
    dialect: str,
    fallback_schema: str | None = None,
) -> tuple[Dependent, ...]:
    """Every view of *views* that reads ``catalog.schema.table``, directly or through other views.

    *views* are the views of *catalog*; *dialect* is the sqlglot dialect their
    SQL is parsed as. Each view is listed once as a ``Dependent`` of kind
    ``view`` with no owner, at its smallest depth; the result holds depth 1
    first, then depth 2, and so on, each depth in the order of *views*.

    Names compare in lower case. In a view's SQL an unqualified reference is in
    the view's own schema, a reference without a catalog is in *catalog*, and
    an unqualified name that resolves to a CTE visible at the reference is that
    CTE, not a relation: a CTE's body sees the CTEs defined before it in its
    ``WITH`` (and itself under ``WITH RECURSIVE``), and the query under a
    ``WITH`` sees all of them. A view whose SQL parses to something other than
    a query reads nothing.

    *fallback_schema* is the schema the engine looks a name up in when it is
    not where the reference points (duckdb: ``main``). With it, an unqualified
    reference is read both in the view's own schema and in *fallback_schema*,
    and a two-part reference ``x.name`` both as schema ``x`` and as catalog
    ``x``'s *fallback_schema*. The walk does not know which of those relations
    exist, so it reads every candidate: a view can be listed for a table it
    does not read, never missed for one it does. A view whose SQL does not parse is matched by name
    only (see :meth:`_ViewReads.reads`), and a WARNING names it.
    """
    pending = [_view_reads(view, catalog, dialect, fallback_schema) for view in views]
    frontier: list[_Relation] = [(catalog.lower(), schema.lower(), table.lower())]
    found: list[Dependent] = []
    depth = 0
    while frontier and pending:
        depth += 1
        reached: list[_ViewReads] = []
        unreached: list[_ViewReads] = []
        for candidate in pending:
            reads = any(candidate.reads(relation) for relation in frontier)
            (reached if reads else unreached).append(candidate)
        found.extend(
            Dependent(hit.view.schema, hit.view.name, "view", "", depth) for hit in reached
        )
        frontier = [
            (catalog.lower(), hit.view.schema.lower(), hit.view.name.lower()) for hit in reached
        ]
        pending = unreached
    return tuple(found)


def _view_reads(
    view: ViewDefinition, catalog: str, dialect: str, fallback_schema: str | None
) -> _ViewReads:
    """The relations *view*'s SQL names, resolved as :func:`dependent_views` describes."""
    try:
        statement = sqlglot.parse_one(view.sql, read=dialect)
    except sqlglot.errors.SqlglotError as exc:
        logger.warning(
            "cannot parse the definition of view %s.%s, matching names as text: %s",
            view.schema, view.name, exc,
        )
        return _ViewReads(view, None)
    if isinstance(statement, exp.Create) and str(statement.kind).upper() == "VIEW":
        statement = statement.expression
    if not isinstance(statement, exp.Query):
        return _ViewReads(view, frozenset())
    relations: set[_Relation] = set()
    for reference in statement.find_all(exp.Table):
        if not isinstance(reference.this, exp.Identifier):
            continue
        name = reference.name.lower()
        if not reference.db and _names_a_visible_cte(reference, name):
            continue
        relations.add((
            (reference.catalog or catalog).lower(),
            (reference.db or view.schema).lower(),
            name,
        ))
        if fallback_schema and not reference.catalog:
            # x.name may be catalog x's fallback schema; a bare name the catalog's.
            relations.add(((reference.db or catalog).lower(), fallback_schema.lower(), name))
    return _ViewReads(view, frozenset(relations))


def _names_a_visible_cte(reference: exp.Table, name: str) -> bool:
    """Whether the unqualified table reference *reference* resolves to a CTE called *name*.

    Walks from the reference up through the statement. A CTE's body sees the
    CTEs defined before it in its own ``WITH`` (and itself, for ``WITH
    RECURSIVE``), never a later one. A query carrying a ``WITH`` (a subquery
    included) shows all of that ``WITH``'s CTEs to everything under it except
    the ``WITH`` clause itself, whose CTEs follow the first rule.
    """
    child: exp.Expr = reference
    node = reference.parent
    while node is not None:
        if isinstance(node, exp.With):
            ctes = list(node.expressions)
            position = next(i for i, cte in enumerate(ctes) if cte is child)
            visible = ctes[: position + 1] if node.args.get("recursive") else ctes[:position]
        else:
            clause = node.args.get("with_")
            visible = list(clause.expressions) if clause is not None and clause is not child else []
        if any(cte.alias.lower() == name for cte in visible):
            return True
        child, node = node, node.parent
    return False
