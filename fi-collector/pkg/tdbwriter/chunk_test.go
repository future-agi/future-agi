package tdbwriter

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
)

// chunkDB records insert bodies; failRow makes every insert holding that row
// fail.
type chunkDB struct {
	mu     sync.Mutex
	bodies [][]byte
}

func newChunkWriter(t *testing.T, failRow string) (*Writer, *chunkDB, string) {
	t.Helper()
	ch := &chunkDB{}
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		ch.mu.Lock()
		ch.bodies = append(ch.bodies, b)
		ch.mu.Unlock()
		if failRow != "" && bytes.Contains(b, []byte(failRow)) {
			http.Error(w, "Code: 27. DB::Exception: bad row", http.StatusBadRequest)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(srv.Close)
	dl := t.TempDir() + "/dl.jsonl"
	w, err := New(Config{URL: srv.URL, MaxRetries: 1, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
		RequestTimeout: 5 * time.Second, DeadLetterFile: dl})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	return w, ch, dl
}

func chunkRows(n, size int) []map[string]any {
	rows := make([]map[string]any, n)
	for i := range rows {
		rows[i] = map[string]any{"id": i, "pad": strings.Repeat("x", size)}
	}
	return rows
}

func lineCount(b []byte) int {
	n := 0
	sc := bufio.NewScanner(bytes.NewReader(b))
	sc.Buffer(nil, 1<<26)
	for sc.Scan() {
		n++
	}
	return n
}

// With a maximum insert size, a batch goes out as several inserts of about
// that size, every row exactly once, in order; a row larger than the size is
// an insert of its own. Without one, a batch is one insert.
func TestInsertSplitsBatchesBySize(t *testing.T) {
	w, ch, _ := newChunkWriter(t, "")
	w.SetMaxInsertBytes(10 << 10)
	rows := chunkRows(100, 1000) // about 1 KiB each
	rows[50]["pad"] = strings.Repeat("y", 64<<10)
	if err := w.Insert(context.Background(), rows); err != nil {
		t.Fatal(err)
	}
	total := 0
	for i, b := range ch.bodies {
		total += lineCount(b)
		if len(b) > 10<<10+66<<10 {
			t.Errorf("insert %d is %d bytes, want about 10 KiB plus at most one row", i, len(b))
		}
	}
	if total != len(rows) || len(ch.bodies) < 9 {
		t.Errorf("%d rows in %d inserts, want %d rows in about 10", total, len(ch.bodies), len(rows))
	}
	if s := w.Snapshot(); s.RowsInserted != uint64(len(rows)) || s.BatchesInserted != uint64(len(ch.bodies)) {
		t.Errorf("stats %+v, want %d rows in %d inserts", s, len(rows), len(ch.bodies))
	}

	one, ch1, _ := newChunkWriter(t, "")
	if err := one.Insert(context.Background(), chunkRows(100, 1000)); err != nil {
		t.Fatal(err)
	}
	if len(ch1.bodies) != 1 {
		t.Errorf("no maximum: %d inserts, want 1", len(ch1.bodies))
	}
}

// bodyIDs is the id of every row of an insert body, in order.
func bodyIDs(t *testing.T, body []byte) []int {
	t.Helper()
	var ids []int
	for _, line := range bytes.Split(bytes.TrimSpace(body), []byte("\n")) {
		var row struct {
			ID    int     `json:"id"`
			Stamp *uint64 `json:"ingested_at_ns"`
		}
		if err := json.Unmarshal(line, &row); err != nil {
			t.Fatalf("insert line is not JSON: %v", err)
		}
		if row.Stamp == nil || *row.Stamp == 0 {
			t.Fatalf("row %d was sent without ingested_at_ns", row.ID)
		}
		ids = append(ids, row.ID)
	}
	return ids
}

// No insert is larger than BatchMaxBytes, whatever target the caller set: a
// replicated TrajectDB refuses a write command past its size limit. A row that
// is larger on its own is sent alone. Every row is sent once, in order, on the
// span path and on the curated one.
func TestInsertNeverExceedsBatchMaxBytes(t *testing.T) {
	const limit = 10 << 10
	for _, curated := range []bool{false, true} {
		for _, target := range []int{0, 7 << 10, 1 << 20} {
			t.Run(fmt.Sprintf("curated=%v/target=%d", curated, target), func(t *testing.T) {
				w, db, _ := newChunkWriter(t, "")
				w.cfg.BatchMaxBytes = limit
				w.SetMaxInsertBytes(target)
				// Rows of 1 to 6 KiB, so that inserts rarely end on the limit,
				// and one of 30 KiB.
				rows := make([]map[string]any, 60)
				for i := range rows {
					rows[i] = map[string]any{"id": i, "pad": strings.Repeat("x", 1000+i*811%5000)}
				}
				rows[33]["pad"] = strings.Repeat("y", 30<<10)
				var err error
				if curated {
					err = w.InsertBestEffort(context.Background(), "traces", rows)
				} else {
					err = w.Insert(context.Background(), rows)
				}
				if err != nil {
					t.Fatal(err)
				}
				next := 0
				for i, b := range db.bodies {
					if len(b) > limit && lineCount(b) != 1 {
						t.Errorf("insert %d holds %d rows in %d bytes, over the limit of %d", i, lineCount(b), len(b), limit)
					}
					for _, line := range bytes.Split(bytes.TrimSpace(b), []byte("\n")) {
						if !bytes.Contains(line, []byte(fmt.Sprintf(`"id":%d,`, next))) {
							t.Fatalf("insert %d: row %d is not next", i, next)
						}
						next++
					}
				}
				if next != len(rows) {
					t.Errorf("%d rows sent, want %d", next, len(rows))
				}
				if len(db.bodies) > 45 {
					t.Errorf("%d inserts for about 200 KiB in inserts of up to %d bytes", len(db.bodies), limit)
				}
			})
		}
	}
}

// TrajectDB refuses a whole insert for one bad row. The writer sends such an
// insert again in halves, so the other rows are stored and confirmed, and only
// the rows at fault are dead-lettered.
func TestRefusedInsertIsSplitToTheRowAtFault(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			var mu sync.Mutex
			stored := map[int]int{}
			bad := map[int]bool{0: true, 42: true, 99: true}
			w, _ := newStubWriter(t, func(rw http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				ids := bodyIDs(t, body)
				mu.Lock()
				defer mu.Unlock()
				if slices.ContainsFunc(ids, func(id int) bool { return bad[id] }) {
					http.Error(rw, "Code: 62. DB::Exception: Invalid argument: invalid start_time", http.StatusBadRequest)
					return
				}
				for _, id := range ids {
					stored[id]++
				}
			}, "")
			w.SetMaxInsertBytes(20 << 10)
			if concurrent {
				w.SetMaxConcurrentInserts(3)
			}
			rows := chunkRows(100, 1000)
			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			if err == nil || !strings.Contains(err.Error(), "dead-lettered") {
				t.Fatalf("Insert: %v, want the refused rows reported", err)
			}
			for i := range rows {
				if want := !bad[i]; confirmed[i] != want || (stored[i] == 1) != want {
					t.Errorf("row %d: confirmed %v, stored %d times; want stored once: %v", i, confirmed[i], stored[i], want)
				}
			}
			var dead []int
			for _, l := range deadLetterLines(t, w.cfg.DeadLetterFile) {
				dead = append(dead, int(l["id"].(float64)))
			}
			slices.Sort(dead)
			if !slices.Equal(dead, []int{0, 42, 99}) {
				t.Errorf("dead-lettered %v, want the three rows at fault", dead)
			}
			if s := w.Snapshot(); s.RowsInserted != 97 || s.RowsDeadLettered != 3 || s.BatchesRetried != 0 {
				t.Errorf("stats %+v, want 97 rows inserted, 3 dead-lettered, no retry", s)
			}
		})
	}
}

// Splitting is bounded: a batch TrajectDB refuses row by row costs a limited
// number of requests, and every row still reaches the dead-letter file. A
// refusal that is not about the rows is not split at all.
func TestRefusedInsertSplitsAreBounded(t *testing.T) {
	for _, tc := range []struct {
		name     string
		status   int
		class    string
		requests int
	}{
		{"every row refused", http.StatusBadRequest, "deterministic_client", 2*maxRefusalSplits + 1},
		{"no rights", http.StatusForbidden, "", 1},
		{"table missing", http.StatusBadRequest, "not_found", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			requests := 0
			w, _ := newStubWriter(t, func(rw http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				requests++
				rw.Header().Set(errorClassHeader, tc.class)
				http.Error(rw, "refused", tc.status)
			}, "")
			rows := chunkRows(1000, 10)
			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			if err == nil || slices.Contains(confirmed, true) {
				t.Fatal("rows confirmed although every insert was refused")
			}
			if requests != tc.requests {
				t.Errorf("%d requests, want %d", requests, tc.requests)
			}
			if n := len(deadLetterLines(t, w.cfg.DeadLetterFile)); n != len(rows) {
				t.Errorf("%d rows dead-lettered, want all %d", n, len(rows))
			}
			// /healthz must not see one insert as a hundred failures.
			if n := w.HealthSnapshot().BatchesFailed; n != 1 {
				t.Errorf("readiness counts %d failed inserts, want 1", n)
			}
		})
	}
}

// When TrajectDB keeps failing an insert of a batch through every retry,
// the rest of the batch is dead-lettered without being sent, so the drain
// (and the memory its rows hold) does not wait through every retry of every
// insert. A body TrajectDB refuses as bad does not stop the others.
func TestInsertDeadLettersTheRestWhenTrajectDBIsDown(t *testing.T) {
	var requests sync.Map
	count := func(k string) int { v, _ := requests.LoadOrStore(k, new(int)); return *v.(*int) }
	var mu sync.Mutex
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		mu.Lock()
		v, _ := requests.LoadOrStore("all", new(int))
		*v.(*int)++
		mu.Unlock()
		http.Error(w, "unavailable", http.StatusServiceUnavailable)
	}))
	t.Cleanup(srv.Close)
	dl := t.TempDir() + "/dl.jsonl"
	w, err := New(Config{URL: srv.URL, MaxRetries: 2, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
		RequestTimeout: 5 * time.Second, DeadLetterFile: dl})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = w.Close() })
	w.SetMaxInsertBytes(4 << 10)
	rows := chunkRows(40, 1<<10) // about ten inserts
	if err := w.Insert(context.Background(), rows); err == nil {
		t.Fatal("Insert succeeded against a TrajectDB that refuses everything")
	}
	mu.Lock()
	got := count("all")
	mu.Unlock()
	if got != 3 {
		t.Errorf("%d requests, want 3 (the first insert and its 2 retries)", got)
	}
	b, _ := os.ReadFile(dl)
	if n := lineCount(b); n != len(rows) {
		t.Errorf("%d rows dead-lettered, want all %d", n, len(rows))
	}
	if st := w.Snapshot(); st.RowsDeadLettered != uint64(len(rows)) {
		t.Errorf("RowsDeadLettered %d, want %d", st.RowsDeadLettered, len(rows))
	}

	// A body refused as bad (4xx) is not an outage: the other inserts go on.
	w2, ch, _ := newChunkWriter(t, `"id":0,`)
	w2.SetMaxInsertBytes(4 << 10)
	_ = w2.Insert(context.Background(), rows)
	ch.mu.Lock()
	sent := len(ch.bodies)
	ch.mu.Unlock()
	if sent < 5 {
		t.Errorf("%d inserts sent after one was refused as bad, want every insert of the batch", sent)
	}
}
