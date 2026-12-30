package tdbwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
)

type confirmationRoundTripper func(*http.Request) (*http.Response, error)

func (f confirmationRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) {
	defer r.Body.Close() // this synchronous fixture owns the body, like a real RoundTripper
	return f(r)
}

type confirmationReadError struct{ err error }

func (r confirmationReadError) Read([]byte) (int, error) { return 0, r.err }

type confirmationBody struct {
	io.Reader
	closed bool
}

func (b *confirmationBody) Close() error { b.closed = true; return nil }

// respond is TrajectDB's answer with status; a 200 confirms rows rows.
func respond(r *http.Request, status, rows int) *http.Response {
	body := "refused"
	if status == http.StatusOK {
		body = fmt.Sprintf("OK %d\n", rows)
	}
	return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), ContentLength: int64(len(body)), Request: r}
}

// These transport contracts do not open listeners or contact TrajectDB.
//
// An insert is a plain POST: no TrajectDB setting or header, and one key that
// every attempt at the same insert repeats and no other insert shares.
func TestInsertRequestContract(t *testing.T) {
	for _, curated := range []bool{false, true} {
		t.Run(fmt.Sprintf("curated=%t", curated), func(t *testing.T) {
			cfg := mkConfig(t, "https://offline.invalid/")
			cfg.InitialBackoff, cfg.MaxBackoff = time.Nanosecond, time.Nanosecond
			w, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = w.Close() })
			table := "spans"
			if curated {
				table = "curated_end_users"
			}
			var keys []string
			var bodies [][]byte
			w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
				q := r.URL.Query()
				if len(q) != 2 || q.Get("database") != cfg.Database || q.Get("query") != "INSERT INTO "+table+" FORMAT JSONEachRow" {
					t.Errorf("unexpected query string: %v", q)
				}
				if r.Method != http.MethodPost || r.URL.Path != "/" || r.Header.Get("Content-Type") != "application/x-ndjson" {
					t.Errorf("unexpected request: %s %s %v", r.Method, r.URL.Path, r.Header)
				}
				for name := range r.Header {
					if strings.HasPrefix(name, "X-Trajectdb") {
						t.Errorf("TrajectDB header %s sent", name)
					}
				}
				body, _ := io.ReadAll(r.Body)
				keys, bodies = append(keys, r.Header.Get("Idempotency-Key")), append(bodies, body)
				if len(keys) == 1 {
					return respond(r, http.StatusServiceUnavailable, 0), nil
				}
				return respond(r, http.StatusOK, 1), nil
			})
			for range 2 {
				rows := []map[string]any{{"id": "one"}}
				if curated {
					rows[0]["version"] = len(keys) // a drain stamps every curated row
					err = w.InsertBestEffort(context.Background(), table, rows)
				} else {
					err = w.Insert(context.Background(), rows)
				}
				if err != nil {
					t.Fatal(err)
				}
			}
			if len(keys) != 3 {
				t.Fatalf("%d requests, want a retried insert and another", len(keys))
			}
			if keys[0] == "" || len(keys[0]) > 256 || keys[0] != keys[1] || !bytes.Equal(bodies[0], bodies[1]) {
				t.Errorf("a retry must repeat the key and the bytes: %q", keys)
			}
			if keys[2] == keys[0] {
				t.Errorf("two inserts share the key %q", keys[0])
			}
		})
	}
	if idempotencyKey("a", []byte("x")) == idempotencyKey("b", []byte("x")) {
		t.Error("the same rows for two tables share a key")
	}
}

// Every span row carries the time it was sent to TrajectDB in ingested_at_ns,
// exactly and strictly increasing from one Insert to the next, even when the
// clock stands still or goes back, and whatever the span's own timestamps say.
// Rows of another table do not get it, and the caller's rows are not touched.
func TestSpanRowsCarryAStrictlyIncreasingIngestStamp(t *testing.T) {
	w, err := New(mkConfig(t, "https://offline.invalid"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	// Past 2^53: a float64 on the way would round it.
	now := time.Unix(0, 1_767_000_000_000_000_001)
	w.now = func() time.Time { return now }
	var stamps []string
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		dec := json.NewDecoder(r.Body)
		dec.UseNumber()
		n := 0
		for {
			var row map[string]any
			if err := dec.Decode(&row); errors.Is(err, io.EOF) {
				break
			} else if err != nil {
				t.Fatalf("body is not JSON rows: %v", err)
			}
			n++
			stamp, _ := row["ingested_at_ns"].(json.Number)
			stamps = append(stamps, stamp.String())
			if row["_version"] != json.Number("0") {
				t.Errorf("row lost its own columns: %v", row)
			}
		}
		return respond(r, http.StatusOK, n), nil
	})
	rows := []map[string]any{{"id": "a", "_version": uint64(0)}, {"id": "b", "_version": uint64(0)}}
	for range 2 {
		if err := w.Insert(context.Background(), rows); err != nil {
			t.Fatal(err)
		}
	}
	now = now.Add(-time.Hour)
	if _, err := w.InsertTable(context.Background(), "spans", rows); err != nil {
		t.Fatal(err)
	}
	if err := w.InsertBestEffort(context.Background(), "traces", rows[:1]); err != nil {
		t.Fatal(err)
	}
	want := "1767000000000000001 1767000000000000001 1767000000000000002 1767000000000000002 1767000000000000003 1767000000000000003 "
	if got := strings.Join(stamps, " "); got != want {
		t.Errorf("stamps %q, want %q", got, want)
	}
	if _, ok := rows[0]["ingested_at_ns"]; ok {
		t.Error("caller rows mutated")
	}
}

func TestInsertConfirmationResponse(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		readErr    error
		length     int64
		confirmed  bool
	}{
		{name: "confirmed", body: "OK 1\n", length: 5, confirmed: true},
		{name: "unknown length", body: "OK 1\n", length: -1, confirmed: true},
		{name: "empty"},
		{name: "fewer rows", body: "OK 0\n", length: 5},
		{name: "more rows", body: "OK 2\n", length: 5},
		{name: "exception body", body: "Code: 241. DB::Exception: private-source-value", length: -1},
		{name: "late exception", body: "OK 1\nCode: 241. DB::Exception: private-source-value", length: -1},
		{name: "unexpected body", body: "private-source-value", length: -1},
		{name: "truncated framing", body: "OK 1", length: 5},
		{name: "unexpected EOF", body: "OK 1", length: -1, readErr: io.ErrUnexpectedEOF},
		{name: "read error", length: -1, readErr: errors.New("response interrupted")},
		{name: "oversized response", body: "OK 1" + strings.Repeat(" ", 4097), length: -1},
	} {
		for _, curated := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/curated=%t", tc.name, curated), func(t *testing.T) {
				cfg := mkConfig(t, "https://offline.invalid")
				cfg.InitialBackoff, cfg.MaxBackoff = time.Nanosecond, time.Nanosecond
				w, err := New(cfg)
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = w.Close() })
				w.now = func() time.Time { return time.Unix(0, 7) }
				rows := []map[string]any{{"id": "private-span", "attrs_string": map[string]any{"key": "<a&b>"}}}
				line := []byte("{\"attrs_string\":{\"key\":\"<a&b>\"},\"id\":\"private-span\"}\n")
				want := line
				if !curated {
					want = append([]byte(`{"ingested_at_ns":7,`), line[1:]...)
				}
				var bodies [][]byte
				var responses []*confirmationBody
				w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
					body, err := io.ReadAll(r.Body)
					if err != nil {
						t.Fatal(err)
					}
					bodies = append(bodies, body)
					var reader io.Reader = strings.NewReader(tc.body)
					if tc.readErr != nil {
						reader = io.MultiReader(reader, confirmationReadError{tc.readErr})
					}
					responseBody := &confirmationBody{Reader: reader}
					responses = append(responses, responseBody)
					return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: responseBody, ContentLength: tc.length, Request: r}, nil
				})
				if curated {
					err = w.InsertBestEffort(context.Background(), "curated_end_users", rows)
				} else {
					err = w.Insert(context.Background(), rows)
				}
				if (err == nil) != tc.confirmed {
					t.Errorf("confirmed=%t, got err=%v", tc.confirmed, err)
				}
				if err != nil && strings.Contains(err.Error(), "private-") {
					t.Error("unconfirmed response exposed source payload")
				}
				if err != nil && !curated && !tc.confirmed &&
					(!strings.Contains(err.Error(), "after 1 attempts") || !strings.Contains(err.Error(), "reconcile canonical source before replay")) {
					t.Errorf("missing single-attempt reconciliation diagnostic: %v", err)
				}
				if len(bodies) != 1 || !bytes.Equal(bodies[0], want) {
					t.Fatalf("canonical insert replayed or changed; calls=%d", len(bodies))
				}
				if after := encodeLine(t, rows[0]); !bytes.Equal(after, line) {
					t.Error("caller rows mutated")
				}
				if !responses[0].closed {
					t.Error("response body not closed")
				}
				var wantStats Stats
				if curated {
					if tc.confirmed {
						wantStats.CuratedBatchesInserted = 1
					} else {
						// Not retried (it may have committed), and dead-lettered.
						wantStats.CuratedBatchesFailed, wantStats.CuratedRowsDeadLettered = 1, 1
					}
				} else if tc.confirmed {
					wantStats.BatchesInserted, wantStats.RowsInserted = 1, 1
				} else {
					wantStats.BatchesFailed, wantStats.RowsDeadLettered = 1, 1
				}
				if got := w.Snapshot(); got != wantStats {
					t.Errorf("stats=%+v want=%+v", got, wantStats)
				}
				dead, readErr := os.ReadFile(cfg.DeadLetterFile)
				if curated || tc.confirmed {
					if !os.IsNotExist(readErr) {
						t.Error("unexpected canonical dead-letter")
					}
				} else {
					var row map[string]any
					if readErr != nil || json.Unmarshal(dead, &row) != nil {
						t.Fatal("missing or invalid canonical dead-letter")
					}
					if !bytes.Equal(encodeLine(t, row), line) {
						t.Error("canonical dead-letter row changed")
					}
				}
			})
		}
	}
}

// encodeLine is r as the writer encodes it, without an ingest stamp.
func encodeLine(t *testing.T, r map[string]any) []byte {
	t.Helper()
	var buf bytes.Buffer
	if err := encodeRow(&buf, newRowEncoder(&buf), r, 0); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

// The first answer decides whether the insert is sent again. The error class
// wins over the status where TrajectDB sends one; most refusals have none.
func TestInsertRetryPolicy(t *testing.T) {
	for _, tc := range []struct {
		name       string
		status     int // 0 is a transport error
		class      string
		retryAfter string
		retried    bool
	}{
		{name: "transport error", retried: true},
		{name: "500", status: 500, retried: true},
		{name: "503", status: 503, retryAfter: "1", retried: true},
		{name: "429", status: 429, retried: true},
		{name: "408", status: 408, retried: true},
		{name: "507 storage full", status: 507, class: "storage_full", retried: true},
		{name: "409 the same insert is in flight", status: 409, retryAfter: "1", retried: true},
		{name: "409 conflict", status: 409, class: "conflict"},
		{name: "400", status: 400},
		{name: "400 missing table", status: 400, class: "not_found"},
		{name: "401", status: 401},
		{name: "403", status: 403},
		{name: "404", status: 404},
		{name: "413", status: 413, class: "payload_too_large"},
		{name: "429 fixed limit", status: 429, class: "limit_reached"},
		{name: "500 fixed limit", status: 500, class: "limit_reached"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := mkConfig(t, "https://offline.invalid")
			cfg.InitialBackoff, cfg.MaxBackoff = time.Nanosecond, time.Nanosecond
			w, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = w.Close() })
			calls := 0
			w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
				calls++
				if calls > 1 {
					return respond(r, http.StatusOK, 1), nil
				}
				if tc.status == 0 {
					return nil, errors.New("connection reset")
				}
				resp := respond(r, tc.status, 0)
				if tc.class != "" {
					resp.Header.Set(errorClassHeader, tc.class)
				}
				if tc.retryAfter != "" {
					resp.Header.Set("Retry-After", tc.retryAfter)
				}
				return resp, nil
			})
			err = w.Insert(context.Background(), []map[string]any{{"id": "one"}})
			wantCalls, wantRetried := 1, uint64(0)
			if tc.retried {
				wantCalls, wantRetried = 2, 1
			}
			if (err == nil) != tc.retried || calls != wantCalls || w.Snapshot().BatchesRetried != wantRetried {
				t.Fatalf("calls=%d retried=%d err=%v, want retried=%v", calls, w.Snapshot().BatchesRetried, err, tc.retried)
			}
			var se *StatusError
			if !tc.retried && (!errors.As(err, &se) || se.Status != tc.status || se.Class != tc.class) {
				t.Errorf("err %v, want the status %d and class %q on it", err, tc.status, tc.class)
			}
		})
	}
}

// Retry-After is the least wait before the next attempt, and MaxBackoff the
// most: a server cannot park a drain, and the memory of its rows, for an hour.
func TestRetryAfterIsAFloorBoundedByMaxBackoff(t *testing.T) {
	for _, tc := range []struct {
		name                   string
		retryAfter, maxBackoff time.Duration
		least, most            time.Duration
	}{
		{name: "waits it out", retryAfter: 200 * time.Millisecond, maxBackoff: 5 * time.Second, least: 200 * time.Millisecond, most: 4 * time.Second},
		{name: "bounded", retryAfter: time.Hour, maxBackoff: 50 * time.Millisecond, least: 50 * time.Millisecond, most: 4 * time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := mkConfig(t, "https://offline.invalid")
			cfg.InitialBackoff, cfg.MaxBackoff = time.Nanosecond, tc.maxBackoff
			w, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = w.Close() })
			start := time.Now()
			if err := w.sleepBackoff(context.Background(), 1, fmt.Errorf("wrapped: %w", &StatusError{Status: 503, RetryAfter: tc.retryAfter})); err != nil {
				t.Fatal(err)
			}
			if waited := time.Since(start); waited < tc.least || waited > tc.most {
				t.Errorf("waited %v, want between %v and %v", waited, tc.least, tc.most)
			}
		})
	}
	now := time.Date(2026, 12, 30, 0, 0, 0, 0, time.UTC)
	for header, want := range map[string]time.Duration{
		"": 0, "2": 2 * time.Second, "-1": 0, "soon": 0,
		now.Add(3 * time.Second).Format(http.TimeFormat):  3 * time.Second,
		now.Add(-3 * time.Second).Format(http.TimeFormat): 0,
	} {
		if got := retryAfter(header, now); got != want {
			t.Errorf("Retry-After %q = %v, want %v", header, got, want)
		}
	}
}

func mkConfig(t *testing.T, url string) Config {
	t.Helper()
	dir := t.TempDir()
	return Config{
		URL:            url,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     3,
		InitialBackoff: 5 * time.Millisecond,
		MaxBackoff:     20 * time.Millisecond,
		RequestTimeout: 1 * time.Second,
		DeadLetterFile: filepath.Join(dir, "dead.jsonl"),
	}
}

func TestInsertSuccess(t *testing.T) {
	var bodies []string
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("database") != "default" {
			t.Errorf("missing database query param: %s", r.URL.RawQuery)
		}
		if !strings.Contains(r.URL.Query().Get("query"), "INSERT INTO spans FORMAT JSONEachRow") {
			t.Errorf("unexpected query: %s", r.URL.Query().Get("query"))
		}
		b, _ := io.ReadAll(r.Body)
		bodies = append(bodies, string(b))
		w.WriteHeader(200)
	}))
	defer srv.Close()

	w, err := New(mkConfig(t, srv.URL))
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()

	rows := []map[string]any{
		{"id": "s1", "project_id": "00000000-0000-0000-0000-000000000001", "name": "root"},
		{"id": "s2", "project_id": "00000000-0000-0000-0000-000000000001", "name": "child"},
	}
	if err := w.Insert(context.Background(), rows); err != nil {
		t.Fatalf("Insert: %v", err)
	}
	if got := atomic.LoadUint64(&w.stats.BatchesInserted); got != 1 {
		t.Errorf("BatchesInserted=%d want 1", got)
	}
	if got := atomic.LoadUint64(&w.stats.RowsInserted); got != 2 {
		t.Errorf("RowsInserted=%d want 2", got)
	}
	if n := strings.Count(bodies[0], "\n"); n != 2 {
		t.Errorf("expected 2 newlines in JSONEachRow body, got %d in %q", n, bodies[0])
	}
}

func TestWriterMetricsTrackQueueAndFlush(t *testing.T) {
	var nilWriter *Writer
	if got := nilWriter.MetricsSnapshot(); got != (WriterMetrics{}) {
		t.Fatalf("nil writer metrics = %+v, want zero", got)
	}
	w, err := New(mkConfig(t, "https://offline.invalid"))
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	if got := w.MetricsSnapshot(); got != (WriterMetrics{}) {
		t.Fatalf("initial metrics = %+v, want zero", got)
	}
	w.CountAccepted(3)
	w.SetQueueMetrics(3, w.Clock(), 0)
	if got := w.MetricsSnapshot().QueueDepth; got != 3 {
		t.Fatalf("queue depth = %d, want 3", got)
	}
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		time.Sleep(time.Millisecond)
		return respond(r, http.StatusOK, 2), nil
	})
	if err := w.Insert(context.Background(), []map[string]any{{"id": "one"}, {"id": "two"}}); err != nil {
		t.Fatal(err)
	}
	w.SetQueueMetrics(1, w.Clock(), 0)
	metrics := w.MetricsSnapshot()
	if metrics.QueueDepth != 1 {
		t.Errorf("queue depth after flush = %d, want 1", metrics.QueueDepth)
	}
	if metrics.LastBatchFlushDurationSeconds <= 0 {
		t.Errorf("last flush duration = %v, want positive", metrics.LastBatchFlushDurationSeconds)
	}
	if metrics.IngestLagSeconds < 0 {
		t.Errorf("ingest lag = %v, want non-negative", metrics.IngestLagSeconds)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if got := w.MetricsSnapshot(); got != (WriterMetrics{}) {
		t.Fatalf("closed metrics = %+v, want zero", got)
	}
}

func TestWriterMetricsConcurrentAccess(t *testing.T) {
	w, err := New(mkConfig(t, "https://offline.invalid"))
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	done := make(chan struct{})
	var group sync.WaitGroup
	group.Add(3)
	go func() {
		defer group.Done()
		for i := 0; i < 1000; i++ {
			w.CountAccepted(1)
		}
	}()
	go func() {
		defer group.Done()
		for i := 0; i < 1000; i++ {
			_ = w.MetricsSnapshot()
		}
	}()
	go func() {
		defer group.Done()
		for i := 0; i < 1000; i++ {
			w.SetQueueMetrics(uint64(i), time.Time{}, 0)
		}
		close(done)
	}()
	group.Wait()
	<-done
}

func TestInsertDeadLetterFailureCountsFailedBatch(t *testing.T) {
	w, err := New(mkConfig(t, "https://offline.invalid"))
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	if err := os.Mkdir(w.cfg.DeadLetterFile, 0o755); err != nil {
		t.Fatal(err)
	}
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: http.StatusServiceUnavailable, Header: make(http.Header), Body: http.NoBody, Request: r}, nil
	})
	err = w.Insert(context.Background(), []map[string]any{{"id": "lost"}})
	if err == nil || !errors.Is(err, ErrDeadLetterWrite) {
		t.Fatalf("Insert error = %v, want dead-letter write failure", err)
	}
	stats := w.Snapshot()
	if stats.BatchesFailed != 1 || stats.DeadLetterWriteFailures != 1 || stats.RowsLost != 1 {
		t.Fatalf("stats = %+v, want one failed batch and lost row", stats)
	}
	if health := w.HealthSnapshot(); health.BatchesFailed != 0 {
		t.Fatalf("health snapshot counted lost batch as readiness failure: %+v", health)
	}
}

func TestSetQueueMetricsAtIgnoresOutOfOrderSequence(t *testing.T) {
	w, err := New(mkConfig(t, "https://offline.invalid"))
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	w.SetQueueMetricsAt(9, 4, time.Time{}, 7*time.Second)
	w.SetQueueMetricsAt(8, 1, time.Time{}, 1*time.Second)
	got := w.MetricsSnapshot()
	if got.QueueDepth != 4 || got.IngestLagSeconds != 7 {
		t.Fatalf("out-of-order update changed metrics: %+v", got)
	}
}

func TestInsertRetriesOn5xx(t *testing.T) {
	var calls int32
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := atomic.AddInt32(&calls, 1)
		if n < 3 {
			http.Error(w, "transient", http.StatusInternalServerError)
			return
		}
		w.WriteHeader(200)
	}))
	defer srv.Close()

	w, _ := New(mkConfig(t, srv.URL))
	defer w.Close()

	if err := w.Insert(context.Background(), []map[string]any{{"id": "x"}}); err != nil {
		t.Fatalf("expected success after retries, got %v", err)
	}
	if atomic.LoadInt32(&calls) != 3 {
		t.Errorf("calls=%d want 3", calls)
	}
	if atomic.LoadUint64(&w.stats.BatchesRetried) != 2 {
		t.Errorf("BatchesRetried=%d want 2", w.stats.BatchesRetried)
	}
}

func TestInsert4xxDeadLettersWithoutRetry(t *testing.T) {
	var calls int32
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&calls, 1)
		http.Error(w, "bad schema", http.StatusBadRequest)
	}))
	defer srv.Close()

	w, _ := New(mkConfig(t, srv.URL))
	defer w.Close()

	rows := []map[string]any{{"id": "s1"}, {"id": "s2"}}
	err := w.Insert(context.Background(), rows)
	if err == nil {
		t.Fatal("expected error on non-retryable status")
	}
	// One request for both rows, then one for each: refused, never retried.
	if atomic.LoadInt32(&calls) != 3 || w.Snapshot().BatchesRetried != 0 {
		t.Errorf("4xx should not retry; calls=%d", calls)
	}
	// Dead-letter file must contain both rows.
	b, err := os.ReadFile(w.cfg.DeadLetterFile)
	if err != nil {
		t.Fatalf("read dead-letter: %v", err)
	}
	if c := strings.Count(string(b), "\n"); c != 2 {
		t.Errorf("dead-letter should have 2 lines, got %d: %q", c, string(b))
	}
	for _, line := range strings.Split(strings.TrimRight(string(b), "\n"), "\n") {
		var m map[string]any
		if err := json.Unmarshal([]byte(line), &m); err != nil {
			t.Errorf("dead-letter line not valid JSON: %v", err)
		}
	}
	if atomic.LoadUint64(&w.stats.RowsDeadLettered) != 2 {
		t.Errorf("RowsDeadLettered=%d want 2", w.stats.RowsDeadLettered)
	}
}

func TestInsertEmptyBatchNoop(t *testing.T) {
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("server should not be called on empty batch")
	}))
	defer srv.Close()
	w, _ := New(mkConfig(t, srv.URL))
	defer w.Close()
	if err := w.Insert(context.Background(), nil); err != nil {
		t.Errorf("unexpected error: %v", err)
	}
}

// An unparseable URL must fail at startup, and the error must not echo the
// URL: url.Error prints it verbatim, password included.
func TestNewRejectsUnparseableURLWithoutEchoingIt(t *testing.T) {
	const password = "s3cretChPassw0rd"
	_, err := New(mkConfig(t, "http://default:"+password+"@trajectdb:4318/%zz"))
	if err == nil {
		t.Fatal("New accepted an unparseable URL")
	}
	if strings.Contains(err.Error(), password) {
		t.Errorf("error echoes the password: %v", err)
	}
}

func TestInsertBestEffort_TargetsNamedTable(t *testing.T) {
	// InsertBestEffort must POST to a per-call table (the curated end_users /
	// trace_sessions RMTs) — not the pinned spans table. Verify the query names
	// the requested table and the Curated* stats move (not the span stats).
	var gotQueries []string
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotQueries = append(gotQueries, r.URL.Query().Get("query"))
		w.WriteHeader(200)
	}))
	defer srv.Close()

	w, err := New(mkConfig(t, srv.URL)) // pinned Table = spans
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()

	rows := []map[string]any{{"end_user_id": "eu-1", "project_id": "p"}}
	if err := w.InsertBestEffort(context.Background(), "curated_end_users", rows); err != nil {
		t.Fatalf("InsertBestEffort end_users: %v", err)
	}
	if err := w.InsertBestEffort(context.Background(), "curated_trace_sessions", rows); err != nil {
		t.Fatalf("InsertBestEffort trace_sessions: %v", err)
	}
	// Pinned Insert still goes to spans.
	if err := w.Insert(context.Background(), rows); err != nil {
		t.Fatalf("Insert: %v", err)
	}

	if len(gotQueries) != 3 {
		t.Fatalf("expected 3 inserts, got %d", len(gotQueries))
	}
	if !strings.Contains(gotQueries[0], "INSERT INTO curated_end_users FORMAT JSONEachRow") {
		t.Errorf("query[0] should target end_users: %q", gotQueries[0])
	}
	if !strings.Contains(gotQueries[1], "INSERT INTO curated_trace_sessions FORMAT JSONEachRow") {
		t.Errorf("query[1] should target trace_sessions: %q", gotQueries[1])
	}
	if !strings.Contains(gotQueries[2], "INSERT INTO spans FORMAT JSONEachRow") {
		t.Errorf("query[2] should target the pinned spans table: %q", gotQueries[2])
	}
	// Curated counters move; span counters reflect ONLY the one span insert.
	s := w.Snapshot()
	if s.CuratedBatchesInserted != 2 {
		t.Errorf("CuratedBatchesInserted=%d want 2", s.CuratedBatchesInserted)
	}
	if s.BatchesInserted != 1 {
		t.Errorf("span BatchesInserted=%d want 1 (curated must not bump span stats)", s.BatchesInserted)
	}
}

// A curated table that does not exist is reported at once and its rows are
// kept in the dead-letter file.
func TestInsertBestEffortKeepsRowsOfAMissingTable(t *testing.T) {
	inserts := 0
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		inserts++
		w.Header().Set(errorClassHeader, "not_found")
		http.Error(w, "table does not exist", http.StatusBadRequest)
	}))
	defer srv.Close()
	w, err := New(mkConfig(t, srv.URL))
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	err = w.InsertBestEffort(context.Background(), "curated_traces", []map[string]any{{"trace_id": "tr-1"}})
	if !TableMissing(err) || inserts != 1 {
		t.Fatalf("err = %v after %d inserts, want the missing table reported after one", err, inserts)
	}
	if s := w.Snapshot(); s.CuratedBatchesFailed != 1 || s.CuratedRowsDeadLettered != 1 {
		t.Fatalf("stats = %+v, want one batch failed and its row dead-lettered", s)
	}
}

// The curated path retries transport errors, 429 and 5xx, never another 4xx,
// and dead-letters the rows it could not insert to the curated dead-letter
// file, each line naming its table. Rows count as lost only when that write
// fails too. The span dead-letter file and the span counters stay untouched.
func TestInsertBestEffortRetriesThenDeadLetters(t *testing.T) {
	for _, tc := range []struct {
		name      string
		statuses  []int // one per attempt, the last repeated; 0 is a transport error, -1 hangs until the attempt times out
		failDL    bool
		wantCalls int
		want      Stats
	}{
		{"503 then 200", []int{503, 200}, false, 2, Stats{CuratedBatchesInserted: 1}},
		{"429 then 200", []int{429, 200}, false, 2, Stats{CuratedBatchesInserted: 1}},
		{"transport error then 200", []int{0, 200}, false, 2, Stats{CuratedBatchesInserted: 1}},
		{"timeout then 200", []int{-1, 200}, false, 2, Stats{CuratedBatchesInserted: 1}},
		// mkConfig's MaxRetries 3: four attempts.
		{"persistent 503", []int{503}, false, 4, Stats{CuratedBatchesFailed: 1, CuratedRowsDeadLettered: 2}},
		{"403 not retried", []int{403}, false, 1, Stats{CuratedBatchesFailed: 1, CuratedRowsDeadLettered: 2}},
		// The refused insert, then each row on its own.
		{"400 split, not retried", []int{400}, false, 3, Stats{CuratedBatchesFailed: 2, CuratedRowsDeadLettered: 2}},
		{"dead-letter write fails", []int{503}, true, 4, Stats{CuratedBatchesFailed: 1, CuratedRowsLost: 2}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := mkConfig(t, "https://offline.invalid")
			w, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = w.Close() })
			if tc.failDL {
				// A directory cannot be opened as the dead-letter file.
				if err := os.Mkdir(w.curatedDeadLetterFile(), 0o755); err != nil {
					t.Fatal(err)
				}
			}
			calls := 0
			w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
				status := tc.statuses[min(calls, len(tc.statuses)-1)]
				calls++
				if q := r.URL.Query().Get("query"); q != "INSERT INTO curated_end_users FORMAT JSONEachRow" {
					t.Errorf("query %q, want the end_users insert", q)
				}
				if status < 0 {
					<-r.Context().Done()
					return nil, r.Context().Err()
				}
				if status == 0 {
					return nil, errors.New("connection reset")
				}
				return respond(r, status, 2), nil
			})
			rows := []map[string]any{{"end_user_id": "eu-1"}, {"end_user_id": "eu-2"}}
			err = w.InsertBestEffort(context.Background(), "curated_end_users", rows)
			failed := tc.want.CuratedBatchesFailed > 0
			if (err != nil) != failed || calls != tc.wantCalls {
				t.Fatalf("calls=%d err=%v, want %d calls and failed=%t", calls, err, tc.wantCalls, failed)
			}
			if got := w.Snapshot(); got != tc.want {
				t.Errorf("stats=%+v want=%+v", got, tc.want)
			}
			// The drain log reads the TrajectDB status and the loss off the error.
			var se *StatusError
			if failed && (!errors.As(err, &se) || errors.Is(err, ErrDeadLetterWrite) != tc.failDL) {
				t.Errorf("err %v: want the TrajectDB status, and ErrDeadLetterWrite=%t", err, tc.failDL)
			}
			if _, err := os.Stat(cfg.DeadLetterFile); !os.IsNotExist(err) {
				t.Errorf("the span dead-letter file was written: %v", err)
			}
			if tc.failDL {
				return
			}
			lines := deadLetterLines(t, w.curatedDeadLetterFile())
			if len(lines) != int(tc.want.CuratedRowsDeadLettered) {
				t.Fatalf("%d curated dead-letter lines, want %d", len(lines), tc.want.CuratedRowsDeadLettered)
			}
			for i, l := range lines {
				if l[deadLetterTableKey] != "curated_end_users" || l["end_user_id"] != rows[i]["end_user_id"] {
					t.Errorf("line %d = %v, want row %v with its table", i, l, rows[i])
				}
			}
			if _, ok := rows[0][deadLetterTableKey]; ok {
				t.Error("caller rows mutated")
			}
		})
	}
}

type requestAttempt struct{ sent, deadline time.Time }

func observeAttempt(t *testing.T, r *http.Request, maxDuration time.Duration) requestAttempt {
	t.Helper()
	sent := time.Now()
	deadline, ok := r.Context().Deadline()
	if !ok {
		t.Fatal("attempt without a deadline")
	}
	// The writer made the attempt context before calling the transport.
	if remaining := deadline.Sub(sent); remaining > maxDuration {
		t.Fatalf("attempt has %v remaining at send, want at most %v", remaining, maxDuration)
	}
	return requestAttempt{sent, deadline}
}

// Keep a hung transport's error distinct from the enclosing budget's deadline.
// Otherwise giving up on the first attempt timeout could pass as budget expiry.
var errHungAttempt = errors.New("transport stopped by attempt context")

// start is taken just before InsertBestEffort and returned just after it.
func checkSharedBudget(t *testing.T, attempts []requestAttempt, cfg Config, err error, start, returned time.Time) {
	t.Helper()
	maxAttempts := cfg.MaxRetries + 1
	if len(attempts) < 1 || len(attempts) > maxAttempts {
		t.Fatalf("got %d attempts, want 1..%d", len(attempts), maxAttempts)
	}
	want := errHungAttempt
	if len(attempts) < maxAttempts {
		// A scheduler pause can exhaust the budget during any attempt or backoff.
		// Stopping before the retry limit must be due to the budget itself.
		want = context.DeadlineExceeded
		// The budget is made after start, so it cannot end before
		// start + RequestTimeout. Returning earlier with retries left means the
		// writer gave up when one attempt's own slice ran out. Load only delays
		// the return, so this cannot fail spuriously.
		if returned.Before(start.Add(cfg.RequestTimeout)) {
			t.Errorf("returned %v after start with %d of %d attempts, before the shared budget (%v) could end",
				returned.Sub(start), len(attempts), maxAttempts, cfg.RequestTimeout)
		}
	}
	if !errors.Is(err, want) {
		t.Errorf("err=%v after %d attempts, want %v", err, len(attempts), want)
	}
	// The shared context already existed when the transport saw the first send.
	limit := attempts[0].sent.Add(cfg.RequestTimeout)
	for i, a := range attempts {
		if a.deadline.After(limit) {
			t.Errorf("attempt %d deadline %v exceeds shared budget upper bound %v", i+1, a.deadline, limit)
		}
	}
}

// Two quick 503s, then attempts that hang until their deadline. Check the
// deadline on every request, not when the test goroutine gets to run again.
// Fixed backoffs make the fourth attempt start with less than a slice of the
// budget left, so the shared budget, not its own slice, must end it.
func TestInsertBestEffortRetryBudgetIsOneRequestTimeout(t *testing.T) {
	cfg := mkConfig(t, "https://offline.invalid")
	cfg.RequestTimeout = 300 * time.Millisecond
	cfg.InitialBackoff = cfg.RequestTimeout
	cfg.MaxBackoff = cfg.RequestTimeout
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	backoff := cfg.RequestTimeout / 6
	w.rng = rand.New(fixedJitter(backoff))
	slice := cfg.RequestTimeout / 3
	w.client.Timeout = 0 // only the writer's contexts may end the requests
	var attempts []requestAttempt
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		attempts = append(attempts, observeAttempt(t, r, slice))
		if len(attempts) <= 2 {
			return &http.Response{StatusCode: http.StatusServiceUnavailable, Header: make(http.Header), Body: http.NoBody, Request: r}, nil
		}
		<-r.Context().Done()
		return nil, errHungAttempt
	})
	start := time.Now()
	err = w.InsertBestEffort(context.Background(), "traces", []map[string]any{{"id": "tr-1"}})
	checkSharedBudget(t, attempts, cfg, err, start, time.Now())
	// The fourth attempt context is made at least one backoff after the third
	// deadline, so its own slice would end at or after third + backoff + slice.
	// The budget ends earlier: the third attempt started two backoffs into it.
	if len(attempts) == 4 {
		if limit := attempts[2].deadline.Add(backoff + slice); !attempts[3].deadline.Before(limit) {
			t.Errorf("fourth deadline %v, want the budget to cap it strictly before %v", attempts[3].deadline, limit)
		}
	}
	if s := w.Snapshot(); s.CuratedRowsDeadLettered != 1 || s.CuratedRowsLost != 0 {
		t.Errorf("stats %+v, want the row dead-lettered", s)
	}
}

// fixedJitter supplies a known draw below the configured backoff ceiling.
// In particular, a positive backoff really consumes some of the shared budget.
type fixedJitter time.Duration

func (j fixedJitter) Int63() int64 { return int64(j) }
func (fixedJitter) Seed(int64)     {}

// Hung attempts consume their full slice unless the shared budget cuts them off.
func TestInsertBestEffortHungAttemptsStopAtTheBudget(t *testing.T) {
	cfg := mkConfig(t, "https://offline.invalid")
	cfg.RequestTimeout = 300 * time.Millisecond
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	w.rng = rand.New(fixedJitter(time.Millisecond))
	slice := cfg.RequestTimeout / 3
	w.client.Timeout = 0 // only the writer's contexts may end the requests
	var attempts []requestAttempt
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		attempts = append(attempts, observeAttempt(t, r, slice))
		<-r.Context().Done()
		return nil, errHungAttempt
	})
	start := time.Now()
	err = w.InsertBestEffort(context.Background(), "traces", []map[string]any{{"id": "tr-1"}})
	checkSharedBudget(t, attempts, cfg, err, start, time.Now())
	// The budget can end in an earlier backoff. If a third send is reached,
	// two timeouts plus positive backoffs leave strictly less than a third.
	// The second deadline precedes the final send, so this is stronger than
	// comparing to last.sent + slice: a late transport can't hide a fresh slice.
	if len(attempts) >= 3 {
		last := attempts[len(attempts)-1]
		if limit := attempts[1].deadline.Add(slice); !last.deadline.Before(limit) {
			t.Errorf("final deadline %v, want it capped strictly before %v", last.deadline, limit)
		}
	}
	// If both timers were ready in sleepBackoff, the transport may see a
	// fourth request, but it must inherit the already-expired deadline.
	if len(attempts) == 4 && attempts[3].deadline.After(attempts[2].deadline) {
		t.Errorf("fourth attempt extended the expired deadline from %v to %v", attempts[2].deadline, attempts[3].deadline)
	}
	if s := w.Snapshot(); s.CuratedRowsDeadLettered != 1 || s.CuratedRowsLost != 0 {
		t.Errorf("stats %+v, want the row dead-lettered", s)
	}
}

// When the budget ends during a backoff, the error still carries the last
// TrajectDB status next to the deadline.
func TestInsertBestEffortBudgetEndingInABackoffKeepsTheStatus(t *testing.T) {
	cfg := mkConfig(t, "https://offline.invalid")
	cfg.RequestTimeout = 100 * time.Millisecond
	cfg.MaxRetries = 1
	cfg.InitialBackoff = 20 * cfg.RequestTimeout
	cfg.MaxBackoff = cfg.InitialBackoff
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	// The first backoff must outlast the budget, independently of random jitter.
	w.rng = rand.New(fixedJitter(15 * cfg.RequestTimeout))
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: http.StatusServiceUnavailable, Header: make(http.Header),
			Body: io.NopCloser(strings.NewReader("busy")), Request: r}, nil
	})
	start := time.Now()
	err = w.InsertBestEffort(context.Background(), "traces", []map[string]any{{"id": "tr-1"}})
	if elapsed := time.Since(start); elapsed > 10*cfg.RequestTimeout {
		t.Errorf("InsertBestEffort took %v, exceeded hang guard %v", elapsed, 10*cfg.RequestTimeout)
	}
	var se *StatusError
	if !errors.As(err, &se) || se.Status != http.StatusServiceUnavailable {
		t.Errorf("err=%v, want it to carry the 503 StatusError", err)
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("err=%v, want it to carry the budget's deadline", err)
	}
	if s := w.Snapshot(); s.CuratedRowsDeadLettered != 1 {
		t.Errorf("stats %+v, want the row dead-lettered", s)
	}
}

func TestEncodeRowLeavesHTMLUnescaped(t *testing.T) {
	// &, <, > are plain text; the json package's default HTML-escape would
	// turn each into six bytes and bloat payloads.
	if b := encodeLine(t, map[string]any{"k": "<a&b>"}); !strings.Contains(string(b), "<a&b>") {
		t.Errorf("HTML should not be escaped: %q", string(b))
	}
}

func TestContextCancellationStopsRetries(t *testing.T) {
	cfg := mkConfig(t, "https://offline.invalid")
	cfg.InitialBackoff = time.Minute
	cfg.MaxBackoff = cfg.InitialBackoff
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	// A long fixed backoff cannot be ready alongside the cancellation, so the
	// backoff must end on the cancellation before a second attempt.
	w.rng = rand.New(fixedJitter(30 * time.Second))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	calls := 0
	w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
		calls++
		cancel()
		return &http.Response{StatusCode: http.StatusInternalServerError, Body: http.NoBody, Request: r}, nil
	})
	err = w.Insert(ctx, []map[string]any{{"id": "x"}})
	if !errors.Is(err, context.Canceled) || calls != 1 {
		t.Fatalf("err=%v after %d attempts, want cancellation after the first", err, calls)
	}
}
