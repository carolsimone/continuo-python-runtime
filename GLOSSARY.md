# Continuo Python Runtime

The runtime that runs continuo's Python nodes, with the engine contract and the engine adapters that connect it to each warehouse. It also carries out continuo's jobs against the warehouse during a release check and around a seed's full refresh.

This glossary holds only the runtime's own words. Every word continuo defines is used exactly as continuo's glossaries define it, and is not repeated here: node, upstream, downstream, project, data contract, owner, schedule, criticality, release, candidate release, release check and its legs, live release, promotion, rejection, run, task, attempt, seed, full refresh, seed reload, dependents check, seed check, runtime start and node telemetry (continuo's root [`GLOSSARY.md`](https://github.com/carolsimone/continuo/blob/main/GLOSSARY.md)), candidate schema (`release-controller/GLOSSARY.md`) and dependents drop (`execution-controller/GLOSSARY.md`).

## Language

### Python nodes

**Python node**:
A node this runtime runs, declared by one data contract, whatever its node kind. A Python node is never a seed, not even a `python-csv` one.
_Avoid_: python-node (that is one node kind's value), runtime node

**Node kind**:
The shape a Python node takes: `python-node` (a script fed by read queries), `python-api` (a script that fetches its own data) or `python-csv` (one CSV file, no script).
_Avoid_: Kind (on its own: a project has a kind too), node type

**Script node**:
A Python node whose table a script produces: the `python-node` and `python-api` node kinds.

**Read query**:
One SQL query a `python-node` declares to read its upstream tables. Its script gets the rows by the query's name.
_Avoid_: Input query, read (on its own)

**Production schema**:
The schema where a node's table lives in production, and where its runs write it.
_Avoid_: Target schema

### Releasing a project

**Data contract validation**:
The checks a project's data contracts must pass in the project's own CI, before any release of them exists.
_Avoid_: Validation (on its own), contract validation, release validation

**Contract bundle**:
The file a project's CI hands continuo for a release: the project's data contracts, with the hash parts only CI can compute.
_Avoid_: ODCS bundle

### Warehouse jobs

**Warehouse op**:
Any job this runtime carries out against the warehouse for continuo: a validation op, the warehouse check a worker runs when it starts, or a job around a seed's full refresh (the dependents check, the dependents drop, probing views).
_Avoid_: Validation op (for a job that checks no candidate release)

**Validation op**:
A warehouse op that checks a candidate release's nodes in its candidate schema: creating or dropping the schema, building a node's empty table in it, checking that a node's query binds, asking a Python node's script which types it gives, or the seed check of a changed seed.
_Avoid_: Validation (on its own), leg (a leg is a whole part of the release check)

### Engines

**Engine**:
The kind of warehouse software a project's tables live in: Postgres, Trino or DuckDB.
_Avoid_: Database

**Warehouse**:
One running engine that holds an install's tables.
_Avoid_: Database

**Engine adapter**:
The package that lets this runtime work with one engine. An image holds exactly one.
_Avoid_: Warehouse adapter, driver, plugin

**Dependent**:
An object in the warehouse that reads a table: a view, a function, a constraint. It may belong to a node or to no node at all.
_Avoid_: Downstream (that is nodes reading nodes)

**Owned view**:
A view below a node's table that the caller of a run manages: it passes the view's SQL, and a run that builds the table new creates the view again from it.
_Avoid_: Managed view

**Drop semantics**:
What dropping a table does to its dependents. Every engine has one: cascade or late-binding.
_Avoid_: Engine family

**Cascade**:
The drop semantics in which a table's dependents are deleted along with it. Postgres's.
_Avoid_: Schema-bound

**Late-binding**:
The drop semantics in which a table's dependents survive its drop and read whatever table holds its name next. Trino's and DuckDB's.
