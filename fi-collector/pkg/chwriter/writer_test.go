package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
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

// These transport contracts do not open listeners or contact ClickHouse.
func TestInsertConfirmationRequestSettings(t *testing.T) {
	for _, async := range []bool{false, true} {
		for _, curated := range []bool{false, true} {
			t.Run(fmt.Sprintf("async=%t/curated=%t", async, curated), func(t *testing.T) {
				cfg := mkConfig(t, "https://offline.invalid")
				cfg.AsyncInsert = async
				w, err := New(cfg)
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = w.Close() })
				calls := 0
				w.client.Transport = confirmationRoundTripper(func(r *http.Request) (*http.Response, error) {
					calls++
					q := r.URL.Query()
					wantAsync, wantWait, wantSkip, wantParams := "0", "", "1", 4
					if async {
						wantAsync, wantWait, wantParams = "1", "0", 5
					}
					table := "spans"
					if curated {
						// Only span inserts set type_json_skip_duplicated_paths.
						table, wantSkip = "end_users", ""
						wantParams--
					}
					if q.Get("async_insert") != wantAsync || q.Get("wait_for_async_insert") != wantWait ||
						q.Get("type_json_skip_duplicated_paths") != wantSkip || len(q) != wantParams {
						t.Errorf("unexpected insert settings: %v", q)
					}
					if q.Get("database") != cfg.Database || q.Get("query") != "INSERT INTO "+table+" FORMAT JSONEachRow" || r.Method != http.MethodPost {
						t.Errorf("insert target or method changed: %s %v", r.Method, q)
					}
					return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: http.NoBody, Request: r}, nil
				})
				rows := []map[string]any{{"id": "one"}}
				if curated {
					err = w.InsertBestEffort(context.Background(), "end_users", rows)
				} else {
					err = w.Insert(context.Background(), rows)
				}
				if err != nil || calls != 1 {
					t.Fatalf("successful insert: calls=%d err=%v", calls, err)
				}
			})
		}
	}
}

func TestInsertConfirmationResponse(t *testing.T) {
	for _, tc := range []struct {
		name, body, exception, trailer string
		readErr                        error
		length                         int64
		confirmed                      bool
	}{
		{name: "empty", confirmed: true},
		{name: "whitespace", body: " \r\n\t", length: 4, confirmed: true},
		{name: "unknown length", length: -1, confirmed: true},
		{name: "exception header", exception: "241"},
		{name: "exception trailer", trailer: "241"},
		{name: "exception body", body: "Code: 241. DB::Exception: private-source-value", length: -1},
		{name: "late exception body", body: strings.Repeat(" ", 1024) + "DB::Exception: private-source-value", length: -1},
		{name: "unexpected body", body: "private-source-value", length: -1},
		{name: "truncated framing", body: " ", length: 2},
		{name: "unexpected EOF", body: " ", length: -1, readErr: io.ErrUnexpectedEOF},
		{name: "read error", length: -1, readErr: errors.New("response interrupted")},
		{name: "oversized response", body: strings.Repeat(" ", 4097), length: -1},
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
				rows := []map[string]any{{"id": "private-span", "attrs_string": map[string]any{"key": "<a&b>"}}}
				want := []byte("{\"attrs_string\":{\"key\":\"<a&b>\"},\"id\":\"private-span\"}\n")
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
					resp := &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Trailer: make(http.Header), Body: responseBody, ContentLength: tc.length, Request: r}
					if tc.exception != "" {
						resp.Header.Set("X-ClickHouse-Exception-Code", tc.exception)
					}
					if tc.trailer != "" {
						resp.Trailer.Set("X-ClickHouse-Exception-Code", tc.trailer)
					}
					return resp, nil
				})
				if curated {
					err = w.InsertBestEffort(context.Background(), "end_users", rows)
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
				if after, _ := encodeBatch(rows); !bytes.Equal(after, want) {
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
					if encoded, _ := encodeBatch([]map[string]any{row}); !bytes.Equal(encoded, want) {
						t.Error("canonical dead-letter row changed")
					}
				}
			})
		}
	}
}

func TestInsertConfirmationPreservesExistingRetryPolicy(t *testing.T) {
	for _, firstStatus := range []int{0, http.StatusInternalServerError, http.StatusTooManyRequests, http.StatusBadRequest} {
		t.Run(fmt.Sprint(firstStatus), func(t *testing.T) {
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
				if calls == 1 && firstStatus == 0 {
					return nil, errors.New("existing transport failure")
				}
				status := http.StatusOK
				if calls == 1 {
					status = firstStatus
				}
				return &http.Response{StatusCode: status, Header: make(http.Header), Body: http.NoBody, Request: r}, nil
			})
			err = w.Insert(context.Background(), []map[string]any{{"id": "one"}})
			if firstStatus == http.StatusBadRequest {
				if err == nil || calls != 1 || w.Snapshot().BatchesRetried != 0 {
					t.Fatalf("4xx policy changed: calls=%d err=%v", calls, err)
				}
			} else if err != nil || calls != 2 || w.Snapshot().BatchesRetried != 1 {
				t.Fatalf("retry policy changed: calls=%d err=%v", calls, err)
			}
		})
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
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
		return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: http.NoBody, Request: r}, nil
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
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
	if atomic.LoadInt32(&calls) != 1 {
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
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
	_, err := New(mkConfig(t, "http://default:"+password+"@clickhouse:8123/%zz"))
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
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
	if err := w.InsertBestEffort(context.Background(), "end_users", rows); err != nil {
		t.Fatalf("InsertBestEffort end_users: %v", err)
	}
	if err := w.InsertBestEffort(context.Background(), "trace_sessions", rows); err != nil {
		t.Fatalf("InsertBestEffort trace_sessions: %v", err)
	}
	// Pinned Insert still goes to spans.
	if err := w.Insert(context.Background(), rows); err != nil {
		t.Fatalf("Insert: %v", err)
	}

	if len(gotQueries) != 3 {
		t.Fatalf("expected 3 inserts, got %d", len(gotQueries))
	}
	if !strings.Contains(gotQueries[0], "INSERT INTO end_users FORMAT JSONEachRow") {
		t.Errorf("query[0] should target end_users: %q", gotQueries[0])
	}
	if !strings.Contains(gotQueries[1], "INSERT INTO trace_sessions FORMAT JSONEachRow") {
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
		{"400 not retried", []int{400}, false, 1, Stats{CuratedBatchesFailed: 1, CuratedRowsDeadLettered: 2}},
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
				if q := r.URL.Query().Get("query"); q != "INSERT INTO end_users FORMAT JSONEachRow" {
					t.Errorf("query %q, want the end_users insert", q)
				}
				if status < 0 {
					<-r.Context().Done()
					return nil, r.Context().Err()
				}
				if status == 0 {
					return nil, errors.New("connection reset")
				}
				return &http.Response{StatusCode: status, Header: make(http.Header), Body: http.NoBody, Request: r}, nil
			})
			rows := []map[string]any{{"end_user_id": "eu-1"}, {"end_user_id": "eu-2"}}
			err = w.InsertBestEffort(context.Background(), "end_users", rows)
			failed := tc.want.CuratedBatchesFailed > 0
			if (err != nil) != failed || calls != tc.wantCalls {
				t.Fatalf("calls=%d err=%v, want %d calls and failed=%t", calls, err, tc.wantCalls, failed)
			}
			if got := w.Snapshot(); got != tc.want {
				t.Errorf("stats=%+v want=%+v", got, tc.want)
			}
			// The drain log reads the ClickHouse status and the loss off the error.
			var se *StatusError
			if failed && (!errors.As(err, &se) || errors.Is(err, ErrDeadLetterWrite) != tc.failDL) {
				t.Errorf("err %v: want the ClickHouse status, and ErrDeadLetterWrite=%t", err, tc.failDL)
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
				if l[deadLetterTableKey] != "end_users" || l["end_user_id"] != rows[i]["end_user_id"] {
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
// ClickHouse status next to the deadline.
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

func TestEncodeBatchEscapesUnescapedHTML(t *testing.T) {
	// CH treats &, <, > literally; we must NOT use the json package's default
	// HTML-escape which would turn "a&b" into "a&b" and bloat payloads.
	b, skipped := encodeBatch([]map[string]any{{"k": "<a&b>"}})
	if len(skipped) != 0 {
		t.Fatalf("rows left out: %v", skipped)
	}
	if !strings.Contains(string(b), "<a&b>") {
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
