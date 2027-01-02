"""Container entrypoint: dispatches a single node's script and writes its output.

``run_node`` is the sole write sink for a python node. It reads the ODCS
contracts in ``CONTRACT_DIR`` (one ``*.odcs.yaml`` file per node), selects
the node, loads and executes its script inside a
:class:`~continuo_python_runtime.context.RunContext`, conforms the result to
the declared schema, and writes it through the runtime adapter with the
node's ``mode_type``: ``load`` (replace), which builds the node's table from its
contract on every run, or ``append`` or ``upsert``, which keep the table and its
rows. Exactly one
sentinel-framed result block is printed to stdout per run; every other
diagnostic goes to stderr via ``logging``.
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from continuo_engine_contract.keys import DuplicateKeyError  # type: ignore[import-untyped]
from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    AppendCapable,
    UpsertCapable,
    discover_adapter,
)
from continuo_engine_contract.result import result_block  # type: ignore[import-untyped]
from continuo_engine_contract.views import ViewDefinition  # type: ignore[import-untyped]

from continuo_python_runtime.conform import conform, to_arrow
from continuo_python_runtime.content_check import check_image_contract
from continuo_python_runtime.context import RunContext
from continuo_python_runtime.contract.loader import load_contract_dir
from continuo_python_runtime.contract.model import Node
from continuo_python_runtime.contract.paths import resolve_script_path
from continuo_python_runtime.csv_loader import produce_csv
from continuo_python_runtime.csv_source import CsvSourceReader
from continuo_python_runtime.errors import (
    ConformError,
    ContractError,
    HarnessError,
    LoadError,
    ScriptError,
)
from continuo_python_runtime.node_telemetry import node_telemetry
from continuo_python_runtime.owned_views import load_owned_views
from continuo_python_runtime.shape import shape_diff

logger = logging.getLogger("continuo_python_runtime.harness")


def _require_env(env: Mapping[str, str], key: str) -> str:
    """Return env[key], raising ContractError if it is missing or empty."""
    value = env.get(key)
    if not value:
        raise ContractError(f"missing required environment variable {key!r}")
    return value


def select_node(nodes: list[Node], node_id: str) -> Node:
    """Select the node matching the trailing ``schema.table`` of ``node_id``.

    ``node_id`` is split on ``.``; the trailing two segments are taken as
    ``(schema, table)`` and matched against the nodes the contracts declare.

    Raises:
        ContractError: If ``node_id`` has fewer than 2 dot-separated
            segments, or no declared node matches.
    """
    segments = node_id.split(".")
    if len(segments) < 2:
        raise ContractError(
            f"node_id {node_id!r} must have at least 2 dot-separated segments (schema.table)"
        )
    schema, table = segments[-2], segments[-1]
    for node in nodes:
        if node.schema == schema and node.table == table:
            return node

    available = sorted(f"{n.schema}.{n.table}" for n in nodes)
    raise ContractError(
        f"no node matches {node_id!r} (schema={schema!r}, table={table!r}); "
        f"available relations: {available}"
    )


def ensure_import_paths(repo_root: Path, script_dir: Path) -> None:
    """Prepend ``repo_root`` then ``script_dir`` to ``sys.path``, idempotently.

    ``importlib``'s ``spec_from_file_location`` + ``exec_module`` executes a
    file without putting anything on ``sys.path``, and ``continuo-runtime`` is
    an installed console script, so ``sys.path[0]`` is the venv's ``bin``
    directory — ``/app`` is on no path. A node script importing its own
    shared helpers (exactly what ``shared_code_hash`` folds into the content
    hash) would therefore die with ``ModuleNotFoundError`` on its first
    production run, having passed CI and the domain repo's own pytest, which
    adds the rootdir to ``sys.path`` itself.

    The two roots and their order mirror
    :func:`continuo_python_runtime.closure._resolve_name`'s search roots, so a
    name the closure resolver folded into the hash is a name the interpreter
    can resolve: ``repo_root`` first (package-qualified ``import
    scripts.helpers``, or a helper in a sibling ``lib/``), then the importing
    script's own directory (sibling ``import helpers``).

    Entries are left in place for the process lifetime rather than removed
    after ``exec_module``: a script may import lazily inside ``run()``, and a
    container runs exactly one node per process. Both paths are resolved
    first, and each is unconditionally repositioned to the front rather than
    left wherever it already was: the shipped images set ``PYTHONPATH=/app``,
    so ``repo_root`` is *always* already on ``sys.path`` before this runs, and
    merely skipping an already-present entry would leave it behind
    ``script_dir`` -- the reverse of the required order. An existing entry is
    removed before being reinserted at index 0, so repeated calls still
    cannot grow ``sys.path`` or duplicate an entry, however the caller spelled
    the roots or whatever order they were already in.
    """
    for entry in (str(script_dir.resolve()), str(repo_root.resolve())):
        if entry in sys.path:
            sys.path.remove(entry)
        sys.path.insert(0, entry)


def load_script(node: Node, repo_root: Path) -> ModuleType:
    """Import ``node.script`` (relative to ``repo_root``) and return the module.

    ``repo_root`` and the script's own directory are put on ``sys.path`` first
    (see :func:`ensure_import_paths`) so the script's in-repo import closure
    is importable.

    Raises:
        ContractError: If the script path is absolute, escapes the
            repository root, or does not exist.
        ScriptError: If the module has no callable ``run``.
    """
    script_path = resolve_script_path(node.script, repo_root, context=node.relation)
    ensure_import_paths(repo_root, script_path.parent)

    module_name = f"_continuo_node_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ContractError(f"cannot load script: {node.script}")

    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise ScriptError(f"script import failed: {exc}") from exc

    if not callable(getattr(module, "run", None)):
        raise ScriptError(f"script {node.script} has no callable 'run'")

    return module


def build_adapter() -> Any:
    """Discover and construct the single installed warehouse adapter.

    Raises:
        LoadError: If any of the adapter's ``required_env()`` vars are unset
            or empty in ``os.environ``.
    """
    _, cls = discover_adapter()
    required = cls.required_env()
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise LoadError(f"missing required warehouse env: {sorted(missing)}")
    return cls.from_env()


def execute_script(module: ModuleType, ctx: RunContext) -> Any:
    """Run ``module.run(ctx)`` and return its result as Arrow, with stdout redirected to stderr.

    The conversion is inside the redirect too: a result that is the script's own
    object (``__arrow_c_stream__``) runs the script's code when it is converted.

    Raises:
        HarnessError: Propagated as-is (e.g. a ``ReadError`` from ``ctx.read``).
        ScriptError: Wraps any other exception raised by ``run``, or says that
            its result is no table.
    """
    with contextlib.redirect_stdout(sys.stderr):
        try:
            result = module.run(ctx)
        except HarnessError:
            raise
        except Exception as exc:
            raise ScriptError(f"run() raised {exc.__class__.__name__}: {exc}") from exc
        return to_arrow(result)


def _validate_config_early(adapter: Any, node: Node) -> None:
    """Check ``node.config`` against the engine's vocabulary before anything runs.

    ``load`` and ``ensure_table`` validate ``config`` too and stay the
    enforcement point — but they are called *after* the script has executed and
    its result has been conformed, so a single typo (``config: {index: [...]}``) burned the whole
    node run before failing. This is the tripwire that fails it in the first
    second instead. `continuo-runtime validate` cannot do it earlier still: it
    runs on a domain repo's CI runner, where no engine adapter is installed at
    all, so this is the earliest point the engine's own rules can be applied.

    The call is skipped for an adapter that does not provide ``validate_config``:
    the abstract ``WarehouseAdapter`` in ``continuo-engine-contract``
    does not declare it (this repo ships the harness and both adapters as one
    coordinated release), and an adapter without it loses only earliness —
    ``load`` and ``ensure_table`` still fail closed on the same config.

    Raises:
        LoadError: If the adapter rejects the config, matching how a rejection
            from ``load`` or ``ensure_table`` surfaces.
    """
    validate = getattr(adapter, "validate_config", None)
    if validate is None:
        return
    column_names = [c.name for c in node.output_columns]
    try:
        validate(node.config, column_names)
    except HarnessError:
        raise
    except Exception as exc:
        raise LoadError(
            f"invalid config for {node.relation}: {exc}"
        ) from exc


def _produce_from_script(
    node: Node,
    adapter: Any,
    app_root: Path,
    reader: CsvSourceReader | None,
    code_starts: Callable[[], None],
) -> Any:
    """Import the node's script and return its ``run(ctx)`` result as Arrow.

    The import is part of the runtime's start: the node's code starts at ``run``.
    """
    with contextlib.redirect_stdout(sys.stderr):
        module = load_script(node, app_root)
    ctx = RunContext(node, adapter)
    code_starts()
    return execute_script(module, ctx)


def _produce_from_csv(
    node: Node,
    adapter: Any,
    app_root: Path,
    reader: CsvSourceReader | None,
    code_starts: Callable[[], None],
) -> Any:
    """Load the node's declared csv source, which is the whole work of its kind."""
    code_starts()
    return produce_csv(node, reader=reader)


_PRODUCERS: dict[
    str, Callable[[Node, Any, Path, CsvSourceReader | None, Callable[[], None]], Any]
] = {
    "python-node": _produce_from_script,
    "python-api": _produce_from_script,
    "python-csv": _produce_from_csv,
}


@dataclass(frozen=True)
class _Write:
    """One run's rows and the table they go to: ``schema.table``, as *node*'s contract describes it.

    *views* are the owned views, for a mode that builds the table again.
    """

    adapter: Any
    node: Node
    schema: str
    table: str
    data: Any
    views: tuple[ViewDefinition, ...] = ()

    @property
    def columns(self) -> list[dict[str, Any]]:
        return [
            {"name": c.name, "type": c.type, "nullable": c.nullable} for c in self.node.output_columns
        ]


def _write_replace(write: _Write) -> None:
    """Build the node's table from its contract, holding exactly this run's rows."""
    write.adapter.load(
        write.schema, write.table, write.data,
        columns=write.columns, config=write.node.config, views=write.views,
    )


def _write_append(write: _Write) -> None:
    write.adapter.ensure_table(write.schema, write.table, write.columns, config=write.node.config)
    _check_shape(write)
    write.adapter.append(write.schema, write.table, write.data)


def _write_upsert(write: _Write) -> None:
    # The key is spelled exactly as in output_columns (the loader enforces it).
    key = write.node.primary_key
    write.adapter.ensure_table(
        write.schema, write.table, write.columns, config=write.node.config, primary_key=key
    )
    _check_shape(write)
    write.adapter.upsert(write.schema, write.table, write.data, key)


@dataclass(frozen=True)
class _Writer:
    """How one ``mode_type`` is written.

    ``capability`` is the engine-contract interface the adapter must declare
    (``None``: every ``WarehouseAdapter`` can, through ``load``).
    ``builds_table`` says that every run builds the table again, and with it the
    owned views on it; the other modes keep the table and its rows, so
    they create it when it is missing and check its shape before they write.
    """

    capability: type | None
    write: Callable[[_Write], None]
    builds_table: bool = False


# One entry per mode_type, beside _PRODUCERS: a new mode is one capability
# interface in the engine contract plus one entry here.
_WRITERS: dict[str, _Writer] = {
    "replace": _Writer(capability=None, write=_write_replace, builds_table=True),
    "append": _Writer(capability=AppendCapable, write=_write_append),
    "upsert": _Writer(capability=UpsertCapable, write=_write_upsert),
}


def _writer_for(adapter: Any, node: Node) -> _Writer:
    """The node's writer, if the adapter declares the capability its mode needs.

    Called right after the config tripwire, before the script runs or the
    warehouse is touched: an engine that cannot append fails in the first
    second, not after the whole run.

    Raises:
        LoadError: ``<Adapter> does not support <mode>``.
    """
    writer = _WRITERS[node.mode_type]
    if writer.capability is not None and not isinstance(adapter, writer.capability):
        raise LoadError(f"{type(adapter).__name__} does not support {node.mode_type}")
    return writer


def _check_shape(write: _Write) -> None:
    """Fail unless the live target table still has the node's declared shape.

    Runs before an append or upsert only: those keep earlier rows, so a table
    whose columns or nullability drifted (changed outside the contract, or
    created before the release check recorded shapes) must not be written. It
    inspects the table actually written -- ``TARGET_SCHEMA.TABLE_NAME`` -- not
    ``node.relation``. Every capability those modes need extends
    ``TableIntrospection``, so the adapter can always report the columns.

    Raises:
        LoadError: Naming every missing column, unexpected column and
            nullability mismatch.
    """
    diff = shape_diff(write.node.output_columns, write.adapter.table_columns(write.schema, write.table))
    if diff:
        raise LoadError(diff.message(f"{write.schema}.{write.table}"))


def run_node(
    env: Mapping[str, str], adapter: Any = None, reader: CsvSourceReader | None = None
) -> int:
    """Run a single node end-to-end and print exactly one sentinel result block.

    ``env`` names the node (``NODE_ID``, ``TABLE_NAME``, ``TARGET_SCHEMA``) and
    where it lives: ``CONTRACT_DIR`` holds the node contracts (``*.odcs.yaml``,
    ``/app/contracts`` when unset) and ``APP_ROOT`` the repository its script
    path is resolved against (``CONTRACT_DIR``'s parent when unset).

    ``reader`` is threaded into the python-csv producer instead of letting
    it pick a reader via ``reader_for``; the script producer ignores it.

    ``OWNED_VIEWS_PATH`` names a local file with the owned views, which
    a ``replace`` node's load creates again on the new table
    (:mod:`continuo_python_runtime.owned_views`); the other modes ignore it.

    With ``CONTINUO_NODE_TELEMETRY_FOLDER`` in ``env``, the run writes node
    telemetry there, from connecting to the warehouse until the connection is
    closed (:mod:`continuo_python_runtime.node_telemetry`).

    Returns 0 on success, 1 on any :class:`HarnessError`, which includes a
    contracts folder that holds a YAML file that is not a ``*.odcs.yaml`` contract.
    """
    with node_telemetry(env) as code_starts:
        return _run_node(env, adapter, reader, code_starts)


def _run_node(
    env: Mapping[str, str],
    adapter: Any,
    reader: CsvSourceReader | None,
    code_starts: Callable[[], None],
) -> int:
    """:func:`run_node`'s work; ``code_starts`` marks the moment the node's code starts."""
    node_id = env.get("NODE_ID") or ""
    active_adapter: Any = None
    try:
        node_id = _require_env(env, "NODE_ID")
        table_name = _require_env(env, "TABLE_NAME")
        target_schema = _require_env(env, "TARGET_SCHEMA")

        # CONTRACT_DIR holds the node contracts, one `*.odcs.yaml` file per node.
        contract_dir = Path(env.get("CONTRACT_DIR") or "/app/contracts")
        app_root = Path(env["APP_ROOT"]) if env.get("APP_ROOT") else contract_dir.parent

        logger.info("running node %s -> %s.%s", node_id, target_schema, table_name)

        # check_reads=False: the harness has no --dialect of its own, so
        # re-running the read checks here (each read is one read query, and
        # each table it names has its schema) would judge the reads against
        # sqlglot's dialect-neutral grammar -- a different, in places stricter
        # grammar than the one CI used -- and could only disagree with the
        # gates already passed (CI's `continuo-runtime validate`, then
        # Continuo's own parser and bind-check), never catch a new problem.
        # ctx.read resolves declared reads by name and never parses them.
        # Every other loader validation still runs at container start.
        nodes = load_contract_dir(contract_dir, check_reads=False)
        node = select_node(nodes, node_id)
        check_image_contract(node, app_root, env)

        if adapter is not None:
            active_adapter = adapter
        else:
            try:
                active_adapter = build_adapter()
            except HarnessError:
                raise
            except Exception as exc:
                raise LoadError(f"adapter construction failed: {exc}") from exc

        _validate_config_early(active_adapter, node)
        writer = _writer_for(active_adapter, node)
        views = load_owned_views(env) if writer.builds_table else ()

        table = _PRODUCERS[node.kind](node, active_adapter, app_root, reader, code_starts)

        conformed = conform(table, node.output_columns, node.extra_columns)

        try:
            writer.write(_Write(active_adapter, node, target_schema, table_name, conformed, views))
        except HarnessError:
            raise
        except DuplicateKeyError as exc:
            # The script's rows repeat a key: its output is at fault, not the warehouse.
            raise ConformError(str(exc)) from exc
        except Exception as exc:
            raise LoadError(f"failed to write {target_schema}.{table_name}: {exc}") from exc

        print(result_block("success", message=f"rows={conformed.num_rows}", unique_id=node_id))
        return 0
    except HarnessError as err:
        # Logged as well as printed: the executor cuts the result block out of
        # the pod log before storing it, so the log holds only what is logged.
        # The traceback is kept when the error wraps another exception (a
        # driver error, the script's own exception), whose frames locate it.
        logger.error(
            "node %s failed: %s", node_id, err.sentinel_message(),
            exc_info=err.__cause__ is not None,
        )
        print(
            result_block(
                "error",
                message=err.sentinel_message(),
                failures=1,
                unique_id=node_id,
                reason=err.reason,
            )
        )
        return 1
    except Exception as exc:
        logger.exception("unexpected failure running node %s", node_id)
        print(
            result_block(
                "error",
                message=f"ScriptError: unexpected failure: {exc}",
                failures=1,
                unique_id=node_id,
            )
        )
        return 1
    finally:
        if active_adapter is not None:
            try:
                active_adapter.close()
            except Exception:
                logger.warning("adapter.close() failed", exc_info=True)
