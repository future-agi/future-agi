package logging

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestLogFlusherSplitsLargeBatchesAndTracksDrops(t *testing.T) {
	var mu sync.Mutex
	var batchSizes []int
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload logFlushPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		mu.Lock()
		batchSizes = append(batchSizes, len(payload.Logs))
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	flusher := NewLogFlusher(srv.URL, "secret", time.Hour, 5000)
	for i := 0; i < 2300; i++ {
		flusher.Enqueue(TraceRecord{
			RequestID:  "req",
			Timestamp:  time.Now(),
			Model:      "gpt-5",
			Provider:   "openai",
			StatusCode: 200,
		})
	}
	flusher.Close(context.Background())

	mu.Lock()
	defer mu.Unlock()
	total := 0
	for _, sz := range batchSizes {
		if sz > defaultMaxWebhookBatch {
			t.Fatalf("batch size %d exceeded cap %d", sz, defaultMaxWebhookBatch)
		}
		total += sz
	}
	if total != 2300 || len(batchSizes) != 3 {
		t.Fatalf("batches = %v (total=%d), want 3 batches totalling 2300", batchSizes, total)
	}
	if flusher.Dropped() != 0 {
		t.Fatalf("Dropped() = %d, want 0", flusher.Dropped())
	}
}

func TestLogFlusherCountsOverflowAndClientErrorDrops(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer srv.Close()

	flusher := NewLogFlusher(srv.URL, "secret", time.Hour, 2)
	// Buffer cap is 2*maxBuffer = 4; enqueuing 6 drops 2 on overflow, and Close drops 4 on 400.
	for i := 0; i < 6; i++ {
		flusher.Enqueue(TraceRecord{RequestID: "req", StatusCode: 200})
	}
	if got := flusher.Dropped(); got != 2 {
		t.Fatalf("overflow Dropped() = %d, want 2", got)
	}
	flusher.Close(context.Background())
	if got := flusher.Dropped(); got != 6 {
		t.Fatalf("total Dropped() = %d, want 6", got)
	}
}

func TestLogFlusherCountsPartialReEnqueueDrops(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if attempts.Add(1) == 1 {
			close(started)
			<-release
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	// maxBuffer=5: first flush takes 4 records. While that POST is in flight and
	// returns 503, 3 new records arrive in the buffer, leaving capacity=2.
	// reEnqueue keeps 2 of the 4 failed records and drops the shortfall (2).
	flusher := NewLogFlusher(srv.URL, "secret", time.Hour, 5)
	for i := 0; i < 4; i++ {
		flusher.Enqueue(TraceRecord{RequestID: "first", StatusCode: 200})
	}

	done := make(chan struct{})
	go func() {
		flusher.flush()
		close(done)
	}()

	<-started
	for i := 0; i < 3; i++ {
		flusher.Enqueue(TraceRecord{RequestID: "inflight", StatusCode: 200})
	}
	close(release)
	<-done

	if got := flusher.Dropped(); got != 2 {
		t.Fatalf("partial re-enqueue Dropped() = %d, want 2", got)
	}
	// Close delivers the remaining 5 buffered records cleanly (0 extra drops).
	flusher.Close(context.Background())
	if got := flusher.Dropped(); got != 2 {
		t.Fatalf("post-close Dropped() = %d, want 2", got)
	}
}
