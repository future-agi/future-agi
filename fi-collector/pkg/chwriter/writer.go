// Package chwriter inserts batched rows into ClickHouse 25.3 over the HTTP
// interface using JSONEachRow. Native protocol would be marginally faster on
// throughput but we deliberately use HTTP because:
//   - clickhouse-go/v2's native driver requires per-row reflection that's
//     expensive on the hot path at 100K spans/sec;
//   - HTTP failures are trivially observable and replayable;
//   - the `attributes_extra` typed-JSON column round-trips faithfully only
//     via HTTP JSONEachRow — the native protocol's typed-JSON encoder is
//     still considered experimental in 25.3.
//
// Reliability guarantees:
//   - Each batch is retried up to `MaxRetries` with exponential backoff +
//     jitter. Non-retryable HTTP statuses (4xx other than 429) skip retries,
//     and so does a refusal of a block with too many partitions.
//     An unconfirmed HTTP 200 also skips retries: the canonical insert may
//     already have committed. Reconcile the source before any replay; do not
//     hand off observations merely because the response status was 200.
//   - Any batch that exhausts retries is appended verbatim to a local
//     dead-letter file (one JSONEachRow line per row) so the operator can
//     replay it later via `clickhouse-client --database <db>
//     --input_format_skip_unknown_fields=1 --input_format_null_as_default=1
//     --type_json_skip_duplicated_paths=1
//     -q "INSERT INTO spans FORMAT JSONEachRow" < dead_letter.jsonl`, with
//     <db> the writer's Config.Database (the README's "Replaying the
//     dead-letter file" section is the source of truth). Prefer the
//     fi-dead-letter-replay command, which skips rows ClickHouse already
//     has; by hand, pass the settings explicitly rather than relying on the
//     server's or profile's defaults (see the next item for why).
//   - A row that cannot be JSON-encoded (a NaN/±Inf float, an unsupported
//     type) is left out of its insert, counted (Stats.RowsUnencodable), and
//     dead-lettered with those values as null (left out of a float map) plus
//     a `_dead_letter_reason` field naming the columns: one dead-letter write
//     per insert for all such rows of it. Each is then logged by trace and
//     span id (rate-limited; Stats.UnencodableLogsSuppressed counts the lines
//     left out). Replaying such a line needs input_format_skip_unknown_fields=1,
//     so ClickHouse skips the reason field instead of refusing the row, and
//     input_format_null_as_default=1, so it stores a column's default for each
//     null instead of refusing it. The other rows of the batch are inserted
//     as usual.
//   - No silent drops. Dead-letter writes are flushed before the error
//     surface back to the caller — at-least-once semantics are violated only
//     if the disk write fails too, which itself is a hard error, counted in
//     Stats.DeadLetterWriteFailures and Stats.RowsLost, and logged.
//   - Curated inserts (InsertBestEffort) retry the same way, within one
//     request timeout, then dead-letter to a sibling "curated_" file whose
//     lines name their table in `_dead_letter_table`.
package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"math"
	"math/rand"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sync/semaphore"
	"golang.org/x/sys/unix"
)

// Config is what the operator supplies via YAML or env. Field tags map to
// the public YAML names we accept; defaults are filled by NewWriter.
type Config struct {
	// URL of the CH HTTP interface, e.g. http://clickhouse:8123
	URL string `yaml:"url"`
	// Optional basic-auth credentials. Empty disables.
	Username string `yaml:"username"`
	Password string `yaml:"password"`
	// Optional authentication mode ("password" [default] or "token") and path to
	// a mounted token file re-read on each request so secret rotations apply
	// without restarting the collector.
	AuthMode  string `yaml:"auth_mode"`
	TokenFile string `yaml:"token_file"`
	// Optional PEM CA bundle for private-CA HTTPS ClickHouse endpoints (TLS
	// verification and hostname checks stay enabled). Plain http to an external
	// host is logged as a warning at startup unless AllowInsecureHTTP is set.
	CACertFile        string `yaml:"ca_cert_file"`
	AllowInsecureHTTP bool   `yaml:"allow_insecure_http"`
	// Database + table. The exporter pins the table because schema is owned
	// by the migration runner — runtime config can't change shape.
	Database string `yaml:"database"`
	Table    string `yaml:"table"`
	// Retry / timeout policy.
	MaxRetries     int           `yaml:"max_retries"`
	InitialBackoff time.Duration `yaml:"initial_backoff"`
	MaxBackoff     time.Duration `yaml:"max_backoff"`
	RequestTimeout time.Duration `yaml:"request_timeout"`
	DeadLetterFile string        `yaml:"dead_letter_file"`
	// CH async_insert flag exposed for ops experimentation. We default off
	// because our own batching is the primary backpressure mechanism — see
	// PLAN_V2_NO_CDC.md §3.4. Operators can flip on for emergency relief.
	AsyncInsert bool `yaml:"async_insert"`
	// Logger receives startup permission warnings and write diagnostics. Nil uses slog.Default().
	Logger *slog.Logger `yaml:"-"`
}

// Stats tracks lifetime numbers a sidecar metrics exporter can scrape. We
// keep this on the Writer so the collector main can hook /debug/metrics.
//
// The Batches*/Rows* counters cover the PINNED span path (Insert). The
// Curated* counters cover the SEPARATE best-effort curated-dimension path
// (InsertBestEffort) — kept distinct so span health (/healthz) is NOT a
// function of curated-RMT outcomes and a curated outage can't trip the span
// dead-letter alarm.
type Stats struct {
	BatchesInserted  uint64
	RowsInserted     uint64
	BatchesRetried   uint64
	RowsDeadLettered uint64
	BatchesFailed    uint64
	// RowsUnencodable counts span rows that could not be JSON-encoded. Each
	// is left out of its insert and dead-lettered with the values that could
	// not be encoded as null; one dead-lettered that way is in
	// RowsDeadLettered too. It does not add to BatchesFailed.
	RowsUnencodable uint64
	// DeadLetterWriteFailures counts span dead-letter writes that failed (the
	// file could not be opened, written or synced): one per write, which may
	// hold many rows.
	DeadLetterWriteFailures uint64
	// RowsLost counts span rows that were neither confirmed inserted nor
	// durably dead-lettered: every row of a failed dead-letter write. It can
	// overcount: rows of an unconfirmed HTTP 200 may have been stored, and a
	// write that failed part-way (or at its sync) may have left some lines in
	// the file.
	RowsLost uint64
	// RowsAccepted counts span rows the collector acknowledged to a client
	// and parked for this writer (CountAccepted). Rows not drained yet are
	// in none of the other counters.
	RowsAccepted uint64

	// Best-effort curated-dimension path (end_users / trace_sessions).
	CuratedBatchesInserted uint64
	CuratedBatchesFailed   uint64
	// CuratedRowsUnencodable counts curated rows left out of their insert
	// because they could not be JSON-encoded (never dead-lettered).
	CuratedRowsUnencodable uint64
	// CuratedRowsDeadLettered counts curated rows written to the curated
	// dead-letter file; CuratedRowsLost those whose dead-letter write failed.
	CuratedRowsDeadLettered uint64
	CuratedRowsLost         uint64
	// UnencodableLogsSuppressed counts the per-row log lines about
	// unencodable rows (span or curated) left out by the log rate limit. The
	// rows themselves are still counted above.
	UnencodableLogsSuppressed uint64

	// Durable trajectory_items path (Phase 1 content-addressed dedup).
	TrajectoryBatchesInserted uint64
	TrajectoryItemsInserted   uint64
	TrajectoryBatchesFailed   uint64
}

// WriterMetrics is the low-cardinality state used by the collector metrics
// endpoint. It combines the exported failed-batch counter with timing and queue
// observations without changing the health payload or its equality semantics.
type WriterMetrics struct {
	BatchesFailed                 uint64
	QueueDepth                    uint64
	LastBatchFlushDurationSeconds float64
	IngestLagSeconds              float64
}

// Writer is safe to use from multiple goroutines. The HTTP client is
// reused, so the underlying transport pools keep-alive connections.
type Writer struct {
	cfg    Config
	client *http.Client
	url    string // pre-built insert URL incl. query string
	// strictURL is url plus input_format_skip_unknown_fields=0, for batches
	// whose rows carry trajectory pointer columns (InsertOptions.StrictColumns).
	strictURL string
	dlMu      sync.Mutex // serialise dead-letter writes
	dlFile    *os.File   // lazily opened
	stats     Stats
	rng       *rand.Rand
	rngMu     sync.Mutex // rng isn't safe for concurrent use
	// maxInsertBytes, when positive, splits a span batch into inserts of
	// about this many bytes (SetMaxInsertBytes).
	maxInsertBytes int
	// inserts, when set, caps the span inserts in flight across every Insert
	// call, and lets one batch's inserts run at once (SetMaxConcurrentInserts).
	inserts *semaphore.Weighted
	// log receives one line per row that cannot be encoded, and one per
	// failed dead-letter write (SetLogger); nil means slog.Default().
	log *slog.Logger
	// unencodableLog and deadLetterFailLog rate-limit those lines: the
	// first unencodableLogBurst of each unencodableLogInterval are logged.
	unencodableLog    logLimiter
	deadLetterFailLog logLimiter
	// lostLog rate-limits the line about a failed dead-letter write.
	lostLog logLimiter
	// now is the limiters' clock; nil means time.Now (tests set it).
	now func() time.Time
	// curatedDL is the curated dead-letter file, opened on first use and
	// written under dlMu like dlFile.
	curatedDL *os.File
	// deletedCache remembers recently observed tombstoned traces so repeated
	// retries of a deleted trace do not re-query ClickHouse.
	deletedCache deletedTraceCache

	queueMu             sync.Mutex
	queueDepth          uint64
	queueSince          time.Time
	lastFlushNanos      atomic.Uint64
	ingestLagNanos      atomic.Uint64
	healthBatchesFailed atomic.Uint64
	closed              atomic.Bool
	queueMetricSeq      uint64
}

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

func (w *Writer) clock() time.Time {
	if w.now != nil {
		return w.now()
	}
	return time.Now()
}

// SetLogger sets the logger for rows that cannot be JSON-encoded and failed
// dead-letter writes. Call it before the writer is used.
func (w *Writer) SetLogger(l *slog.Logger) { w.log = l }

func (w *Writer) logger() *slog.Logger {
	if w.log != nil {
		return w.log
	}
	return slog.Default()
}

// SetMaxInsertBytes makes Insert send a batch as several inserts of about n
// bytes of JSON each (a single row larger than n is sent on its own), so that
// encoding a batch holds one insert's body at a time rather than the whole
// batch's. 0, the default, sends each batch as one insert. Call it before the
// writer is used.
func (w *Writer) SetMaxInsertBytes(n int) { w.maxInsertBytes = max(n, 0) }

// SetMaxConcurrentInserts lets up to n span inserts run at once, across all
// Insert calls: a batch split by SetMaxInsertBytes sends its inserts without
// waiting for the one before, while it encodes the next. Insert still returns
// only when every insert of its batch has ended. Each caller then holds at
// most one body it is encoding, and n bodies are in flight in all. 0 or 1,
// the default, sends one insert at a time per Insert call. Call it before
// the writer is used.
func (w *Writer) SetMaxConcurrentInserts(n int) {
	w.inserts = nil
	if n > 1 {
		w.inserts = semaphore.NewWeighted(int64(n))
	}
}

const defaultDeadLetterFile = "/var/lib/fi-collector/dead_letter.jsonl"

// New constructs a Writer and validates the config. It prepares the dead-letter
// directory and restricts permissions on existing sinks. The sink files are
// created lazily on the first failed batch.
func New(cfg Config) (*Writer, error) {
	if cfg.URL == "" {
		return nil, fmt.Errorf("chwriter: URL is required")
	}
	externalHTTP, err := validateTransportURL(cfg.URL)
	if err != nil {
		return nil, err
	}
	transport, err := buildHTTPTransport(cfg.CACertFile)
	if err != nil {
		return nil, err
	}
	if err := validateAuthConfig(cfg.AuthMode, cfg.TokenFile); err != nil {
		return nil, err
	}
	if cfg.Database == "" {
		cfg.Database = "default"
	}
	if cfg.Table == "" {
		cfg.Table = "spans"
	}
	if cfg.MaxRetries <= 0 {
		cfg.MaxRetries = 5
	}
	if cfg.InitialBackoff <= 0 {
		cfg.InitialBackoff = 100 * time.Millisecond
	}
	if cfg.MaxBackoff <= 0 {
		cfg.MaxBackoff = 10 * time.Second
	}
	if cfg.RequestTimeout <= 0 {
		cfg.RequestTimeout = 30 * time.Second
	}
	if cfg.DeadLetterFile == "" {
		cfg.DeadLetterFile = defaultDeadLetterFile
	}
	// Startup opens the parent and basename separately; append opens the full
	// path. Never clean a configured path across a possible symlink: reject
	// any path filepath.Clean would change. Leading "./" segments name the
	// working directory itself, so dropping them crosses no link. A trimmed
	// path that starts with a separator had a repeated one (".//x"). A bare
	// "." names a directory, not a file, whether configured or left by
	// trimming ("./.").
	p := cfg.DeadLetterFile
	for dot := "." + string(filepath.Separator); strings.HasPrefix(p, dot); {
		p = p[len(dot):]
	}
	trimmedBad := p != cfg.DeadLetterFile && strings.HasPrefix(p, string(filepath.Separator))
	if filepath.Clean(p) != p || p == "." || p == ".." || strings.HasPrefix(p, ".."+string(filepath.Separator)) || trimmedBad {
		return nil, errors.New("chwriter: dead_letter_file must be a clean path (no '.' or '..' components, repeated or trailing separators)")
	}
	cfg.DeadLetterFile = p
	if err := os.MkdirAll(filepath.Dir(cfg.DeadLetterFile), 0o700); err != nil {
		return nil, fmt.Errorf("chwriter: prepare dead-letter dir: %w", err)
	}

	// Pre-build the insert URL so the hot path doesn't string-concat per
	// batch. We always use JSONEachRow.
	q := fmt.Sprintf("?database=%s&query=%s",
		urlEscape(cfg.Database),
		urlEscape(fmt.Sprintf("INSERT INTO %s FORMAT JSONEachRow", cfg.Table)))
	if cfg.AsyncInsert {
		q += "&async_insert=1&wait_for_async_insert=0"
	} else {
		q += "&async_insert=0"
	}
	// One insert holds rows of many organizations. Without this setting,
	// ClickHouse refuses all of them when one row repeats a path in a JSON
	// column (resource_attrs); with it, the first value is stored.
	q += "&type_json_skip_duplicated_paths=1"

	w := &Writer{
		cfg:       cfg,
		log:       cfg.Logger,
		client:    &http.Client{Timeout: cfg.RequestTimeout, Transport: transport},
		url:       cfg.URL + q,
		strictURL: cfg.URL + q + "&input_format_skip_unknown_fields=0",
		rng:       rand.New(rand.NewSource(time.Now().UnixNano())),
	}
	if externalHTTP && !cfg.AllowInsecureHTTP {
		w.logger().Warn("chwriter: ClickHouse is an external host and its URL is plain http, so rows and the password travel unencrypted; " +
			"use https, or set allow_insecure_http or FI_CH_ALLOW_INSECURE_HTTP=true to accept this")
	}
	w.restrictDeadLetterModes()
	return w, nil
}

// New directories are created private. On upgrade, only the collector's
// default directory has its mode tightened: a configured parent may be
// shared even when owned by the collector user. In either directory, restrict
// the two named sinks without following symlinks or creating files early.
func (w *Writer) restrictDeadLetterModes() {
	dir := filepath.Dir(w.cfg.DeadLetterFile)
	dfd, err := unix.Open(dir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		w.logger().Warn("chwriter: could not open dead-letter directory to restrict permissions")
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
			w.logger().Warn("chwriter: could not restrict existing dead-letter file permissions")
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
		w.logger().Warn("chwriter: could not restrict dead-letter directory permissions")
		return
	}
	level, msg := deadLetterDirModeLevel(st, os.Geteuid())
	w.logger().Log(context.Background(), level, msg,
		"event", "chwriter_dead_letter_dir_mode", "owner_uid", st.Uid, "mode", fmt.Sprintf("%04o", st.Mode&0o7777))
}

// deadLetterDirModeLevel is the level and message logDeadLetterDirMode uses
// for a directory with stat st, seen by a collector running as euid.
func deadLetterDirModeLevel(st unix.Stat_t, euid int) (slog.Level, string) {
	if int(st.Uid) != euid && uint32(st.Mode)&unix.S_IFMT == unix.S_IFDIR && st.Mode&0o002 == 0 {
		return slog.LevelInfo, "chwriter: dead-letter directory is owned by another user (a volume mount root?); its mode is left as is, dead-letter files stay 0600"
	}
	return slog.LevelWarn, "chwriter: could not restrict dead-letter directory permissions"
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

// Insert serialises `rows` to JSONEachRow request bodies (one, or several of
// about SetMaxInsertBytes bytes and at most maxPartitionsPerInsert start_time
// days each) and POSTs each with retry/backoff into the writer's PINNED table
// (cfg.Table — `spans`). Returns nil only when every
// insert got a complete, exception-free HTTP 200 response. Explicit
// AsyncInsert still means acceptance, not commit confirmation. An insert that
// fails dead-letters its own rows; Insert then returns an error, including
// for ambiguous inserts needing reconciliation, after sending the rest. A row
// that cannot be JSON-encoded is left out of its insert and dead-lettered
// with those values as null (Stats.RowsUnencodable); the rest are sent, and
// Insert returns an error naming the row's position.
//
// Caller owns `rows`. We do NOT mutate the slice; row maps are also not
// mutated. Returning quickly on transient CH outages with successful
// dead-letter is preferable to blocking the receiver loop indefinitely.
func (w *Writer) Insert(ctx context.Context, rows []map[string]any) error {
	// Hot path: use the pre-built URL (no per-batch string-concat).
	return w.insert(ctx, w.url, rows, nil, nil, nil)
}

// InsertConfirmed has Insert's retry/dead-letter semantics, and additionally
// reports the exact input positions whose chunks completed synchronously with
// an exception-free response. Failed, unsent, ambiguous and async-accepted rows
// are false. An error does not invalidate confirmed sibling chunks. The slice
// is complete only on return, after all started inserts have finished; callers
// must retain their row leases through any sidecar handoff that follows.
func (w *Writer) InsertConfirmed(ctx context.Context, rows []map[string]any) ([]bool, error) {
	confirmed, _, err := w.InsertConfirmedWith(ctx, rows, InsertOptions{})
	return confirmed, err
}

// InsertOptions changes how InsertConfirmedWith sends a span batch. The zero
// value is InsertConfirmed: the pre-built URL, byte for byte.
type InsertOptions struct {
	// StrictColumns adds input_format_skip_unknown_fields=0, so ClickHouse
	// refuses a row whose keys name a column the table does not have instead
	// of dropping the key. Used for batches holding trajectory pointer rows:
	// a dropped pointer column would store a preview as the whole payload.
	StrictColumns bool
	// HoldSchemaRefusals keeps rows ClickHouse refused because of the
	// table's columns (IsSchemaMismatch) out of the dead-letter file: the
	// refused insert's rows, and the batch's rows not sent yet, are reported
	// as held instead, for the caller to rewrite and send again (with
	// InsertConfirmed, which dead-letters them if that fails too). Any other
	// failure is dead-lettered as usual, and a row left out as unencodable
	// is dead-lettered, never held.
	HoldSchemaRefusals bool
	// DeadLetterRow, when set, gives the form each row is written to the
	// dead-letter file in, instead of the row itself. It must not change its
	// argument and may be called from concurrent inserts. The spans drain
	// uses it so the file holds self-contained inline rows.
	DeadLetterRow func(map[string]any) map[string]any
}

// InsertConfirmedWith is InsertConfirmed with options. held is nil unless
// opts.HoldSchemaRefusals; then it marks the positions that were neither
// stored nor dead-lettered, and err carries the refusal.
func (w *Writer) InsertConfirmedWith(ctx context.Context, rows []map[string]any, opts InsertOptions) (confirmed, held []bool, err error) {
	confirmed = make([]bool, len(rows))
	target := w.url
	if opts.StrictColumns {
		target = w.strictURL
	}
	if opts.HoldSchemaRefusals {
		held = make([]bool, len(rows))
	}
	err = w.insert(ctx, target, rows, confirmed, held, opts.DeadLetterRow)
	return confirmed, held, err
}

// isSkipped reports whether position i of the batch was left out of its
// insert as unencodable. skip is indexed by position in the batch, made once
// per batch when its first such row is found (nil until then), so a lookup is
// O(1) whatever the number of rows left out.
func isSkipped(skip []bool, i int) bool {
	return i < len(skip) && skip[i]
}

// markSkipped records position i of a batch of n rows as left out of its
// insert as unencodable, making skip on the batch's first such row.
func markSkipped(skip []bool, i, n int) []bool {
	if skip == nil {
		skip = make([]bool, n)
	}
	skip[i] = true
	return skip
}

// markHeld marks rows [start, end) as held, except the positions marked in
// skip (rows left out as unencodable, already dead-lettered); a nil held
// marks nothing.
func markHeld(held []bool, start, end int, skip []bool) {
	for i := start; i < end && i < len(held); i++ {
		if !isSkipped(skip, i) {
			held[i] = true
		}
	}
}

// confirm marks disjoint chunk positions, except the positions marked in skip
// (rows left out of the insert as unencodable). Concurrent chunks never share
// a position, and insertConcurrently waits before publishing the result.
func (w *Writer) confirm(confirmed []bool, start, end int, skip []bool) {
	if confirmed == nil || w.cfg.AsyncInsert {
		return
	}
	for i := start; i < end; i++ {
		if !isSkipped(skip, i) {
			confirmed[i] = true
		}
	}
}

// keptRows is rows[start:end] without the positions marked in skip, of which
// there are nskip in [start, end). Without any it is the subslice itself, no
// copy.
func keptRows(rows []map[string]any, start, end int, skip []bool, nskip int) []map[string]any {
	if nskip == 0 {
		return rows[start:end]
	}
	out := make([]map[string]any, 0, end-start-nskip)
	for i := start; i < end; i++ {
		if !isSkipped(skip, i) {
			out = append(out, rows[i])
		}
	}
	return out
}

// InsertBestEffort inserts `rows` into a NON-pinned curated table
// (`end_users` / `trace_sessions` / `traces`). It retries like InsertTable
// (transport errors, 429 and 5xx; not a refused body or an unconfirmed
// 200), all attempts within one request timeout, so an outage delays a drain no
// longer than one request would. Each attempt gets at most a third of it (a
// half with MaxRetries 1), so a timed-out attempt leaves time for another. Rows
// that touch more partitions than one insert may hold (InsertBlocks) go out as
// several inserts, which share that one request timeout. Rows it could not
// insert are dead-lettered to the curated dead-letter file (deadLetterCurated),
// never the spans one: a spans replay must not read them. Only Curated* counters move, so /healthz stays
// span-only. A row that cannot be encoded is left out and not dead-lettered.
func (w *Writer) InsertBestEffort(ctx context.Context, table string, rows []map[string]any) error {
	if len(rows) == 0 {
		return nil
	}
	budget, cancel := context.WithTimeout(ctx, w.cfg.RequestTimeout)
	defer cancel()
	blocks := InsertBlocks(table, rows)
	if blocks == nil {
		return w.insertCurated(budget, table, rows)
	}
	var errs error
	for _, block := range blocks {
		errs = errors.Join(errs, w.insertCurated(budget, table, pick(rows, block)))
	}
	return errs
}

// insertCurated is one insert of InsertBestEffort; budget bounds all its
// attempts.
func (w *Writer) insertCurated(budget context.Context, table string, rows []map[string]any) error {
	// A row that cannot be encoded is left out and the others are sent.
	body, skipped := encodeBatch(rows)
	var skipErr error
	var skip []bool
	if len(skipped) > 0 {
		atomic.AddUint64(&w.stats.CuratedRowsUnencodable, uint64(len(skipped)))
		for _, i := range skipped {
			skip = markSkipped(skip, i, len(rows))
			w.logUnencodable(table, rows[i], unencodableColumns(rows[i]), "curated row left out of the insert", nil)
		}
		skipErr = fmt.Errorf("chwriter: curated insert into %s: %d rows could not be encoded and were left out", table, len(skipped))
	}
	if len(body) == 0 {
		atomic.AddUint64(&w.stats.CuratedBatchesFailed, 1)
		return skipErr
	}
	opts := TableInsertOptions{AttemptTimeout: w.cfg.RequestTimeout / time.Duration(min(w.cfg.MaxRetries+1, 3))}
	err := w.insertTableChunk(budget, table, w.insertURL(table), body, opts)
	if err == nil {
		atomic.AddUint64(&w.stats.CuratedBatchesInserted, 1)
		return skipErr
	}
	atomic.AddUint64(&w.stats.CuratedBatchesFailed, 1)
	return joinDropped(w.deadLetterCurated(table, keptRows(rows, 0, len(rows), skip, len(skipped)), err), skipErr)
}

// deadLetterTableKey names, on each curated dead-letter line, the table the
// row goes back into; a replay sets input_format_skip_unknown_fields=1.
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
	if _, err := w.writeDeadLetterTo(&w.curatedDL, w.curatedDeadLetterFile(), lines, nil); err != nil {
		atomic.AddUint64(&w.stats.CuratedRowsLost, uint64(len(rows)))
		return fmt.Errorf("chwriter: curated insert into %s failed and %d rows were lost: %w (insert: %w)", table, len(rows), deadLetterWriteError{err}, cause)
	}
	atomic.AddUint64(&w.stats.CuratedRowsDeadLettered, uint64(len(rows)))
	return fmt.Errorf("chwriter: curated insert into %s failed; %d rows dead-lettered: %w", table, len(rows), cause)
}

// InsertTable inserts `rows` durably (chunked by maxInsertBytes, with full
// retry/backoff) into an arbitrary non-pinned table such as `trajectory_items`.
//
// Unlike Insert(), failed chunks do NOT write into the spans dead-letter file
// (whose replay command is `INSERT INTO spans`). Instead, InsertTable returns
// an error immediately so the caller (`drainNow`) can atomically fall back to
// writing the dependent spans inline (`payload_encoding = 'inline'`) with zero
// data loss.
func (w *Writer) InsertTable(ctx context.Context, table string, rows []map[string]any) error {
	return w.InsertTableWith(ctx, table, rows, TableInsertOptions{})
}

// TableInsertOptions changes InsertTableWith's request settings and retry
// budget. The zero value is InsertTable.
type TableInsertOptions struct {
	// Settings are extra ClickHouse settings added to the insert URL (for
	// trajectory_items: insert_quorum, insert_quorum_timeout,
	// distributed_foreground_insert).
	Settings url.Values
	// MaxAttempts caps the attempts of each chunk (0: MaxRetries + 1).
	MaxAttempts int
	// AttemptTimeout bounds each attempt (0: the writer's request timeout).
	AttemptTimeout time.Duration
}

// InsertTableWith is InsertTable with options.
func (w *Writer) InsertTableWith(ctx context.Context, table string, rows []map[string]any, opts TableInsertOptions) error {
	if len(rows) == 0 {
		return nil
	}
	// Item-first durability contract: trajectory_items MUST commit synchronously
	// before dependent spans reference their hashes, even if AsyncInsert is enabled
	// on the hot spans writer.
	insertURL := w.insertSyncURL(table)
	if len(opts.Settings) > 0 {
		insertURL += "&" + opts.Settings.Encode()
	}
	limit := w.maxInsertBytes
	size := len(rows) * 512
	if limit > 0 {
		size = min(size, limit+limit/8)
	}
	var buf bytes.Buffer
	buf.Grow(size)
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	start := 0
	for i, r := range rows {
		if err := enc.Encode(r); err != nil {
			atomic.AddUint64(&w.stats.TrajectoryBatchesFailed, 1)
			return fmt.Errorf("chwriter: %s encode row %d: %w", table, i, err)
		}
		if i == len(rows)-1 || (limit > 0 && buf.Len() >= limit) {
			chunkLen := i - start + 1
			if err := w.insertTableChunk(ctx, table, insertURL, buf.Bytes(), opts); err != nil {
				atomic.AddUint64(&w.stats.TrajectoryBatchesFailed, 1)
				return err
			}
			atomic.AddUint64(&w.stats.TrajectoryBatchesInserted, 1)
			atomic.AddUint64(&w.stats.TrajectoryItemsInserted, uint64(chunkLen))
			buf = bytes.Buffer{}
			if i < len(rows)-1 {
				buf.Grow(size)
			}
			start = i + 1
		}
	}
	return nil
}

// insertTableChunk POSTs one body with retry/backoff (transport errors, 429,
// 5xx) and stops at once on a refused body (bodyRefused) or an unconfirmed
// 200. When ctx ends during a backoff, the error joins the last attempt's
// error with ctx's, so a ClickHouse status is not lost. The caller counts the
// outcome.
func (w *Writer) insertTableChunk(ctx context.Context, table, insertURL string, body []byte, opts TableInsertOptions) error {
	attempts := opts.MaxAttempts
	if attempts <= 0 {
		attempts = w.cfg.MaxRetries + 1
	}
	var lastErr error
	for attempt := 0; attempt < attempts; attempt++ {
		if attempt > 0 {
			if err := w.sleepBackoff(ctx, attempt); err != nil {
				lastErr = errors.Join(lastErr, err)
				break
			}
		}
		attemptCtx, cancel := ctx, context.CancelFunc(func() {})
		if opts.AttemptTimeout > 0 {
			attemptCtx, cancel = context.WithTimeout(ctx, opts.AttemptTimeout)
		}
		status, err := w.doRequest(attemptCtx, insertURL, body)
		cancel()
		if err == nil && status == http.StatusOK {
			return nil
		}
		lastErr = err
		if status == http.StatusOK {
			lastErr = fmt.Errorf("chwriter: %s insert not confirmed: %w", table, err)
			break
		}
		if bodyRefused(status, err) {
			lastErr = fmt.Errorf("chwriter: %s non-retryable status %d: %w", table, status, err)
			break
		}
	}
	if lastErr == nil {
		lastErr = fmt.Errorf("chwriter: %s insert failed", table)
	}
	return lastErr
}

// insert is the body behind Insert (the pinned span hot path): encode →
// POST with retry/backoff → dead-letter on exhaustion, one chunk of about
// maxInsertBytes at a time. `url` selects the target table. The curated path
// (InsertBestEffort) has its own retry budget and dead-letter file. A non-nil
// held holds schema refusals (InsertOptions.HoldSchemaRefusals). A non-nil dl
// gives the form each dead-lettered row is written in.
//
// A batch whose rows touch more start_time days than one insert may hold is
// sent grouped into blocks of days, no insert spanning two blocks. confirmed
// and held are always by the caller's positions.
func (w *Writer) insert(ctx context.Context, url string, rows []map[string]any, confirmed, held []bool, dl func(map[string]any) map[string]any) error {
	if len(rows) == 0 {
		return nil
	}
	started := w.clock()
	defer func() {
		d := w.clock().Sub(started)
		if d < 0 {
			d = 0
		}
		w.lastFlushNanos.Store(uint64(d))
	}()
	send := w.insertSequentially
	if w.inserts != nil {
		send = w.insertConcurrently
	}
	blocks := spanPartition.blocks(rows)
	if blocks == nil {
		return send(ctx, url, rows, batchOrder{}, confirmed, held, dl)
	}
	order := newBatchOrder(blocks, len(rows))
	// send marks positions in the order sent. It returns once every insert it
	// started has ended, so the marks are final when they are copied back.
	var sentConfirmed, sentHeld []bool
	if confirmed != nil {
		sentConfirmed = make([]bool, len(rows))
	}
	if held != nil {
		sentHeld = make([]bool, len(rows))
	}
	err := send(ctx, url, pick(rows, order.at), order, sentConfirmed, sentHeld, dl)
	order.restore(confirmed, sentConfirmed)
	order.restore(held, sentHeld)
	return err
}

// insertSequentially sends the inserts of a batch one after another. rows,
// confirmed and held are in the order sent; order ends inserts at its blocks
// and maps positions back to the caller's for errors.
func (w *Writer) insertSequentially(ctx context.Context, url string, rows []map[string]any, order batchOrder, confirmed, held []bool, dl func(map[string]any) map[string]any) error {
	limit := w.maxInsertBytes
	// Estimate ~512 B/row so we avoid 5+ buffer-grow re-allocs; with chunks,
	// a chunk's worth.
	size := len(rows) * 512
	if limit > 0 {
		size = min(size, limit+limit/8)
	}
	var buf bytes.Buffer
	buf.Grow(size)
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false) // CH treats &, <, > as plain text; escaping bloats
	// firstErr is the first insert's failure, and the first later one whose
	// rows were lost (keepInsertError); dropErr collects the rows left
	// out as unencodable (Encode writes nothing to buf on error), skip marks
	// their positions in the batch (made on the first), nskip counts them in
	// the current insert, and excluded holds the rows themselves until the
	// insert's one dead-letter write.
	var firstErr, dropErr error
	var skip []bool
	nskip := 0
	var excluded []unencodableRow
	start := 0
	for i, r := range rows {
		if err := enc.Encode(r); err != nil {
			skip = markSkipped(skip, i, len(rows))
			nskip++
			excluded = append(excluded, newUnencodableRow(r, order.position(i)))
		}
		if i < len(rows)-1 && !order.endsBlock(i) && (limit <= 0 || buf.Len() < limit) {
			continue
		}
		// The insert's rows are encoded: dead-letter its unencodable ones in
		// one write before it is sent (or the batch stops).
		if len(excluded) > 0 {
			dropErr = errors.Join(dropErr, w.excludeUnencodable(excluded, dl))
			excluded = nil
		}
		if buf.Len() == 0 {
			// Every row of this insert was left out: nothing to send.
			start, nskip = i+1, 0
			continue
		}
		unavailable, refused, err := w.insertChunk(ctx, url, buf.Bytes(), keptRows(rows, start, i+1, skip, nskip), held != nil, dl)
		if err == nil {
			w.confirm(confirmed, start, i+1, skip)
		}
		firstErr = keepInsertError(firstErr, err)
		if refused {
			// The table refused this insert's columns: every later
			// insert of the batch would be refused too. Hold the rest
			// unsent for the caller.
			markHeld(held, start, len(rows), skip)
			return joinDropped(firstErr, dropErr)
		}
		if unavailable && i < len(rows)-1 {
			// ClickHouse did not take this insert after every retry
			// (or the drain was cancelled): each remaining insert
			// would wait as long. Dead-letter the rest of the batch
			// now, so the drain ends and its rows' memory is freed.
			return errors.Join(firstErr, dropErr, w.deadLetterUnsent(rows[i+1:], dl))
		}
		// A new buffer, not Reset: when ClickHouse answers before it has
		// read a whole body, the HTTP transport may still be reading
		// that body after Do returns.
		buf = bytes.Buffer{}
		if i < len(rows)-1 {
			buf.Grow(size)
		}
		start, nskip = i+1, 0
	}
	return joinDropped(firstErr, dropErr)
}

// insertConcurrently is insertSequentially with SetMaxConcurrentInserts: each
// insert of the batch is sent as soon as it is encoded and a slot is free,
// while the next is encoded. As there, once an insert gives up because
// ClickHouse is unavailable, the rows not sent yet are dead-lettered at once;
// inserts already in flight finish on their own (each dead-letters its own rows
// if it fails). Once an insert is refused because of the table's columns (with a
// non-nil held), the rows not sent yet are held instead. It returns only
// when every insert it started has ended.
func (w *Writer) insertConcurrently(ctx context.Context, url string, rows []map[string]any, order batchOrder, confirmed, held []bool, dl func(map[string]any) map[string]any) error {
	limit := w.maxInsertBytes
	size := len(rows) * 512
	if limit > 0 {
		size = min(size, limit+limit/8)
	}
	var (
		wg          sync.WaitGroup
		mu          sync.Mutex
		firstErr    error
		unavailable atomic.Bool
		refused     atomic.Bool
	)
	fail := func(err error) {
		mu.Lock()
		defer mu.Unlock()
		firstErr = keepInsertError(firstErr, err)
	}
	defer wg.Wait()
	var buf bytes.Buffer
	buf.Grow(size)
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	// As in insertSequentially: dropErr collects the rows left out as
	// unencodable, skip marks their positions in the batch (made on the first), nskip counts
	// them in the current insert, and excluded holds the rows until the
	// insert's one dead-letter write. Only this goroutine writes them. Each
	// insert's goroutine gets its own copy of the skip slice header, taken
	// when it starts, and reads only its own positions, which this goroutine
	// has stopped writing by then.
	var dropErr error
	var skip []bool
	nskip := 0
	var excluded []unencodableRow
	start := 0
	for i, r := range rows {
		if err := enc.Encode(r); err != nil {
			skip = markSkipped(skip, i, len(rows))
			nskip++
			excluded = append(excluded, newUnencodableRow(r, order.position(i)))
		}
		if i < len(rows)-1 && !order.endsBlock(i) && (limit <= 0 || buf.Len() < limit) {
			continue
		}
		if len(excluded) > 0 {
			dropErr = errors.Join(dropErr, w.excludeUnencodable(excluded, dl))
			excluded = nil
		}
		if buf.Len() == 0 {
			// Every row of this insert was left out: nothing to send.
			start, nskip = i+1, 0
			continue
		}
		part := keptRows(rows, start, i+1, skip, nskip)
		stop := refused.Load() || unavailable.Load() || w.inserts.Acquire(ctx, 1) != nil
		if !stop && refused.Load() {
			// Refused while this insert waited for a slot.
			w.inserts.Release(1)
			stop = true
		}
		if stop {
			wg.Wait()
			mu.Lock()
			defer mu.Unlock()
			if refused.Load() && !unavailable.Load() {
				// An earlier insert of the batch was refused because of
				// the table's columns: hold what is left for the caller.
				markHeld(held, start, len(rows), skip)
				return joinDropped(firstErr, dropErr)
			}
			// ClickHouse did not take an earlier insert of the batch after
			// every retry, or the drain was cancelled: dead-letter what is
			// left, this insert's rows included, so the drain ends. Rows
			// already left out as unencodable are dead-lettered already.
			rest := rows[start:]
			if nskip > 0 {
				rest = append(part[:len(part):len(part)], rows[i+1:]...)
			}
			return errors.Join(firstErr, dropErr, w.deadLetterUnsent(rest, dl))
		}
		body := buf.Bytes()
		first, end, partSkip := start, i+1, skip
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer w.inserts.Release(1)
			gaveUp, wasRefused, err := w.insertChunk(ctx, url, body, part, held != nil, dl)
			if err != nil {
				fail(err)
			} else {
				w.confirm(confirmed, first, end, partSkip)
			}
			if wasRefused {
				markHeld(held, first, end, partSkip)
				refused.Store(true)
			}
			if gaveUp {
				unavailable.Store(true)
			}
		}()
		// A new buffer: the one just sent is in flight.
		buf = bytes.Buffer{}
		if i < len(rows)-1 {
			buf.Grow(size)
		}
		start, nskip = i+1, 0
	}
	wg.Wait()
	mu.Lock()
	defer mu.Unlock()
	return joinDropped(firstErr, dropErr)
}

// joinDropped adds the errors of rows left out as unencodable to an insert
// error. Without any it returns err itself, as before such rows existed.
func joinDropped(err, dropped error) error {
	if dropped == nil {
		return err
	}
	return errors.Join(err, dropped)
}

// keepInsertError adds err, the failure of one insert of a batch, to kept,
// the batch's: it keeps the first failure, and the first later one whose
// rows were lost (ErrDeadLetterWrite), so the batch's error still reports
// the loss. At most two errors are kept.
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

// deadLetterUnsent dead-letters rows that were never sent.
func (w *Writer) deadLetterUnsent(rows []map[string]any, dl func(map[string]any) map[string]any) error {
	atomic.AddUint64(&w.stats.BatchesFailed, 1)
	if err := w.appendDeadLetter(rows, dl); err != nil {
		return fmt.Errorf("chwriter: dead-letter write failed for %d unsent rows: %w", len(rows), err)
	}
	w.healthBatchesFailed.Add(1)
	atomic.AddUint64(&w.stats.RowsDeadLettered, uint64(len(rows)))
	return fmt.Errorf("chwriter: %d rows dead-lettered unsent: an earlier insert of the batch could not reach ClickHouse", len(rows))
}

// deadLetterReasonKey is the field a dead-letter line gets when values of
// its row could not be JSON-encoded and were written as null. It is not a
// spans column: a replay must set input_format_skip_unknown_fields=1 to skip
// it, and input_format_null_as_default=1 to store each null as the column's
// default (see the package doc).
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
// positions and columns only. A non-nil dl gives the form each row is written
// in: it is called on the row itself, and its result made encodable.
func (w *Writer) excludeUnencodable(excluded []unencodableRow, dl func(map[string]any) map[string]any) error {
	atomic.AddUint64(&w.stats.RowsUnencodable, uint64(len(excluded)))
	safe := make([]map[string]any, len(excluded))
	for i, u := range excluded {
		safe[i] = u.safe
		if dl != nil {
			safe[i], _ = deadLetterSafe(dl(u.row))
		}
	}
	if err := w.appendDeadLetter(safe, nil); err != nil {
		for _, u := range excluded {
			w.logUnencodable(w.cfg.Table, u.row, u.columns, "span row left out of the insert; its dead-letter write failed", err)
		}
		return fmt.Errorf("chwriter: %s could not be encoded and were left out of the insert; their dead-letter write failed: %w", describeUnencodable(excluded), err)
	}
	atomic.AddUint64(&w.stats.RowsDeadLettered, uint64(len(excluded)))
	for _, u := range excluded {
		w.logUnencodable(w.cfg.Table, u.row, u.columns, "span row left out of the insert and dead-lettered with those values as null", nil)
	}
	return fmt.Errorf("chwriter: %s could not be encoded; left out of the insert and dead-lettered", describeUnencodable(excluded))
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
	limiter, level, event := &w.unencodableLog, slog.LevelWarn, "chwriter_row_unencodable"
	if dlErr != nil {
		limiter, level, event = &w.deadLetterFailLog, slog.LevelError, "chwriter_row_unencodable_dead_letter_failed"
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
	w.logger().Log(context.Background(), level, "chwriter: row cannot be JSON-encoded: "+what, args...)
}

// rowIDs returns the log attributes identifying a row of table: for spans
// its trace and span ids, for the curated tables their own identity keys
// (traces: the row's id is the trace id).
func rowIDs(table string, r map[string]any) []any {
	str := func(k string) string { s, _ := r[k].(string); return s }
	switch table {
	case "end_users":
		return []any{"project_id", str("project_id"), "end_user_id", str("end_user_id")}
	case "trace_sessions":
		return []any{"project_id", str("project_id"), "trace_session_id", str("trace_session_id")}
	case "traces":
		return []any{"project_id", str("project_id"), "trace_id", str("id")}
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
		// A Map(String, Float64) column: leave the non-finite entries out
		// rather than writing a null value inside the map.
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

// insertChunk POSTs one insert body with retry/backoff and dead-letters its
// rows if it cannot be confirmed. unavailable reports that it gave up
// because ClickHouse kept failing (transport errors, 429 or 5xx) or the
// context ended, not because of this body (bodyRefused). With hold, a refusal
// because of the table's columns (IsSchemaMismatch) is not dead-lettered: refused
// reports it and the caller owns the rows.
func (w *Writer) insertChunk(ctx context.Context, url string, body []byte, rows []map[string]any, hold bool, dl func(map[string]any) map[string]any) (unavailable, refused bool, err error) {
	var lastErr error
	attempts := 0
	unavailable = true
	for attempt := 0; attempt <= w.cfg.MaxRetries; attempt++ {
		if attempt > 0 {
			atomic.AddUint64(&w.stats.BatchesRetried, 1)
			if err := w.sleepBackoff(ctx, attempt); err != nil {
				lastErr = err
				break
			}
		}
		attempts++
		status, err := w.doRequest(ctx, url, body)
		if err == nil && status == http.StatusOK {
			atomic.AddUint64(&w.stats.BatchesInserted, 1)
			atomic.AddUint64(&w.stats.RowsInserted, uint64(len(rows)))
			return false, false, nil
		}
		lastErr = err
		if status == http.StatusOK {
			// A late exception or incomplete response does not prove that no
			// rows committed. Preserve the batch, but never add a source replay.
			lastErr = fmt.Errorf("chwriter: insert not confirmed; reconcile canonical source before replay: %w", err)
			unavailable = false
			break
		}
		// 4xx (except 429) is non-retryable — schema or data bug — and so is a
		// block with too many partitions (a 500). Dead-letter
		// immediately so we don't loop on a guaranteed failure.
		if bodyRefused(status, err) {
			if hold && IsSchemaMismatch(err) {
				return false, true, fmt.Errorf("chwriter: %d rows refused by the table's columns, held for the caller: %w", len(rows), err)
			}
			lastErr = fmt.Errorf("chwriter: non-retryable status %d: %w", status, err)
			unavailable = false
			break
		}
	}

	// Exhausted retries — persist verbatim and surface error so the caller
	// (and any /healthz reader) sees the failure.
	atomic.AddUint64(&w.stats.BatchesFailed, 1)
	if dlErr := w.appendDeadLetter(rows, dl); dlErr != nil {
		return unavailable, false, fmt.Errorf("chwriter: terminal failure and dead-letter write failed: %w (original: %w)", dlErr, lastErr)
	}
	w.healthBatchesFailed.Add(1)
	atomic.AddUint64(&w.stats.RowsDeadLettered, uint64(len(rows)))
	return unavailable, false, fmt.Errorf("chwriter: batch dead-lettered after %d attempts: %w", attempts, lastErr)
}

// insertURL builds an INSERT URL for an arbitrary table, mirroring the
// pre-built hot-path URL in New (same database, JSONEachRow, async flag).
func (w *Writer) insertURL(table string) string {
	q := fmt.Sprintf("?database=%s&query=%s",
		urlEscape(w.cfg.Database),
		urlEscape(fmt.Sprintf("INSERT INTO %s FORMAT JSONEachRow", table)))
	if w.cfg.AsyncInsert {
		q += "&async_insert=1&wait_for_async_insert=0"
	} else {
		q += "&async_insert=0"
	}
	return w.cfg.URL + q
}

// insertSyncURL builds a strictly synchronous INSERT URL (async_insert=0) for
// tables that must be durably committed before dependent rows (e.g., trajectory_items).
func (w *Writer) insertSyncURL(table string) string {
	q := fmt.Sprintf("?database=%s&query=%s&async_insert=0",
		urlEscape(w.cfg.Database),
		urlEscape(fmt.Sprintf("INSERT INTO %s FORMAT JSONEachRow", table)))
	return w.cfg.URL + q
}

// doRequest issues a single POST to `url` and returns the HTTP status + any
// transport/confirmation error. Preserve the status on response failures so
// insert can distinguish an unconfirmed 200 from existing retryable failures.
func (w *Writer) doRequest(ctx context.Context, url string, body []byte) (int, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return 0, err
	}
	if err := w.applyAuth(req); err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/x-ndjson")
	req.Header.Set("X-ClickHouse-Format", "JSONEachRow")
	waitForBodies := trackRequestBodies(req)
	defer func() {
		// An early response can finish before the upload. Stop outstanding
		// transport work, then retain ownership until every body is closed.
		cancel()
		waitForBodies()
	}()

	resp, err := w.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		// INSERT has no result body. Read through EOF before acknowledging;
		// ClickHouse can send an exception after the HTTP status is committed.
		// Bound unexpected responses and never include source payloads in errors.
		const maxResponse = 4096
		b, readErr := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
		if readErr != nil || len(b) > maxResponse || (resp.ContentLength >= 0 && int64(len(b)) != resp.ContentLength) {
			return resp.StatusCode, fmt.Errorf("CH HTTP %d: incomplete or oversized insert response", resp.StatusCode)
		}
		if len(bytes.TrimSpace(b)) != 0 || resp.Header.Get("X-ClickHouse-Exception-Code") != "" || resp.Trailer.Get("X-ClickHouse-Exception-Code") != "" {
			return resp.StatusCode, fmt.Errorf("CH HTTP %d: insert response contains an exception or unexpected result", resp.StatusCode)
		}
		return resp.StatusCode, nil
	}
	// Include the response body in the error message — CH's HTTP responses
	// for failed inserts always include the structured DB::Exception line
	// which is exactly what an operator wants to grep.
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	return resp.StatusCode, newStatusError(resp, b)
}

// sleepBackoff implements exponential backoff with full jitter
// (https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/).
// Honors context cancellation — returns the ctx error so the caller can
// distinguish "we ran out of time" from "CH was sick".
func (w *Writer) sleepBackoff(ctx context.Context, attempt int) error {
	base := w.cfg.InitialBackoff * (1 << (attempt - 1))
	if base > w.cfg.MaxBackoff {
		base = w.cfg.MaxBackoff
	}
	w.rngMu.Lock()
	d := time.Duration(w.rng.Int63n(int64(base)))
	w.rngMu.Unlock()
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// appendDeadLetter atomically appends each row as a single JSON line to the
// dead-letter file. Atomicity is per-line; concurrent batches are serialized
// behind dlMu so two batches' rows don't interleave mid-line. On disk we
// keep this file uncompressed for grep-ability. A file renamed away (by
// fi-dead-letter-replay --rotate, or logrotate without copytruncate) is
// noticed on the next write, which starts a new file at the path.
// A non-nil dl gives the form each row is written in.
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
func (w *Writer) appendDeadLetter(rows []map[string]any, dl func(map[string]any) map[string]any) error {
	converted, err := w.writeDeadLetter(rows, dl)
	if err != nil {
		atomic.AddUint64(&w.stats.DeadLetterWriteFailures, 1)
		atomic.AddUint64(&w.stats.RowsLost, uint64(len(rows)))
		if ok, suppressed := w.lostLog.allow(w.clock()); ok {
			w.logger().Warn("chwriter: dead-letter write failed; rows lost",
				"event", "chwriter_dead_letter_write_failed", "table", w.cfg.Table, "rows", len(rows), "suppressed", suppressed, "err", err)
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
var ErrDeadLetterWrite = errors.New("chwriter: dead-letter write failed")

// deadLetterWriteError marks a failed dead-letter write as ErrDeadLetterWrite
// and keeps its text and cause.
type deadLetterWriteError struct{ err error }

func (e deadLetterWriteError) Error() string        { return e.err.Error() }
func (e deadLetterWriteError) Unwrap() error        { return e.err }
func (e deadLetterWriteError) Is(target error) bool { return target == ErrDeadLetterWrite }

// writeDeadLetter is appendDeadLetter under dlMu, without the logging. It
// returns the rows it wrote with values replaced by null.
// A non-nil dl gives the form each row is written in.
func (w *Writer) writeDeadLetter(rows []map[string]any, dl func(map[string]any) map[string]any) (converted []unencodableRow, err error) {
	return w.writeDeadLetterTo(&w.dlFile, w.cfg.DeadLetterFile, rows, dl)
}

// writeDeadLetterTo is writeDeadLetter into the file at path, kept open in
// *file (guarded by dlMu). A non-nil dl gives the form each row is written in.
func (w *Writer) writeDeadLetterTo(file **os.File, path string, rows []map[string]any, dl func(map[string]any) map[string]any) (converted []unencodableRow, err error) {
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
			return nil, errors.New("chwriter: dead-letter path is not a regular file")
		}
		// OpenFile's mode applies only on creation. Restrict the open file
		// before appending, including when it was created by an older writer,
		// with the startup checks: a foreign owner, a multiply-linked file or a
		// non-regular file keeps its mode, even for a privileged collector.
		// Losing dead-letter rows would be worse than a looser mode, so the
		// write goes ahead and the operator is told.
		if err := restrictOwnedMode(int(f.Fd()), unix.S_IFREG, 0o600); err != nil {
			w.logger().Warn("dead-letter file mode could not be restricted to 0600; appending anyway")
		}
		*file = f
	}

	for i, r := range rows {
		if dl != nil {
			r = dl(r)
		}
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

// Close flushes the dead-letter files. The HTTP client transport doesn't
// need explicit shutdown; the std-lib pool is GC-friendly.
func (w *Writer) Close() error {
	w.closed.Store(true)
	w.queueMu.Lock()
	w.queueDepth = 0
	w.queueSince = time.Time{}
	w.queueMu.Unlock()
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

// Policy is the writer's insert mode and retry policy after defaults, without
// the URL, credentials or dead-letter path, so a benchmark report can disclose
// what "durable" meant for the run: with async_insert the writer does not wait
// for the flush (wait_for_async_insert=0), so an acknowledged insert is not a
// stored one.
type Policy struct {
	Table            string `json:"table"`
	InsertSettings   string `json:"insert_settings"`
	MaxRetries       int    `json:"max_retries"`
	InitialBackoffMS int64  `json:"initial_backoff_ms"`
	MaxBackoffMS     int64  `json:"max_backoff_ms"`
	RequestTimeoutMS int64  `json:"request_timeout_ms"`
	DeadLetter       bool   `json:"dead_letter_after_retries"`
}

// Policy returns the writer's effective insert mode and retry policy.
func (w *Writer) Policy() Policy {
	settings := "async_insert=0"
	if w.cfg.AsyncInsert {
		settings = "async_insert=1&wait_for_async_insert=0"
	}
	return Policy{Table: w.cfg.Table, InsertSettings: settings, MaxRetries: w.cfg.MaxRetries,
		InitialBackoffMS: w.cfg.InitialBackoff.Milliseconds(), MaxBackoffMS: w.cfg.MaxBackoff.Milliseconds(),
		RequestTimeoutMS: w.cfg.RequestTimeout.Milliseconds(), DeadLetter: true}
}

// DeadLetterBytes is the current size of the dead-letter file: 0 when it
// does not exist (nothing was dead-lettered since it was last replayed), -1
// when it cannot be read. The path is never reported.
func (w *Writer) DeadLetterBytes() int64 {
	info, err := os.Stat(w.cfg.DeadLetterFile)
	switch {
	case err == nil:
		return info.Size()
	case os.IsNotExist(err):
		return 0
	default:
		return -1
	}
}

// CountAccepted adds n span rows acknowledged to a client and parked for this
// writer to Stats.RowsAccepted.
func (w *Writer) CountAccepted(n int) {
	if n > 0 {
		atomic.AddUint64(&w.stats.RowsAccepted, uint64(n))
	}
}

// Clock returns the injected writer clock used for metric timing.
func (w *Writer) Clock() time.Time { return w.clock() }

// SetClock installs a clock for deterministic queue timing and diagnostics.
// Passing nil restores the wall clock.
func (w *Writer) SetClock(now func() time.Time) { w.now = now }

// SetQueueMetrics publishes the server-owned pending queue state. The server
// updates this while holding its pending lock, before a drain can filter or
// resend rows, so each row is removed from depth exactly once.
func (w *Writer) SetQueueMetrics(depth uint64, pendingSince time.Time, ingestLag time.Duration) {
	w.setQueueMetrics(0, false, depth, pendingSince, ingestLag)
}

// SetQueueMetricsAt publishes a drain observation in swap order. Older
// concurrent drains cannot overwrite a newer lag sample.
func (w *Writer) SetQueueMetricsAt(seq uint64, depth uint64, pendingSince time.Time, ingestLag time.Duration) {
	w.setQueueMetrics(seq, true, depth, pendingSince, ingestLag)
}

func (w *Writer) setQueueMetrics(seq uint64, ordered bool, depth uint64, pendingSince time.Time, ingestLag time.Duration) {
	if ingestLag < 0 {
		ingestLag = 0
	}
	w.queueMu.Lock()
	if ordered && seq < w.queueMetricSeq {
		w.queueMu.Unlock()
		return
	}
	if ordered {
		w.queueMetricSeq = seq
	}
	w.queueDepth = depth
	w.queueSince = pendingSince
	if depth == 0 || ingestLag > 0 {
		w.ingestLagNanos.Store(uint64(ingestLag))
	}
	w.queueMu.Unlock()
}

// MetricsSnapshot returns queue and timing observations for /metrics. All
// values are safe to read while inserts, enqueues, or shutdown are running.
func (w *Writer) MetricsSnapshot() WriterMetrics {
	if w == nil {
		return WriterMetrics{}
	}
	lag := time.Duration(w.ingestLagNanos.Load())
	w.queueMu.Lock()
	if w.closed.Load() {
		w.queueMu.Unlock()
		return WriterMetrics{}
	}
	depth := w.queueDepth
	if depth > 0 && !w.queueSince.IsZero() {
		lag = w.clock().Sub(w.queueSince)
		if lag < 0 {
			lag = 0
		}
	}
	w.queueMu.Unlock()
	return WriterMetrics{
		BatchesFailed:                 atomic.LoadUint64(&w.stats.BatchesFailed),
		QueueDepth:                    depth,
		LastBatchFlushDurationSeconds: float64(w.lastFlushNanos.Load()) / float64(time.Second),
		IngestLagSeconds:              float64(lag) / float64(time.Second),
	}
}

// Snapshot returns a copy of the lifetime stats. Cheap; safe to call often.
func (w *Writer) Snapshot() Stats {
	return Stats{
		BatchesInserted:           atomic.LoadUint64(&w.stats.BatchesInserted),
		RowsInserted:              atomic.LoadUint64(&w.stats.RowsInserted),
		BatchesRetried:            atomic.LoadUint64(&w.stats.BatchesRetried),
		RowsDeadLettered:          atomic.LoadUint64(&w.stats.RowsDeadLettered),
		BatchesFailed:             atomic.LoadUint64(&w.stats.BatchesFailed),
		RowsUnencodable:           atomic.LoadUint64(&w.stats.RowsUnencodable),
		DeadLetterWriteFailures:   atomic.LoadUint64(&w.stats.DeadLetterWriteFailures),
		RowsLost:                  atomic.LoadUint64(&w.stats.RowsLost),
		RowsAccepted:              atomic.LoadUint64(&w.stats.RowsAccepted),
		CuratedBatchesInserted:    atomic.LoadUint64(&w.stats.CuratedBatchesInserted),
		CuratedBatchesFailed:      atomic.LoadUint64(&w.stats.CuratedBatchesFailed),
		CuratedRowsUnencodable:    atomic.LoadUint64(&w.stats.CuratedRowsUnencodable),
		CuratedRowsDeadLettered:   atomic.LoadUint64(&w.stats.CuratedRowsDeadLettered),
		CuratedRowsLost:           atomic.LoadUint64(&w.stats.CuratedRowsLost),
		UnencodableLogsSuppressed: atomic.LoadUint64(&w.stats.UnencodableLogsSuppressed),
		TrajectoryBatchesInserted: atomic.LoadUint64(&w.stats.TrajectoryBatchesInserted),
		TrajectoryItemsInserted:   atomic.LoadUint64(&w.stats.TrajectoryItemsInserted),
		TrajectoryBatchesFailed:   atomic.LoadUint64(&w.stats.TrajectoryBatchesFailed),
	}
}

// HealthSnapshot preserves the historical readiness contract. A terminal
// batch whose dead-letter write failed is included in Snapshot for metrics,
// while /healthz counts only failures that were durably dead-lettered.
func (w *Writer) HealthSnapshot() Stats {
	s := w.Snapshot()
	s.BatchesFailed = w.healthBatchesFailed.Load()
	return s
}

// encodeBatch builds a JSONEachRow request body: one JSON object per row,
// each terminated by a newline. CH 25.3 accepts both \n and \r\n; we emit \n.
// A row that cannot be encoded is left out of the body (Encode writes nothing
// on error) and its position returned in skipped.
//
// We use json.NewEncoder per-batch (not json.Marshal per-row) because the
// encoder writes directly into the underlying bytes.Buffer without an
// intermediate []byte allocation per row. On a 10K-row batch this measurably
// cuts GC pressure (≈40% drop in heap-allocs/sec in our local bench).
func encodeBatch(rows []map[string]any) (body []byte, skipped []int) {
	var buf bytes.Buffer
	// Estimate ~512 B/row so we avoid 5+ buffer-grow re-allocs. Real rows
	// are 200-2000 B; over-estimating wastes < 1 MB on a 10K batch.
	buf.Grow(len(rows) * 512)
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false) // CH treats &, <, > as plain text; escaping bloats
	for i, r := range rows {
		if err := enc.Encode(r); err != nil {
			skipped = append(skipped, i)
		}
	}
	return buf.Bytes(), skipped
}

// urlEscape — minimal URL escape so we don't pull in net/url for a 1-line
// dependency on the hot path. CH database/table names disallow the special
// chars URL escaping would handle, so this is effectively a no-op for the
// configured values, but we keep the call site honest.
func urlEscape(s string) string {
	const hex = "0123456789ABCDEF"
	var b bytes.Buffer
	b.Grow(len(s))
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case c == ' ':
			b.WriteByte('+')
		case (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
			(c >= '0' && c <= '9') || c == '_' || c == '-' || c == '.':
			b.WriteByte(c)
		default:
			b.WriteByte('%')
			b.WriteByte(hex[c>>4])
			b.WriteByte(hex[c&0x0F])
		}
	}
	return b.String()
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n] + "…(truncated)"
}
