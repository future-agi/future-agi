package server

import (
	"bytes"
	"context"
	"encoding/hex"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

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
	return protoBody(t, td)
}

// postWithKeyType is postTestOTLP with a key of the given type.
func postWithKeyType(t *testing.T, srv *Server, keyType string, body []byte) {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
	r.Header.Set("Content-Type", "application/x-protobuf")
	r = r.WithContext(auth.WithResolvedContext(r.Context(), &auth.ResolveResult{
		OrgID: testOrgID, WorkspaceID: "88888888-8888-4888-8888-888888888888", KeyType: keyType,
		Projects: map[string]string{"agent-proj": testProjectID},
	}, "test-key"))
	w := httptest.NewRecorder()
	srv.handleHTTPTraces(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("POST /v1/traces status=%d body=%s", w.Code, w.Body.String())
	}
}

// chunkEnv is a collector that writes its usage events to a test Redis.
type chunkEnv struct {
	rdb *redis.Client
	srv *Server
}

// newChunkEnv bills testOrgID in mode: "storage" or "events".
func newChunkEnv(t *testing.T, mode string) *chunkEnv {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	if err := rdb.Set(context.Background(), "tracing_billing_mode:"+testOrgID, mode, time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	usage := auth.NewUsageEmitter(rdb, nil, slog.New(slog.NewTextHandler(io.Discard, nil)), 1000)
	_, writer := newCHBodies(t)
	return &chunkEnv{rdb: rdb, srv: New(Config{BatchMaxRows: 1000, BatchMaxAge: time.Minute}, writer, nil, usage, NoopMetering{})}
}

func (e *chunkEnv) post(t *testing.T, body []byte) {
	t.Helper()
	postTestOTLP(t, e.srv, testOrgID, testProjectID, body)
}

func (e *chunkEnv) stream(t *testing.T) []redis.XMessage {
	t.Helper()
	entries, err := e.rdb.XRange(context.Background(), "usage:events", "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	return entries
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

// traceOnlyEventID is the event id made of a trace id alone.
func traceOnlyEventID(trace pcommon.TraceID) string {
	return uuid.NewSHA1(uuid.MustParse("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71"),
		[]byte(testOrgID+":"+hex.EncodeToString(trace[:]))).String()
}

// A long trace is exported in several requests. Each chunk is billed for its
// own bytes; the same chunk sent again, in whatever span order, is not.
func TestEveryChunkOfATraceIsBilledOnce(t *testing.T) {
	first := chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{1, 2, false})
	resent := chunkBody(t, chunkSpan{1, 2, false}, chunkSpan{1, 1, false})
	second := chunkBody(t, chunkSpan{1, 3, false})
	last := chunkBody(t, chunkSpan{1, 4, true})
	e := newChunkEnv(t, "storage")
	for _, body := range [][]byte{first, second, first, resent, last} {
		e.post(t, body)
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
	traceEvent := traceOnlyEventID(chunkTraceID(1))
	for _, rootArrives := range []bool{true, false} {
		t.Run(fmt.Sprintf("root arrives %t", rootArrives), func(t *testing.T) {
			e := newChunkEnv(t, "events")
			bodies := [][]byte{
				chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{1, 2, false}),
				chunkBody(t, chunkSpan{1, 3, false}),
				chunkBody(t, chunkSpan{1, 4, rootArrives}),
			}
			for range 2 { // each is sent twice
				for _, body := range bodies {
					e.post(t, body)
				}
			}
			entries := e.stream(t)
			if got := billedTotal(t, entries); got != 5 {
				t.Fatalf("billed %d units, want 1 trace + 4 spans", got)
			}
			traces := 0
			for _, m := range entries {
				if eventID(m) != traceEvent {
					continue
				}
				traces++
				if m.Values["amount"] != "1" {
					t.Fatalf("the trace's event is always the same: amount %v", m.Values["amount"])
				}
			}
			if traces != 6 {
				t.Fatalf("%d events for the trace, want one for each request", traces)
			}
		})
	}
}

// An org that pays for bytes gets one event for each request, as before.
func TestStorageModeSendsNoEventForTheTrace(t *testing.T) {
	e := newChunkEnv(t, "storage")
	e.post(t, chunkBody(t, chunkSpan{1, 1, true}))
	if entries := e.stream(t); len(entries) != 1 || entries[0].Values["event_type"] != "observe_add" {
		t.Fatalf("events %v, want one observe_add", entries)
	}
}

// A request with several traces is billed as before: every trace in it counts,
// with or without its root, under a random event id.
func TestRequestWithSeveralTracesIsBilledAsBefore(t *testing.T) {
	e := newChunkEnv(t, "events")
	body := chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{2, 2, false}, chunkSpan{2, 3, true})
	e.post(t, body)
	e.post(t, body)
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
	e := newChunkEnv(t, "storage")
	body := chunkBody(t, chunkSpan{1, 1, true})
	postWithKeyType(t, e.srv, auth.KeyTypePlatformEmit, body)
	postWithKeyType(t, e.srv, auth.KeyTypePlatformEmit, body)
	postWithKeyType(t, e.srv, "user", body)
	entries := e.stream(t)
	if len(entries) != 3 {
		t.Fatalf("events %d, want 3", len(entries))
	}
	want := traceOnlyEventID(chunkTraceID(1))
	if eventID(entries[0]) != want || eventID(entries[1]) != want {
		t.Fatalf("event ids %s, %s, want %s", eventID(entries[0]), eventID(entries[1]), want)
	}
	if eventID(entries[2]) == want {
		t.Fatal("only the platform's own key keeps the id made of the trace alone")
	}
}
