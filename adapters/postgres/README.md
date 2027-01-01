# continuo-postgres-adapter

Postgres engine-adapter library for Continuo python nodes. `PostgresAdapter`
implements `continuo_engine_contract.port.WarehouseAdapter` (from the
`continuo-engine-contract` package) — one class covering both the data plane
(`fetch` / `ensure_table` / `load`) and release-time validation
(`ensure_schema` / `drop_schema` / `build_empty_from_sql` /
`build_empty_from_columns` / `build_empty_from_prod` / `check_binds`) — and
registers itself under entry-point group `continuo_engine.adapters` as
`postgres`.

Connection env: `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER` (required);
`POSTGRES_PORT` (default 5432), `POSTGRES_PASSWORD` (default empty).

`from_env` tries a connection that no server answered (every address of the
host refused, had no route or sat on an unreachable network) up to 5 times,
2 s apart, logging each retry: a Job pod's first connection can be refused
for a few seconds after the pod starts, until the cluster's NetworkPolicy
engine has admitted the pod. Every other failure, an authentication failure or
a connect timeout on any address among them, is raised at once.

`ensure_schema` looks the schema up first and creates it only when it is
missing, under a session advisory lock keyed by the schema's name. A login with
no CREATE on the database therefore finds a schema that is there, and fails
only on a missing one: Postgres checks that right before it looks for the
schema, so `CREATE SCHEMA IF NOT EXISTS` alone would fail for it either way.

The connection runs with `autocommit = True`; every method owns its
transaction explicitly. `load()` and `ensure_table()` run their statements
between their own `BEGIN` and `COMMIT` or `ROLLBACK`, so a mid-sequence failure
leaves no partial change. `fetch()` executes a single
read and commits (or rolls back on error), never leaving an open transaction
dangling.

## A load builds a new table

`load()` replaces the table of a `replace` node in one transaction, always `READ COMMITTED`:

1. create the new table from the contract under a private name
   (`__continuo_new_<token>`), insert every row, then create the `indexes` of
   the `config` under private names, because the old table still holds theirs
   (and an index built after the rows takes half the time);
2. take a transaction advisory lock on the table's name, so two loads of one table
   never swap at once;
3. lock the other tables with a policy that reads the old table, the owned views below
   it, outermost first, and the table itself, then read what depends on it, and the
   rights and policies, so a right revoked, a policy set or a view made while the load
   waited for a reader counts;
4. drop the old table with `DROP TABLE ... CASCADE`;
5. rename the new table and its indexes, give the table its rights, and create
   the owned views and the policies again.

Readers use the old table until step 3 and wait from there to the commit: about ten
milliseconds, and more with many owned views (0.3 s with 40).

### Beside readers

A transaction that has already read the table makes the load wait until it ends, and
new readers queue behind the load for that time, as they do behind a `TRUNCATE`. The
rows are in the new table by then, so only the swap is done again.

A load often needs more than one lock: the table, the owned views, and what people made
by hand on the table. When a reader holds one of them and asks for another that the load
holds, neither can go on, and postgres ends one of the two with `deadlock detected`. So
that this is not the reader, the load gives way:

- It waits without a limit only for its first lock, when it holds none.
- While it holds a lock, it waits for the next one for less than `deadlock_timeout`,
  and not at all when a session that holds the next one already waits for the load. A
  session with a `GRANT` or `REVOKE` on the table that is not committed yet counts too.
- When it gives way it lets go of every lock and logs a WARNING (`another session uses
  sales.orders, so the swap of the new table sales.orders waits (attempt 1)`). The next
  try starts with the lock that was busy. It cannot wait in line for what a person made by
  hand or for a right, so it pauses before the next try, for 0.1 s up to 5 s.
- After a minute and ten tries it waits twice as long in each new try, so that it gets its
  turn among readers that never pause. Only then can postgres end a reader: one that holds
  one of these locks and asks for another.
- A login with a `lock_timeout` of its own fails the load when it has waited that long for
  one thing, and the old table stays.

What another session does between the read of step 3 and the end of the drop, some
milliseconds later, can go unseen: a `REVOKE` of a right on one column is not carried
over, and a view made then on a view made by hand is deleted and not logged. After the
minute above the drop can wait for a reader for seconds, and this gap is as long. A
`REVOKE` on the whole table or view is never lost: it counts, or it fails with an error.

What the new table keeps of the old one:

- its owner, table rights and column rights, `WITH GRANT OPTION` included, and no
  others: the schema's default privileges add none;
- row-level security, forced or not, and every policy, also a policy of another
  table that reads this one;
- for each owned view its owner, rights and options, such as
  `security_barrier`.

One of these that cannot be carried over fails the load by name, and the old table
stays: a policy or a right on a column that is gone, a policy that reads this table on
a table of another login (only that login can create it; drop it, or make the node's login
a member of its role), or an owner that may not create tables in the schema.

What it does not keep: comments, statistics, storage parameters, and indexes,
constraints or triggers the contract does not name. Every object that reads the
table and is no owned view goes with the `CASCADE`, whoever owns it. Another table, or a
composite type, that has a column of this table's row type loses that column and stays.
The load logs one WARNING for each deleted object or column (`deleted view desk.totals
(owner ana), and did not create it again: ...`), and for each part that somebody added to the
table or to an owned view: an index, constraint, trigger, rule, default or statistics
object, and the table's place in a publication or under a parent table.

An owned view that reads a view made by hand on the table cannot be created, because that view
is gone, so the load fails and names it. An index `name` that another table of the schema
has fails the load too: such names are unique in a schema.

The login must own the table and the owned views below it, or be a member of the role that
does, and have `CREATE` on the schema. A query with an older snapshot that reaches the
table only after the load finds it empty, as after a `TRUNCATE`: a
`REPEATABLE READ` transaction that reads the table for the first time, or a `STABLE`
function that waited for the swap.

## The columns a query gives

`PostgresAdapter` is a `TypeComparison`: a release check compares the columns a
dbt model's SQL gives with the table its enforced dbt contract created.
`query_columns(sql)` runs the query with `LIMIT 0` in a read-only transaction,
which it rolls back, so no row is read. The driver tells the type and the size of
each column, and `format_type` writes the two as one name, as `table_columns`
does: `character varying(50)`, `numeric(12,2)`. A `sum()` of `numeric` values is
`numeric` with no size, and most text functions give `text`.

It raises `UnreadableQueryError` when the server answers that this session cannot run
the query as it is written: a name it does not know, a right it does not have, a
constant that its settings do not take, or a function that raises an error of its own,
as one can that needs a setting of another session. A lost connection, a timeout, a
lock and an internal error of the server keep the driver's own error.

`cast_cuts_text` is true: `'abcdef'::varchar(3)` is `abc`, without an error,
where a load of `abcdef` into a `varchar(3)` column fails.

## A new type for a column in place

`changes_in_place` says yes to a longer text (`varchar(2)` to `varchar(10)` or
`text`) and to a larger number with the same decimals (`numeric(5,2)` to `numeric(12,2)`
or `numeric`). Only the catalog changes then. For every other change Postgres writes
all rows again and locks the table meanwhile, `integer` to `bigint` and more decimals
included. While a view reads the column, Postgres refuses every change of its type, also
one in place: the view must go first.

Two columns get the answer no whatever their types, which the adapter reads from
`pg_attribute`. A text with a collation of its own would lose it: the statement gives it the
collation of the new type, and then it compares and sorts in another way. And Postgres
refuses to change a column that the table is partitioned by.

`relation_kind(schema, table)` reads `pg_class`. A foreign table and a partitioned one are
tables.

## Dependents of a table

`PostgresAdapter` declares `drop_semantics = "cascade"` and is a
`DependentsIntrospection`: `dependents(schema, table)` lists every object a
`DROP TABLE ... CASCADE` of the table destroys or changes, with
`completeness="exact"`. It walks `pg_depend` from the table through every normal
dependency, so it lists views and materialized views (found through their
`_RETURN` rule, at any depth: a view of a view of the table is depth 2),
SQL-standard functions and procedures, foreign keys and policies on other
tables, rules, inheriting tables, tables with a column of the table's row type
or of an array of it, the types built on it (a domain, a range, a composite
type, a domain over an array of it) and what reads them, including a column of
the array or multirange type of such a type, a generated column over a dropped
column and what reads it, and what reads a partition of the table or a sequence
of it (owned or identity). A table that only loses a column is listed, and from
it only what reads that column is walked on.
`information_schema.view_table_usage` misses the materialized views, the
functions and every view past the first level. The table's own indexes,
constraints (a self-referencing foreign key included), policies, rules, column
defaults, sequences, partitions and triggers are parts of the table, and the
array and multirange types, constructor functions and casts a type internally
owns (the constructors of a range or multirange type and the range-to-multirange
cast) are parts of the type: none is listed. A cast a user created, such as
`CREATE CAST (seed AS text)`, is dropped by the cascade and is listed as `other`
(`cast from <schema>.seed to text`). Each object appears once, at its shallowest depth.
The walk follows at most 32 dependency levels; an object deeper than that is not
listed. The table is found case-insensitively, so a seed loaded under another
letter case never makes the walk skip it, and a schema holding two tables that
differ only by letter case lists the dependents of both; a missing table or
schema gives no objects. Each `kind` is one of `view`, `materialized_view`,
`table`, `function`, `procedure`, `constraint`, `policy`, `rule` or `other`.
`other` is anything else: a domain, a range type or another type (named
`type <name>`), a composite type (its own name), an index, a user cast, a column
default of another table (named `default value for column ...`) or a trigger.
A name that Postgres describes (a type, a cast, a column default) is
schema-qualified unless the object is visible on the connection's `search_path`
(a domain in `public` is named `type my_domain`). The
name of a function carries its argument types (`seed_count()`), and that of a
constraint, policy or rule the table or domain it sits on
(`orders_seed_id_fkey on orders`). A listed object that has no table of its own
(a type, a column default, a trigger) has an empty schema and an empty owner.
CI runs the dependents suite against the postgres:16 test stack; it was also
verified against a postgres:18.3 server by pointing the suite at it with
`VR_IT_PG_PORT` (host `localhost`, database `warehouse`, user and password
`continuo`).

## Indexes

The `config:` index vocabulary is the union of the two vocabularies this
adapter inherited from the merge: `columns`, `unique`, `type`, and `name`,
with the strictest check from each side applied. The derived index name is
built from the table and the column list only — `type` and `unique` are not
folded into it, so two index entries on the same columns that differ only in
`type` (or only in `unique`) collide on that derived name and are rejected as
a duplicate. Give one of them an explicit `name:` when that is genuinely
intended.

Verification tier: unit tests are mock-free pure-logic tests (type-grammar
validation, Arrow table construction from rows); DDL/transactional behavior
(schema/table creation, a load and what it keeps, deletes and leaves behind,
validation DDL) is verified against a live postgres:16 engine in
`tests/test_integration_runtime_postgres.py`,
`tests/test_integration_postgres_replace.py` (with a login that is no superuser) and
`tests/test_integration_postgres_validation.py`.

The code: `adapter.py` holds the adapter, `swap.py` the swap of a load (steps 2
to 5 above), `locks.py` the locks it takes beside readers, `rights.py` the rights and
policies it carries over, and `dependents.py` the walk over `pg_depend`.

## Query times

The adapter reports each statement with the engine contract's `timed_query`,
from sent to last row back, with the row count psycopg2 gives. A large insert
goes out in pages of 1,000 rows, and each page is one query. The timing wraps
the cursor the connection hands out, so a connection with a cursor class of its
own, such as the one OpenTelemetry's psycopg2 instrumentation installs, keeps it
and is timed all the same.
