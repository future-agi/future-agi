package tdbwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sync/semaphore"
)

// ingestedAtColumn is the spans column that holds when a row was sent to
// TrajectDB (UInt64 epoch nanoseconds). TrajectDB does not expose the version
// it resolves duplicates by, so a rollback's reverse delta and an as-of read
// select on this column. A spans table without it drops the value silently.
const ingestedAtColumn = "ingested_at_ns"

// maxRefusalSplits bounds how often one insert is split to find the rows
// TrajectDB refuses, so that a batch of nothing but bad rows costs at most
// 2*maxRefusalSplits+1 requests. What is left is dead-lettered.
const maxRefusalSplits = 64

// chunk is one insert of a batch: its encoded rows, their positions in the
// batch and where in body each row ends.
type chunk struct {
	body []byte
	at   []int
	ends []int
}

// halves splits c into two inserts of its first and last rows.
func (c chunk) halves() (chunk, chunk) {
	m := len(c.at) / 2
	cut := c.ends[m-1]
	right := make([]int, len(c.ends)-m)
	for i, end := range c.ends[m:] {
		right[i] = end - cut
	}
	return chunk{body: c.body[:cut:cut], at: c.at[:m], ends: c.ends[:m]},
		chunk{body: c.body[cut:], at: c.at[m:], ends: right}
}

func rowsAt(rows []map[string]any, at []int) []map[string]any {
	out := make([]map[string]any, len(at))
	for i, pos := range at {
		out[i] = rows[pos]
	}
	return out
}

func newRowEncoder(buf *bytes.Buffer) *json.Encoder {
	enc := json.NewEncoder(buf)
	enc.SetEscapeHTML(false) // &, <, > are plain text; escaping bloats
	return enc
}

// encodeRow appends r to buf as one JSON line. A nonzero stamp is written as
// its ingestedAtColumn, without touching r. On error buf is left as it was.
func encodeRow(buf *bytes.Buffer, enc *json.Encoder, r map[string]any, stamp uint64) error {
	before := buf.Len()
	if stamp != 0 {
		r = sanitizeSpanRow(r)
	}
	brace := -1
	if stamp != 0 && len(r) > 0 {
		buf.WriteString(`{"` + ingestedAtColumn + `":` + strconv.FormatUint(stamp, 10))
		brace = buf.Len()
	}
	if err := enc.Encode(r); err != nil {
		buf.Truncate(before)
		return err
	}
	if brace >= 0 {
		// The row's own opening brace continues the object begun above.
		buf.Bytes()[brace] = ','
	}
	return nil
}

// nextIngestStamp is the ingestedAtColumn of one Insert call's rows. It never
// repeats or goes back within a process, whatever the wall clock does.
func (w *Writer) nextIngestStamp() uint64 {
	for {
		last := w.lastIngestStamp.Load()
		next := max(uint64(max(w.clock().UnixNano(), 1)), last+1)
		if w.lastIngestStamp.CompareAndSwap(last, next) {
			return next
		}
	}
}

// encodeChunks encodes rows for table into inserts and hands each to send,
// with the position of the first row not encoded yet, until send returns
// false. An insert closes once it holds the SetMaxInsertBytes target, and never
// holds more than BatchMaxBytes unless one row alone does. Rows that cannot be
// JSON-encoded are left out; the ones of an insert go to exclude, in one call,
// before that insert goes to send.
func (w *Writer) encodeChunks(table string, rows []map[string]any, exclude func([]unencodableRow), send func(c chunk, rest int) bool) {
	limit := w.cfg.BatchMaxBytes
	target := limit
	if w.maxInsertBytes > 0 {
		target = min(w.maxInsertBytes, limit)
	}
	var stamp uint64
	if table == w.cfg.Table {
		stamp = w.nextIngestStamp()
	}
	// ~512 B/row avoids most buffer re-allocations.
	size := min(len(rows)*512, target+target/8)
	var (
		c        chunk
		excluded []unencodableRow
		buf      *bytes.Buffer
		enc      *json.Encoder
	)
	// A new buffer per insert, never a Reset one: when TrajectDB answers before
	// it has read a whole body, the HTTP transport may still be reading that
	// body after Do returns.
	reset := func() {
		c, buf = chunk{}, &bytes.Buffer{}
		buf.Grow(size)
		enc = newRowEncoder(buf)
	}
	flush := func(rest int) bool {
		if len(excluded) > 0 {
			exclude(excluded)
			excluded = nil
		}
		if len(c.at) == 0 {
			return true
		}
		c.body = buf.Bytes()
		more := send(c, rest)
		if more && rest < len(rows) {
			reset()
		}
		return more
	}
	reset()
	for i, r := range rows {
		before := buf.Len()
		switch err := encodeRow(buf, enc, r, stamp); {
		case err != nil:
			excluded = append(excluded, newUnencodableRow(r, i))
		case before > 0 && buf.Len() > limit:
			// This row would take the insert past the limit: it opens the
			// next one instead.
			row := bytes.Clone(buf.Bytes()[before:])
			buf.Truncate(before)
			if !flush(i) {
				return
			}
			buf.Write(row)
			c.at, c.ends = append(c.at, i), append(c.ends, buf.Len())
		default:
			c.at, c.ends = append(c.at, i), append(c.ends, buf.Len())
		}
		if i == len(rows)-1 || buf.Len() >= target {
			if !flush(i + 1) {
				return
			}
		}
	}
}

// destination is where a batch goes and what becomes of its inserts.
type destination struct {
	table     string
	target    string
	rows      []map[string]any
	confirmed []bool // set for each row TrajectDB confirmed; may be nil
	policy    policy
	// slots, when not nil, lets several inserts of the batch run at once.
	slots *semaphore.Weighted
	// stored is told how many rows an insert confirmed.
	stored func(rows int)
	// giveUp takes the rows of an insert that cannot be stored and returns
	// the batch's error for them. attempts is 0 for rows that were never sent.
	giveUp func(rows []map[string]any, attempts int, cause error) error
	// failed, when not nil, is told once of each insert that lost rows to
	// giveUp, however many parts it was split into, and with their error.
	failed func(err error)
}

// insertChunk sends one insert. When TrajectDB refuses it because of its rows
// it is sent again in halves, down to the rows at fault, so one bad row does
// not take the rest of the batch, other tenants' rows included, with it.
// splits is how many more splits the insert may cost. unavailable reports that
// the server kept failing (or ctx ended), so sending more would only wait.
func (w *Writer) insertChunk(ctx context.Context, d *destination, c chunk, splits *int) (unavailable bool, err error) {
	attempts, unavailable, err := w.post(ctx, d.target, c.body, len(c.at), d.policy)
	if err == nil {
		d.stored(len(c.at))
		if d.confirmed != nil {
			// Concurrent inserts never share a position, and the caller
			// reads confirmed only when every insert has ended.
			for _, pos := range c.at {
				d.confirmed[pos] = true
			}
		}
		return false, nil
	}
	var se *StatusError
	if !unavailable && len(c.at) > 1 && *splits > 0 && errors.As(err, &se) && se.refusesRows() {
		*splits--
		left, right := c.halves()
		unavailable, leftErr := w.insertChunk(ctx, d, left, splits)
		if unavailable {
			return true, errors.Join(leftErr, d.giveUp(rowsAt(d.rows, right.at), 0, nil))
		}
		unavailable, rightErr := w.insertChunk(ctx, d, right, splits)
		return unavailable, keepInsertError(leftErr, rightErr)
	}
	return unavailable, d.giveUp(rowsAt(d.rows, c.at), attempts, err)
}

// insert sends d's rows, one insert at a time or, with d.slots, several: each
// is sent as soon as it is encoded and a slot is free, while the next is
// encoded. Once an insert gives up because TrajectDB is unavailable, the rows
// not sent yet are given up at once, so the drain ends and their memory is
// freed; inserts already in flight finish on their own. It returns only when
// every insert it started has ended.
func (w *Writer) insert(ctx context.Context, d *destination, exclude func([]unencodableRow) error) error {
	var (
		wg       sync.WaitGroup
		mu       sync.Mutex
		firstErr error
		down     atomic.Bool
		// Written by this goroutine only.
		dropErr error
		unsent  []map[string]any
	)
	failed := func(err error) {
		if d.failed != nil {
			d.failed(err)
		}
	}
	run := func(c chunk) {
		splits := maxRefusalSplits
		unavailable, err := w.insertChunk(ctx, d, c, &splits)
		if err != nil {
			failed(err)
			mu.Lock()
			firstErr = keepInsertError(firstErr, err)
			mu.Unlock()
		}
		if unavailable {
			down.Store(true)
		}
	}
	w.encodeChunks(d.table, d.rows,
		func(rows []unencodableRow) { dropErr = errors.Join(dropErr, exclude(rows)) },
		func(c chunk, rest int) bool {
			if d.slots == nil {
				run(c)
				if down.Load() {
					unsent = d.rows[rest:]
					return false
				}
				return true
			}
			if down.Load() || d.slots.Acquire(ctx, 1) != nil {
				// This insert's rows were not sent either.
				unsent = append(rowsAt(d.rows, c.at), d.rows[rest:]...)
				return false
			}
			wg.Add(1)
			go func() {
				defer wg.Done()
				defer d.slots.Release(1)
				run(c)
			}()
			return true
		})
	wg.Wait()
	if len(unsent) > 0 {
		err := d.giveUp(unsent, 0, nil)
		failed(err)
		firstErr = errors.Join(firstErr, err)
	}
	if dropErr != nil {
		return errors.Join(firstErr, dropErr)
	}
	return firstErr
}

// keepInsertError adds err, the failure of one insert of a batch, to kept, the
// batch's: it keeps the first failure, and the first later one whose rows were
// lost (ErrDeadLetterWrite), so the batch's error still reports the loss. At
// most two errors are kept.
func keepInsertError(kept, err error) error {
	switch {
	case err == nil:
		return kept
	case kept == nil:
		return err
	case errors.Is(err, ErrDeadLetterWrite) && !errors.Is(kept, ErrDeadLetterWrite):
		return errors.Join(kept, err)
	}
	return kept
}

// Insert sends rows to the writer's pinned table (spans) as JSON lines, in one
// or several inserts, each with retry and backoff. Every row gets
// ingestedAtColumn. It returns nil only when TrajectDB confirmed every row.
// Rows it could not store are dead-lettered and named in the error, after the
// rest was sent. A row that cannot be JSON-encoded is left out of its insert
// and dead-lettered with those values as null (Stats.RowsUnencodable).
//
// The caller owns rows; neither the slice nor its maps are changed. Returning
// quickly on an outage, with the rows dead-lettered, is preferable to blocking
// the receiver loop.
func (w *Writer) Insert(ctx context.Context, rows []map[string]any) error {
	return w.insertPinned(ctx, rows, nil)
}

// DeadLetter durably rejects rows without attempting a TrajectDB insert. It is
// used when a prerequisite write failed and storing the rows would violate a
// cross-table invariant. Rows remain replayable from the normal span
// dead-letter file when the prerequisite becomes available again.
func (w *Writer) DeadLetter(rows []map[string]any, cause error) error {
	if len(rows) == 0 {
		return nil
	}
	return w.deadLetterSpans(rows, 0, cause)
}

// InsertConfirmed is Insert, and reports which input positions TrajectDB
// confirmed. Rows of a failed, unsent or ambiguous insert are false; an error
// does not invalidate confirmed siblings. The slice is complete only on return,
// after every started insert has finished: callers must keep their row leases
// through any sidecar handoff that follows.
func (w *Writer) InsertConfirmed(ctx context.Context, rows []map[string]any) ([]bool, error) {
	confirmed := make([]bool, len(rows))
	err := w.insertPinned(ctx, rows, confirmed)
	return confirmed, err
}

func (w *Writer) insertPinned(ctx context.Context, rows []map[string]any, confirmed []bool) error {
	if len(rows) == 0 {
		return nil
	}
	started := w.clock()
	defer func() { w.lastFlushNanos.Store(uint64(max(w.clock().Sub(started), 0))) }()
	return w.insert(ctx, &destination{
		table: w.cfg.Table, target: w.url, rows: rows, confirmed: confirmed, slots: w.inserts,
		policy: policy{attempts: w.cfg.MaxRetries + 1, retried: func() { atomic.AddUint64(&w.stats.BatchesRetried, 1) }},
		stored: func(n int) {
			atomic.AddUint64(&w.stats.BatchesInserted, 1)
			atomic.AddUint64(&w.stats.RowsInserted, uint64(n))
		},
		giveUp: w.deadLetterSpans,
		// Readiness counts inserts, not their parts: one client's bad rows
		// must not outnumber everyone's stored inserts.
		failed: func(err error) {
			if !errors.Is(err, ErrDeadLetterWrite) {
				w.healthBatchesFailed.Add(1)
			}
		},
	}, w.excludeUnencodable)
}

// deadLetterSpans persists span rows that could not be stored, verbatim, and
// returns the error that says so.
func (w *Writer) deadLetterSpans(rows []map[string]any, attempts int, cause error) error {
	atomic.AddUint64(&w.stats.BatchesFailed, 1)
	if err := w.appendDeadLetter(rows); err != nil {
		if cause == nil {
			return fmt.Errorf("tdbwriter: dead-letter write failed for %d unsent rows: %w", len(rows), err)
		}
		return fmt.Errorf("tdbwriter: terminal failure and dead-letter write failed: %w (original: %w)", err, cause)
	}
	atomic.AddUint64(&w.stats.RowsDeadLettered, uint64(len(rows)))
	if cause == nil {
		return fmt.Errorf("tdbwriter: %d rows dead-lettered unsent: an earlier insert of the batch could not reach TrajectDB", len(rows))
	}
	return fmt.Errorf("tdbwriter: batch dead-lettered after %d attempts: %w", attempts, cause)
}

// InsertBestEffort sends rows to a curated table (curated_end_users,
// curated_trace_sessions, curated_traces). It retries like Insert, with
// everything inside one request timeout, so an outage delays a drain no longer
// than one request would. Each attempt gets at most a third of it (a half with
// MaxRetries 1), so a timed-out attempt leaves time for another. Rows it could
// not store go to the curated dead-letter file (deadLetterCurated), never the
// spans one: a spans replay must not read them. Only Curated* counters move, so
// /healthz stays span-only. A row that cannot be encoded is left out and not
// dead-lettered.
func (w *Writer) InsertBestEffort(ctx context.Context, table string, rows []map[string]any) error {
	if len(rows) == 0 {
		return nil
	}
	budget, cancel := context.WithTimeout(ctx, w.cfg.RequestTimeout)
	defer cancel()
	sent := false
	err := w.insert(budget, &destination{
		table: table, target: w.insertURL(table), rows: rows,
		policy: policy{attempts: w.cfg.MaxRetries + 1, attemptTimeout: w.cfg.RequestTimeout / time.Duration(min(w.cfg.MaxRetries+1, 3)),
			retried: func() {}},
		stored: func(int) { sent = true; atomic.AddUint64(&w.stats.CuratedBatchesInserted, 1) },
		giveUp: func(rows []map[string]any, _ int, cause error) error {
			sent = true
			atomic.AddUint64(&w.stats.CuratedBatchesFailed, 1)
			if cause == nil {
				cause = errors.New("not sent: an earlier insert could not reach TrajectDB")
			}
			return w.deadLetterCurated(table, rows, cause)
		},
	}, func(excluded []unencodableRow) error {
		atomic.AddUint64(&w.stats.CuratedRowsUnencodable, uint64(len(excluded)))
		for _, u := range excluded {
			w.logUnencodable(table, u.row, u.columns, "curated row left out of the insert", nil)
		}
		return fmt.Errorf("tdbwriter: curated insert into %s: %d rows could not be encoded and were left out", table, len(excluded))
	})
	if err != nil && !sent {
		// Every row was left out: nothing was inserted.
		atomic.AddUint64(&w.stats.CuratedBatchesFailed, 1)
	}
	return err
}

// InsertTable sends rows to table with Insert's retries and never dead-letters:
// it reports the positions TrajectDB confirmed, and the caller owns the others.
// Used by fi-dead-letter-replay, whose rows are in a file already.
func (w *Writer) InsertTable(ctx context.Context, table string, rows []map[string]any) ([]bool, error) {
	confirmed := make([]bool, len(rows))
	if len(rows) == 0 {
		return confirmed, nil
	}
	err := w.insert(ctx, &destination{
		table: table, target: w.insertURL(table), rows: rows, confirmed: confirmed,
		policy: policy{attempts: w.cfg.MaxRetries + 1},
		stored: func(int) {},
		giveUp: func(rows []map[string]any, attempts int, cause error) error {
			if cause == nil {
				return fmt.Errorf("tdbwriter: %d rows for %s not sent: an earlier insert could not reach TrajectDB", len(rows), table)
			}
			return fmt.Errorf("tdbwriter: insert of %d rows into %s failed after %d attempts: %w", len(rows), table, attempts, cause)
		},
	}, func(excluded []unencodableRow) error {
		return fmt.Errorf("tdbwriter: %s for %s could not be encoded", describeUnencodable(excluded), table)
	})
	return confirmed, err
}
