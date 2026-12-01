"""The ``drop_dependents`` validation op.

On a ``late_binding`` engine a drop of a seed's table destroys nothing else, so
after a reload the objects an operator acknowledged as reading the seed are
still there. ``drop_dependents`` drops each acknowledged object that still reads
the seed, through the adapter's ``DependentsRemoval``: deepest first, and an
object the listing no longer ties to the seed is skipped and never dropped. On a
``cascade`` engine the load's ``DROP ... CASCADE`` already removed them, so the
op drops nothing.

The block and the exit codes follow
:mod:`~continuo_python_runtime.validation.warehouse_read`: 0 when every object
was dropped or skipped, 1 when a drop failed or nothing could be tried (an
unreachable warehouse, a failed listing), 2 when the op could not run.
"""
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from continuo_engine_contract.port import (  # type: ignore[import-untyped]
    DependentsRemoval,
    DroppedDependents,
    discover_adapter,
)

from continuo_python_runtime.validation.warehouse_read import (
    Discover,
    InputError,
    close_quietly,
    discover_and_check_env,
    emit,
    first_line,
    json_list,
    seed_node_id,
)

logger = logging.getLogger("validation_drop_dependents")

_OBJECTS = "DROP_DEPENDENTS_OBJECTS"


@dataclass(frozen=True)
class _DropInputs:
    schema: str
    table: str
    objects: list[str]


def _drop_inputs(env: Mapping[str, str]) -> _DropInputs:
    for name in ("PROD_SCHEMA", "TABLE_NAME"):
        if not env.get(name):
            raise InputError(f"missing required env var {name}")
    objects = json_list(env, _OBJECTS, required=True)
    for entry in objects:
        schema, dot, name = entry.strip().partition(".")
        if not dot or not schema or not name:
            raise InputError(f"{_OBJECTS} entry {entry!r} is not <schema>.<name>")
    return _DropInputs(env["PROD_SCHEMA"], env["TABLE_NAME"], objects)


def _fields(drop_semantics: str, outcome: DroppedDependents | None) -> dict[str, Any]:
    dropped = outcome.dropped if outcome else ()
    failed = outcome.failed if outcome else ()
    return {
        "op": "drop_dependents",
        "drop_semantics": drop_semantics,
        "dropped": [
            {"schema": d.schema, "name": d.name, "kind": d.kind, "depth": d.depth} for d in dropped
        ],
        "skipped": list(outcome.skipped) if outcome else [],
        "failed": [
            {
                "schema": f.dependent.schema, "name": f.dependent.name, "kind": f.dependent.kind,
                "depth": f.dependent.depth, "error": first_line(f.error),
            }
            for f in failed
        ],
    }


def _finish(
    env: Mapping[str, str], code: int, message: str, drop_semantics: str = "", *,
    reason: str = "", outcome: DroppedDependents | None = None,
) -> int:
    node_id = seed_node_id(env)
    if code == 2:
        logger.error("drop_dependents %s: %s", node_id, message)
    elif code or message:
        logger.warning("drop_dependents %s: %s", node_id, message)
    emit("error" if code else "success", message, node_id, reason, _fields(drop_semantics, outcome))
    return code


def run_drop_dependents(env: Mapping[str, str], discover: Discover = discover_adapter) -> int:
    """Run ``drop_dependents`` against *env*; print its one block and return the exit code.

    Reads ``PROD_SCHEMA``, ``TABLE_NAME``, ``DROP_DEPENDENTS_OBJECTS`` and the
    adapter's ``required_env()`` from *env* (adapters connect from ``os.environ``,
    so the runner passes that). An unexpected error still prints one ``error``
    block and returns 2.
    """
    try:
        return _drop_dependents(env, discover)
    except Exception as exc:
        logger.exception("drop_dependents %s failed unexpectedly", seed_node_id(env))
        return _finish(env, 2, f"unexpected error: {first_line(exc)}")


def _drop_dependents(env: Mapping[str, str], discover: Discover) -> int:
    try:
        inputs = _drop_inputs(env)
        engine, adapter_cls = discover_and_check_env(env, discover)
    except InputError as exc:
        return _finish(env, 2, str(exc))
    seed = f"{inputs.schema}.{inputs.table}"
    declared = getattr(adapter_cls, "drop_semantics", "")
    drop_semantics = declared if isinstance(declared, str) else ""
    if drop_semantics == "cascade":
        logger.info("drop_dependents %s: engine %r drops with CASCADE; nothing to drop", seed, engine)
        return _finish(
            env, 0,
            f"engine {engine!r} drops with CASCADE: the load's drop of {seed} already removed "
            f"the objects that read it",
            drop_semantics,
        )
    if drop_semantics != "late_binding":
        return _finish(
            env, 2, f"engine {engine!r} declares no known drop_semantics, got {declared!r}",
            drop_semantics,
        )
    if not issubclass(adapter_cls, DependentsRemoval):
        return _finish(
            env, 2, f"engine {engine!r} cannot drop the objects that read a table", drop_semantics
        )
    if not inputs.objects:
        return _finish(env, 0, "", drop_semantics)

    try:
        adapter = adapter_cls.from_env()
    except Exception as exc:
        return _finish(
            env, 1, f"warehouse_unreachable: {first_line(exc)}", drop_semantics,
            reason="warehouse_unreachable",
        )
    try:
        outcome = cast(DependentsRemoval, adapter).drop_dependents(
            inputs.schema, inputs.table, inputs.objects
        )
    except Exception as exc:
        return _finish(
            env, 1, f"listing the objects that read {seed} failed: {first_line(exc)}",
            drop_semantics,
        )
    finally:
        close_quietly(adapter)

    for dependent in outcome.dropped:
        logger.info("drop_dependents %s: dropped %s.%s", seed, dependent.schema, dependent.name)
    notes = []
    if outcome.failed:
        notes.append("drop_failed: could not drop " + ", ".join(
            f"{f.dependent.schema}.{f.dependent.name} ({first_line(f.error)})" for f in outcome.failed
        ))
    if outcome.skipped:
        notes.append(f"not dropped, they do not read {seed}: " + ", ".join(outcome.skipped))
    return _finish(
        env, 1 if outcome.failed else 0, "; ".join(notes), drop_semantics,
        reason="drop_failed" if outcome.failed else "", outcome=outcome,
    )
