package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	miniredisserver "github.com/alicebob/miniredis/v2/server"
	"github.com/redis/go-redis/v9"
)

func TestBufferedUsageSnapshotAndCloseTotals(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	var logs bytes.Buffer
	u := NewBufferedUsageEmitter(rdb, nil, slog.New(slog.NewJSONHandler(&logs, nil)), 0)
	started, release := make(chan struct{}), make(chan struct{})
	valid := func() map[string]any { return map[string]any{"event": "test"} }
	u.submit(func() map[string]any {
		close(started)
		<-release
		return valid()
	})
	<-started
	// A malformed XADD fails without invalidating its siblings; a nil entry
	// intentionally emits no command and must not be counted as a write.
	u.submit(func() map[string]any { return map[string]any{} })
	u.submit(func() map[string]any { return nil })
	for i := 2; i < usageQueueSize+3; i++ {
		u.submit(valid)
	}
	if got := u.UsageSnapshot(); got != (UsageSnapshot{Queued: usageQueueSize, Dropped: 3}) {
		t.Errorf("snapshot before drain = %+v", got)
	}
	close(release)
	u.Close()
	u.Close()
	want := UsageSnapshot{Written: usageQueueSize - 1, Failed: 1, Dropped: 3}
	if got := u.UsageSnapshot(); got != want {
		t.Fatalf("drained snapshot = %+v, want %+v", got, want)
	}
	closeLogs := 0
	for _, line := range bytes.Split(bytes.TrimSpace(logs.Bytes()), []byte("\n")) {
		var rec struct {
			Message string `json:"msg"`
			Queued  *int   `json:"queued"`
			Written uint64 `json:"written_total"`
			Failed  uint64 `json:"failed_total"`
			Dropped uint64 `json:"dropped_total"`
		}
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatal(err)
		}
		if rec.Message == "usage worker closed" {
			closeLogs++
			if rec.Queued == nil || *rec.Queued != 0 || rec.Written != want.Written || rec.Failed != want.Failed || rec.Dropped != want.Dropped {
				t.Errorf("unexpected close log: %s", line)
			}
		}
	}
	if closeLogs != 1 {
		t.Errorf("got %d close logs, want one", closeLogs)
	}
}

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

func TestExpiredDedupDrainContextDoesNotEnqueueDefaultStorageMode(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 100)
	defer u.Close()

	ctx, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	u.EmitIngestionDedupContext(ctx, "cold-events-org", 1, 1, 100, 90, 10, 10, 1, 0, true, "cold-event")
	u.Close()
	if got := u.UsageSnapshot(); got.Dropped != 1 || got.Written != 0 {
		t.Fatalf("expired drain event snapshot=%+v, want dropped=1 written=0", got)
	}
	if got, err := rdb.XLen(context.Background(), usageStreamKey).Result(); err != nil || got != 0 {
		t.Fatalf("expired drain context enqueued %d events, err=%v; want no event", got, err)
	}
}

func TestSubmitContextDropsAnAlreadyExpiredDrain(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 100)
	defer u.Close()

	ctx, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	u.submitContext(ctx, func() map[string]any { return map[string]any{"event": "must-not-enqueue"} })
	if got := u.UsageSnapshot(); got.Dropped != 1 || got.Queued != 0 || got.Written != 0 {
		t.Fatalf("expired submit snapshot=%+v, want dropped=1 queued=0 written=0", got)
	}
	if got, err := rdb.XLen(context.Background(), usageStreamKey).Result(); err != nil || got != 0 {
		t.Fatalf("expired submit enqueued %d events, err=%v; want no event", got, err)
	}
}

func TestSubmitContextDropsWhenContextIsAlreadyDone(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 100)
	defer u.Close()

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	u.submitContext(ctx, func() map[string]any { return map[string]any{"event": "must-not-enqueue"} })
	if got := u.UsageSnapshot(); got.Dropped != 1 || got.Queued != 0 || got.Written != 0 {
		t.Fatalf("done-context submit snapshot=%+v, want dropped=1 queued=0 written=0", got)
	}
	if got, err := rdb.XLen(context.Background(), usageStreamKey).Result(); err != nil || got != 0 {
		t.Fatalf("done context enqueued %d events, err=%v; want no event", got, err)
	}
}

func TestDedupUsageDropsIfContextExpiresDuringBillingModeLookup(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 100)
	defer u.Close()

	started, release := make(chan struct{}), make(chan struct{})
	var once, startedOnce sync.Once
	defer once.Do(func() { close(release) })
	mr.Server().SetPreHook(func(_ *miniredisserver.Peer, cmd string, _ ...string) bool {
		if strings.EqualFold(cmd, "get") {
			startedOnce.Do(func() { close(started) })
			<-release
		}
		return false
	})
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	done := make(chan struct{})
	go func() {
		u.EmitIngestionDedupContext(ctx, "cold-events-org", 1, 1, 100, 90, 10, 10, 1, 0, true, "cold-event")
		close(done)
	}()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("billing-mode Redis GET did not begin")
	}
	<-ctx.Done()
	once.Do(func() { close(release) })
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("dedup emission did not finish after billing-mode lookup deadline")
	}
	u.Close()
	if got := u.UsageSnapshot(); got.Dropped != 1 || got.Queued != 0 || got.Written != 0 {
		t.Fatalf("expired lookup snapshot=%+v, want dropped=1 queued=0 written=0", got)
	}
	if got, err := rdb.XLen(context.Background(), usageStreamKey).Result(); err != nil || got != 0 {
		t.Fatalf("expired lookup enqueued %d events, err=%v; want no event", got, err)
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

	// Synthetic per-pod load: 200 accepted requests/s for 2 seconds. The
	// pipeline drains accepted work in batches; shutdown must flush any backlog
	// that remains after intake.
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
