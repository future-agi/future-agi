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
)

// ProcessStart is when the collector process started. The admin /metrics
// endpoint and the usage loss line both report it, so a log line and a metric
// sample from the same process carry the same value.
var ProcessStart = time.Now()

type usageFields func() map[string]any

// usageEntry is one queued event. A non-empty claimKey is written as
// SET claimKey "1" NX EX claimTTL in the same MULTI/EXEC as the event's XADD
// (BilledClaim), so the event is never written unclaimed.
type usageEntry struct {
	fields   usageFields
	claimKey string
	claimTTL time.Duration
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
	// claimedInline counts claimed events written outside the worker's
	// batches instead of being dropped: synchronously by the caller (queue
	// full, or the worker closing), or still queued at the close deadline.
	claimedInline atomic.Uint64
	closeLog      sync.Once
	stopLoss      context.CancelFunc
	lossDone      chan struct{}
}

// UsageSnapshot reports the current queue depth (excluding the in-flight batch)
// and process-lifetime outcomes for the buffered billing worker.
type UsageSnapshot struct {
	Queued  int    `json:"queued"`
	Written uint64 `json:"written"`
	Failed  uint64 `json:"failed"`
	Dropped uint64 `json:"dropped"`
	// ClaimedInline: claimed events written outside the worker's batches
	// (queue full, worker closing, or still queued at the close deadline)
	// instead of being dropped. They are also in Written/Failed.
	ClaimedInline uint64 `json:"claimed_inline"`
}

func (u *UsageEmitter) UsageSnapshot() UsageSnapshot {
	if u == nil || u.worker == nil {
		return UsageSnapshot{}
	}
	w := u.worker
	return UsageSnapshot{Queued: len(w.queue), Written: w.written.Load(), Failed: w.failed.Load(), Dropped: w.dropped.Load(), ClaimedInline: w.claimedInline.Load()}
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
	u.worker = w
	go func() {
		defer close(w.lossDone)
		// A new worker's totals are zero, so a loss before this goroutine
		// first runs is still reported.
		reportUsageLoss(lossCtx, UsageSnapshot{}, u.UsageSnapshot, u.log, lossInterval, ProcessStart)
	}()
	go func() {
		defer close(w.done)
		// Claimed events still queued once the close deadline cancelled
		// ctx are not dropped: they are written after the loop in one
		// MULTI/EXEC under a fresh usage deadline.
		var leftover []queuedUsage
		for first := range w.queue {
			if ctx.Err() != nil {
				if first.claimKey == "" {
					u.dropUsage()
					continue
				}
				if fields := first.fields(); fields != nil {
					leftover = append(leftover, queuedUsage{fields: fields, claimKey: first.claimKey, claimTTL: first.claimTTL})
				}
				continue
			}
			u.writeBatch(ctx, first)
		}
		if len(leftover) > 0 {
			lctx, lcancel := context.WithTimeout(context.Background(), usageWriteTimeout)
			u.writeClaimedBatch(lctx, leftover)
			lcancel()
			u.noteClaimedInline(uint64(len(leftover)))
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
	next := first
collect:
	for i := 1; ; i++ {
		if fields := next.fields(); fields != nil {
			batch = append(batch, queuedUsage{fields: fields, claimKey: next.claimKey, claimTTL: next.claimTTL})
			claimed = claimed || next.claimKey != ""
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
		// deadline does not cancel.
		cctx, ccancel := context.WithTimeout(context.WithoutCancel(parent), usageWriteTimeout)
		defer ccancel()
		u.writeClaimedBatch(cctx, batch)
		return
	}
	pipe := u.rdb.Pipeline()
	for _, q := range batch {
		pipe.XAdd(ctx, u.xaddArgs(q.fields))
	}
	cmds, err := pipe.Exec(ctx)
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

// queuedUsage is an evaluated usageEntry in a worker batch.
type queuedUsage struct {
	fields   map[string]any
	claimKey string
	claimTTL time.Duration
}

// writeClaimedBatch writes a batch holding at least one claimed event as one
// MULTI/EXEC, in submission order, each claim just before its XADD. Only
// XADDs are counted; an XADD counts as written only when it returned its
// entry id (a transport failure can leave every command without its own
// error).
func (u *UsageEmitter) writeClaimedBatch(ctx context.Context, batch []queuedUsage) {
	pipe := u.rdb.TxPipeline()
	xadds := make([]*redis.StringCmd, 0, len(batch))
	for _, q := range batch {
		if q.claimKey != "" {
			pipe.SetNX(ctx, q.claimKey, "1", q.claimTTL)
		}
		xadds = append(xadds, pipe.XAdd(ctx, u.xaddArgs(q.fields)))
	}
	_, err := pipe.Exec(ctx)
	var failed uint64
	for _, cmd := range xadds {
		if cmd.Err() != nil || cmd.Val() == "" {
			failed++
		}
	}
	if err != nil {
		u.log.Warn("usage batch emit failed", "err", err, "failed", failed)
	}
	u.worker.failed.Add(failed)
	u.worker.written.Add(uint64(len(xadds)) - failed)
}

// writeClaimedNow writes one claimed event synchronously (claim and XADD in
// one MULTI/EXEC, under the usage write deadline): the path with no worker,
// and the buffered path's fallback when the event cannot be queued. It
// reports whether XADD returned its entry id.
func (u *UsageEmitter) writeClaimedNow(fields map[string]any, claimKey string, claimTTL time.Duration) bool {
	ctx, cancel := context.WithTimeout(context.Background(), usageWriteTimeout)
	defer cancel()
	pipe := u.rdb.TxPipeline()
	pipe.SetNX(ctx, claimKey, "1", claimTTL)
	xadd := pipe.XAdd(ctx, u.xaddArgs(fields))
	_, err := pipe.Exec(ctx)
	if err != nil {
		u.log.Warn("usage event emit failed", "err", err)
	}
	return xadd.Err() == nil && xadd.Val() != ""
}

// writeClaimedInline is the buffered path's fallback for a claimed event
// that could not be queued (full queue, or the worker closing): a claimed
// storage event is billing and is never dropped, so it is written
// synchronously, as with no worker, and counted.
func (u *UsageEmitter) writeClaimedInline(entry usageEntry) {
	fields := entry.fields()
	if fields == nil {
		return
	}
	w := u.worker
	if u.writeClaimedNow(fields, entry.claimKey, entry.claimTTL) {
		w.written.Add(1)
	} else {
		w.failed.Add(1)
	}
	u.noteClaimedInline(1)
}

// noteClaimedInline counts claimed events written outside the worker queue
// and logs at every power-of-two total.
func (u *UsageEmitter) noteClaimedInline(n uint64) {
	w := u.worker
	total := w.claimedInline.Add(n)
	if bits.Len64(total-n) != bits.Len64(total) {
		u.log.Warn("usage queue unavailable; claimed usage event written synchronously",
			"event", "usage_claimed_inline", "count", n, "claimed_inline_total", total)
	}
}

func (u *UsageEmitter) submit(emit usageFields) {
	u.submitEntry(usageEntry{fields: emit})
}

// submitEntry is submit for an entry that may carry a claim.
func (u *UsageEmitter) submitEntry(entry usageEntry) {
	w := u.worker
	if w == nil {
		if fields := entry.fields(); fields != nil {
			if entry.claimKey != "" {
				u.writeClaimedNow(fields, entry.claimKey, entry.claimTTL)
				return
			}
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

// submitContext applies backpressure for drain-side dedup events. Ordinary
// request-path usage remains best-effort via submit; a drain can wait for the
// bounded worker queue to make room, but only until its shared drain deadline.
func (u *UsageEmitter) submitContext(ctx context.Context, emit usageFields) {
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
	if w == nil {
		fields := emit()
		if fields == nil {
			return
		}
		if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
			u.log.Warn("usage event emit failed", "err", err)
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
	case w.queue <- usageEntry{fields: emit}:
		w.mu.RUnlock()
		return
	default:
	}
	select {
	case w.queue <- usageEntry{fields: emit}:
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
func reportUsageLoss(ctx context.Context, last UsageSnapshot, snapshot func() UsageSnapshot, log *slog.Logger, interval time.Duration, start time.Time) {
	if interval <= 0 {
		interval = usageLossInterval
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		s := snapshot()
		var droppedDelta, failedDelta uint64
		if s.Dropped > last.Dropped {
			droppedDelta = s.Dropped - last.Dropped
		}
		if s.Failed > last.Failed {
			failedDelta = s.Failed - last.Failed
		}
		last = s
		if droppedDelta == 0 && failedDelta == 0 {
			continue
		}
		log.Warn("usage loss",
			"dropped_total", s.Dropped,
			"failed_total", s.Failed,
			"dropped_delta", droppedDelta,
			"failed_delta", failedDelta,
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
// emissions are written synchronously by their caller. The final totals are
// in the close log.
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
	w.closeLog.Do(func() {
		s := u.UsageSnapshot()
		u.log.Info("usage worker closed", "queued", s.Queued, "written_total", s.Written, "failed_total", s.Failed, "dropped_total", s.Dropped)
	})
}
