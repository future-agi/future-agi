package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"go.opentelemetry.io/collector/pdata/pcommon"
)

const deletedTracesProject = "11111111-1111-1111-1111-111111111111"

type stubDeletedTraceLookup struct {
	deleted map[string]map[string]time.Time
	err     error
}

func (s *stubDeletedTraceLookup) DeletedTraces(_ context.Context, projectID string, traceIDs []string) (map[string]time.Time, error) {
	if s.err != nil {
		return nil, s.err
	}
	out := make(map[string]time.Time)
	for _, tid := range traceIDs {
		if at, ok := s.deleted[projectID][tid]; ok {
			out[tid] = at
		}
	}
	return out, nil
}

// drainDeletedTraces drains rows, with a curated trace row for each of their
// traces, through a server with lookup, 5 seconds after it parked them. It
// returns the sorted ids of the spans and of the traces it stored, and the
// server.
func drainDeletedTraces(t *testing.T, lookup DeletedTraceLookup, rows []map[string]any) (spans, traces []string, s *Server) {
	t.Helper()
	var mu sync.Mutex
	ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		q := r.URL.Query().Get("query")
		mu.Lock()
		defer mu.Unlock()
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			var row map[string]any
			if json.Unmarshal([]byte(line), &row) != nil {
				continue
			}
			id, _ := row["id"].(string)
			if strings.Contains(q, "INTO spans") {
				spans = append(spans, id)
			} else if strings.Contains(q, "INTO traces") {
				traces = append(traces, id)
			}
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer ch.Close()
	writer, err := chwriter.New(chwriter.Config{
		URL:            ch.URL,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("chwriter.New: %v", err)
	}
	now := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	writer.SetClock(func() time.Time { return now })
	s = New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(lookup))
	curated := curatedwriter.NewBatch()
	for _, row := range rows {
		curated.AddTrace(curatedwriter.Trace{ProjectID: deletedTracesProject, ID: row["trace_id"].(string), Name: "t"})
	}
	s.enqueue(rows, curated)
	now = now.Add(5 * time.Second)
	s.drainNow(context.Background())
	mu.Lock()
	defer mu.Unlock()
	sort.Strings(spans)
	sort.Strings(traces)
	return spans, traces, s
}

func deletedTracesRow(traceID, id string, start any) map[string]any {
	if at, ok := start.(time.Time); ok {
		start = at.UTC().Format(observedcatalog.TimeLayout)
	}
	return map[string]any{"project_id": deletedTracesProject, "trace_id": traceID, "id": id, "start_time": start}
}

func TestDrainDropsSpansAndCuratedTracesForDeletedTraces(t *testing.T) {
	at := time.Date(2026, 12, 24, 10, 0, 0, 0, time.UTC)
	lookup := &stubDeletedTraceLookup{deleted: map[string]map[string]time.Time{
		deletedTracesProject: {"trace-deleted": at},
	}}
	spans, traces, s := drainDeletedTraces(t, lookup, []map[string]any{
		deletedTracesRow("trace-deleted", "late-root", at.Add(-time.Hour)),
		deletedTracesRow("trace-deleted", "late-child", at),
		deletedTracesRow("trace-live", "span-live", at.Add(-time.Hour)),
	})
	if want := []string{"span-live"}; !reflect.DeepEqual(spans, want) {
		t.Fatalf("spans=%v, want %v", spans, want)
	}
	if want := []string{"trace-live"}; !reflect.DeepEqual(traces, want) {
		t.Fatalf("traces=%v, want %v", traces, want)
	}
	if got := s.deletedTraceSpans.Load(); got != 2 {
		t.Fatalf("counted %d spans left out, want 2", got)
	}
	if got := s.writer.MetricsSnapshot(); got.QueueDepth != 0 || got.IngestLagSeconds != 5 {
		t.Fatalf("partial delete changed queue metrics %+v, want zero depth and preserved lag", got)
	}
}

// A trace id can be used again after its trace was deleted: of a conversation
// that goes on under the same id, everything in the batch is stored, with a
// root span that started before the deletion.
func TestDrainKeepsTraceThatGoesOnAfterItsDeletion(t *testing.T) {
	at := time.Date(2026, 12, 24, 10, 0, 0, 0, time.UTC)
	lookup := &stubDeletedTraceLookup{deleted: map[string]map[string]time.Time{
		deletedTracesProject: {"conversation": at, "used-again": at, "no-start-time": at},
	}}
	spans, traces, s := drainDeletedTraces(t, lookup, []map[string]any{
		deletedTracesRow("conversation", "a-root", at.Add(-time.Hour)),
		deletedTracesRow("conversation", "b-next-turn", at.Add(time.Second)),
		deletedTracesRow("used-again", "c-root", at.Add(time.Microsecond)),
		deletedTracesRow("no-start-time", "d-span", nil),
	})
	if want := []string{"a-root", "b-next-turn", "c-root", "d-span"}; !reflect.DeepEqual(spans, want) {
		t.Fatalf("spans=%v, want %v", spans, want)
	}
	if want := []string{"conversation", "no-start-time", "used-again"}; !reflect.DeepEqual(traces, want) {
		t.Fatalf("traces=%v, want %v", traces, want)
	}
	if got := s.deletedTraceSpans.Load(); got != 0 {
		t.Fatalf("counted %d spans left out, want 0", got)
	}
}

// A trace that ended long before its deletion and is sent again right after it,
// such as a repeated import, is stored. Spans that ended shortly before the
// deletion or after it are a retry or late, and stay out. A span sent without
// an end time does not tell, and stays out too.
func TestDrainKeepsOldTraceSentAgainAfterItsDeletion(t *testing.T) {
	at := time.Now().Add(-time.Minute)
	day := at.Add(-24 * time.Hour)
	const traceID = "aa000000-0000-0000-0000-000000000000" // the trace id of makeTraces
	for _, tc := range []struct {
		name       string
		start, end time.Time
		stored     bool
	}{
		{"repeated-import", day, day.Add(time.Minute), true},
		{"just-outside-the-window", day, at.Add(-chwriter.DeletedTraceWindow - time.Second), true},
		{"just-inside-the-window", day, at.Add(-chwriter.DeletedTraceWindow + time.Second), false},
		{"exporter-retry", at.Add(-3 * time.Second), at.Add(-2 * time.Second), false},
		{"late-root", at.Add(-time.Hour), at.Add(time.Second), false},
		{"no-end-time", day, time.Unix(0, 0), false},
		{"no-times", time.Unix(0, 0), time.Unix(0, 0), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			traces := makeTraces(tc.name, deletedTracesProject)
			rs := traces.ResourceSpans().At(0)
			rs.Resource().Attributes().PutStr("project_name", "agent-proj")
			span := rs.ScopeSpans().At(0).Spans().At(0)
			span.SetStartTimestamp(pcommon.NewTimestampFromTime(tc.start))
			span.SetEndTimestamp(pcommon.NewTimestampFromTime(tc.end))

			ch, writer := newCHBodies(t)
			s := New(Config{BatchMaxRows: 1 << 30}, writer, nil, &payloadUsage{}, nil, WithDeletedTraceLookup(
				&stubDeletedTraceLookup{deleted: map[string]map[string]time.Time{deletedTracesProject: {traceID: at}}}))
			postTestOTLP(t, s, testOrgID, deletedTracesProject, protoBody(t, traces))
			s.drainNow(context.Background())
			ch.mu.Lock()
			defer ch.mu.Unlock()
			if got := len(ch.tables["spans"]) == 1; got != tc.stored {
				t.Fatalf("stored=%v, want %v", got, tc.stored)
			}
			if got := s.deletedTraceSpans.Load() == 0; got != tc.stored {
				t.Fatalf("counted %d spans left out, stored=%v", s.deletedTraceSpans.Load(), tc.stored)
			}
		})
	}
}

func TestDrainAllDeletedRowsClearsQueueLag(t *testing.T) {
	ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer ch.Close()
	writer, err := chwriter.New(chwriter.Config{URL: ch.URL, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	now := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	writer.SetClock(func() time.Time { return now })
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(&stubDeletedTraceLookup{
		deleted: map[string]map[string]time.Time{deletedTracesProject: {"deleted": now}},
	}))
	s.enqueue([]map[string]any{deletedTracesRow("deleted", "one", now.Add(-time.Hour))}, nil)
	now = now.Add(5 * time.Second)
	s.drainNow(context.Background())
	if got := writer.MetricsSnapshot(); got.QueueDepth != 0 || got.IngestLagSeconds != 0 {
		t.Fatalf("all deleted rows left queue metrics %+v, want zero depth and lag", got)
	}
}

func TestDrainKeepsBatchWhenDeletedTraceLookupFails(t *testing.T) {
	spans, _, _ := drainDeletedTraces(t, &stubDeletedTraceLookup{err: errors.New("clickhouse read timeout")},
		[]map[string]any{deletedTracesRow("trace-live", "span-live", time.Now())})
	if want := []string{"span-live"}; !reflect.DeepEqual(spans, want) {
		t.Fatalf("spans=%v, want %v", spans, want)
	}
}

// TestDeletedTraceLookupReadsLatestSpanState asks a real ClickHouse with the
// canonical spans table which traces are deleted.
func TestDeletedTraceLookupReadsLatestSpanState(t *testing.T) {
	origin := observedIntegrationOrigin(t)
	database := "deleted_traces_" + fmt.Sprint(time.Now().UnixNano())
	observedDatabases(t, origin, database)
	user, password := observedTestCredentials()
	writer, err := chwriter.New(chwriter.Config{URL: origin, Database: database, Table: "spans", Username: user, Password: password,
		RequestTimeout: 10 * time.Second, DeadLetterFile: filepath.Join(t.TempDir(), "dl.jsonl")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { writer.Close() })

	now := time.Now().UTC().Truncate(time.Microsecond)
	// put writes one version of a span; each call is its own part.
	put := func(traceID, id, kind string, deleted int, written time.Time) {
		t.Helper()
		observedLocalSQL(t, origin, database, fmt.Sprintf(
			"INSERT INTO spans (project_id, observation_type, service_name, start_time, trace_id, id, is_deleted, _version)"+
				" VALUES ('%s', '%s', 'svc', '%s', '%s', '%s', %d, %d)",
			deletedTracesProject, kind, now.Add(-time.Hour).Format(observedcatalog.TimeLayout), traceID, id, deleted, written.UnixNano()))
	}
	hourAgo, justNow := now.Add(-time.Hour), now.Add(-time.Minute)
	put("live", "s1", "llm", 0, hourAgo)
	put("deleted", "s1", "llm", 0, hourAgo)
	put("deleted", "s1", "llm", 1, justNow)
	put("deleted", "s2", "tool", 0, hourAgo)
	put("deleted", "s2", "tool", 1, justNow.Add(time.Second))
	// The span's type changed: a tombstone at the old position, live at the new.
	put("moved-span", "s1", "unknown", 0, hourAgo)
	put("moved-span", "s1", "unknown", 1, justNow)
	put("moved-span", "s1", "llm", 0, justNow.Add(time.Nanosecond))
	// Deleted, then sent again.
	put("sent-again", "s1", "llm", 0, hourAgo)
	put("sent-again", "s1", "llm", 1, justNow)
	put("sent-again", "s2", "llm", 0, justNow.Add(time.Second))
	put("deleted-long-ago", "s1", "llm", 0, now.Add(-48*time.Hour))
	put("deleted-long-ago", "s1", "llm", 1, now.Add(-24*time.Hour))

	got, err := writer.DeletedTraces(context.Background(), deletedTracesProject,
		[]string{"live", "deleted", "moved-span", "sent-again", "deleted-long-ago", "never-stored"})
	if err != nil {
		t.Fatal(err)
	}
	if want := map[string]time.Time{"deleted": justNow.Add(time.Second)}; !reflect.DeepEqual(got, want) {
		t.Fatalf("deleted=%v, want %v", got, want)
	}
}
