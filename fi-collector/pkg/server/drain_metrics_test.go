package server

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

func TestDrainResetsPendingSinceOnEverySwap(t *testing.T) {
	db := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer db.Close()
	w, err := tdbwriter.New(tdbwriter.Config{URL: db.URL, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	now := time.Date(2026, 12, 29, 12, 0, 0, 0, time.UTC)
	w.SetClock(func() time.Time { return now })
	s := New(Config{BatchMaxAge: time.Hour}, w, nil, nil, nil)
	s.enqueue([]map[string]any{{"id": "one"}}, nil)
	now = now.Add(5 * time.Second)
	s.drainNow(context.Background())
	first := w.MetricsSnapshot()
	if first.QueueDepth != 0 || first.IngestLagSeconds != 5 {
		t.Fatalf("first drain metrics = %+v, want depth 0 and 5s lag", first)
	}
	s.enqueue([]map[string]any{{"id": "two"}}, nil)
	got := w.MetricsSnapshot()
	if got.QueueDepth != 1 {
		t.Fatalf("queue depth = %d, want 1", got.QueueDepth)
	}
	if got.IngestLagSeconds != 0 {
		t.Fatalf("second batch inherited stale pendingSince, metrics %+v", got)
	}
	now = now.Add(5 * time.Second)
	s.drainNow(context.Background())
	second := w.MetricsSnapshot()
	if second.QueueDepth != 0 || second.IngestLagSeconds != 5 {
		t.Fatalf("second drain metrics = %+v, want depth 0 and 5s lag", second)
	}
}
