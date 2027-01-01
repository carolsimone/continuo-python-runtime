"""Run one warehouse op: most build a single node as an empty table in the candidate schema
during a release check.

Dispatches on ``VALIDATION_OP`` env var (default ``build_from_sql``):
- ``build_from_sql``: read the node's compiled SQL from the local file
  ``CANDIDATE_SQL_PATH``, point each upstream that ``CANDIDATE_TABLES`` lists at the
  candidate schema (``candidate_sql.move_to_candidate_schema``) and materialize it
  empty (models/snapshots).
- ``build_from_prod``: build the table empty, shaped like the prod table in ``PROD_SCHEMA``
  (unchanged upstreams, including seeds).
- ``build_from_columns``: for python nodes, which have no SELECT to shape their output
  from. Read the node's validation spec JSON from the local file ``CANDIDATE_SPEC_PATH`` (
  ``{"reads": [sql, ...], "output_columns": [{"name","type","nullable"}, ...],
  "config": {...}, "csv_source": "s3://..." | "https://..."}``; ``config`` and
  ``csv_source`` are both optional. When ``csv_source`` is set, its header row is
  fetched (without downloading the full object) and checked against the declared
  output columns: a declared column missing from the header fails the release check,
  while a header column not declared only logs a ``csv_header_extra_columns``
  warning (it is silently dropped at load time). ``config`` defaults to ``{}``.
  Each declared read is pointed at the candidate schema like a dbt node's SQL
  (``CANDIDATE_TABLES``) and bind-checked there, so an upstream
  that dropped a column the script reads fails the release check, then the output
  table is materialized empty from the declared typed columns and the declared
  physical layout. Given ``PROD_SCHEMA``, which continuo sets for a node that appends or
  upserts, the empty table is compared with production's of the same name
  (:mod:`~continuo_python_runtime.validation.table_changes`), and the block's
  ``column_changes`` names each column that differs; a difference fails nothing.
- ``check_binds``: for a dbt test's compiled SQL (``CANDIDATE_SQL_PATH``, read and
  rewritten the same way as ``build_from_sql``). EXPLAINs it against the candidate schema
  via the engine adapter and creates nothing — a test whose compiled SQL names
  a column a candidate change dropped or renamed fails the release at its
  source, before any table is built. A test that ends in a ``;`` is refused with
  exit 2, because dbt cannot run it in production.
- ``warehouse_check``: connect to the warehouse and run ``SELECT 1``, the probe of a
  worker's warehouse start-up check. Needs no ``DBT_TARGET_SCHEMA`` and creates nothing.
- ``dependents_check``: before a seed's full refresh creates its production table again,
  list the objects
  (``PROD_SCHEMA``.``TABLE_NAME``) that read it and compare them with the operator's
  allowed and acknowledged lists. Needs no ``DBT_TARGET_SCHEMA`` and creates nothing.
- ``probe_views``: try each view of ``PROBE_VIEWS`` with a zero-row read and report
  which ones no longer bind. Needs no ``DBT_TARGET_SCHEMA`` and creates nothing.
- ``tables_exist``: answer, for each table of ``TABLES``, whether the warehouse holds it,
  as the pod's login sees it: a release check asks it, with the login of the project
  that owns the tables, before it plans its candidate build. Needs no
  ``DBT_TARGET_SCHEMA`` and creates nothing.
- ``check_seed``: a changed seed's candidate table (``DBT_TARGET_SCHEMA``.``TABLE_NAME``),
  which the release check's seed build created with no rows: confirm it holds no row, and
  check each value of the seed's CSV (the seed check file ``SEED_CHECK_PATH``, optional)
  against its table type and its declared type. Creates and writes nothing.
- ``write_empty_sql``, ``copy_if_exists`` and ``read_columns``: the steps around a team's own
  dbt, which builds a changed model or snapshot in a release check
  (:mod:`~continuo_python_runtime.validation.empty_run`): the node's SQL on the
  candidate tables and with no rows, written to a file with no login; an empty copy of
  a snapshot's production table; and the columns of the table dbt built, beside the ones its
  SQL gives and the ones of an incremental model's production table.
- ``drop_dependents``: after a seed's full refresh on a ``late_binding`` engine, drop each object of ``DROP_DEPENDENTS_OBJECTS`` that still
  reads it (``PROD_SCHEMA``.``TABLE_NAME``), deepest first. Needs no
  ``DBT_TARGET_SCHEMA``; on a ``cascade`` engine it drops nothing.
  The inputs and the result block of each op are in its own module.

``CANDIDATE_TABLES`` is a JSON array of ``[schema, table]`` pairs: the node's
upstreams that the release check built in the candidate schema. It is required by
``build_from_sql``, ``check_binds`` and ``build_from_columns``, and by ``read_columns``
beside ``PROD_SCHEMA``, and may be ``[]``.
The node's SQL, and each read of a spec, must be one read query in which the schema
of each listed table is found; anything else, and a dbt test that ends in a ``;``, is
refused with exit 2 before the warehouse is connected. The SQL is the node's own,
so the list can only change which version of a table a read sees.

Every op that takes ``DBT_TARGET_SCHEMA`` (the node ops and ``ensure_schema``/
``drop_schema``) creates, drops and builds only in a candidate schema: a name that
is ``_candidate_`` followed by one or more ASCII letters, digits or underscores.
Any other name, a production schema such as ``analytics`` included, is refused
with exit 2 before any input is read or any adapter is found. ``drop_dependents``
takes no candidate schema: it drops, in production, only an object its request
names and the warehouse lists as reading the seed.

The engine adapter is discovered from the single installed
``continuo_engine.adapters`` entry point — each runner image installs exactly one.
stdout is reserved exclusively for the runner's one structured ``result_block``,
printed as its last line; all diagnostics go to stderr via the ``logging`` module.
A non-zero exit marks the node failed.
"""
import csv
import json
import logging
import os
import re
import sys

from continuo_engine_contract import result  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AdapterDiscoveryError,
    discover_adapter,
)
from continuo_python_runtime.csv_readers import reader_for
from continuo_python_runtime.csv_source import check_header, parse_csv_uri
from continuo_python_runtime.validation import (
    check_seed,
    dependents_check,
    drop_dependents,
    empty_run,
    probe_views,
    tables_exist,
    warehouse_check,
)
from continuo_python_runtime.validation.candidate_inputs import candidate_tables, read_local_file
from continuo_python_runtime.validation.candidate_sql import (
    CandidateSqlRefused,
    move_to_candidate_schema,
    split_last_semicolon,
)
from continuo_python_runtime.validation.table_changes import CandidateSchema, changes_to_production

logger = logging.getLogger("validation_runner")


def _node_id() -> str:
    """Best-known node identity for a result block: ``NODE_ID`` env, else ``""``.

    The single source of NODE_ID resolution shared by every block-emitting path.
    ``main`` layers a ``model.{table}`` fallback on top once TABLE_NAME is known;
    the early ``_require`` failures (which may be the missing TABLE_NAME itself)
    cannot, so they fall back to this bare value.
    """
    return os.environ.get("NODE_ID", "")


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        logger.error("missing required env var %s", name)
        print(
            result.result_block(
                "error", f"missing required env var {name}",
                unique_id=_node_id(),
            ),
            flush=True,
        )
        sys.exit(2)
    return value


def load_candidate_sql() -> str:
    """This node's compiled SQL, from the local file ``CANDIDATE_SQL_PATH``.

    Raises ValueError when the env var is unset or the file cannot be read.
    """
    return read_local_file(os.environ, "CANDIDATE_SQL_PATH")


def load_candidate_spec() -> dict:
    """This node's validation spec, from the local file ``CANDIDATE_SPEC_PATH``.

    Raises ValueError (``json.JSONDecodeError`` included) when the env var is
    unset, the file cannot be read, or it holds anything but a JSON object.
    """
    spec = json.loads(read_local_file(os.environ, "CANDIDATE_SPEC_PATH"))
    if not isinstance(spec, dict):
        raise ValueError(
            f"candidate spec must be a JSON object, got {type(spec).__name__}"
        )
    return spec


def load_candidate_tables() -> list[tuple[str, str]]:
    """The upstreams to read from the candidate schema, from ``CANDIDATE_TABLES``.

    Raises ValueError, naming the env var, when it is unset or is not a JSON
    array of ``[schema, table]`` pairs of strings.
    """
    return candidate_tables(os.environ)


_NODE_OPS = ("build_from_sql", "build_from_prod", "build_from_columns", "check_binds")
_SCHEMA_OPS = ("ensure_schema", "drop_schema")
# The only schemas the node and schema ops create, drop and build in: the literal
# prefix and one or more ASCII letters, digits or underscores, the names continuo
# gives its candidate schemas. A production schema never matches, so a request
# cannot make the runner drop or build in one.
_CANDIDATE_SCHEMA = re.compile(r"_candidate_[A-Za-z0-9_]+")
# The ops that read their own inputs and need no candidate schema: the warehouse
# check, the question which tables the warehouse holds and the ops on a seed's
# dependents.
_OPS_WITHOUT_A_CANDIDATE_SCHEMA = {
    "warehouse_check": warehouse_check.run_warehouse_check,
    "dependents_check": dependents_check.run_dependents_check,
    "probe_views": probe_views.run_probe_views,
    "drop_dependents": drop_dependents.run_drop_dependents,
    "tables_exist": tables_exist.run_tables_exist,
}
# The ops that read their own inputs in a candidate schema the runner has checked:
# the seed check and the ops around a team's own dbt run on no rows.
_OPS_IN_A_CANDIDATE_SCHEMA = {
    "check_seed": check_seed.run_check_seed,
    "write_empty_sql": empty_run.run_write_empty_sql,
    "copy_if_exists": empty_run.run_copy_if_exists,
    "read_columns": empty_run.run_read_columns,
}


def main() -> None:
    """Run one warehouse op end to end; exits non-zero on failure.

    Node ops (``build_from_sql``/``build_from_prod``/``build_from_columns``)
    materialize one empty node table and require ``TABLE_NAME``. ``check_binds``
    is also a node op and requires ``TABLE_NAME`` (for identity only, in the
    result block's ``unique_id``) but creates nothing: it bind-checks a dbt
    test's compiled SQL against the candidate schema with the engine's EXPLAIN.
    Schema ops (``ensure_schema``/``drop_schema``) act on the whole candidate
    schema — the executor schedules them as one-shot engine-image Jobs to own
    the candidate-schema lifecycle without connecting to the warehouse itself —
    and take no table. The seed check (``check_seed``) reads its own inputs, a
    changed seed's table in the candidate schema and the seed check file, writes
    nothing, and exits with the code its own module's function returns, as do the
    steps around a team's own dbt (``write_empty_sql``, ``copy_if_exists``,
    ``read_columns``). The
    warehouse check (``warehouse_check``), the question
    which tables the warehouse holds (``tables_exist``) and the ops on a seed's
    dependents (``dependents_check``, ``probe_views``,
    ``drop_dependents``) read their own inputs, need no candidate schema and
    exit with the code their own module's function returns. An unknown op is
    refused before any input is read, and a ``DBT_TARGET_SCHEMA`` that is not a
    candidate schema before any other input is read or any adapter is found.
    """
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s"
    )
    op = os.environ.get("VALIDATION_OP", "build_from_sql")
    if op not in (*_NODE_OPS, *_SCHEMA_OPS, *_OPS_WITHOUT_A_CANDIDATE_SCHEMA, *_OPS_IN_A_CANDIDATE_SCHEMA):
        target_schema = os.environ.get("DBT_TARGET_SCHEMA", "")
        unique_id = _node_id() or (f"schema.{target_schema}" if target_schema else "")
        logger.error("unknown VALIDATION_OP %r", op)
        print(result.result_block("error", f"unknown VALIDATION_OP {op!r}",
                                  unique_id=unique_id), flush=True)
        sys.exit(2)
    if op in _OPS_WITHOUT_A_CANDIDATE_SCHEMA:
        code = _OPS_WITHOUT_A_CANDIDATE_SCHEMA[op](os.environ)
        if code:
            sys.exit(code)
        return
    schema = _require("DBT_TARGET_SCHEMA")
    if not _CANDIDATE_SCHEMA.fullmatch(schema):
        msg = (
            f"DBT_TARGET_SCHEMA {schema!r} is not a candidate schema: validation creates, drops "
            "and builds only in a schema named _candidate_ followed by letters, digits or underscores"
        )
        logger.error("%s", msg)
        # Like the _require failures, the block is named by NODE_ID alone:
        # the refused name appears once, quoted, in the message.
        print(result.result_block("error", msg, unique_id=_node_id()), flush=True)
        sys.exit(2)
    if op in _OPS_IN_A_CANDIDATE_SCHEMA:
        code = _OPS_IN_A_CANDIDATE_SCHEMA[op](os.environ)
        if code:
            sys.exit(code)
        return

    # Gather op-specific inputs and identity BEFORE touching the adapter, surfacing
    # input errors as a structured block (preserves the prior contract + exit codes).
    table = None
    candidate_sql = None
    prod_schema = None
    # The op's own keys of its result block.
    fields: dict[str, list] = {}
    spec: dict | None = None
    reads: list[str] = []
    tables: list[tuple[str, str]] = []
    config: dict = {}
    csv_source: str = ""
    if op in _NODE_OPS:
        table = _require("TABLE_NAME")
        unique_id = _node_id() or f"model.{table}"
        if op in ("build_from_sql", "check_binds"):
            try:
                candidate_sql = load_candidate_sql()
                tables = load_candidate_tables()
            except ValueError as exc:
                logger.error("invalid input for a %s node: %s", op, exc)
                print(result.result_block("error", str(exc), unique_id=unique_id), flush=True)
                sys.exit(2)
        elif op == "build_from_columns":
            try:
                spec = load_candidate_spec()
                tables = load_candidate_tables()
            except ValueError as exc:
                logger.error("invalid candidate spec: %s", exc)
                print(result.result_block("error", str(exc), unique_id=unique_id), flush=True)
                sys.exit(2)
            if not spec.get("output_columns"):
                logger.error("candidate spec has no output_columns; cannot validate")
                print(result.result_block("error", "candidate spec has no output_columns",
                                          unique_id=unique_id), flush=True)
                sys.exit(2)
            raw_config = spec.get("config")
            if raw_config is not None and not isinstance(raw_config, dict):
                # Engine-blind: the runner only decides that the block is a JSON
                # object. Which keys are legal is the installed adapter's call.
                msg = (
                    f"candidate spec 'config' must be a JSON object, "
                    f"got {type(raw_config).__name__}"
                )
                logger.error("%s", msg)
                print(result.result_block("error", msg, unique_id=unique_id), flush=True)
                sys.exit(2)
            config = raw_config or {}
            prod_schema = os.environ.get("PROD_SCHEMA", "")
            csv_source = spec.get("csv_source", "")
            if "csv_source" in spec and not isinstance(csv_source, str):
                # Checked by presence, not truthiness: `csv_source: 0` / `false` /
                # `[]` / `{}` are all non-string values a malformed spec could
                # carry, and a truthiness guard would silently skip both this
                # type check and the header check below for every one of them.
                msg = f"candidate spec 'csv_source' must be a string, got {type(csv_source).__name__}"
                logger.error("%s", msg)
                print(result.result_block("error", msg, unique_id=unique_id), flush=True)
                sys.exit(2)
        else:
            prod_schema = _require("PROD_SCHEMA")
    else:
        unique_id = _node_id() or f"schema.{schema}"

    # Engine selection is discovery, not configuration: the image installs one adapter.
    try:
        engine, adapter_cls = discover_adapter()
    except AdapterDiscoveryError as exc:
        logger.error("%s", exc)
        print(result.result_block("error", str(exc), unique_id=unique_id), flush=True)
        sys.exit(2)

    # The node's SQL, and each read of a spec, becomes the SQL that runs only
    # here, in the pod: each listed upstream is pointed at the candidate schema,
    # and anything but one read query, and a dbt test that ends in a semicolon,
    # is refused before the warehouse is connected.
    try:
        if candidate_sql is not None:
            candidate_sql = move_to_candidate_schema(candidate_sql, tables, schema, engine=engine)
            if op == "check_binds" and split_last_semicolon(candidate_sql, engine=engine)[1]:
                raise CandidateSqlRefused(
                    "the SQL of a dbt test cannot end in a semicolon: dbt runs it inside a query of its own, "
                    "where the warehouse refuses it. Remove the last ; from the test"
                )
        if spec is not None:
            reads = [
                move_to_candidate_schema(read_sql, tables, schema, engine=engine)
                for read_sql in spec.get("reads", [])
            ]
    except CandidateSqlRefused as exc:
        logger.error("refused the SQL of a %s node: %s", op, exc)
        print(result.result_block("error", str(exc), unique_id=unique_id), flush=True)
        sys.exit(2)

    missing = [v for v in adapter_cls.required_env() if not os.environ.get(v)]
    if missing:
        msg = f"missing required env for engine {engine!r}: {', '.join(missing)}"
        logger.error("%s", msg)
        print(result.result_block("error", msg, unique_id=unique_id), flush=True)
        sys.exit(2)

    # close() runs exactly once, in the finally, on every path: the success case,
    # the op error (sys.exit raises SystemExit, which still unwinds finally), and
    # a from_env() failure (adapter stays None). A close() failure only logs — the
    # primary error, if any, is already the SystemExit propagating through.
    adapter = None
    try:
        adapter = adapter_cls.from_env()
        if op == "ensure_schema":
            adapter.ensure_schema(schema)
        elif op == "drop_schema":
            adapter.drop_schema(schema)
        else:
            adapter.ensure_schema(schema)
            assert table is not None, "table must be set for a node op"
            if op == "build_from_sql":
                assert candidate_sql is not None, "candidate_sql must be set for build_from_sql"
                adapter.build_empty_from_sql(schema, table, candidate_sql)
            elif op == "check_binds":
                # A dbt test: EXPLAIN its compiled SQL against the candidate
                # schema. A dropped or renamed column fails here; no table is
                # created and no row is read.
                assert candidate_sql is not None, "candidate_sql must be set for check_binds"
                adapter.check_binds(candidate_sql)
            elif op == "build_from_columns":
                assert spec is not None, "spec must be set for build_from_columns"
                if csv_source:
                    csv_uri = parse_csv_uri(csv_source)
                    header_line = reader_for(csv_uri).fetch_header_line(csv_uri)
                    if not header_line:
                        raise ValueError(
                            "csv source has no header line (empty or unreadable): "
                            f"{csv_source}"
                        )
                    declared = [c["name"] for c in spec["output_columns"]]
                    extras = check_header(next(csv.reader([header_line])), declared)
                    if extras:
                        logger.warning(
                            "csv_header_extra_columns node=%s columns=%s — columns present in the "
                            "csv but not declared in output_columns; they will not be loaded",
                            unique_id, sorted(extras))
                for read_sql in reads:
                    adapter.check_binds(read_sql)
                adapter.build_empty_from_columns(schema, table, spec["output_columns"], config)
                candidate = CandidateSchema(schema, tables)
                fields = {"column_changes": (
                    changes_to_production(adapter, engine, prod_schema, candidate, table) if prod_schema else []
                )}
            else:
                assert prod_schema is not None, "prod_schema must be set for build_from_prod"
                adapter.build_empty_from_prod(schema, prod_schema, table)
    except Exception as exc:
        logger.error("ERROR op=%s on schema %s: %s", op, schema, exc)
        print(result.result_block("error", str(exc), unique_id=unique_id), flush=True)
        sys.exit(1)
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception as close_exc:  # never mask the primary outcome
                logger.error("adapter close failed: %s", close_exc)

    logger.info("ran op=%s on schema=%s (engine=%s)", op, schema, engine)
    print(result.result_block("success", unique_id=unique_id, fields=fields), flush=True)


if __name__ == "__main__":
    main()
