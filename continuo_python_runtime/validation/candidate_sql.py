"""Point a node's compiled SQL at the release's candidate schema.

dbt compiles a node against the production schemas, so its SQL reads
``"analytics"."stg_orders"``. The release check first builds each upstream of the
node, empty, in the release's candidate schema, then builds the node itself.
Before the node's SQL runs, every table on the list continuo sends (the node's
upstreams that the release check built in the candidate schema) is moved there,
so the node is checked against those candidate tables and never reads
production.

The check runs the team's own text: the name of the schema is replaced where the
SQL writes it, before a table or before a column written with its table
(``analytics.orders.id``), and every other character stays. So a column has the
name and the type it has in production, and SQL that production refuses fails
here too. sqlglot only says where the names are. A listed table whose schema's
name is not found in the text is refused: it is never read from production
without a word, and the SQL is never printed again.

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

Two forms of Trino still read production's table, because sqlglot reads no
listed table in them: a table given to a table function,
``table(analytics.orders)``, and a table's metadata, ``analytics."orders$snapshots"``.
"""
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

import sqlglot
from continuo_engine_contract.sql import ensure_single_read  # type: ignore[import-untyped]
from sqlglot import exp
from sqlglot.tokens import TokenType


class CandidateSqlRefused(ValueError):
    """The SQL cannot be run in the candidate schema: it is not one read query,
    the engine has no rewrite rules here, or the place of a listed table's schema
    is not known."""


@dataclass(frozen=True)
class _EngineRules:
    """How one engine's SQL is read, and which of its relations are the engine's
    own. Every name is lower case."""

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
    no rules here, *sql* is not exactly one read query, or it writes a listed
    table in a way that hides the place of its schema's name.
    """
    rules = _rules_of(engine)
    try:
        ensure_single_read(sql, dialect=rules.dialect)
    except ValueError as exc:
        raise CandidateSqlRefused(str(exc)) from exc

    listed = {(schema.lower(), table.lower()) for schema, table in tables}
    written = exp.to_identifier(candidate_schema, quoted=True).sql(dialect=rules.dialect)
    names = _schema_names(sqlglot.parse_one(sql, dialect=rules.dialect), listed, rules)
    # From the last place to the first, so a replacement moves no place still to come.
    for start, end in sorted({_place_of(name, table, sql) for name, table in names}, reverse=True):
        sql = sql[:start] + written + sql[end + 1:]
    return sql


def split_last_semicolon(sql: str, *, engine: str) -> tuple[str, str]:
    """*sql*, one read query, without its last ``;``, and that ``;`` (``""`` when it has none)."""
    last = sqlglot.tokenize(sql, dialect=_rules_of(engine).dialect)[-1]
    if last.token_type != TokenType.SEMICOLON:
        return sql, ""
    return sql[:last.start] + sql[last.end + 1:], ";"


def _rules_of(engine: str) -> _EngineRules:
    rules = _ENGINES.get(engine)
    if rules is None:
        raise CandidateSqlRefused(
            f"engine {engine!r} has no candidate-schema rewrite rules: "
            f"expected one of {', '.join(sorted(_ENGINES))}"
        )
    return rules


def _schema_names(
    query: exp.Expr, listed: set[tuple[str, str]], rules: _EngineRules
) -> Iterator[tuple[exp.Expr, str]]:
    """The schema's name at each place *query* writes a *listed* table, and that table's name."""
    read = set()
    for table in query.find_all(exp.Table):
        schema, name = table.db.lower(), table.name.lower()
        if (schema, name) in listed and not rules.is_system_relation(table.catalog.lower(), schema):
            read.add((schema, name))
            yield table.args["db"], f"{schema}.{name}"
    # A column is written with its table as schema.table.column, or with the
    # catalog before it. sqlglot gives schema.table.column.field the same four
    # parts as the second, so that one is tried first, as the engines do. Only a
    # table the query reads counts: the same text is otherwise a field of a column.
    for column in query.find_all(exp.Column):
        names = [part.name.lower() for part in column.parts]
        for at in (1, 0):
            if len(names) < at + 3:
                continue
            catalog, (schema, name) = names[0] if at else "", names[at:at + 2]
            if (schema, name) in read and not rules.is_system_relation(catalog, schema):
                yield column.parts[at], f"{schema}.{name}"
                break


def _place_of(name: exp.Expr, table: str, sql: str) -> tuple[int, int]:
    """Where *sql* writes *name*, the schema of *table*: its first and its last character.

    sqlglot gives some names no position, and reads a string (``'analytics'.orders``)
    as a name, which no engine does.
    """
    start, end = name.meta.get("start"), name.meta.get("end")
    if start is not None and end is not None:
        written = sql[start:end + 1]
        if written == name.name or written.endswith('"'):
            return start, end
    raise CandidateSqlRefused(
        f"cannot read {table} from the candidate schema: the name of its schema was not found in the SQL. "
        "Write it as a plain name or in double quotes"
    )
