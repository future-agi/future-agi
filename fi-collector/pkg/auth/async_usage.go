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

// Each queued closure holds only immutable billing inputs, never the OTLP payload
// or request context. One worker preserves submission order without blocking ingest.
type usageWorker struct {
	queue    chan func(context.Context)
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
	w := &usageWorker{queue: make(chan func(context.Context), usageQueueSize), done: make(chan struct{}), cancel: cancel}
	u.worker = w
	go func() {
		defer close(w.done)
		for emit := range w.queue {
			if ctx.Err() != nil {
				u.dropUsage()
				continue
			}
			w.mu.Lock()
			deadline := w.deadline
			w.mu.Unlock()
			if deadline.IsZero() {
				emitWithDeadline(ctx, emit)
			} else {
				drainCtx, stop := context.WithDeadline(ctx, deadline)
				emit(drainCtx)
				stop()
			}
		}
	}()
	return u
}

func emitWithDeadline(parent context.Context, emit func(context.Context)) {
	ctx, cancel := context.WithTimeout(parent, 2*time.Second)
	defer cancel()
	emit(ctx)
}

func (u *UsageEmitter) submit(emit func(context.Context)) {
	w := u.worker
	if w == nil {
		emitWithDeadline(context.Background(), emit)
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
