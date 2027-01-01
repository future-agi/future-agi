package chwriter

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const deletedTracesProject = "11111111-1111-1111-1111-111111111111"

func deletedTracesWriter(t *testing.T, url string) *Writer {
	t.Helper()
	w, err := New(Config{
		URL:            url,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return w
}

// A recent tombstone names the candidates; only a candidate without a live
// span is deleted. Every lookup asks ClickHouse again, since a deleted trace
// can be sent again at any time.
func TestDeletedTracesReturnsTheDeletionTimeOfTracesWithoutALiveSpan(t *testing.T) {
	now := time.Date(2026, 12, 24, 0, 0, 0, 0, time.UTC)
	deletedAt := now.Add(-time.Minute)
	version := strconv.FormatInt(deletedAt.UnixNano(), 10)
	var mu sync.Mutex
	revived := false
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if got := q.Get("readonly"); got != "1" {
			t.Errorf("readonly=%q, want 1", got)
		}
		if got := q.Get("param_project"); got != deletedTracesProject {
			t.Errorf("param_project=%q", got)
		}
		body, _ := io.ReadAll(r.Body)
		if !strings.Contains(string(body), "trace_id IN {traces:Array(String)}") {
			t.Errorf("unexpected query: %s", string(body))
		}
		mu.Lock()
		defer mu.Unlock()
		if strings.Contains(string(body), "is_deleted = 1") {
			if want := strconv.FormatInt(now.Add(-DeletedTraceWindow).UnixNano(), 10); q.Get("param_since") != want {
				t.Errorf("param_since=%q, want %q", q.Get("param_since"), want)
			}
			_, _ = fmt.Fprintf(w, "{\"trace_id\":\"trace-deleted\",\"version\":\"%s\"}\n", version)
			_, _ = fmt.Fprintf(w, "{\"trace_id\":\"trace-with-moved-span\",\"version\":\"%s\"}\n", version)
			return
		}
		if strings.Contains(q.Get("param_traces"), "trace-live") {
			t.Errorf("a trace without a tombstone was asked for again: %s", q.Get("param_traces"))
		}
		if !revived {
			_, _ = fmt.Fprintf(w, "{\"trace_id\":\"trace-deleted\",\"version\":\"%s\"}\n", version)
		}
	}))
	defer srv.Close()

	w := deletedTracesWriter(t, srv.URL)
	w.now = func() time.Time { return now }
	lookup := func() map[string]time.Time {
		t.Helper()
		got, err := w.DeletedTraces(context.Background(), deletedTracesProject,
			[]string{"trace-deleted", "trace-with-moved-span", "trace-live"})
		if err != nil {
			t.Fatalf("DeletedTraces: %v", err)
		}
		return got
	}

	if got := lookup(); len(got) != 1 || !got["trace-deleted"].Equal(deletedAt) {
		t.Fatalf("deleted=%v, want trace-deleted at %v", got, deletedAt)
	}
	mu.Lock()
	revived = true
	mu.Unlock()
	if got := lookup(); len(got) != 0 {
		t.Fatalf("a trace that was sent again is not deleted: %v", got)
	}
}

func TestDeletedTracesReportsAFailedQuery(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), "is_deleted = 1") {
			_, _ = w.Write([]byte("{\"trace_id\":\"trace-1\",\"version\":\"1\"}\n"))
			return
		}
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv.Close()

	got, err := deletedTracesWriter(t, srv.URL).DeletedTraces(context.Background(), deletedTracesProject, []string{"trace-1"})
	if err == nil || got != nil {
		t.Fatalf("got=%v err=%v, want an error", got, err)
	}
}

func TestDeletedTracesChunksLargeBatches(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		param := r.URL.Query().Get("param_traces")
		if strings.Count(param, ",") >= deletedTraceQueryChunkSize {
			t.Errorf("chunk exceeded limit: %s", param)
		}
		w.WriteHeader(http.StatusOK)
		if strings.Contains(param, "trace-150") {
			_, _ = w.Write([]byte("{\"trace_id\":\"trace-150\",\"version\":\"1\"}\n"))
		}
	}))
	defer srv.Close()

	ids := make([]string, 0, deletedTraceQueryChunkSize*2+10)
	for i := 0; i < deletedTraceQueryChunkSize*2+10; i++ {
		ids = append(ids, fmt.Sprintf("trace-%03d", i))
	}

	got, err := deletedTracesWriter(t, srv.URL).DeletedTraces(context.Background(), deletedTracesProject, ids)
	if err != nil {
		t.Fatalf("DeletedTraces chunked: %v", err)
	}
	// One query a chunk, and a second one for the chunk with a tombstone.
	if calls.Load() != 4 {
		t.Fatalf("calls=%d, want 4", calls.Load())
	}
	if _, ok := got["trace-150"]; !ok || len(got) != 1 {
		t.Fatalf("unexpected deleted map: %v", got)
	}
}
