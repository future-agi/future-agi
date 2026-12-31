package auth

import (
	"context"
	"errors"
	"log/slog"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

// failGetHook makes GET on one key fail, to model an unreadable flag while the
// rest of the store answers.
type failGetHook struct{ key string }

func (h failGetHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h failGetHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "get" && len(cmd.Args()) == 2 && cmd.Args()[1] == h.key {
			err := errors.New("injected read failure")
			cmd.SetErr(err)
			return err
		}
		return next(ctx, cmd)
	}
}

func (h failGetHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

func newEdgeMetering(t *testing.T, orgID, plan string) (*miniredis.Miniredis, *redis.Client, *Metering) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	if err := mr.Set("plan:"+orgID, plan); err != nil {
		t.Fatal(err)
	}
	return mr, rdb, NewMetering(rdb, nil, slog.Default())
}

// A run of mixed batch sizes is admitted up to exactly 1,000,000,000 bytes and
// the first batch that would cross it is refused, whatever its size.
func TestCheckIngestBytesMixedBatchSizesCrossAllowanceExactly(t *testing.T) {
	orgID := "org-mixed-batches"
	mr, _, m := newEdgeMetering(t, orgID, "free")
	key := ObserveIngestKey(orgID, time.Now().UTC())
	ctx := context.Background()

	var used int64
	admit := func(n int64) {
		t.Helper()
		res := m.CheckIngestBytes(ctx, orgID, n)
		if !res.Allowed {
			t.Fatalf("batch of %d bytes at %d used must be admitted, got %+v", n, used, res)
		}
		used += n
		if err := mr.Set(key, strconv.FormatInt(used, 10)); err != nil {
			t.Fatal(err)
		}
	}

	for _, n := range []int64{1, 700_000_000, 4_096, 299_995_000, 903} {
		admit(n)
	}
	if used != 1_000_000_000 {
		t.Fatalf("test arithmetic: used = %d", used)
	}
	for _, n := range []int64{1, 512, 1 << 20} {
		res := m.CheckIngestBytes(ctx, orgID, n)
		if res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" || res.Dimension != "observe_ingest_gb" {
			t.Fatalf("batch of %d bytes at the allowance must be refused, got %+v", n, res)
		}
	}
	if got, _ := mr.Get(key); got != strconv.FormatInt(used, 10) {
		t.Fatalf("admission must not move the counter, got %s", got)
	}
}

// Usage written under one UTC month does not count in the next: the byte
// counter key carries the period, and admission reads the current period's key.
func TestCheckIngestBytesReadsOnlyCurrentPeriodKey(t *testing.T) {
	orgID := "org-rollover"
	mr, _, m := newEdgeMetering(t, orgID, "free")
	now := time.Now().UTC()
	// Step back from day 1: AddDate turns Nov 31 into Dec 1, the same month.
	prev := time.Date(now.Year(), now.Month(), 1, 0, 0, 0, 0, time.UTC).AddDate(0, -1, 0)
	if ObserveIngestKey(orgID, prev) == ObserveIngestKey(orgID, now) {
		t.Fatalf("period keys must differ across months")
	}
	if err := mr.Set(ObserveIngestKey(orgID, prev), "5000000000"); err != nil {
		t.Fatal(err)
	}
	if res := m.CheckIngestBytes(context.Background(), orgID, 1_000_000); !res.Allowed {
		t.Fatalf("a spent previous period must not block this one, got %+v", res)
	}
	if err := mr.Set(ObserveIngestKey(orgID, now), "1000000000"); err != nil {
		t.Fatal(err)
	}
	if res := m.CheckIngestBytes(context.Background(), orgID, 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("a spent current period must block, got %+v", res)
	}
}

// The key carries the UTC month on dates whose day does not exist in the month
// before, and across a year boundary.
func TestObserveIngestKeyAtEndOfMonth(t *testing.T) {
	for _, tc := range []struct{ at, current, previous string }{
		{"2026-01-31T12:00:00Z", "obsbytes:org:2026-01", "obsbytes:org:2025-12"},
		{"2026-03-29T12:00:00Z", "obsbytes:org:2026-03", "obsbytes:org:2026-02"},
		{"2026-03-31T12:00:00Z", "obsbytes:org:2026-03", "obsbytes:org:2026-02"},
		{"2028-03-30T12:00:00Z", "obsbytes:org:2028-03", "obsbytes:org:2028-02"},
		{"2026-12-31T23:59:59Z", "obsbytes:org:2026-12", "obsbytes:org:2026-11"},
		{"2027-01-01T03:00:00+05:30", "obsbytes:org:2026-12", "obsbytes:org:2026-11"},
	} {
		t.Run(tc.at, func(t *testing.T) {
			at, err := time.Parse(time.RFC3339, tc.at)
			if err != nil {
				t.Fatal(err)
			}
			if got := ObserveIngestKey("org", at); got != tc.current {
				t.Errorf("current key = %q, want %q", got, tc.current)
			}
			utc := at.UTC()
			prev := time.Date(utc.Year(), utc.Month(), 1, 0, 0, 0, 0, time.UTC).AddDate(0, -1, 0)
			if got := ObserveIngestKey("org", prev); got != tc.previous {
				t.Errorf("previous key = %q, want %q", got, tc.previous)
			}
		})
	}
}

// A configured allowance of 0 refuses; a dimension with no allowance entry is
// not capped. Zero never means unlimited, and unset never means zero.
func TestCheckUsageExplicitZeroAllowanceRefusesAndUnsetDoesNotCap(t *testing.T) {
	orgID := "org-zero-allowance"
	_, _, m := newEdgeMetering(t, orgID, "free")
	ctx := context.Background()

	orig := freeTierAllowances["observe_ingest_gb"]
	t.Cleanup(func() { freeTierAllowances["observe_ingest_gb"] = orig })

	freeTierAllowances["observe_ingest_gb"] = 0
	res := m.CheckIngestBytes(ctx, orgID, 1)
	if res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("explicit 0 allowance must refuse, got %+v", res)
	}

	delete(freeTierAllowances, "observe_ingest_gb")
	if res := m.CheckIngestBytes(ctx, orgID, 1<<40); !res.Allowed {
		t.Fatalf("an unset allowance must not cap, got %+v", res)
	}

	freeTierAllowances["observe_ingest_gb"] = -1
	if res := m.CheckIngestBytes(ctx, orgID, 1<<40); !res.Allowed {
		t.Fatalf("a negative (unlimited) allowance must not cap, got %+v", res)
	}
}

// An unreadable total_spend flag admits unchecked (fail open, every plan), and
// a set flag that can be read refuses even when the byte counter is far below
// the allowance.
func TestCheckIngestBytesTotalSpendFlagUnreadableAndSet(t *testing.T) {
	orgID := "org-total-spend"
	mr, rdb, m := newEdgeMetering(t, orgID, "free")
	ctx := context.Background()

	if res := m.CheckIngestBytes(ctx, orgID, 100); !res.Allowed {
		t.Fatalf("no flag, under allowance: must admit, got %+v", res)
	}

	rdb.AddHook(failGetHook{key: "pause:" + orgID + ":total_spend"})
	res := m.CheckIngestBytes(ctx, orgID, 100)
	if !res.Allowed || !res.Unchecked || res.Unavailable {
		t.Fatalf("unreadable total_spend flag must admit unchecked (fail open), got %+v", res)
	}

	// A paid plan is not byte-capped; the same unreadable flag admits unchecked too.
	if err := mr.Set("plan:"+orgID, "team"); err != nil {
		t.Fatal(err)
	}
	m2 := NewMetering(rdb, nil, slog.Default())
	if res := m2.CheckIngestBytes(ctx, orgID, 100); !res.Allowed || !res.Unchecked {
		t.Fatalf("unreadable total_spend flag must admit unchecked on a paid plan, got %+v", res)
	}
}

// Concurrent emitters for one org add up on the shared period counter, and the
// counter then drives admission.
func TestObserveIngestCounterConcurrentEmittersAccumulate(t *testing.T) {
	orgID := "org-concurrent"
	mr, rdb, m := newEdgeMetering(t, orgID, "free")
	setTracingMode(t, rdb, orgID, "storage")
	u := NewUsageEmitter(rdb, nil, slog.Default(), 0)

	const workers, perWorker, size = 8, 25, 5_000_000
	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			for i := 0; i < perWorker; i++ {
				u.EmitIngestion(orgID, 1, 1, size, "t-"+strconv.Itoa(w)+"-"+strconv.Itoa(i))
			}
		}(w)
	}
	wg.Wait()

	want := int64(workers * perWorker * size) // 1,000,000,000
	got, err := mr.Get(ObserveIngestKey(orgID, time.Now().UTC()))
	if err != nil {
		t.Fatalf("counter not written: %v", err)
	}
	if n, _ := strconv.ParseInt(got, 10, 64); n != want {
		t.Fatalf("counter = %s, want %d", got, want)
	}
	if res := m.CheckIngestBytes(context.Background(), orgID, 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("a full period must refuse the next byte, got %+v", res)
	}
}
