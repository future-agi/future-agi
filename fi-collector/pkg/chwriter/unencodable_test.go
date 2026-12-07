package chwriter

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/sync/semaphore"
)

// spanRows returns n encodable span rows with ids s-0, s-1, ...
func spanRows(n int) []map[string]any {
	rows := make([]map[string]any, n)
	for i := range rows {
		rows[i] = map[string]any{
			"trace_id":     fmt.Sprintf("t-%d", i),
			"id":           fmt.Sprintf("s-%d", i),
			"cost":         0.1,
			"attrs_number": map[string]float64{"x": 1},
		}
	}
	return rows
}

// makeUnencodable gives row i a NaN cost and an +Inf attrs_number value.
func makeUnencodable(rows []map[string]any, i int) {
	rows[i]["cost"] = math.NaN()
	rows[i]["attrs_number"] = map[string]float64{"x": math.Inf(1), "y": 2}
}

// deadLetterLines parses every line of the dead-letter file; each must be
// valid JSON.
func deadLetterLines(t *testing.T, path string) []map[string]any {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	var out []map[string]any
	sc := bufio.NewScanner(bytes.NewReader(b))
	sc.Buffer(nil, 1<<26)
	for sc.Scan() {
		var m map[string]any
		if err := json.Unmarshal(sc.Bytes(), &m); err != nil {
			t.Fatalf("dead-letter line is not valid JSON: %v", err)
		}
		out = append(out, m)
	}
	return out
}

// A row that cannot be JSON-encoded is left out of its insert, counted,
// logged by trace and span id, and dead-lettered as valid JSON with the bad
// values as null and a reason field; every other row of the batch is
// inserted and confirmed. Covers the row first, in the middle and last, one
// insert per batch or one per row, sequential and concurrent inserts.
func TestInsertLeavesOutUnencodableRow(t *testing.T) {
	const n = 5
	for _, concurrent := range []bool{false, true} {
		for _, perRow := range []bool{false, true} {
			for _, bad := range []int{0, 2, n - 1} {
				t.Run(fmt.Sprintf("concurrent=%v/perRow=%v/bad=%d", concurrent, perRow, bad), func(t *testing.T) {
					w, ch, dl := newChunkWriter(t, "")
					if perRow {
						w.SetMaxInsertBytes(1)
					}
					if concurrent {
						w.SetMaxConcurrentInserts(4)
					}
					var logs bytes.Buffer
					w.SetLogger(slog.New(slog.NewJSONHandler(&logs, nil)))
					rows := spanRows(n)
					makeUnencodable(rows, bad)

					confirmed, err := w.InsertConfirmed(context.Background(), rows)
					if err == nil || !strings.Contains(err.Error(), "could not be encoded") {
						t.Fatalf("InsertConfirmed: %v, want the left-out row reported", err)
					}
					for i, ok := range confirmed {
						if ok != (i != bad) {
							t.Fatalf("confirmed %v, want every row but %d", confirmed, bad)
						}
					}

					ch.mu.Lock()
					var sent int
					for _, b := range ch.bodies {
						sent += lineCount(b)
						if bytes.Contains(b, []byte(fmt.Sprintf(`"s-%d"`, bad))) {
							t.Errorf("the unencodable row was sent: %s", b)
						}
					}
					ch.mu.Unlock()
					if sent != n-1 {
						t.Errorf("%d rows sent, want %d", sent, n-1)
					}

					if s := w.Snapshot(); s.RowsInserted != n-1 || s.RowsUnencodable != 1 || s.RowsDeadLettered != 1 || s.BatchesFailed != 0 {
						t.Errorf("stats %+v, want %d inserted, 1 unencodable, 1 dead-lettered, no failed batch", s, n-1)
					}

					lines := deadLetterLines(t, dl)
					if len(lines) != 1 {
						t.Fatalf("%d dead-letter lines, want 1", len(lines))
					}
					got := lines[0]
					if got["id"] != fmt.Sprintf("s-%d", bad) || got["trace_id"] != fmt.Sprintf("t-%d", bad) {
						t.Errorf("dead-letter line is for %v/%v, want row %d", got["trace_id"], got["id"], bad)
					}
					if v, ok := got["cost"]; !ok || v != nil {
						t.Errorf("cost %v, want null", v)
					}
					if m, _ := got["attrs_number"].(map[string]any); m == nil || m["y"] != 2.0 {
						t.Errorf("attrs_number %v, want y kept", got["attrs_number"])
					} else if _, ok := m["x"]; ok {
						t.Errorf("attrs_number %v, want the non-finite x left out", m)
					}
					if reason, _ := got[deadLetterReasonKey].(string); !strings.Contains(reason, "attrs_number,cost") {
						t.Errorf("reason %q, want the columns named", reason)
					}
					if !math.IsNaN(rows[bad]["cost"].(float64)) {
						t.Error("the caller's row was modified")
					}

					log := logs.String()
					for _, want := range []string{
						`"event":"chwriter_row_unencodable"`,
						fmt.Sprintf(`"trace_id":"t-%d"`, bad),
						fmt.Sprintf(`"span_id":"s-%d"`, bad),
						`"columns":["attrs_number","cost"]`,
					} {
						if !strings.Contains(log, want) {
							t.Errorf("log %q lacks %s", log, want)
						}
					}
				})
			}
		}
	}
}

// Every row unencodable: nothing is sent, every row is dead-lettered.
func TestInsertAllRowsUnencodable(t *testing.T) {
	w, ch, dl := newChunkWriter(t, "")
	w.SetLogger(slog.New(slog.NewTextHandler(io.Discard, nil)))
	rows := spanRows(3)
	for i := range rows {
		makeUnencodable(rows, i)
	}
	confirmed, err := w.InsertConfirmed(context.Background(), rows)
	if err == nil || fmt.Sprint(confirmed) != "[false false false]" {
		t.Fatalf("confirmed %v err %v", confirmed, err)
	}
	if len(ch.bodies) != 0 {
		t.Errorf("%d inserts sent, want none", len(ch.bodies))
	}
	if n := len(deadLetterLines(t, dl)); n != 3 {
		t.Errorf("%d dead-letter lines, want 3", n)
	}
	if s := w.Snapshot(); s.RowsUnencodable != 3 || s.RowsDeadLettered != 3 || s.RowsInserted != 0 || s.BatchesFailed != 0 {
		t.Errorf("stats %+v", s)
	}
}

// With HoldSchemaRefusals, a row left out as unencodable (already
// dead-lettered) is never held for the caller to send again.
func TestInsertHoldSkipsUnencodableRow(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				if bytes.Contains(body, []byte(`"pointer"`)) {
					w.Header().Set("X-ClickHouse-Exception-Code", "117")
					http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: payload_envelope: (at row 1)", http.StatusBadRequest)
				}
			}))
			defer srv.Close()
			cfg := mkConfig(t, srv.URL)
			w, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			defer w.Close()
			w.SetLogger(slog.New(slog.NewTextHandler(io.Discard, nil)))
			w.SetMaxInsertBytes(1)
			if concurrent {
				w.inserts = semaphore.NewWeighted(1)
			}
			rows := []map[string]any{
				{"id": "a", "cost": math.NaN()},
				{"id": "b", "pointer": true},
				{"id": "c"},
			}
			confirmed, held, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{StrictColumns: true, HoldSchemaRefusals: true})
			if !IsSchemaMismatch(err) {
				t.Fatalf("the refusal must still be returned: %v", err)
			}
			if fmt.Sprint(confirmed) != "[false false false]" || fmt.Sprint(held) != "[false true true]" {
				t.Fatalf("confirmed %v held %v", confirmed, held)
			}
			lines := deadLetterLines(t, cfg.DeadLetterFile)
			if len(lines) != 1 || lines[0]["id"] != "a" {
				t.Fatalf("dead-letter lines %v, want only the unencodable row", lines)
			}
		})
	}
}

// When ClickHouse is down and the rest of a batch is dead-lettered unsent,
// an unencodable row among them is written as valid JSON too instead of
// ending the dead-letter write.
func TestDeadLetterUnsentUnencodableRow(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			var mu sync.Mutex
			calls := 0
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				mu.Lock()
				calls++
				mu.Unlock()
				http.Error(w, "unavailable", http.StatusServiceUnavailable)
			}))
			t.Cleanup(srv.Close)
			dl := t.TempDir() + "/dl.jsonl"
			w, err := New(Config{URL: srv.URL, MaxRetries: 1, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
				RequestTimeout: 5 * time.Second, DeadLetterFile: dl})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = w.Close() })
			w.SetLogger(slog.New(slog.NewTextHandler(io.Discard, nil)))
			w.SetMaxInsertBytes(1)
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			// The unencodable row is last, so it is still unsent when an
			// earlier insert gives up (sequential: after row 0; concurrent,
			// two slots: once row 2 has waited for a slot).
			rows := spanRows(6)
			makeUnencodable(rows, 5)
			if err := w.Insert(context.Background(), rows); err == nil {
				t.Fatal("Insert succeeded against a ClickHouse that refuses everything")
			}
			lines := deadLetterLines(t, dl)
			if len(lines) != len(rows) {
				t.Fatalf("%d dead-letter lines, want %d", len(lines), len(rows))
			}
			ids := map[any]map[string]any{}
			for _, l := range lines {
				ids[l["id"]] = l
			}
			if bad := ids["s-5"]; bad == nil || bad["cost"] != nil || bad[deadLetterReasonKey] == nil {
				t.Errorf("unencodable row's dead-letter line %v, want cost null and a reason", bad)
			}
			if good := ids["s-0"]; good == nil || good[deadLetterReasonKey] != nil || good["cost"] != 0.1 {
				t.Errorf("encodable row's dead-letter line %v, want it verbatim", good)
			}
			if s := w.Snapshot(); s.RowsDeadLettered != uint64(len(rows)) || s.RowsUnencodable != 1 {
				t.Errorf("stats %+v, want %d dead-lettered, 1 unencodable", s, len(rows))
			}
		})
	}
}

// The best-effort curated path sends the encodable rows, counts the others
// in CuratedRowsUnencodable only, and never dead-letters.
func TestInsertBestEffortLeavesOutUnencodableRow(t *testing.T) {
	var mu sync.Mutex
	var bodies [][]byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		bodies = append(bodies, b)
		mu.Unlock()
	}))
	defer srv.Close()
	cfg := mkConfig(t, srv.URL)
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	w.SetLogger(slog.New(slog.NewTextHandler(io.Discard, nil)))

	rows := []map[string]any{{"id": "u1", "v": 1.0}, {"id": "u2", "v": math.Inf(-1)}, {"id": "u3", "v": 3.0}}
	if err := w.InsertBestEffort(context.Background(), "end_users", rows); err == nil {
		t.Fatal("the left-out row must be reported")
	}
	mu.Lock()
	if len(bodies) != 1 || lineCount(bodies[0]) != 2 || bytes.Contains(bodies[0], []byte(`"u2"`)) {
		t.Fatalf("bodies %q, want one insert of u1 and u3", bodies)
	}
	mu.Unlock()
	s := w.Snapshot()
	if s.CuratedBatchesInserted != 1 || s.CuratedRowsUnencodable != 1 || s.CuratedBatchesFailed != 0 {
		t.Errorf("curated stats %+v", s)
	}
	if s.RowsUnencodable != 0 || s.RowsDeadLettered != 0 {
		t.Errorf("span stats must stay 0: %+v", s)
	}
	if _, err := os.Stat(cfg.DeadLetterFile); !os.IsNotExist(err) {
		t.Errorf("the curated path must not dead-letter: %v", err)
	}

	// Every row unencodable: nothing is sent and the batch counts as failed.
	if err := w.InsertBestEffort(context.Background(), "end_users", []map[string]any{{"id": "u4", "v": math.NaN()}}); err == nil {
		t.Fatal("want an error")
	}
	mu.Lock()
	n := len(bodies)
	mu.Unlock()
	if s := w.Snapshot(); n != 1 || s.CuratedBatchesFailed != 1 || s.CuratedRowsUnencodable != 2 {
		t.Errorf("%d inserts, stats %+v", n, s)
	}
}
