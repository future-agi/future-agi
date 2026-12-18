package auth

import (
	"context"
	"log/slog"
	"math/bits"
	"sync"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageBatchSize     = 128
	usageSubmitTimeout = 5 * time.Second
	// usageWriteTimeout bounds one Redis write of usage events (a worker
	// batch, or a synchronous write).
	usageWriteTimeout = 2 * time.Second
	// usageLossInterval is how often the loss reporter compares the dropped
	// and failed totals with its previous reading.
	usageLossInterval = 60 * time.Second
	// observeIngestCounterTTL keeps monthly byte counters past the month boundary.
	observeIngestCounterTTL = 35 * 24 * time.Hour
)

// ProcessStart is when the collector process started. The admin /metrics
// endpoint and the usage loss line both report it, so a log line and a metric
// sample from the same process carry the same value.
var ProcessStart = time.Now()

type usageFields func() map[string]any

type ingestBytesDelta struct {
	key   string
	bytes int64
}

// usageEntry is one queued event. A non-empty claimKey is written as
// SET claimKey "1" NX EX claimTTL in the same MULTI/EXEC as the event's XADD
// (BilledClaim), so the event is never written unclaimed. A non-nil counter
// adds its bytes to the org's monthly ingest byte counter after the write. An
// unclaimed entry's counter is added whenever the entry is attempted, whatever
// the write's outcome, as on dev. A claimed entry's counter is added only when
// its claim was first (SETNX set the key) and its XADD returned its entry id:
// a duplicate claim is dropped by the consumer, and MULTI/EXEC does not roll
// the claim back when the XADD fails, so neither is counted. fields may be nil
// (a counter only).
type usageEntry struct {
	fields   usageFields
	claimKey string
	claimTTL time.Duration
	counter  *ingestBytesDelta
}

// evaluate returns the entry's event fields, or nil when it has none.
func (e usageEntry) evaluate() map[string]any {
	if e.fields == nil {
		return nil
	}
	return e.fields()
}

// counterBytes returns the entry's ingest byte counter delta, if any.
func (e usageEntry) counterBytes() (string, int64, bool) {
	if e.counter == nil || e.counter.bytes <= 0 {
		return "", 0, false
	}
	return e.counter.key, e.counter.bytes, true
}

// addIngestCounter adds c's bytes, if any, to totals.
func addIngestCounter(totals map[string]int64, c *ingestBytesDelta) {
	if c == nil || c.bytes <= 0 {
		return
	}
	totals[c.key] += c.bytes
}

// Each queued closure holds only immutable billing inputs, never the OTLP payload
// or request context. One worker writes queued events in submission order
// without blocking ingest. A claimed event that cannot be queued (full queue,
// or the worker closing) is written synchronously by its caller instead, so it
// can reach the stream ahead of events queued before it.
type usageWorker struct {
	queue       chan usageEntry
	done        chan struct{}
	closing     chan struct{}
	closingOnce sync.Once
	cancel      context.CancelFunc
	mu          sync.RWMutex
	deadline    time.Time
	dropped     atomic.Uint64
	written     atomic.Uint64
	failed      atomic.Uint64
	// claimedInlineAttempted counts claimed events sent outside the
	// worker's batches instead of being dropped: synchronously by the
	// caller (queue full, or the worker closing), or still queued at the
	// close deadline. claimedInlineWritten counts those whose XADD returned
	// its entry id.
	claimedInlineAttempted atomic.Uint64
	claimedInlineWritten   atomic.Uint64
	// Claimed events whose write failed, by where the write ran. Each is
	// also in failed.
	claimedFailedBatch  atomic.Uint64
	claimedFailedInline atomic.Uint64
	claimedFailedClose  atomic.Uint64
	closeLog            sync.Once
	stopLoss            context.CancelFunc
	lossDone            chan struct{}
	loss                *usageLossReporter
}

// UsageSnapshot reports the current queue depth (excluding the in-flight batch)
// and process-lifetime outcomes for the buffered billing worker.
type UsageSnapshot struct {
	Queued  int    `json:"queued"`
	Written uint64 `json:"written"`
	Failed  uint64 `json:"failed"`
	Dropped uint64 `json:"dropped"`
	// ClaimedInlineAttempted: claimed events sent outside the worker's
	// batches (queue full, worker closing, or still queued at the close
	// deadline) instead of being dropped. ClaimedInlineWritten: those whose
	// XADD returned its entry id. Both are also in Written/Failed.
	ClaimedInlineAttempted uint64 `json:"claimed_inline_attempted"`
	ClaimedInlineWritten   uint64 `json:"claimed_inline_written"`
	// Claimed events whose write failed, by where the write ran: a worker
	// batch, the caller's synchronous write, or the write of the claimed
	// events still queued at the close deadline. Each is also in Failed and
	// is reported by the loss reporter with its own reason.
	ClaimedFailedBatch  uint64 `json:"claimed_failed_batch"`
	ClaimedFailedInline uint64 `json:"claimed_failed_inline"`
	ClaimedFailedClose  uint64 `json:"claimed_failed_close"`
	// ClaimedFailedStorage: claimed storage records of EmitStorageBatch (the
	// deferred drain path) not written. ClaimedFailedUnbuffered: claimed
	// events written synchronously because there is no buffered worker, not
	// written. Both are reported by reason; with a worker, also in Failed.
	// They are counted with or without a worker.
	ClaimedFailedStorage    uint64 `json:"claimed_failed_storage"`
	ClaimedFailedUnbuffered uint64 `json:"claimed_failed_unbuffered"`
	// Claimed storage records of usage jobs the server gave up at shutdown
	// without knowing whether they were written: ClaimedShutdownInflight, a
	// job a usage worker was still writing when the shutdown wait ended;
	// ClaimedShutdownUndrained, a job still queued, never started. Both are
	// reported by reason and, with a worker, also in Failed. They are
	// counted with or without a worker.
	ClaimedShutdownInflight  uint64 `json:"claimed_shutdown_inflight"`
	ClaimedShutdownUndrained uint64 `json:"claimed_shutdown_undrained"`
}

func (u *UsageEmitter) UsageSnapshot() UsageSnapshot {
	if u == nil {
		return UsageSnapshot{}
	}
	if u.worker == nil {
		return UsageSnapshot{
			ClaimedFailedStorage:     u.claimedFailedStorage.Load(),
			ClaimedFailedUnbuffered:  u.claimedFailedUnbuffered.Load(),
			ClaimedShutdownInflight:  u.claimedShutdownInflight.Load(),
			ClaimedShutdownUndrained: u.claimedShutdownUndrained.Load(),
		}
	}
	w := u.worker
	// Written is read before attempted: each event adds attempted first, so
	// a snapshot never shows more written than attempted.
	inlineWritten := w.claimedInlineWritten.Load()
	return UsageSnapshot{
		Queued:                 len(w.queue),
		Written:                w.written.Load(),
		Failed:                 w.failed.Load(),
		Dropped:                w.dropped.Load(),
		ClaimedInlineAttempted: w.claimedInlineAttempted.Load(),
		ClaimedInlineWritten:   inlineWritten,
		ClaimedFailedBatch:     w.claimedFailedBatch.Load(),
		ClaimedFailedInline:    w.claimedFailedInline.Load(),
		ClaimedFailedClose:     w.claimedFailedClose.Load(),

		ClaimedFailedStorage:     u.claimedFailedStorage.Load(),
		ClaimedFailedUnbuffered:  u.claimedFailedUnbuffered.Load(),
		ClaimedShutdownInflight:  u.claimedShutdownInflight.Load(),
		ClaimedShutdownUndrained: u.claimedShutdownUndrained.Load(),
	}
}

// NewBufferedUsageEmitter starts the collector's best-effort billing worker
// and its loss reporter. Close it before releasing the Postgres and Redis
// clients.
func NewBufferedUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64) *UsageEmitter {
	return newBufferedUsageEmitter(rdb, pg, log, maxLen, usageLossInterval)
}

// newBufferedUsageEmitter is NewBufferedUsageEmitter with the loss reporter's
// interval; tests shorten it.
func newBufferedUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64, lossInterval time.Duration) *UsageEmitter {
	u := NewUsageEmitter(rdb, pg, log, maxLen)
	if u == nil {
		return nil
	}
	ctx, cancel := context.WithCancel(context.Background())
	lossCtx, stopLoss := context.WithCancel(context.Background())
	w := &usageWorker{
		queue:    make(chan usageEntry, usageQueueSize),
		done:     make(chan struct{}),
		closing:  make(chan struct{}),
		cancel:   cancel,
		stopLoss: stopLoss,
		lossDone: make(chan struct{}),
	}
	// A new worker's totals are zero, so a loss before the reporter's first
	// reading is still reported.
	w.loss = newUsageLossReporter(UsageSnapshot{}, u.UsageSnapshot, u.log, lossInterval, ProcessStart)
	u.worker = w
	go func() {
		defer close(w.lossDone)
		w.loss.run(lossCtx)
	}()
	go func() {
		defer close(w.done)
		// Claimed events still queued once the close deadline cancelled
		// ctx are not dropped: they are written after the loop in one
		// MULTI/EXEC under a fresh usage deadline. The byte counters of
		// those whose claim was first and whose XADD returned its entry id
		// are then flushed under the same deadline, outside the MULTI/EXEC.
		var leftover []queuedUsage
		for first := range w.queue {
			if ctx.Err() != nil {
				if first.claimKey == "" {
					u.dropUsage()
					continue
				}
				if fields := first.evaluate(); fields != nil {
					leftover = append(leftover, queuedUsage{fields: fields, claimKey: first.claimKey, claimTTL: first.claimTTL, counter: first.counter})
				}
				continue
			}
			u.writeBatch(ctx, first)
		}
		if len(leftover) > 0 {
			lctx, lcancel := context.WithTimeout(context.Background(), usageWriteTimeout)
			leftoverCounters := make(map[string]int64)
			failed := u.writeClaimedBatch(lctx, leftover, leftoverCounters)
			w.claimedFailedClose.Add(failed)
			u.noteClaimedInline(uint64(len(leftover)), uint64(len(leftover))-failed)
			if len(leftoverCounters) > 0 {
				u.flushIngestCounters(lctx, leftoverCounters)
			}
			lcancel()
		}
	}()
	return u
}

// Drain only the available backlog: an isolated event never waits to form a batch.
func (u *UsageEmitter) writeBatch(parent context.Context, first usageEntry) {
	ctx, cancel := context.WithTimeout(parent, usageWriteTimeout)
	defer cancel()
	var batch []queuedUsage
	claimed := false
	counterTotals := make(map[string]int64)
	next := first
collect:
	for i := 1; ; i++ {
		if fields := next.evaluate(); fields != nil {
			q := queuedUsage{fields: fields, claimKey: next.claimKey, claimTTL: next.claimTTL}
			if next.claimKey != "" {
				// Added by writeClaimedBatch only when the claim was
				// first and the XADD returned its entry id.
				q.counter = next.counter
			}
			batch = append(batch, q)
			claimed = claimed || next.claimKey != ""
		}
		if next.claimKey == "" {
			if key, bytes, ok := next.counterBytes(); ok {
				counterTotals[key] += bytes
			}
		}
		if i == usageBatchSize {
			break
		}
		select {
		case entry, ok := <-u.worker.queue:
			if !ok {
				break collect
			}
			next = entry
		default:
			break collect
		}
	}
	if claimed {
		// The worker checks parent only before it starts a batch, so the
		// close deadline can cancel parent while this batch collects or
		// writes. A claimed event is billing and is never dropped: its batch
		// is written under a fresh usage write deadline that the close
		// deadline does not cancel. The batch's byte counters (every
		// unclaimed entry's, and each claimed entry's whose claim was first
		// and whose XADD returned its entry id) are flushed in one pipeline
		// under that same deadline, not under ctx, which the close deadline
		// may already have cancelled, after the claimed write and outside
		// its MULTI/EXEC.
		cctx, ccancel := context.WithTimeout(context.WithoutCancel(parent), usageWriteTimeout)
		defer ccancel()
		u.worker.claimedFailedBatch.Add(u.writeClaimedBatch(cctx, batch, counterTotals))
		if len(counterTotals) > 0 {
			u.flushIngestCounters(cctx, counterTotals)
		}
		return
	}
	pipe := u.rdb.Pipeline()
	for _, q := range batch {
		pipe.XAdd(ctx, u.xaddArgs(q.fields))
	}
	cmds, err := pipe.Exec(ctx)
	if len(counterTotals) > 0 {
		u.flushIngestCounters(ctx, counterTotals)
	}
	if err == nil {
		u.worker.written.Add(uint64(len(cmds)))
		return
	}
	// A command-level Redis error doesn't invalidate successful sibling replies.
	var failed uint64
	for _, cmd := range cmds {
		if err := cmd.Err(); err != nil {
			failed++
			u.log.Warn("usage event emit failed", "err", err)
		}
	}
	if failed == 0 {
		// A pipeline-level failure without replies is not a confirmed write.
		failed = uint64(len(cmds))
		u.log.Warn("usage batch emit failed", "err", err)
	}
	u.worker.failed.Add(failed)
	u.worker.written.Add(uint64(len(cmds)) - failed)
}

func (u *UsageEmitter) flushIngestCounters(ctx context.Context, totals map[string]int64) {
	type counterItem struct {
		key   string
		bytes int64
	}
	items := make([]counterItem, 0, len(totals))
	for key, bytes := range totals {
		if bytes <= 0 {
			continue
		}
		items = append(items, counterItem{key: key, bytes: bytes})
	}
	if len(items) == 0 {
		return
	}
	cpipe := u.rdb.Pipeline()
	for _, item := range items {
		cpipe.IncrBy(ctx, item.key, item.bytes)
		cpipe.ExpireNX(ctx, item.key, observeIngestCounterTTL)
	}
	cmds, err := cpipe.Exec(ctx)
	if err != nil {
		// Fallback for older Redis/miniredis without EXPIRE NX support or a
		// failed pipeline: re-run INCRBY for any key whose INCRBY did not
		// succeed, and apply standard EXPIRE so counters never lose increments
		// or expiration.
		fallback := u.rdb.Pipeline()
		for i, item := range items {
			incrIdx := i * 2
			incrSucceeded := incrIdx < len(cmds) && cmds[incrIdx].Err() == nil
			if !incrSucceeded {
				fallback.IncrBy(ctx, item.key, item.bytes)
			}
			fallback.Expire(ctx, item.key, observeIngestCounterTTL)
		}
		_, _ = fallback.Exec(ctx)
	}
}

// flushEntryCounter adds one entry's ingest byte counter delta under a fresh
// usage write deadline: the paths that write an entry outside a worker batch.
// For a claimed entry the caller calls it only when the claim was first and
// the XADD returned its entry id.
func (u *UsageEmitter) flushEntryCounter(entry usageEntry) {
	key, bytes, ok := entry.counterBytes()
	if !ok {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), usageWriteTimeout)
	defer cancel()
	u.flushIngestCounters(ctx, map[string]int64{key: bytes})
}

// queuedUsage is an evaluated usageEntry in a worker batch. counter is set
// only for a claimed entry (see writeClaimedBatch); the caller adds an
// unclaimed entry's counter itself.
type queuedUsage struct {
	fields   map[string]any
	claimKey string
	claimTTL time.Duration
	counter  *ingestBytesDelta
}

// writeClaimedBatch writes a batch holding at least one claimed event as one
// MULTI/EXEC, in submission order, each claim just before its XADD. Only
// XADDs are counted; an XADD counts as written only when it returned its
// entry id (a transport failure can leave every command without its own
// error). It returns how many of the batch's claimed events failed; the
// caller counts them under the reason for its path. Each claimed event whose
// claim was first and whose XADD returned its entry id adds its byte counter
// to counterTotals, which the caller flushes after this write; a duplicate
// claim, or a claim set while its XADD failed, adds nothing. Unclaimed
// events' counters are left to the caller.
func (u *UsageEmitter) writeClaimedBatch(ctx context.Context, batch []queuedUsage, counterTotals map[string]int64) (claimedFailed uint64) {
	pipe := u.rdb.TxPipeline()
	claims := make([]*redis.BoolCmd, len(batch))
	xadds := make([]*redis.StringCmd, 0, len(batch))
	for i, q := range batch {
		if q.claimKey != "" {
			claims[i] = pipe.SetNX(ctx, q.claimKey, "1", q.claimTTL)
		}
		xadds = append(xadds, pipe.XAdd(ctx, u.xaddArgs(q.fields)))
	}
	_, err := pipe.Exec(ctx)
	var failed uint64
	for i, cmd := range xadds {
		if cmd.Err() != nil || cmd.Val() == "" {
			failed++
			if batch[i].claimKey != "" {
				claimedFailed++
			}
			continue
		}
		// claimFirst(nil) is true, so an unclaimed event is excluded here.
		if claims[i] != nil && claimFirst(claims[i]) {
			addIngestCounter(counterTotals, batch[i].counter)
		}
	}
	if err != nil {
		u.log.Warn("usage batch emit failed", "err", err, "failed", failed, "claimed_failed", claimedFailed)
	}
	u.worker.failed.Add(failed)
	u.worker.written.Add(uint64(len(xadds)) - failed)
	return claimedFailed
}

// writeClaimedNow writes one claimed event synchronously (claim and XADD in
// one MULTI/EXEC, under the usage write deadline): the path with no worker,
// and the buffered path's fallback when the event cannot be queued. written
// reports whether XADD returned its entry id; first reports that the event
// was written and its claim was first (SETNX set the key), so its byte
// counter is to be added.
func (u *UsageEmitter) writeClaimedNow(fields map[string]any, claimKey string, claimTTL time.Duration) (written, first bool) {
	ctx, cancel := context.WithTimeout(context.Background(), usageWriteTimeout)
	defer cancel()
	pipe := u.rdb.TxPipeline()
	claim := pipe.SetNX(ctx, claimKey, "1", claimTTL)
	xadd := pipe.XAdd(ctx, u.xaddArgs(fields))
	_, err := pipe.Exec(ctx)
	if err != nil {
		u.log.Warn("usage event emit failed", "err", err)
	}
	written = xadd.Err() == nil && xadd.Val() != ""
	return written, written && claimFirst(claim)
}

// writeClaimedInline is the buffered path's fallback for a claimed event
// that could not be queued (full queue, or the worker closing): a claimed
// storage event is billing and is never dropped, so it is written
// synchronously, as with no worker, and counted. A failed write is a loss
// with its own reason; once Close has stopped the loss reporter it is
// reported at once. When the claim was first and the XADD returned its entry
// id, the entry's byte counter is flushed after the claimed write, outside
// its MULTI/EXEC, under a fresh usage write deadline.
func (u *UsageEmitter) writeClaimedInline(entry usageEntry) {
	fields := entry.evaluate()
	if fields == nil {
		return
	}
	w := u.worker
	if written, first := u.writeClaimedNow(fields, entry.claimKey, entry.claimTTL); written {
		w.written.Add(1)
		u.noteClaimedInline(1, 1)
		if first {
			u.flushEntryCounter(entry)
		}
		return
	}
	w.failed.Add(1)
	w.claimedFailedInline.Add(1)
	u.noteClaimedInline(1, 0)
	select {
	case <-w.lossDone:
		w.loss.report()
	default:
	}
}

// noteClaimedLoss counts n claimed events whose write failed on a path
// outside the worker's own accounting under counter (reported with reason).
// With a worker they are also counted in Failed and reported by the loss
// reporter, at once when Close has stopped it. With no worker there is no
// reporter, so the "usage loss" line is logged at once.
func (u *UsageEmitter) noteClaimedLoss(counter *atomic.Uint64, reason string, n uint64) {
	if u == nil || n == 0 {
		return
	}
	w := u.worker
	if w == nil {
		total := counter.Add(n)
		u.log.Warn("usage loss",
			"reason", reason,
			"claimed_failed_total", total,
			"claimed_failed_delta", n,
			"start_time_seconds", ProcessStart.Unix(),
		)
		return
	}
	w.failed.Add(n)
	counter.Add(n)
	select {
	case <-w.lossDone:
		w.loss.report()
	default:
	}
}

// NoteClaimedShutdownInflight counts n claimed storage records of usage jobs
// a server usage worker was still writing when shutdown stopped waiting for
// it: not known to be written, so reported as a loss with reason
// claimed_shutdown_inflight (the write may still land before the process
// exits). Call it before Close, whose final reading then reports it.
func (u *UsageEmitter) NoteClaimedShutdownInflight(n uint64) {
	if u == nil {
		return
	}
	u.noteClaimedLoss(&u.claimedShutdownInflight, "claimed_shutdown_inflight", n)
}

// NoteClaimedShutdownUndrained counts n claimed storage records of usage
// jobs still queued when shutdown's drain budget ended: never written, so
// reported as a loss with reason claimed_shutdown_undrained. Call it before
// Close, whose final reading then reports it.
func (u *UsageEmitter) NoteClaimedShutdownUndrained(n uint64) {
	if u == nil {
		return
	}
	u.noteClaimedLoss(&u.claimedShutdownUndrained, "claimed_shutdown_undrained", n)
}

// noteClaimedInline counts claimed events sent outside the worker's batches
// (attempted) and those whose XADD returned its entry id (written), and logs
// at every power-of-two attempted total.
func (u *UsageEmitter) noteClaimedInline(attempted, written uint64) {
	w := u.worker
	total := w.claimedInlineAttempted.Add(attempted)
	writtenTotal := w.claimedInlineWritten.Add(written)
	if bits.Len64(total-attempted) != bits.Len64(total) {
		u.log.Warn("usage queue unavailable; claimed usage event sent synchronously",
			"event", "usage_claimed_inline", "attempted", attempted, "written", written,
			"claimed_inline_attempted_total", total, "claimed_inline_written_total", writtenTotal)
	}
}

func (u *UsageEmitter) submit(emit usageFields) {
	u.submitEntry(usageEntry{fields: emit})
}

func (u *UsageEmitter) submitWithCounter(emit usageFields, counter *ingestBytesDelta) {
	u.submitEntry(usageEntry{fields: emit, counter: counter})
}

// submitEntry is submit for an entry that may carry a claim and an ingest
// byte counter.
func (u *UsageEmitter) submitEntry(entry usageEntry) {
	w := u.worker
	if w == nil {
		if entry.claimKey != "" {
			// A claimed event adds its byte counter only when its claim
			// was first and its XADD returned its entry id.
			if fields := entry.evaluate(); fields != nil {
				written, first := u.writeClaimedNow(fields, entry.claimKey, entry.claimTTL)
				if !written {
					u.noteClaimedLoss(&u.claimedFailedUnbuffered, "claimed_unbuffered_write_failed", 1)
				}
				if first {
					u.flushEntryCounter(entry)
				}
			}
			return
		}
		defer u.flushEntryCounter(entry)
		if fields := entry.evaluate(); fields != nil {
			ctx, cancel := context.WithTimeout(context.Background(), usageWriteTimeout)
			defer cancel()
			if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
		return
	}
	w.mu.RLock()
	if w.deadline.IsZero() {
		select {
		case w.queue <- entry:
			w.mu.RUnlock()
			return
		default:
		}
	}
	w.mu.RUnlock()
	// Full queue or closing worker. Unclaimed usage keeps dev's
	// best-effort drop; a claimed event is written now, outside the lock so
	// a slow write never holds up Close.
	if entry.claimKey != "" {
		u.writeClaimedInline(entry)
		return
	}
	u.dropUsage()
}

// submitContext applies backpressure for drain-side dedup events, which never
// carry a claim. Request-path usage goes through submitEntry instead: an
// unclaimed event is best-effort (dropped and counted when the queue is full
// or the worker is closing) and a claimed event is written synchronously by
// its caller. A drain can wait for the bounded worker queue to make room, but
// only until its shared drain deadline or Close; the event is then dropped
// and counted.
func (u *UsageEmitter) submitContext(ctx context.Context, emit usageFields) {
	u.submitContextWithCounter(ctx, emit, nil)
}

func (u *UsageEmitter) submitContextWithCounter(ctx context.Context, emit usageFields, counter *ingestBytesDelta) {
	if u == nil {
		return
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if ctx.Err() != nil {
		u.dropUsage()
		return
	}
	if _, ok := ctx.Deadline(); !ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, usageSubmitTimeout)
		defer cancel()
	}
	w := u.worker
	entry := usageEntry{fields: emit, counter: counter}
	if w == nil {
		if fields := entry.evaluate(); fields != nil {
			if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
		if key, bytes, ok := entry.counterBytes(); ok {
			u.flushIngestCounters(ctx, map[string]int64{key: bytes})
		}
		return
	}

	w.mu.RLock()
	if !w.deadline.IsZero() {
		w.mu.RUnlock()
		u.dropUsage()
		return
	}
	select {
	case w.queue <- entry:
		w.mu.RUnlock()
		return
	default:
	}
	select {
	case w.queue <- entry:
		w.mu.RUnlock()
		return
	case <-ctx.Done():
	case <-w.closing:
	}
	w.mu.RUnlock()
	u.dropUsage()
}

// reportUsageLoss logs one "usage loss" warning per interval in which the
// dropped or failed totals grew past last, and nothing while they are
// unchanged, until ctx ends. It only reads the snapshot, so it never holds up
// ingestion. The line carries totals and deltas only, for log-based alerting,
// plus the process start time: totals reset when the process restarts, so a
// reader compares start_time_seconds before subtracting totals across lines.
// A claimed event whose write failed is also counted under its own reason:
// each reason that grew logs a further "usage loss" line (see logUsageLoss).
func reportUsageLoss(ctx context.Context, last UsageSnapshot, snapshot func() UsageSnapshot, log *slog.Logger, interval time.Duration, start time.Time) {
	newUsageLossReporter(last, snapshot, log, interval, start).run(ctx)
}

// usageLossReporter holds the loss reporter's previous reading. Readings are
// serialised, so the periodic reporter, the final reading at Close and a
// failure reported after the reporter stopped never log the same loss twice.
type usageLossReporter struct {
	mu       sync.Mutex
	last     UsageSnapshot
	snapshot func() UsageSnapshot
	log      *slog.Logger
	interval time.Duration
	start    time.Time
}

func newUsageLossReporter(last UsageSnapshot, snapshot func() UsageSnapshot, log *slog.Logger, interval time.Duration, start time.Time) *usageLossReporter {
	if interval <= 0 {
		interval = usageLossInterval
	}
	return &usageLossReporter{last: last, snapshot: snapshot, log: log, interval: interval, start: start}
}

// run takes one reading per interval until ctx ends.
func (r *usageLossReporter) run(ctx context.Context) {
	ticker := time.NewTicker(r.interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		r.report()
	}
}

// report reads the totals, logs what grew since the previous reading, and
// keeps the reading as the new baseline. The snapshot is read under the lock,
// so a later reading never replaces a newer baseline with an older one.
func (r *usageLossReporter) report() {
	r.mu.Lock()
	defer r.mu.Unlock()
	s := r.snapshot()
	logUsageLoss(r.log, r.last, s, r.interval, r.start)
	r.last = s
}

// usageLossReasons names each claimed-event failure counter. A claimed event
// is billing that ingestion promised never to drop; a failed write is not
// retried or spooled (as with ordinary usage when Redis is unavailable), so
// each one is a loss reported with the path whose write failed.
var usageLossReasons = []struct {
	reason string
	count  func(UsageSnapshot) uint64
}{
	{"claimed_batch_write_failed", func(s UsageSnapshot) uint64 { return s.ClaimedFailedBatch }},
	{"claimed_inline_write_failed", func(s UsageSnapshot) uint64 { return s.ClaimedFailedInline }},
	{"claimed_close_write_failed", func(s UsageSnapshot) uint64 { return s.ClaimedFailedClose }},
	{"claimed_storage_batch_write_failed", func(s UsageSnapshot) uint64 { return s.ClaimedFailedStorage }},
	{"claimed_unbuffered_write_failed", func(s UsageSnapshot) uint64 { return s.ClaimedFailedUnbuffered }},
	{"claimed_shutdown_inflight", func(s UsageSnapshot) uint64 { return s.ClaimedShutdownInflight }},
	{"claimed_shutdown_undrained", func(s UsageSnapshot) uint64 { return s.ClaimedShutdownUndrained }},
}

// logUsageLoss logs the losses between two readings: one aggregate "usage
// loss" line when the dropped or failed totals grew, then one "usage loss"
// line with a reason for each claimed-event failure counter that grew. Claimed
// failures are also in the aggregate failed totals.
func logUsageLoss(log *slog.Logger, last, s UsageSnapshot, interval time.Duration, start time.Time) {
	var droppedDelta, failedDelta uint64
	if s.Dropped > last.Dropped {
		droppedDelta = s.Dropped - last.Dropped
	}
	if s.Failed > last.Failed {
		failedDelta = s.Failed - last.Failed
	}
	if droppedDelta != 0 || failedDelta != 0 {
		log.Warn("usage loss",
			"dropped_total", s.Dropped,
			"failed_total", s.Failed,
			"dropped_delta", droppedDelta,
			"failed_delta", failedDelta,
			"interval_seconds", interval.Seconds(),
			"start_time_seconds", start.Unix(),
		)
	}
	for _, r := range usageLossReasons {
		now, before := r.count(s), r.count(last)
		if now <= before {
			continue
		}
		log.Warn("usage loss",
			"reason", r.reason,
			"claimed_failed_total", now,
			"claimed_failed_delta", now-before,
			"interval_seconds", interval.Seconds(),
			"start_time_seconds", start.Unix(),
		)
	}
}

func (u *UsageEmitter) dropUsage() {
	if u == nil || u.worker == nil {
		return
	}
	n := u.worker.dropped.Add(1)
	if n&(n-1) == 0 {
		u.log.Warn("usage event dropped", "dropped_total", n)
	}
}

// Close stops the loss reporter, rejects new waiters, closes the bounded queue,
// and allows the worker's current pipeline (up to two seconds) plus a further
// two-second drain budget to finish. Unclaimed events still queued after that
// budget are dropped and counted; claimed events still queued are written in
// one further MULTI/EXEC (up to two more seconds). A batch holding a claimed
// event that is in flight when the budget ends keeps its own two-second write
// deadline, so Close can take up to about six seconds. Late unclaimed emissions
// are counted as dropped instead of racing a closed channel; late claimed
// emissions are written synchronously by their caller. A final loss reading
// after the drain reports any loss since the reporter's last reading; a late
// claimed write that fails after that is reported when it fails. The final
// totals are in the close log.
func (u *UsageEmitter) Close() {
	if u == nil || u.worker == nil {
		return
	}
	w := u.worker
	w.stopLoss()
	<-w.lossDone
	w.closingOnce.Do(func() { close(w.closing) })
	w.mu.Lock()
	if w.deadline.IsZero() {
		w.deadline = time.Now().Add(2 * time.Second)
		close(w.queue)
	}
	remaining := time.Until(w.deadline)
	w.mu.Unlock()
	timer := time.AfterFunc(remaining, w.cancel)
	<-w.done
	timer.Stop()
	w.cancel()
	// The reporter stopped before the drain, so one final reading reports
	// any loss since its last reading, the drain's included.
	w.loss.report()
	w.closeLog.Do(func() {
		s := u.UsageSnapshot()
		u.log.Info("usage worker closed", "queued", s.Queued, "written_total", s.Written, "failed_total", s.Failed, "dropped_total", s.Dropped,
			"claimed_inline_attempted_total", s.ClaimedInlineAttempted, "claimed_inline_written_total", s.ClaimedInlineWritten,
			"claimed_failed_total", s.ClaimedFailedBatch+s.ClaimedFailedInline+s.ClaimedFailedClose+s.ClaimedFailedStorage+s.ClaimedFailedUnbuffered+
				s.ClaimedShutdownInflight+s.ClaimedShutdownUndrained)
	})
}
