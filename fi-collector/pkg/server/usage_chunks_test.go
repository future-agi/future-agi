package server

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

const (
	billingTestPID = "11111111-1111-4111-8111-111111111111"
	billingTestOID = "99999999-9999-4999-8999-999999999999"
)

// lockedBuffer is a goroutine-safe log sink.
type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// billingEnv is a miniredis usage stream and a collector that bills into it.
// Usage is emitted when a request is accepted, so nothing is ever drained.
type billingEnv struct {
	rdb *redis.Client
	log *slog.Logger
}

func newBillingEnv(t *testing.T) *billingEnv {
	t.Helper()
	mr := miniredis.RunT(t)
	e := &billingEnv{rdb: redis.NewClient(&redis.Options{Addr: mr.Addr()}), log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	t.Cleanup(func() { _ = e.rdb.Close() })
	return e
}

func (e *billingEnv) pod(usage UsageEmitter) *Server {
	return New(Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}, nil, nil, usage, NoopMetering{}, WithLogger(e.log))
}

// eventsMode puts the test org on the plan that pays for traces and spans.
func (e *billingEnv) eventsMode(t *testing.T) {
	t.Helper()
	if err := e.rdb.Set(context.Background(), "tracing_billing_mode:"+billingTestOID, "events", time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
}

func (e *billingEnv) stream(t *testing.T) []redis.XMessage {
	t.Helper()
	entries, err := e.rdb.XRange(context.Background(), "usage:events", "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	return entries
}

func chunkUsage(e *billingEnv) *auth.UsageEmitter {
	return auth.NewUsageEmitter(e.rdb, nil, e.log, 1000)
}

// chunkSpan is one span of an export; root spans have no parent.
type chunkSpan struct {
	trace, span byte
	root        bool
}

func chunkTraceID(trace byte) pcommon.TraceID { return pcommon.TraceID{0xc4, trace, 15: 0x01} }

// chunkBody is one export request holding spans, in that order.
func chunkBody(t *testing.T, spans ...chunkSpan) []byte {
	t.Helper()
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("project_name", "agent-proj")
	rs.Resource().Attributes().PutStr("project_type", "observe")
	out := rs.ScopeSpans().AppendEmpty().Spans()
	for _, c := range spans {
		sp := out.AppendEmpty()
		sp.SetName("step")
		sp.SetTraceID(chunkTraceID(c.trace))
		sp.SetSpanID(pcommon.SpanID{0xc5, c.span, 7: 0x01})
		if !c.root {
			sp.SetParentSpanID(pcommon.SpanID{0xc6, 7: 0x01})
		}
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1_790_000_000, 0)))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1_790_000_001, 0)))
	}
	return marshalExport(t, td)
}

func marshalExport(t *testing.T, td ptrace.Traces) []byte {
	t.Helper()
	wire, err := ptraceotlp.NewExportRequestFromTraces(td).MarshalProto()
	if err != nil {
		t.Fatal(err)
	}
	return wire
}

// postWithKeyType posts an export as the billing test org, with a key of the
// given type.
func postWithKeyType(t *testing.T, srv *Server, keyType string, body []byte) {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
	r.Header.Set("Content-Type", "application/x-protobuf")
	r = r.WithContext(auth.WithResolvedContext(r.Context(), &auth.ResolveResult{
		OrgID: billingTestOID, WorkspaceID: "88888888-8888-4888-8888-888888888888", KeyType: keyType,
		Projects: map[string]string{"agent-proj": billingTestPID},
	}, "test-key"))
	w := httptest.NewRecorder()
	srv.handleHTTPTraces(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("POST /v1/traces status=%d body=%s", w.Code, w.Body.String())
	}
}

func postBilled(t *testing.T, srv *Server, body []byte) {
	t.Helper()
	postWithKeyType(t, srv, "", body)
}

func eventID(m redis.XMessage) string { return m.Values["event_id"].(string) }

func eventAmount(t *testing.T, m redis.XMessage) int64 {
	t.Helper()
	amount, err := strconv.ParseInt(m.Values["amount"].(string), 10, 64)
	if err != nil {
		t.Fatal(err)
	}
	return amount
}

// billedTotal is what the consumer bills: the first event of each event_id.
func billedTotal(t *testing.T, entries []redis.XMessage) int64 {
	t.Helper()
	seen := map[string]bool{}
	var total int64
	for _, m := range entries {
		if seen[eventID(m)] {
			continue
		}
		seen[eventID(m)] = true
		total += eventAmount(t, m)
	}
	return total
}

// A long trace is exported in several requests. Each chunk is billed for its
// own bytes; the same chunk sent again, in whatever span order, is not.
func TestEveryChunkOfATraceIsBilledOnce(t *testing.T) {
	first := chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{1, 2, false})
	resent := chunkBody(t, chunkSpan{1, 2, false}, chunkSpan{1, 1, false})
	second := chunkBody(t, chunkSpan{1, 3, false})
	last := chunkBody(t, chunkSpan{1, 4, true})
	e := newBillingEnv(t)
	pod := e.pod(chunkUsage(e))
	for _, body := range [][]byte{first, second, first, resent, last} {
		postBilled(t, pod, body)
	}
	entries := e.stream(t)
	if len(entries) != 5 {
		t.Fatalf("events %d, want one per request", len(entries))
	}
	ids := map[string]bool{}
	var want int64
	for _, i := range []int{0, 1, 4} {
		ids[eventID(entries[i])] = true
		want += eventAmount(t, entries[i])
	}
	if len(ids) != 3 {
		t.Fatalf("the trace's 3 chunks have %d event ids", len(ids))
	}
	if eventID(entries[2]) != eventID(entries[0]) || eventID(entries[3]) != eventID(entries[0]) {
		t.Fatal("a chunk sent again must keep its event id")
	}
	if got := billedTotal(t, entries); got != want {
		t.Fatalf("billed %d bytes, want %d, the 3 chunks", got, want)
	}
}

// An org that pays for traces and spans pays for the spans of every chunk and
// once for the trace, also when its root span never reaches us because the
// parent is in a service that does not report here. The trace's own event has
// the id that all its chunks shared before, so a trace that an older collector
// billed is not billed again.
func TestEventsModeCountsAChunkedTraceOnce(t *testing.T) {
	trace := chunkTraceID(1)
	traceEvent := uuid.NewSHA1(uuid.MustParse("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71"),
		[]byte(billingTestOID+":"+hex.EncodeToString(trace[:]))).String()
	for _, rootArrives := range []bool{true, false} {
		t.Run(fmt.Sprintf("root arrives %t", rootArrives), func(t *testing.T) {
			e := newBillingEnv(t)
			e.eventsMode(t)
			pod := e.pod(chunkUsage(e))
			bodies := [][]byte{
				chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{1, 2, false}),
				chunkBody(t, chunkSpan{1, 3, false}),
				chunkBody(t, chunkSpan{1, 4, rootArrives}),
			}
			for _, body := range append(bodies, bodies...) { // each is sent twice
				postBilled(t, pod, body)
			}
			if got := billedTotal(t, e.stream(t)); got != 5 {
				t.Fatalf("billed %d units, want 1 trace + 4 spans", got)
			}
			for _, m := range e.stream(t) {
				if eventID(m) == traceEvent && m.Values["amount"] != "1" {
					t.Fatalf("the trace's event is always the same: amount %v", m.Values["amount"])
				}
			}
		})
	}
}

// An events-mode org gets one tracing_event for the spans and one for the
// trace, with the accepted size as byte telemetry.
func TestEventsModeEventProperties(t *testing.T) {
	e := newBillingEnv(t)
	e.eventsMode(t)
	postBilled(t, e.pod(chunkUsage(e)), chunkBody(t, chunkSpan{1, 1, false}))
	entries := e.stream(t)
	if len(entries) != 2 {
		t.Fatalf("events %v, want one for the span and one for the trace", entries)
	}
	for _, m := range entries {
		if m.Values["event_type"] != "tracing_event" || m.Values["amount"] != "1" {
			t.Fatalf("event %v, want a tracing_event of 1", m.Values)
		}
	}
	var props map[string]any
	if s, _ := entries[0].Values["properties"].(string); json.Unmarshal([]byte(s), &props) != nil || props["source"] != "fi-collector" {
		t.Fatalf("events properties changed: %v", entries[0].Values["properties"])
	}
	if pb, _ := props["payload_bytes"].(float64); pb <= 0 || props["raw_bytes"] != props["payload_bytes"] {
		t.Fatalf("events byte telemetry changed: %v", props)
	}
}

// An org that pays for bytes gets one event for each request, billed on the
// bytes it sent: no billing basis is ever named.
func TestStorageModeSendsNoEventForTheTrace(t *testing.T) {
	e := newBillingEnv(t)
	postBilled(t, e.pod(chunkUsage(e)), chunkBody(t, chunkSpan{1, 1, true}))
	entries := e.stream(t)
	if len(entries) != 1 || entries[0].Values["event_type"] != "observe_add" {
		t.Fatalf("events %v, want one observe_add", entries)
	}
	if strings.Contains(entries[0].Values["properties"].(string), "billing_basis") {
		t.Fatalf("properties %v name a billing basis", entries[0].Values["properties"])
	}
}

// A request with several traces is billed as before: every trace in it counts,
// with or without its root, under a random event id.
func TestRequestWithSeveralTracesIsBilledAsBefore(t *testing.T) {
	e := newBillingEnv(t)
	e.eventsMode(t)
	pod := e.pod(chunkUsage(e))
	body := chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{2, 2, false}, chunkSpan{2, 3, true})
	postBilled(t, pod, body)
	postBilled(t, pod, body)
	entries := e.stream(t)
	if len(entries) != 2 || eventID(entries[0]) == eventID(entries[1]) {
		t.Fatalf("events %v, want 2 with random ids", entries)
	}
	if got := entries[0].Values["amount"]; got != "5" {
		t.Fatalf("amount %v, want 2 traces + 3 spans", got)
	}
}

// A call pulled from a voice provider is sent again on later polls. It keeps
// the event id made of its trace id, so a call billed before chunks had their
// own ids is not billed again.
func TestPulledCallKeepsTheEventIDOfItsTrace(t *testing.T) {
	e := newBillingEnv(t)
	pod := e.pod(chunkUsage(e))
	body := chunkBody(t, chunkSpan{1, 1, true})
	postWithKeyType(t, pod, "platform_emit", body)
	postWithKeyType(t, pod, "platform_emit", body)
	postWithKeyType(t, pod, "user", body)
	entries := e.stream(t)
	if len(entries) != 3 {
		t.Fatalf("events %d, want 3", len(entries))
	}
	trace := chunkTraceID(1)
	want := uuid.NewSHA1(uuid.MustParse("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71"),
		[]byte(billingTestOID+":"+hex.EncodeToString(trace[:]))).String()
	if eventID(entries[0]) != want || eventID(entries[1]) != want {
		t.Fatalf("event ids %s, %s, want %s", eventID(entries[0]), eventID(entries[1]), want)
	}
	if eventID(entries[2]) == want {
		t.Fatal("only the platform's own key keeps the id made of the trace alone")
	}
}

// payloadUsage records the payload bytes of EmitIngestion.
type payloadUsage struct {
	mu    sync.Mutex
	bytes []int64
}

func (u *payloadUsage) EmitIngestion(_ string, _, _ int, b int64, _ string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.bytes = append(u.bytes, b)
}

// Billed bytes are measured after conversion normalized the request: the
// fixture carries a span event attribute normalization removes, so a
// measurement before conversion would include it.
func TestRawBytesMeasuredAfterNormalization(t *testing.T) {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("project_name", "agent-proj")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetTraceID(chunkTraceID(1))
	sp.SetSpanID(pcommon.SpanID{0xc5, 7: 0x01})
	sp.Attributes().PutStr("fi.normalization.profile", "test")
	ev := sp.Events().AppendEmpty()
	ev.SetName("note")
	ev.Attributes().PutStr("custom.dropped_by_normalization", strings.Repeat("z", 800))
	body := marshalExport(t, td)
	u := &payloadUsage{}
	postBilled(t, newBillingEnv(t).pod(u), body)
	if len(u.bytes) != 1 {
		t.Fatalf("events %d, want 1", len(u.bytes))
	}
	if int(u.bytes[0]) >= len(body)-300 {
		t.Fatalf("billed %d of a %d-byte body: the 800 bytes normalization dropped must not be billed", u.bytes[0], len(body))
	}
}
