"""Span export and processing wrappers that redact capability-link token paths.

OpenTelemetry auto-instrumentors (such as DjangoInstrumentor) record request
paths and URLs under both legacy (``http.url``, ``http.target``, ``http.route``)
and newer HTTP semantic convention names (``url.full``, ``url.path``), as well
as span names and captured header attributes. Wrapping the span exporter or
processor ensures no capability-link token leaves the process in any exported
span, regardless of when or which hook set the attribute.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from opentelemetry.context import Context
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.util.types import AttributeValue

from tfc.utils.path_redaction import redact_token_path

URL_SPAN_ATTRIBUTE_KEYS = frozenset(
    {
        "http.url",
        "http.target",
        "http.route",
        "http.referer",
        "http.request.headers",
        "http.request.header.referer",
        "url.full",
        "url.path",
        "url.original",
        "url.uri",
    }
)

_URL_SPAN_ATTRIBUTE_PREFIXES = (
    "url.",
    "http.url",
    "http.target",
    "http.route",
    "http.referer",
    "http.request.header.",
    "http.response.header.",
)


def _is_url_attribute(key: str) -> bool:
    return key in URL_SPAN_ATTRIBUTE_KEYS or key.startswith(
        _URL_SPAN_ATTRIBUTE_PREFIXES
    )


def _redact_attribute_value(value: AttributeValue) -> tuple[AttributeValue, bool]:
    if isinstance(value, str):
        redacted = redact_token_path(value)
        return redacted, redacted != value
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        str_items: list[str] = []
        for item in value:
            if not isinstance(item, str):
                return value, False
            str_items.append(item)
        redacted_items = tuple(redact_token_path(item) for item in str_items)
        changed = any(
            new_item != old_item
            for new_item, old_item in zip(redacted_items, str_items, strict=True)
        )
        if not changed:
            return value, False
        return redacted_items, True
    return value, False


def _redact_attributes(
    attributes: Mapping[str, AttributeValue] | None,
) -> tuple[dict[str, AttributeValue] | None, bool]:
    if not attributes:
        return None, False
    changed = False
    out: dict[str, AttributeValue] = {}
    for key, value in attributes.items():
        if _is_url_attribute(key):
            redacted, attr_changed = _redact_attribute_value(value)
            out[key] = redacted
            if attr_changed:
                changed = True
        else:
            out[key] = value
    return out, changed


def _redact_events(events: Sequence[Event]) -> tuple[tuple[Event, ...], bool]:
    if not events:
        return (), False
    changed = False
    out: list[Event] = []
    for event in events:
        redacted_event_name = redact_token_path(event.name)
        event_name_changed = redacted_event_name != event.name
        redacted_attrs, event_changed = _redact_attributes(event.attributes)
        if event_name_changed or event_changed:
            changed = True
            out.append(
                Event(
                    name=redacted_event_name,
                    attributes=redacted_attrs if event_changed else event.attributes,
                    timestamp=event.timestamp,
                )
            )
        else:
            out.append(event)
    return tuple(out), changed


def redact_span_token_paths(span: ReadableSpan) -> ReadableSpan:
    """Return ``span`` with capability-link token segments redacted.

    When neither the span name nor any URL-bearing attribute changes, the
    original ``ReadableSpan`` instance is returned untouched.
    """
    redacted_name = redact_token_path(span.name)
    name_changed = redacted_name != span.name
    redacted_attrs, attrs_changed = _redact_attributes(span.attributes)
    redacted_events, events_changed = _redact_events(span.events)

    if not (name_changed or attrs_changed or events_changed):
        return span

    return ReadableSpan(
        name=redacted_name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=redacted_attrs if attrs_changed else span.attributes,
        events=redacted_events if events_changed else span.events,
        links=span.links,
        kind=span.kind,
        instrumentation_scope=span.instrumentation_scope,
        status=span.status,
        start_time=span.start_time,
        end_time=span.end_time,
    )


class TokenPathRedactingSpanExporter(SpanExporter):
    """SpanExporter wrapper that redacts token paths on every exported span."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._exporter.export([redact_span_token_paths(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)


class TokenPathRedactingSpanProcessor(SpanProcessor):
    """SpanProcessor wrapper that redacts token paths before downstream processing."""

    def __init__(self, processor: SpanProcessor) -> None:
        self._processor = processor

    def on_start(
        self,
        span: Span,
        parent_context: Context | None = None,
    ) -> None:
        self._processor.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        self._processor.on_end(redact_span_token_paths(span))

    def shutdown(self) -> None:
        self._processor.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._processor.force_flush(timeout_millis)


__all__ = [
    "TokenPathRedactingSpanExporter",
    "TokenPathRedactingSpanProcessor",
    "URL_SPAN_ATTRIBUTE_KEYS",
    "redact_span_token_paths",
]
