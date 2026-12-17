package otel

import (
	"bytes"
	"testing"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
)

// TH-15426: the gateway's SERVER span and its CLIENT child for an upstream
// attempt land on one OTLP trace, the child under the parent, each with its
// HTTP status and its own span status.
func TestEncodeServerSpanWithClientChild(t *testing.T) {
	parent := NewSpan("chat gpt-4o", "agentcc-gateway")
	parent.TraceID = "01J8ZQ9K2M3N4P5Q6R7S8T9V0W" // gateway ULID, hashed on the wire
	parent.Kind = KindServer
	parent.SetAttribute("http.response.status_code", 502)
	parent.SetError("provider_503")
	parent.End()

	child := NewChildSpan("chat gpt-4o", parent.TraceID, parent.SpanID)
	child.Kind = KindClient
	child.SetAttribute("http.response.status_code", 503)
	child.Status = StatusError.String()
	child.End()

	p, c := encodeSpan(parent), encodeSpan(child)
	t.Logf("parent: name=%q kind=%v status=%v http.response.status_code=%d", p.Name, p.Kind, p.Status.Code, attr(p.Attributes, "http.response.status_code").GetIntValue())
	t.Logf("child:  name=%q kind=%v status=%v http.response.status_code=%d parent_span_id=%x", c.Name, c.Kind, c.Status.Code, attr(c.Attributes, "http.response.status_code").GetIntValue(), c.ParentSpanId)

	if p.Kind != tracepb.Span_SPAN_KIND_SERVER || c.Kind != tracepb.Span_SPAN_KIND_CLIENT {
		t.Fatalf("kinds = %v/%v, want SERVER/CLIENT", p.Kind, c.Kind)
	}
	if !bytes.Equal(p.TraceId, c.TraceId) {
		t.Fatalf("parent and child on different traces: %x vs %x", p.TraceId, c.TraceId)
	}
	if !bytes.Equal(c.ParentSpanId, p.SpanId) {
		t.Fatalf("child parent = %x, want %x", c.ParentSpanId, p.SpanId)
	}
	if p.Status.Code != tracepb.Status_STATUS_CODE_ERROR || c.Status.Code != tracepb.Status_STATUS_CODE_ERROR {
		t.Fatalf("statuses = %v/%v, want ERROR/ERROR", p.Status.Code, c.Status.Code)
	}
	if got := attr(p.Attributes, "http.response.status_code").GetIntValue(); got != 502 {
		t.Fatalf("parent status code = %d, want 502", got)
	}
	if got := attr(c.Attributes, "http.response.status_code").GetIntValue(); got != 503 {
		t.Fatalf("child status code = %d, want 503", got)
	}
	// Both carry the gateway's own trace id, which joins them to the log row.
	if attr(c.Attributes, "agentcc.trace_id").GetStringValue() != parent.TraceID {
		t.Fatalf("child agentcc.trace_id = %v", attr(c.Attributes, "agentcc.trace_id"))
	}
}

// A SERVER span that answered a 4xx is UNSET on the wire (HTTP semantic
// conventions), not ERROR and not OK.
func TestEncodeUnsetStatus(t *testing.T) {
	s := NewSpan("chat gpt-4o", "agentcc-gateway")
	s.Kind = KindServer
	s.Status = StatusUnset.String()
	s.SetAttribute("error.message", "invalid_api_key")
	s.End()
	if got := encodeSpan(s).Status.Code; got != tracepb.Status_STATUS_CODE_UNSET {
		t.Fatalf("status = %v, want UNSET", got)
	}
}
