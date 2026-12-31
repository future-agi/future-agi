package tdbwriter

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sys/unix"
)

// The per-row log lines about unencodable rows are rate-limited: at most
// unencodableLogBurst lines per unencodableLogInterval for rows left out, and
// as many again for dead-letter write failures. A line logged after some were
// suppressed carries their number ("suppressed"); every suppressed line is
// counted in Stats.UnencodableLogsSuppressed.
const (
	unencodableLogBurst    = 20
	unencodableLogInterval = time.Minute
)

// logLimiter lets up to unencodableLogBurst lines through per
// unencodableLogInterval. The zero value is ready to use.
type logLimiter struct {
	mu         sync.Mutex
	window     time.Time
	n          int
	suppressed uint64
}

// allow reports whether a line may be logged at now, and when it may, how
// many lines were suppressed since the last one logged.
func (l *logLimiter) allow(now time.Time) (ok bool, suppressed uint64) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.window.IsZero() || now.Sub(l.window) >= unencodableLogInterval || now.Before(l.window) {
		l.window, l.n = now, 0
	}
	if l.n >= unencodableLogBurst {
		l.suppressed++
		return false, 0
	}
	l.n++
	suppressed, l.suppressed = l.suppressed, 0
	return true, suppressed
}

// New directories are created private. On upgrade, only the collector's
// default directory has its mode tightened: a configured parent may be
// shared even when owned by the collector user. In either directory, restrict
// the two named sinks without following symlinks or creating files early.
func (w *Writer) restrictDeadLetterModes() {
	dir := filepath.Dir(w.cfg.DeadLetterFile)
	dfd, err := unix.Open(dir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		w.logger().Warn("tdbwriter: could not open dead-letter directory to restrict permissions")
		return
	}
	defer unix.Close(dfd)

	if w.cfg.DeadLetterFile == defaultDeadLetterFile {
		if err := restrictOwnedMode(dfd, unix.S_IFDIR, 0o700); err != nil {
			w.logDeadLetterDirMode(dfd)
		}
	}
	for _, path := range []string{w.cfg.DeadLetterFile, w.curatedDeadLetterFile()} {
		fd, err := unix.Openat(dfd, filepath.Base(path), unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
		if errors.Is(err, unix.ENOENT) {
			continue // still opened lazily on the first failed insert
		}
		if err == nil {
			err = restrictOwnedMode(fd, unix.S_IFREG, 0o600)
			unix.Close(fd)
		}
		if err != nil {
			w.logger().Warn("tdbwriter: could not restrict existing dead-letter file permissions")
		}
	}
}

// logDeadLetterDirMode reports a dead-letter directory whose mode was left
// as is, with its owner and mode but never its path. A directory owned by
// another user that others cannot write (a volume mount root, owned by root
// with an fsGroup) is expected and logged at INFO: the files in it are still
// kept 0600. Anything else is a WARN.
func (w *Writer) logDeadLetterDirMode(dfd int) {
	var st unix.Stat_t
	if err := unix.Fstat(dfd, &st); err != nil {
		w.logger().Warn("tdbwriter: could not restrict dead-letter directory permissions")
		return
	}
	level, msg := deadLetterDirModeLevel(st, os.Geteuid())
	w.logger().Log(context.Background(), level, msg,
		"event", "tdbwriter_dead_letter_dir_mode", "owner_uid", st.Uid, "mode", fmt.Sprintf("%04o", st.Mode&0o7777))
}

// deadLetterDirModeLevel is the level and message logDeadLetterDirMode uses
// for a directory with stat st, seen by a collector running as euid.
func deadLetterDirModeLevel(st unix.Stat_t, euid int) (slog.Level, string) {
	if int(st.Uid) != euid && uint32(st.Mode)&unix.S_IFMT == unix.S_IFDIR && st.Mode&0o002 == 0 {
		return slog.LevelInfo, "tdbwriter: dead-letter directory is owned by another user (a volume mount root?); its mode is left as is, dead-letter files stay 0600"
	}
	return slog.LevelWarn, "tdbwriter: could not restrict dead-letter directory permissions"
}

// Check the same inode we chmod. Even a privileged collector must leave
// foreign owners, sticky shared directories and multiply-linked files alone.
func restrictOwnedMode(fd int, kind, mode uint32) error {
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return err
	}
	if int(st.Uid) != os.Geteuid() || uint32(st.Mode)&unix.S_IFMT != kind ||
		(kind == unix.S_IFDIR && st.Mode&unix.S_ISVTX != 0) || (kind == unix.S_IFREG && st.Nlink != 1) {
		return os.ErrPermission
	}
	return unix.Fchmod(fd, mode)
}

// deadLetterTableKey names, on each curated dead-letter line, the table the
// row goes back into. It is no column of that table: a replay removes it.
const deadLetterTableKey = "_dead_letter_table"

// curatedDeadLetterFile is the curated dead-letter file: beside the spans
// one, its name prefixed with "curated_".
func (w *Writer) curatedDeadLetterFile() string {
	return filepath.Join(filepath.Dir(w.cfg.DeadLetterFile), "curated_"+filepath.Base(w.cfg.DeadLetterFile))
}

// deadLetterCurated appends the rows of a failed curated insert into table,
// each copied with deadLetterTableKey set, to the curated dead-letter file.
// The error wraps cause; when the write fails too it also matches
// ErrDeadLetterWrite and the rows count in Stats.CuratedRowsLost.
func (w *Writer) deadLetterCurated(table string, rows []map[string]any, cause error) error {
	lines := make([]map[string]any, len(rows))
	for i, r := range rows {
		lines[i] = make(map[string]any, len(r)+1)
		maps.Copy(lines[i], r)
		lines[i][deadLetterTableKey] = table
	}
	if _, err := w.writeDeadLetterTo(&w.curatedDL, w.curatedDeadLetterFile(), lines); err != nil {
		atomic.AddUint64(&w.stats.CuratedRowsLost, uint64(len(rows)))
		return fmt.Errorf("tdbwriter: curated insert into %s failed and %d rows were lost: %w (insert: %w)", table, len(rows), deadLetterWriteError{err}, cause)
	}
	atomic.AddUint64(&w.stats.CuratedRowsDeadLettered, uint64(len(rows)))
	return fmt.Errorf("tdbwriter: curated insert into %s failed; %d rows dead-lettered: %w", table, len(rows), cause)
}

// deadLetterReasonKey is the field a dead-letter line gets when values of
// its row could not be JSON-encoded and were written as null. It is not a
// spans column: a replay removes it.
const deadLetterReasonKey = "_dead_letter_reason"

// unencodableRow is a span row that could not be JSON-encoded: its position
// (in the batch, or in a dead-letter write), the row, its dead-letter copy
// (deadLetterSafe) and the columns changed in it.
type unencodableRow struct {
	pos     int
	row     map[string]any
	safe    map[string]any
	columns []string
}

func newUnencodableRow(r map[string]any, pos int) unencodableRow {
	safe, columns := deadLetterSafe(r)
	return unencodableRow{pos: pos, row: r, safe: safe, columns: columns}
}

// excludeUnencodable records the rows of one insert of a span batch that
// could not be JSON-encoded and are left out of it, and dead-letters them in
// one write with the values that could not be encoded as null. Each is logged
// once that write is done: as dead-lettered, or as lost with the write's
// failure. The rest of the batch is sent as usual. The returned error names
// positions and columns only.
func (w *Writer) excludeUnencodable(excluded []unencodableRow) error {
	atomic.AddUint64(&w.stats.RowsUnencodable, uint64(len(excluded)))
	safe := make([]map[string]any, len(excluded))
	for i, u := range excluded {
		safe[i] = u.safe
	}
	if err := w.appendDeadLetter(safe); err != nil {
		for _, u := range excluded {
			w.logUnencodable(w.cfg.Table, u.row, u.columns, "span row left out of the insert; its dead-letter write failed", err)
		}
		return fmt.Errorf("tdbwriter: %s could not be encoded and were left out of the insert; their dead-letter write failed: %w", describeUnencodable(excluded), err)
	}
	atomic.AddUint64(&w.stats.RowsDeadLettered, uint64(len(excluded)))
	for _, u := range excluded {
		w.logUnencodable(w.cfg.Table, u.row, u.columns, "span row left out of the insert and dead-lettered with those values as null", nil)
	}
	return fmt.Errorf("tdbwriter: %s could not be encoded; left out of the insert and dead-lettered", describeUnencodable(excluded))
}

// describeUnencodable names the positions and columns of rows that could not
// be encoded, at most the first five.
func describeUnencodable(excluded []unencodableRow) string {
	const listed = 5
	parts := make([]string, 0, min(len(excluded), listed))
	for _, u := range excluded[:min(len(excluded), listed)] {
		parts = append(parts, fmt.Sprintf("row %d (columns %s)", u.pos, strings.Join(u.columns, ",")))
	}
	desc := strings.Join(parts, ", ")
	if n := len(excluded) - listed; n > 0 {
		desc += fmt.Sprintf(" and %d more rows", n)
	}
	return desc
}

// logUnencodable logs a row that could not be JSON-encoded: its table, the
// identity keys of that table (rowIDs), and the columns holding the values.
// Never the values. A non-nil dlErr means the row's dead-letter write
// failed: that is logged at error level as its own event. Rate-limited (see
// unencodableLogBurst).
func (w *Writer) logUnencodable(table string, r map[string]any, columns []string, what string, dlErr error) {
	limiter, level, event := &w.unencodableLog, slog.LevelWarn, "tdbwriter_row_unencodable"
	if dlErr != nil {
		limiter, level, event = &w.deadLetterFailLog, slog.LevelError, "tdbwriter_row_unencodable_dead_letter_failed"
	}
	ok, suppressed := limiter.allow(w.clock())
	if !ok {
		atomic.AddUint64(&w.stats.UnencodableLogsSuppressed, 1)
		return
	}
	args := append([]any{"event", event, "table", table}, rowIDs(table, r)...)
	args = append(args, "columns", columns)
	if dlErr != nil {
		args = append(args, "err", dlErr)
	}
	if suppressed > 0 {
		args = append(args, "suppressed", suppressed)
	}
	w.logger().Log(context.Background(), level, "tdbwriter: row cannot be JSON-encoded: "+what, args...)
}

// rowIDs returns the log attributes identifying a row of table: for spans
// its trace and span ids, for the curated tables their own identity keys.
func rowIDs(table string, r map[string]any) []any {
	str := func(k string) string { s, _ := r[k].(string); return s }
	switch table {
	case "curated_end_users":
		return []any{"project_id", str("project_id"), "end_user_id", str("end_user_id")}
	case "curated_trace_sessions":
		return []any{"project_id", str("project_id"), "trace_session_id", str("trace_session_id")}
	case "curated_traces":
		return []any{"project_id", str("project_id"), "trace_id", str("trace_id")}
	}
	return []any{"trace_id", str("trace_id"), "span_id", str("id")}
}

// unencodableColumns lists, sorted, the columns of r whose value cannot be
// JSON-encoded.
func unencodableColumns(r map[string]any) []string {
	var columns []string
	for k, v := range r {
		if _, err := json.Marshal(v); err != nil {
			columns = append(columns, k)
		}
	}
	sort.Strings(columns)
	return columns
}

// deadLetterSafe returns a copy of r that can be JSON-encoded: each value
// that cannot be is replaced by encodableValue (non-finite floats become
// null), and deadLetterReasonKey names the columns changed. r itself is not
// modified. It also returns those columns.
func deadLetterSafe(r map[string]any) (map[string]any, []string) {
	columns := unencodableColumns(r)
	safe := make(map[string]any, len(r)+1)
	for k, v := range r {
		safe[k] = v
	}
	for _, k := range columns {
		safe[k] = encodableValue(r[k])
	}
	safe[deadLetterReasonKey] = "unencodable: non-finite number or unsupported value replaced with null in " + strings.Join(columns, ",")
	return safe, columns
}

// encodableValue returns v with every NaN/±Inf float in it (also inside
// maps and slices) replaced by nil, or left out of a map[string]float64,
// copying rather than modifying. Any other value that still cannot be
// JSON-encoded becomes nil as a whole.
func encodableValue(v any) any {
	switch x := v.(type) {
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return nil
		}
		return x
	case float32:
		return encodableValue(float64(x))
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, e := range x {
			out[k] = encodableValue(e)
		}
		return out
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = encodableValue(e)
		}
		return out
	case map[string]float64:
		// Leave the non-finite entries out rather than writing a null value
		// inside a map of numbers.
		out := make(map[string]float64, len(x))
		for k, e := range x {
			if !math.IsNaN(e) && !math.IsInf(e, 0) {
				out[k] = e
			}
		}
		return out
	case []float64:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = encodableValue(e)
		}
		return out
	}
	if _, err := json.Marshal(v); err != nil {
		return nil
	}
	return v
}

// appendDeadLetter atomically appends each row as a single JSON line to the
// dead-letter file. Atomicity is per-line; concurrent batches are serialized
// behind dlMu so two batches' rows don't interleave mid-line. On disk we
// keep this file uncompressed for grep-ability. A file renamed away (by
// fi-dead-letter-replay --rotate, or logrotate without copytruncate) is
// noticed on the next write, which starts a new file at the path.
//
// A row that cannot be encoded (an unsent row of a batch given up on) is
// written with those values as null instead of ending the file write there;
// it is counted in Stats.RowsUnencodable and logged once the write is done
// (or its failure is).
//
// Every span dead-letter write goes through here (rows left out as
// unencodable, an insert given up on, the unsent rest of a batch), so a
// failed write is counted here: once in Stats.DeadLetterWriteFailures, and
// all its rows in Stats.RowsLost.
//
// A failed write is logged (rate-limited, never the rows) and its error
// matches ErrDeadLetterWrite.
func (w *Writer) appendDeadLetter(rows []map[string]any) error {
	converted, err := w.writeDeadLetterTo(&w.dlFile, w.cfg.DeadLetterFile, rows)
	if err != nil {
		atomic.AddUint64(&w.stats.DeadLetterWriteFailures, 1)
		atomic.AddUint64(&w.stats.RowsLost, uint64(len(rows)))
		if ok, suppressed := w.lostLog.allow(w.clock()); ok {
			w.logger().Warn("tdbwriter: dead-letter write failed; rows lost",
				"event", "tdbwriter_dead_letter_write_failed", "table", w.cfg.Table, "rows", len(rows), "suppressed", suppressed, "err", err)
		}
		err = deadLetterWriteError{err}
	}
	for _, u := range converted {
		if err != nil {
			w.logUnencodable(w.cfg.Table, u.row, u.columns, "unsent row could not be dead-lettered", err)
		} else {
			w.logUnencodable(w.cfg.Table, u.row, u.columns, "unsent row dead-lettered with those values as null", nil)
		}
	}
	return err
}

// ErrDeadLetterWrite matches (errors.Is) an error of rows that could not be
// written to the dead-letter file: they were neither inserted nor
// dead-lettered, and are counted in Stats.RowsLost.
var ErrDeadLetterWrite = errors.New("tdbwriter: dead-letter write failed")

// deadLetterWriteError marks a failed dead-letter write as ErrDeadLetterWrite
// and keeps its text and cause.
type deadLetterWriteError struct{ err error }

func (e deadLetterWriteError) Error() string        { return e.err.Error() }
func (e deadLetterWriteError) Unwrap() error        { return e.err }
func (e deadLetterWriteError) Is(target error) bool { return target == ErrDeadLetterWrite }

// writeDeadLetterTo appends rows to the file at path, kept open in *file
// (guarded by dlMu), and returns those it wrote with values replaced by null.
func (w *Writer) writeDeadLetterTo(file **os.File, path string, rows []map[string]any) (converted []unencodableRow, err error) {
	w.dlMu.Lock()
	defer w.dlMu.Unlock()

	if *file != nil && movedFrom(*file, path) {
		// The file was renamed away (a replay snapshot) or replaced: append to
		// a new file at path. Every write was synced, so nothing is pending.
		(*file).Close()
		*file = nil
	}
	if *file == nil {
		// Never follow a symlink in place of the file name, as at startup, and
		// never block on a FIFO planted there: only a regular file is used.
		f, err := os.OpenFile(path,
			os.O_APPEND|os.O_CREATE|os.O_WRONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK, 0o600)
		if err != nil {
			return nil, err
		}
		if info, err := f.Stat(); err != nil || !info.Mode().IsRegular() {
			f.Close()
			return nil, errors.New("tdbwriter: dead-letter path is not a regular file")
		}
		// OpenFile's mode applies only on creation. Restrict the open file
		// before appending, including when it was created by an older writer.
		// A foreign owner, a multiply-linked file, or a non-regular file is an
		// unsafe sink. Close it and refuse the write. In particular, never let
		// a privileged collector append payloads to an inode that this check
		// refused to secure.
		if err := restrictOwnedMode(int(f.Fd()), unix.S_IFREG, 0o600); err != nil {
			f.Close()
			return nil, fmt.Errorf("tdbwriter: dead-letter file failed ownership/mode validation: %w", err)
		}
		*file = f
	} else if err := restrictOwnedMode(int((*file).Fd()), unix.S_IFREG, 0o600); err != nil {
		// The inode can become unsafe after it was opened, for example when a
		// hard link is added or ownership changes. Revalidate the descriptor
		// before every append and discard it on failure.
		(*file).Close()
		*file = nil
		return nil, fmt.Errorf("tdbwriter: dead-letter file failed ownership/mode validation: %w", err)
	}

	for i, r := range rows {
		// One line per row, as json.Encoder writes it.
		b, err := json.Marshal(r)
		if err != nil {
			u := newUnencodableRow(r, i)
			if b, err = json.Marshal(u.safe); err != nil {
				return converted, err
			}
			atomic.AddUint64(&w.stats.RowsUnencodable, 1)
			converted = append(converted, u)
		}
		if _, err := (*file).Write(append(b, '\n')); err != nil {
			return converted, err
		}
	}
	// Sync the dead-letter before reporting the upstream error. A crash before
	// this completes can lose these rows; this is not a durable pre-ack queue
	// and does not provide automatic replay or an exactly-once guarantee.
	return converted, (*file).Sync()
}

// movedFrom reports whether path no longer names the open file f, without
// following a symlink at path. A file that cannot be stat'ed is kept: its
// write fails and is reported as before.
func movedFrom(f *os.File, path string) bool {
	open, err := f.Stat()
	if err != nil {
		return false
	}
	at, err := os.Lstat(path)
	return err != nil || !os.SameFile(open, at)
}

func (w *Writer) closeDeadLetters() error {
	w.dlMu.Lock()
	defer w.dlMu.Unlock()
	var err error
	for _, dl := range []**os.File{&w.dlFile, &w.curatedDL} {
		if *dl != nil {
			if cerr := (*dl).Close(); err == nil {
				err = cerr
			}
			*dl = nil
		}
	}
	return err
}
