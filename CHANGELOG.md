# Changelog

All notable changes to this project are documented here. Format loosely
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- The op `script_types` (`continuo-runtime validation-op` with `VALIDATION_OP=script_types`) tells
  which columns and types a `python-node`'s script gives, without any data: it asks the warehouse
  for the types of the node's read queries on the candidate tables, runs the script with no rows and
  with one made-up row, and names a type only when both results agree and it comes from the
  column. It runs in the team's own image and writes nothing. The op signs in to ask for the types,
  and the script runs without that login. A script that fails there fails nothing:
  its columns are "not known". continuo starts it from a version to come (continuo#1508).
- For adapter authors: the capability `EmptyReads` with `fetch_empty(sql)`, the columns and types of a
  read as an Arrow table of 0 rows, and `EmptyReadsConformance`, the cases every engine must meet. An
  adapter without it works as before, and only `script_types` refuses it. The postgres, trino and
  duckdb adapters have it.
- For adapter authors: every variable an adapter signs in with is one that `required_env` names, or
  starts with the first word of one (`POSTGRES_PASSWORD` beside `POSTGRES_HOST`).
  `login_variables` finds them, and `StartupConformance` checks the rule.

### Fixed

- What a script prints while its result is turned into an Arrow table no longer reaches stdout, which
  belongs to the run's result block. That happens when a script returns an object of its own with
  `__arrow_c_stream__`.

## [0.31.0] - 2027-01-01

**TL;DR**

- Nothing changes for a run of a project, but for one message of an append or upsert run,
  which is the one of 0.29.0 again.
- A release check compares no column sizes and no column types any more. 0.29.0 and 0.30.0
  had that comparison, and this release works like 0.28.0.

Versions: runtime 0.31.0 (pins continuo-contracts 0.6.0), engine contract 0.21.0, postgres adapter 0.11.0, trino adapter 0.13.0, duckdb adapter 0.12.0.

### Removed

- A release check compares no column sizes and no column types any more. `read_columns` and
  `build_from_columns` read the columns of the table that was built and nothing else, as in
  0.28.0: they never fail with `contract_too_small`, their block has no `warnings` and no
  `column_changes`, and they no longer read `EMPTY_SQL_PATH` and `PROD_SCHEMA` for it. The
  comparison could mostly only guess, because Postgres gives no size for a calculated number
  or text. No continuo release uses 0.29.0 or 0.30.0, which had it.
- For adapter authors: the capability `TypeComparison` with all its questions, `QueryColumn`,
  `UnreadableQueryError`, the module `continuo_engine_contract.sizes` and
  `TypeComparisonConformance`. The three adapters no longer declare the capability.

### Changed

- The message of an append or upsert run whose table no longer matches its contract is the one
  of 0.29.0 again: the table keeps its rows, so its shape cannot change, and a new table under a
  new contract is the way. Nothing in continuo changes such a table.

## [0.30.0] - 2027-01-01

**TL;DR**

- Nothing changes for a run of a project, but for one message: an append or upsert run whose
  table no longer matches its contract now says that the table can be changed to match it.
- A release check can name what a release changes in an incremental table, such as
  `varchar(2)` to `varchar(10)`, and whether the warehouse makes the change in place. The
  first continuo release after 0.28.0 uses it.
- On Trino the answer is no for three changes that Iceberg allows and that break later
  queries of the column: `real` to `double`, a number that goes over 18 digits, and
  `integer` to `bigint` in a column with a Parquet bloom filter.

Versions: runtime 0.30.0 (pins continuo-contracts 0.6.0), engine contract 0.20.0, postgres adapter 0.10.0, trino adapter 0.12.0, duckdb adapter 0.11.0.

### Added

- A release check can name what a release changes in an incremental table of a dbt
  incremental model, or of a Python node that appends or upserts. Such a table keeps its old
  columns and types when the node's code changes. Given `PROD_SCHEMA`, `read_columns` and
  `build_from_columns` compare the empty table with production's and list each column that
  differs in `column_changes`: new, removed, wider, smaller or of another type, with both
  types, and whether the warehouse makes the change in place, without writing a row again.
  Nothing is compared when production has no such table. A difference never fails the op.
- For adapter authors: `TypeComparison` asks two more questions, and an adapter need answer
  neither. `changes_in_place` says which columns of a table get another type in place: no row
  is written again, and every query still finds its rows by the column. The default answer is
  none, which is always safe. An adapter overrides `_changes_in_place`, which is asked only
  about a type that holds every value of the old one, and the method itself when something of
  the table decides too. `relation_kind` says whether a name is a table, a view or a
  materialized view, and its default is a table. `ColumnType.holds` compares the types of two
  tables. All three adapters answer both questions.
- For adapter authors: `TypeComparisonConformance` makes each change that the adapter calls in
  place in a table with rows, finds the rows by the changed column, and fails when the
  warehouse does anything else. It also checks that the warehouse takes the short name of each
  type, and what `relation_kind` says of a view and a materialized view. An adapter's suite
  supplies `storage_of`, which says where the engine keeps a table's rows.

### Changed

- The message of an append or upsert run whose table no longer matches its contract says that
  the table can be changed to match it, and no longer that its shape cannot change.
- `str()` of a `ColumnType` keeps the names `text`, `name` and `bpchar`, where it gave
  `varchar` and `char`.

## [0.29.0] - 2027-01-01

**TL;DR**

- Nothing changes for a run of a project.
- A release check can find an enforced dbt contract that is too small for its model's SQL,
  such as `varchar(10)` for a column that the SQL gives as `varchar(50)`. The first continuo
  release after 0.28.0 uses it.

Versions: runtime 0.29.0 (pins continuo-contracts 0.6.0), engine contract 0.19.0, postgres adapter 0.9.0, trino adapter 0.11.0, duckdb adapter 0.10.0.

### Added

- `read_columns` finds an enforced dbt contract that is too small for its model's SQL. Given
  `EMPTY_SQL_PATH`, it compares the columns the SQL gives with the table that dbt created from
  the types the dbt contract declares. A size that is known and larger fails the op
  (`contract_too_small`): `varchar(50)` in a `varchar(10)` column. A value with no known size
  gives a warning: `upper(code)` in a `varchar(10)` column, or a `sum()` of decimals in a number
  with less than 38 digits. So does a number that is rounded, and a wider integer or float,
  such as an `integer` in a `smallint` column. The block has a new list, `warnings`. Each
  message names the column, both types and what to do. A table with more than 10 such columns
  gets 10 lines, and the last one only names the other columns. Without `EMPTY_SQL_PATH`
  nothing is compared. SQL that only dbt's own session can read, such as SQL that needs a
  `sql_header`, is not compared either, and the log says why. The op fails when the warehouse
  gives no answer about the SQL, as after a lost connection or a timeout.
- For adapter authors: a new capability, `TypeComparison`. `query_columns` gives the columns of
  a query, reads no row, and raises the new `UnreadableQueryError` for a query that this session
  cannot read. `cast_cuts_text` says whether a cast cuts a long text. The rule
  itself is in the engine contract (`continuo_engine_contract.sizes`). The conformance suite has
  `TypeComparisonConformance`, which checks the rule against what the warehouse does with
  the largest value of each type. All three adapters declare it.

### Changed

- `read_columns` leaves `columns` empty when the list would take more than 64 KiB, which a
  table with 500 to 1,100 columns reaches, by the length of their names. The log then says so.
  continuo's worker drops a whole block over 96 KiB, and its `warnings` would be lost with it.

## [0.28.0] - 2026-12-31

**TL;DR**

- Nothing changes for a run of a project.
- A release check runs the SQL the team wrote and gives the result production gives. Until
  now it printed the SQL again, which could change a column's name or type.
- SQL that production refuses is refused in the check too, also when it passed before.

Versions: runtime 0.28.0 (pins continuo-contracts 0.6.0), engine contract 0.18.0, postgres adapter 0.8.2, trino adapter 0.10.1, duckdb adapter 0.9.1.

### Changed

- A release check runs the team's own SQL, so it gives the result production gives. Until
  now the runtime printed the SQL again with sqlglot, which could change a column's name
  (`now` became `current_timestamp` on Postgres) or type (`decimal '1.10'` became
  `decimal(38,0)` on Trino). Now only the schema of each table that the check built is
  replaced, and every other character stays.
- **SQL that passed the check only because it was printed again is now refused, as
  production refuses it**, for example `select if(x = 1, 2, 3)` on Postgres.
- A `;` at the end of the SQL ends as in production. A dbt model or snapshot leaves it to
  the project's own dbt: a table fails, a view on Trino is built. A dbt test is refused, with a
  message that says to remove it. A read query of a Python node is refused on Trino, and
  still accepted on Postgres and DuckDB. `build_from_sql` still accepts it.
- A table whose schema's name is not found in the SQL, such as `'analytics'.orders`, is
  refused by name. The check never reads it from production instead.

### Fixed

- A column written with its table, as `{{ ref('orders') }}.id` compiles to, is read from the
  candidate schema too. Until now the check rejected such SQL, which production runs.
- On Postgres and Trino, `build_from_sql` builds SQL that ends in a `--` comment.

### Added

- For adapter authors: the conformance suite has `EmptyBuildConformance`, which every
  adapter runs. `build_empty_from_sql` must take SQL that ends in a comment.
  `CheckBindsConformance` has one more case: `check_binds` must take a read that ends in a
  `;` where `fetch` takes it, and refuse it where `fetch` refuses it.

## [0.27.0] - 2026-12-31

**TL;DR**

- Nothing changes for a project: a run does what it did in 0.26.0.
- continuo's release check can let a team's own dbt build a changed model or snapshot.
  Three new validation ops run around it.

Versions: runtime 0.27.0 (pins continuo-contracts 0.6.0), engine contract 0.17.0, postgres adapter 0.8.1, trino adapter 0.10.0, duckdb adapter 0.9.0.

### Added

- Three validation ops let a team's own dbt build a changed model or snapshot, with no
  row, in a release check. `write_empty_sql` writes the node's compiled SQL to a file,
  read from the candidate tables and returning no row, and needs no login.
  `copy_if_exists` gives a snapshot an empty copy of its production table.
  `read_columns` reports the columns of the table dbt built, and fails when dbt built
  none. The README's "The steps around a team's own dbt" describes them.

### Fixed

- On Postgres, `table_columns` also reads the columns of a materialized view. Until now
  `tables_exist` answered that a materialized view was not there.

## [0.26.0] - 2026-12-31

**TL;DR**

- Every run of a `replace` node builds its table new from the contract, so its
  columns, types, sizes and layout always match it. A changed contract needs no new
  table name.
- **Before you move a Postgres project to this release, look for views made by hand on
  its `replace` tables.** The next run deletes them and names each one in the log. A dbt
  view on such a table goes too, and comes back when its own node runs: continuo 0.28.0
  does not pass the views yet.
- On Postgres the node's login must own the table and be allowed to create tables in its
  schema.

Versions: runtime 0.26.0 (pins continuo-contracts 0.6.0), engine contract 0.17.0, postgres adapter 0.8.0, trino adapter 0.10.0, duckdb adapter 0.9.0.

### Added

- A run of a `replace` node takes the owned views (the ones its caller manages), with
  their SQL, in the JSON file that the new variable `OWNED_VIEWS_PATH` names. The ones below the
  node's table are created again with it, so they show its new columns, a view on
  a view too. On Postgres they keep their owner and rights, and on Trino their
  comment and security mode. A view that cannot be created fails the run and is
  named. `docs/boundary-contract.md` §13.4 describes the file.
- The engine contract's `views` module has `ensure_view_queries` and
  `views_to_create_again`, and its conformance suite has `LoadConformance`, which
  every adapter runs: ten kinds of contract change, a load that fails, repeated
  loads, a refused contract, the owned views and the log of deleted ones.

### Changed

- **On Postgres, the next run of a `replace` node deletes every view made by hand on
  its table.** Until now such a view survived, because the run kept the table. The run
  now drops the old table with `DROP TABLE ... CASCADE`, as dbt does, which deletes every
  object that reads it: views, materialized views, functions and foreign keys, in any
  schema, whoever owns them, and what was added to the table by hand: indexes, constraints,
  triggers, rules, defaults and its place in a publication. Another
  table with a column of this table's row type loses that column. A
  WARNING names each one with its owner. Only the views passed in
  `OWNED_VIEWS_PATH` are created again. continuo 0.28.0 passes none, so a dbt view
  on such a table is gone after each run of the node until the view's own node runs again.
  On Trino and DuckDB no view is deleted.
- A `replace` node's table is built new from its contract on every run (`replace` is the
  default `modeType`, and the only one of `python-csv`). The run loads every row into
  the new table and then puts it in the place of the old one. So a changed column,
  type, size, required column or `config` layout takes effect on the next run, and needs
  no new table name. A run that stops before the swap leaves the old table readable, and
  the next run removes what it left. `append` and `upsert` tables are never built again.
- On Postgres a run keeps the table's owner, table and column rights and row-level security
  policies, and fails with the old table in place when it cannot, for example for
  a policy on a column the contract no longer has. The node's login must own the
  table (or be a member of the role that does) and be allowed to create tables in the
  schema; until now the rights to truncate and insert were enough. Readers no longer
  wait for the whole load, only for the swap. When another session holds a lock that the
  swap needs, the run lets it go first, logs a WARNING and does the swap again. A
  login with a `lock_timeout` fails the run after it has waited that long for one thing.
- On Trino a table property set by hand no longer survives a run, and a run that died
  between the two renames is repaired by the next one, which puts the old table back
  before it loads.
- On DuckDB each run leaves the replaced table in the DuckLake catalog until its
  snapshot expires. Run `ducklake_expire_snapshots` regularly.
- For adapter authors: `WarehouseAdapter.load` is now
  `load(schema, table, data, *, columns, config, views=())`. It builds the table, and
  neither the schema nor the table has to exist. The runtime calls `ensure_table` only for
  `append` and `upsert` nodes.

### Fixed

- A `replace` run no longer ends green with a table that differs from its contract. A
  smaller or bigger number size, a text column that became a number, a removed
  column, a column that became required and a changed layout were ignored on a table that
  already existed; other changes failed the load on every run.

## [0.25.0] - 2026-12-30

**TL;DR**

- A contract can ask for more memory and CPU for its node's Jobs, with `memory`
  and `cpu`. The first continuo release after 0.28.0 applies them; 0.28.0 itself
  refuses a contract that has them.
- Projects need no change.

Versions: runtime 0.25.0 (pins continuo-contracts 0.6.0), engine contract 0.16.1, postgres adapter 0.7.2, trino adapter 0.9.2, duckdb adapter 0.8.2.

### Added

- A contract can ask for the memory and the CPU of its node's Jobs, with the
  `continuo` properties `memory` (such as `8Gi`) and `cpu` (such as `2` or
  `500m`). Both are optional, and neither changes a node's `content_hash`. The
  first continuo release after 0.28.0 applies them.

### Changed

- The runtime pins `continuo-contracts` 0.6.0 (was 0.5.0), which knows both
  properties. No hash of an existing node changes.

## [0.24.0] - 2026-12-30

**TL;DR**

- All packages and engine images move to `pyarrow` 27.0.0, which fixes
  CVE-2026-149324 and CVE-2026-124607. `boto3` moves to 1.45.8.
- The runtime behaves as before. A project needs a change only if its own node
  code uses an API that pyarrow removed, or relies on pyarrow's old defaults for
  the Parquet files and datasets it writes; "Changed" below lists them.

Versions: runtime 0.24.0 (pins continuo-contracts 0.5.0), engine contract 0.16.1, postgres adapter 0.7.2, trino adapter 0.9.2, duckdb adapter 0.8.2.

### Changed

- `boto3` is pinned at 1.45.8 (was 1.45.3) in the runtime and in the duckdb
  adapter's tests. The runtime uses S3 as before.
- `pyarrow` is pinned at 27.0.0 (was 26.0.1) in the runtime, the three adapters
  and the engine contract's `testing` extra. The runtime reads, casts and
  refuses values as before. A node's own code can meet these changes of
  pyarrow 27:
  - APIs that pyarrow deprecated before 15.0.0 are gone, such as
    `concat_tables(promote=...)` (use `promote_options`),
    `Schema.field_by_name()` and `Schema.add_metadata()`.
  - A Parquet file that a node writes with pyarrow has V2 data pages. For a
    reader that knows only V1, pass `data_page_version="1.0"`.
  - A dataset that a node partitions into folders without a `key=` part
    (`DirectoryPartitioning`) has URI-encoded folder names, as `key=value`
    folders already had. `segment_encoding="none"` writes the plain value, and
    pyarrow then refuses one that is no valid folder name.

### Fixed

- `pyarrow` 27.0.0 fixes CVE-2026-149324 (a memory write outside bounds when a
  crafted table is converted to pandas) and CVE-2026-124607 (a dataset partition
  value that writes files outside the dataset's folder).

## [0.23.0] - 2026-12-28

**TL;DR**

- Node telemetry tells of a query when it is sent, and not only once it has
  ended. So a node that is stopped while a query waits leaves that query in its
  file, and continuo can name the query a running node waits for. That needs the
  continuo release after 0.28.0; an older one passes over the new line.
- Projects need no change.

Versions: runtime 0.23.0 (pins continuo-contracts 0.5.0), engine contract 0.16.0, postgres adapter 0.7.1, trino adapter 0.9.1, duckdb adapter 0.8.1.

### Added

- Node telemetry writes a query down when it is sent too: a `query sent` span of
  no length, with the query's kind and its table, in the trace of the query's
  own span. So a run that is stopped or killed while a query waits leaves that
  query in the file, where before it left nothing of it. The file holds about
  twice as many bytes for each query. A continuo that does not know the line
  passes over it, and shows how the node's time splits up only once a query ended
  or the node's code started.
- `continuo_engine_contract.queries`: `listening_to_queries` takes `when_sent`, a
  second listener that hears each query as a `SentQuery` before the adapter sends
  it. The `TimedQuery` of the same query has the same `id`. An adapter that uses
  `timed_query` needs no change.

### Changed

- `continuo_engine_contract.queries.TimedQuery` takes its fields by keyword only
  and has a new required one, `id`. Only code that builds a `TimedQuery` itself,
  such as a test, has to change.
- `QueryTimingConformance` also fails an adapter that reports a query when it is
  sent and never when it ends.
- The image smoke runs its node with `CONTINUO_NODE_TELEMETRY_FOLDER` set, on
  every engine and both architectures, and checks the spans it writes: the
  code start, the read and the write with their rows, and no SQL text. An
  image that cannot write node telemetry is no longer published.

## [0.22.0] - 2026-12-22

**TL;DR**

- Node telemetry: when continuo names a folder in
  `CONTINUO_NODE_TELEMETRY_FOLDER`, a node's run writes one OpenTelemetry span
  per warehouse query there, and marks where the node's code starts. No span
  holds SQL text. Without the variable nothing is written.
- All three adapters report their queries, and an adapter author can do the
  same with `timed_query`.
- Projects need no change. One that installs an `opentelemetry-sdk` of its own
  replaces the version the runtime pins: its nodes still run, possibly without
  telemetry.

Versions: runtime 0.22.0 (pins continuo-contracts 0.5.0), engine contract 0.15.0, postgres adapter 0.7.0, trino adapter 0.9.0, duckdb adapter 0.8.0.

### Added

- Node telemetry. When continuo sets `CONTINUO_NODE_TELEMETRY_FOLDER`,
  `continuo-runtime run` writes `python-runtime-spans.jsonl` in that folder:
  one OpenTelemetry span per warehouse query, as OTLP JSON lines, from sent to
  last row back, with the query's kind, its table when the runtime knows it and
  its rows when the engine reports them, and a `node code starts` span at the
  moment the node's code starts. No span holds SQL text. A node's own
  OpenTelemetry code keeps the global tracer and the `OTEL_*` settings, and
  neither side sees the other's spans. Without the variable nothing is written.
  The runtime now depends on `opentelemetry-sdk` 1.46.2 and
  `opentelemetry-exporter-otlp-json-file` 0.67b2.
- `continuo_engine_contract.queries`: an engine adapter reports each query it
  sends with `timed_query`, and `listening_to_queries` hears them. All three
  adapters report every statement. An adapter that reports none still runs
  every node, without query times.
- `QueryTimingConformance` in the shared conformance suite, for adapters that
  report their queries.

## [0.21.0] - 2026-12-21

**TL;DR**

- The duckdb adapter and its engine image run on DuckDB 2.0.1 (was 1.5.6).
  Existing DuckLake catalogs open unchanged, and each DuckDB version opens a
  catalog the other has written.
- The engine images build on `python:3.14.11-slim`; development needs uv
  0.14.0 or later.
- Security: `pyyaml` 6.0.5 (CVE-2026-142207, and exponential merge-key
  expansion fixed in 6.0.4), and `certifi` 2026.11.20 in `uv.lock`
  (CVE-2026-144304).
- Projects need no change.

Versions: runtime 0.21.0 (pins continuo-contracts 0.5.0), engine contract 0.14.1, postgres adapter 0.6.1, trino adapter 0.8.1, duckdb adapter 0.7.0.

### Changed

- Dependency pins move together across the workspace: `boto3` 1.45.3 (was
  1.43.114) in the runtime and the duckdb adapter, `sqlglot` 30.41.0 (was
  30.35.0) in the runtime and the engine contract, `trino` 0.341.0 (was
  0.340.0) in the trino adapter, and `pyarrow` 26.0.1 (was 26.0.0) in all
  five packages. The engine contract's `testing` extra now pins `pytest`
  9.2.0 (was 9.1.1) and `pyarrow` 26.0.1. The dev tools move to `ruff` 0.17.8
  and `mypy` 2.5.0. `trino` 0.341.0 no longer depends on `orjson`, so
  `uv.lock` drops it.
- The engine images build on `python:3.14.11-slim` (was `3.14.8`), and
  `.python-version` and the `template/` Dockerfile follow. uv installs the
  interpreter `.python-version` names, and only uv 0.14.0 or later can
  download 3.14.11, so development needs uv 0.14.0 or later.
- The duckdb adapter pins DuckDB 2.0.1 (was 1.5.6), and the duckdb engine
  image bakes the 2.0.1 builds of the adapter's extensions. Existing
  DuckLake catalogs need no migration: both versions write catalog format
  `1.0`, and each opens a catalog the other has written. Two adapter changes
  come with it:
  - `drop_schema` runs its `DROP SCHEMA "lake"."schema"` with the connection's
    in-memory catalog as the default, then makes `lake` the default again, also
    when the drop fails. DuckDB 2.0 refuses the two-part name as ambiguous
    while a schema named `lake` exists, so every schema drop failed once one
    did.
  - A read reaches Arrow through a DuckDB relation instead of an `execute()`
    result, which DuckDB 2.0 copies once more and warns about on every fetch.

### Fixed

- `certifi` moves to 2026.11.20 in `uv.lock` (was 2026.7.22). Versions before
  2026.10.18 bundle emSign root CAs whose intermediate CA keys are compromised
  (CVE-2026-144304, GHSA-6q48-6c7w-9gw2). The change reaches the development
  and CI environments only: the engine images do not read `uv.lock`, and pip
  picks their `certifi` when an image is built.
- The runtime pins `pyyaml` 6.0.5 (was 6.0.3), and the dev tool `types-pyyaml`
  moves to 6.0.12.20261220. PyYAML 6.0.4 stops merge keys from expanding
  exponentially, and 6.0.5 limits base-60 integer parsing (CVE-2026-142207).
  Both pins are now written in lower case: Dependabot matches a pin by the
  package's lower-case name, case-sensitively, so it could never update
  `PyYAML` or `types-PyYAML`, and its weekly uv job reported "Content did not
  change!" for both. `tests/test_dependency_pin_names.py` keeps every pin
  lower case.

## [0.20.0] - 2026-12-15

**TL;DR**

- A new validation op, `check_seed`, checks a changed seed in continuo's
  release check: its candidate table holds no row, and each CSV value fits its
  column's type, on every engine.
- The engine contract changes for an adapter of your own: `LiveColumn` has a
  required `data_type`, and `TableIntrospection` has `has_rows`.

Versions: runtime 0.20.0 (pins continuo-contracts 0.5.0), engine contract 0.14.0, postgres adapter 0.6.0, trino adapter 0.8.0, duckdb adapter 0.6.0.

### Added

- A validation op, `check_seed` (`VALIDATION_OP=check_seed`): a changed seed's
  validation Job in continuo's release check. It reads the seed check file at
  `SEED_CHECK_PATH` (`version` 1, the seed's `csv`, `delimiter` and declared
  `column_types`), confirms that the seed's candidate table
  (`DBT_TARGET_SCHEMA`.`TABLE_NAME`) holds no row, and checks every CSV value
  against the type the warehouse gives its column, and a declared string
  length that type lost (DuckDB, Iceberg): a string longer than its length, a
  number with too many digits for its decimal or out of its integer's range,
  and, in a declared column, a value not written in its type's standard form
  (an integer as digits, a decimal or float as a number, a date, a timestamp or
  a time in the YYYY-MM-DD and hh:mm[:ss[.f]] forms every engine reads, a
  boolean). A seed check file is optional: without one
  the op only confirms the table is empty. It writes nothing. Its block carries
  `op` and `refused`; a table that holds rows is exit 1 with `reason`
  `seed_table_not_empty`, a missing one `seed_table_missing`, a value that does
  not fit `seed_value_refused`, the message counting the values and naming the
  first by column, CSV line and value.

### Changed

- **Engine contract:** `LiveColumn` gains a required `data_type`, the column's
  type as the engine names it, with its length, precision and scale, and
  `TableIntrospection` gains the abstract `has_rows(schema, table)`, whether a
  table holds a row (`LookupError` when it is missing). An adapter of its own
  that is a `TableIntrospection` must fill `data_type` and add `has_rows`; the
  conformance suite's `IntrospectionConformance` checks both.
- The postgres, trino and duckdb adapters report each column's type
  (`format_type` on Postgres, `information_schema.columns.data_type` on Trino,
  `duckdb_columns().data_type` on DuckDB) and implement `has_rows`.

## [0.19.0] - 2026-12-14

**TL;DR**

- A new warehouse op, `tables_exist`, answers which of a list of tables the
  warehouse holds, as the pod's login sees them. continuo's release check asks
  it before it plans its candidate build.
- Projects need no change.

Versions: runtime 0.19.0 (pins continuo-contracts 0.5.0), engine contract 0.13.1, postgres adapter 0.5.3, trino adapter 0.7.2, duckdb adapter 0.5.2.

### Added

- A warehouse op, `tables_exist` (`VALIDATION_OP=tables_exist`): it answers, for
  each table of `TABLES` (`"<schema>.<name>"`), whether the warehouse holds it,
  as the pod's login sees it, through the adapter's `table_columns`, and reads
  no row. Its block carries `op` and `tables` (`{schema, name, present}` each).
  An unreachable warehouse is exit 1 with `reason` `warehouse_unreachable`, a
  lookup that fails for another reason exit 1 with `lookup_failed`, and neither
  lists a table. continuo's release check asks it, with the login of the
  project that owns the tables, before it plans its candidate build.

## [0.18.1] - 2026-12-12

**TL;DR**

- The Postgres adapter's `ensure_schema` finds a schema that is there without
  creating it, so a login that may only create tables in the candidate schema
  runs every node op.
- Docstrings and docs use the runtime's glossary words (#126); nothing else
  changes.
- Projects need no change.

Versions: runtime 0.18.1 (pins continuo-contracts 0.5.0), engine contract 0.13.1, postgres adapter 0.5.3, trino adapter 0.7.2, duckdb adapter 0.5.2.

### Fixed

- Postgres adapter: `ensure_schema` runs no `CREATE SCHEMA` when the schema is
  there. Postgres checks the right to create schemas in the database before it
  looks for the schema, so every node op (each ensures its schema first) failed
  with `permission denied for database` for a login that may only create tables
  in the candidate schema, such as the verify login continuo gives a fix's code
  in a fix's release check. A login with no right to create schemas still fails
  on a missing schema.

## [0.18.0] - 2026-12-04

**TL;DR**

- Validation builds the SQL it runs inside the pod: it reads the node's compiled
  SQL as dbt wrote it from a local file, points each listed upstream at the
  candidate schema itself, and runs only one read query.
- A Python node's spec is read from a local file, and each read is pointed at the
  candidate schema in the pod.
- `ensure_single_read` refuses a query that writes and accepts every set
  operation; every adapter runs the new `CheckBindsConformance`.
- Projects need no change: node runs, `pack` and the hashes are the same as in
  0.17.0, and no node changes its `content_hash`.

**Upgrade**

1. A caller of the validation ops `build_from_sql` and `check_binds` passes the
   node's compiled SQL as a local file (`CANDIDATE_SQL_PATH`) and the upstreams
   built in the candidate schema as `CANDIDATE_TABLES`; `build_from_columns`
   takes `CANDIDATE_SPEC_PATH` and `CANDIDATE_TABLES`. `CANDIDATE_SQL_URI` and
   `CANDIDATE_SPEC_URI` are gone. continuo passes the new inputs from the
   version that pins this runtime.

Versions: runtime 0.18.0 (pins continuo-contracts 0.5.0), engine contract 0.13.0, postgres adapter 0.5.2, trino adapter 0.7.1, duckdb adapter 0.5.1.

### Changed

- Validation builds the SQL it runs inside the pod. `build_from_sql` and
  `check_binds` read the node's compiled SQL, as dbt wrote it, from the local
  file `CANDIDATE_SQL_PATH`. `build_from_columns` reads the node's spec from the
  local file `CANDIDATE_SPEC_PATH`. The runner points each table that
  `CANDIDATE_TABLES` lists (a JSON array of `[schema, table]` pairs: the node's
  upstreams that the release check built in the candidate schema) at the
  candidate schema, in the SQL and in each read of a spec, and only then runs
  it. A table of the engine's own (`information_schema`, a `pg_` schema,
  Trino's `system` catalog) and a name with no schema are never moved. The
  query is printed again in the engine's sqlglot dialect, as continuo's
  topology-controller printed it: for every dbt node of continuo's test
  releases the runner writes the same SQL, byte for byte
  (`tests/fixtures/continuo_candidate_sql_cases.json`).
- The node's SQL, and each read of a spec, must be one read query. Anything
  else is refused with exit 2 before the warehouse is connected.
- `ensure_single_read` (engine contract) accepts a set operation of any kind
  (`EXCEPT` and `INTERSECT` beside `UNION`) and refuses a query that writes when
  it runs: a data-modifying CTE (`WITH x AS (DELETE … RETURNING *) SELECT …`),
  `SELECT … INTO` and any DDL inside a query.
- sqlglot 30.35.0 (runtime and engine contract), the version continuo's
  topology-controller pins.

### Added

- `CheckBindsConformance` (engine contract's conformance suite), which every
  adapter runs: `check_binds` binds a read query and a set operation, and
  refuses a data-modifying CTE, `SELECT … INTO` and two statements with
  `ValueError`. The postgres, trino and duckdb adapters run it.

### Removed

- `CANDIDATE_SQL_URI` and `CANDIDATE_SPEC_URI`: validation no longer reads the
  node's SQL or spec from object storage. A python-csv node's validation still
  reads its CSV header with the pod's storage credentials.

## [0.17.0] - 2026-12-03

**TL;DR**

- The validation ops create, drop and build only in a candidate schema
  (`_candidate_` followed by ASCII letters, digits or underscores). `drop_schema`
  of `analytics` drops nothing.
- A new validation op, `warehouse_check`, connects to the warehouse and runs
  `SELECT 1`, for a worker's warehouse start-up check.
- `dependents_check` in `report` mode exits 0 by itself, whatever happens.
- Projects need no change: node runs, `pack` and the hashes are the same as in
  0.16.0, and no node changes its `content_hash`.

**Upgrade**

1. A caller of `continuo-runtime validation-op` must pass a candidate schema as
   `DBT_TARGET_SCHEMA` to every op that takes one. continuo always does: its
   candidate schemas are `_candidate_<release id>` with every other character
   turned into `_`.
2. A container that ran a `report`-mode `dependents_check` through a shell to
   ignore its exit code can run it as a plain command.

Versions: runtime 0.17.0 (pins continuo-contracts 0.5.0), engine contract 0.12.0, postgres adapter 0.5.1, trino adapter 0.7.0, duckdb adapter 0.5.0.

### Added

- A validation op, `warehouse_check` (`VALIDATION_OP=warehouse_check`), connects
  to the warehouse through the image's adapter and runs `SELECT 1`, for a
  worker's warehouse start-up check. It needs no `DBT_TARGET_SCHEMA` and creates
  nothing. It exits 0 when the warehouse answers, 1 with `reason`
  `warehouse_unreachable` when the connection or the query fails (`cannot connect
  to the warehouse (engine '<engine>'): <the driver's first line>`), and 2 when
  no adapter is installed, its env is missing or an unexpected error stops it.
  Its block carries `op` and `engine`.
- The image smoke runs `warehouse_check` against each engine's real warehouse,
  once as the stack is set up and once with a wrong password (postgres, duckdb)
  or a closed port (trino).

### Changed

- The validation ops create, drop and build only in a candidate schema: every op
  that takes `DBT_TARGET_SCHEMA` (`ensure_schema`, `drop_schema`,
  `build_from_sql`, `build_from_prod`, `build_from_columns`, `check_binds`)
  refuses a name that is not `_candidate_` followed by one or more ASCII
  letters, digits or underscores, with exit 2, before it reads any other input
  or looks for an adapter. So `drop_schema` of `analytics` drops nothing.
  `drop_dependents` stays outside the rule, since its job is to drop, in a
  production schema, the outside views an operator acknowledged once a seed
  is reloaded: it drops only an object its request names and the warehouse
  lists as reading the seed.
- `dependents_check` in `report` mode exits 0 whatever happens: a bad input, no
  adapter, missing adapter env and an unexpected error now exit 0 too (they
  exited 2). The block still says what happened: `status` `error`, no `reason`,
  `checked` false. A container that runs a report needs no shell to ignore the
  exit code. `check` mode is unchanged.
- The template's Dockerfile and the README's engine examples build on the
  `v0.17.0` engine images.

## [0.16.0] - 2026-12-01

**TL;DR**

- On trino and duckdb the runtime lists every view that reads a seed, through
  other views too, at its depth, and a new validation op, `drop_dependents`,
  drops the objects an operator acknowledged once a reload is done. A seed
  reload can now follow the same rules on every engine.
- `dependents_check` in `check` mode stops a reload on trino and duckdb the way
  it does on postgres.
- Projects need no change: node runs, `pack` and the hashes are the same as in
  0.15.0, and no node changes its `content_hash`.

**Upgrade**

1. A continuo install that runs `dependents_check` in `check` mode on trino or
   duckdb now gets exit 1, `reason` `unowned_dependents`, for a view that reads
   the seed and is in neither the allowed nor the acknowledged list. In
   `report` mode the block carries the same `reason` and exits 0.
2. To remove the acknowledged objects after a reload on trino or duckdb, run
   `VALIDATION_OP=drop_dependents` from this release's engine image with
   `PROD_SCHEMA`, `TABLE_NAME` and `DROP_DEPENDENTS_OBJECTS`. On postgres it
   drops nothing.
3. Adapter authors:
   - `DependentsConformance` now expects a view on a view at depth 2.
   - An adapter that overrides the `create_view` hook must override the new
     `create_union_view` too.
   - A `late_binding` adapter can declare `DependentsRemoval` (implement
     `_drop_dependent`) and run `DependentsRemovalConformance`;
     `continuo_engine_contract.views.dependent_views` lists a catalog's views
     through views.

Versions: runtime 0.16.0 (pins continuo-contracts 0.5.0), engine contract 0.12.0, postgres adapter 0.5.1, trino adapter 0.7.0, duckdb adapter 0.5.0.

### Added

- A validation op, `drop_dependents` (`VALIDATION_OP=drop_dependents`), removes
  the objects an operator acknowledged after a seed's reload on a `late_binding`
  engine, as `DROP ... CASCADE` already does on postgres. It takes
  `PROD_SCHEMA`, `TABLE_NAME` and `DROP_DEPENDENTS_OBJECTS` (a JSON array of
  `"<schema>.<name>"`), lists the seed's dependents once, and drops each
  requested object the listing holds, deepest first. An entry the listing does
  not hold is skipped and never dropped. A failed drop does not stop the others
  and exits 1 with `reason` `drop_failed`. On a `cascade` engine it drops
  nothing. Its block names each object `dropped`, `skipped` and `failed`.
- The engine contract has a `DependentsRemoval` capability (a
  `DependentsIntrospection`). Its `drop_dependents(schema, table, objects)` is a
  template method that applies the rule above for every engine. The engine
  supplies `_drop_dependent(dependent)`. The trino and duckdb adapters declare
  it and drop a view with `DROP VIEW`.
- The engine contract has a `views` module. `dependent_views` lists the views
  that read a table, directly or through other views, from the SQL of a
  catalog's views. It is the walk a `late_binding` adapter lists its dependents
  with.
- The duckdb adapter lists the views that read a table (`DependentsIntrospection`,
  `completeness` `best_effort`), from `duckdb_views()`. Names resolve the way
  DuckDB binds a view: a bare name in the view's own schema or in `main`, and
  `x.name` as schema `x` or as catalog `x`'s `main`. Every candidate counts, so
  a view can be listed for a same-named table it does not read, never missed.
  `dependent_views` takes that second schema as `fallback_schema`.
- The conformance suite has `DependentsRemovalConformance`, and
  `DependentsConformance` checks that a view on a view is listed at depth 2,
  that each view of a diamond is listed once, and that an unrelated view is not
  listed. Both classes build their views through the hooks of a shared
  `ViewsConformanceBase`: `create_view` and a new `create_union_view`.

### Changed

- The trino adapter's `dependents` lists every view that reads the table,
  directly or through other views, at its depth (1 for a view that names the
  table, 2 for a view on that view, and so on), each view once at its smallest
  depth. It listed only the views that name the table, all at depth 1, so it
  missed an outside view on a continuo view.
- `dependents_check` decides the same way on both engine families. In `check`
  mode a `late_binding` engine now stops (exit 1) on an object outside the
  allowed and acknowledged sets (`unowned_dependents`), on an adapter that
  cannot list dependents (`unowned_dependents`) and on a listing that fails,
  as a `schema_bound` engine always did. Before, a `late_binding` check passed
  and named the objects as views that "may go stale". `report` mode gives the
  same `reason` and still exits 0. A stop's message names an object without
  an owner as `<schema>.<name> (<kind>)`.
- The postgres adapter 0.5.1 changes only its engine contract pin, to 0.12.0.
- The template's Dockerfile and the README's engine examples build on the
  `v0.16.0` engine images.
- Adapter authors: an adapter whose `dependents` lists only the objects that
  read the table directly now fails `DependentsConformance`. The dependents
  classes build views through two hooks, `create_view` and the new
  `create_union_view`; an adapter that overrides `create_view` (its view
  syntax differs from ANSI, or its `fetch` cannot run DDL) must override
  `create_union_view` too, or the diamond and removal cases run the ANSI
  default through `fetch`.

### Removed

- The trino adapter's direct `sqlglot` pin. It no longer parses SQL itself: the
  view walk lives in the engine contract, which pins sqlglot.

## [0.15.0] - 2026-11-25

**TL;DR**

- The runtime uses continuo's glossary words. A team's releasable unit is a
  **project**: `pack --project`, a `project` key in the bundle, and a release
  posted with `project` and kind `python`.
- The seed preflight is now the **dependents check** (`VALIDATION_OP=dependents_check`,
  `DEPENDENTS_CHECK_*`), and `clone_from_prod` is now `build_from_prod`.
- It pins continuo-contracts 0.5.0: a contract's `service` property is now
  `project`. No node changes its `content_hash`.
- You must act: this release works only with a continuo install that uses the
  same words. Change each project's CI as below.

**Upgrade**

1. Move to 0.15.0 only together with a continuo install whose chart CHANGELOG
   names the kind `python` and the dependents check. The install's validation
   image and its execution-controller must agree on the op names, so an older
   install cannot run this image, and this install cannot run an older one.
2. In each project's release workflow: rename `SERVICE` to `PROJECT`, run
   `continuo-runtime pack contracts/ --project "$PROJECT" ...`, upload to
   `s3://<bucket>/<project>/<release_id>/odcs-bundle.json`, and post
   `{"project": ..., "kind": "python", ...}`. `template/.github/workflows/release.yml`
   shows each line.
3. In each contract that writes the `continuo` property `service`, rename it to
   `project`. In the ontology file, rename `principals.services` to
   `principals.projects`.
4. Build each project's image `FROM` the `v0.15.0` engine image. CI installs
   `continuo-python-runtime==0.15.0` from the `FROM` line.
5. Adapter authors: rename `clone_empty_from_prod` to `build_empty_from_prod`.

Versions: runtime 0.15.0 (pins continuo-contracts 0.5.0), engine contract 0.11.0, postgres adapter 0.5.0, trino adapter 0.6.0, duckdb adapter 0.4.0.

### Breaking

- The code a team releases as one unit is a **project**, the word continuo's
  glossary uses. `continuo-runtime pack` and `continuo-runtime validate` take
  `--project <name>` instead of `--service`, `validate --ontology` needs
  `--project`, and the bundle names the project in a `project` key instead of
  `service`.
- The runtime pins `continuo-contracts==0.5.0`. A contract's optional
  `continuo` property `service` is now `project`, and a contract that still
  writes `service` is refused, naming the file. The ontology file declares its
  projects under `principals.projects`. A node's `content_hash` does not change.
- The template's release workflow sets `PROJECT` instead of `SERVICE`, uploads
  the bundle to `s3://<bucket>/<project>/<release_id>/odcs-bundle.json` and
  posts the release with `project` and kind `python` (it was `python-odcs`).
  continuo accepts that body from the first chart release whose CHANGELOG names
  the kind `python`.
- The validation op `seed_preflight` is now the **dependents check**:
  `VALIDATION_OP=dependents_check`, its inputs `DEPENDENTS_CHECK_MODE`,
  `DEPENDENTS_CHECK_ENGINE_FAMILY`, `DEPENDENTS_CHECK_ALLOWED` and
  `DEPENDENTS_CHECK_ACKNOWLEDGED`, and its result block's `op` is
  `dependents_check`. The block's other keys do not change.
- The validation op `clone_from_prod` is now `build_from_prod`, and the engine
  contract's `WarehouseAdapter.clone_empty_from_prod` is now
  `build_empty_from_prod`, in the port and in the postgres, trino and duckdb
  adapters. The op builds an empty table shaped like the production table and
  copies no rows. The three node ops now say where the empty table's columns
  come from: `build_from_sql`, `build_from_columns`, `build_from_prod`.
  **Breaking for adapter authors:** rename the method.

### Changed

- The validation runner refuses an unknown `VALIDATION_OP` before it reads any
  other input, with exit 2 and the message `unknown VALIDATION_OP '<op>'`. A
  caller that still sends `seed_preflight` or `clone_from_prod` gets that
  message, not a missing `DBT_TARGET_SCHEMA`.
- The template's Dockerfile and the README's engine examples build on the
  `v0.15.0` engine images, the first whose `pack` takes `--project`.

## [0.14.0] - 2026-11-21

**TL;DR**

- The runtime pins continuo-contracts 0.4.1. A Python contract may carry the
  ontology's binding properties (`entity`, `grain`, `fixed` and `filter` on the
  table, `property`, `local` and `aggregate` on a column). A binding of the
  wrong shape is refused, naming the file.
- `continuo-runtime validate --service <name> --ontology <file>` checks a
  service's contracts against the company's ontology file with the rules a
  release runs over one service, and refuses an ontology file that the
  library's own ontology rule rejects. `--service` alone refuses a contract
  that names another service.
- A node's hashes are the same with or without bindings. No node changes its
  `content_hash` by moving to 0.14.0.

**Upgrade**

1. Nothing is required. To move a service, build its image `FROM` the `v0.14.0`
   engine image; CI installs `continuo-python-runtime==0.14.0` from the `FROM`
   line.
2. Release a service on the `v0.14.0` image only to a continuo install that
   runs continuo-contracts 0.4.1 or later. `pack` records the library version
   in the bundle, and continuo refuses a bundle written by a newer library than
   its own. continuo accepts it from the first chart release whose CHANGELOG
   names continuo-contracts 0.4.1.
3. To check bindings in CI, see "Checking against the ontology" in the README.
   A company that does not use the ontology changes nothing.

Versions: runtime 0.14.0 (pins continuo-contracts 0.4.1), engine contract 0.10.0, postgres adapter 0.4.0, trino adapter 0.5.0, duckdb adapter 0.3.0.

### Added

- `continuo-runtime validate` takes `--service <name>` and `--ontology <file>`.
  With `--service`, a contract whose `service` property names another service is
  refused, as `pack` refuses it. `--ontology` needs `--service`: it checks every
  contract of the folder against the company's ontology file with the rules a
  release runs over one service. Each finding is logged as
  `<severity> [<rule>] <subject>: <message>`, at the level of its severity,
  followed by one INFO line that counts them, and the command exits 1 when any
  finding is an error. A service the ontology does not declare gets one
  information line and one warning for each contract that writes bindings, and
  exits 0. An ontology file that cannot be read, is not an ontology, or is one
  the library's `ontology` rule refuses (a thing owned by a domain the file does
  not declare, for example) gives one error line and exit 1, whatever the
  service; the line of a refused file points to
  `continuo-contracts ontology check`. Without the two flags `validate` is
  unchanged, and it prints nothing to stdout.

### Changed

- The runtime pins `continuo-contracts==0.4.1`. A Python contract may now carry
  the ontology's binding properties: `entity`, `grain`, `fixed` and `filter` on
  the table, `property`, `local` and `aggregate` on a column. The loader,
  `validate`, `pack` and the harness accept them, `pack` writes them into the
  bundle as the file has them, and a node's hashes are the same with or without
  them. A binding whose value has the wrong shape is refused with a `value`
  issue that names the file, by `validate`, `pack` and the harness at start,
  whatever the flags say.
- The README's engine examples and the template's `Dockerfile` build on the
  `v0.14.0` engine images, the first with `validate --service` and
  `validate --ontology`. The README says how a team adds the ontology check to
  its CI, with a copy of the company's ontology file kept in the team's own
  repository; the boundary-contract guide lists the bindings a contract may
  carry and points to the README for the check. The template's workflow is
  unchanged: a company without an ontology adds nothing.

## [0.13.0] - 2026-11-16

**TL;DR**

- The runtime reads ODCS contracts, through continuo-contracts 0.2.0: one
  `<table>.odcs.yaml` file per node. The `nodes:` format is no longer read.
- `continuo-runtime pack` replaces `merge`. It writes `odcs-bundle.json`, and
  the release kind is now `python-odcs`.
- `continuo-runtime packages` prints the packages of an image, and `pack`
  records them in the bundle.
- `validate` refuses a read query that names a table without its schema.
- A node converted to ODCS with the same values keeps its `content_hash`.

**Upgrade**

1. Rename each contract to `<table>.odcs.yaml` and write it in ODCS. The
   conversion guide is "Converting a contract file" in
   `docs/boundary-contract.md`.
2. Build your image `FROM` the `v0.13.0` engine image. CI installs
   `continuo-python-runtime==0.13.0` from the `FROM` line.
3. In CI, build and push the image, then run
   `continuo-runtime pack contracts/ --service <name> --repo-root . --image <pushed image> --out odcs-bundle.json`.
4. Upload `odcs-bundle.json` to
   `s3://<bucket>/<service>/<release_id>/odcs-bundle.json` and post the release
   with kind `python-odcs`. continuo accepts that kind from the first chart
   release whose CHANGELOG names it.

Versions: runtime 0.13.0 (pins continuo-contracts 0.2.0), engine contract 0.10.0, postgres adapter 0.4.0, trino adapter 0.5.0, duckdb adapter 0.3.0.

### Breaking

- The runtime reads only ODCS contracts, through continuo-contracts 0.2.0:
  one file per node, named `<table>.odcs.yaml`, or `<schema>.<table>.odcs.yaml`
  for two nodes of one service that share a table name. The `nodes:` format is
  no longer read, and any other `.yml` or `.yaml` file in the contracts folder
  is refused, with a message that points to the conversion table in
  `docs/boundary-contract.md`.
- `continuo-runtime merge` is gone. `continuo-runtime pack` replaces it and
  writes `odcs-bundle.json` where `merge` wrote `contract.yaml`.
- The release kind for these services is `python-odcs` (it was `python`), and
  the artifact a release carries is `odcs-bundle.json`.

### Added

- `continuo-runtime pack <contracts> --service <name> --repo-root <dir> --out <file>`
  writes `odcs-bundle.json`: each contract's text as written, the two hash
  parts the repository's files give (`source_hash` and `shared_code_hash`),
  the service, and the versions of the runtime and the library. It records the
  package list of the image the service runs, read with `--image <ref>` or
  taken from a file with `--image-packages` (give exactly one). It checks each
  contract against `--service`, lints every node's script and its in-repo
  import closure, and writes nothing unless every check passed.
- `continuo-runtime packages` prints every installed package of the
  environment as one JSON object of normalised name to version. Run in the
  service's image, it gives the list `pack` records.
- `validate` and the loader refuse a read query that names a table without its
  schema. The one exception is a reference to a CTE that is in scope where the
  name is used, so the body of `WITH orders AS (SELECT * FROM orders)` still has
  to name the schema of the table it reads. The CTEs of a `WITH RECURSIVE` list
  all see each other.
- A node of kind `python-model` is read as `python-node`, as the library reads
  it.

### Changed

- The runtime pins `continuo-contracts==0.2.0`, which adds `jsonschema` and
  needs Python 3.14, as the runtime already does.
- A node's hashes come from the library's node, read from its ODCS contract. A
  node converted to ODCS with the same values keeps its `content_hash`.
- The template ships `contracts/example.odcs.yaml` and
  `contracts/example_csv.odcs.yaml`, and its release workflow runs `pack` and
  submits the release with kind `python-odcs`.
- The template's `Dockerfile` and the engine examples in the README build on the
  `v0.13.0` engine images, the first with `pack` and `packages`, so a repository
  copied from the template runs the runtime its contracts and workflow need.
- The release check no longer asks for a version bump when only a package's
  `tests/` folder changed, because the wheel does not ship it.
- `hash` only hashes: the lint of a node's import closure and the refusal of a
  `sitecustomize.py` or `usercustomize.py` at the repository root run in
  `pack`, and the lint also runs in `lint`.
- Two contract files whose tables differ only in the case of their names are
  refused as one table.

## [0.12.0] - 2026-11-11

**TL;DR**

- Hashes now come from continuo-contracts 0.1.0, the library continuo uses.
  Every Python node's `content_hash` changes once, on its first release with
  this version.
- A node can list the files its script reads in `assets`, and the lint refuses
  five kinds of code the hash cannot see.
- The harness checks, when a node starts, that the image holds what the
  release hashed.
- The validation runner has two new read-only ops, `seed_preflight` and
  `probe_views`.
- Adapter authors: every adapter must now declare `drop_semantics`.

**Upgrade**

1. Build your domain image `FROM` the `v0.12.0` engine image and install
   `continuo-python-runtime==0.12.0` in CI. The template's "Pin the runtime to
   the image" step does this from the `FROM` line. A `Dockerfile.pip`
   repository replaces that step as the template README says.
2. Move each Python service with continuo's rebaseline release, not an
   ordinary one: its `content_hash` changes once.
3. `COPY` into the image every file a node lists in `assets`.
4. Bring-your-own adapter: declare `drop_semantics`. You may also implement
   `DependentsIntrospection` and run `DependentsConformance`.

Versions: runtime 0.12.0 (pins continuo-contracts 0.1.0), engine contract 0.10.0, postgres adapter 0.4.0, trino adapter 0.5.0, duckdb adapter 0.3.0.

### Added

- Every engine adapter declares `drop_semantics`, what dropping a table does
  to the objects that read it: `"cascade"` (they are destroyed) or
  `"late_binding"` (they survive and fail on their next read). The postgres
  adapter declares `cascade`, the trino and duckdb adapters `late_binding`.
  `StartupConformance` has a new case, `test_declares_a_drop_semantics`.
- `continuo_engine_contract.port` has an opt-in capability,
  `DependentsIntrospection`, with `Dependent` and `Dependents` and the
  vocabularies `DROP_SEMANTICS`, `COMPLETENESS` and `DEPENDENT_KINDS`. Its one
  method, `dependents(schema, table)`, lists every object a drop of the table
  would destroy or leave reading a missing table, and gives none for a missing
  table or schema. The conformance class `DependentsConformance` checks it,
  with an overridable `create_view` hook.
- `PostgresAdapter.dependents(schema, table)` lists, with `completeness="exact"`,
  every object a `DROP TABLE ... CASCADE` of the table destroys or changes: views
  and materialized views to any depth, SQL-standard functions and procedures,
  foreign keys and policies on other tables, rules, inheriting tables, tables
  with a column of the table's row type or of an array of it, the types built
  on the table (a domain, a range, a composite type) and what reads them, and
  what reads a partition of the table or a sequence of it (owned or identity).
  Each object is listed once, at its shallowest depth, and the walk follows at
  most 32 dependency levels. It reads `pg_depend`, so it sees what
  `information_schema.view_table_usage` misses, and finds the table
  case-insensitively. `TestPostgresDependents` plus a guard that snapshots the
  schemas around a rolled-back cascade check it. The adapter's README lists
  every kind.
- `TrinoAdapter.dependents(schema, table)` lists, with
  `completeness="best_effort"`, the views whose SQL reads the table. It reads
  `information_schema.views` of the adapter's catalog in one query and parses
  each definition with sqlglot: an unqualified name is in the view's own
  schema, a name without a catalog is in the adapter's, and a CTE of the same
  statement is not the table. A definition that does not parse is matched by
  the table's name as a whole identifier, with a WARNING naming the view. It
  misses dynamic SQL, views in other catalogs, and views that read the table
  only through another view. The adapter pins `sqlglot==30.23.0`, as the
  engine contract does, and `TestTrinoDependents` runs the conformance cases
  against Trino and the Iceberg REST catalog.
- The validation runner has two read-only ops, `seed_preflight` and `probe_views`
  (`VALIDATION_OP`), which need no `DBT_TARGET_SCHEMA`. `seed_preflight` lists the
  objects a reload of a seed's production table would destroy or leave reading
  a missing table, compares them with `SEED_PREFLIGHT_ALLOWED` and
  `SEED_PREFLIGHT_ACKNOWLEDGED`, and in `check` mode exits 1 with `reason`
  `unowned_dependents`, `engine_mismatch` or `warehouse_unreachable` when the
  reload must not run; `report` mode prints the same `reason` and exits 0.
  `probe_views` reads each view of `PROBE_VIEWS` with a zero-row `SELECT` and
  reports which no longer bind, without failing. Both print one result block
  with their own keys after `reason`; `result_block` takes them as a keyword-only
  `fields` mapping and refuses a key that shadows a standard one. The README
  section "Seed preflight and view probe" has the inputs, the block and the
  decision table.
- `continuo-runtime --version` prints `continuo-runtime <version>` to stdout and
  exits 0. The template's `release.yml` has a "Pin the runtime to the image"
  step that reads the version from the Dockerfile's
  `FROM ghcr.io/carolsimone/continuo-python-runtime-<engine>:vX.Y.Z` line
  (failing with an `::error::` when none matches), installs exactly that
  runtime, and fails when the version `uv tool list` reports differs, so CI hashes
  with the runtime the image runs.
- The harness checks, before it builds the adapter, that the image holds what
  the release hashed. When `CONTENT_HASH` is set it recomputes the node's
  `content_hash` from the files in the image, with the helpers `merge` uses,
  and a difference, or a hashed file missing from the image, fails the node
  with `ImageContractMismatch` (a `ContractError`) and exit 1. The message
  names both hashes, the three parts, the unit paths and the runtime version.
  An unset or empty `CONTENT_HASH` logs a warning and runs. The result block
  carries an optional `reason` key after `unique_id`
  (`image_contract_mismatch`); a block without one keeps its bytes, and
  `continuo_engine_contract.result.result_block` takes it as a keyword-only
  `reason`.
- `assets:` on a `python-node` or `python-api` node lists the repository files
  its script reads. `merge` folds their bytes into `shared_code_hash`, so
  editing one changes the node's `content_hash`, and writes `assets` on the
  wire entry when a node declares any. A missing path, a non-file or a path
  that resolves outside the repository fails `merge`; `python-csv` refuses the
  key. The image must `COPY` the files.
- `lint` and `merge` refuse code the content hash cannot see: `runpy`, a change
  to `sys.path`, a `sitecustomize` or `usercustomize` module, `compile()` and
  `types.FunctionType`, and `pickle.load`, `pickle.loads` and
  `pickle.Unpickler`. `merge` also refuses a `sitecustomize.py` or
  `usercustomize.py` at the repository root. A file a script reads belongs in
  `assets`.

### Changed

- **Breaking for adapter authors.** `WarehouseAdapter.drop_semantics` is a
  required declaration with no default: an adapter that does not set it cannot
  pass the new conformance case.
- A node's hashes come from continuo-contracts 0.1.0, the library
  continuo's topology-controller uses too, so CI and continuo compute the
  same values. `config_hash` hashes the node's code projection: `owner`,
  `description`, `criticality` and `schedule` no longer move a node's hash,
  a column type's spelling does not (`INT` and `INTEGER` hash alike), and a
  read's SQL is hashed as written, apart from LF line endings and the
  whitespace around it. `shared_code_hash` folds each import closure file
  with its repo-relative path, so two files that swap their contents change
  it. Every Python node's `content_hash` changes once, on the first release
  built with this version. The wire entry keeps its keys and the fold.
- A node whose `config` holds a value the hash cannot write (an integer
  beyond 2**53 - 1, NaN or an infinity, nesting deeper than 99 levels, a
  lone surrogate) fails `merge` with a `ContractError` naming the node.
- The package gate no longer counts `continuo-contracts` as a first-party
  distribution.

### Fixed

- A release's image build no longer fails when PyPI still serves an index
  page from before the upload. The engine images install their pins through
  `scripts/install_image_pins.py`, which retries an install while pip says a
  pinned version is not served yet (up to 10 minutes) and fails any other
  error at once. The v0.11.0 trino amd64 build hit this 40 s after the upload,
  although the runner's own probe had seen the new version. No package
  changes.

## [0.11.0] - 2026-11-04

**TL;DR**

- A failed python node's log now says why it failed.
- Every engine adapter waits up to about 10 s for a warehouse that refuses
  the first connections, as a new Kubernetes pod sees until the cluster's
  network policy admits it. That used to fail the attempt at once.
- The trino adapter now connects when it is created, so a wrong Trino
  password fails at start-up instead of at the first read.
- Adapter authors: `StartupConformance` is a new conformance class every
  adapter's integration suite runs.

**Upgrade**

1. Build your domain image `FROM` the `v0.11.0` engine image (or pin
   `continuo-python-runtime==0.11.0` and your adapter's new version).
2. Bring-your-own adapter: subclass `StartupConformance` in your integration
   suite and provide the `warehouse_address` and `adapter_from_env` fixtures.

Versions: runtime 0.11.0, engine contract 0.9.0, postgres adapter 0.3.2,
trino adapter 0.4.0, duckdb adapter 0.2.2.

### Fixed

- A failed python node's stored log names its failure. The harness logs every
  runtime error at ERROR on stderr, with the traceback of the exception it
  wraps, as well as printing it in the result block. Continuo cuts the result
  block out of the pod log before storing it, so a failure only printed there,
  such as `LoadError: adapter construction failed: … Connection refused`, was
  missing from the stored log.
- Every adapter's `from_env` waits out a warehouse that refuses connections
  for the first few seconds. A Job pod's first connection can be refused until
  the cluster's NetworkPolicy engine (k3s's kube-router rejects) has admitted
  the pod; that cost a task retry and a failed Job. A connection that no server
  answered (every address refused, had no route or sat on an unreachable
  network) is tried up to 5 times, 2 s apart, each retry logged. An
  authentication failure, a timeout on any address and every other failure are
  raised at once.
  - postgres: around `psycopg2.connect`.
  - duckdb: around the catalog attach.
  - trino: `from_env` now sends `SELECT 1`, since the trino DBAPI opens no
    connection until the first request. A refusal is retried only if it failed
    within 5 s: urllib3 reports only the last address it tried, so a slower
    one hides an address that timed out. A failed authentication now fails
    `from_env` (a harness `LoadError`) rather than the first read or write.

### Added

- `StartupConformance` in `continuo_engine_contract.testing.conformance`: every
  adapter's integration suite runs it. It puts the real engine behind a
  loopback port that refuses connections for 3 s (`LateOpeningPort`), then
  checks that `from_env` returns an adapter that answers `SELECT 1`. The new
  fixtures are `warehouse_address` and `adapter_from_env`.

### Changed

- The python-node env contract in `docs/boundary-contract.md` lists
  `TASK_ATTEMPT`, the 0-based number of the task's attempt, which the executor
  sets on every production Job. The harness does not read it; a node script
  may. Documentation only: no package changes.
- The engine images build on `python:3.14.8-slim` (was `3.14.2`), and
  `.python-version` and the `template/` Dockerfile follow.
- `pyarrow` is pinned at `26.0.0` (was `25.0.1`) in the runtime, the engine
  contract's `testing` extra and the three adapters, so they keep resolving
  together.
- Dependency pins move together across the workspace: `ruff` 0.17.1, `mypy`
  2.4.0, `boto3` 1.43.114, `sqlglot` 30.23.0 (runtime and engine contract),
  `trino` 0.340.0 and `psycopg2-binary` 2.9.13. `urllib3` moves to 2.8.0 in
  `uv.lock` (CVE-2026-97687, CVE-2026-97689).

## [0.10.0] - 2026-10-22

### Added

- Contracts may set `timeout_minutes` on any node: an integer from 1 to 10,080
  that is the node's task timeout. Other values are refused as a contract
  error naming the node. The merged wire entry carries the key only when set,
  and it is the one wire key outside `config_hash`: changing it alone leaves
  `config_hash` and `content_hash` unchanged. A node that does not set it has
  the wire entry it always had.

### Changed

- The "mode_type not allowed for kind" contract error now quotes the offending
  `mode_type` and `kind` (`repr`), matching the sibling "must be one of" error,
  so an empty or whitespace value is legible. Docstring fixes only alongside:
  the postgres `ensure_table` port-signature reference (0.6.0 → 0.8.0) and the
  `ensure_unique_key` message-order claim (pyarrow grouping order is not
  contractual).
- The trino adapter (0.3.1) and duckdb adapter (0.2.1) release with their
  `continuo-engine-contract` pin moved to 0.8.1; no behavior change.

## [0.9.0] - 2026-10-11

### Added

- Contracts may set `mode_type` — `replace` (the default), `append` or
  `upsert` — and, for `upsert` only, `primary_key`: a non-empty list of output
  columns, each spelled exactly as in `output_columns` and declared
  `nullable: false`, names unique case-insensitively, and none a
  floating-point (`DOUBLE PRECISION`) column — the warehouse collapses `0.0`
  and `-0.0`, so a float key is rejected at validation rather than failing at
  write time.
  `python-csv` nodes allow only `replace`. `continuo-runtime validate`, `merge`
  and `run` enforce these rules; the harness's write path for the new modes
  follows in a later entry.
- The merged wire entry carries `mode_type` when it is not `replace` and
  `primary_key` (authored order) for `upsert`; both are part of
  `config_hash`. Entries of nodes that do not set them, and their hashes, are
  unchanged.
- `continuo-engine-contract`: opt-in write capabilities on top of
  `WarehouseAdapter` — `TableIntrospection` (`table_columns`, returning
  `LiveColumn(name, nullable)`; `LookupError` for a missing table),
  `AppendCapable` (`append`) and `UpsertCapable` (`upsert`, which runs
  `ensure_unique_key` and then the engine's `_upsert`). `ensure_table` takes an
  optional keyword-only `primary_key`. `continuo_engine_contract.keys` holds
  `ensure_unique_key` and `DuplicateKeyError(ValueError)`.
- `continuo_engine_contract.testing.conformance`: a pytest conformance suite for the
  write capabilities (`IntrospectionConformance`, `AppendConformance`,
  `UpsertConformance`). Adapter integration suites subclass the reusable
  classes and run them against their real engine, providing `adapter` and
  `schema` fixtures. Install with `continuo-engine-contract[testing]`.
- `continuo-postgres-adapter`: `append` (batched inserts in one transaction),
  `upsert` (`INSERT ... ON CONFLICT (key) DO UPDATE`, `DO NOTHING` when every
  column is in the key) and `table_columns`; `ensure_table` declares an
  upsert key as the table's `PRIMARY KEY`. `load` now shares the insert path
  (no behavior change).
- `continuo-duckdb-adapter`: `append` (one transaction), `upsert` (`MERGE`
  from the registered Arrow data, one transaction) and `table_columns`.
  `ensure_table` accepts and ignores an upsert key: DuckLake has no
  constraints, so the key is guaranteed by the write path.
- `continuo-trino-adapter`: `append` and `upsert` through a stage table
  shaped like the target, then one `INSERT ... SELECT` or one `MERGE` — one
  Iceberg commit per write; the stage is dropped best-effort afterwards.
  `table_columns` reads `information_schema`. `ensure_table` accepts an
  upsert key (no constraint DDL) and rejects it with `format_version: 1`.
  `load` now shares the stage helpers (no behavior change).
- The harness writes each node with its `mode_type`: `load` for `replace`,
  `append`, or `upsert` with the node's `primary_key` (also passed to
  `ensure_table`). An adapter without the needed capability fails with
  `LoadError: <Adapter> does not support <mode>` before the script runs; an
  `upsert` whose rows repeat a key fails with `ConformError` and writes
  nothing. Before an `append` or `upsert` the live table's columns and
  nullability are compared with `output_columns`; any difference is a
  `LoadError` naming each one. See "Write modes" in the README.

### Changed

- The Python version is pinned in one place, `.python-version` (`3.14.2`), the
  single source of truth: the engine images' `Dockerfile`s pin the same exact
  patch (`python:3.14.2-slim`), and `requires-python`, mypy `python_version`,
  the trove classifiers and `setup-python` inputs track its major.minor. A new
  consistency guard (`tests/test_python_version_consistency.py`) scans every
  `pyproject.toml`, `Dockerfile*` and workflow and fails on any drift.
- `continuo-engine-contract` 0.7.3 -> 0.8.0 (the write capabilities above).
  The runtime and the three adapters pin it exactly, as do the engine images'
  `image-requirements-*.txt`.
- **Breaking for newly copied templates.** The `template/` release workflow
  calls continuo's public release API instead of an unauthenticated webhook:
  - `RELEASE_ENDPOINT` keeps its name but is now the origin of continuo's
    `auth.publicUrl` (`scheme://host[:port]`, no path), which is also the OIDC
    audience.
  - The repository must be bound to the service in continuo's
    `ciAuth.bindings`.
  - The first release of a service is an operator bootstrap; the workflow never
    sends `bootstrap`.

  The workflow checks the endpoint and does an authenticated read of
  `/api/v1/current-prod` before building, so a wrong URL, audience or missing
  binding fails early. It then submits to `<RELEASE_ENDPOINT>/api/v1/releases`
  with a fresh GitHub Actions OIDC token per call and polls
  `GET /api/v1/releases/{id}` for up to about 50 minutes (`timeout-minutes: 60`),
  failing on `rejected` and `superseded`. A newer push no longer cancels a run
  that is waiting for its release (`cancel-in-progress: false`). Workflows
  already copied from the template are untouched.

## [0.8.0] - 2026-10-01

Packages in this release: `continuo-python-runtime` 0.8.0 (no runtime code
change; the version carries the new image set), `continuo-duckdb-adapter` 0.1.0
(new), `continuo-engine-contract` 0.7.3, `continuo-postgres-adapter` 0.2.2 and
`continuo-trino-adapter` 0.2.1 (both unchanged). Images:
`continuo-python-runtime-{postgres,trino,duckdb}:v0.8.0`, each linux/amd64 and
linux/arm64.

### Added

- `continuo-duckdb-adapter` 0.1.0: a DuckDB engine adapter on a DuckLake
  (Postgres catalog, Parquet data on S3/MinIO) with the same behaviour as the
  postgres and trino adapters: validation DDL, `check_binds`, and the
  python-node `fetch` / `ensure_table` / `load`. Physical layout `config`
  accepts `partitioned_by` (identity, `bucket`, `year`/`month`/`day`/`hour`)
  and `sorted_by`; any other key is rejected. Configured with `DUCKDB_*`
  environment variables (catalog, data path, S3).
  The catalog password is kept out of the connection string (private libpq
  passfile) and redacted, with the S3 secret, from every engine error; a first
  attach of a fresh catalog from concurrent Jobs is retried; `check_binds` runs
  in a read-only transaction; `DUCKDB_TEMP_DIRECTORY` (set in the image) gives
  DuckDB a writable spill directory; the `aws` extension is baked for the
  credential-chain S3 path.
- `Dockerfile.duckdb` (engine image, DuckDB extensions baked in for offline,
  non-root start), the `tests/smoke/duckdb-stack` compose stack, and CI jobs
  that run the adapter's integration suite and the image smoke test against it.
- Verified releases on amd64 and arm64. A `v*` tag now runs one pipeline
  (`publish-pypi.yml`): the five packages are installed from the built
  `dist/` into a clean venv on native amd64 and arm64 runners, and every engine
  image is built from those same wheels and smoke-tested on both, all BEFORE the
  irreversible PyPI upload. The upload sends those same `dist/` files. Images
  are then built natively per architecture (no QEMU) from the published pins and
  pushed by digest only; each digest is pulled and smoke-tested (including the
  offline DuckDB extension check); only then are the two verified digests given
  the bare `vX.Y.Z` tag. A failed verify or promote fails the workflow, so no
  GitHub Release is created.
- `-test` tags are a real dress rehearsal: TestPyPI upload with a unique
  `<version>.dev<N>` per run, images built from TestPyPI (first-party packages
  only; third-party dependencies still come from PyPI), pushed under a `-test`
  tag. `workflow_dispatch` with `dry_run: true` runs the same graph and
  publishes, pushes and promotes nothing.
- `Dockerfile.*` accept `WHEEL_SOURCE=testpypi`; an unknown `WHEEL_SOURCE` now
  fails the build instead of silently installing from PyPI.
  `image-requirements-*.txt` also pin `continuo-engine-contract`.
- Pull requests that touch images run the package gate and the image smoke tests
  on arm64 as well as amd64, through the same reusable workflows
  (`verify-packages.yml`, `image-build.yml`, `image-smoke.yml`) the release uses.

### Changed

- `images.yml` is the pull-request path only; it no longer builds or pushes on a
  tag. The postgres image smoke runs against `tests/smoke/postgres-stack`
  instead of a job service container, so one workflow serves every engine.
- `release.yml` waits only for `publish-pypi.yml`, which now covers the images,
  and selects that tag's own run (a `-test` rehearsal on the same commit no
  longer shares its lookup).

### Fixed

- `scripts/check_version_bumps.py` no longer treats a `-test` rehearsal tag as
  the previous release. A package changed without a version bump could diff
  clean against a rehearsal tag, pass the guard, and ship old bytes through
  `skip-existing`.
- A tag with a differently-cased `-Test` is now a rehearsal in
  `publish-pypi.yml` as it already was in `release.yml`, never a real release.

## [0.7.0] - 2026-09-29

### Added

- `python-api` node kind: a script node with no declared reads. It may name a
  Kubernetes Secret with `secret_ref` (must match `continuo-api-*`), which
  continuo attaches to the node's pod as env vars. `secret_ref` is rejected on
  every other kind. Existing contracts and their content hashes are unchanged.

## [0.6.0] - 2026-09-28

### Breaking

- The script node kind is named `python-node` (the default when `kind` is
  omitted). A contract declaring `kind: python-model` is rejected at load.
  Re-running `continuo-runtime merge` changes every python node's
  `config_hash`, so each node is re-validated once on its next release.

### Changed

- Contract rules, hash inputs and run producers are looked up per kind from
  registries pinned to `KINDS`.

## [0.5.0] - 2026-09-09

### Added

- `check_binds` validation op: EXPLAINs a dbt test's compiled SQL against the
  candidate schema and creates nothing, so a test that names a dropped or
  renamed column fails. Reads the SQL from `CANDIDATE_SQL_URI`, like
  `build_from_sql`.

### Changed

- `continuo-postgres-adapter` and `continuo-trino-adapter` 0.2.0 → 0.2.1.

## [0.4.1] - 2026-08-25

### Added

- Bring-your-own engine adapters: `continuo-postgres-adapter` and
  `continuo-trino-adapter` are separate installable packages, so an install
  can supply its own engine adapter independently of the runtime.
- `scripts/check_version_bumps.py`: fails a release when a package's source
  changed since the last tag but its version did not.

### Changed

- Deterministic python-node container builds: pinned per-engine
  image-requirements and hashed template Dockerfiles.
- `continuo-engine-contract` 0.7.2 → 0.7.3.

## [0.4.0] - 2026-08-21

### Added

- `python-csv` node kind: a contract-only CSV loader (no user script) that
  materializes the declared table from the contract's CSV URI, with a
  validation header check.

### Changed

- `continuo-engine-contract` 0.7.1 → 0.7.2.

### Fixed

- `release.yml`'s github-release job now checks out the repository; without the
  checkout it could not read the tag's files.

## [0.3.1] - 2026-08-21

### Added

- Apache License 2.0, `CODE_OF_CONDUCT.md`, `DCO` with CI-enforced sign-off,
  `CONTRIBUTING.md`, `SECURITY.md`, and a gitleaks + Trivy security-scanning
  pipeline, ahead of open-sourcing this repository.
- `.github/workflows/release.yml`: creates a GitHub Release for a version tag
  once that tag's PyPI publish and both engine images finish successfully —
  the one place documenting "this tag = these packages + these images",
  since PyPI's release history says nothing about the ghcr.io images.

### Changed

- `continuo-engine-contract` 0.7.0 → 0.7.1: the published wheel now embeds
  `LICENSE`/`NOTICE` and declares license metadata, which the 0.7.0 wheel
  omitted. Every exact pin on it — root `pyproject.toml` and both adapters'
  — updated to match.

## [0.3.0] - 2026-08-20

### Added

- `continuo-engine-contract` is now vendored in this repository as a uv
  workspace member (renamed from `continuo-validation-contract`), replacing
  the external PyPI dependency of the same content.
- Ported the `validation-op` CLI path and its test suite in from
  continuo-validation.

### Removed

- The external `continuo-validation-contract` PyPI dependency, and every
  `continuo_validation_contract` reference across the codebase.

## [0.2.1] - 2026-08-10

### Changed

- Contract pin bumped to 0.6.0; `ensure_table` aligned with the port's
  `config` parameter.

### Fixed

- Swept the remaining `contract==0.4.0` pin sites; added a guard against
  future pin drift.

### Added

- CI publishes the runtime base images for both amd64 and arm64.

## [0.2.0] - 2026-08-08

### Added

- Three-part content hash, replacing the earlier single-hash formula.
- Physical-layout `config` on the node contract (partitioning, sort order,
  format).
- A static in-repo import-closure resolver, and a lint rule rejecting
  dynamic-import constructs.

### Changed

- Adopted continuo-validation-contract 0.4.0's type grammar and read gate.

### Fixed

- Closure resolver correctness and `sys.path` handling: index-name
  uniqueness under truncation, cyclic `config` detection, UTF-8-BOM
  decoding, unconditional `sys.path` repositioning.

## [0.1.0] - 2026-08-03

### Added

- Initial release: the runtime harness (`conform()`, `RunContext`, the
  closure resolver), the `continuo-runtime` CLI, and the Postgres/Trino
  engine adapters.
