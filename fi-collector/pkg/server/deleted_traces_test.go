package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

type stubDeletedTraceLookup struct {
	deleted map[string]map[string]bool
	err     error
}

func (s *stubDeletedTraceLookup) DeletedTraces(_ context.Context, projectID string, traceIDs []string) (map[string]bool, error) {
	if s.err != nil {
		return nil, s.err
	}
	out := make(map[string]bool)
	for _, tid := range traceIDs {
		if s.deleted[projectID][tid] {
			out[tid] = true
		}
	}
	return out, nil
}

func TestDrainDropsSpansAndCuratedTracesForDeletedTraces(t *testing.T) {
	var mu sync.Mutex
	var insertedSpans []string
	var insertedTraces []string

	ch := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		q := r.URL.Query().Get("query")
		mu.Lock()
		defer mu.Unlock()
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			if line == "" {
				continue
			}
			var row map[string]any
			if err := json.Unmarshal([]byte(line), &row); err != nil {
				continue
			}
			tid, _ := row["trace_id"].(string)
			if strings.Contains(q, "INTO spans") {
				insertedSpans = append(insertedSpans, tid)
			} else if strings.Contains(q, "INTO curated_traces") {
				insertedTraces = append(insertedTraces, tid)
			}
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer ch.Close()

	writer, err := tdbwriter.New(tdbwriter.Config{
		URL:            ch.URL,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("tdbwriter.New: %v", err)
	}
	now := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	writer.SetClock(func() time.Time { return now })

	const projID = "11111111-1111-1111-1111-111111111111"
	lookup := &stubDeletedTraceLookup{
		deleted: map[string]map[string]bool{
			projID: {"trace-deleted": true},
		},
	}
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(lookup))

	batch := []map[string]any{
		{"project_id": projID, "trace_id": "trace-deleted", "id": "span-del"},
		{"project_id": projID, "trace_id": "trace-live", "id": "span-live"},
	}
	curated := curatedwriter.NewBatch()
	curated.AddTrace(curatedwriter.Trace{ProjectID: projID, ID: "trace-deleted", Name: "del"})
	curated.AddTrace(curatedwriter.Trace{ProjectID: projID, ID: "trace-live", Name: "live"})

	s.enqueue(batch, curated)
	now = now.Add(5 * time.Second)
	s.drainNow(context.Background())
	if got := writer.MetricsSnapshot(); got.QueueDepth != 0 || got.IngestLagSeconds != 5 {
		t.Fatalf("partial delete changed queue metrics %+v, want zero depth and preserved lag", got)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(insertedSpans) != 1 || insertedSpans[0] != "trace-live" {
		t.Fatalf("insertedSpans=%v, want [trace-live]", insertedSpans)
	}
	if len(insertedTraces) != 1 || insertedTraces[0] != "trace-live" {
		t.Fatalf("insertedTraces=%v, want [trace-live]", insertedTraces)
	}
}

func TestDrainAllDeletedRowsClearsQueueLag(t *testing.T) {
	ch := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer ch.Close()
	writer, err := tdbwriter.New(tdbwriter.Config{URL: ch.URL, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	now := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	writer.SetClock(func() time.Time { return now })
	project := "11111111-1111-1111-1111-111111111111"
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(&stubDeletedTraceLookup{
		deleted: map[string]map[string]bool{project: {"deleted": true}},
	}))
	s.enqueue([]map[string]any{{"project_id": project, "trace_id": "deleted", "id": "one"}}, nil)
	now = now.Add(5 * time.Second)
	s.drainNow(context.Background())
	if got := writer.MetricsSnapshot(); got.QueueDepth != 0 || got.IngestLagSeconds != 0 {
		t.Fatalf("all deleted rows left queue metrics %+v, want zero depth and lag", got)
	}
}

// A failed lookup lets deleted traces back in, so it is logged once a minute
// per reason and counted, and the drain still stores the spans. A missing
// deleted_traces table never heals by itself: that is an ERROR.
func TestDrainReportsFailedDeletedTraceLookup(t *testing.T) {
	for _, tc := range []struct {
		name          string
		answer        func(w http.ResponseWriter)
		level, reason string
	}{
		{"table missing", func(w http.ResponseWriter) {
			http.Error(w, "Code: 60. Table default.deleted_traces does not exist", http.StatusNotFound)
		}, "ERROR", "table_missing"},
		{"server error", func(w http.ResponseWriter) {
			w.Header().Set("X-TrajectDB-Error-Class", "io")
			http.Error(w, "disk", http.StatusInternalServerError)
		}, "WARN", "trajectdb_error"},
		{"unreadable answer", func(w http.ResponseWriter) { _, _ = io.WriteString(w, "not rows") }, "WARN", "lookup_failed"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !tdbtest.IsInsert(r) {
					tc.answer(w)
				}
			}))
			defer db.Close()
			writer := newSpanTestWriter(t, db.URL, t.TempDir()+"/dl.jsonl")
			defer writer.Close()
			var logs bytes.Buffer
			s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(writer), WithLogger(slog.New(slog.NewJSONHandler(&logs, nil))))
			for range 3 {
				s.enqueue([]map[string]any{{"project_id": calProject, "trace_id": "trace", "id": "span"}}, nil)
				s.drainNow(context.Background())
			}
			lines := logEvents(t, logs.String(), "deleted_trace_lookup_failed")
			if len(lines) != 1 || lines[0]["level"] != tc.level || lines[0]["reason"] != tc.reason || lines[0]["project_id"] != calProject {
				t.Fatalf("log lines %v, want one %s with reason %s", lines, tc.level, tc.reason)
			}
			if st := writer.Snapshot(); st.RowsInserted != 3 || st.DeletedTraceLookupFailures != 3 {
				t.Fatalf("stats %+v, want 3 rows inserted and 3 failed lookups", st)
			}
		})
	}
}

func TestDrainKeepsBatchWhenDeletedTraceLookupFails(t *testing.T) {
	var mu sync.Mutex
	var insertedSpans []string

	ch := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		defer mu.Unlock()
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			if line == "" {
				continue
			}
			var row map[string]any
			if err := json.Unmarshal([]byte(line), &row); err == nil {
				if tid, ok := row["trace_id"].(string); ok {
					insertedSpans = append(insertedSpans, tid)
				}
			}
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer ch.Close()

	writer, err := tdbwriter.New(tdbwriter.Config{
		URL:            ch.URL,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("tdbwriter.New: %v", err)
	}

	const projID = "11111111-1111-1111-1111-111111111111"
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(&stubDeletedTraceLookup{
		err: errors.New("read timeout"),
	}))

	s.enqueue([]map[string]any{
		{"project_id": projID, "trace_id": "trace-live", "id": "span-live"},
	}, nil)
	s.drainNow(context.Background())

	mu.Lock()
	defer mu.Unlock()
	if len(insertedSpans) != 1 || insertedSpans[0] != "trace-live" {
		t.Fatalf("insertedSpans=%v, want [trace-live]", insertedSpans)
	}
}
