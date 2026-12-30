package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// ClickHouse answers both with HTTP 500 and code 252 (TOO_MANY_PARTS).
const (
	partitionLimitMessage = "Code: 252. DB::Exception: Too many partitions for single INSERT block (more than 100). The limit is controlled by 'max_partitions_per_insert_block' setting. (TOO_MANY_PARTS)"
	partCountMessage      = "Code: 252. DB::Exception: Too many parts (3000 with average size of 1.00 KiB) in table 'default.spans'. Merges are processing significantly slower than inserts. (TOO_MANY_PARTS)"
)

// dayText is noon of the d-th day after 2024-01-01, as the converter writes
// a start_time.
func dayText(d int) string {
	return time.Date(2024, 1, 1, 12, 0, 0, 0, time.UTC).AddDate(0, 0, d).Format("2006-01-02 15:04:05.000000")
}

// dayRow is a span row of project, with its position in the batch as its id
// and a start_time on day d.
func dayRow(at, d int, project string) map[string]any {
	return map[string]any{"project_id": project, "trace_id": fmt.Sprintf("t-%d", at), "id": at, "start_time": dayText(d)}
}

// partitionCH is a stub ClickHouse that refuses an insert whose rows touch
// more than 100 partitions, as a server with default settings does. The
// partition is the first width bytes of column. It records the row ids of
// every insert it takes.
type partitionCH struct {
	column string
	width  int

	mu      sync.Mutex
	taken   [][]int
	refused int
}

func (c *partitionCH) serve(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	partitions := map[string]bool{}
	var ids []int
	for _, line := range bytes.Split(bytes.TrimSpace(body), []byte("\n")) {
		var row map[string]any
		if err := json.Unmarshal(line, &row); err != nil {
			http.Error(w, "Code: 117. DB::Exception: not JSONEachRow", http.StatusBadRequest)
			return
		}
		at, _ := row[c.column].(string)
		partitions[at[:min(len(at), c.width)]] = true
		id, _ := row["id"].(float64)
		ids = append(ids, int(id))
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(partitions) > 100 {
		c.refused++
		http.Error(w, partitionLimitMessage, http.StatusInternalServerError)
		return
	}
	c.taken = append(c.taken, ids)
}

// checkTaken checks that every one of n rows was taken exactly once and that
// the rows of each insert kept their order in the batch.
func (c *partitionCH) checkTaken(t *testing.T, n int) {
	t.Helper()
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.refused != 0 {
		t.Errorf("%d inserts touched more than 100 partitions", c.refused)
	}
	times := make([]int, n)
	for k, ids := range c.taken {
		if !slices.IsSorted(ids) {
			t.Errorf("insert %d changed the order of its rows: %v", k, ids)
		}
		for _, id := range ids {
			times[id]++
		}
	}
	for id, got := range times {
		if got != 1 {
			t.Errorf("row %d taken %d times, want once", id, got)
		}
	}
}

// A batch over more than 100 start_time days goes out as several inserts of at
// most 100 days each, every row stored and confirmed, whether its days come
// one after another or interleaved across projects, with one insert at a time
// or several. Interleaved days are grouped, so the inserts stay few.
func TestInsertSplitsBatchesByStartTimeDay(t *testing.T) {
	const projectA, projectB = "project-a", "project-b"
	consecutive := make([]map[string]any, 500) // two rows a day, 250 days
	for i := range consecutive {
		consecutive[i] = dayRow(i, i/2, projectA)
	}
	oneOver := make([]map[string]any, 101)
	for i := range oneOver {
		oneOver[i] = dayRow(i, i, projectA)
	}
	interleaved := make([]map[string]any, 600) // 150 old days of A between rows of B's current day
	for i := range interleaved {
		if i%2 == 0 {
			interleaved[i] = dayRow(i, (i/2)%150, projectA)
		} else {
			interleaved[i] = dayRow(i, 1000, projectB)
		}
	}
	for _, tc := range []struct {
		name     string
		rows     []map[string]any
		maxBytes int
		inserts  int // 0: more than one, set by maxBytes
	}{
		{"101 days", oneOver, 0, 2},
		{"consecutive days", consecutive, 0, 3},
		{"interleaved projects", interleaved, 0, 2},
		{"interleaved projects with a byte limit", interleaved, 4 << 10, 0},
	} {
		for _, concurrent := range []int{1, 3} {
			t.Run(fmt.Sprintf("%s/concurrent=%d", tc.name, concurrent), func(t *testing.T) {
				ch := &partitionCH{column: "start_time", width: len("2006-01-02")}
				w, _ := newStubWriter(t, ch.serve, "")
				w.SetMaxInsertBytes(tc.maxBytes)
				w.SetMaxConcurrentInserts(concurrent)
				confirmed, err := w.InsertConfirmed(context.Background(), tc.rows)
				if err != nil {
					t.Fatal(err)
				}
				if slices.Contains(confirmed, false) {
					t.Errorf("confirmed %v, want every row", confirmed)
				}
				ch.checkTaken(t, len(tc.rows))
				inserts := len(ch.taken)
				if tc.inserts > 0 && inserts != tc.inserts {
					t.Errorf("%d inserts, want %d", inserts, tc.inserts)
				}
				if tc.inserts == 0 && inserts <= 2 {
					t.Errorf("%d inserts, want the byte limit to split the blocks further", inserts)
				}
				if lines := deadLetterLines(t, w.cfg.DeadLetterFile); len(lines) != 0 {
					t.Errorf("%d rows dead-lettered, want none", len(lines))
				}
				if got, want := w.Snapshot(), (Stats{BatchesInserted: uint64(inserts), RowsInserted: uint64(len(tc.rows))}); got != want {
					t.Errorf("stats %+v, want %+v", got, want)
				}
				for i, r := range tc.rows {
					if r["id"] != i {
						t.Fatalf("the caller's rows were reordered: row %d has id %v", i, r["id"])
					}
				}
			})
		}
	}
}

// A batch of at most 100 days is one insert with its rows as given, however
// the days are ordered, and so is a batch without start_time.
func TestInsertKeepsBatchesWithinTheDayLimitWhole(t *testing.T) {
	for _, tc := range []struct {
		name string
		row  func(i int) map[string]any
	}{
		{"one day", func(i int) map[string]any { return dayRow(i, 0, "p") }},
		{"100 days", func(i int) map[string]any { return dayRow(i, i%100, "p") }},
		{"no start_time", func(i int) map[string]any { return map[string]any{"id": i} }},
	} {
		for _, concurrent := range []int{1, 3} {
			t.Run(fmt.Sprintf("%s/concurrent=%d", tc.name, concurrent), func(t *testing.T) {
				w, ch, _ := newChunkWriter(t, "")
				w.SetMaxConcurrentInserts(concurrent)
				rows := make([]map[string]any, 300)
				for i := range rows {
					rows[i] = tc.row(i)
				}
				if err := w.Insert(context.Background(), rows); err != nil {
					t.Fatal(err)
				}
				want, _ := encodeBatch(rows)
				if len(ch.bodies) != 1 || !bytes.Equal(ch.bodies[0], want) {
					t.Errorf("%d inserts, want one with the batch's rows in order", len(ch.bodies))
				}
			})
		}
	}
}

// Rows sent grouped by day are still reported by their position in the batch:
// confirmed, held, and the position in the error of a row left out as
// unencodable. Of 150 rows on 120 days, rows 100-119 hold the last 20 days
// and are the second insert, which is refused; rows 120-149 are on the first
// 30 days again and go out before them.
func TestInsertReportsPositionsOfRowsGroupedByDay(t *testing.T) {
	const bad = 125
	for _, concurrent := range []int{1, 3} {
		for _, hold := range []bool{false, true} {
			t.Run(fmt.Sprintf("concurrent=%d/hold=%v", concurrent, hold), func(t *testing.T) {
				w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
					body, _ := io.ReadAll(r.Body)
					if bytes.Contains(body, []byte(`"pointer"`)) {
						http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: pointer", http.StatusBadRequest)
					}
				}, "")
				w.SetMaxConcurrentInserts(concurrent)
				rows := make([]map[string]any, 150)
				for i := range rows {
					rows[i] = dayRow(i, i%120, "p")
				}
				rows[bad]["cost"] = math.NaN()
				rows[110]["pointer"] = true

				confirmed, held, err := w.InsertConfirmedWith(context.Background(), rows, InsertOptions{HoldSchemaRefusals: hold})
				if !IsSchemaMismatch(err) || !strings.Contains(err.Error(), fmt.Sprintf("row %d (columns cost)", bad)) {
					t.Errorf("err %v, want the refusal and row %d named", err, bad)
				}
				dead := map[int]int{}
				for _, l := range deadLetterLines(t, w.cfg.DeadLetterFile) {
					id, _ := l["id"].(float64)
					dead[int(id)]++
				}
				for i := range rows {
					refused := i >= 100 && i < 120
					if want := !refused && i != bad; confirmed[i] != want {
						t.Errorf("confirmed[%d] = %v, want %v", i, confirmed[i], want)
					}
					if hold && held[i] != refused {
						t.Errorf("held[%d] = %v, want %v", i, held[i], refused)
					}
					wantDead := 0
					if i == bad || (refused && !hold) {
						wantDead = 1
					}
					if dead[i] != wantDead {
						t.Errorf("row %d dead-lettered %d times, want %d", i, dead[i], wantDead)
					}
				}
				want := Stats{BatchesInserted: 1, RowsInserted: 129, RowsUnencodable: 1, RowsDeadLettered: 1}
				if !hold {
					want.BatchesFailed, want.RowsDeadLettered = 1, 21
				}
				if got := w.Snapshot(); got != want {
					t.Errorf("stats %+v, want %+v", got, want)
				}
			})
		}
	}
}

// ClickHouse refusing one insert for touching too many partitions is a fault
// of that insert, not an outage: it is sent once, only its rows are
// dead-lettered, and the rest of the batch is sent and confirmed.
func TestPartitionLimitRefusalKeepsTheRestOfTheBatch(t *testing.T) {
	for _, concurrent := range []int{1, 3} {
		t.Run(fmt.Sprintf("concurrent=%d", concurrent), func(t *testing.T) {
			var refusals atomic.Int32
			w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				if bytes.Contains(body, []byte(`"id":1,`)) {
					refusals.Add(1)
					http.Error(w, partitionLimitMessage, http.StatusInternalServerError)
				}
			}, "")
			w.SetMaxInsertBytes(1) // one row an insert
			w.SetMaxConcurrentInserts(concurrent)
			rows := make([]map[string]any, 12)
			for i := range rows {
				rows[i] = dayRow(i, 0, "p")
			}
			confirmed, err := w.InsertConfirmed(context.Background(), rows)
			var se *StatusError
			if !errors.As(err, &se) || se.Status != http.StatusInternalServerError || se.Code != codeTooManyParts {
				t.Errorf("err %v, want ClickHouse's status and code", err)
			}
			for i, ok := range confirmed {
				if ok != (i != 1) {
					t.Errorf("confirmed[%d] = %v", i, ok)
				}
			}
			if n := refusals.Load(); n != 1 {
				t.Errorf("the refused insert was sent %d times, want once", n)
			}
			lines := deadLetterLines(t, w.cfg.DeadLetterFile)
			if len(lines) != 1 || lines[0]["id"] != 1.0 {
				t.Errorf("dead-lettered %v, want row 1 only", lines)
			}
			want := Stats{BatchesInserted: 11, RowsInserted: 11, BatchesFailed: 1, RowsDeadLettered: 1}
			if got := w.Snapshot(); got != want {
				t.Errorf("stats %+v, want %+v", got, want)
			}
		})
	}
}

// A table with too many parts, the other meaning of the same code, passes
// once they are merged: the insert is retried, and when every retry fails
// the rest of the batch is dead-lettered unsent, as in any outage.
func TestTooManyPartsInTheTableIsRetried(t *testing.T) {
	for _, tc := range []struct {
		name     string
		failures int32 // requests refused before ClickHouse takes inserts
		requests int32
		want     Stats
	}{
		{"merged before the retry", 1, 4, Stats{BatchesInserted: 3, RowsInserted: 3, BatchesRetried: 1}},
		{"never merged", math.MaxInt32, 2, Stats{BatchesRetried: 1, BatchesFailed: 2, RowsDeadLettered: 3}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var requests atomic.Int32
			w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if requests.Add(1) <= tc.failures {
					http.Error(w, partCountMessage, http.StatusInternalServerError)
				}
			}, "")
			w.SetMaxInsertBytes(1)
			rows := []map[string]any{dayRow(0, 0, "p"), dayRow(1, 0, "p"), dayRow(2, 0, "p")}
			err := w.Insert(context.Background(), rows)
			if (err != nil) != (tc.want.BatchesFailed > 0) {
				t.Errorf("err %v", err)
			}
			if n := requests.Load(); n != tc.requests {
				t.Errorf("%d requests, want %d", n, tc.requests)
			}
			if got := w.Snapshot(); got != tc.want {
				t.Errorf("stats %+v, want %+v", got, tc.want)
			}
		})
	}
}

func TestBodyRefused(t *testing.T) {
	status := func(status int, message string) error {
		return fmt.Errorf("wrapped: %w", newStatusError(&http.Response{StatusCode: status}, []byte(message)))
	}
	for _, tc := range []struct {
		name   string
		status int
		err    error
		want   bool
	}{
		{"schema fault", 400, status(400, "Code: 27. DB::Exception: bad row"), true},
		{"rate limited", 429, status(429, "slow down"), false},
		{"partitions in one block", 500, status(500, partitionLimitMessage), true},
		{"parts in the table", 500, status(500, partCountMessage), false},
		{"same text, other code", 500, status(500, strings.Replace(partitionLimitMessage, "252", "241", 1)), false},
		{"unavailable", 503, status(503, "unavailable"), false},
		{"transport error", 0, errors.New("connection reset"), false},
	} {
		if got := bodyRefused(tc.status, tc.err); got != tc.want {
			t.Errorf("%s: bodyRefused = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// Curated traces rows are partitioned by the month of created_at, a client
// time: more than 100 months go out as several inserts. A table without a
// time partition gets one insert.
func TestInsertBestEffortSplitsTracesByMonth(t *testing.T) {
	for _, tc := range []struct {
		table   string
		inserts int
	}{{"traces", 2}, {"end_users", 1}} {
		t.Run(tc.table, func(t *testing.T) {
			column := ""
			if tc.table == "traces" {
				column = "created_at"
			}
			ch := &partitionCH{column: column, width: len("2006-01")}
			w, _ := newStubWriter(t, ch.serve, "")
			rows := make([]map[string]any, 300)
			for i := range rows {
				month := time.Date(2010, 1, 1, 0, 0, 0, 0, time.UTC).AddDate(0, i%150, 0)
				rows[i] = map[string]any{"id": i, "created_at": month.Format("2006-01-02 15:04:05.000000")}
			}
			if err := w.InsertBestEffort(context.Background(), tc.table, rows); err != nil {
				t.Fatal(err)
			}
			ch.checkTaken(t, len(rows))
			if got, want := w.Snapshot(), (Stats{CuratedBatchesInserted: uint64(tc.inserts)}); got != want {
				t.Errorf("stats %+v, want %+v", got, want)
			}
		})
	}
}

// A curated insert refused for its partitions is sent once and dead-lettered.
func TestInsertBestEffortDoesNotRetryAPartitionLimitRefusal(t *testing.T) {
	var requests atomic.Int32
	w, _ := newStubWriter(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		requests.Add(1)
		http.Error(w, partitionLimitMessage, http.StatusInternalServerError)
	}, "")
	if err := w.InsertBestEffort(context.Background(), "traces", []map[string]any{{"id": "tr-1"}}); err == nil {
		t.Fatal("a refused insert was reported as stored")
	}
	if n := requests.Load(); n != 1 {
		t.Errorf("%d requests, want 1", n)
	}
	if got, want := w.Snapshot(), (Stats{CuratedBatchesFailed: 1, CuratedRowsDeadLettered: 1}); got != want {
		t.Errorf("stats %+v, want %+v", got, want)
	}
}
