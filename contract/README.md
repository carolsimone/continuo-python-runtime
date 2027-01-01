# continuo-engine-contract

The contract shared by the Continuo python runtime — the node harness and the
validation runner alike — and every engine adapter library. Ten modules:

| Module | What it holds |
|---|---|
| `continuo_engine_contract.port` | The `WarehouseAdapter` port — one port covering both the data plane (`fetch`/`ensure_table`/`load`) and validation (engine-specific empty-table DDL) — the opt-in write capabilities (`TableIntrospection`, `AppendCapable`, `UpsertCapable`, with `LiveColumn`), `TypeComparison` (with `QueryColumn` and `UnreadableQueryError`), `DependentsIntrospection` (with `Dependent` and `Dependents`) and `DependentsRemoval` (with `DroppedDependents` and `FailedDrop`), the `drop_semantics` every adapter declares, plus entry-point discovery |
| `continuo_engine_contract.keys` | `ensure_unique_key` and `DuplicateKeyError`: the primary-key check `UpsertCapable.upsert` runs before any engine sees the rows |
| `continuo_engine_contract.types` | The SQL column-type grammar that DDL-emitting methods validate against |
| `continuo_engine_contract.sizes` | `column_type`, which reads a type and its size from the name an engine gives it, and `ColumnType.fit_in`, which answers whether every value a query gives in one type fits in a column of another (`Fit`), and `ColumnType.holds`, which answers it for the columns of two tables |
| `continuo_engine_contract.sql` | `ensure_single_read`, the parse-backed gate `check_binds` runs before it lets a declared read near an engine |
| `continuo_engine_contract.views` | `dependent_views` and `ViewDefinition`: the walk a `late_binding` adapter lists a table's dependents with, from its catalog's view SQL (views through views, each once at its smallest depth). `ensure_view_queries` and `views_to_create_again`, for `load`: the check of the owned views' SQL, and which of them to create again, in what order |
| `continuo_engine_contract.config` | `ensure_known_keys`, the fail-closed gate `build_empty_from_columns` runs before it lets a node's physical-layout `config` block reach DDL |
| `continuo_engine_contract.queries` | `timed_query`, the context manager an adapter wraps each query in, and `listening_to_queries`, through which the runtime hears each one twice: as a `SentQuery` (id, system, kind, table, when it was sent) and, once it ended, as a `TimedQuery` (the same, with when it was answered, rows, failed) |
| `continuo_engine_contract.result` | The sentinel-framed result-block wire format the runner emits and the k8s-controller parses |
| `continuo_engine_contract.testing.conformance` | The pytest conformance suite that an adapter's integration tests subclass: `StartupConformance`, which every adapter runs (`from_env` waits out a warehouse that refuses connections at first and the adapter declares a `drop_semantics`; fixtures `warehouse_address` and `adapter_from_env`), `EmptyBuildConformance`, which every adapter runs too (`build_empty_from_sql` takes SQL that ends in a comment; fixtures `adapter` and `schema`), `CheckBindsConformance`, which every adapter runs too (`check_binds` takes one read query and nothing else, and a last `;` where `fetch` does; the same fixtures), `LoadConformance`, which every adapter runs too (`load` ends with exactly the table its columns describe after every kind of contract change, and creates the owned views again; fixtures `adapter` and `schema`, hooks `shape_of`, `relations_of`, `catalog_of` and `create_view_from`), `QueryTimingConformance`, for an adapter that times its queries (fixtures `adapter` and `schema`), and the capabilities' `IntrospectionConformance`, `TypeComparisonConformance`, `AppendConformance`, `UpsertConformance`, `DependentsConformance`, `DependentsRemovalConformance` (fixtures `adapter` and `schema`, and for `TypeComparisonConformance` also the ones of `StartupConformance`, the method `storage_of`, which says where the engine keeps a table's rows, and the overridable hooks `insert_row`, `change_type`, `count_equal` and `create_view_from`; the two dependents classes create views through the overridable `create_view` and `create_union_view` hooks of `ViewsConformanceBase`). Needs the `testing` extra |

Each `continuo-python-runtime-<engine>` library depends on this package and
implements the port.

`ensure_single_read` and `dependent_views` are why this package has a runtime
dependency — [sqlglot](https://pypi.org/project/sqlglot/), pinned exactly.
Deciding "is this one read query?" and "which relations does this view read?"
both mean parsing SQL, and both rules are engine-independent: every adapter
needs the same ones, so they live here rather than being reimplemented per
engine. Adapters call it with their
own dialect (`"postgres"`, `"trino"`, …) and it raises `ValueError` on
anything that is not exactly one query — no sqlglot exception escapes, so
callers never import sqlglot to handle a rejected read.

## Loading a `replace` node

`load(schema, table, data, *, columns, config, views=())` builds a new table on
every call: from `columns` and `config`, as `build_empty_from_columns` would,
holding exactly `data`'s rows. Neither the schema nor the table has to exist, and
the table that has the name now is replaced, never changed. What an adapter owes:

- `columns`, `config` and `views` are checked before the first statement
  (`types.validate_column_type`, `config.ensure_known_keys`,
  `views.ensure_view_queries`).
- A load that fails before the new table has the name leaves the old table, its
  rows and its views as they were, and the next load removes what it left. An
  engine that swaps with two statements (trino) can be killed between them, with no
  table of that name left; its next load puts the old one back first. An engine with multi-statement transactions does the swap, the drop of the old
  table and the views in one.
- `views` are the owned views, each a `ViewDefinition` with the SQL to
  create it from. `views.views_to_create_again` picks the ones below the table now
  and orders them; a caller may give more. One that cannot be created fails the
  load, and the error names it.
- On a `cascade` engine every other dependent is deleted with the old table, and
  the load logs the kind, schema, name and owner of each. Two kinds stay: what the
  adapter can create again by itself (postgres: a policy of another table), and what
  loses only a column (postgres: a table with a column of this table's row type), which
  the load logs. On a `late_binding`
  engine nothing is deleted.
- Rights the engine keeps on a table or a view are carried over; when one cannot
  be, the load fails and the old table stays.

`append` and `upsert` keep the table: for them the runtime calls `ensure_table`.

## Timing queries

The runtime writes each warehouse query down, when it is sent and when it ended,
when continuo collects node telemetry. Only the adapter knows when a query was sent and when its last row
came back, so the adapter reports it:

```python
from continuo_engine_contract.queries import query_kind, timed_query

with timed_query(query_kind(statement), system="postgresql", table="analytics.orders") as answer:
    cursor.execute(statement)
    rows = cursor.fetchall()
    answer.rows = len(rows)
```

- The body sends one query and fetches all of its rows: the time ends when the
  body does.
- The query is reported as sent before the body starts, so a run that is killed
  while a query waits leaves that query too.
- `system` is the engine's name in OpenTelemetry's database conventions
  (`db.system.name`).
- `table` is `schema.table`, left out when the query has none or the adapter
  does not know it. It is only ever a table's name, never a piece of a query.
- `rows` is how many rows the query returned or wrote, left unset when the
  engine does not say.
- A kind outside `QUERY_KINDS` is reported as `OTHER`, and an exception as
  `failed`, without its message, so neither can hold SQL text. For a read query
  a node declares, pass `"SELECT"`; `query_kind` is for the adapter's own
  statements.

Timing is optional. An adapter that reports nothing runs every node, and its
nodes have no query times. One that does runs `QueryTimingConformance`. Without
a listener `timed_query` measures nothing.

Several `listening_to_queries` bodies may run at once, nested or on threads of
their own, and end in any order. Each query is heard by one listener: the last
to start of those listening when it was sent. When that one stops before the
query ends, it has heard the query sent, and no listener hears it end.

## A contract, not a service

This package runs nothing of its own — it isn't a service and it isn't the Job
either. It's the interface both callers agree on: `continuo-python-runtime`
(the node harness and the validation runner that call it) and every
`continuo-python-runtime-<engine>` adapter package (which implements it). The
whole contract is the twelve `WarehouseAdapter` methods (`required_env`,
`from_env`, `ensure_schema`, `drop_schema`, `build_empty_from_sql`,
`build_empty_from_prod`, `build_empty_from_columns`, `check_binds`, `fetch`,
`ensure_table`, `load`, `close`) plus the sentinel result-block format, both
reached through the single `continuo_engine.adapters` entry-point group that
`discover_adapter` resolves against — and the four shared guards
implementations are required to run rather than reinvent:
`types.validate_column_type` before interpolating a type into DDL,
`sql.ensure_single_read` before letting a declared read reach an engine,
`views.ensure_view_queries` before an owned view's SQL goes into a `CREATE VIEW`, and
`config.ensure_known_keys` before building any DDL from a node's
physical-layout `config` block, to reject keys this engine doesn't recognize.
Every adapter also declares the class attribute `drop_semantics`, with no
default: `"cascade"` when dropping a table destroys the objects that read it,
`"late_binding"` when they survive and fail on their next read. Continuo's rules
for a seed's full refresh follow it.
Five capability interfaces are opt-in on top of the port. An adapter that
also inherits `AppendCapable` (`table_columns`, `has_rows`, `append`) or `UpsertCapable`
(`table_columns`, `has_rows`, `_upsert`; the port's own `upsert` checks key uniqueness
first) can run `append` / `upsert` nodes; an adapter that inherits neither
still runs every `replace` node. Their base, `TableIntrospection`, reads an existing
table: `table_columns` gives each column's name, nullability and `data_type`
(the type as the engine names it in its own catalog, with its length, precision
and scale, never translated), and `has_rows` whether it holds a row, reading at
most one; both raise `LookupError` for a missing table. continuo's seed check
(`check_seed`) reads a changed seed's candidate table through both. `ensure_table` takes an optional
keyword-only `primary_key`, passed only for upsert nodes. An adapter that
inherits `TypeComparison` (`table_columns`, `has_rows`, `query_columns`, and the
class attribute `cast_cuts_text`) lets a release check find an enforced dbt contract
that is too small for its model's SQL, and a column that production's table has in another
way than the release. `query_columns` gives the columns of a query,
each with the type and the size it has in the query, and reads no row. It raises
`UnreadableQueryError` when the warehouse answers that this session cannot read the query, and
the driver's own error for every other failure, such as a lost connection: the check leaves out
a model whose SQL is unreadable, and fails on the rest. `column_type`, which
an adapter may override, reads the size in a type's name. `cast_cuts_text` says
whether a cast of a text to a shorter size cuts it without an error: the check
warns a team against a cast only where it does. `changes_in_place` says which columns of a
table get another type in place: no row is written again, and every query still finds its rows
by the column. An adapter may always answer none, which is the default. To answer, it overrides
`_changes_in_place`, which is asked only about a type that holds every value of the old one,
and the method itself when something of the table decides too, such as an index.
`relation_kind` tells a table from a view and a materialized view, and takes each for a table
by default. An adapter that
inherits `DependentsIntrospection` (`dependents`) lists every object a drop of
a table would destroy or leave reading a missing table, at its depth, and gives
none for a missing table or schema. A `late_binding` adapter that also inherits
`DependentsRemoval` (`_drop_dependent`) can drop the objects an operator
acknowledged: the port's own `drop_dependents` lists once, drops each requested
object the listing holds, deepest first, keeps going after a failed drop, and
skips (never drops) an entry the listing does not tie to the table.

Because the port *is* the contract, this package is very unlikely to need
changes — new warehouse support is a new adapter package implementing the
existing methods, not a change here. Touching this file means bumping a
version that the co-located runtime and adapters in this workspace consume
immediately, and that external adapter authors pin from PyPI, so treat it as
a deliberate, coordinated change. The `result` module is stricter still: its
wire format is frozen against Continuo's Go parser (`pkg/validationresult`)
and must not change from this side at all. The only additions are two optional
keyword-only arguments. `reason` is written after `unique_id` and only when
non-empty, so a block without one keeps the five standard keys byte for byte.
`fields` holds an op's own keys, written after `reason` in the order given; a
key equal to a standard key or to `reason` raises `ValueError`.
