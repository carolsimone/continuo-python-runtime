"""Node telemetry: what one node run did and when, written into continuo's folder.

Continuo names a folder in ``CONTINUO_NODE_TELEMETRY_FOLDER`` when it collects
node telemetry. The run then writes each warehouse query into a file there, when
it is sent and again when it ended, and one marker where the node's code starts
(:mod:`continuo_python_runtime.query_spans` holds the file's format). Without
the variable the run writes nothing and never imports OpenTelemetry.

Telemetry never decides a run: whatever goes wrong here is logged, and the node
runs on without it.
"""
from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from continuo_engine_contract.queries import listening_to_queries  # type: ignore[import-untyped]

if TYPE_CHECKING:  # pragma: no cover
    from continuo_python_runtime.query_spans import QuerySpans

logger = logging.getLogger("continuo_python_runtime.node_telemetry")

FOLDER_VARIABLE = "CONTINUO_NODE_TELEMETRY_FOLDER"
SPANS_FILE = "python-runtime-spans.jsonl"


@contextlib.contextmanager
def node_telemetry(env: Mapping[str, str]) -> Iterator[Callable[[], None]]:
    """Write a span for every query the body sends, into the folder *env* names.

    Yields the function the body calls at the moment the node's code starts.
    """
    folder = env.get(FOLDER_VARIABLE)
    spans = _open(Path(folder)) if folder else None
    if spans is None:
        yield _mark_nothing
        return

    def mark_code_start() -> None:
        with _logged("could not mark where the node's code starts"):
            spans.mark_code_start()

    try:
        with listening_to_queries(spans.record, when_sent=spans.mark_sent):
            yield mark_code_start
    finally:
        with _logged("could not close the node telemetry file"):
            spans.close()


@contextlib.contextmanager
def _logged(problem: str) -> Iterator[None]:
    """Log an error of the body as *problem* instead of raising it."""
    try:
        yield
    except Exception:
        logger.warning(problem, exc_info=True)


def _open(folder: Path) -> QuerySpans | None:
    """The spans file in *folder*, or None when it cannot be written.

    The folder is continuo's to create: a missing one means that its volume is
    not mounted, and a folder made here would be lost with the container.
    """
    try:
        from continuo_python_runtime.query_spans import QuerySpans

        return QuerySpans(folder / SPANS_FILE)
    except Exception:
        logger.warning("no node telemetry: cannot write to %s", folder, exc_info=True)
        return None


def _mark_nothing() -> None:
    """The marker of a run without telemetry."""
