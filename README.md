# Continuo Python Runtime

[![CI](https://github.com/carolsimone/continuo-python-runtime/actions/workflows/ci.yml/badge.svg)](https://github.com/carolsimone/continuo-python-runtime/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/carolsimone/continuo-python-runtime?label=release)](https://github.com/carolsimone/continuo-python-runtime/releases)

Runtime harness, contract tooling, and CI lint for Continuo python nodes.
This repo is what domain data teams (marketing, finance, …) template from to
ship a python node into Continuo: write an ODCS contract and a `run(ctx)`
script, push to `main`, and CI does the rest — lint, validate, build and push
the image, pack the contracts, upload the bundle and register the release with
Continuo.

## What this repo is

Five artifacts come out of this repository:

- **The `continuo-python-runtime` PyPI package** — the `continuo-runtime` CLI
  (`validate` / `pack` / `hash` / `packages` / `lint` / `run` /
  `validation-op`) and the harness library (`conform()`, `RunContext`, the
  error taxonomy) that domain repos install.
- **The `continuo-engine-contract` PyPI package** — the `WarehouseAdapter`
  port, the contract schema, the shared SQL/type/config guards, and the
  sentinel result-block format. Adapter authors outside this repo pin it.
- **The three engine-adapter PyPI packages** (`continuo-postgres-adapter`,
  `continuo-trino-adapter`, `continuo-duckdb-adapter`) — one `WarehouseAdapter` implementation per
  warehouse engine, each published independently under the same tag. A
  domain repo normally never installs these directly (the engine image
  already has the matching one baked in); they exist as standalone PyPI
  packages for the "build your own container" shape (see below) and for
  third-party adapter authors to reference.
- **Per-engine base images**, one per warehouse engine
  (`continuo-python-runtime-postgres`, `continuo-python-runtime-trino`,
  `continuo-python-runtime-duckdb`), that
  domain repos build `FROM`. Each image bakes in the runtime and a single
  `WarehouseAdapter` for that engine, and serves both roles that adapter has:
  the node harness (`ENTRYPOINT ["continuo-runtime"]`, `CMD ["run"]`) and the
  validation runner (`continuo-runtime validation-op`).
- **`template/`** — a copy-ready domain repo: `Dockerfile`, `contracts/`,
  `scripts/`, and the `release.yml` CI/CD workflow.

One `vX.Y.Z` git tag releases all of it: `publish-pypi.yml` builds all five
PyPI distributions into a single `dist/`, verifies them (and full engine
images built from them) on amd64 and arm64, and only then publishes them
together. It then builds all three engine images natively per architecture —
each installing its matching pinned adapter version from that same release —
pulls and smoke-tests the exact pushed digests, and finally gives the verified
amd64 + arm64 digests one multi-arch tag. See `CONTRIBUTING.md` (Releasing).

### What this repo owns

This repository owns the entire python-node surface: the engine contract, the three
engine adapters, the validation runner, and the node harness. There is no
separate validation-side port, adapter class, entry-point group or image: one
`WarehouseAdapter` per engine serves both the data plane (`fetch` /
`ensure_table` / `load`, plus the opt-in `table_columns` / `has_rows` / `append` / `upsert`
capabilities) and validation (`ensure_schema` / `drop_schema` /
`build_empty_from_sql` / `build_empty_from_columns` / `build_empty_from_prod` /
`check_binds`, plus the opt-in `query_columns`, `changes_in_place` and `relation_kind`), and one image
per engine runs both roles.

| Package (distribution name) | Module | Lives in | Role |
| --- | --- | --- | --- |
| `continuo-python-runtime` | `continuo_python_runtime` | this repo (root) | Harness (CLI, `conform()`, `RunContext`, error taxonomy) **and** the validation runner (`continuo-runtime validation-op`). Published to PyPI. |
| `continuo-engine-contract` | `continuo_engine_contract` | this repo, `contract/` | The `WarehouseAdapter` port, contract schema, the SQL/type/config guards adapters must run, and the result-block format. Published to PyPI. |
| `continuo-postgres-adapter` | `continuo_postgres_adapter` | this repo, `adapters/postgres/` | `PostgresAdapter` — one class, both roles. Published to PyPI. |
| `continuo-trino-adapter` | `continuo_trino_adapter` | this repo, `adapters/trino/` | `TrinoAdapter` — one class, both roles, for Trino/Iceberg. Published to PyPI. |
| `continuo-duckdb-adapter` | `continuo_duckdb_adapter` | this repo, `adapters/duckdb/` | `DuckDBAdapter` — one class, both roles, for DuckDB on a DuckLake (Postgres catalog, Parquet on S3). Published to PyPI. |

All five are uv workspace members (`[tool.uv.workspace]` in the root
`pyproject.toml`), so `uv sync --all-packages --all-groups` at the repo root
installs everything for local development.

**All five packages in the table above are published to PyPI**, under the
same `vX.Y.Z` tag. The three engine images then **install the matching pinned
adapter version from PyPI** — `Dockerfile.postgres` installs
`continuo-postgres-adapter==X.Y.Z`, `Dockerfile.trino` installs
`continuo-trino-adapter==X.Y.Z` and `Dockerfile.duckdb` installs
`continuo-duckdb-adapter==X.Y.Z` — rather than building it from this repo's
source tree, so each image still ships exactly one adapter and the runtime
still discovers it through the `continuo_engine.adapters` entry-point group
at run time. The image **name** (`continuo-python-runtime-<engine>`) and the
adapter's pip **distribution** name (`continuo-<engine>-adapter`) are two
different artifacts of the same adapter — same engine, same version, same
runtime behavior, different packaging; see "Build your own container" below
for a build shape that installs the pip package directly instead of `FROM`
the image. All five packages are still built, type-checked, and tested by CI
on every change.

### The result block is a frozen wire contract

`continuo_engine_contract.result` writes a sentinel-framed JSON block as the
last line of stdout, and Continuo's Go side parses it byte-for-byte
(`pkg/validationresult` in the `continuo` repository). That wire format — the
sentinel markers, the framing, and the field names inside the block — is
**frozen**. The additions are an optional `reason` key, written after
`unique_id` only when an outcome has a machine-readable code (for example
`image_contract_mismatch`), and the op's own keys that the `warehouse_check`, `tables_exist`,
`build_from_columns`, `check_seed`, `write_empty_sql`, `copy_if_exists`, `read_columns`, `dependents_check`,
`probe_views` and `drop_dependents` ops write after `reason`; a
block without either keeps its bytes,
and the sentinels, `schema_version` and the five standard keys do not change. Reuse
it; never change it from this side alone. A change here that
the Go parser has not been taught is a production outage, not a refactor.

## Quickstart for domain teams

1. Copy `template/` into a new repository.
2. Edit `template/.github/workflows/release.yml` and set `PROJECT` to the
   name of the project this repository releases.
3. Configure repository variables in GitHub (Settings → Secrets and
   variables → Actions): `REGISTRY` (your Docker registry), `BUCKET` (your
   S3 bucket for the contract bundle), `RELEASE_ENDPOINT` (the base
   URL of your continuo install, `scheme://host[:port]` with no path, the origin of continuo's
   `auth.publicUrl`). The
   workflow calls `<RELEASE_ENDPOINT>/api/v1/releases` with its GitHub Actions
   OIDC token, so the repository must be bound to your project in continuo's
   `ciAuth.bindings` (see [Releasing from CI](https://github.com/carolsimone/continuo/blob/main/deploy/README.md#releasing-from-ci-github-actions)),
   and an operator bootstraps the project's first release.
4. Configure repository secrets: `AWS_ACCESS_KEY_ID` and
   `AWS_SECRET_ACCESS_KEY` for the S3 upload. The template workflow pushes
   the built image to GHCR using the workflow's own `GITHUB_TOKEN` (granted
   `packages: write`) — no registry secret is needed for that. If you point
   `REGISTRY` at a different or private registry, add your own `docker
   login` step to `release.yml`.
5. Write one ODCS contract per node under `contracts/`, named
   `<table>.odcs.yaml` (see `template/contracts/example.odcs.yaml` and
   "Contract files" below), and a script under `scripts/` that implements
   `run(ctx)` (see `template/scripts/example.py`). A node that only needs to
   land a csv file needs no script at all — see
   `template/contracts/example_csv.odcs.yaml` and "Node kinds" below.
6. Push to `main`. The `release.yml` workflow lints the scripts, validates
   the contracts, builds and pushes the image, packs the contracts into
   `odcs-bundle.json`, uploads it to S3, and POSTs the release with
   `"kind": "python"`.

## Contract files

Each node has one contract: an ODCS v3.2.0 data contract in `contracts/`,
named after its table, `<table>.odcs.yaml`, or `<schema>.<table>.odcs.yaml`
when two nodes of one project share a table name. The `continuo-contracts`
library reads each file strictly (YAML 1.2 core, with no aliases, no duplicate
keys and one document per file) and checks it. `validate`, `pack`, `hash` and
the harness load the folder the same way; the harness skips the read-query
checks.

```yaml
apiVersion: v3.2.0
kind: DataContract
id: analytics.example          # <schema>.<table>, in lower case
name: example                  # the table
version: "0"                   # continuo numbers published versions itself; this value is ignored
description:
  purpose: Replace with your node
team:
  name: your-team              # the team that owns the node
customProperties:
  - {vendor: continuo, property: schedule, value: daily}
  - {vendor: continuo, property: criticality, value: SECONDARY}
  - {vendor: continuo, property: script, value: scripts/example.py}
  - vendor: continuo
    property: readQueries
    value:
      orders: select order_id, customer_id, amount from analytics.upstream_orders
      customers: select customer_id, name from analytics.upstream_customers
schema:
  - name: example
    physicalType: table
    properties:
      - {name: order_id, physicalType: INTEGER, required: true}
      - {name: customer_name, physicalType: "VARCHAR(64)"}
      - {name: amount, physicalType: "NUMERIC(10,2)", required: true}
```

- `id` is `<schema>.<table>` in lower case; `name` and the schema object's
  `name` are the table.
- `team.name` is the node's owner and `description.purpose` its description.
- continuo's own settings are `customProperties` items with
  `vendor: continuo`. Every node sets `schedule` and `criticality`
  (`REGULATORY`, `CORE` or `SECONDARY`); the node's kind decides the rest
  (see "Node kinds" below). An optional `project` names the node's project,
  and `pack` and `validate --project` refuse a contract whose `project` is not
  their `--project`.
- A contract may also bind its table and its columns to the company's ontology
  (see "Checking against the ontology" below).
- The contract has exactly one schema object, `physicalType: table`. Its
  `properties` are the table's columns, in order: each has a `name`, a
  `physicalType` (`BIGINT`, `INTEGER` or `INT`, `DOUBLE PRECISION`,
  `NUMERIC(p,s)` or `DECIMAL(p,s)`, `VARCHAR(n)`, `CHAR(n)`, `TEXT`,
  `TIMESTAMP`, `DATE` or `BOOLEAN`) and, for a column that never holds NULL,
  `required: true`.

`validate` refuses any other file in `contracts/` whose name ends in `.yml` or
`.yaml`, in any case, two files that declare the same table, and a folder with
no contract. `docs/boundary-contract.md` lists every field a contract may
carry, and how a contract in another format converts to ODCS.

### Read queries

`validate`, `pack` and `hash` hand every read query to a real SQL parser
(sqlglot, through `continuo_engine_contract.sql.ensure_single_read`). Each
query must be one `SELECT` (or `WITH`) statement, and every table it reads
must name its schema: `analytics.orders`, never `orders`. The one name that
goes without a schema is a reference to a CTE that is in scope where the name
is used, so in `WITH orders AS (SELECT * FROM orders) SELECT * FROM orders` the
`orders` inside the CTE is a table and must name its schema. continuo refuses,
when it resolves a release, a read query that names a table without its schema,
so CI refuses at least what the release refuses.

SQL a driver accepts but a parser refuses fails these checks, most often a
driver's bind placeholder such as psycopg2's `%(name)s`, which `ctx.read(name)`
could never fill. Engine-specific syntax (postgres `~`, `@>`, …) needs
`--dialect <engine>`, which a repo should pass anyway, since Continuo parses
and bind-checks every read in the install's own warehouse dialect:

```bash
continuo-runtime validate contracts/ --dialect postgres   # or trino, duckdb
```

The harness does not run these read checks again when a node starts, so a
read that passes here is not judged again under a different grammar in
production. See `docs/boundary-contract.md` §13.1.

### Checking against the ontology

A company that keeps an ontology file, the things its data is about and the
projects that own them, can have each contract bind its table and its columns
to it. The bindings are optional `continuo` properties: `entity`, `grain`,
`fixed` and `filter` on the schema object, and `property`, `local` and
`aggregate` on a column (`docs/boundary-contract.md` gives their values):

```yaml
schema:
  - name: example
    physicalType: table
    customProperties:
      - {vendor: continuo, property: entity, value: Order}
    properties:
      - name: order_id
        physicalType: INTEGER
        required: true
        customProperties:
          - {vendor: continuo, property: property, value: Order.order_id}
      - name: note
        physicalType: "VARCHAR(64)"
        customProperties:
          - {vendor: continuo, property: local, value: true}
```

If `Order` has a key part or a property named `order_id`, the check would bind
that column itself; the binding is written out for clarity.

A contract with bindings loads, validates, packs and runs like any other, and
its `content_hash` is the one it has without them. To check the bindings in your
CI, keep a copy of the company's ontology file in your own repository, for
example at `ontology/ontology.yaml`, and give `validate` the name of your
project and the path of that copy:

```bash
continuo-runtime validate contracts --project <name> --ontology ontology/ontology.yaml
```

Copy the file from the company's ontology repository, never from continuo, and
keep it outside `contracts/`, where `validate` refuses any other YAML file. The
copy is yours to keep current: when the ontology changes, you update it. A copy
that is behind the ontology can pass here and still be refused by the release,
which checks against the ontology the install runs. The library's dbt check,
`continuo-contracts dbt check`, takes the same file with `--ontology`.

`--project` alone refuses a contract whose `project` property names another
project. `--ontology` needs `--project`; without it `validate` exits 2. With
both, every contract is checked as a contract of that project by the rules of
`continuo-contracts` that need no other project: `contract`, `coverage`,
`quality` and `privacy`. The rules that read the whole estate (`access`,
`order` and `drift`) cannot run on one project's contracts and are not run
here. `validate` logs, on stderr and at the level of its severity (ERROR,
WARNING or INFO), one line for each finding,
`<severity> [<rule>] <subject>: <message>`, then one INFO line that counts them,
`<e> error(s), <w> warning(s), <i> info: <name>`. It exits 1 when any finding is
an error and 0 otherwise, and it prints nothing to stdout.

- When the ontology declares the project, each contract names exactly one of
  `entity` or `grain`, so a contract that names neither, or both, is an error.
  A column that carries no binding is a warning, unless its name is a key part
  or a property of the table's entity, in which case the check binds it itself.
- When the ontology does not declare the project, none of its contracts is
  checked: `validate` logs one INFO line, `not declared in the ontology: none
  of this project's contracts is checked`, and one WARNING for each contract
  that writes bindings, and exits 0.
- A file that cannot be read, is not UTF-8 text or is not an ontology is one
  ERROR line, `<file>: <reason>`, and exit 1. The reason of an invalid
  ontology is the library's, with the path to the first fault.
- A file that is an ontology but that the library's `ontology` rule refuses (a
  thing owned by a domain the file does not declare, a project of a domain it
  does not declare, a personal property no access rule names) is refused the
  same way, whatever the project, and no contract is checked against it: one
  ERROR line, `<file>: the ontology file has <n> error(s): run
  continuo-contracts ontology check <file>`, and exit 1. That command lists the
  errors. Findings of that rule that are not errors do not stop the check.

A company without an ontology adds nothing: without the two flags `validate`
runs the checks above and no others.

## Node kinds

The `kind` property (a `customProperties` item, not the contract's root
`kind: DataContract`) selects how the node produces its rows.
Every rule below (`extraColumns`, the columns, "Conform rules") applies to
every kind identically — `kind` only changes how the pre-conform table is
produced, never how it is checked or written.

- **`python-node`** (the default; the property may be left out) — a script
  node. It needs `script` and `readQueries`, a mapping of one or more named
  SQL queries, as described in "The script API" below.
- **`python-csv`** — a contract-only node: it has no script and reads no
  table. Its `csvSource` is the file's address, `s3://bucket/key` or an
  `https://` url (`http://` is refused by `validate`, not at run time).
  The harness fetches the file, parses it with RFC 4180 defaults, and feeds
  the result straight into `conform()` — the declared column types decide
  the warehouse schema, not whatever pyarrow infers from the csv. Because
  there is no script, `script`, `readQueries`, `secretRef` and `assets` are
  refused on this kind. The csv's header row must contain every declared
  column (checked again, independently, at release time before promotion);
  columns present in the header but not declared are governed by the same
  `extraColumns` policy as a script node's output — `raise` (default) fails
  the run, `warn` drops them and logs a warning. See
  `template/contracts/example_csv.odcs.yaml`.
- **`python-api`** — a script node that fetches its own data (typically over
  HTTP) and declares no `readQueries`. `ctx.read` has nothing to return. It
  may name one Kubernetes Secret with `secretRef: continuo-api-<name>`;
  continuo attaches that Secret to the node's pod, so each of its keys is an
  env var the script reads with `os.environ[...]`. The contract never holds a
  secret value or env var name; the Secret itself is created in the cluster
  by the operator.

### Files a script reads (`assets`)

A `python-node` or `python-api` script that reads a file from the repository
(a model, a lookup table, a JSON config) lists it in the `assets` property,
one path relative to the repository root per entry, written with forward
slashes and with no empty, `.` or `..` part:

```yaml
customProperties:
  - {vendor: continuo, property: script, value: scripts/scored_orders.py}
  - vendor: continuo
    property: assets
    value: [data/rates.json, models/scorer.bin]
```

`pack` reads each listed file and folds its bytes into `shared_code_hash`
under its path, so editing one changes the node's `content_hash` and starts a
validation. A path that is also an import of the script is one unit. `pack`
and `hash` fail with a `ContractError` for a path that is missing, is not a
file or resolves outside the repository, and `validate` refuses a path listed
twice. The image must `COPY` the files, because `assets` only tells the hash
about them. A `python-csv` node has no script, so `assets` is refused on it.

### Task timeout

Any node may set `timeoutMinutes` — an integer from 1 to 10,080 (one week) —
to declare how long its task may run before continuo gives up on it. A value
outside that range, or one that is not an integer, fails `validate`, `pack`
and `hash`. Like the owner (`team.name`), `schedule`, `criticality` and the
description, it is outside the code projection that `config_hash` hashes, so
changing it never changes the node's `content_hash`.

### Memory and CPU

Any node may ask for the memory and the CPU of its Jobs, in place of the size
continuo gives every Job of its kind:

```yaml
customProperties:
  - {vendor: continuo, property: memory, value: 8Gi}
  - {vendor: continuo, property: cpu, value: 2}
```

- `memory` is a whole number of `Mi` or `Gi`, from `64Mi` to `1024Gi`. The Job
  requests that memory and may use no more.
- `cpu` is a number of cores (`2`, `0.5`) or thousandths of a core (`500m`), from
  `50m` to 64 cores. The Job requests that CPU and may use more when the machine
  has some free.

Both are optional, and each is taken on its own. Any other value fails
`validate`, `pack` and `hash`. An admin of continuo sets the most a project may
ask for, and a release that asks for more is rejected. Like `timeoutMinutes`,
they never change the node's `content_hash`.

The first continuo release after 0.28.0 applies them.

## Write modes

The `modeType` property chooses how the harness writes a node's table on each
run:

| `modeType` | Each run | Rows from earlier runs |
| --- | --- | --- |
| `replace` (default) | builds a new table from the contract with this run's rows, and puts it in the place of the old one | gone |
| `append` | inserts this run's rows | kept |
| `upsert` | inserts rows with a new key, overwrites rows whose key exists | kept unless overwritten; never deleted |

```yaml
customProperties:
  - {vendor: continuo, property: kind, value: python-api}
  - {vendor: continuo, property: modeType, value: upsert}
schema:
  - name: fx_rates
    physicalType: table
    properties:
      - {name: rate_date, physicalType: DATE, required: true, primaryKey: true, primaryKeyPosition: 1}
      - {name: base, physicalType: "VARCHAR(3)", required: true, primaryKey: true, primaryKeyPosition: 2}
      - {name: quote, physicalType: "VARCHAR(3)", required: true, primaryKey: true, primaryKeyPosition: 3}
      - {name: rate, physicalType: "DECIMAL(12,6)"}
```

- `python-csv` nodes only `replace`.
- An `upsert` node needs a key: `primaryKey: true` on each key column. Each
  key column is `required: true` (a NULL key never matches) and is not
  `DOUBLE PRECISION`; a key of several columns numbers its columns with
  `primaryKeyPosition`, from 1. The key's names are unique
  case-insensitively. On a `replace` or `append` node a key only describes
  the table: the harness writes no key and the hash leaves it out. A
  Postgres `replace` table that wants uniqueness uses `indexes` with
  `unique: true` in its `config` property.
- Every write is atomic: all of the run's rows or none. An `append` or
  `upsert` run with zero rows writes nothing (a `replace` run with zero rows
  leaves an empty table).
- `append` is a plain insert: a run that committed but was reported failed
  and is retried stores its rows twice. `upsert` is idempotent.
- An `upsert` run whose own rows repeat a key fails with `ConformError` and
  writes nothing.
- Before an `append` or `upsert` the harness compares the live table with
  the contract's columns — names case-insensitively, nullability exactly; order and
  types are not compared — and fails with `LoadError` naming every missing
  column, unexpected column and nullability mismatch. So a contract that changes
  the columns, types or nullability of an `append` or `upsert` table needs the
  table changed too, or a new table with all its rows: a run never changes it. A
  new nullable column is no exception. A release check lists each column
  that differs (see
  [What a release changes in an incremental table](#what-a-release-changes-in-an-incremental-table)),
  and continuo warns of it. It does not compare the nullability.
- The installed engine must support the mode; all three shipped adapters do.
  A bring-your-own adapter declares `AppendCapable` / `UpsertCapable` from
  `continuo-engine-contract` (and can run its conformance suite); without them
  an `append`/`upsert` node fails with `LoadError: <Adapter> does not support
  <mode>` before its script runs.
- Engines: on Postgres the key is the table's `PRIMARY KEY`, created with the
  table; DuckLake and Trino/Iceberg have no constraints, so the key is
  guaranteed by the write path only. On Trino an `upsert` table needs Iceberg
  `format_version` 2 (the default).
- `full_refresh` stays refused for every python node: a rebuild would destroy
  an accumulating table.

### What a `replace` run does to the table

Every run ends with exactly the table the contract describes: its columns, types,
sizes, required columns and `config` layout are those of the empty table a release
check builds. So a changed contract takes effect on the node's next run, and the
table needs no new name. An `append` or `upsert` table is never built again.

The run builds the new table beside the old one, loads every row into it, then gives
it the name and drops the old table. A run that stops before that leaves the old
table and its views readable, and the next run removes what it left. Only on Trino can a
run be killed between the two renames of its swap: then no table has the name until the
next run, which puts the old one back first.

| | Postgres | Trino | DuckDB (DuckLake) |
| --- | --- | --- | --- |
| What a reader sees during a run | the old table, then the new one | the same, but for a moment between two renames a read fails because the table has no name | the old table, then the new one |
| A view on the table that is not an owned view (below) | **deleted**, and named in the log | stays and reads the new table; it fails if it names a column that is gone | the same as on Trino |
| Rights on the table | kept: owner, table and column rights, row-level security policies | the engine keeps none on the table itself | the engine keeps none on the table itself |

**On Postgres the next run of a `replace` node deletes every view made by hand on its
table.** The old table is dropped with `DROP TABLE ... CASCADE`, as dbt does, which
deletes every object that reads it: a view, a materialized view, a function or a
foreign key, in any schema and whoever owns it. What somebody added to the table itself
goes too: an index, a constraint, a trigger, a rule, a default, a comment, its place in a
publication. The run logs a WARNING with the kind, schema, name and owner of each object
it deletes. So make such a view a dbt model that runs after the node, which creates it
again, or create it again by hand after each run. A policy of another table that reads
this one is kept, and another table with a column of this table's row type loses only
that column.

The owned views, the ones the caller of the run manages, are created again from the SQL
it passes in the file `OWNED_VIEWS_PATH` names (see
[the env contract](docs/boundary-contract.md#python-node-env-contract-normative)), so
they show the new columns, a view on a view too. On Postgres they keep their owner and
rights, and on Trino their comment and security mode.

On Postgres the run fails, and the old table stays, when a right or a policy cannot be
kept: a policy or a column right that names a column the contract no longer has, for
example. Drop it, or keep the column. The node's login must own the table and those
views, or be a member of the role that does, and be allowed to create tables in the
schema.

## The script API

A node script is a Python file with exactly one required entry point:

```python
def run(ctx):
    ...
```

- `ctx` is a `RunContext` (`continuo_python_runtime.context.RunContext`).
  Its only method is `ctx.read(name)`, where `name` is one of the query
  names of the contract's `readQueries` — reading anything else raises
  `ReadError`. Each declared read is fetched once and
  memoized; `ctx.read(name)` returns a `pyarrow.Table`.
- `run(ctx)` can return anything Arrow-convertible: a `pyarrow.Table`
  as-is, a pandas `DataFrame` (converted via
  `pa.Table.from_pandas(..., preserve_index=False)`), or any object
  implementing the Arrow C stream protocol (`__arrow_c_stream__`) — for
  example a polars DataFrame. Returning anything else raises `ScriptError`.
- The dataframe library is your choice. No dataframe library is baked into
  the base image — the package's own runtime dependencies are `pyarrow`,
  `PyYAML`, `boto3`, `sqlglot`, `continuo-engine-contract`, `continuo-contracts` and, for
  [node telemetry](#node-telemetry), `opentelemetry-sdk` with its OTLP JSON file
  exporter. Add whatever you script
  against (pandas, polars, …) as a `RUN pip install` line in your own
  `Dockerfile`, on top of the base image. The base image runs as non-root
  (uid 65532), which pip cannot install under, so switch to root for the
  install and back afterward — `USER root`, then the `RUN pip install`
  line, then `USER 65532:65532` — since the executor's pod spec expects
  the image to end at uid 65532. See `template/Dockerfile` for the pattern.
- Scripts do not import warehouse drivers, write raw SQL literals, or call
  data-access methods directly — `continuo-runtime lint` rejects those:
  - forbidden driver imports (`psycopg2`/`sqlalchemy`/`trino`/etc.),
  - SQL string literals (in plain strings, f-strings, and `+` concatenation),
  - forbidden data-access calls (`execute`/`read_sql`/etc.), including ones
    reached via a `from ... import` alias (e.g. `from pandas import
    read_sql as rs` then calling `rs(...)`),
  - private/protected attribute access (`obj._x`) — except on `self`/`cls`,
    so a script's own class-private helpers (`self._helper()`) aren't
    flagged,
  - code the content hash cannot see. The hash folds the script and the files
    it imports, found by reading imports, so a node that runs anything else
    can change without its `content_hash` changing. Lint refuses `runpy`, a
    change to `sys.path` (`append`, `insert`, assignment, `del`, and
    `site.addsitedir`), a `sitecustomize` or `usercustomize` module (and a file
    of that name), `compile()` and `types.FunctionType`, and `pickle.load`,
    `pickle.loads` and `pickle.Unpickler`. `pack` applies the same rules to
    every file in a node's import closure, and refuses a `sitecustomize.py` or
    `usercustomize.py` at the repository root, which Python imports before the
    harness starts. A file a script reads, such as a model or a lookup table,
    belongs in the node's `assets`, where its bytes are hashed.

  The SQL-literal rule is best-effort: docstrings are exempt, but other
  prose may still occasionally match. The hard guarantees enforced by lint
  are the driver-import and data-access-call rules, together with the fact
  that `RunContext` only exposes `ctx.read()` — all warehouse access goes
  through it.
- Scripts may import shared in-repo helpers. Before executing a script the
  harness puts the repo root (`APP_ROOT`) and the script's own directory on
  `sys.path`, so both `import helpers` (a sibling of the script) and
  `from lib.shared import ...` (anywhere under the repo root) work, including
  from inside `run()`. Every helper a script reaches transitively is folded
  into `shared_code_hash`, so editing one re-fingerprints the node — but the
  hash does not put the file in the image: **`COPY` every directory your
  scripts import from in your `Dockerfile`**, or the release is valid and the
  node dies with `ModuleNotFoundError` on its first run. Because the repo root
  precedes the standard library on `sys.path`, avoid naming a top-level module
  after a stdlib one (`types.py`, `json.py`, `logging.py`, …).
- The harness — not the script — performs the write. It calls `conform()`
  on whatever `run()` returned and issues the only INSERT; the script never
  writes directly.

## Conform rules

`conform()` (`continuo_python_runtime/conform.py`) enforces the columns the
node's contract declares on the table `run()` returned, in this order:

| Check | Behavior |
| --- | --- |
| Duplicate columns | Any duplicate column name in the returned table always raises `ConformError`. |
| Extra columns | Governed by the contract's `extraColumns` policy: `raise` (default) fails the run; `warn` drops the undeclared column(s) and logs a warning. |
| Missing columns | Any declared column absent from the returned table always raises `ConformError`. |
| Column order | The table is reselected into the declared column order. |
| Strict cast | Each column is cast to its declared Arrow type with `safe=True`. Casts pyarrow's `safe=True` would silently accept but that are not value-lossless are rejected before the cast even runs: floating → decimal (rounds to scale), non-boolean → boolean (coerces truthiness), timestamp → date (drops time-of-day). Any other cast failure also raises `ConformError`. |
| Not-null | A column declared `required: true` that contains any null raises `ConformError`. |
| VARCHAR/CHAR length | A column declared `VARCHAR(n)`/`CHAR(n)` whose longest value exceeds `n` raises `ConformError`. |

## Error taxonomy

Every runtime failure is one of six `HarnessError` subclasses
(`continuo_python_runtime/errors.py`). The sentinel result block's message
is prefixed `<ErrorClass>: ` so failures can be triaged without parsing free
text. The harness also logs the same message at ERROR on stderr, with the
traceback of the exception it wraps (a driver error, the script's own
exception), so the stored log of a failed run names its failure: Continuo cuts
the result block out of the log before storing it.

| Class | Meaning | Typical fix target |
| --- | --- | --- |
| `ContractError` | Contract missing or invalid, node not found for `NODE_ID`, the declared script is missing/unreachable, or the file `OWNED_VIEWS_PATH` names cannot be read or is no array of views. | The contract file or its `script` path; for the views file, the caller that wrote it. |
| `ImageContractMismatch` (a `ContractError`) | The image does not hold the contract, script, imports or assets the release hashed: the `content_hash` in `CONTENT_HASH` differs from the one the image's files give, or a file the release hashed is missing from the image. The block also carries `"reason":"image_contract_mismatch"`. | Rebuild the image from the released commit, with CI and the image on the same runtime. |
| `ReadError` | `ctx.read()` was called with an undeclared name, or a declared read failed at the warehouse. | The contract's `readQueries`, or the upstream query/warehouse access. |
| `ScriptError` | `run()` raised, has no callable `run`, or returned a value that isn't Arrow-convertible. | The node script. |
| `ConformError` | Structural mismatch (extra/missing/duplicate columns), a strict-cast failure, a not-null violation, a VARCHAR/CHAR overflow, or an `upsert` run whose rows repeat a primary key. | The script's output shape, or the contract's columns. |
| `LoadError` | Adapter construction failed, the installed engine does not support the node's `modeType`, the live table's shape differs from the contract's columns (append/upsert), or the DDL/INSERT failed at the warehouse during the write. | Warehouse connectivity/permissions, the engine image, or the target table. |

## Node telemetry

When continuo collects node telemetry it names a folder in
`CONTINUO_NODE_TELEMETRY_FOLDER`, and `continuo-runtime run` writes into the
file `python-runtime-spans.jsonl` there what the run did and when. Without the
variable, or with an empty one, the run writes nothing and never imports
OpenTelemetry. A `validation-op` writes no telemetry.

The file holds [OTLP JSON](https://opentelemetry.io/docs/specs/otel/protocol/file-exporter/)
lines, one OpenTelemetry span per line, each written the moment it ends, so a
run that is killed leaves every query it sent:

| Span | When | Attributes |
| --- | --- | --- |
| `query sent` | No length: the moment a query is sent. One per query, before the query's own span. | `continuo.query.kind` (the kind), `db.collection.name` (as below) |
| `<kind> <table>`, or `<kind>` when the table is unknown | One per query the engine adapter sends, from the moment it is sent until its last row is back. It covers the whole run: connecting, the script's reads, the DDL and the write. | `db.system.name` (`postgresql`, `trino` or `duckdb`), `db.operation.name` (the kind: `SELECT`, `INSERT`, `CREATE`, …), `db.collection.name` (`schema.table`, when the runtime knows it), `db.response.returned_rows` (rows returned or written, when the engine reports them) |
| `node code starts` | No length: the moment the node's code starts. For a script that is the call of `run(ctx)`, after the script was imported; for a `python-csv` node, the read of its CSV file. | none |

- The two spans of a query share a trace id, which no other query has. A query
  with a `query sent` and no span of its own still waited when the run ended, or
  the run could not write the span. The same is left by a process the script
  forked that ended while its query waited.
- **No SQL text** is in any span, and no error message either: a failed query
  has the status `ERROR` and nothing more.
- A read query has no table name in its span, because it may join many tables.
  On Trino, a statement on the private stage of a write carries the name of the
  table being written.
- The file is the runtime's own. A script that uses OpenTelemetry keeps the
  global tracer and the `OTEL_*` settings for itself: no valid setting (not
  `OTEL_SDK_DISABLED`, not a sampler) changes these spans, and these spans never
  reach the script's exporter.
- Telemetry never fails a node. When a run cannot write it, the run logs a
  warning and goes on without it. That happens when the folder is missing or
  read-only, when `OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT` holds a value other than a
  non-negative integer (OpenTelemetry then cannot be imported), and when the image
  replaced the `opentelemetry-sdk` version the runtime pins with one the runtime
  cannot work with.

## Engine selection

A domain repo picks its warehouse engine by which base image it builds
`FROM`:

```dockerfile
FROM ghcr.io/carolsimone/continuo-python-runtime-postgres:v0.30.0
# or
FROM ghcr.io/carolsimone/continuo-python-runtime-trino:v0.30.0
# or
FROM ghcr.io/carolsimone/continuo-python-runtime-duckdb:v0.30.0
```

The engine is part of the image **name**; the tag is the bare version, so
Continuo's Helm chart can pin an image as `<name>:vX.Y.Z@sha256:<digest>`.

Each image bakes in exactly one `WarehouseAdapter` for that engine — the
pinned PyPI version of the `continuo-postgres-adapter`,
`continuo-trino-adapter` or `continuo-duckdb-adapter` package built from this
repo's `adapters/postgres/`, `adapters/trino/` or `adapters/duckdb/` source
(see the table above) — registered under the
`continuo_engine.adapters` entry-point group (entry names `postgres` /
`trino` / `duckdb`). The runtime discovers it via `discover_adapter()` at run time, so a
single image serves every node in the project and the release-time
validation Job for it. The executor injects the warehouse connection as
environment variables (engine-native, e.g.
`POSTGRES_HOST`/`POSTGRES_DB`/`POSTGRES_USER`) plus the node-selection
environment (`NODE_ID`, `TABLE_NAME`, `TARGET_SCHEMA`) that
`continuo-runtime run` reads to pick the node. `CONTRACT_DIR`, the folder of
the image's `*.odcs.yaml` contracts (`/app/contracts` by default), and
`APP_ROOT`, the repository root a node's `script` path is resolved against,
are optional, and so are `CONTINUO_NODE_TELEMETRY_FOLDER` (see
[Node telemetry](#node-telemetry)) and `OWNED_VIEWS_PATH` (see
[What a `replace` run does to the table](#what-a-replace-run-does-to-the-table)).

### Build your own container

A domain repo does not have to build `FROM` the published engine image.
`template/` ships two Dockerfiles for the two build shapes (see
`template/README.md` § "Choosing a base" for the full comparison):

- **Shape 1 — `template/Dockerfile`** — `FROM` the published engine image
  (`continuo-python-runtime-<engine>`), as shown above. Simplest; the image
  already has the runtime and adapter installed and pinned.
- **Shape 2 — `template/Dockerfile.pip`** — your own base image, installing
  `continuo-python-runtime` and one `continuo-<engine>-adapter` from PyPI
  via a hash-locked `requirements.lock` (`template/requirements.lock`). Use
  this when you must control the base image yourself.

Both shapes end up running the same runtime and the same adapter version;
which one you pick only changes who controls the base OS layer underneath
them.

## Candidate schemas and the warehouse check

### Only candidate schemas

`continuo-runtime validation-op` creates, drops and builds only in a candidate
schema. Every op that takes `DBT_TARGET_SCHEMA` (`ensure_schema`, `drop_schema`,
`build_from_sql`, `build_from_prod`, `build_from_columns`, `check_binds`, which
creates the schema before its EXPLAIN, `check_seed`, which reads a seed's
table there and writes nothing, and the three
[steps around a team's own dbt](#the-steps-around-a-teams-own-dbt)) refuses any other name, with exit 2 and an
`error` block, before it reads any other input or looks for an adapter. A
candidate schema's name is `_candidate_` followed by one or more ASCII letters,
digits or underscores, the names continuo gives the schemas of a release check:

| `DBT_TARGET_SCHEMA` | Result |
|---|---|
| `_candidate_r42`, `_candidate_rel_1` | the op runs |
| `analytics` | refused: `DBT_TARGET_SCHEMA 'analytics' is not a candidate schema: ...` |
| `_candidate_`, `_CANDIDATE_r42`, `_candidate_r-42`, `_candidate_r42; DROP SCHEMA analytics` | refused |

So a request can never make the runner drop or build in a production schema.

### The check runs the team's own SQL

A release check runs the text a team wrote, so it gives the result production
gives. In a model's, snapshot's or test's compiled SQL, and in each read query of
a Python node, only the schema of each table on `CANDIDATE_TABLES` is replaced by
the candidate schema, where the SQL writes it. Every other character stays.

| The team's SQL, with `analytics.orders` on the list | What the check runs |
|---|---|
| `select now() from analytics.orders o -- all` | `select now() from "_candidate_r42".orders o -- all` |
| `select "db"."analytics"."orders".id from "db"."analytics"."orders"` | `select "db"."_candidate_r42"."orders".id from "db"."_candidate_r42"."orders"` |
| `select * from 'analytics'.orders` | refused with exit 2: `cannot read analytics.orders from the candidate schema: ...` |

- A column written with its table is replaced too, when its query, or one around it,
  reads that table without an alias. An alias hides the table's name, so
  `analytics.orders.id` is then a field of a relation named `analytics`.
- A name with no schema and a table of the engine's own (`information_schema`,
  Trino's `system` catalog) are never replaced.
- A listed table whose schema's name is not found in the text is refused, and the
  message names the table. The check never reads it from production instead.
- **Limit:** in a few forms the check still reads production's table, so it does not
  see a column that the release removes there. On Trino: a table given to a table
  function, `table(analytics.orders)`, and a table's metadata,
  `analytics."orders$snapshots"`. On DuckDB: a table named in a string,
  `query_table('analytics.orders')`.
- **Limit on DuckDB:** a column with no name is named after its expression, so
  `max(analytics.orders.id)` has the candidate schema in its name. The
  [comparison with production's table](#what-a-release-changes-in-an-incremental-table)
  knows that.

A `;` at the end of the SQL ends as it does in production, but for a model that
the runtime builds itself:

| Where | What happens |
|---|---|
| a dbt model or snapshot that the team's dbt builds | `write_empty_sql` puts the `;` at the end of its own query, and dbt decides: a table fails, a view on Trino is built |
| a model that the runtime builds itself (`build_from_sql`) | accepted, and the table is built without it: the runtime does not know what the project's own statement does with it |
| a dbt test (`check_binds`) | refused with exit 2, because dbt cannot run it on any engine |
| a read query of a Python node | accepted on Postgres and DuckDB, refused by Trino |

SQL with a comment after the `;` is refused: it counts as two statements.

### A login that may only create tables

Each node op ensures its candidate schema before it builds, and finds a schema
that is already there without creating it. So a login that may create tables in
the candidate schema but no schema in the database, such as the verify login
continuo gives a fix's code, runs every node op once the release check has
created the schema; it fails only on a missing schema. The Postgres adapter
looks the schema up first, since Postgres checks the right to create schemas
before it looks for the schema; the Trino adapter goes on when Trino refuses
`CREATE SCHEMA` for a schema that is there.
`build_from_prod` still reads its shape from `PROD_SCHEMA`; it builds in the
candidate schema. The ops on a seed's dependents take no candidate schema (see
below). `dependents_check` and `probe_views` only read; `drop_dependents` is the
one op that drops in a production schema, and only what a seed's full refresh leaves
behind: an object its request names and the warehouse lists as reading the
seed, the outside views an operator acknowledged. Any other object its request
names is skipped, never dropped.

### `warehouse_check`

`VALIDATION_OP=warehouse_check` proves that a pod reaches the warehouse with the
login it was given: it connects through the image's adapter and runs `SELECT 1`,
and creates, changes and reads nothing else. It needs no `DBT_TARGET_SCHEMA`;
its only inputs are the adapter's own variables (`POSTGRES_*`, `TRINO_*`, ...)
and an optional `NODE_ID` (the block's `unique_id`, default `warehouse_check`).
A worker's warehouse start-up check runs it in a short probe Job.

The block has `op` (`warehouse_check`) and `engine` (the adapter's, empty when
none was found).

| Situation | `reason` | exit | `message` |
|---|---|---|---|
| the warehouse answered | none | 0 | empty |
| the connection failed | `warehouse_unreachable` | 1 | `cannot connect to the warehouse (engine 'postgres'): <the driver's first line>` |
| the query failed | `warehouse_unreachable` | 1 | `the warehouse did not answer a trivial query (engine 'trino'): <the driver's first line>` |
| no adapter, missing adapter env, an unexpected error | none | 2 | what is missing, or `unexpected error: ...` |

### `tables_exist`

`VALIDATION_OP=tables_exist` answers, for each table of `TABLES`, whether the
warehouse holds it, as the login of the pod sees it, and creates, changes and
reads no row. continuo's release check runs it with the login of the project that
owns the tables, before it plans which tables it builds from their production
shape and which from their code. It needs no `DBT_TARGET_SCHEMA`.

`TABLES` is a JSON array of `"<schema>.<name>"`, split on the first dot, each
asked about once, in order; `NODE_ID` is optional (the block's `unique_id`,
default `tables_exist`). Each table is looked up with the adapter's
`table_columns`: a `LookupError` means it is not there, and a view or a
materialized view counts as a table. A table the login has no right to see is not there for it. The block has
`op` (`tables_exist`) and `tables`, a list of `{schema, name, present}` in the
order given.

| Situation | `reason` | exit | `message` |
|---|---|---|---|
| every table answered | none | 0 | empty, or `<n> of <total> tables are not there: <names>` |
| the connection failed | `warehouse_unreachable` | 1 | `warehouse_unreachable: <the driver's first line>` |
| a lookup failed for another reason than a missing table | `lookup_failed` | 1 | `could not look up <schema>.<name>: <the driver's first line>` |
| a missing or malformed `TABLES`, no adapter, an adapter with no `table_columns`, missing adapter env, an unexpected error | none | 2 | what is wrong, or `unexpected error: ...` |

An exit of 1 or 2 lists no table, since a part of the answer would read as an
answer.

### `check_seed`

`VALIDATION_OP=check_seed` is a changed seed's validation Job in continuo's
release check, which runs with the login of the seed's project. The check's seed
build has created the seed's candidate table, `DBT_TARGET_SCHEMA`.`TABLE_NAME`,
with production's types and no rows, so no engine ever sees the seed's values.
The op creates, changes and writes nothing:

1. It reads the seed check file at `SEED_CHECK_PATH`, which the release's compile
   wrote and the worker staged: a JSON object of `version` (`1`), `csv` (the
   seed's CSV text), `delimiter` (one character) and `column_types` (the seed's
   declared types, by CSV column, from its `column_types` in the manifest).
   A seed of a project the release check did not compile has none, and
   `SEED_CHECK_PATH` is unset: the op then only confirms that its table is
   empty.
2. It confirms that the table holds no row (`has_rows`). Every project's login may
   read every candidate schema, so a row there could be read by a project that
   may not read the seed in production; a table that holds one fails the op,
   naming the seed, whatever put it there (a project's own `load_csv_rows`
   macro, a post-hook of the seed or its seed command).
3. It reads the table's column types (`table_columns`) and checks every CSV value
   against them: the engine's own type of a column decides the value's kind and
   bounds, so a name that means another size on another engine (`integer` is
   BigQuery's `INT64`) is never read with the wrong one, and the declared type
   adds the bounds the engine's type name can lose: a string's length (DuckDB
   ignores `varchar(n)`, Iceberg has none) and a declared `real`'s 4-byte range
   (DuckDB names its 4-byte float `FLOAT`, Snowflake its 8-byte one). A column the table does not report
   is checked against its declared type.

The CSV is read as dbt reads a seed: UTF-8 with a leading byte order mark
dropped, the first row the header, the seed's delimiter, and a cell that is
empty, blank or `null` in any case a NULL, which every type takes. A table column is matched to a CSV column
by its exact name, else by its name in lower case. The rules are the same for
every engine: they read the type names engine-neutrally (Postgres's
`character varying(3)`, Trino's `varchar(3)`, DuckDB's `VARCHAR(3)`, and the
names Snowflake, BigQuery and Redshift use), so an adapter reports its engine's
own names and adds no rule.

| Type | A value is refused when |
|---|---|
| a string with a length (`varchar(n)`, `char(n)`, `string(n)`) | it is longer than `n` characters |
| an integer (`smallint`, `integer`, `bigint`, `tinyint`, `hugeint` and the unsigned ones) | it is not written as ASCII digits (with a sign and blanks around it), or it is out of the type's range |
| `decimal(p,s)` and its spellings | it is not a number, or rounded to `s` places it has more than `p - s` digits before the point |
| a floating point type (`real`, `double precision`, `float64`, ...) | it is not a number or out of the type's range; a declared `real` keeps its 4-byte range whatever float the engine reports |
| `boolean` | it is none of `t`, `true`, `y`, `yes`, `on`, `1`, `f`, `false`, `n`, `no`, `off`, `0`, in any case |
| `date` | it is not written `YYYY-MM-DD` (a time after it is allowed), or names no real day |
| a timestamp (`timestamp`, `timestamp with time zone`, `datetime`, `timestamp_ntz`, ...) | it is not written `YYYY-MM-DD`, optionally followed by a space or `T`, a time `hh:mm`, `hh:mm:ss` or `hh:mm:ss.f`, and a zone `Z` or `+hh`, `+hhmm`, `+hh:mm` |
| `time` | it is not written `hh:mm`, `hh:mm:ss` or `hh:mm:ss.f`, with an optional zone |

A value of a declared column reaches the engine as text, so the rules take the
standard form of its type, which every engine reads; a looser form one engine
alone takes (Postgres's month-first date, a string whose extra length is
trailing blanks) is refused. A column the seed does not declare has the type
dbt chose from its values, and dbt reads those values itself (a number may hold
`,` group separators), so only a bound refuses one: a length, a precision, a
range. A type no rule knows (`json`, `uuid`, an array, a string without a
length) is not checked.

The block has `op` (`check_seed`) and `refused`, how many values do not fit.

| Situation | `reason` | exit | `message` |
|---|---|---|---|
| the table is empty and every value fits | none | 0 | empty |
| the connection failed | `warehouse_unreachable` | 1 | `warehouse_unreachable: <the driver's first line>` |
| the table does not exist | `seed_table_missing` | 1 | `seed <NODE_ID>: its candidate table <schema>.<table> does not exist, so its seed build did not create it` |
| the table holds a row | `seed_table_not_empty` | 1 | `seed <NODE_ID>: its candidate table <schema>.<table> holds rows, and a release check keeps every candidate table empty; ...` |
| a lookup failed for another reason | `lookup_failed` | 1 | `could not look up <schema>.<table>: <the driver's first line>` |
| a value does not fit | `seed_value_refused` | 1 | `seed <NODE_ID>: <n> values do not fit their column's type; the first: column <c>, line <l>: '<value>' <why>` (`a value does not fit its column's type: ...` for one); it names one value only, since it stays in the release's result after the check |
| a missing or malformed input or seed check file, no adapter, an adapter that is not a `TableIntrospection`, missing adapter env, an unexpected error | none | 2 | what is wrong, or `unexpected error: ...` |

A line is the CSV's line where the value's row starts, the header being line 1.
`DBT_TARGET_SCHEMA` must name a candidate schema, as for every validation op.

### The steps around a team's own dbt

In continuo's release check the team's own dbt, in the team's own image, builds
each changed dbt model and snapshot in the candidate schema, with no row, from
the SQL that was compiled against production. Three ops run around it in the
same Job. Each needs `DBT_TARGET_SCHEMA`, a candidate schema, and the two that
sign in also `TABLE_NAME`, the node's table. `NODE_ID` is the block's `unique_id`,
by default `<DBT_TARGET_SCHEMA>.<TABLE_NAME>`; set it for `write_empty_sql`, which
needs no `TABLE_NAME`.

| Op | Login | What it does |
|---|---|---|
| `write_empty_sql` | none | Reads the compiled SQL at `CANDIDATE_SQL_PATH`, reads each table of `CANDIDATE_TABLES` from the candidate schema, as `build_from_sql` does, puts the query inside `select * from (...) where 1 = 0`, with a `;` that ends the SQL at the end of that query, and writes it to `EMPTY_SQL_PATH`, readable by every user |
| `copy_if_exists` | yes | Creates the table empty in the candidate schema with the columns of `PROD_SCHEMA`.`TABLE_NAME` when the login sees that table, and nothing when it does not: a table the login holds no right on counts as missing. dbt never creates a snapshot's table again, so a snapshot starts from this copy |
| `read_columns` | yes | Reports the columns of the table, view or materialized view dbt built, in the engine's own type names. Given `EMPTY_SQL_PATH`, the file `write_empty_sql` wrote, it also compares them with the columns that SQL gives. Given `PROD_SCHEMA`, it also compares them with [production's table](#what-a-release-changes-in-an-incremental-table) |

`write_empty_sql` never connects: it takes the engine from the adapter the image
installs. The outer query is there for the tables the release check did not
build, a source above all: the SQL still reads those where they are, and dbt
would load their rows. Like every op that takes a node's SQL, it refuses
anything but one read query.

dbt creates the table of a model with an enforced dbt contract with the types it
declares, and loads the rows of the model's SQL into it. The check loads no row,
so a value that is too large would first show in a production run. `read_columns`
finds such a column by its size, the same way on every engine:

| The SQL gives | The dbt contract allows | Result |
|---|---|---|
| a larger size: `varchar(50)`, `decimal(12,2)` | `varchar(10)`, `decimal(5,2)` | fails |
| a text with no size, as `upper(code)` gives on Postgres | `varchar(10)` | warning |
| a number with no size, or with 38 digits or more, as a `sum()` of decimals gives | `decimal(12,2)` | warning |
| the same number | `decimal(38,2)` | passes |
| a number with more decimals: `decimal(14,4)`, as `amount * 0.19` gives on Trino | `decimal(12,2)` | warning: each value is rounded |
| a wider integer or float: `integer`, `double precision` | `smallint`, `real` | warning |
| an equal or smaller size: `varchar(2)` | `varchar(10)` | passes |

A number's size is in its digits before the point, then in its decimals. So
`decimal(12,2)`, with ten digits before the point, is too large for
`decimal(12,4)`, which has eight. `decimal(14,4)` has ten too, so `decimal(12,2)`
only rounds it. The very largest values fail even so, because rounding gives them
one more digit: 9999999999.9999 becomes 10000000000.00.

dbt refuses most differences of type itself, before this comparison: a text in a
number, and on Trino and DuckDB every other width of an integer or a float. On
Postgres it takes the two widths of the table. On DuckDB it also refuses every other
size of a number, a smaller one too, so there a team casts the column in its SQL.

Give `EMPTY_SQL_PATH` for a dbt model alone. A model's view, and its table with no
enforced dbt contract, have the SQL's own types, so nothing differs there. A
snapshot's table has production's columns, from no dbt contract. A table format
that keeps no text size, as Iceberg and DuckLake do, leaves only number sizes to
compare. Two types of different kinds are not compared, and neither is a date, a
time, a boolean, an array or a row.

`read_columns` reads the SQL's columns in a session of its own, after dbt built the
model from the same SQL. SQL that only dbt's own session can read is not compared,
and the log says why. That is SQL which needs a `sql_header`, the profile's
`search_path`, a database the profile attaches, or a file of the project. The op
fails when the warehouse gives no answer about the SQL, as after a lost connection
or a timeout. An adapter that is no `TypeComparison` compares nothing, and the log
says so.

One kind of SQL can get a wrong answer: it names a table without its schema, and the
two sessions find a table of that name in different schemas. The op then compares the
sizes of the table its own session finds. `ref()` and `source()` always write the schema.

The block has `op`, and `copied` (`copy_if_exists`: whether it copied a
table) or `columns`, `warnings` and `column_changes` (`read_columns`: a list of
`{name, data_type, nullable}`, a list of sentences, and the
[differences from production's table](#what-a-release-changes-in-an-incremental-table)). Each sentence names the
column, both types and what to do, such as `orders.total: the SQL gives a number
with no size, the contract allows decimal(12,2). Write decimal(38,2) in the
contract.` A list has 10 lines at most. For more columns, the last line only names
the others, up to 50 of them: `orders: 3 more columns like these: tax, fee, tip`.
The log has the sentence of each. `columns` is empty when the list, with
`column_changes`, would take more than 64 KiB, which a table with 500 to 1,100
columns reaches when none of them changes, by the length of their names. The log
then says so. continuo's worker drops a whole block over 96 KiB, and its `warnings`
with it.

| Situation | `reason` | exit | `message` |
|---|---|---|---|
| the op did its work, or `copy_if_exists` found nothing to copy | none | 0 | empty |
| the connection failed | `warehouse_unreachable` | 1 | `warehouse_unreachable: <the driver's first line>` |
| a lookup failed for another reason than a missing table | none | 1 | `could not look up <schema>.<table>: <the driver's first line>` |
| the copy failed | none | 1 | `could not copy <schema>.<table>: <the driver's first line>` |
| the warehouse gave no answer about the SQL's columns: a lost connection, a timeout, a table that stays locked | none | 1 | `could not read the columns the SQL of <table> gives: <the driver's first line>` |
| `read_columns` found no table or view | `table_not_built` | 1 | `the project's dbt command ended well but built no table or view <table> in the candidate schema <schema>: ...` |
| a column of the enforced dbt contract is too small for its SQL | `contract_too_small` | 1 | one line for each such column, 10 lines at most, as above: `<table>.<column>: the SQL gives varchar(50), the contract allows varchar(10). ...`; the block keeps its `columns`, `warnings` and `column_changes` |
| a missing or malformed input, SQL that `write_empty_sql` refuses because it is not one read query, a listed table whose schema's name is not found in the SQL, a file that cannot be read or written, no adapter, an adapter with no `table_columns`, missing adapter env, an unexpected error | none | 2 | what is wrong, or `unexpected error: ...` |

### What a release changes in an incremental table

An incremental table keeps its rows from run to run: the one of a dbt incremental
model, of a dbt snapshot, or of a Python node that appends or upserts. It keeps its old
columns and types too when the node's code changes, so a run of the new code can fail on
it. The empty table in the candidate schema is what a new table would look like.
`read_columns` (a dbt model) and `build_from_columns` (a Python node) compare it with
production's table when `PROD_SCHEMA` is set. continuo sets it for these nodes, and
leaves snapshots out.

Nothing is compared when the login sees no table of that name in production. In the
place of a dbt model's table, production can have a view, because the model was one
until now. dbt drops it and creates the table new, so nothing is compared either. No run
of the node drops a materialized view, or a view in the place of a Python node's table,
so those are compared like a table. The order of the columns is no difference, and
neither is whether a column may be empty.

The block lists each column that differs in `column_changes`, a list of
`{name, kind, production_type, release_type, in_place}`:

| `kind` | Example | `in_place`: Postgres | Trino (Iceberg) | DuckDB (DuckLake) |
|---|---|---|---|---|
| `wider`: the new type holds every value of the old one | `varchar(2)` to `varchar(10)` | yes | keeps no text size, so nothing differs | the same |
| | `decimal(5,2)` to `decimal(12,2)` | yes | yes | yes |
| | `decimal(12,2)` to `decimal(38,2)`, from at most 18 digits to more | yes | no | yes |
| | `decimal(5,2)` to `decimal(14,4)` | no | no | yes |
| | `integer` to `bigint` | no | yes | yes |
| | `real` to `double` | no | no | yes |
| `smaller`: the old type holds every value of the new one | `decimal(12,2)` to `decimal(5,2)` | no | no | no |
| `retyped`: every other change of the type | `integer` to `varchar(20)`, `decimal(12,2)` to `decimal(12,4)`, `date` to `timestamp`, a field of a struct | no | no | no |
| `added`: production has no such column | | no | no | no |
| `removed`: the release has no such column | | no | no | no |

- `in_place` says whether the warehouse gives production's column the new type without
  writing a row again, and still finds every row by the column. The adapter answers it
  (`TypeComparison.changes_in_place`), and may always answer no. On Trino the answer for
  an integer is no when the column has a Parquet bloom filter. On Postgres it is no for a
  text with a collation of its own and for a column of the partition key, and every change
  needs the views that read the column to be dropped first. It is never yes for a view, or
  for a materialized view on Postgres. Trino lists a materialized view as a table.
- `name` is the column as production's table spells it. Columns are matched by their
  exact name, and on Trino and DuckDB then whatever the letter case of A to Z. On Postgres
  `Code` and `code` are two columns.
- Two engines put the schema of a table in another name: DuckDB in the name of a column
  with no alias, and Postgres in the name of the type of a table's rows
  (`select o as whole_order from orders o`). In a release check that is the candidate
  schema, which then counts as any schema of production. A column that is new, and a type
  that changes, are named without it. So one change is not seen: a column with no alias
  that now reads a table of the same name in another schema.
- A type is its short name, such as `varchar(10)`, which an `ALTER TABLE` takes too, or
  the warehouse's own name for a type that has none, such as `date` or a struct. A name
  over 200 characters is cut, around the place where the two types differ. It is empty on
  the side that has no such column.
- The op never fails on a difference: continuo decides what a change needs. It fails,
  with exit 1 and `could not look up <schema>.<table>: ...`, when the warehouse does not
  answer, or cannot load production's table.
- A list over 56 KiB, about 400 columns, holds the first ones, each with `in_place`
  false: continuo changes a table only when it knows every change. The log says so, and
  names each column.

## Dependents check, view probe and dependents drop

Three warehouse ops act on what reads a seed. `dependents_check` and
`probe_views` read the warehouse and change nothing; `drop_dependents` drops the
objects an operator acknowledged. They run through the same runner image as the
validation ops (`VALIDATION_OP`), need no `DBT_TARGET_SCHEMA`, and print
one result block as the last line of stdout.

A seed's full refresh creates its production table again: on postgres and duckdb
dbt drops the table and loads it again, and on trino continuo replaces it in one
commit. On an engine where a drop destroys the objects that read the table (`drop_semantics` `cascade`,
postgres) that takes every view, function and constraint built on the seed with
it, including objects continuo does not own. On an engine where those objects
survive and fail on their next read (`late_binding`, trino and duckdb) they
may break once the table's columns change. `dependents_check` lists what a
full refresh would touch and compares it with the views the same run rebuilds
and the objects an operator acknowledged; `drop_dependents` removes the
acknowledged objects after a full refresh on a `late_binding` engine, as
`DROP ... CASCADE` already does on postgres; `probe_views` tries named views
after a full refresh and says which no longer bind.

Postgres lists every kind of object that reads the seed, exactly (a recursive
`pg_depend` walk). Trino and duckdb list every view that reads it directly or
through other views, at its depth, by parsing each view's SQL
(`best_effort`: a view built from dynamic SQL, or one in another catalog, is
missed); see the adapters' READMEs.

`dependents_check` runs in two places. `check` runs in the seed task's own pod just
before dbt and stops the full refresh with exit 1 when the check concludes it
must. `report` runs in the seed build leg of a release check and only reports what a `check`
would conclude; it exits 0 whatever happens, a bad input or an unexpected error
included, so its container needs no shell around it to keep a load going.

### `dependents_check` inputs

| Variable | Meaning |
|---|---|
| `DEPENDENTS_CHECK_MODE` | `check` or `report`. |
| `DEPENDENTS_CHECK_ENGINE_FAMILY` | The drop semantics the release plan expects of the engine, in continuo's spelling: `schema_bound` (for `cascade`) or `late_binding`. |
| `PROD_SCHEMA`, `TABLE_NAME` | The seed's production relation. |
| `DEPENDENTS_CHECK_ALLOWED`, `DEPENDENTS_CHECK_ACKNOWLEDGED` | The views the same run rebuilds, and the objects an operator acknowledged. JSON arrays of `"<schema>.<name>"`, default `[]`. An object is allowed when `<schema>.<name>`, in lower case, is in either list (entries are trimmed and lower-cased). |
| `NODE_ID` | Optional; the block's `unique_id`. Default `<PROD_SCHEMA>.<TABLE_NAME>`. |

The adapter's own variables (`POSTGRES_*`, `TRINO_*`, ...) are needed as for any
other op. `schema_bound` is continuo's spelling of `cascade`: the check matches
`DEPENDENTS_CHECK_ENGINE_FAMILY` against the adapter's `drop_semantics`.

### `dependents_check` block

After the standard keys (and `reason` when one applies): `op` (`dependents_check`),
`mode`, `checked` (the warehouse was asked and its listing came back), `engine_family` (as given),
`drop_semantics` (the adapter's), `completeness` (`exact`, `best_effort`, or
`none` when nothing was listed) and `dependents`, a list of
`{schema, name, kind, owner, depth, allowed}` sorted by depth, schema and name.
`status` is `error` when a `check` stops or the check could not run, and
`failures` is 1 then.

`reason` is what a `check` concludes. `report` prints the same `reason` on a
`success` block. A check that could not run prints an `error` block with no
`reason` in both modes, and only the exit code differs.

| Situation | `reason` | `check` | `report` |
|---|---|---|---|
| a missing or malformed input, no adapter, missing adapter env, an unexpected error | none | exit 2 | exit 0 |
| the adapter's drop semantics differ from `DEPENDENTS_CHECK_ENGINE_FAMILY`, or it declares none | `engine_mismatch` | exit 1 | exit 0 |
| the adapter cannot list dependents | `unowned_dependents` | exit 1 | exit 0 |
| the connection fails | `warehouse_unreachable` | exit 1 | exit 0 |
| the listing fails | none | exit 1 | exit 0 |
| listed, an object is not allowed | `unowned_dependents` | exit 1 | exit 0 |
| anything else listed | none | exit 0 | exit 0 |

The table is the same whatever the engine's drop semantics: a full refresh
stops on an object continuo does not rebuild and no operator acknowledged,
whether the engine's drop destroys it (`cascade`) or leaves it reading a
re-created table (`late_binding`). A seed table that does not
exist yet has no dependents and passes. A stop's `message` starts with its
`reason` and names each object outside the set as `<schema>.<name> (<kind>,
owner <owner>)`, or `<schema>.<name> (<kind>)` when the engine records no
owner.

### `drop_dependents`

Runs after a seed's full refresh succeeds on a `late_binding` engine, with the
objects the operator acknowledged. Its inputs:

| Variable | Meaning |
|---|---|
| `PROD_SCHEMA`, `TABLE_NAME` | The seed's production relation. |
| `DROP_DEPENDENTS_OBJECTS` | Required JSON array of `"<schema>.<name>"`, split on the first dot. `[]` drops nothing and does not connect. |
| `NODE_ID` | Optional; the block's `unique_id`. Default `<PROD_SCHEMA>.<TABLE_NAME>`. |

The op lists the seed's dependents once and drops each requested object the
listing holds, deepest first, through the adapter's `DependentsRemoval`. An
entry matches a listed object when, trimmed and in lower case, it equals
`<schema>.<name>` in lower case. An entry the listing does not hold is skipped
and never dropped: the op drops nothing it cannot tie to the seed. A drop that
fails does not stop the others. On a `cascade` engine (postgres) it drops
nothing and does not connect: the load's `DROP ... CASCADE` already removed the
objects, and `message` says so.

The block has `op` (`drop_dependents`), `drop_semantics` (the adapter's),
`dropped` (`{schema, name, kind, depth}` in the order dropped), `skipped` (the
entries as given) and `failed` (`{schema, name, kind, depth, error}`, `error`
the first line of the failure, at most 500 characters). `message` names each
failed and skipped object.

| Situation | `reason` | exit |
|---|---|---|
| a missing or malformed input, no adapter, missing adapter env, a `late_binding` adapter that is not a `DependentsRemoval`, an adapter with no known `drop_semantics`, an unexpected error | none | 2 |
| the connection fails; nothing is dropped | `warehouse_unreachable` | 1 |
| the listing fails; nothing is dropped | none | 1 |
| a drop failed | `drop_failed` | 1 |
| every object dropped or skipped, a `cascade` engine, or no objects | none | 0 |

### `probe_views`

`PROBE_VIEWS` is a JSON array of `"<schema>.<name>"`, split on the first dot;
`NODE_ID` is optional (default `probe_views`). Each view is read with
`SELECT * FROM "<schema>"."<name>" LIMIT 0`. The block has `op`
(`probe_views`), `checked` (the warehouse was reachable) and `views`, a list of
`{schema, name, ok, error}` in the order given, where `error` is the first line
of the failure, at most 500 characters, and empty when `ok`. A view that fails
its probe never fails the op: the exit code is 0, and `message` reads
`<n> of <total> views failed: <names>`. A warehouse that cannot be reached gives
exit 0, `checked` false, `views` empty and `reason` `warehouse_unreachable`.
Only a missing or malformed input, no adapter, missing adapter env or an
unexpected error is exit 2.

## Further reading

- `docs/boundary-contract.md` — the boundary between continuo and a domain
  repo (§13): the five surfaces (the contract bundle, the hashes `pack`
  computes, the release call, the runtime image, and the domain repo's CI)
  that this repo implements, and every field a contract may carry.
