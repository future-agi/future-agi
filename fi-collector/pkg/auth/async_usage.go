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

const usageBatchSize = 128

type usageFields func() map[string]any

// Each queued closure holds only immutable billing inputs, never the OTLP payload
// or request context. One worker preserves submission order without blocking ingest.
type usageWorker struct {
	queue    chan usageFields
	done     chan struct{}
	cancel   context.CancelFunc
	mu       sync.Mutex
	deadline time.Time
	dropped  atomic.Uint64
}

// NewBufferedUsageEmitter starts the collector's best-effort billing worker.
// Close it before releasing the Postgres and Redis clients.
func NewBufferedUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64) *UsageEmitter {
	u := NewUsageEmitter(rdb, pg, log, maxLen)
	if u == nil {
		return nil
	}
	ctx, cancel := context.WithCancel(context.Background())
	w := &usageWorker{queue: make(chan usageFields, usageQueueSize), done: make(chan struct{}), cancel: cancel}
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
	if cmds, err := pipe.Exec(ctx); err != nil {
		// A command-level Redis error doesn't invalidate sibling replies.
		for _, cmd := range cmds {
			if err := cmd.Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
	}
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
	w.mu.Lock()
	if w.deadline.IsZero() {
		select {
		case w.queue <- emit:
			w.mu.Unlock()
			return
		default:
		}
	}
	w.mu.Unlock()
	u.dropUsage()
}

func (u *UsageEmitter) dropUsage() {
	n := u.worker.dropped.Add(1)
	if n&(n-1) == 0 {
		u.log.Warn("usage event dropped", "dropped_total", n)
	}
}

// Close drains the bounded queue, allowing at most two seconds of additional
// Redis work. Late emissions are counted instead of racing a closed channel.
func (u *UsageEmitter) Close() {
	if u == nil || u.worker == nil {
		return
	}
	w := u.worker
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
}
