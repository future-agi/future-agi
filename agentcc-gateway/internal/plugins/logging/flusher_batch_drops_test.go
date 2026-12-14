package logging

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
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
		if sz > maxFlushBatchRecords {
			t.Fatalf("batch size %d exceeded cap %d", sz, maxFlushBatchRecords)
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

func TestLogFlusherMarks499AsNonError(t *testing.T) {
	body, err := encodeLogs([]TraceRecord{{RequestID: "cancel-1", StatusCode: 499}})
	if err != nil {
		t.Fatal(err)
	}
	var payload logFlushPayload
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatal(err)
	}
	if len(payload.Logs) != 1 || payload.Logs[0].IsError {
		t.Fatalf("499 log entry must have IsError=false, got %+v", payload.Logs)
	}
}

func TestLogFlusherPartialReEnqueueCountsShortfallAsDropped(t *testing.T) {
	flusher := NewLogFlusher("http://127.0.0.1:9", "", time.Hour, 4)
	flusher.buffer = []TraceRecord{{RequestID: "a"}, {RequestID: "b"}, {RequestID: "c"}}

	// One slot left; a failed send hands back three records, so two are lost.
	flusher.reEnqueue([]TraceRecord{{RequestID: "x"}, {RequestID: "y"}, {RequestID: "z"}})

	if got := len(flusher.buffer); got != 4 {
		t.Fatalf("buffer len = %d, want 4", got)
	}
	if got := flusher.Dropped(); got != 2 {
		t.Fatalf("Dropped() = %d, want 2", got)
	}
}
