package server

import (
	"context"
	"io"
	"log/slog"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

func TestCountDistinctTracesEmpty(t *testing.T) {
	traces := ptrace.NewTraces()
	if n := countDistinctTraces(traces); n != 0 {
		t.Errorf("empty traces: got %d, want 0", n)
	}
}

func TestCountDistinctTracesSingle(t *testing.T) {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	ss := rs.ScopeSpans().AppendEmpty()
	span := ss.Spans().AppendEmpty()
	span.SetTraceID(pcommon.TraceID([16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}))

	if n := countDistinctTraces(traces); n != 1 {
		t.Errorf("single span: got %d, want 1", n)
	}
}

func TestCountDistinctTracesMultipleSpansSameTrace(t *testing.T) {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	ss := rs.ScopeSpans().AppendEmpty()
	tid := pcommon.TraceID([16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16})

	for i := 0; i < 5; i++ {
		span := ss.Spans().AppendEmpty()
		span.SetTraceID(tid)
		span.SetSpanID(pcommon.SpanID([8]byte{byte(i), 0, 0, 0, 0, 0, 0, 0}))
	}

	if n := countDistinctTraces(traces); n != 1 {
		t.Errorf("5 spans same trace: got %d, want 1", n)
	}
}

func TestCountDistinctTracesMultipleTraces(t *testing.T) {
	traces := ptrace.NewTraces()

	for i := 0; i < 3; i++ {
		rs := traces.ResourceSpans().AppendEmpty()
		ss := rs.ScopeSpans().AppendEmpty()
		span := ss.Spans().AppendEmpty()
		tid := [16]byte{}
		tid[0] = byte(i + 1)
		span.SetTraceID(pcommon.TraceID(tid))
	}

	if n := countDistinctTraces(traces); n != 3 {
		t.Errorf("3 distinct traces: got %d, want 3", n)
	}
}

func TestCountDistinctTracesDuplicatesAcrossResourceSpans(t *testing.T) {
	traces := ptrace.NewTraces()
	tid := pcommon.TraceID([16]byte{0xAA, 0xBB})

	// Same trace ID in two different ResourceSpans
	for i := 0; i < 2; i++ {
		rs := traces.ResourceSpans().AppendEmpty()
		ss := rs.ScopeSpans().AppendEmpty()
		span := ss.Spans().AppendEmpty()
		span.SetTraceID(tid)
		span.SetSpanID(pcommon.SpanID([8]byte{byte(i)}))
	}

	if n := countDistinctTraces(traces); n != 1 {
		t.Errorf("same trace across resource spans: got %d, want 1", n)
	}
}

func TestCheckUsageNilMetering(t *testing.T) {
	s := &Server{metering: nil}
	check, ok := s.checkUsage(context.Background())
	if !ok || !check.Allowed {
		t.Fatal("nil metering must return allowed=true")
	}
}

func TestCheckUsageNoAuthContext(t *testing.T) {
	s := &Server{metering: &auth.Metering{}}
	check, ok := s.checkUsage(context.Background())
	if !ok || !check.Allowed {
		t.Fatal("no auth context must return allowed=true")
	}
}

func TestEmitUsageNilUsage(t *testing.T) {
	s := &Server{usage: nil}
	// Must not panic
	s.emitUsage(context.Background(), ptrace.NewTraces())
}

func TestEmitUsageNoAuthContext(t *testing.T) {
	s := &Server{usage: &auth.UsageEmitter{}}
	// Must not panic — no auth result in context
	s.emitUsage(context.Background(), ptrace.NewTraces())
}

func TestCountDistinctTracesMultipleScopeSpans(t *testing.T) {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()

	tid1 := pcommon.TraceID([16]byte{1})
	tid2 := pcommon.TraceID([16]byte{2})

	ss1 := rs.ScopeSpans().AppendEmpty()
	ss1.Spans().AppendEmpty().SetTraceID(tid1)

	ss2 := rs.ScopeSpans().AppendEmpty()
	ss2.Spans().AppendEmpty().SetTraceID(tid2)

	ss3 := rs.ScopeSpans().AppendEmpty()
	ss3.Spans().AppendEmpty().SetTraceID(tid1) // duplicate

	if n := countDistinctTraces(traces); n != 2 {
		t.Errorf("2 traces across 3 scope spans: got %d, want 2", n)
	}
}

func TestDistinctTraceIDsReturnsSingleID(t *testing.T) {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	ss := rs.ScopeSpans().AppendEmpty()
	tid := [16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}
	// two spans, same trace -> one distinct id (the billing dedup key for a call)
	ss.Spans().AppendEmpty().SetTraceID(pcommon.TraceID(tid))
	ss.Spans().AppendEmpty().SetTraceID(pcommon.TraceID(tid))

	ids := distinctTraceIDs(traces)
	if len(ids) != 1 {
		t.Fatalf("got %d distinct ids, want 1", len(ids))
	}
	if ids[0] != tid {
		t.Errorf("distinct id = %x, want %x", ids[0], tid)
	}
}

func TestDistinctTraceIDsMultiple(t *testing.T) {
	traces := ptrace.NewTraces()
	for i := 0; i < 3; i++ {
		rs := traces.ResourceSpans().AppendEmpty()
		ss := rs.ScopeSpans().AppendEmpty()
		tid := [16]byte{}
		tid[0] = byte(i + 1)
		ss.Spans().AppendEmpty().SetTraceID(pcommon.TraceID(tid))
	}
	if got := len(distinctTraceIDs(traces)); got != 3 {
		t.Errorf("got %d distinct ids, want 3", got)
	}
}

// A simulated run's spans are billed like any others: converting the payload
// leaves the span and trace counts that emitUsage bills untouched.
func TestConvertLeavesTheBilledPayloadUnchanged(t *testing.T) {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	ra := rs.Resource().Attributes()
	ra.PutStr("fi.project_id", "44444444-4444-4444-8444-444444444444")
	ra.PutStr("fi.org_id", "33333333-3333-4333-8333-333333333333")
	ra.PutStr("project_type", "observe")
	ra.PutStr("fi.simulation.origin", "simulation")
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	for i, tr := range []byte{1, 1, 2} {
		sp := spans.AppendEmpty()
		sp.SetTraceID(pcommon.TraceID([16]byte{0x61, tr}))
		sp.SetSpanID(pcommon.SpanID([8]byte{0x51, byte(i + 1)}))
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
		sp.Attributes().PutStr("user.id", "usage-user@example.test")
		sp.Attributes().PutStr("session.id", "usage-session-1")
	}

	if _, _, err := chexp.ConvertWithIdentities(context.Background(), traces, nil); err != nil {
		t.Fatal(err)
	}
	if got := traces.SpanCount(); got != 3 {
		t.Errorf("span count after conversion = %d, want 3", got)
	}
	if got := countDistinctTraces(traces); got != 2 {
		t.Errorf("trace count after conversion = %d, want 2", got)
	}
}

func TestOrgScopedBillingKey(t *testing.T) {
	if got := orgScopedBillingKey("org-a", ""); got != "" {
		t.Fatalf("empty traceKey = %q, want empty", got)
	}
	if got := orgScopedBillingKey("", "trace-1"); got != "trace-1" {
		t.Fatalf("empty orgID = %q, want trace-1", got)
	}
	a := orgScopedBillingKey("org-a", "trace-1")
	b := orgScopedBillingKey("org-b", "trace-1")
	if a == b || a != "org-a:trace-1" || b != "org-b:trace-1" {
		t.Fatalf("org-scoped keys = (%q, %q), want distinct org-prefixed keys", a, b)
	}
}

// TestUsageEventIDsIsolatedByOrgSameTraceID verifies that two organizations
// sending the same client-chosen trace id receive distinct usage event_ids,
// while a re-export from the same organization repeats its event_id.
func TestUsageEventIDsIsolatedByOrgSameTraceID(t *testing.T) {
	const (
		orgA = "00000000-0000-4000-8000-0000000000a1"
		orgB = "00000000-0000-4000-8000-0000000000b2"
		pidA = "11111111-1111-4111-8111-1111111111a1"
		pidB = "11111111-1111-4111-8111-1111111111b2"
	)
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	usage := auth.NewUsageEmitter(rdb, nil, slog.New(slog.NewTextHandler(io.Discard, nil)), 100)
	_, writer := newCHBodies(t)
	srv := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}, writer, nil, usage, NoopMetering{})

	sharedTrace := func(projectID string, spanByte byte) []byte {
		traces := makeTraces("shared-trace", projectID)
		rs := traces.ResourceSpans().At(0)
		rs.Resource().Attributes().PutStr("project_name", "agent-proj")
		sp := rs.ScopeSpans().At(0).Spans().At(0)
		sp.SetTraceID(pcommon.TraceID([16]byte{0xaa, 0x01}))
		sp.SetSpanID(pcommon.SpanID([8]byte{spanByte}))
		return protoBody(t, traces)
	}

	postTestOTLP(t, srv, orgA, pidA, sharedTrace(pidA, 0x01))
	postTestOTLP(t, srv, orgB, pidB, sharedTrace(pidB, 0x02))
	postTestOTLP(t, srv, orgA, pidA, sharedTrace(pidA, 0x01))

	events, err := rdb.XRange(context.Background(), "usage:events", "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	if len(events) != 3 {
		t.Fatalf("usage events = %d, want 3", len(events))
	}
	idA1, _ := events[0].Values["event_id"].(string)
	idB, _ := events[1].Values["event_id"].(string)
	idA2, _ := events[2].Values["event_id"].(string)
	if idA1 == "" || idB == "" {
		t.Fatalf("missing event_id in usage events: %v", events)
	}
	if idA1 == idB {
		t.Fatalf("two organizations with the same trace_id shared event_id %q", idA1)
	}
	if idA1 != idA2 {
		t.Fatalf("same organization re-export changed event_id: %q vs %q", idA1, idA2)
	}
	if events[0].Values["org_id"] != orgA || events[1].Values["org_id"] != orgB {
		t.Fatalf("org_ids = (%v, %v), want (%s, %s)", events[0].Values["org_id"], events[1].Values["org_id"], orgA, orgB)
	}
}
