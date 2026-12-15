package logging

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestLogFlusher_CapsBatchSizeAndFlushesConcurrently(t *testing.T) {
	var mu sync.Mutex
	var batchSizes []int
	var totalReceived atomic.Int64

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload logFlushPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		mu.Lock()
		batchSizes = append(batchSizes, len(payload.Logs))
		mu.Unlock()
		totalReceived.Add(int64(len(payload.Logs)))
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	flusher := NewLogFlusher(srv.URL, "secret", time.Minute, 5000)
	for i := range 3500 {
		flusher.Enqueue(TraceRecord{
			RequestID:  "req",
			Timestamp:  time.Now(),
			Model:      "gpt-4o",
			Provider:   "openai",
			StatusCode: 200,
			LatencyMs:  int64(i),
		})
	}

	flusher.flush()

	if totalReceived.Load() != 3500 {
		t.Fatalf("totalReceived = %d, want 3500", totalReceived.Load())
	}
	if flusher.Dropped() != 0 {
		t.Fatalf("Dropped = %d, want 0", flusher.Dropped())
	}
	mu.Lock()
	defer mu.Unlock()
	if len(batchSizes) != 4 {
		t.Fatalf("expected 4 capped batches (<=1000 each), got %d: %v", len(batchSizes), batchSizes)
	}
	for _, sz := range batchSizes {
		if sz > defaultMaxWebhookBatch {
			t.Fatalf("batch size %d exceeded cap %d", sz, defaultMaxWebhookBatch)
		}
	}
}
