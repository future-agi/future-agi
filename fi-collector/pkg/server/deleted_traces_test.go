package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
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

	ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
			if strings.Contains(q, "INTO spans") {
				if tid, ok := row["trace_id"].(string); ok {
					insertedSpans = append(insertedSpans, tid)
				}
			} else if strings.Contains(q, "INTO traces") {
				if tid, ok := row["id"].(string); ok {
					insertedTraces = append(insertedTraces, tid)
				}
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
	s.drainNow(context.Background())

	mu.Lock()
	defer mu.Unlock()
	if len(insertedSpans) != 1 || insertedSpans[0] != "trace-live" {
		t.Fatalf("insertedSpans=%v, want [trace-live]", insertedSpans)
	}
	if len(insertedTraces) != 1 || insertedTraces[0] != "trace-live" {
		t.Fatalf("insertedTraces=%v, want [trace-live]", insertedTraces)
	}
}

func TestDrainKeepsBatchWhenDeletedTraceLookupFails(t *testing.T) {
	var mu sync.Mutex
	var insertedSpans []string

	ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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

	writer, err := chwriter.New(chwriter.Config{
		URL:            ch.URL,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("chwriter.New: %v", err)
	}

	const projID = "11111111-1111-1111-1111-111111111111"
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(&stubDeletedTraceLookup{
		err: errors.New("clickhouse read timeout"),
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
