package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// A failed dead-letter write is counted once in DeadLetterWriteFailures and
// its rows in RowsLost, on each path that dead-letters: rows left out as
// unencodable, an insert given up on, and the unsent rest of a batch. A
// directory as the dead-letter file makes every write fail.
func TestDeadLetterWriteFailureIsCounted(t *testing.T) {
	ok := func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
	}
	refused := func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "Code: 27. DB::Exception: bad row", http.StatusBadRequest)
	}
	unavailable := func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "unavailable", http.StatusServiceUnavailable)
	}

	// Unencodable rows: the one insert's two left-out rows are one failed
	// write; the other rows are inserted.
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("unencodable/concurrent=%v", concurrent), func(t *testing.T) {
			w, _ := newStubWriter(t, ok, t.TempDir())
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			rows := spanRows(4)
			makeUnencodable(rows, 1)
			makeUnencodable(rows, 2)
			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			if fmt.Sprint(confirmed) != "[true false false true]" {
				t.Fatalf("confirmed %v", confirmed)
			}
			if err == nil || !strings.Contains(err.Error(), "their dead-letter write failed") {
				t.Fatalf("err %v, want the failed dead-letter write reported", err)
			}
			if s := w.Snapshot(); s.DeadLetterWriteFailures != 1 || s.RowsLost != 2 || s.RowsDeadLettered != 0 || s.RowsInserted != 2 {
				t.Errorf("stats %+v, want 1 failed dead-letter write, 2 rows lost, none dead-lettered, 2 inserted", s)
			}
		})
	}

	// An insert refused outright (non-retryable 4xx): its rows are one
	// failed write.
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("insert/concurrent=%v", concurrent), func(t *testing.T) {
			w, _ := newStubWriter(t, refused, t.TempDir())
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			err := w.Insert(context.Background(), spanRows(4))
			if err == nil || !strings.Contains(err.Error(), "terminal failure and dead-letter write failed") {
				t.Fatalf("err %v, want the failed dead-letter write reported", err)
			}
			if s := w.Snapshot(); s.DeadLetterWriteFailures != 1 || s.RowsLost != 4 || s.RowsDeadLettered != 0 {
				t.Errorf("stats %+v, want 1 failed dead-letter write, 4 rows lost, none dead-lettered", s)
			}
		})
	}

	// ClickHouse unavailable, one row per insert, sequential: the first
	// insert's row is one failed write, the five unsent rows another.
	t.Run("unsent/sequential", func(t *testing.T) {
		w, _ := newStubWriter(t, unavailable, t.TempDir())
		w.SetMaxInsertBytes(1)
		err := w.Insert(context.Background(), spanRows(6))
		if err == nil || !strings.Contains(err.Error(), "dead-letter write failed for 5 unsent rows") {
			t.Fatalf("err %v, want the unsent rows' failed dead-letter write reported", err)
		}
		if s := w.Snapshot(); s.DeadLetterWriteFailures != 2 || s.RowsLost != 6 || s.RowsDeadLettered != 0 || s.RowsInserted != 0 {
			t.Errorf("stats %+v, want 2 failed dead-letter writes, 6 rows lost, none dead-lettered", s)
		}
	})

	// Concurrent, two slots: how many inserts are sent before the batch stops
	// depends on timing, so the number of failed writes does too. The first
	// insert is always sent and fails its own write; then either the batch
	// stops and the unsent rest is one more write, or all six inserts are
	// sent and each fails its own: 2 to 6 writes. Every row is in exactly one
	// of them, so RowsLost is exact.
	t.Run("unsent/concurrent", func(t *testing.T) {
		w, _ := newStubWriter(t, unavailable, t.TempDir())
		w.SetMaxInsertBytes(1)
		w.SetMaxConcurrentInserts(2)
		if err := w.Insert(context.Background(), spanRows(6)); err == nil {
			t.Fatal("Insert succeeded against a ClickHouse that refuses everything")
		}
		if s := w.Snapshot(); s.DeadLetterWriteFailures < 2 || s.DeadLetterWriteFailures > 6 || s.RowsLost != 6 || s.RowsDeadLettered != 0 {
			t.Errorf("stats %+v, want 2 to 6 failed dead-letter writes, 6 rows lost, none dead-lettered", s)
		}
	})
}

// When the dead-letter writes succeed, on every path, nothing is counted as
// a failed write or a lost row.
func TestDeadLetterWriteSuccessCountsNoLoss(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			// Unencodable rows left out of an accepted insert.
			w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
			}, "")
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			rows := spanRows(4)
			makeUnencodable(rows, 1)
			_, _ = w.InsertConfirmed(context.Background(), rows)
			if s := w.Snapshot(); s.RowsDeadLettered != 1 || s.DeadLetterWriteFailures != 0 || s.RowsLost != 0 {
				t.Errorf("unencodable: stats %+v, want 1 dead-lettered, no failed write, no row lost", s)
			}

			// Every insert given up on, and the unsent rest dead-lettered.
			w, _ = newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				http.Error(w, "unavailable", http.StatusServiceUnavailable)
			}, "")
			w.SetMaxInsertBytes(1)
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			rows = spanRows(6)
			makeUnencodable(rows, 5)
			if err := w.Insert(context.Background(), rows); err == nil {
				t.Fatal("Insert succeeded against a ClickHouse that refuses everything")
			}
			if s := w.Snapshot(); s.RowsDeadLettered != 6 || s.DeadLetterWriteFailures != 0 || s.RowsLost != 0 {
				t.Errorf("unavailable: stats %+v, want 6 dead-lettered, no failed write, no row lost", s)
			}
		})
	}
}

// A batch's error keeps its first insert's failure and adds the first later
// one whose rows were lost, and no other.
func TestKeepInsertError(t *testing.T) {
	refused := errors.New("refused")
	later := errors.New("later refused")
	lost := deadLetterWriteError{errors.New("lost")}
	lostToo := deadLetterWriteError{errors.New("lost too")}
	for _, tc := range []struct {
		name      string
		kept, err error
		want      string
	}{
		{"no failure", nil, nil, ""},
		{"first failure", nil, refused, "refused"},
		{"later failure dropped", refused, later, "refused"},
		{"later loss added", refused, lost, "refused\nlost"},
		{"second loss dropped", errors.Join(refused, lost), lostToo, "refused\nlost"},
		{"first is a loss", lost, lostToo, "lost"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := ""
			if err := keepInsertError(tc.kept, tc.err); err != nil {
				got = err.Error()
			}
			if got != tc.want {
				t.Errorf("keepInsertError = %q, want %q", got, tc.want)
			}
		})
	}
}

// When an insert of a batch fails and is dead-lettered, and a later insert
// fails and its dead-letter write fails too, the batch's error reports the
// loss. The second request waits for the first insert's dead-letter write,
// then closes the file, so only the second insert's write fails.
func TestLaterDeadLetterFailureIsReported(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		t.Run(fmt.Sprintf("concurrent=%v", concurrent), func(t *testing.T) {
			var w *Writer
			var requests atomic.Int32
			w, _ = newStubWriter(t, func(rw http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if requests.Add(1) == 2 {
					deadline := time.Now().Add(5 * time.Second)
					for w.Snapshot().RowsDeadLettered == 0 && time.Now().Before(deadline) {
						time.Sleep(time.Millisecond)
					}
					w.dlMu.Lock()
					if w.dlFile != nil {
						_ = w.dlFile.Close()
					}
					w.dlMu.Unlock()
				}
				http.Error(rw, "Code: 27. DB::Exception: bad row", http.StatusBadRequest)
			}, "")
			w.SetMaxInsertBytes(1)
			if concurrent {
				w.SetMaxConcurrentInserts(2)
			}
			err := w.Insert(context.Background(), spanRows(2))
			if !errors.Is(err, ErrDeadLetterWrite) {
				t.Fatalf("err %v, want the later insert's lost rows reported", err)
			}
			// Sequential, the first insert's failure is the first error.
			if !concurrent && !strings.HasPrefix(err.Error(), "chwriter: batch dead-lettered after") {
				t.Errorf("err %v, want the first insert's failure first", err)
			}
			if s := w.Snapshot(); s.RowsDeadLettered != 1 || s.RowsLost != 1 {
				t.Errorf("stats %+v, want 1 row dead-lettered and 1 lost", s)
			}
		})
	}
}

// The position lookups of keptRows, markHeld and confirm give the same sets
// as a lookup in the list of skipped positions (what they did before), on a
// large batch with many rows left out, for the whole batch and for chunks of
// it.
func TestSkipLookupMatchesPositionList(t *testing.T) {
	const n = 5000
	rows := make([]map[string]any, n)
	for i := range rows {
		rows[i] = map[string]any{"id": i}
	}
	var list []int
	var skip []bool
	for i := 0; i < n; i++ {
		if i%3 == 0 || i%7 == 0 {
			list = append(list, i)
			skip = markSkipped(skip, i, n)
		}
	}
	if len(skip) != n {
		t.Fatalf("skip has %d positions, want %d", len(skip), n)
	}
	w := &Writer{}
	for _, r := range [][2]int{{0, n}, {0, 1}, {1, 2}, {3, 4}, {10, 500}, {999, 4321}, {n - 7, n}} {
		start, end := r[0], r[1]
		var wantKept []map[string]any
		wantMarked := make([]bool, n)
		nskip := 0
		for i := start; i < end; i++ {
			if slices.Contains(list, i) {
				nskip++
				continue
			}
			wantKept = append(wantKept, rows[i])
			wantMarked[i] = true
		}
		kept := keptRows(rows, start, end, skip, nskip)
		if len(kept) != len(wantKept) || (len(kept) > 0 && !reflect.DeepEqual(kept, wantKept)) {
			t.Errorf("[%d,%d): kept %d rows, want %d", start, end, len(kept), len(wantKept))
		}
		held := make([]bool, n)
		markHeld(held, start, end, skip)
		if !slices.Equal(held, wantMarked) {
			t.Errorf("[%d,%d): held differs from the position list's", start, end)
		}
		confirmed := make([]bool, n)
		w.confirm(confirmed, start, end, skip)
		if !slices.Equal(confirmed, wantMarked) {
			t.Errorf("[%d,%d): confirmed differs from the position list's", start, end)
		}
	}
	// Without any row left out, skip stays nil and nothing is skipped.
	held := make([]bool, 4)
	markHeld(held, 0, 4, nil)
	if fmt.Sprint(held) != "[true true true true]" || len(keptRows(rows, 0, 4, nil, 0)) != 4 {
		t.Errorf("nil skip: held %v", held)
	}
}

// manyUnencodableRows is a batch of n rows of which about 40% cannot be
// encoded: the ids of the others (wantSent) and of the bad ones (wantDL), in
// order, and the positions of the others (wantMarked).
func manyUnencodableRows(n int) (rows []map[string]any, wantSent, wantDL []any, wantMarked []bool) {
	rows = make([]map[string]any, n)
	wantMarked = make([]bool, n)
	for i := range rows {
		id := fmt.Sprintf("r%d", i)
		if i%3 == 1 || i%11 == 0 {
			rows[i] = badRow(id)
			wantDL = append(wantDL, id)
			continue
		}
		rows[i] = paddedRow(id)
		wantSent = append(wantSent, id)
		wantMarked[i] = true
	}
	return rows, wantSent, wantDL, wantMarked
}

// insertIDs returns the id of every line of an insert body, in order.
func insertIDs(t *testing.T, body []byte) []any {
	t.Helper()
	var ids []any
	for _, line := range bytes.Split(bytes.TrimSuffix(body, []byte("\n")), []byte("\n")) {
		var m map[string]any
		if err := json.Unmarshal(line, &m); err != nil {
			t.Fatalf("insert line %q: %v", line, err)
		}
		ids = append(ids, m["id"])
	}
	return ids
}

// countIDs counts each id.
func countIDs(ids []any) map[any]int {
	counts := make(map[any]int, len(ids))
	for _, id := range ids {
		counts[id]++
	}
	return counts
}

// One large insert with many rows left out as unencodable: exactly the other
// rows are sent, in order, and confirmed (accepted) or held (refused by the
// table's columns); exactly the left-out rows are dead-lettered.
func TestLargeInsertManyUnencodableRows(t *testing.T) {
	const n = 3000
	rows, wantSent, wantDL, wantMarked := manyUnencodableRows(n)
	for _, refuse := range []bool{false, true} {
		for _, concurrent := range []bool{false, true} {
			t.Run(fmt.Sprintf("refuse=%v/concurrent=%v", refuse, concurrent), func(t *testing.T) {
				var mu sync.Mutex
				var bodies [][]byte
				w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					bodies = append(bodies, b)
					mu.Unlock()
					if refuse {
						w.Header().Set("X-ClickHouse-Exception-Code", "117")
						http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: payload_envelope: (at row 1)", http.StatusBadRequest)
					}
				}, "")
				if concurrent {
					w.SetMaxConcurrentInserts(2)
				}
				confirmed, held, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{HoldSchemaRefusals: true})
				if err == nil {
					t.Fatal("want the left-out rows reported")
				}
				wantConfirmed, wantHeld := wantMarked, make([]bool, n)
				if refuse {
					wantConfirmed, wantHeld = make([]bool, n), wantMarked
				}
				if !slices.Equal(confirmed, wantConfirmed) {
					t.Errorf("confirmed differs: want exactly the encodable rows confirmed=%v", !refuse)
				}
				if !slices.Equal(held, wantHeld) {
					t.Errorf("held differs: want exactly the encodable rows held=%v", refuse)
				}
				mu.Lock()
				sentBodies := slices.Clone(bodies)
				mu.Unlock()
				if len(sentBodies) != 1 {
					t.Fatalf("%d inserts sent, want 1", len(sentBodies))
				}
				if sent := insertIDs(t, sentBodies[0]); !reflect.DeepEqual(sent, wantSent) {
					t.Errorf("sent %d rows, want the %d encodable rows in order", len(sent), len(wantSent))
				}
				var dl []any
				for _, l := range deadLetterLines(t, w.cfg.DeadLetterFile) {
					dl = append(dl, l["id"])
				}
				if !reflect.DeepEqual(dl, wantDL) {
					t.Errorf("dead-lettered %d rows, want the %d unencodable rows in order", len(dl), len(wantDL))
				}
				if s := w.Snapshot(); s.RowsUnencodable != uint64(len(wantDL)) || s.RowsDeadLettered != uint64(len(wantDL)) || s.RowsLost != 0 {
					t.Errorf("stats %+v", s)
				}
			})
		}
	}
}

// The same batch split into inserts of about 4 KiB, so each insert looks up
// the batch-wide skip positions from a start past 0 and nskip restarts per
// insert.
//   - Accepted: exactly the encodable rows are sent and confirmed, and exactly
//     the unencodable rows dead-lettered, in order.
//   - Refused by the table's columns: the batch stops at the refusal
//     (sequential: at the first insert; concurrent: after however many were
//     in flight). Nothing is confirmed, and every row is either held or
//     dead-lettered, never both: the dead-lettered rows are the unencodable
//     rows of the inserts encoded before the stop, a prefix of them in order.
//   - ClickHouse unavailable: the unsent rest is dead-lettered at once
//     (concurrent: the stopping insert's kept rows plus the rows after it,
//     when some of its rows were left out). Every row is dead-lettered exactly
//     once, and nothing is lost, confirmed or held.
func TestSplitInsertManyUnencodableRows(t *testing.T) {
	const n = 3000
	rows, wantSent, wantDL, wantMarked := manyUnencodableRows(n)
	pos := make(map[any]int, n)
	for i, r := range rows {
		pos[r["id"]] = i
	}
	for _, mode := range []string{"accept", "refuse", "unavailable"} {
		for _, concurrent := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/concurrent=%v", mode, concurrent), func(t *testing.T) {
				var mu sync.Mutex
				var bodies [][]byte
				w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					bodies = append(bodies, b)
					mu.Unlock()
					switch mode {
					case "refuse":
						w.Header().Set("X-ClickHouse-Exception-Code", "117")
						http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: payload_envelope: (at row 1)", http.StatusBadRequest)
					case "unavailable":
						http.Error(w, "unavailable", http.StatusServiceUnavailable)
					}
				}, "")
				w.SetMaxInsertBytes(4096)
				if concurrent {
					w.SetMaxConcurrentInserts(2)
				}
				confirmed, held, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{HoldSchemaRefusals: true})
				if err == nil {
					t.Fatal("want the left-out rows reported")
				}
				mu.Lock()
				sentBodies := slices.Clone(bodies)
				mu.Unlock()
				var sent []any
				for _, b := range sentBodies {
					sent = append(sent, insertIDs(t, b)...)
				}
				var dl []any
				for _, l := range deadLetterLines(t, w.cfg.DeadLetterFile) {
					dl = append(dl, l["id"])
				}
				s := w.Snapshot()
				if s.RowsLost != 0 || s.DeadLetterWriteFailures != 0 {
					t.Errorf("stats %+v, want no failed dead-letter write and no row lost", s)
				}
				none := make([]bool, n)
				switch mode {
				case "accept":
					if len(sentBodies) < 2 {
						t.Fatalf("%d inserts sent, want the batch split into many", len(sentBodies))
					}
					if concurrent {
						if !reflect.DeepEqual(countIDs(sent), countIDs(wantSent)) {
							t.Errorf("sent %d rows, want each of the %d encodable rows once", len(sent), len(wantSent))
						}
					} else if !reflect.DeepEqual(sent, wantSent) {
						t.Errorf("sent %d rows, want the %d encodable rows in order", len(sent), len(wantSent))
					}
					if !slices.Equal(confirmed, wantMarked) || !slices.Equal(held, none) {
						t.Errorf("want exactly the encodable rows confirmed and none held")
					}
					if !reflect.DeepEqual(dl, wantDL) {
						t.Errorf("dead-lettered %d rows, want the %d unencodable rows in order", len(dl), len(wantDL))
					}
					if s.RowsUnencodable != uint64(len(wantDL)) || s.RowsDeadLettered != uint64(len(wantDL)) {
						t.Errorf("stats %+v, want %d unencodable and dead-lettered", s, len(wantDL))
					}
				case "refuse":
					if !concurrent && len(sentBodies) != 1 {
						t.Fatalf("%d inserts sent, want the batch stopped at the first", len(sentBodies))
					}
					if !slices.Equal(confirmed, none) {
						t.Errorf("rows confirmed although every insert was refused")
					}
					if len(dl) == 0 || len(dl) > len(wantDL) || !reflect.DeepEqual(dl, wantDL[:len(dl)]) {
						t.Fatalf("dead-lettered %d rows, want a non-empty prefix of the %d unencodable rows, in order", len(dl), len(wantDL))
					}
					inDL := make([]bool, n)
					for _, id := range dl {
						inDL[pos[id]] = true
					}
					for i := range rows {
						if held[i] == inDL[i] {
							t.Fatalf("row %d: held=%v dead-lettered=%v, want exactly one", i, held[i], inDL[i])
						}
					}
					for _, id := range sent {
						if p, ok := pos[id]; !ok || !wantMarked[p] || !held[p] {
							t.Fatalf("sent row %v: want an encodable row, held", id)
						}
					}
					if s.RowsUnencodable != uint64(len(dl)) || s.RowsDeadLettered != uint64(len(dl)) {
						t.Errorf("stats %+v, want %d unencodable and dead-lettered", s, len(dl))
					}
				case "unavailable":
					if !slices.Equal(confirmed, none) || !slices.Equal(held, none) {
						t.Errorf("rows confirmed or held although ClickHouse took nothing")
					}
					counts := countIDs(dl)
					if len(dl) != n || len(counts) != n {
						t.Fatalf("dead-lettered %d lines of %d distinct rows, want each of the %d rows once", len(dl), len(counts), n)
					}
					for id := range counts {
						if _, ok := pos[id]; !ok {
							t.Fatalf("dead-lettered row %v is not in the batch", id)
						}
					}
					if s.RowsUnencodable != uint64(len(wantDL)) || s.RowsDeadLettered != n {
						t.Errorf("stats %+v, want %d unencodable, %d dead-lettered", s, len(wantDL), n)
					}
				}
			})
		}
	}
}
