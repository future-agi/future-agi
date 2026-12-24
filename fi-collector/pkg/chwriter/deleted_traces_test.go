package chwriter

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestDeletedTracesQueriesClickHouseAndCachesHits(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if got := r.URL.Query().Get("readonly"); got != "1" {
			t.Errorf("readonly=%q, want 1", got)
		}
		if got := r.URL.Query().Get("param_project"); got != "11111111-1111-1111-1111-111111111111" {
			t.Errorf("param_project=%q", got)
		}
		body, _ := io.ReadAll(r.Body)
		if !strings.Contains(string(body), "trace_id IN {traces:Array(String)}") {
			t.Errorf("unexpected query: %s", string(body))
		}
		if !strings.Contains(string(body), "is_deleted = 1") {
			t.Errorf("unexpected query: %s", string(body))
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("{\"trace_id\":\"trace-deleted\"}\n"))
	}))
	defer srv.Close()

	now := time.Date(2026, 12, 24, 0, 0, 0, 0, time.UTC)
	w, err := New(Config{
		URL:            srv.URL,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	w.now = func() time.Time { return now }

	got, err := w.DeletedTraces(
		context.Background(),
		"11111111-1111-1111-1111-111111111111",
		[]string{"trace-deleted", "trace-live"},
	)
	if err != nil {
		t.Fatalf("DeletedTraces: %v", err)
	}
	if !got["trace-deleted"] || got["trace-live"] {
		t.Fatalf("unexpected deleted map: %v", got)
	}
	if calls.Load() != 1 {
		t.Fatalf("calls=%d, want 1", calls.Load())
	}

	// Second lookup for the same deleted trace hits the short-TTL cache.
	got2, err := w.DeletedTraces(
		context.Background(),
		"11111111-1111-1111-1111-111111111111",
		[]string{"trace-deleted"},
	)
	if err != nil {
		t.Fatalf("DeletedTraces cached: %v", err)
	}
	if !got2["trace-deleted"] {
		t.Fatalf("expected cached hit, got %v", got2)
	}
	if calls.Load() != 1 {
		t.Fatalf("expected cache hit without new CH call, calls=%d", calls.Load())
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
			_, _ = w.Write([]byte("{\"trace_id\":\"trace-150\"}\n"))
		}
	}))
	defer srv.Close()

	w, err := New(Config{
		URL:            srv.URL,
		Database:       "default",
		Table:          "spans",
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	ids := make([]string, 0, deletedTraceQueryChunkSize*2+10)
	for i := 0; i < deletedTraceQueryChunkSize*2+10; i++ {
		ids = append(ids, fmt.Sprintf("trace-%03d", i))
	}

	got, err := w.DeletedTraces(
		context.Background(),
		"11111111-1111-1111-1111-111111111111",
		ids,
	)
	if err != nil {
		t.Fatalf("DeletedTraces chunked: %v", err)
	}
	if calls.Load() != 3 {
		t.Fatalf("calls=%d, want 3", calls.Load())
	}
	if !got["trace-150"] || len(got) != 1 {
		t.Fatalf("unexpected deleted map: %v", got)
	}
}
