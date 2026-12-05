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
)

type usageFields func() map[string]any

// Each queued closure holds only immutable billing inputs, never the OTLP payload
// or request context. One worker preserves submission order without blocking ingest.
type usageWorker struct {
	queue       chan usageFields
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

// NewBufferedUsageEmitter starts the collector's best-effort billing worker.
// Close it before releasing the Postgres and Redis clients.
func NewBufferedUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64) *UsageEmitter {
	u := NewUsageEmitter(rdb, pg, log, maxLen)
	if u == nil {
		return nil
	}
	ctx, cancel := context.WithCancel(context.Background())
	w := &usageWorker{
		queue:   make(chan usageFields, usageQueueSize),
		done:    make(chan struct{}),
		closing: make(chan struct{}),
		cancel:  cancel,
	}
	u.worker = w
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
func (u *UsageEmitter) writeBatch(parent context.Context, first usageFields) {
	ctx, cancel := context.WithTimeout(parent, 2*time.Second)
	defer cancel()
	pipe := u.rdb.Pipeline()
	next := first
collect:
	for i := 1; ; i++ {
		if fields := next(); fields != nil {
			pipe.XAdd(ctx, u.xaddArgs(fields))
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

func (u *UsageEmitter) submit(emit usageFields) {
	w := u.worker
	if w == nil {
		if fields := emit(); fields != nil {
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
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
		case w.queue <- emit:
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
	case w.queue <- emit:
		w.mu.RUnlock()
		return
	default:
	}
	select {
	case w.queue <- emit:
		w.mu.RUnlock()
		return
	case <-ctx.Done():
	case <-w.closing:
	}
	w.mu.RUnlock()
	u.dropUsage()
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

// Close rejects new waiters, closes the bounded queue, and allows the worker's
// current pipeline (up to two seconds) plus a further two-second drain budget
// to finish. Late emissions are counted instead of racing a closed channel.
func (u *UsageEmitter) Close() {
	if u == nil || u.worker == nil {
		return
	}
	w := u.worker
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
