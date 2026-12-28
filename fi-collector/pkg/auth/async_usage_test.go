package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"slices"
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
	if got := u.UsageSnapshot(); got.Dropped != 1 || got.Queued != 0 || got.Written != 0 || got.Failed != 0 {
		t.Fatalf("done-context submit snapshot=%+v, want dropped=1 queued=0 written=0 failed=0", got)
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

// A write Redis refuses is counted as failed, never as dropped or written.
func TestBufferedUsageCountsARefusedWriteAsFailedOnly(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	if err := mr.Set(usageStreamKey, "not-a-stream"); err != nil {
		t.Fatal(err)
	}
	// A string at the stream key makes every XADD fail with WRONGTYPE.
	err := rdb.XAdd(context.Background(), &redis.XAddArgs{Stream: usageStreamKey, Values: map[string]any{"probe": "1"}}).Err()
	if err == nil || !strings.Contains(err.Error(), "WRONGTYPE") {
		t.Fatalf("XADD on a string key: err=%v, want WRONGTYPE", err)
	}
	setTracingMode(t, rdb, "org", "storage")
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)

	u.EmitIngestion("org", 1, 1, 100, "")
	// It waits for Redis, and is a failure only when it is given up.
	waitFor(t, func() bool { return u.UsageSnapshot().Kept == 1 })
	if got := u.UsageSnapshot(); got.Failed != 0 {
		t.Fatalf("an event that waits counts as failed: %+v", got)
	}
	u.Close()
	if got := u.UsageSnapshot(); got.Failed != 1 || got.Dropped != 0 || got.Written != 0 || got.Kept != 0 {
		t.Fatalf("refused write snapshot=%+v, want failed=1 dropped=0 written=0 kept=0", got)
	}
}

// lockedLog is a log sink the test can read while a goroutine writes to it.
type lockedLog struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *lockedLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

// records returns the JSON log records whose message is msg.
func (l *lockedLog) records(t *testing.T, msg string) []map[string]any {
	t.Helper()
	l.mu.Lock()
	raw := bytes.Clone(l.buf.Bytes())
	l.mu.Unlock()
	var out []map[string]any
	for _, line := range bytes.Split(bytes.TrimSpace(raw), []byte("\n")) {
		if len(line) == 0 {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatalf("log line is not JSON: %s", line)
		}
		if rec["msg"] == msg {
			out = append(out, rec)
		}
	}
	return out
}

// lossSource is a usage snapshot that counts its reads. The test reads the
// baseline once and the reporter reads it once per interval, so a read count
// marks how many intervals it has finished.
type lossSource struct {
	mu    sync.Mutex
	snap  UsageSnapshot
	reads int
}

func (s *lossSource) snapshot() UsageSnapshot {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.reads++
	return s.snap
}

// set replaces the totals and returns the read count so far: every later
// read sees the new totals.
func (s *lossSource) set(snap UsageSnapshot) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.snap = snap
	return s.reads
}

// waitReads waits for read n. The reporter handles one interval at a time, so
// every interval before that read has finished, its log line included.
func (s *lossSource) waitReads(t *testing.T, n int) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		s.mu.Lock()
		reads := s.reads
		s.mu.Unlock()
		if reads >= n {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("reporter read the snapshot %d times, want %d", reads, n)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestUsageLossReporterLogsOnlyIncreases(t *testing.T) {
	src := &lossSource{snap: UsageSnapshot{Written: 4, Dropped: 2, Failed: 1}}
	logs := &lockedLog{}
	const interval = 5 * time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	baseline := src.snapshot()
	start := time.Unix(1700000000, 0)
	done := make(chan struct{})
	go func() {
		defer close(done)
		reportUsageLoss(ctx, baseline, src.snapshot, slog.New(slog.NewJSONHandler(logs, nil)), interval, start)
	}()

	// Totals carried in from before the start are the baseline, not a loss.
	src.waitReads(t, 5)
	if got := logs.records(t, "usage loss"); len(got) != 0 {
		t.Fatalf("unchanged totals logged %v", got)
	}
	// More writes alone are not a loss.
	src.waitReads(t, src.set(UsageSnapshot{Written: 9, Dropped: 2, Failed: 1})+4)
	if got := logs.records(t, "usage loss"); len(got) != 0 {
		t.Fatalf("written-only change logged %v", got)
	}

	want := []map[string]float64{
		{"dropped_total": 5, "failed_total": 1, "dropped_delta": 3, "failed_delta": 0},
		{"dropped_total": 5, "failed_total": 4, "dropped_delta": 0, "failed_delta": 3},
	}
	for i, snap := range []UsageSnapshot{{Written: 9, Dropped: 5, Failed: 1}, {Written: 9, Dropped: 5, Failed: 4}} {
		r := src.set(snap)
		// The interval that sees the increase logs once; later ones do not.
		src.waitReads(t, r+5)
		got := logs.records(t, "usage loss")
		if len(got) != i+1 {
			t.Fatalf("after increase %d: %d usage loss lines, want %d: %v", i+1, len(got), i+1, got)
		}
		rec := got[i]
		keys := make([]string, 0, len(rec))
		for k := range rec {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		if wantKeys := []string{"dropped_delta", "dropped_total", "failed_delta", "failed_total", "interval_seconds", "level", "msg", "start_time_seconds", "time"}; !slices.Equal(keys, wantKeys) {
			t.Fatalf("usage loss fields = %v, want %v", keys, wantKeys)
		}
		if rec["level"] != "WARN" || rec["interval_seconds"] != interval.Seconds() || rec["start_time_seconds"] != float64(start.Unix()) {
			t.Fatalf("usage loss line = %v", rec)
		}
		for k, v := range want[i] {
			if rec[k] != v {
				t.Errorf("after increase %d: %s = %v, want %v", i+1, k, rec[k], v)
			}
		}
	}

	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("loss reporter did not stop after cancel")
	}
}

// The emitter starts the reporter with its worker and Close stops it.
func TestBufferedUsageLossReporterStopsOnClose(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	logs := &lockedLog{}
	u := newBufferedUsageEmitter(rdb, nil, slog.New(slog.NewJSONHandler(logs, nil)), 0, 5*time.Millisecond)
	defer u.Close()

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	u.submitContext(ctx, func() map[string]any { return map[string]any{"event": "must-not-enqueue"} })
	deadline := time.Now().Add(5 * time.Second)
	for len(logs.records(t, "usage loss")) == 0 {
		if time.Now().After(deadline) {
			t.Fatal("drop not reported as usage loss")
		}
		time.Sleep(time.Millisecond)
	}
	if got := logs.records(t, "usage loss"); len(got) != 1 || got[0]["dropped_delta"] != float64(1) || got[0]["dropped_total"] != float64(1) || got[0]["failed_delta"] != float64(0) {
		t.Fatalf("usage loss lines = %v", got)
	}
	u.Close()
	select {
	case <-u.worker.lossDone:
	default:
		t.Fatal("loss reporter still running after Close")
	}
}
