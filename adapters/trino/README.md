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

## A load builds a new table

Trino/Iceberg has no multi-statement transactions, so `load()` swaps the tables
with two renames:

1. look for what an earlier load of this table left (below);
2. create a stage from the contract's columns and `config`, and insert every
   row into it;
3. rename the old table to a private name, then the stage to the table's name;
4. create the owned views below the table again, and drop the old table.

So the table always has the columns, types, NOT NULL constraints and table
properties of an empty table of the same contract, in a fresh location. A property
or a comment set by hand on the old table is not kept. A row the contract refuses
fails in step 2, with the old table untouched. `CREATE OR REPLACE TABLE ... AS SELECT`
would be one commit, but it leaves every column nullable, and Trino cannot add
NOT NULL back.

Between the two renames no table has the name: a read in that moment fails with
`TABLE_NOT_FOUND`. When the second rename fails, `load()` renames the old table back.

The private names are `__continuo_stage_<hash>_<token>` and
`__continuo_old_<hash>_<token>`, with a hash of the table's name, so the next load
of the table knows what a run that died left behind:

| The run died | It left | The next load |
|---|---|---|
| before the first rename | the old table in place, and a stage | drops the stage |
| between the renames | no table of that name, the old one under its private name, and a stage | renames the old table back first, then drops the stage |
| after the second rename | the new table in place, the old one under its private name | drops the old one |

If no table has the name and more than one old table is there, which no run makes by
itself, the load fails and names them: rename the right one back by hand.

An owned view is created with `CREATE OR REPLACE VIEW` and keeps its comment and its
security mode (`SECURITY DEFINER` or `INVOKER`), read from `SHOW CREATE VIEW` before the
swap; comments on its columns are not kept, and the adapter's user owns it afterwards. A
view that cannot be created fails the load by name, and the table holds the new
rows by then. Every other view stays as it is.

`load()` assumes a single writer per table: Continuo's scheduler runs at most
one Job per node at a time. Concurrent `load()` calls against the same table are
unsupported: their renames would race, and the second would drop the first's stage
as a leftover.

## NOT NULL is supported here

Verified live against Trino 483 + the Iceberg REST catalog: NOT NULL column
constraints in `CREATE TABLE` **are** supported and enforced by INSERT
(CONSTRAINT_VIOLATION on a NULL value). `load()` and `ensure_table()` emit NOT
NULL for `nullable=False` columns, same as the postgres adapter.

## Type-name mapping

The contract's SQL-type grammar (copied verbatim from the postgres adapter, same
regex) admits spellings Trino does not recognize as type names: `TEXT`,
`DOUBLE PRECISION`, `NUMERIC(p,s)`. These are mapped to Trino's own spellings
(`VARCHAR`, `DOUBLE`, `DECIMAL(p,s)`) after the grammar guard has already
rejected anything injection-shaped. Every other grammar token is valid Trino DDL
unchanged.

## The columns a query gives

`TrinoAdapter` is a `TypeComparison`: a release check compares the columns a dbt
model's SQL gives with the table its enforced dbt contract created.
`query_columns(sql)` runs the query with `LIMIT 0`, so no row is read, and gives
each type as Trino names it in a result: `varchar(50)`, `decimal(12, 2)`. A `sum()`
of decimals has 38 digits, whatever it adds up. A table in Iceberg keeps no text
size, so only its numbers can be too small.

It raises `UnreadableQueryError` for Trino's user errors, such as a name that this
session does not know. A query that Trino did not answer, because it was ended from
outside (`ADMINISTRATIVELY_KILLED`), no resource group took it (`QUERY_REJECTED`) or a
catalog did not start (`CATALOG_UNAVAILABLE`), keeps the driver's own error, and so does
every other failure.

`cast_cuts_text` is true: `CAST('abcdef' AS varchar(3))` is `abc`, without an error.

## A new type for a column in place

`changes_in_place` says yes to `integer` to `bigint`, and to a larger number with
the same decimals when both have at most 18 digits (`decimal(5,2)` to `decimal(12,2)`) or both
have more (`decimal(20,2)` to `decimal(38,2)`). Only the table's metadata changes, and a file
written before is read with the new type.

Iceberg allows two more, and the answer for them is no: `real` to `double`, and a number that
goes from at most 18 digits to more (`decimal(12,2)` to `decimal(38,2)`). Trino makes the
change, and a query of all rows works. But every query that filters or joins on the column
then fails with `Error processing metadata for table ...`, because Trino reads the smallest
and the largest value that Iceberg keeps for each file as the new type. For a number this lasts
until the next write, and for a `real` in a Parquet file as long as the file is there (seen
with Trino 483). Iceberg refuses every other change.

An `integer` with a Parquet bloom filter (`parquet_bloom_filter_columns`) gets no new type in
place either. The filter tells Trino which files do not hold a value, and it is made from the 4
bytes of an integer. Trino looks for a `bigint` by its 8 bytes. So after the change a query
finds no old row by the column, without an error, and a merge adds the row a second time. The
adapter reads the setting of each column from `"<table>$properties"`, and says no to every
integer when the login may not read that. It does not see a filter in an old file when the
table no longer has the setting. Trino makes no such filter for a number, and an ORC file's
keeps working.

`relation_kind(schema, table)` reads `information_schema.tables`, which lists a materialized
view as a table.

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
table construction from rows) and the order of a write's statements over a
scripted connection; DDL and swap behavior (schema/table creation, the table a
load ends with, what a run that dies leaves, NOT NULL) is verified against a live
Trino 483 + Iceberg REST stack in `tests/test_integration_runtime_trino.py` and
`tests/test_integration_trino_replace.py`. That stack's catalog keeps its data in
SQLite, which takes one writer at a time: run its suites one after another.

## Query times

The adapter reports each statement with the engine contract's `timed_query`,
from sent to last row fetched. Trino gives a row count for a write; the rows a
query returned are counted. The first statement with parameters also covers the
request the client sends to learn whether the server has `EXECUTE IMMEDIATE`. A
statement on the stage table of a write, or
on the old table a `load` swaps out, is reported under the name of the table
being written, because the private name is new on every write; the look for
leftovers is a query of `information_schema.tables`.
