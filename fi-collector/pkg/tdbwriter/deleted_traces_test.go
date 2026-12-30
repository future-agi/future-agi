package tdbwriter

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

const deletedTestProject = "11111111-1111-1111-1111-111111111111"

func newDeletedTracesWriter(t *testing.T, h http.HandlerFunc) *Writer {
	t.Helper()
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	w, err := New(Config{URL: srv.URL, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	return w
}

// The lookup reads the append-only deleted_traces table: a deleted span is
// hidden from every SELECT, so a query for is_deleted rows of spans finds
// nothing.
func TestDeletedTracesReadsTheAppendOnlyTableAndCachesHits(t *testing.T) {
	var calls atomic.Int32
	w := newDeletedTracesWriter(t, func(rw http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		q := r.URL.Query()
		if q.Get("readonly") != "1" || q.Get("param_project_id") != deletedTestProject || q.Get("param_trace_ids") != "['trace-deleted','trace-live']" {
			t.Errorf("unexpected parameters: %v", q)
		}
		body, _ := io.ReadAll(r.Body)
		if sql := string(body); !strings.Contains(sql, "SELECT DISTINCT trace_id FROM deleted_traces WHERE project_id = {project_id:String} AND trace_id IN {trace_ids:Array(String)}") ||
			strings.Contains(sql, "spans") || strings.Contains(sql, "is_deleted") {
			t.Errorf("unexpected query: %s", sql)
		}
		_, _ = rw.Write([]byte("{\"trace_id\":\"trace-deleted\"}\n"))
	})
	now := time.Date(2026, 12, 24, 0, 0, 0, 0, time.UTC)
	w.now = func() time.Time { return now }

	got, err := w.DeletedTraces(context.Background(), deletedTestProject, []string{"trace-deleted", "trace-live", "trace-deleted"})
	if err != nil {
		t.Fatalf("DeletedTraces: %v", err)
	}
	if !got["trace-deleted"] || got["trace-live"] || calls.Load() != 1 {
		t.Fatalf("deleted %v after %d calls", got, calls.Load())
	}

	// A second lookup of the same deleted trace hits the short-TTL cache.
	got, err = w.DeletedTraces(context.Background(), deletedTestProject, []string{"trace-deleted"})
	if err != nil || !got["trace-deleted"] || calls.Load() != 1 {
		t.Fatalf("cached lookup: %v %v after %d calls", got, err, calls.Load())
	}
	if n := w.Snapshot().DeletedTraceLookupFailures; n != 0 {
		t.Fatalf("%d lookup failures counted, want 0", n)
	}
}

func TestDeletedTracesChunksLargeBatches(t *testing.T) {
	var calls atomic.Int32
	w := newDeletedTracesWriter(t, func(rw http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		param := r.URL.Query().Get("param_trace_ids")
		if strings.Count(param, ",") >= deletedTraceQueryChunkSize {
			t.Errorf("chunk exceeded limit: %s", param)
		}
		if strings.Contains(param, "'trace-150'") {
			_, _ = rw.Write([]byte("{\"trace_id\":\"trace-150\"}\n"))
		}
	})
	ids := make([]string, 0, deletedTraceQueryChunkSize*2+10)
	for i := 0; i < cap(ids); i++ {
		ids = append(ids, fmt.Sprintf("trace-%03d", i))
	}
	got, err := w.DeletedTraces(context.Background(), deletedTestProject, ids)
	if err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 3 || !got["trace-150"] || len(got) != 1 {
		t.Fatalf("deleted %v after %d calls, want trace-150 after 3", got, calls.Load())
	}
}

// A lookup without an answer is an error, never "nothing is deleted", and is
// counted. A table that does not exist can be told apart.
func TestDeletedTracesFailureIsNeverAnEmptyAnswer(t *testing.T) {
	for _, tc := range []struct {
		name    string
		handler http.HandlerFunc
		missing bool
	}{
		{"table missing", func(w http.ResponseWriter, _ *http.Request) {
			http.Error(w, "Code: 60. DB::Exception: Not found: table or materialized view 'deleted_traces'", http.StatusNotFound)
		}, true},
		{"server failing", func(w http.ResponseWriter, _ *http.Request) { http.Error(w, "busy", http.StatusServiceUnavailable) }, false},
		{"not rows", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("<html>")) }, false},
		// What TrajectDB answers when the table has no trace_id column.
		{"null trace_id", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("{\"trace_id\":null}\n")) }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newDeletedTracesWriter(t, tc.handler)
			got, err := w.DeletedTraces(context.Background(), deletedTestProject, []string{"trace-1"})
			if err == nil || got != nil {
				t.Fatalf("got %v, %v; want an error", got, err)
			}
			if TableMissing(err) != tc.missing {
				t.Errorf("TableMissing(%v) = %v, want %v", err, !tc.missing, tc.missing)
			}
			if n := w.Snapshot().DeletedTraceLookupFailures; n != 1 {
				t.Errorf("%d lookup failures counted, want 1", n)
			}
		})
	}
}
