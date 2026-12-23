package logging

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestLogFlusher_CapsBatchSizeAndFlushesConcurrently(t *testing.T) {
	var mu sync.Mutex
	var batchSizes []int
	var totalReceived atomic.Int64
	var inFlight atomic.Int64
	var peakInFlight atomic.Int64
	// The first send is held until a second one is in flight, so the test does
	// not depend on how long a batch takes to encode.
	overlapped := make(chan struct{})
	var overlap sync.Once

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cur := inFlight.Add(1)
		for {
			prev := peakInFlight.Load()
			if cur <= prev || peakInFlight.CompareAndSwap(prev, cur) {
				break
			}
		}
		if cur >= 2 {
			overlap.Do(func() { close(overlapped) })
		}
		select {
		case <-overlapped:
		case <-time.After(10 * time.Second):
		}
		time.Sleep(40 * time.Millisecond)
		inFlight.Add(-1)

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
	if peak := peakInFlight.Load(); peak < 2 || peak > defaultMaxConcurrentPosts {
		t.Fatalf("peakInFlight = %d, want between 2 and %d", peak, defaultMaxConcurrentPosts)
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

func TestLogFlusher_BatchContextScalesTimeoutWithDefaultClient(t *testing.T) {
	flusher := NewLogFlusher("http://127.0.0.1:0/webhook", "secret", time.Minute, 5000)

	ctx, cancel := flusher.batchContext(context.Background(), 1000)
	defer cancel()

	deadline, ok := ctx.Deadline()
	if !ok {
		t.Fatal("expected batchContext to set a deadline")
	}
	remaining := time.Until(deadline)
	// 15s base + 1000 * 15ms = 30s; must be strictly > minBatchTimeout (15s).
	if remaining <= 20*time.Second || remaining > 35*time.Second {
		t.Fatalf("scaled batch deadline = %v, want ~30s", remaining)
	}
}

func TestLogFlusher_SplitsBatchesByByteCap(t *testing.T) {
	var mu sync.Mutex
	var bodySizes []int

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload logFlushPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		mu.Lock()
		bodySizes = append(bodySizes, len(payload.Logs))
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	flusher := NewLogFlusher(srv.URL, "secret", time.Minute, 5000)
	flusher.maxBatchBytes = 4096 // 4 KiB cap for test
	bigBody := []byte(`{"prompt":"` + strings.Repeat("a", 1500) + `"}`)
	for i := range 10 {
		flusher.Enqueue(TraceRecord{
			RequestID:       "req-big",
			Timestamp:       time.Now(),
			Model:           "gpt-4o",
			Provider:        "openai",
			StatusCode:      200,
			LatencyMs:       int64(i),
			RequestBodyJSON: bigBody,
		})
	}

	flusher.flush()

	mu.Lock()
	defer mu.Unlock()
	if len(bodySizes) < 4 {
		t.Fatalf("expected >= 4 byte-capped batches for 10 ~2KB records with 4KB cap, got %d: %v", len(bodySizes), bodySizes)
	}
}

func TestLogFlusher_ExportsDroppedRecordsMetric(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer srv.Close()

	flusher := NewLogFlusher(srv.URL, "secret", time.Minute, 2)
	// Overflow buffer (capacity = 2 * maxBuffer = 4): 2 records dropped on overflow.
	for i := range 6 {
		flusher.Enqueue(TraceRecord{
			RequestID:  "req-drop",
			Timestamp:  time.Now(),
			Model:      "gpt-4o",
			Provider:   "openai",
			StatusCode: 200,
			LatencyMs:  int64(i),
		})
	}
	if flusher.Dropped() != 2 {
		t.Fatalf("Dropped after overflow = %d, want 2", flusher.Dropped())
	}

	// Flush hits 400 -> drops the remaining 4 buffered records -> total 6 dropped.
	flusher.flush()
	if flusher.Dropped() != 6 {
		t.Fatalf("Dropped after 400 = %d, want 6", flusher.Dropped())
	}

	families := flusher.FlusherMetrics()
	found := false
	for _, fam := range families {
		if fam.Name == "agentcc_log_flusher_dropped_records_total" {
			found = true
			if len(fam.Samples) != 1 || fam.Samples[0].Value != 6 {
				t.Fatalf("dropped metric samples = %+v, want single sample with value 6", fam.Samples)
			}
		}
	}
	if !found {
		t.Fatal("missing agentcc_log_flusher_dropped_records_total metric family")
	}
}
