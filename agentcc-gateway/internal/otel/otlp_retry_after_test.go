package otel

import (
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestOTLPExporter_HonorsRetryAfterAndLargeQueue(t *testing.T) {
	var mu sync.Mutex
	var reqTimes []time.Time
	var calls atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		reqTimes = append(reqTimes, time.Now())
		mu.Unlock()
		if calls.Add(1) == 1 {
			w.Header().Set("Retry-After", "1")
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	exp, err := NewOTLPExporter(OTLPOptions{
		Endpoint:      srv.URL,
		ServiceName:   "gateway-test",
		FlushInterval: 100 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewOTLPExporter: %v", err)
	}

	// Enqueue 6,000 spans (above the old 4,096 ceiling) — zero drops allowed.
	batch := make([]*Span, 6000)
	for i := range batch {
		batch[i] = &Span{Name: "llm.chat"}
	}
	if err := exp.Export(batch); err != nil {
		t.Fatalf("Export: %v", err)
	}

	deadline := time.Now().Add(4 * time.Second)
	for calls.Load() < 2 && time.Now().Before(deadline) {
		time.Sleep(50 * time.Millisecond)
	}
	_ = exp.Shutdown()

	if exp.Dropped() != 0 {
		t.Fatalf("Dropped = %d, want 0", exp.Dropped())
	}
	mu.Lock()
	defer mu.Unlock()
	if len(reqTimes) < 2 {
		t.Fatalf("expected at least 2 collector requests, got %d", len(reqTimes))
	}
	gap := reqTimes[1].Sub(reqTimes[0])
	if gap < 800*time.Millisecond {
		t.Fatalf("expected Retry-After backoff (~1s) between attempts, got %v", gap)
	}
}
