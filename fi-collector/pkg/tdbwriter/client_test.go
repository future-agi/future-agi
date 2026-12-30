package tdbwriter

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

// A redirect that is not followed must end the insert: http.Client leaves the
// body it made for the next request open, and the insert waits for every body.
func TestRefusedRedirectEndsTheInsert(t *testing.T) {
	var requests atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		_, _ = io.Copy(io.Discard, r.Body)
		http.Redirect(w, r, "/again", http.StatusTemporaryRedirect)
	}))
	defer srv.Close()
	client, err := NewClient(Config{URL: srv.URL})
	if err != nil {
		t.Fatal(err)
	}
	writer, err := New(Config{URL: srv.URL, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	for _, tc := range []struct {
		name     string
		insert   func(context.Context) error
		requests int32
	}{
		{"client follows none", func(ctx context.Context) error {
			return client.InsertLines(ctx, "t", []byte("{\"a\":1}\n"), 1)
		}, 1},
		{"writer in a redirect loop", func(ctx context.Context) error {
			return writer.Insert(ctx, []map[string]any{{"a": 1}})
		}, 11},
	} {
		t.Run(tc.name, func(t *testing.T) {
			requests.Store(0)
			done := make(chan error, 1)
			go func() { done <- tc.insert(context.Background()) }()
			select {
			case err := <-done:
				var se *StatusError
				if !errors.As(err, &se) || se.Status != http.StatusTemporaryRedirect || requests.Load() != tc.requests {
					t.Fatalf("err = %v after %d requests, want HTTP 307 after %d", err, requests.Load(), tc.requests)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("the insert never returned")
			}
		})
	}
}

// InsertLines is one insert, all or nothing, tried once.
func TestInsertLinesConfirmsOrFailsWhole(t *testing.T) {
	const lines = "{\"a\":1}\n{\"a\":2}\n"
	for _, tc := range []struct {
		name   string
		answer func(w http.ResponseWriter)
		check  func(error) bool
	}{
		{"confirmed", func(w http.ResponseWriter) { _, _ = io.WriteString(w, "OK 2\n") }, func(err error) bool { return err == nil }},
		{"fewer rows", func(w http.ResponseWriter) { _, _ = io.WriteString(w, "OK 1\n") }, func(err error) bool { return err != nil }},
		{"no confirmation", func(http.ResponseWriter) {}, func(err error) bool { return err != nil }},
		{"cut off", func(w http.ResponseWriter) {
			w.Header().Set("Content-Length", "20")
			_, _ = io.WriteString(w, "OK 2\n")
		}, func(err error) bool { return errors.Is(err, ErrInterrupted) }},
		{"refused", func(w http.ResponseWriter) { http.Error(w, "bad row", http.StatusBadRequest) }, func(err error) bool {
			var se *StatusError
			return errors.As(err, &se) && !se.Retryable()
		}},
		{"unavailable", func(w http.ResponseWriter) { w.WriteHeader(http.StatusServiceUnavailable) }, func(err error) bool {
			var se *StatusError
			return errors.As(err, &se) && se.Retryable()
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			requests := 0
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests++
				body, _ := io.ReadAll(r.Body)
				if string(body) != lines || r.URL.Query().Get("query") != "INSERT INTO t FORMAT JSONEachRow" || r.Header.Get("Idempotency-Key") == "" {
					t.Errorf("request %s %q", r.URL, body)
				}
				tc.answer(w)
			}))
			defer srv.Close()
			client, err := NewClient(Config{URL: srv.URL})
			if err != nil {
				t.Fatal(err)
			}
			if err := client.InsertLines(context.Background(), "t", []byte(lines), 2); !tc.check(err) || requests != 1 {
				t.Fatalf("err = %v after %d requests", err, requests)
			}
		})
	}
}
