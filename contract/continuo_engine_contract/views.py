"""The views that read a table: listing them, and choosing the ones a load creates again.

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

A load builds a new table, and its caller gives the SQL of the owned views
(:meth:`continuo_engine_contract.port.WarehouseAdapter.load`).
:func:`ensure_view_queries` checks that SQL before anything reaches the engine,
and :func:`views_to_create_again` picks the owned views that are below the table
now and puts each after the views it reads.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import sqlglot
import sqlglot.errors
from sqlglot import exp

from continuo_engine_contract.port import Dependent
from continuo_engine_contract.sql import ensure_single_read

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

    @property
    def query(self) -> str:
        """*sql* as it goes after ``AS``: without surrounding whitespace or a trailing terminator."""
        return self.sql.strip().rstrip(";").strip()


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


def ensure_view_queries(views: Iterable[ViewDefinition], *, dialect: str) -> None:
    """Raise ``ValueError``, naming the view, unless the SQL of each of *views* is one read query.

    An adapter calls this before the first statement of a load, because the SQL
    goes into a ``CREATE VIEW`` as it is: see
    :func:`continuo_engine_contract.sql.ensure_single_read`.
    """
    for view in views:
        try:
            ensure_single_read(view.sql, dialect=dialect)
        except ValueError as exc:
            raise ValueError(f"view {view.schema}.{view.name}: {exc}") from exc


def views_to_create_again(
    views: Sequence[ViewDefinition],
    below: Iterable[Dependent],
    *,
    catalog: str,
    dialect: str,
    fold_case: bool = False,
    fallback_schema: str | None = None,
) -> tuple[ViewDefinition, ...]:
    """The owned *views* that are among *below*, the table's live dependents, in the order to create them.

    An owned view matches a live dependent of kind ``view`` with the same schema
    and name, compared in lower case with *fold_case*; the result carries the
    warehouse's own spelling of the name and the given SQL. An owned view that
    matches none is left out: it does not exist, does not read the table, or is
    no plain view.

    Each view follows every other one its SQL reads, read as
    :func:`dependent_views` describes. Views whose order the SQL does not tell,
    because each seems to read another, come last in the order given.

    Raises:
        ValueError: If two owned views match the same live one.
    """
    def key(schema: str, name: str) -> tuple[str, str]:
        return (schema.lower(), name.lower()) if fold_case else (schema, name)

    live = {key(found.schema, found.name): found for found in below if found.kind == "view"}
    matched: dict[tuple[str, str], ViewDefinition] = {}
    for view in views:
        found = live.get(key(view.schema, view.name))
        if found is None:
            continue
        if key(found.schema, found.name) in matched:
            raise ValueError(f"view {found.schema}.{found.name} is given twice")
        matched[key(found.schema, found.name)] = ViewDefinition(found.schema, found.name, view.sql)

    def relation(view: ViewDefinition) -> _Relation:
        return (catalog.lower(), view.schema.lower(), view.name.lower())

    pending = [_view_reads(view, catalog, dialect, fallback_schema) for view in matched.values()]
    ordered: list[_ViewReads] = []
    while pending:
        ready = [
            candidate for candidate in pending
            if not any(candidate.reads(relation(other.view)) for other in pending if other is not candidate)
        ]
        if not ready:
            ready = pending
        ordered.extend(ready)
        pending = [candidate for candidate in pending if candidate not in ready]
    return tuple(reads.view for reads in ordered)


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
