"""Point a node's compiled SQL at the release's candidate schema.

dbt compiles a node against the production schemas, so its SQL reads
``"analytics"."stg_orders"``. The release check first builds each upstream of the
node, empty, in the release's candidate schema, then builds the node itself.
Before the node's SQL runs, every table on the list continuo sends (the node's
upstreams that the release check built in the candidate schema) is moved there,
so the node is checked against those candidate tables and never reads
production. Only the schema of a reference changes: the table keeps the spelling
the SQL gives it, and a catalog it names stays.

The list can only change which version of a table a read sees: the SQL itself is
the node's own. The SQL must be one read query (``ensure_single_read``), so
nothing it holds writes when it runs.

These tables are never moved, whatever the list holds:

- a name with no schema (a CTE reference is one);
- a table of the engine's own (its system relations): a schema the engine keeps
  for itself, such as ``information_schema``, or a table in the engine's own
  catalog, such as Trino's ``system``. Trino's ``system.runtime.nodes`` and a
  team's ``warehouse.runtime.nodes`` share a schema and a table name, and the
  list, which names a schema and a table, cannot tell them apart.

The query is parsed and printed again with the engine's sqlglot dialect, so the
text that runs is sqlglot's rendering of the node's SQL in that dialect.
"""
from collections.abc import Iterable
from dataclasses import dataclass

import sqlglot
from continuo_engine_contract.sql import ensure_single_read  # type: ignore[import-untyped]
from sqlglot import exp


class CandidateSqlRefused(ValueError):
    """The SQL cannot be run in the candidate schema: it is not one read query,
    or the engine has no rewrite rules here."""


@dataclass(frozen=True)
class _EngineRules:
    """How one engine's SQL is read and printed, and which of its relations are
    the engine's own. Every name is lower case."""

    dialect: str
    system_schemas: frozenset[str] = frozenset()
    system_schema_prefixes: tuple[str, ...] = ()
    system_catalogs: frozenset[str] = frozenset()

    def is_system_relation(self, catalog: str, schema: str) -> bool:
        return (
            schema in self.system_schemas
            or schema.startswith(self.system_schema_prefixes)
            or catalog in self.system_catalogs
        )


# The engine name an adapter is installed under -> its rules. postgres reserves
# every schema that starts with pg_ (pg_catalog, pg_toast, pg_temp_N), and
# information_schema is the standard catalog schema. trino has an
# information_schema in every catalog, and its system catalog holds the
# runtime, metadata and jdbc schemas. duckdb keeps information_schema and
# pg_catalog, and its system and temp catalogs.
_ENGINES = {
    "postgres": _EngineRules(
        dialect="postgres",
        system_schemas=frozenset({"information_schema"}),
        system_schema_prefixes=("pg_",),
    ),
    "trino": _EngineRules(
        dialect="trino",
        system_schemas=frozenset({"information_schema"}),
        system_catalogs=frozenset({"system"}),
    ),
    "duckdb": _EngineRules(
        dialect="duckdb",
        system_schemas=frozenset({"information_schema", "pg_catalog"}),
        system_catalogs=frozenset({"system", "temp"}),
    ),
}


def move_to_candidate_schema(
    sql: str,
    tables: Iterable[tuple[str, str]],
    candidate_schema: str,
    *,
    engine: str,
) -> str:
    """Return *sql* with each table of *tables* read from *candidate_schema*.

    *tables* are ``(schema, table)`` pairs, matched to the SQL's references
    whatever the case of either name. *engine* is the name the installed adapter
    is registered under. Raises :class:`CandidateSqlRefused` when the engine has
    no rules here or *sql* is not exactly one read query.
    """
    rules = _ENGINES.get(engine)
    if rules is None:
        raise CandidateSqlRefused(
            f"engine {engine!r} has no candidate-schema rewrite rules: "
            f"expected one of {', '.join(sorted(_ENGINES))}"
        )
    try:
        ensure_single_read(sql, dialect=rules.dialect)
    except ValueError as exc:
        raise CandidateSqlRefused(str(exc)) from exc

    moved = {(schema.lower(), table.lower()) for schema, table in tables}
    parsed = sqlglot.parse_one(sql, dialect=rules.dialect)
    for table in parsed.find_all(exp.Table):
        schema = table.db.lower()
        if not schema:
            continue
        if rules.is_system_relation(table.catalog.lower(), schema):
            continue
        if (schema, table.name.lower()) in moved:
            table.set("db", exp.to_identifier(candidate_schema, quoted=True))
    return parsed.sql(dialect=rules.dialect)
