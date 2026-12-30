package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/google/uuid"
)

// Keys the collector adds to dead-letter lines (chwriter): never inserted.
const (
	reasonKey = "_dead_letter_reason"
	tableKey  = "_dead_letter_table"
)

// rowTime is the collector's DateTime64(6) layout; the fraction is optional.
const rowTime = "2006-01-02 15:04:05.999999"

// curatedTime names, per curated table the collector dead-letters, the
// column its age is read from.
var curatedTime = map[string]string{"traces": "created_at", "end_users": "first_seen", "trace_sessions": "first_seen"}

// safeID bounds trace and span ids to characters that need no quoting in a
// ClickHouse array literal.
var safeID = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,128}$`)

// Why a line went to the remainder file.
const (
	reasonMalformed     = "malformed"
	reasonUnknownTable  = "unknown_table"
	reasonInvalidSpan   = "invalid_identity_or_time"
	reasonTooOld        = "older_than_retention"
	reasonInsertFailed  = "insert_failed"
	reasonSchemaRefused = "schema_refused"
	reasonTraceDeleted  = "trace_deleted"
)

type summary struct {
	Mode           string           `json:"mode"`
	Snapshot       string           `json:"snapshot"`
	Lines          int64            `json:"lines"`
	AlreadyPresent int64            `json:"already_present"`
	Duplicates     int64            `json:"duplicates_in_snapshot"`
	Inserted       map[string]int64 `json:"inserted"` // or, in a preview, would insert
	Remainder      map[string]int64 `json:"remainder"`
	PartialLine    bool             `json:"partial_trailing_line_left_unread,omitempty"`
	PartialLineAt  int64            `json:"partial_trailing_line_at_offset,omitempty"`
	Grew           bool             `json:"snapshot_grew_during_run,omitempty"`
	Done           bool             `json:"done"`
}

type line struct {
	no  int64
	raw []byte
}

type item struct {
	line
	row     map[string]any
	table   string // "spans" or a curated table
	pointer bool
	project string
	key     spanKey
	at      string
}

type replayer struct {
	opts options
	path string
	ch   *clickHouse
	now  func() time.Time
	out  io.Writer
	rem  *remainder
	sum  summary
}

func (r *replayer) run(ctx context.Context) error {
	f, info, err := openSnapshot(r.path)
	if err != nil {
		return err
	}
	defer f.Close()
	r.sum = summary{Mode: "preview", Snapshot: r.path, Inserted: map[string]int64{}, Remainder: map[string]int64{}}
	if r.opts.apply {
		r.sum.Mode = "apply"
	}
	p, err := loadProgress(r.path + progressSuffix)
	if err != nil {
		return err
	}
	if p.Offset > info.Size() {
		return errors.New("saved progress is past the end of the snapshot")
	}
	if r.opts.apply {
		if r.rem, err = openRemainder(r.path+remainderSuffix, p.RemainderBytes); err != nil {
			return err
		}
		defer r.rem.close()
	}
	if _, err := f.Seek(p.Offset, io.SeekStart); err != nil {
		return err
	}
	br := bufio.NewReaderSize(f, 64<<10)
	offset, lineNo := p.Offset, p.Line
	started := time.Now()
	var rows int64
	for {
		batch, read, size, partial, err := readBatch(br, r.opts, lineNo)
		if err != nil {
			return fmt.Errorf("line %d: %w", lineNo+1, err)
		}
		if read > 0 {
			if err := r.handle(ctx, batch); err != nil {
				return fmt.Errorf("lines %d-%d: %w (progress kept before this batch)", lineNo+1, lineNo+read, err)
			}
			offset += size
			lineNo += read
			r.sum.Lines += read
			if r.opts.apply {
				if err := r.rem.sync(); err != nil {
					return fmt.Errorf("remainder: %w", err)
				}
				if err := saveProgress(r.path+progressSuffix, progress{Offset: offset, Line: lineNo, RemainderBytes: r.rem.size}); err != nil {
					return err
				}
			}
			fmt.Fprintf(r.out, "lines %d-%d handled\n", lineNo-read+1, lineNo)
			rows += int64(len(batch))
			r.pace(ctx, started, rows)
		}
		if partial {
			// Left unread: a write may still be in flight.
			r.sum.PartialLine, r.sum.PartialLineAt = true, offset
		}
		if read == 0 || partial {
			break
		}
		if err := ctx.Err(); err != nil {
			return err
		}
	}
	if now, err := f.Stat(); err != nil || now.Size() != info.Size() {
		// A collector that never reopens its file still appends here.
		r.sum.Grew = true
	}
	if r.opts.apply && !r.sum.PartialLine && !r.sum.Grew {
		if err := os.Rename(r.path, r.path+doneSuffix); err != nil {
			return err
		}
		os.Remove(r.path + progressSuffix)
		r.sum.Done = true
	}
	b, _ := json.Marshal(r.sum)
	fmt.Fprintln(r.out, string(b))
	return nil
}

// pace keeps the run at or under opts.rate rows per second.
func (r *replayer) pace(ctx context.Context, started time.Time, rows int64) {
	if r.opts.rate <= 0 {
		return
	}
	wait := time.Duration(rows)*time.Second/time.Duration(r.opts.rate) - time.Since(started)
	if wait <= 0 {
		return
	}
	select {
	case <-time.After(wait):
	case <-ctx.Done():
	}
}

// readBatch reads whole lines up to the batch bounds: read lines (blank ones
// included, not returned) taking size bytes. partial is set at a trailing
// line without a newline, which is not read.
func readBatch(br *bufio.Reader, o options, lineNo int64) (batch []line, read, size int64, partial bool, err error) {
	var bytesIn int
	for len(batch) < o.batchRows && bytesIn < o.batchBytes {
		raw, err := readLine(br, o.maxLineBytes)
		if errors.Is(err, io.EOF) {
			return batch, read, size, len(raw) > 0, nil
		}
		if err != nil {
			return nil, 0, 0, false, err
		}
		lineNo++
		read++
		size += int64(len(raw))
		content := bytes.TrimRight(raw, "\r\n")
		if len(bytes.TrimSpace(content)) == 0 {
			continue
		}
		batch = append(batch, line{no: lineNo, raw: bytes.Clone(content)})
		bytesIn += len(content)
	}
	return batch, read, size, false, nil
}

// readLine returns one line with its newline, or at EOF what is left.
func readLine(br *bufio.Reader, limit int) ([]byte, error) {
	var buf []byte
	for {
		chunk, err := br.ReadSlice('\n')
		if len(buf)+len(chunk) > limit {
			return nil, fmt.Errorf("line longer than --max-line-bytes (%d)", limit)
		}
		buf = append(buf, chunk...)
		if errors.Is(err, bufio.ErrBufferFull) {
			continue
		}
		return buf, err
	}
}

// handle replays one batch: classify, skip spans ClickHouse has, insert the
// rest (in apply mode), and send every line not inserted to the remainder.
func (r *replayer) handle(ctx context.Context, batch []line) error {
	now := r.now()
	cutoff := now.Add(-r.opts.maxAge)
	// Continuous evaluation and live sampling find new spans by _version, the
	// arrival clock, and have passed the time of the failed insert: a replayed
	// span arrives now. Read before the existence check, so a version the
	// collector makes after that check is newer and still wins.
	arrival := uint64(now.UnixNano())
	var items []item
	for _, l := range batch {
		it, reason := r.classify(l, cutoff)
		if reason != "" {
			if err := r.toRemainder(reason, l); err != nil {
				return err
			}
			continue
		}
		items = append(items, it)
	}
	spans, deleted, err := r.absentSpans(ctx, items)
	if err != nil {
		return err
	}
	groups := map[string][]item{}
	for _, it := range items {
		switch {
		case deleted[it.no]:
			if err := r.toRemainder(reasonTraceDeleted, it.line); err != nil {
				return err
			}
		case it.table != "spans":
			groups[it.table] = append(groups[it.table], it)
		case spans[it.no]:
			name := "spans"
			if it.pointer {
				name = "spans_pointer"
			}
			it.row["_version"] = arrival
			groups[name] = append(groups[name], it)
		}
	}
	names := make([]string, 0, len(groups))
	for name := range groups {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		if err := r.insert(ctx, name, groups[name]); err != nil {
			return err
		}
	}
	return nil
}

// classify parses a line. A non-empty reason sends it to the remainder.
func (r *replayer) classify(l line, cutoff time.Time) (item, string) {
	it := item{line: l, table: "spans"}
	dec := json.NewDecoder(bytes.NewReader(l.raw))
	dec.UseNumber() // keeps UInt64 values exact
	if err := dec.Decode(&it.row); err != nil || it.row == nil || dec.More() {
		return it, reasonMalformed
	}
	delete(it.row, reasonKey)
	timeCol := "start_time"
	if v, ok := it.row[tableKey]; ok {
		table, _ := v.(string)
		if timeCol, ok = curatedTime[table]; !ok {
			return it, reasonUnknownTable
		}
		it.table = table
		delete(it.row, tableKey)
	}
	at, _ := it.row[timeCol].(string)
	t, err := time.Parse(rowTime, at)
	if it.table == "traces" {
		// Checked against deleted traces: needs a readable project and id.
		project, _ := it.row["project_id"].(string)
		id, _ := it.row["id"].(string)
		if pid, perr := uuid.Parse(project); perr != nil || pid.String() != project || !safeID.MatchString(id) {
			return it, reasonInvalidSpan
		}
		it.project, it.key = project, spanKey{trace: id}
	}
	if it.table == "spans" {
		project, _ := it.row["project_id"].(string)
		trace, _ := it.row["trace_id"].(string)
		id, _ := it.row["id"].(string)
		pid, perr := uuid.Parse(project)
		if err != nil || perr != nil || pid.String() != project || !safeID.MatchString(trace) || !safeID.MatchString(id) {
			return it, reasonInvalidSpan
		}
		it.project, it.key, it.at = project, spanKey{trace, id}, t.UTC().Format("2006-01-02 15:04:05.000000")
		for _, c := range trajectory.SpansPointerColumns {
			if _, ok := it.row[c.Name]; ok {
				it.pointer = true
				break
			}
		}
	}
	if !r.opts.includeOld && (err != nil || t.Before(cutoff)) {
		// No readable time counts as old: retention may have deleted the row.
		return it, reasonTooOld
	}
	return it, ""
}

// absentSpans returns the lines of span items ClickHouse does not have, and
// the lines (absent spans and curated traces rows) of traces the user
// deleted, checked per project before anything is inserted. A failed check
// fails the batch: nothing is inserted on a guess.
func (r *replayer) absentSpans(ctx context.Context, items []item) (absent, deleted map[int64]bool, err error) {
	type window struct {
		lo, hi string
		ids    []string
		traces []string
		items  []item
		rows   []item // curated traces rows
	}
	byProject := map[string]*window{}
	var projects []string
	// Within a batch, a span is sent once; across batches the existence check
	// sees what earlier batches inserted.
	seen := map[string]bool{}
	for _, it := range items {
		if it.table == "traces" {
			w := byProject[it.project]
			if w == nil {
				w = &window{}
				byProject[it.project] = w
				projects = append(projects, it.project)
			}
			w.traces = append(w.traces, it.key.trace)
			w.rows = append(w.rows, it)
		}
		if it.table != "spans" {
			continue
		}
		k := it.project + "\x00" + it.key.trace + "\x00" + it.key.id
		if seen[k] {
			r.sum.Duplicates++
			continue
		}
		seen[k] = true
		w := byProject[it.project]
		if w == nil {
			w = &window{}
			byProject[it.project] = w
			projects = append(projects, it.project)
		}
		if w.lo == "" {
			w.lo, w.hi = it.at, it.at
		}
		w.lo, w.hi = min(w.lo, it.at), max(w.hi, it.at)
		w.ids = append(w.ids, it.key.id)
		w.traces = append(w.traces, it.key.trace)
		w.items = append(w.items, it)
	}
	absent, deleted = map[int64]bool{}, map[int64]bool{}
	for _, p := range projects {
		w := byProject[p]
		found := map[spanKey]bool{}
		if len(w.ids) > 0 {
			if found, err = r.ch.existing(ctx, p, w.lo, w.hi, dedupe(w.ids)); err != nil {
				return nil, nil, err
			}
		}
		gone, err := r.ch.deletedTraces(ctx, p, dedupe(w.traces))
		if err != nil {
			return nil, nil, err
		}
		for _, it := range w.items {
			switch {
			case found[it.key]:
				r.sum.AlreadyPresent++
			case gone[spanKey{trace: it.key.trace}]:
				deleted[it.no] = true
			default:
				absent[it.no] = true
			}
		}
		for _, it := range w.rows {
			if gone[it.key] {
				deleted[it.no] = true
			}
		}
	}
	return absent, deleted, nil
}

func dedupe(ids []string) []string {
	sort.Strings(ids)
	out := ids[:0]
	for i, id := range ids {
		if i == 0 || id != ids[i-1] {
			out = append(out, id)
		}
	}
	return out
}

// insert sends one group (spans, spans_pointer or a curated table), as several
// inserts when its rows touch more partitions than one may hold (more than 100
// start_time days for spans). In a preview it only counts.
func (r *replayer) insert(ctx context.Context, name string, items []item) error {
	if !r.opts.apply {
		r.sum.Inserted[name] += int64(len(items))
		return nil
	}
	table, strict := strings.TrimSuffix(name, "_pointer"), name == "spans_pointer"
	rows := make([]map[string]any, len(items))
	for i, it := range items {
		rows[i] = it.row
	}
	blocks := chwriter.InsertBlocks(table, rows)
	if blocks == nil {
		return r.insertBlock(ctx, name, table, strict, items, rows)
	}
	for _, block := range blocks {
		blockItems := make([]item, len(block))
		blockRows := make([]map[string]any, len(block))
		for i, at := range block {
			blockItems[i], blockRows[i] = items[at], rows[at]
		}
		if err := r.insertBlock(ctx, name, table, strict, blockItems, blockRows); err != nil {
			return err
		}
	}
	return nil
}

// insertBlock sends rows, those of items, as one insert. If it fails, the
// lines of items go to the remainder.
func (r *replayer) insertBlock(ctx context.Context, name, table string, strict bool, items []item, rows []map[string]any) error {
	err := r.ch.insert(ctx, table, rows, strict)
	if err == nil {
		r.sum.Inserted[name] += int64(len(items))
		return nil
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	reason := reasonInsertFailed
	if strict && chwriter.IsSchemaMismatch(err) {
		// ClickHouse lacks the pointer columns: never retry such rows on the
		// lenient URL, which would store the preview as the whole payload.
		reason = reasonSchemaRefused
	}
	fmt.Fprintf(r.out, "%s insert of %d rows failed (%s); rows kept in the remainder\n", name, len(items), describeInsertError(err))
	for _, it := range items {
		if err := r.toRemainder(reason, it.line); err != nil {
			return err
		}
	}
	return nil
}

func (r *replayer) toRemainder(reason string, l line) error {
	r.sum.Remainder[reason]++
	if r.rem == nil {
		return nil
	}
	if err := r.rem.add(l.raw); err != nil {
		return fmt.Errorf("remainder: %w", err)
	}
	return nil
}
