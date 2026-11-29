package auth

import (
	"context"
	"log/slog"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

// slowUsageRTT models network latency, not Redis command execution time:
// a standalone XADD and a pipeline of XADDs each pay one round trip.
type slowUsageRTT struct{ delay time.Duration }

func (h slowUsageRTT) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h slowUsageRTT) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "xadd" {
			time.Sleep(h.delay)
		}
		return next(ctx, cmd)
	}
}

func (h slowUsageRTT) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		if len(cmds) > 0 && cmds[0].Name() == "xadd" {
			time.Sleep(h.delay)
		}
		return next(ctx, cmds)
	}
}

func TestBufferedUsageSlowRedisThroughput(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	rdb.AddHook(slowUsageRTT{20 * time.Millisecond})
	setTracingMode(t, rdb, "org", "storage")
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
	defer u.Close()

	// Synthetic per-pod load: 200 accepted requests/s for 2 seconds. A
	// serial worker at 20 ms RTT writes at most 100 of these 400 events
	// during intake, overflowing its 256-slot queue before shutdown.
	const count = 400
	start := time.Now()
	for i := 0; i < count; i++ {
		time.Sleep(time.Until(start.Add(time.Duration(i) * 5 * time.Millisecond)))
		u.EmitIngestion("org", 1, 1, int64(i+1), "")
	}
	u.Close()
	if n := u.worker.dropped.Load(); n != 0 {
		t.Fatalf("dropped %d events during Redis slowdown", n)
	}
	if got, err := rdb.XLen(context.Background(), usageStreamKey).Result(); err != nil || got != count {
		t.Fatalf("stream length = %d, err = %v; want %d", got, err, count)
	}
}
