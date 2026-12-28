"""The spans file of node telemetry: OpenTelemetry spans as OTLP JSON lines.

Each span is one line, written and flushed as it ends, so a run that is killed
leaves every query it sent. The file holds:

- one span of no length per warehouse query, named ``query sent``, at the moment
  the query is sent. Its attributes are ``continuo.query.kind`` (the kind) and
  ``db.collection.name`` (the table, when known). It has no
  ``db.operation.name``: a reader takes each span with that attribute for a
  query that ended.
- one ``CLIENT`` span per warehouse query, from sent to last row back, named
  ``<kind> <table>``, or ``<kind>`` when the table is unknown. Its attributes
  are ``db.system.name``, ``db.operation.name`` (the kind),
  ``db.collection.name`` (the table, when known) and
  ``db.response.returned_rows`` (rows returned or written, when the engine
  reports them). A failed query has the status ``ERROR`` and no message.
- one span of no length, named ``node code starts``, at the moment the node's
  code starts.

No span holds SQL text. Each query has a trace id of its own, which its two spans
share: the query's span is the root, and ``query sent`` its child. A query with no
span of its own did not end before the run did. The marker of the code start is a
root too, with a trace id of its own.

A node's code may use OpenTelemetry itself, so nothing here is shared with it:
the tracer provider is never made the global one, no span is made current, and
no setting of the provider is left to the ``OTEL_*`` variables, which are the
team's.
"""
from __future__ import annotations

import random
import time
from pathlib import Path

from continuo_engine_contract.queries import SentQuery, TimedQuery  # type: ignore[import-untyped]
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.json.file.trace_exporter import FileSpanExporter
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.id_generator import IdGenerator
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Span, SpanKind, StatusCode, set_span_in_context

SERVICE_NAME = "continuo-python-runtime"
CODE_STARTS = "node code starts"
QUERY_SENT = "query sent"


class _Ids(IdGenerator):
    """Ids from the operating system's random source.

    The SDK's own generator draws from the ``random`` module, which a node may
    seed: each span would then move the node's random numbers along, and two
    runs with one seed would share their trace ids.
    """

    def __init__(self) -> None:
        self._random = random.SystemRandom()

    def generate_span_id(self) -> int:
        return self._random.randrange(1, 2**64)

    def generate_trace_id(self) -> int:
        return self._random.randrange(1, 2**128)

    def is_trace_id_random(self) -> bool:
        return True


def _own_provider(path: Path) -> TracerProvider:
    """A tracer provider that exports to *path* and reads no ``OTEL_*`` variable.

    Each argument states what the SDK would otherwise take from the environment
    or from the global meter provider.
    """
    no_metrics = NoOpMeterProvider()
    unset = SpanLimits.UNSET
    provider = TracerProvider(
        sampler=ALWAYS_ON,
        resource=Resource({"service.name": SERVICE_NAME}),
        shutdown_on_exit=False,
        id_generator=_Ids(),
        span_limits=SpanLimits(
            max_attributes=unset,
            max_events=unset,
            max_links=unset,
            max_span_attributes=unset,
            max_event_attributes=unset,
            max_link_attributes=unset,
            max_attribute_length=unset,
            max_span_attribute_length=unset,
        ),
        meter_provider=no_metrics,
    )
    # The SDK offers no argument for OTEL_SDK_DISABLED: it reads the variable
    # into this field, and hands out tracers that record nothing.
    provider._disabled = False
    provider.add_span_processor(
        SimpleSpanProcessor(FileSpanExporter(path), meter_provider=no_metrics)
    )
    return provider


class QuerySpans:
    """Writes the spans of one node run to *path*, appending to what it holds."""

    def __init__(self, path: Path) -> None:
        self._provider = _own_provider(path)
        self._tracer = self._provider.get_tracer(__name__)
        # The spans of the queries that wait, by the query's id. Queries of several
        # threads come and go here, each with one atomic step on the dict.
        self._waiting: dict[int, Span] = {}

    def mark_sent(self, query: SentQuery) -> None:
        """Write the marker of the moment *query* is sent, and start the query's span."""
        span = self._waiting[query.id] = self._start(query)
        attributes = {"continuo.query.kind": query.kind}
        if query.table is not None:
            attributes["db.collection.name"] = query.table
        self._tracer.start_span(
            QUERY_SENT,
            context=set_span_in_context(span, Context()),
            attributes=attributes,
            start_time=query.sent_at,
        ).end(end_time=query.sent_at)

    def _start(self, query: SentQuery) -> Span:
        attributes = {"db.system.name": query.system, "db.operation.name": query.kind}
        if query.table is not None:
            attributes["db.collection.name"] = query.table
        return self._tracer.start_span(
            f"{query.kind} {query.table}" if query.table else query.kind,
            context=Context(),  # an empty one: never a child of the node's own span
            kind=SpanKind.CLIENT,
            attributes=attributes,
            start_time=query.sent_at,
        )

    def record(self, query: TimedQuery) -> None:
        """Write the span of *query*, which has ended, also when nothing marked it as sent."""
        span = self._waiting.pop(query.id, None) or self._start(query)
        if query.rows is not None:
            span.set_attribute("db.response.returned_rows", query.rows)
        if query.failed:
            span.set_status(StatusCode.ERROR)
        span.end(end_time=query.answered_at)

    def mark_code_start(self) -> None:
        """Write the marker of the moment the node's code starts."""
        now = time.time_ns()
        self._tracer.start_span(CODE_STARTS, context=Context(), start_time=now).end(end_time=now)

    def close(self) -> None:
        self._provider.shutdown()
