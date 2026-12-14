package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"golang.org/x/sync/semaphore"
)

// paddedRow is an encodable span row of about 120 bytes of JSON, so that
// with SetMaxInsertBytes(200) every insert holds two encodable rows (rows
// that cannot be encoded add no bytes).
func paddedRow(id string) map[string]any {
	return map[string]any{"trace_id": "t-" + id, "id": id, "pad": strings.Repeat("x", 100)}
}

// badRow is a span row that cannot be encoded (a NaN cost).
func badRow(id string) map[string]any {
	return map[string]any{"trace_id": "t-" + id, "id": id, "cost": math.NaN()}
}

// newStubWriter returns a writer against handler, with a JSON log in logs.
func newStubWriter(t *testing.T, handler http.HandlerFunc, deadLetter string) (*Writer, *bytes.Buffer) {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	if deadLetter == "" {
		deadLetter = t.TempDir() + "/dl.jsonl"
	}
	w, err := New(Config{URL: srv.URL, MaxRetries: 1, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
		RequestTimeout: 5 * time.Second, DeadLetterFile: deadLetter})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	var logs bytes.Buffer
	w.SetLogger(slog.New(slog.NewJSONHandler(&logs, nil)))
	return w, &logs
}

// A refused insert holding several rows, one of them left out as
// unencodable: markHeld skips that row (already dead-lettered) and holds the
// others. Rows: [a, bad1, ptr | e, bad2, f], two inserts of two encodable
// rows each; the table refuses the first (it holds a pointer column).
//
// Sequential: the batch stops at the refusal before the second insert is
// encoded, so bad2 is held like the other unsent rows (the caller's retry
// dead-letters it). Concurrent, one slot: the second insert is encoded (bad2
// dead-lettered) while the first is in flight, then waits for the slot and
// sees the refusal, so bad2 is not held.
func TestInsertHoldSkipsUnencodableRowInRefusedInsert(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				if bytes.Contains(body, []byte(`"pointer"`)) {
					w.Header().Set("X-ClickHouse-Exception-Code", "117")
					http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: payload_envelope: (at row 1)", http.StatusBadRequest)
				}
			}, "")
			w.SetMaxInsertBytes(200)
			if concurrent {
				w.inserts = semaphore.NewWeighted(1)
			}
			ptr := paddedRow("ptr")
			ptr["pointer"] = true
			rows := []map[string]any{paddedRow("a"), badRow("bad1"), ptr, paddedRow("e"), badRow("bad2"), paddedRow("f")}

			confirmed, held, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{StrictColumns: true, HoldSchemaRefusals: true})
			if !IsSchemaMismatch(err) {
				t.Fatalf("the refusal must be returned: %v", err)
			}
			if fmt.Sprint(confirmed) != "[false false false false false false]" {
				t.Fatalf("confirmed %v, want none", confirmed)
			}
			wantHeld, wantDL := "[true false true true true true]", []any{"bad1"}
			if concurrent {
				wantHeld, wantDL = "[true false true true false true]", []any{"bad1", "bad2"}
			}
			if fmt.Sprint(held) != wantHeld {
				t.Fatalf("held %v, want %s", held, wantHeld)
			}
			var ids []any
			for _, l := range deadLetterLines(t, w.cfg.DeadLetterFile) {
				ids = append(ids, l["id"])
			}
			if !reflect.DeepEqual(ids, wantDL) {
				t.Fatalf("dead-lettered %v, want %v", ids, wantDL)
			}
			if s := w.Snapshot(); s.RowsUnencodable != uint64(len(wantDL)) || s.RowsDeadLettered != uint64(len(wantDL)) {
				t.Errorf("stats %+v", s)
			}
		})
	}
}

// ClickHouse is unavailable and every insert of the batch holds a row left
// out as unencodable. Whichever insert stops the batch (concurrent, two
// slots: the third or the fourth, as an insert that waited for a slot is
// still sent; sequential: the rest after the first), its unencodable row is dead-lettered once, with the
// insert's rows, never again with the unsent rest. Every row ends up in the
// dead-letter file exactly once.
func TestInsertUnavailableStopKeepsUnencodableRowOnce(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				http.Error(w, "unavailable", http.StatusServiceUnavailable)
			}, "")
			w.SetMaxInsertBytes(200)
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			// Five inserts of [good, bad, good].
			var rows []map[string]any
			var bad []string
			for c := 0; c < 5; c++ {
				id := fmt.Sprintf("b%d", c)
				bad = append(bad, id)
				rows = append(rows, paddedRow(fmt.Sprintf("g%da", c)), badRow(id), paddedRow(fmt.Sprintf("g%db", c)))
			}

			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			if err == nil {
				t.Fatal("Insert succeeded against a ClickHouse that refuses everything")
			}
			for i, ok := range confirmed {
				if ok {
					t.Fatalf("row %d confirmed", i)
				}
			}
			seen := map[any]int{}
			for _, l := range deadLetterLines(t, w.cfg.DeadLetterFile) {
				seen[l["id"]]++
				if strings.HasPrefix(l["id"].(string), "b") && (l["cost"] != nil || l[deadLetterReasonKey] == nil) {
					t.Errorf("unencodable row's line %v, want cost null and a reason", l)
				}
			}
			for _, r := range rows {
				if seen[r["id"]] != 1 {
					t.Errorf("row %v dead-lettered %d times, want once (all: %v)", r["id"], seen[r["id"]], seen)
				}
			}
			if s := w.Snapshot(); s.RowsUnencodable != uint64(len(bad)) || s.RowsDeadLettered != uint64(len(rows)) {
				t.Errorf("stats %+v, want %d unencodable, %d dead-lettered", s, len(bad), len(rows))
			}
		})
	}
}

// One insert's unencodable rows go to the dead-letter file in one write and
// are reported as one error naming them; each still gets its log line, after
// the write.
func TestInsertDeadLettersInsertsUnencodableRowsTogether(t *testing.T) {
	for _, perInsert := range []bool{false, true} {
		t.Run(fmt.Sprintf("chunked=%v", perInsert), func(t *testing.T) {
			w, logs := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
			}, "")
			rows := []map[string]any{paddedRow("g0"), badRow("b1"), badRow("b2"), paddedRow("g3"), badRow("b4"), paddedRow("g5")}
			wantErrs := 1
			if perInsert {
				// Inserts: [g0 b1 b2 g3] [b4 g5].
				w.SetMaxInsertBytes(200)
				wantErrs = 2
			}
			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			if fmt.Sprint(confirmed) != "[true false false true false true]" {
				t.Fatalf("confirmed %v", confirmed)
			}
			if err == nil || strings.Count(err.Error(), "could not be encoded") != wantErrs {
				t.Fatalf("err %v, want %d dead-letter reports", err, wantErrs)
			}
			if !strings.Contains(err.Error(), "row 1 (columns cost), row 2 (columns cost)") {
				t.Errorf("err %v, want the first insert's rows named together", err)
			}
			if n := len(deadLetterLines(t, w.cfg.DeadLetterFile)); n != 3 {
				t.Errorf("%d dead-letter lines, want 3", n)
			}
			if s := w.Snapshot(); s.RowsUnencodable != 3 || s.RowsDeadLettered != 3 || s.RowsInserted != 3 {
				t.Errorf("stats %+v", s)
			}
			if n := strings.Count(logs.String(), `"event":"chwriter_row_unencodable"`); n != 3 {
				t.Errorf("%d log lines, want one per row: %s", n, logs)
			}
		})
	}
}

// The per-row log lines are rate-limited: the first unencodableLogBurst of
// an interval are logged, the rest counted in UnencodableLogsSuppressed; the
// first line of the next interval carries the number suppressed. Row counts
// are unaffected.
func TestUnencodableLogIsRateLimited(t *testing.T) {
	w, logs := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
	}, "")
	now := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	w.now = func() time.Time { return now }
	const bad = unencodableLogBurst + 10
	rows := []map[string]any{paddedRow("g")}
	for i := 0; i < bad; i++ {
		rows = append(rows, badRow(fmt.Sprintf("b%d", i)))
	}
	if _, err := w.InsertConfirmed(context.Background(), rows); err == nil {
		t.Fatal("want the left-out rows reported")
	}
	if n := strings.Count(logs.String(), `"event":"chwriter_row_unencodable"`); n != unencodableLogBurst {
		t.Fatalf("%d log lines, want %d", n, unencodableLogBurst)
	}
	if s := w.Snapshot(); s.RowsUnencodable != bad || s.RowsDeadLettered != bad || s.UnencodableLogsSuppressed != bad-unencodableLogBurst {
		t.Fatalf("stats %+v", s)
	}
	if n := len(deadLetterLines(t, w.cfg.DeadLetterFile)); n != bad {
		t.Fatalf("%d dead-letter lines, want %d", n, bad)
	}

	// Still inside the interval: suppressed.
	now = now.Add(unencodableLogInterval - time.Second)
	logs.Reset()
	_, _ = w.InsertConfirmed(context.Background(), []map[string]any{badRow("late")})
	if logs.Len() != 0 {
		t.Fatalf("logged inside the interval: %s", logs)
	}

	// Next interval: logged again, with the number suppressed before it.
	now = now.Add(time.Second)
	_, _ = w.InsertConfirmed(context.Background(), []map[string]any{badRow("next")})
	want := fmt.Sprintf(`"suppressed":%d`, bad-unencodableLogBurst+1)
	if !strings.Contains(logs.String(), `"span_id":"next"`) || !strings.Contains(logs.String(), want) {
		t.Fatalf("log %s, want the row and %s", logs, want)
	}
	if s := w.Snapshot(); s.RowsUnencodable != bad+2 || s.UnencodableLogsSuppressed != bad-unencodableLogBurst+1 {
		t.Fatalf("stats %+v", s)
	}
}

// When the dead-letter write fails, the row is still left out of the insert
// and counted, its failure is logged at error level (ids and columns, no
// values) instead of a dead-lettered line, and the error says so. The other
// rows are inserted and confirmed.
func TestInsertUnencodableDeadLetterWriteFails(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			// A directory cannot be opened for writing.
			w, logs := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
			}, t.TempDir())
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			rows := spanRows(3)
			makeUnencodable(rows, 1)
			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			if fmt.Sprint(confirmed) != "[true false true]" {
				t.Fatalf("confirmed %v", confirmed)
			}
			if err == nil || !strings.Contains(err.Error(), "could not be encoded") || !strings.Contains(err.Error(), "dead-letter write failed") {
				t.Fatalf("err %v, want the failed dead-letter write reported", err)
			}
			if s := w.Snapshot(); s.RowsUnencodable != 1 || s.RowsDeadLettered != 0 || s.RowsInserted != 2 {
				t.Errorf("stats %+v, want 1 unencodable, none dead-lettered, 2 inserted", s)
			}
			log := logs.String()
			for _, want := range []string{`"level":"ERROR"`, `"event":"chwriter_row_unencodable_dead_letter_failed"`, `"span_id":"s-1"`, `"columns":["attrs_number","cost"]`} {
				if !strings.Contains(log, want) {
					t.Errorf("log %s lacks %s", log, want)
				}
			}
			if strings.Contains(log, `"event":"chwriter_row_unencodable"`) {
				t.Errorf("log %s claims the row was dead-lettered", log)
			}
			// Ids, columns, row counts and the write's error only: no field
			// could hold a value of the row.
			allowed := map[string]bool{"time": true, "level": true, "msg": true, "event": true, "table": true,
				"trace_id": true, "span_id": true, "columns": true, "err": true, "suppressed": true, "rows": true}
			for _, line := range strings.Split(strings.TrimSpace(log), "\n") {
				var m map[string]any
				if err := json.Unmarshal([]byte(line), &m); err != nil {
					t.Fatalf("log line %q: %v", line, err)
				}
				for k := range m {
					if !allowed[k] {
						t.Errorf("log line has field %q: %s", k, line)
					}
				}
			}
		})
	}
}

// The curated path logs each table's own identity keys: end_user_id,
// trace_session_id, and for traces the row's id as trace_id. Never a span_id.
func TestInsertBestEffortLogsTableIdentity(t *testing.T) {
	w, logs := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
	}, "")
	for table, c := range map[string]struct {
		row  map[string]any
		want []string
	}{
		"end_users": {
			map[string]any{"project_id": "p-1", "end_user_id": "eu-1", "metadata": math.NaN()},
			[]string{`"project_id":"p-1"`, `"end_user_id":"eu-1"`},
		},
		"trace_sessions": {
			map[string]any{"project_id": "p-2", "trace_session_id": "ts-1", "x": math.Inf(1)},
			[]string{`"project_id":"p-2"`, `"trace_session_id":"ts-1"`},
		},
		"traces": {
			map[string]any{"project_id": "p-3", "id": "tr-1", "x": math.NaN()},
			[]string{`"project_id":"p-3"`, `"trace_id":"tr-1"`},
		},
	} {
		logs.Reset()
		if err := w.InsertBestEffort(context.Background(), table, []map[string]any{c.row}); err == nil {
			t.Fatalf("%s: want the left-out row reported", table)
		}
		log := logs.String()
		for _, want := range append(c.want, `"table":"`+table+`"`) {
			if !strings.Contains(log, want) {
				t.Errorf("%s: log %s lacks %s", table, log, want)
			}
		}
		if strings.Contains(log, "span_id") {
			t.Errorf("%s: log %s names a span_id", table, log)
		}
	}
}

// encodableValue on the shapes span rows carry: NaN in resource_attrs (a
// map[string]any of flattened attributes), in nested curated metadata, in
// []any, in []float64 and map[string]float64; an unsupported value becomes
// null on its own, its siblings kept. The result always encodes and the
// input is not modified.
func TestEncodableValueRealisticShapes(t *testing.T) {
	nan, inf := math.NaN(), math.Inf(1)
	for name, c := range map[string]struct {
		in   any
		want string
	}{
		"resource_attrs": {
			map[string]any{"service.name": "svc", "sample.rate": nan, "weight": 2.5, "pid": int64(7), "ok": true},
			`{"ok":true,"pid":7,"sample.rate":null,"service.name":"svc","weight":2.5}`,
		},
		"nested metadata": {
			map[string]any{"a": map[string]any{"b": inf, "c": "x"}, "list": []any{1.0, nan, "s", map[string]any{"d": math.Inf(-1)}}},
			`{"a":{"b":null,"c":"x"},"list":[1,null,"s",{"d":null}]}`,
		},
		"slice":             {[]any{nan, 1.0, []any{inf}}, `[null,1,[null]]`},
		"float64 slice":     {[]float64{1, nan}, `[1,null]`},
		"float map":         {map[string]float64{"x": inf, "y": 2}, `{"y":2}`},
		"float32":           {float32(math.NaN()), `null`},
		"unsupported":       {make(chan int), `null`},
		"unsupported entry": {map[string]any{"f": func() {}, "k": "v", "n": nan}, `{"f":null,"k":"v","n":null}`},
		"finite":            {map[string]any{"k": 1.5}, `{"k":1.5}`},
	} {
		got, err := json.Marshal(encodableValue(c.in))
		if err != nil {
			t.Errorf("%s: result does not encode: %v", name, err)
			continue
		}
		if string(got) != c.want {
			t.Errorf("%s: %s, want %s", name, got, c.want)
		}
	}

	// deadLetterSafe on a span row whose resource_attrs hold a NaN: only that
	// column changes, it is named, and the caller's row is untouched.
	attrs := map[string]any{"service.name": "svc", "sample.rate": nan}
	row := map[string]any{"id": "s", "resource_attrs": attrs, "cost": 0.1}
	safe, columns := deadLetterSafe(row)
	if !reflect.DeepEqual(columns, []string{"resource_attrs"}) {
		t.Fatalf("columns %v", columns)
	}
	if b, err := json.Marshal(safe); err != nil || !bytes.Contains(b, []byte(`"resource_attrs":{"sample.rate":null,"service.name":"svc"}`)) {
		t.Fatalf("dead-letter copy %s %v", b, err)
	}
	if !math.IsNaN(attrs["sample.rate"].(float64)) {
		t.Fatal("the caller's resource_attrs were modified")
	}
}
