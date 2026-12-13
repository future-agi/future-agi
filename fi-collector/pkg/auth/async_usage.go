package auth

import (
	"context"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageBatchSize     = 128
	usageSubmitTimeout = 5 * time.Second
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

type usageQueueItem struct {
	emit    usageFields
	counter *ingestBytesDelta
}

// Each queued closure holds only immutable billing inputs, never the OTLP payload
// or request context. One worker preserves submission order without blocking ingest.
type usageWorker struct {
	queue       chan usageQueueItem
	done        chan struct{}
	closing     chan struct{}
	closingOnce sync.Once
	cancel      context.CancelFunc
	mu          sync.RWMutex
	deadline    time.Time
	dropped     atomic.Uint64
	written     atomic.Uint64
	failed      atomic.Uint64
	closeLog    sync.Once
	stopLoss    context.CancelFunc
	lossDone    chan struct{}
}

// UsageSnapshot reports the current queue depth (excluding the in-flight batch)
// and process-lifetime outcomes for the buffered billing worker.
type UsageSnapshot struct {
	Queued  int    `json:"queued"`
	Written uint64 `json:"written"`
	Failed  uint64 `json:"failed"`
	Dropped uint64 `json:"dropped"`
}

func (u *UsageEmitter) UsageSnapshot() UsageSnapshot {
	if u == nil || u.worker == nil {
		return UsageSnapshot{}
	}
	w := u.worker
	return UsageSnapshot{Queued: len(w.queue), Written: w.written.Load(), Failed: w.failed.Load(), Dropped: w.dropped.Load()}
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
		queue:    make(chan usageQueueItem, usageQueueSize),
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
		for first := range w.queue {
			if ctx.Err() != nil {
				u.dropUsage()
				continue
			}
			u.writeBatch(ctx, first)
		}
	}()
	return u
}

// Drain only the available backlog: an isolated event never waits to form a batch.
func (u *UsageEmitter) writeBatch(parent context.Context, first usageQueueItem) {
	ctx, cancel := context.WithTimeout(parent, 2*time.Second)
	defer cancel()
	pipe := u.rdb.Pipeline()
	counterTotals := make(map[string]int64)
	next := first
collect:
	for i := 1; ; i++ {
		if next.emit != nil {
			if fields := next.emit(); fields != nil {
				pipe.XAdd(ctx, u.xaddArgs(fields))
			}
		}
		if next.counter != nil && next.counter.bytes > 0 {
			counterTotals[next.counter.key] += next.counter.bytes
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
		// Fall back to standard EXPIRE only for keys whose INCRBY succeeded and
		// whose EXPIRE NX command was rejected as unsupported by Redis/miniredis.
		// Never blindly replay INCRBY on ambiguous network/timeout errors.
		fallback := u.rdb.Pipeline()
		var fallbackCount int
		var incrFailed uint64
		for i, item := range items {
			incrIdx := i * 2
			expIdx := incrIdx + 1
			incrErr := error(nil)
			if incrIdx < len(cmds) {
				incrErr = cmds[incrIdx].Err()
			} else {
				incrErr = err
			}
			if incrErr != nil {
				incrFailed++
				u.log.Warn("observe ingest counter increment failed", "key", item.key, "err", incrErr)
				continue
			}
			if expIdx < len(cmds) && cmds[expIdx].Err() != nil {
				fallback.Expire(ctx, item.key, observeIngestCounterTTL)
				fallbackCount++
			}
		}
		if fallbackCount > 0 {
			if _, fbErr := fallback.Exec(ctx); fbErr != nil {
				u.log.Warn("observe ingest counter ttl fallback failed", "err", fbErr)
				if u.worker != nil {
					u.worker.failed.Add(uint64(fallbackCount))
				}
			}
		}
		if incrFailed > 0 && u.worker != nil {
			u.worker.failed.Add(incrFailed)
		}
	}
}

func (u *UsageEmitter) submit(emit usageFields) {
	u.submitWithCounter(emit, nil)
}

func (u *UsageEmitter) submitWithCounter(emit usageFields, counter *ingestBytesDelta) {
	w := u.worker
	if w == nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if fields := emit(); fields != nil {
			if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
		if counter != nil && counter.bytes > 0 {
			u.flushIngestCounters(ctx, map[string]int64{counter.key: counter.bytes})
		}
		return
	}
	item := usageQueueItem{emit: emit, counter: counter}
	w.mu.RLock()
	if w.deadline.IsZero() {
		select {
		case w.queue <- item:
			w.mu.RUnlock()
			return
		default:
		}
	}
	w.mu.RUnlock()
	u.dropUsage()
}

// submitContext applies backpressure for drain-side dedup events. Ordinary
// request-path usage remains best-effort via submit; a drain can wait for the
// bounded worker queue to make room, but only until its shared drain deadline.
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
	if w == nil {
		if fields := emit(); fields != nil {
			if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
		if counter != nil && counter.bytes > 0 {
			u.flushIngestCounters(ctx, map[string]int64{counter.key: counter.bytes})
		}
		return
	}

	item := usageQueueItem{emit: emit, counter: counter}
	w.mu.RLock()
	if !w.deadline.IsZero() {
		w.mu.RUnlock()
		u.dropUsage()
		return
	}
	select {
	case w.queue <- item:
		w.mu.RUnlock()
		return
	default:
	}
	select {
	case w.queue <- item:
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
// two-second drain budget to finish. Late emissions are counted instead of
// racing a closed channel; the final totals are in the close log.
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
