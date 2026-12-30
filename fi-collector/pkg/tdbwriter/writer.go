// Package tdbwriter is the collector's TrajectDB client. It inserts batched
// rows as JSON lines over TrajectDB's HTTP port (POST /?query=INSERT INTO ...
// FORMAT JSONEachRow) and runs the few reads the collector needs.
//
// Reliability guarantees:
//   - An insert counts as stored only when TrajectDB answers "OK <rows>" with
//     the number of rows sent. Anything else in a 200 is unconfirmed: the rows
//     may have been stored, so they are dead-lettered and not sent again.
//   - Transport errors, 408, 429, 5xx, and 409 with a Retry-After are retried
//     up to MaxRetries with exponential backoff and jitter, waiting at least
//     the Retry-After. X-TrajectDB-Error-Class overrides the status where the
//     response has one. Every attempt at one insert carries the same
//     Idempotency-Key, so a retry of an insert that was stored is not applied
//     twice.
//   - No insert is larger than BatchMaxBytes unless a single row is: a
//     replicated TrajectDB refuses a write command past 8 MiB, which the rows
//     reach at about 6 MiB (base64).
//   - TrajectDB refuses a whole insert for one bad row (a timestamp out of
//     range, attributes nested too deep). Such an insert is sent again in
//     halves until the row at fault is alone, so the others are stored.
//   - Rows that cannot be stored are appended to a local dead-letter file, one
//     JSON line per row, and synced before the caller sees the error.
//     fi-dead-letter-replay sends them again.
//   - A row that cannot be JSON-encoded (a NaN/±Inf float, an unsupported type)
//     is left out of its insert, counted (Stats.RowsUnencodable), and
//     dead-lettered with those values as null (left out of a float map) plus a
//     `_dead_letter_reason` field naming the columns: one dead-letter write per
//     insert for all such rows of it. Each is then logged by trace and span id
//     (rate-limited; Stats.UnencodableLogsSuppressed counts the lines left out).
//   - No silent drops: at-least-once is violated only if the disk write fails
//     too, which is a hard error, counted in Stats.DeadLetterWriteFailures and
//     Stats.RowsLost, and logged.
//   - Curated inserts (InsertBestEffort) retry the same way, within one request
//     timeout, then dead-letter to a sibling "curated_" file whose lines name
//     their table in `_dead_letter_table`.
//
// TrajectDB accepts, and silently drops, a value for a column the table does
// not have. The columns the collector's rows need are listed in
// test/trajectdb/schema.sql.
package tdbwriter

import (
	"errors"
	"fmt"
	"log/slog"
	"math/rand"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sync/semaphore"
)

// DefaultBatchMaxBytes is the largest insert by default: 3.5 MiB, about 4.7 MiB
// inside a replicated write command, whose limit is 8 MiB.
const DefaultBatchMaxBytes = 3670016

// Config is what the operator supplies via YAML or env. Field tags map to
// the public YAML names we accept; defaults are filled by New.
type Config struct {
	// URL of the TrajectDB HTTP port, e.g. http://trajectdb:4318, without
	// credentials or a query.
	URL string `yaml:"url"`
	// APIKey authenticates every request (Authorization: Bearer). Empty for a
	// TrajectDB that runs without auth. APIKeyFile, when set, wins: it is read
	// on each request, so a rotated secret applies without a restart.
	APIKey     string `yaml:"api_key"`
	APIKeyFile string `yaml:"api_key_file"`
	// Optional PEM CA bundle for private-CA HTTPS endpoints (TLS verification
	// and hostname checks stay enabled). Plain http to an external host is
	// logged as a warning at startup unless AllowInsecureHTTP is set.
	CACertFile        string `yaml:"ca_cert_file"`
	AllowInsecureHTTP bool   `yaml:"allow_insecure_http"`
	// Database + table. The exporter pins the table because schema is owned
	// by the migration runner — runtime config can't change shape.
	Database string `yaml:"database"`
	Table    string `yaml:"table"`
	// BatchMaxBytes is the most one insert may hold, in bytes of JSON
	// (DefaultBatchMaxBytes). A row larger than it is sent on its own.
	BatchMaxBytes int `yaml:"batch_max_bytes"`
	// Retry / timeout policy.
	MaxRetries     int           `yaml:"max_retries"`
	InitialBackoff time.Duration `yaml:"initial_backoff"`
	MaxBackoff     time.Duration `yaml:"max_backoff"`
	RequestTimeout time.Duration `yaml:"request_timeout"`
	DeadLetterFile string        `yaml:"dead_letter_file"`
	// Logger receives startup permission warnings and write diagnostics. Nil uses slog.Default().
	Logger *slog.Logger `yaml:"-"`
}

// Stats tracks lifetime numbers a sidecar metrics exporter can scrape. We
// keep this on the Writer so the collector main can hook /debug/metrics.
//
// The Batches*/Rows* counters cover the PINNED span path (Insert). The
// Curated* counters cover the SEPARATE best-effort curated-dimension path
// (InsertBestEffort) — kept distinct so span health (/healthz) is NOT a
// function of curated outcomes and a curated outage can't trip the span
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
	// DeletedTraceLookupFailures counts DeletedTraces calls that got no
	// answer. While they fail, late spans of a deleted trace are stored again.
	DeletedTraceLookupFailures uint64

	// Best-effort curated path (curated_end_users / curated_trace_sessions / curated_traces).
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
	url    string     // the pinned table's insert URL
	dlMu   sync.Mutex // serialise dead-letter writes
	dlFile *os.File   // lazily opened
	stats  Stats
	rng    *rand.Rand
	rngMu  sync.Mutex // rng isn't safe for concurrent use
	// maxInsertBytes, when positive, splits a span batch into inserts of
	// about this many bytes (SetMaxInsertBytes).
	maxInsertBytes int
	// inserts, when set, caps the span inserts in flight across every Insert
	// call, and lets one batch's inserts run at once (SetMaxConcurrentInserts).
	inserts *semaphore.Weighted
	// lastIngestStamp is the last value nextIngestStamp gave out.
	lastIngestStamp atomic.Uint64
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
	// deletedCache remembers recently observed deleted traces so repeated
	// retries of a deleted trace do not query again.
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

// SetMaxInsertBytes makes the writer close an insert once it holds about n
// bytes of JSON (a single row larger than n is sent on its own), so that
// encoding a batch holds one insert's body at a time rather than the whole
// batch's. 0, the default, leaves Config.BatchMaxBytes as the only bound, which
// no n can raise. Call it before the writer is used.
func (w *Writer) SetMaxInsertBytes(n int) { w.maxInsertBytes = max(n, 0) }

// SetMaxConcurrentInserts lets up to n span inserts run at once, across all
// Insert calls: a batch of several inserts sends them without waiting for the
// one before, while it encodes the next. Insert still returns only when every
// insert of its batch has ended. Each caller then holds at most one body it is
// encoding, and n bodies are in flight in all. 0 or 1, the default, sends one
// insert at a time per Insert call. Call it before the writer is used.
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
	w, err := connect(cfg)
	if err != nil {
		return nil, err
	}
	if err := w.prepareDeadLetters(); err != nil {
		return nil, err
	}
	return w, nil
}

// connect builds a Writer without its dead-letter files.
func connect(cfg Config) (*Writer, error) {
	if cfg.URL == "" {
		return nil, fmt.Errorf("tdbwriter: URL is required")
	}
	externalHTTP, err := validateTransportURL(cfg.URL)
	if err != nil {
		return nil, err
	}
	transport, err := buildHTTPTransport(cfg.CACertFile)
	if err != nil {
		return nil, err
	}
	if cfg.Database == "" {
		cfg.Database = "default"
	}
	if cfg.Table == "" {
		cfg.Table = "spans"
	}
	if cfg.BatchMaxBytes <= 0 {
		cfg.BatchMaxBytes = DefaultBatchMaxBytes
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
	w := &Writer{
		cfg:    cfg,
		log:    cfg.Logger,
		client: &http.Client{Timeout: cfg.RequestTimeout, Transport: transport, CheckRedirect: followRedirects(10)},
		rng:    rand.New(rand.NewSource(time.Now().UnixNano())),
	}
	w.url = w.insertURL(cfg.Table)
	if externalHTTP && !cfg.AllowInsecureHTTP {
		w.logger().Warn("tdbwriter: TrajectDB is an external host and its URL is plain http, so rows and the API key travel unencrypted; " +
			"use https, or set allow_insecure_http or FI_TRAJECTDB_ALLOW_INSECURE_HTTP=true to accept this")
	}
	return w, nil
}

// followRedirects follows up to limit redirects of a request; the next one is
// its answer. http.Client has made the next request's body by then and does not
// close it when told to stop, and doRequest waits for every body.
func followRedirects(limit int) func(*http.Request, []*http.Request) error {
	return func(next *http.Request, via []*http.Request) error {
		if len(via) <= limit {
			return nil
		}
		if next.Body != nil {
			_ = next.Body.Close()
		}
		return http.ErrUseLastResponse
	}
}

// prepareDeadLetters checks the dead-letter path, creates its directory and
// restricts the permissions of files that exist.
func (w *Writer) prepareDeadLetters() error {
	if w.cfg.DeadLetterFile == "" {
		w.cfg.DeadLetterFile = defaultDeadLetterFile
	}
	// Startup opens the parent and basename separately; append opens the full
	// path. Never clean a configured path across a possible symlink: reject
	// any path filepath.Clean would change. Leading "./" segments name the
	// working directory itself, so dropping them crosses no link. A trimmed
	// path that starts with a separator had a repeated one (".//x"). A bare
	// "." names a directory, not a file, whether configured or left by
	// trimming ("./.").
	p := w.cfg.DeadLetterFile
	for dot := "." + string(filepath.Separator); strings.HasPrefix(p, dot); {
		p = p[len(dot):]
	}
	trimmedBad := p != w.cfg.DeadLetterFile && strings.HasPrefix(p, string(filepath.Separator))
	if filepath.Clean(p) != p || p == "." || p == ".." || strings.HasPrefix(p, ".."+string(filepath.Separator)) || trimmedBad {
		return errors.New("tdbwriter: dead_letter_file must be a clean path (no '.' or '..' components, repeated or trailing separators)")
	}
	w.cfg.DeadLetterFile = p
	if err := os.MkdirAll(filepath.Dir(p), 0o700); err != nil {
		return fmt.Errorf("tdbwriter: prepare dead-letter dir: %w", err)
	}
	w.restrictDeadLetterModes()
	return nil
}

// Close flushes the dead-letter files. The HTTP client transport doesn't
// need explicit shutdown; the std-lib pool is GC-friendly.
func (w *Writer) Close() error {
	w.closed.Store(true)
	w.queueMu.Lock()
	w.queueDepth = 0
	w.queueSince = time.Time{}
	w.queueMu.Unlock()
	return w.closeDeadLetters()
}

// Policy is the writer's insert mode and retry policy after defaults, without
// the URL, credentials or dead-letter path, so a benchmark report can disclose
// what "durable" meant for the run.
type Policy struct {
	Table            string `json:"table"`
	InsertSettings   string `json:"insert_settings"`
	BatchMaxBytes    int    `json:"batch_max_bytes"`
	MaxRetries       int    `json:"max_retries"`
	InitialBackoffMS int64  `json:"initial_backoff_ms"`
	MaxBackoffMS     int64  `json:"max_backoff_ms"`
	RequestTimeoutMS int64  `json:"request_timeout_ms"`
	DeadLetter       bool   `json:"dead_letter_after_retries"`
}

// Policy returns the writer's effective insert mode and retry policy.
func (w *Writer) Policy() Policy {
	return Policy{Table: w.cfg.Table, InsertSettings: "synchronous, Idempotency-Key per insert", BatchMaxBytes: w.cfg.BatchMaxBytes,
		MaxRetries: w.cfg.MaxRetries, InitialBackoffMS: w.cfg.InitialBackoff.Milliseconds(), MaxBackoffMS: w.cfg.MaxBackoff.Milliseconds(),
		RequestTimeoutMS: w.cfg.RequestTimeout.Milliseconds(), DeadLetter: true}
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
		BatchesInserted:            atomic.LoadUint64(&w.stats.BatchesInserted),
		RowsInserted:               atomic.LoadUint64(&w.stats.RowsInserted),
		BatchesRetried:             atomic.LoadUint64(&w.stats.BatchesRetried),
		RowsDeadLettered:           atomic.LoadUint64(&w.stats.RowsDeadLettered),
		BatchesFailed:              atomic.LoadUint64(&w.stats.BatchesFailed),
		RowsUnencodable:            atomic.LoadUint64(&w.stats.RowsUnencodable),
		DeadLetterWriteFailures:    atomic.LoadUint64(&w.stats.DeadLetterWriteFailures),
		RowsLost:                   atomic.LoadUint64(&w.stats.RowsLost),
		RowsAccepted:               atomic.LoadUint64(&w.stats.RowsAccepted),
		DeletedTraceLookupFailures: atomic.LoadUint64(&w.stats.DeletedTraceLookupFailures),
		CuratedBatchesInserted:     atomic.LoadUint64(&w.stats.CuratedBatchesInserted),
		CuratedBatchesFailed:       atomic.LoadUint64(&w.stats.CuratedBatchesFailed),
		CuratedRowsUnencodable:     atomic.LoadUint64(&w.stats.CuratedRowsUnencodable),
		CuratedRowsDeadLettered:    atomic.LoadUint64(&w.stats.CuratedRowsDeadLettered),
		CuratedRowsLost:            atomic.LoadUint64(&w.stats.CuratedRowsLost),
		UnencodableLogsSuppressed:  atomic.LoadUint64(&w.stats.UnencodableLogsSuppressed),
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
