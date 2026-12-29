package server

import (
	"bytes"
	"context"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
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
	wire, err := ptraceotlp.NewExportRequestFromTraces(td).MarshalProto()
	if err != nil {
		t.Fatal(err)
	}
	return wire
}

// postWithKeyType is postTrajOTLP with a key of the given type.
func postWithKeyType(t *testing.T, srv *Server, keyType string, body []byte) {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
	r.Header.Set("Content-Type", "application/x-protobuf")
	r = r.WithContext(auth.WithResolvedContext(r.Context(), &auth.ResolveResult{
		OrgID: trajTestOID, WorkspaceID: "88888888-8888-4888-8888-888888888888", KeyType: keyType,
		Projects: map[string]string{"agent-proj": trajTestPID},
	}, "test-key"))
	w := httptest.NewRecorder()
	srv.handleHTTPTraces(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("POST /v1/traces status=%d body=%s", w.Code, w.Body.String())
	}
}

func eventID(m redis.XMessage) string { return m.Values["event_id"].(string) }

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
		amount, err := strconv.ParseInt(m.Values["amount"].(string), 10, 64)
		if err != nil {
			t.Fatal(err)
		}
		total += amount
	}
	return total
}

func chunkUsage(e *billingEnv) *auth.UsageEmitter {
	return auth.NewUsageEmitter(e.rdb, nil, e.log, 1000)
}

// A long trace is exported in several requests. Each chunk is billed for its
// own bytes; the same chunk sent again, in whatever span order, is not.
func TestEveryChunkOfATraceIsBilledOnce(t *testing.T) {
	first := chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{1, 2, false})
	resent := chunkBody(t, chunkSpan{1, 2, false}, chunkSpan{1, 1, false})
	second := chunkBody(t, chunkSpan{1, 3, false})
	last := chunkBody(t, chunkSpan{1, 4, true})
	for name, cfg := range map[string]trajectory.Config{"store off": {}, "store on": storageCfg()} {
		t.Run(name, func(t *testing.T) {
			e := newBillingEnv(t)
			pod := e.pod(t, chunkUsage(e), cfg.Normalize())
			for _, body := range [][]byte{first, second, first, resent, last} {
				postTrajOTLP(t, pod, trajTestOID, trajTestPID, body)
			}
			entries := e.stream(t)
			if len(entries) != 5 {
				t.Fatalf("events %d, want one per request", len(entries))
			}
			ids := map[string]bool{}
			var want int64
			for _, i := range []int{0, 1, 4} {
				ids[eventID(entries[i])] = true
				amount, _ := entryProps(t, entries[i])
				want += amount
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
		})
	}
}

// Both paths that bill a request give the same chunk the same event id: a retry
// may take the other one. Each deduplicated chunk also holds its own claim.
func TestChunkKeepsItsEventIDOnEitherBillingPath(t *testing.T) {
	e := newBillingEnv(t)
	off := e.pod(t, chunkUsage(e), trajectory.Config{}.Normalize())
	on := e.pod(t, chunkUsage(e), storageCfg())
	for _, span := range []byte{0x01, 0x02} {
		body := billingTrace(t, 0x05, span, withQuestion("q"), "r", nil)
		postTrajOTLP(t, off, trajTestOID, trajTestPID, body)
		postTrajOTLP(t, on, trajTestOID, trajTestPID, body)
		on.drainNow(context.Background())
	}
	entries := e.stream(t)
	if len(entries) != 4 {
		t.Fatalf("events %d, want 4", len(entries))
	}
	if eventID(entries[0]) != eventID(entries[1]) || eventID(entries[2]) != eventID(entries[3]) {
		t.Fatal("one chunk has two event ids")
	}
	if eventID(entries[0]) == eventID(entries[2]) {
		t.Fatal("two chunks of a trace share an event id")
	}
	if _, p := entryProps(t, entries[1]); p.BillingBasis != auth.BasisDedupedStorage {
		t.Fatalf("fixture: basis %q, want the deduplicated path", p.BillingBasis)
	}
	if st := on.UsageStats(); st.Records != 2 || st.RecordsNotFirst != 0 {
		t.Fatalf("usage stats %+v, want both chunks first", st)
	}
	for _, m := range []redis.XMessage{entries[1], entries[3]} {
		if !e.mr.Exists(trajectory.BilledClaimKey(trajTestOID, eventID(m))) {
			t.Fatalf("no claim for event %s", eventID(m))
		}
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
		[]byte(trajTestOID+":"+hex.EncodeToString(trace[:]))).String()
	for store, cfg := range map[string]trajectory.Config{"store off": {}, "store on": storageCfg()} {
		for _, rootArrives := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s, root arrives %t", store, rootArrives), func(t *testing.T) {
				e := newBillingEnv(t)
				if err := e.rdb.Set(context.Background(), "tracing_billing_mode:"+trajTestOID, "events", time.Hour).Err(); err != nil {
					t.Fatal(err)
				}
				pod := e.pod(t, chunkUsage(e), cfg.Normalize())
				bodies := [][]byte{
					chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{1, 2, false}),
					chunkBody(t, chunkSpan{1, 3, false}),
					chunkBody(t, chunkSpan{1, 4, rootArrives}),
				}
				for _, body := range append(bodies, bodies...) { // each is sent twice
					postTrajOTLP(t, pod, trajTestOID, trajTestPID, body)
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
}

// An org that pays for bytes gets one event for each request, as before.
func TestStorageModeSendsNoEventForTheTrace(t *testing.T) {
	e := newBillingEnv(t)
	pod := e.pod(t, chunkUsage(e), trajectory.Config{}.Normalize())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, chunkBody(t, chunkSpan{1, 1, true}))
	if entries := e.stream(t); len(entries) != 1 || entries[0].Values["event_type"] != "observe_add" {
		t.Fatalf("events %v, want one observe_add", entries)
	}
}

// A request with several traces is billed as before: every trace in it counts,
// with or without its root, under a random event id.
func TestRequestWithSeveralTracesIsBilledAsBefore(t *testing.T) {
	e := newBillingEnv(t)
	if err := e.rdb.Set(context.Background(), "tracing_billing_mode:"+trajTestOID, "events", time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	pod := e.pod(t, chunkUsage(e), trajectory.Config{}.Normalize())
	body := chunkBody(t, chunkSpan{1, 1, false}, chunkSpan{2, 2, false}, chunkSpan{2, 3, true})
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, body)
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, body)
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
	pod := e.pod(t, chunkUsage(e), trajectory.Config{}.Normalize())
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
		[]byte(trajTestOID+":"+hex.EncodeToString(trace[:]))).String()
	if eventID(entries[0]) != want || eventID(entries[1]) != want {
		t.Fatalf("event ids %s, %s, want %s", eventID(entries[0]), eventID(entries[1]), want)
	}
	if eventID(entries[2]) == want {
		t.Fatal("only the platform's own key keeps the id made of the trace alone")
	}
}
