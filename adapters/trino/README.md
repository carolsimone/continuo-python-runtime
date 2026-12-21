# continuo-trino-adapter

Trino (Iceberg connector) engine-adapter library for Continuo python nodes.
`TrinoAdapter` implements `continuo_engine_contract.port.WarehouseAdapter`
(from the `continuo-engine-contract` package) — one class covering both the
data plane (`fetch` / `ensure_table` / `load`) and release-time validation
(`ensure_schema` / `drop_schema` / `build_empty_from_sql` /
`build_empty_from_columns` / `build_empty_from_prod` / `check_binds`) — and
registers itself under entry-point group `continuo_engine.adapters` as
`trino`.

Connection env: `TRINO_HOST`, `TRINO_CATALOG` (required); `TRINO_PORT` (default
8080), `TRINO_USER` (default `continuo`), `TRINO_HTTP_SCHEME` (default `http`),
`TRINO_PASSWORD` (optional; requires `TRINO_HTTP_SCHEME=https`).

The trino DBAPI opens no connection until the first request, so `from_env`
sends `SELECT 1` and returns a connected adapter. A request the coordinator
never answered (refused, no route to host, network unreachable) that failed
within 5 s is tried again, up to 5 times, 2 s apart, logging each retry: a Job
pod's first connection can be refused for a few seconds after the pod starts,
until the cluster's NetworkPolicy engine has admitted the pod, and the
client's own retry of it lasts under a second. Every other failure, an
authentication failure or a timeout among them, is raised at once. A slower
refusal is not retried either: urllib3 reports only the last address it tried,
so a refusal that took a timeout to arrive hides an address that stayed silent.

The `config:` vocabulary is the union of the two vocabularies this adapter
inherited from the merge: `partitioning`, `sorted_by`, `format`, and
`format_version`. `format` takes the `PARQUET` / `ORC` / `AVRO` allowlist on
every path. `location` and `extra_properties` are deliberately absent — see
the adapter module docstring.

## No multi-statement transactions

Unlike the postgres runtime adapter, Trino/Iceberg has no multi-statement
transactions, so `load()` cannot be a single atomic TRUNCATE+INSERT. Two
atomic-replace primitives were verified live (Trino 483 + Iceberg REST catalog)
before choosing one — see the full writeup in `continuo_trino_adapter/adapter.py`'s
module docstring:

- `CREATE OR REPLACE TABLE t AS SELECT * FROM stage` is a single Iceberg
  metadata commit but **silently drops NOT NULL constraints** on the replaced
  table (verified live: a NULL insert into a "NOT NULL" column succeeds
  afterwards, and this connector/version does not support re-adding NOT NULL via
  `ALTER TABLE ... ALTER COLUMN ... SET NOT NULL`). Rejected for this reason.
- `CREATE TABLE stage (LIKE target INCLUDING PROPERTIES)` at a fresh sibling
  Iceberg location + populate + a two-statement `ALTER TABLE ... RENAME TO` swap
  preserves the target's exact columns, NOT NULL constraints, partitioning,
  format, and other connector properties (verified live). **This is what
  `load()` uses.**

The swap's exact atomicity guarantee: nothing under the target name is touched
until every row has been inserted into staging, so a failure before the swap
begins (e.g. a NOT-NULL-violating row) leaves the prior target contents
untouched. The two-statement rename swap itself is *not* single-statement
atomic — there is a brief window between the two renames during which the
target name refers to neither table. `load()` makes a best-effort recovery
attempt (rename the private old relation back) if the second rename raises, and
best-effort drops only a private staging relation created by that load. If
recovery itself fails, the logged private old relation remains available for
manual recovery because it contains the original target data.

`load()` assumes a single writer per table: Continuo's scheduler runs at most
one Job per node at a time. Concurrent `load()` calls against the same table are
unsupported because their target renames would race. Each load uses UUID-named
private swap relations, so distinct targets cannot collide with each other or
with legitimate user tables.

## NOT NULL is supported here

Verified live against Trino 483 + the Iceberg REST catalog: NOT NULL column
constraints in `CREATE TABLE` **are** supported and enforced by INSERT
(CONSTRAINT_VIOLATION on a NULL value). `ensure_table()` emits NOT NULL for
`nullable=False` columns, same as the postgres adapter.

## Type-name mapping

The contract's SQL-type grammar (copied verbatim from the postgres adapter, same
regex) admits spellings Trino does not recognize as type names: `TEXT`,
`DOUBLE PRECISION`, `NUMERIC(p,s)`. These are mapped to Trino's own spellings
(`VARCHAR`, `DOUBLE`, `DECIMAL(p,s)`) after the grammar guard has already
rejected anything injection-shaped. Every other grammar token is valid Trino DDL
unchanged.

## Dependents of a table

Trino declares `drop_semantics = "late_binding"`: a drop of a table destroys
nothing else, and a view that reads it fails on its next read. The adapter is a
`DependentsRemoval`, so it can both list those views and drop them.

`dependents(schema, table)` lists every view that reads the table, directly or
through other views. It runs one query, `SELECT table_schema, table_name,
view_definition FROM "<catalog>".information_schema.views`, and hands the rows
to the contract's view walk (`continuo_engine_contract.views.dependent_views`),
which parses each definition as Trino SQL with sqlglot. A view that names the
table is listed at depth 1, a view that names a depth-1 view at depth 2, and so
on; each view is listed once, at its smallest depth, so a diamond lists the
shared view once and a cycle ends the walk. Every view has kind `view` and no
owner (Trino records none there).

How a reference resolves: an unqualified reference is in the view's own schema,
a reference without a catalog is in the adapter's catalog, names compare in
lower case, and a name a `WITH` clause of the same statement defines is a CTE,
not a table: a CTE's body sees the CTEs defined before it in its `WITH` (and
itself under `WITH RECURSIVE`), the query under a `WITH` sees them all, and a
`WITH` inside a subquery hides the name only inside that subquery, so `WITH seed
AS (SELECT * FROM seed) ...` reads the table. A definition that does not parse
is searched for the name of each relation being followed as a whole
identifier, by name only: the schema and catalog are ignored, so a view of
another schema's `seed` is listed (`seed` does not match `seed_ext` or
`my_seed`), and a WARNING names the view.

The result's `completeness` is `best_effort`, because the walk reads SQL text.
It misses:

- a view that builds its SQL dynamically;
- a view in another catalog (only the adapter's catalog is read);
- a view whose SQL names a relation without a schema and that was created
  from a session in another schema: Trino resolves that name in the creating
  session's schema, which `information_schema.views` does not report, and the
  walk reads it in the view's own schema.

A missing table or schema gives no objects.

`drop_dependents(schema, table, objects)` (the contract's template method)
drops each requested view that the listing still ties to the table, deepest
first, with `DROP VIEW "<catalog>"."<schema>"."<name>"`; a requested entry the
listing does not hold is skipped and never dropped.

## Identifier quoting

The trino DBAPI has no psycopg2-style `sql.Identifier`. Catalog, schema, table,
and column names are double-quoted by hand, with every embedded double quote
doubled. This preserves legal delimited identifiers such as `sales-prod`,
`order id`, and `has"quote` without allowing names to escape their quotes.

Verification tier: unit tests are mock-free pure-logic tests (type-grammar
validation, type-name mapping, identifier quoting, location derivation, Arrow
table construction from rows); DDL/swap behavior (schema/table creation,
load-owned swap relations, property and NOT NULL preservation, failure cleanup)
is verified against a live Trino 483 + Iceberg REST stack in
`tests/test_integration_runtime_trino.py`.

## Query times

The adapter reports each statement with the engine contract's `timed_query`,
from sent to last row fetched. Trino gives a row count for a write; the rows a
query returned are counted. The first statement with parameters also covers the
request the client sends to learn whether the server has `EXECUTE IMMEDIATE`. A
statement on the stage table of a write, or
on the old table a `load` swaps out, is reported under the name of the table
being written, because the private name is new on every write.
