package chwriter

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"sync"
	"testing"
	"time"
)

type tableInsertCH struct {
	mu      sync.Mutex
	queries int
	status  int
}

func (c *tableInsertCH) handler() http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		c.mu.Lock()
		c.queries++
		status := c.status
		c.mu.Unlock()
		if status != 0 {
			http.Error(w, "Code: 241. DB::Exception: unavailable", status)
		}
	}
}

func TestInsertTableWithAttemptBudget(t *testing.T) {
	ch := &tableInsertCH{status: http.StatusServiceUnavailable}
	srv := httptest.NewServer(ch.handler())
	defer srv.Close()
	cfg := mkConfig(t, srv.URL)
	cfg.MaxRetries = 5
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	rows := []map[string]any{{"item_id": "x"}}
	if err := w.InsertTableWith(context.Background(), "items_replay_test", rows, TableInsertOptions{MaxAttempts: 2}); err == nil {
		t.Fatal("want an error")
	}
	ch.mu.Lock()
	got := ch.queries
	ch.queries = 0
	ch.mu.Unlock()
	if got != 2 {
		t.Fatalf("attempts %d, want 2", got)
	}
	// The default budget is unchanged (MaxRetries + 1).
	if err := w.InsertTable(context.Background(), "items_replay_test", rows); err == nil {
		t.Fatal("want an error")
	}
	ch.mu.Lock()
	defer ch.mu.Unlock()
	if ch.queries != 6 {
		t.Fatalf("default attempts %d, want 6", ch.queries)
	}
	if _, err := os.Stat(cfg.DeadLetterFile); err == nil {
		t.Fatal("non-pinned table inserts must never be dead-lettered into the spans file")
	}
}

func TestInsertTableWithAttemptTimeout(t *testing.T) {
	cfg := mkConfig(t, "https://offline.invalid")
	cfg.RequestTimeout = 30 * time.Second
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	const timeout = 100 * time.Millisecond
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		observeAttempt(t, r, timeout)
		<-r.Context().Done()
		return nil, r.Context().Err()
	})
	err = w.InsertTableWith(context.Background(), "items_replay_test", []map[string]any{{"a": 1}}, TableInsertOptions{MaxAttempts: 1, AttemptTimeout: timeout})
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("err=%v, want the attempt's deadline", err)
	}
}
