package auth

import (
	"context"
	"fmt"
	"log/slog"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	redisserver "github.com/alicebob/miniredis/v2/server"
	"github.com/redis/go-redis/v9"
)

// failOpenOrg is a Redis store whose counters are already at every cap for
// one org, so any check that reads them refuses.
func failOpenOrg(t *testing.T, orgID, plan string) (*miniredis.Miniredis, *redis.Client, *Metering) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := NewRedisClient(mr.Addr(), "")
	t.Cleanup(func() { _ = rdb.Close() })
	now := time.Now().UTC()
	for k, v := range map[string]string{
		"plan:" + orgID:                               plan,
		"tracing_billing_mode:" + orgID:               "storage",
		ObserveIngestKey(orgID, now):                  "1000000000",
		MonthlyUsageKey(orgID, "storage", now):        fmt.Sprint(int64(50 * 1024 * 1024 * 1024)),
		MonthlyUsageKey(orgID, "tracing_events", now): "50000",
	} {
		if err := mr.Set(k, v); err != nil {
			t.Fatal(err)
		}
	}
	return mr, rdb, NewMetering(rdb, nil, slog.Default())
}

// checkEntryPoints runs every admission check the collector makes.
func checkEntryPoints(m *Metering, orgID string) map[string]CheckResult {
	ctx := context.Background()
	return map[string]CheckResult{
		"CheckUsage":         m.CheckUsage(ctx, orgID, "tracing_event", 1),
		"CheckIngest":        m.CheckIngest(ctx, orgID, 1),
		"CheckIngestPayload": m.CheckIngestPayload(ctx, orgID, 2, 4096),
		"CheckIngestBytes":   m.CheckIngestBytes(ctx, orgID, 4096),
	}
}

// When the Redis usage counter store errors, is down, or hangs, every
// admission check admits the action unchecked (fail open), whatever the plan,
// promptly, and counts it.
func TestQuotaChecksFailOpenOnCounterStoreErrorsForEveryPlan(t *testing.T) {
	faults := map[string]func(t *testing.T, mr *miniredis.Miniredis){
		"error": func(_ *testing.T, mr *miniredis.Miniredis) { mr.SetError("ERR injected outage") },
		"down":  func(_ *testing.T, mr *miniredis.Miniredis) { mr.Close() },
		"hung": func(t *testing.T, mr *miniredis.Miniredis) {
			release := make(chan struct{})
			var once sync.Once
			t.Cleanup(func() { once.Do(func() { close(release) }) })
			mr.Server().SetPreHook(func(*redisserver.Peer, string, ...string) bool { <-release; return false })
		},
	}
	for _, plan := range []string{"free", "developer", "team", "enterprise"} {
		for name, fault := range faults {
			t.Run(plan+"/"+name, func(t *testing.T) {
				orgID := "org-fail-open-" + plan
				mr, _, m := failOpenOrg(t, orgID, plan)
				if hardCapPlans[plan] {
					if r := m.CheckIngestBytes(context.Background(), orgID, 1); r.Allowed || r.ErrorCode != "FREE_TIER_LIMIT" {
						t.Fatalf("with Redis up, a %s org at the cap must be refused, got %+v", plan, r)
					}
				}
				fault(t, mr)
				before := QuotaChecksFailedOpen()
				start := time.Now()
				for entry, r := range checkEntryPoints(m, orgID) {
					if !r.Allowed || !r.Unchecked || r.Unavailable || r.ErrorCode != "" {
						t.Errorf("%s with Redis %s: got %+v, want allowed unchecked", entry, name, r)
					}
				}
				if took := time.Since(start); took > 2*time.Second {
					t.Errorf("four checks with Redis %s took %v, want each bounded by the Redis timeout", name, took)
				}
				if got := QuotaChecksFailedOpen() - before; got < 4 {
					t.Errorf("fail-open counter moved by %d, want at least 4", got)
				}
			})
		}
	}
}

// With a readable counter the cap is enforced as before, also right after a
// Redis outage ends: a hard-cap org at the cap is refused, admitted unchecked
// only while Redis errors, and refused again once it answers.
func TestQuotaCapEnforcedWhenCounterIsReadable(t *testing.T) {
	for _, plan := range []string{"free", "developer"} {
		t.Run(plan, func(t *testing.T) {
			orgID := "org-cap-" + plan
			mr, _, m := failOpenOrg(t, orgID, plan)
			ctx := context.Background()

			refused := func(stage string) {
				t.Helper()
				if r := m.CheckIngestBytes(ctx, orgID, 1); r.Allowed || r.Unchecked || r.ErrorCode != "FREE_TIER_LIMIT" {
					t.Fatalf("%s: byte cap got %+v, want FREE_TIER_LIMIT", stage, r)
				}
				if r := m.CheckUsage(ctx, orgID, "tracing_event", 1); r.Allowed || r.Unchecked || r.ErrorCode != "FREE_TIER_LIMIT" {
					t.Fatalf("%s: event cap got %+v, want FREE_TIER_LIMIT", stage, r)
				}
			}
			refused("before the outage")

			mr.SetError("ERR injected outage")
			if r := m.CheckIngestBytes(ctx, orgID, 1); !r.Allowed || !r.Unchecked {
				t.Fatalf("during the outage: got %+v, want allowed unchecked", r)
			}

			mr.SetError("")
			refused("after the outage")

			// Under the cap with a readable counter: admitted and checked.
			if err := mr.Set(ObserveIngestKey(orgID, time.Now().UTC()), "999999000"); err != nil {
				t.Fatal(err)
			}
			if r := m.CheckIngestBytes(ctx, orgID, 1000); !r.Allowed || r.Unchecked {
				t.Fatalf("under the cap: got %+v, want allowed and checked", r)
			}
			if r := m.CheckIngestBytes(ctx, orgID, 1001); r.Allowed || r.ErrorCode != "FREE_TIER_LIMIT" {
				t.Fatalf("one byte over the cap: got %+v, want FREE_TIER_LIMIT", r)
			}
		})
	}
}

// A pause flag that is read and set still refuses, even when a later flag
// read would fail.
func TestReadablePauseFlagStillRefuses(t *testing.T) {
	orgID := "org-paused"
	mr, rdb, m := failOpenOrg(t, orgID, "enterprise")
	ctx := context.Background()
	if err := mr.Set("pause:"+orgID+":observe_ingest_gb", "1"); err != nil {
		t.Fatal(err)
	}
	rdb.AddHook(failGetHook{key: "pause:" + orgID + ":total_spend"})
	if r := m.CheckIngestBytes(ctx, orgID, 100); r.Allowed || r.Unchecked || r.ErrorCode != "BUDGET_PAUSED" {
		t.Fatalf("readable set dimension flag: got %+v, want BUDGET_PAUSED", r)
	}

	mr.Del("pause:" + orgID + ":observe_ingest_gb")
	if err := mr.Set("pause:"+orgID+":total_spend", "1"); err != nil {
		t.Fatal(err)
	}
	rdb2 := NewRedisClient(mr.Addr(), "")
	t.Cleanup(func() { _ = rdb2.Close() })
	m2 := NewMetering(rdb2, nil, slog.Default())
	if r := m2.CheckIngestBytes(ctx, orgID, 100); r.Allowed || r.Unchecked || r.ErrorCode != "BUDGET_PAUSED" {
		t.Fatalf("readable set total_spend flag: got %+v, want BUDGET_PAUSED", r)
	}
}

// countingHandler counts log records by message.
type countingHandler struct {
	mu    sync.Mutex
	count map[string]int
	last  map[string]slog.Record
}

func (h *countingHandler) Enabled(context.Context, slog.Level) bool { return true }
func (h *countingHandler) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.count[r.Message]++
	h.last[r.Message] = r.Clone()
	return nil
}
func (h *countingHandler) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *countingHandler) WithGroup(string) slog.Handler      { return h }

func recordInt(r slog.Record, key string) (int64, bool) {
	var v int64
	var ok bool
	r.Attrs(func(a slog.Attr) bool {
		if a.Key == key {
			v, ok = int64(a.Value.Uint64()), true
			return false
		}
		return true
	})
	return v, ok
}

// A sustained outage logs one line per interval, not one per request, and the
// next line reports how many checks failed open since the last one.
func TestFailOpenLogIsRateLimited(t *testing.T) {
	const msg = "quota counter store unavailable, admitting without the quota check"
	h := &countingHandler{count: map[string]int{}, last: map[string]slog.Record{}}
	mr := miniredis.RunT(t)
	rdb := NewRedisClient(mr.Addr(), "")
	t.Cleanup(func() { _ = rdb.Close() })
	m := NewMetering(rdb, nil, slog.New(h))
	mr.SetError("ERR injected outage")

	before := QuotaChecksFailedOpen()
	for i := 0; i < 50; i++ {
		if r := m.CheckIngestBytes(context.Background(), "org-log", 10); !r.Allowed || !r.Unchecked {
			t.Fatalf("check %d: got %+v, want allowed unchecked", i, r)
		}
	}
	if got := QuotaChecksFailedOpen() - before; got != 50 {
		t.Fatalf("fail-open counter moved by %d, want 50", got)
	}
	h.mu.Lock()
	if h.count[msg] != 1 {
		h.mu.Unlock()
		t.Fatalf("logged %d fail-open lines for 50 checks in one interval, want 1", h.count[msg])
	}
	h.mu.Unlock()

	// One interval later the next failure logs again, with the 49 unlogged
	// checks plus itself.
	m.failOpenLoggedAt.Store(time.Now().Add(-quotaFailOpenLogEvery - time.Second).UnixNano())
	m.CheckIngestBytes(context.Background(), "org-log", 10)
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.count[msg] != 2 {
		t.Fatalf("logged %d lines after the interval, want 2", h.count[msg])
	}
	if n, ok := recordInt(h.last[msg], "unchecked_since_last_log"); !ok || n != 50 {
		t.Fatalf("unchecked_since_last_log = %d (present %v), want 50", n, ok)
	}
}
