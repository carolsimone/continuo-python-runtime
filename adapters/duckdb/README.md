# continuo-duckdb-adapter

DuckDB warehouse adapter for Continuo, running on a **DuckLake**: the catalog
lives in Postgres and table data is Parquet on S3/MinIO, so every Kubernetes
Job shares one transactional warehouse. Implements
`continuo_engine_contract.port.WarehouseAdapter`; registered under the
`continuo_engine.adapters` entry-point group as `duckdb`.

## Environment

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `DUCKDB_CATALOG_HOST` | yes | | Postgres host holding the DuckLake catalog |
| `DUCKDB_CATALOG_PORT` | no | `5432` | |
| `DUCKDB_CATALOG_DB` | yes | | |
| `DUCKDB_CATALOG_USER` | yes | | |
| `DUCKDB_CATALOG_PASSWORD` | no | empty | |
| `DUCKDB_DATA_PATH` | yes | | Data location, e.g. `s3://bucket/lake/` (fixed once the catalog exists) |
| `DUCKDB_S3_ENDPOINT` | no | AWS | `host:port`, for MinIO and other S3-compatible stores |
| `DUCKDB_S3_ACCESS_KEY_ID` / `DUCKDB_S3_SECRET_ACCESS_KEY` | no | credential chain | Static credentials; omit to use the AWS credential chain |
| `DUCKDB_S3_REGION` | no | `us-east-1` | |
| `DUCKDB_S3_URL_STYLE` | no | `path` with an endpoint, else `vhost` | `path` or `vhost` |
| `DUCKDB_S3_USE_SSL` | no | `true` | |
| `DUCKDB_EXTENSION_DIRECTORY` | no | DuckDB default | Where `ducklake`, `postgres`, `httpfs` and `aws` (the credential chain) are loaded from (set in the image) |
| `DUCKDB_TEMP_DIRECTORY` | no | `.tmp` in the working directory | Where DuckDB spills larger-than-memory work; must be writable by the runtime user (the image sets `/tmp/duckdb-tmp`) |
| `DUCKDB_DATA_INLINING_ROW_LIMIT` | no | DuckLake default | `0` writes every insert as a Parquet file instead of inlining small ones in the catalog |

Settings are parsed strictly and fail fast with the variable named:

- `DUCKDB_S3_USE_SSL` accepts `true`/`false`/`1`/`0`/`yes`/`no` (any case);
  anything else is an error rather than silently meaning "true".
- `DUCKDB_S3_ACCESS_KEY_ID` and `DUCKDB_S3_SECRET_ACCESS_KEY` are set together or
  not at all; one without the other is rejected (it would otherwise fall back to
  the credential chain without saying so).
- `DUCKDB_CATALOG_PORT` and `DUCKDB_DATA_INLINING_ROW_LIMIT` take ASCII digits
  only.

## Credentials and failure modes

The catalog password is handed to libpq through a private (mode 0600) temporary
passfile, not in the connection string, so it does not appear in DuckDB's error
text or in `duckdb_databases()`. Every DuckDB error also passes through one
redaction point that masks the catalog password and the S3 secret (every
spelling) before the error reaches the result block or the pod logs; host, port
and database stay visible. The password travels inline instead (still redacted from errors) when it
contains a line break, when `PGPASSWORD` is set in the environment (libpq would
prefer it to any passfile), or when no temp file can be created. The `aws`
extension is only loaded for the AWS credential-chain S3 path.

The attach is retried, up to 5 attempts in all, for two failures only:

- a first attach to a brand-new catalog from several Jobs at once can race on
  DuckLake's metadata creation;
- a catalog connection that no server answered (every address of the host
  refused, had no route or sat on an unreachable network) is tried again 2 s
  later, each retry logged: a Job pod's first connection can be refused for a
  few seconds after the pod starts, until the cluster's NetworkPolicy engine
  has admitted the pod.

Every other connection error, an authentication failure or a connect timeout
on any address among them, surfaces immediately.

## Physical layout (`config`)

- `partitioned_by`: non-empty list of a column name, or
  `{column, transform, buckets}` with `transform` in `identity`, `bucket`
  (`buckets` required), `year`, `month`, `day`, `hour` (time transforms need a
  `DATE` or `TIMESTAMP` column).
- `sorted_by`: non-empty list of a column name, or
  `{column, direction: asc|desc, nulls: first|last}`.
- Columns must be declared in `output_columns`. Any other key, including
  postgres's `indexes`, is rejected before any DDL runs.
- A `replace` node's table gets its layout on every run, because `load` builds it
  new. `ensure_table` applies it only when it creates the table of an `append` or
  `upsert` node, so changing it on an existing one is a no-op.
  `build_empty_from_columns` (the release check) always rebuilds.

## Engine behaviour to know

- DuckDB drops the length of `VARCHAR(n)` / `CHAR(n)`: the catalog shows plain
  `VARCHAR`. Length is enforced by `conform()` for python nodes only, not by the
  table.
- DuckLake inlines small inserts into the catalog (see
  `DUCKDB_DATA_INLINING_ROW_LIMIT`), so partitioning and sorting are applied to
  Parquet files only after a flush; set the limit to `0` when files must be
  laid out per write.
- A read is one single query: top-level `PIVOT` / `UNPIVOT` statements are
  rejected by the single-read gate. Wrap them: `SELECT * FROM (PIVOT ...)`.

## A load builds a new table

`load()` is one DuckLake transaction: drop the old table, create the new one from the
contract with its layout, insert the rows, and create the owned views below it again
(`CREATE OR REPLACE VIEW`). Other connections read the old table until the commit, and
a load that stops leaves nothing behind. Two loads of one table at once make one
of them fail with a snapshot conflict; it runs its whole transaction again, up to
5 attempts in all. A view that cannot be created fails the load by name, and the old table stays.

DuckLake keeps every replaced table in its catalog, with its files, until its
snapshot expires: a row in `ducklake_table`, rows in `ducklake_column` and, for a
small table, one table of inlined rows in the catalog database per run. Expire old
snapshots regularly: `ducklake_expire_snapshots` removes those rows and tables, and
`ducklake_cleanup_old_files` then deletes the files.

## DuckDB version and the catalog alias

The adapter pins DuckDB 2.0.1. Each connection opens DuckDB in memory, attaches
the DuckLake as the catalog `lake` and makes it the default, so a read names a
table as `schema.table`. Every statement the adapter writes itself names the
catalog (`"lake"."schema"."table"`), so a schema may be called `lake` too. A
read that writes `lake.name` in two parts is then ambiguous to DuckDB and
fails; `lake.lake.name` or `schema.name` reads it.

`drop_schema` is the one exception: `DROP SCHEMA` takes only two parts,
`"lake"."schema"`, and DuckDB 2.0 refuses that as ambiguous while a schema
named `lake` exists. The session runs the drop with the connection's in-memory
catalog (`memory`, which holds no schema of the lake) as the default, then makes
`lake` the default again, also when the drop fails.

Moving from DuckDB 1.5.6 changes no stored data: both versions write the DuckLake
catalog format `1.0`. A catalog written on 1.5.6 opens and takes writes on 2.0.1,
and 1.5.6 still opens it after 2.0.1 has written to it.

## The columns a query gives

The adapter is a `TypeComparison`: a release check compares the columns a dbt
model's SQL gives with the table its enforced dbt contract created.
`query_columns(sql)` describes the query (`DESCRIBE`) in a read-only transaction,
which it rolls back, so no row is read, and gives each type as DuckDB names it. A
`sum()` of decimals has 38 digits, whatever it adds up. DuckDB reads `VARCHAR(10)`
as `VARCHAR`, in a query, a cast and a table, so only numbers can be too small.

It raises `UnreadableQueryError` for a query that needs what this session does not have:
a name, a file or an extension. The type of DuckDB's error does not tell these from a
lake that did not answer. So after an error the adapter reads the lake's views, which
fails with the engine's own error when the lake is gone. It then asks the query once
more, which answers when the lake was gone for a moment only. An S3 store that stays
gone while the catalog answers looks like a file that this session does not have.

`cast_cuts_text` is false: a type `VARCHAR(3)` is `VARCHAR`, so a cast keeps the whole text.

## A new type for a column in place

`changes_in_place` says yes to a larger number, with more decimals too
(`DECIMAL(5,2)` to `DECIMAL(14,4)`), to a larger integer and to `FLOAT` to `DOUBLE`.
Only DuckLake's catalog changes, and a file written before is read with the new type.
DuckLake also takes some changes to another kind of type, such as `INTEGER` to
`DECIMAL(12,0)` and `DATE` to `TIMESTAMP`. The answer for those is no: another kind of
type is another column for a release check, on every engine.

An old value of a `FLOAT` column stays what it was. So after the change to `DOUBLE` an old 0.1
is 0.10000000149011612, and `WHERE x = 0.1` does not find it any more.

`relation_kind(schema, table)` is `view` for a name that is no table. DuckDB has no
materialized view.

## Dependents of a table

DuckDB declares `drop_semantics = "late_binding"`: a drop of a table (even
`DROP ... CASCADE`) leaves the views that read it, and a view fails on its next
read once the re-created table's columns differ. The adapter is a
`DependentsRemoval`, so it can both list those views and drop them.

`dependents(schema, table)` reads every view of the lake's catalog from
`duckdb_views()` (DuckDB reports each as its `CREATE VIEW` statement) and hands
them to the contract's view walk (`continuo_engine_contract.views.dependent_views`),
which parses each as DuckDB SQL. A view that names the table is listed at depth
1, a view on that view at depth 2, and so on, each view once at its smallest
depth, with kind `view` and no owner. Names compare in lower case and resolve
the way DuckDB binds a view (checked on DuckDB 1.5.6 and 2.0.1):

| Reference in the view | Read as |
|---|---|
| `name` | `<view's schema>.name`, and `main.name` (DuckDB falls back to `main` when the view's schema has no such relation) |
| `x.name` | schema `x` in the lake's catalog, and catalog `x`'s `main.name` |
| `c.x.name` | exactly that |

The walk does not know which of those relations exist, so every candidate
counts: a view can be listed for a same-named table it does not read, never
missed for one it does. The trino adapter's README describes the CTE and
unparsable-definition rules, which are the same.

`completeness` is `best_effort`: DuckDB keeps no dependency between a view and
what it reads, so a view that builds its SQL dynamically, or one in another
attached catalog, is missed. A missing table or schema gives no objects.

`drop_dependents(schema, table, objects)` (the contract's template method)
drops each requested view that the listing still ties to the table, deepest
first, with `DROP VIEW`; a requested entry the listing does not hold is skipped
and never dropped.

## Parity with the postgres and trino adapters

| Behaviour | postgres | trino | duckdb |
|---|---|---|---|
| `drop_schema` | `DROP SCHEMA IF EXISTS ... CASCADE` | same | same (tables and views go too) |
| `ensure_schema` under concurrency | session advisory lock | `IF NOT EXISTS`, tolerating a concurrent creation | `IF NOT EXISTS`, bounded retry on a DuckLake snapshot conflict |
| `check_binds` | `EXPLAIN` in `BEGIN READ ONLY` | `EXPLAIN (TYPE VALIDATE)` | `EXPLAIN` in `BEGIN TRANSACTION READ ONLY`, always rolled back |
| `ensure_table` | creates if absent, layout on create | same | same, in one transaction with the existence check |
| `load` (a new table) | one transaction | two renames (no multi-statement transactions) | one transaction |
| views below the table that are not owned views | deleted and logged | stay | stay |
| Physical layout keys | `indexes` | `partitioning`, `sorted_by`, `format`, `format_version` | `partitioned_by`, `sorted_by` |
| `dependents` | `pg_depend` walk, every kind, `exact` | views through views, parsed SQL, `best_effort` | same as trino |
| `drop_dependents` | not declared (`DROP ... CASCADE` removes them) | `DROP VIEW`, deepest first | same as trino |

Not applicable here: postgres `indexes`; trino `format` and `format_version`
(DuckLake always writes Parquet). The postgres advisory lock has no DuckLake
counterpart and is replaced by the bounded conflict retry; the trino table swap
is replaced by the single transaction.

## Query times

The session reports each statement with the engine contract's `timed_query`.
DuckDB runs a `SELECT` while its rows are fetched, so the time ends after the
fetch. DuckDB gives a row count for a write; the rows of a `SELECT` are counted.
Connecting is several statements (the extensions, the S3 secret, the `ATTACH`
of the lake), and each one is reported.

## Layout of the code

`domain/` (pure rules) <- `application/` (use cases, `LakeGateway` port) <-
`infrastructure/` (DuckDB/DuckLake I/O, SQL rendering); `adapter.py` is the
composition root and the entry-point target.

## Tests

```bash
uv run pytest adapters/duckdb/tests -m "not integration" -v
docker compose -f tests/smoke/duckdb-stack/docker-compose.yml up -d --wait
uv run pytest adapters/duckdb/tests -m integration -v
docker compose -f tests/smoke/duckdb-stack/docker-compose.yml down -v
```
