"""The caller's W3C trace context at DAK's entry points (docs/architecture/overview.md)."""
from typing import Mapping, Optional

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

# The response header that tells the caller which trace the request is in.
TRACE_ID_HEADER = "X-DAK-Trace-Id"


def caller_context(carrier: Mapping[str, str]) -> Optional[Context]:
    """The context to open `dak.request` in: a child of the caller's `traceparent`.

    None when there is no usable `traceparent`: the current context stays the parent.
    Only `traceparent` and `tracestate` are read (no baggage). The caller's sampled flag
    is replaced by DAK's own decision, so a caller cannot turn recording off or up.
    """
    caller = trace.get_current_span(TraceContextTextMapPropagator().extract(carrier, Context())).get_span_context()
    if not caller.is_valid:
        return None
    # The sampler is asked about a request with no parent, under an ID DAK makes up: asked
    # about the caller's ID, a ratio sampler would let the caller avoid being recorded by
    # choosing the ID.
    provider = trace.get_tracer_provider()
    decision = provider.sampler.should_sample(Context(), provider.id_generator.generate_trace_id(), "dak.request")
    parent = trace.SpanContext(
        trace_id=caller.trace_id,
        span_id=caller.span_id,
        is_remote=True,
        trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED if decision.decision.is_sampled() else 0),
        trace_state=caller.trace_state,
    )
    return trace.set_span_in_context(trace.NonRecordingSpan(parent), Context())
