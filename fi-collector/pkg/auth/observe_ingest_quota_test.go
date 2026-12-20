package auth

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

func TestDeveloperObserveIngestByteCapAndCounterAcrossModes(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	m := NewMetering(rdb, nil, slog.Default())
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)

	ctx := context.Background()
	orgID := "org-dev-bytes"
	key := ObserveIngestKey(orgID, time.Now().UTC())

	for _, plan := range []string{"free", "developer"} {
		t.Run("plan_"+plan, func(t *testing.T) {
			mr.FlushAll()
			if err := mr.Set("plan:"+orgID, plan); err != nil {
				t.Fatal(err)
			}
			// Seed 999,999,500 bytes already ingested this period.
			if err := mr.Set(key, "999999500"); err != nil {
				t.Fatal(err)
			}

			// Exact 1 GB boundary (999,999,500 + 500 = 1,000,000,000) is allowed.
			if res := m.CheckIngestBytes(ctx, orgID, 500); !res.Allowed {
				t.Fatalf("plan=%s at exact 1GB boundary must be allowed, got %+v", plan, res)
			}

			// 1 byte over 1 GB (999,999,500 + 501) is refused with FREE_TIER_LIMIT.
			res := m.CheckIngestBytes(ctx, orgID, 501)
			if res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" || res.Dimension != "observe_ingest_gb" {
				t.Fatalf("plan=%s over 1GB must be refused with FREE_TIER_LIMIT, got %+v", plan, res)
			}

			// Org-wide total_spend pause blocks ingestion even below 1 GB.
			if err := mr.Set(key, "100"); err != nil {
				t.Fatal(err)
			}
			if err := mr.Set("pause:"+orgID+":total_spend", "1"); err != nil {
				t.Fatal(err)
			}
			paused := m.CheckIngestBytes(ctx, orgID, 100)
			if paused.Allowed || paused.ErrorCode != "BUDGET_PAUSED" {
				t.Fatalf("total_spend pause must refuse with BUDGET_PAUSED, got %+v", paused)
			}
		})
	}

	// Paid plan bypasses Developer 1 GB free cap.
	mr.FlushAll()
	_ = mr.Set("plan:"+orgID, "team")
	_ = mr.Set(key, "5000000000")
	if res := m.CheckIngestBytes(ctx, orgID, 1024); !res.Allowed {
		t.Fatalf("paid plan must allow ingestion beyond 1GB, got %+v", res)
	}

	// Both storage and events modes increment collector-owned obsbytes:{org}:{period}
	// and events-mode tracing_event carries accurate byte telemetry in properties.
	mr.FlushAll()
	setTracingMode(t, rdb, "org-storage", "storage")
	setTracingMode(t, rdb, "org-events", "events")

	u.EmitIngestion("org-storage", 1, 2, 1200, "trace-s-1")
	u.EmitIngestion("org-events", 1, 3, 2400, "trace-e-1")
	u.Close()

	storageCountStr, err := mr.Get(ObserveIngestKey("org-storage", time.Now().UTC()))
	if err != nil {
		t.Fatalf("missing storage observe_ingest_gb counter: %v", err)
	}
	if storageCountStr != "1200" {
		t.Fatalf("storage observe_ingest_gb counter = %s, want 1200", storageCountStr)
	}

	eventsCountStr, err := mr.Get(ObserveIngestKey("org-events", time.Now().UTC()))
	if err != nil {
		t.Fatalf("missing events observe_ingest_gb counter: %v", err)
	}
	if eventsCountStr != "2400" {
		t.Fatalf("events observe_ingest_gb counter = %s, want 2400", eventsCountStr)
	}

	evs := usageStreamEvents(t, rdb)
	var foundEventsPayload bool
	for _, ev := range evs {
		if ev["org_id"] == "org-events" && ev["event_type"] == "tracing_event" {
			var props map[string]any
			rawProps, _ := ev["properties"].(string)
			if err := json.Unmarshal([]byte(rawProps), &props); err != nil {
				t.Fatalf("invalid properties json %q: %v", rawProps, err)
			}
			if int64(props["payload_bytes"].(float64)) != 2400 ||
				int64(props["stored_bytes"].(float64)) != 2400 {
				t.Fatalf("events-mode properties missing accurate bytes: %v", props)
			}
			foundEventsPayload = true
		}
	}
	if !foundEventsPayload {
		t.Fatalf("expected events-mode tracing_event with byte telemetry, got %v", evs)
	}

	// Verify Redis outage fails closed on CheckIngestBytes.
	mr.Close()
	down := m.CheckIngestBytes(ctx, orgID, 512)
	if down.Allowed || !down.Unavailable || down.ErrorCode != "QUOTA_UNAVAILABLE" {
		t.Fatalf("redis outage must fail closed with QUOTA_UNAVAILABLE, got %+v", down)
	}
}

func TestObserveIngestCounterEnforcesCapEndToEnd(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	m := NewMetering(rdb, nil, slog.Default())
	u := NewUsageEmitter(rdb, nil, slog.Default(), 0)

	orgID := "org-e2e-cap"
	_ = mr.Set("plan:"+orgID, "free")
	setTracingMode(t, rdb, orgID, "events")

	// Emit 999,999,000 bytes via UsageEmitter, then confirm CheckIngestBytes sees
	// the live counter and blocks a 2,000-byte batch while allowing a 1,000-byte batch.
	u.EmitIngestion(orgID, 1, 1, 999_999_000, "e2e-1")
	gotCounter, err := mr.Get(ObserveIngestKey(orgID, time.Now().UTC()))
	if err != nil {
		t.Fatalf("counter not written: %v", err)
	}
	if n, _ := strconv.ParseInt(gotCounter, 10, 64); n != 999_999_000 {
		t.Fatalf("counter = %d, want 999999000", n)
	}

	if ok := m.CheckIngestBytes(context.Background(), orgID, 1_000); !ok.Allowed {
		t.Fatalf("1000 bytes within remaining 1GB must be allowed, got %+v", ok)
	}
	if denied := m.CheckIngestBytes(context.Background(), orgID, 2_000); denied.Allowed || denied.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("2000 bytes over 1GB must be denied, got %+v", denied)
	}
}

func TestObserveIngestKeyDoesNotCollideWithConsumerFloatGBKey(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	orgID := "org-v2-coexist"
	now := time.Now().UTC()
	period := now.Format("2006-01")
	collectorKey := ObserveIngestKey(orgID, now)
	consumerKey := fmt.Sprintf("usage:%s:observe_ingest_gb:%s", orgID, period)

	if collectorKey == consumerKey {
		t.Fatalf("collector key %q collides with billing consumer key %q", collectorKey, consumerKey)
	}
	if !strings.HasPrefix(collectorKey, "obsbytes:") {
		t.Fatalf("expected dedicated obsbytes: key prefix, got %q", collectorKey)
	}

	// Seed the consumer key with a float GB value (0.0001 GB = 100 KB) as written
	// by INCRBYFLOAT on the billing consumer side.
	if err := mr.Set(consumerKey, "0.0001"); err != nil {
		t.Fatalf("seed consumer key: %v", err)
	}
	if err := mr.Set("plan:"+orgID, "free"); err != nil {
		t.Fatalf("seed plan: %v", err)
	}

	setTracingMode(t, rdb, orgID, "storage")
	emitter := NewUsageEmitter(rdb, nil, slog.Default(), 0)
	metering := NewMetering(rdb, nil, slog.Default())

	// Emit 100 KB through collector; consumer key must remain untouched (0.0001 GB)
	// while collector tracks raw bytes on obsbytes:{org}:{period}.
	emitter.EmitIngestion(orgID, 1, 1, 100_000, "trace-1")
	gotConsumer, err := mr.Get(consumerKey)
	if err != nil || gotConsumer != "0.0001" {
		t.Fatalf("consumer float GB key corrupted: got %q (err=%v), want 0.0001", gotConsumer, err)
	}
	gotCollector, err := mr.Get(collectorKey)
	if err != nil || gotCollector != "100000" {
		t.Fatalf("collector byte key = %q (err=%v), want 100000", gotCollector, err)
	}
	if ttl := mr.TTL(collectorKey); ttl <= 0 {
		t.Fatalf("expected positive TTL on collector byte key, got %v", ttl)
	}

	// Remaining capacity under 1 GB cap still admits a small request and refuses
	// a request that pushes past 1,000,000,000 bytes.
	if res := metering.CheckIngestBytes(context.Background(), orgID, 100_000); !res.Allowed {
		t.Fatalf("expected second 100 KB request allowed, got %+v", res)
	}
	if res := metering.CheckIngestBytes(context.Background(), orgID, 999_900_001); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected >1GB request refused with FREE_TIER_LIMIT, got %+v", res)
	}
}

func TestBytesToGBAndLifetimeDeveloperRollover(t *testing.T) {
	if got := BytesToGB(100_000); got != 0.0001 {
		t.Fatalf("BytesToGB(100_000) = %v, want 0.0001", got)
	}
	if got := BytesToGB(1_000_000_000); got != 1.0 {
		t.Fatalf("BytesToGB(1e9) = %v, want 1.0", got)
	}
	if got := BytesToGB(0); got != 0 {
		t.Fatalf("BytesToGB(0) = %v, want 0", got)
	}

	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()
	orgID := "org-dev-lifetime"
	_ = mr.Set("plan:"+orgID, "developer")
	// EE writes non-expiring lifetime counter + strict 0 quota after wallet exhaustion (OME-1595).
	_ = mr.Set(LifetimeUsageKey(orgID, "observe_ingest_gb"), "1000000000")
	_ = mr.Set("quota:"+orgID+":observe_ingest_gb", "0")

	res := m.CheckIngestBytes(ctx, orgID, 1)
	if res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("exhausted Developer lifetime quota must block even 1 byte, got %+v", res)
	}
}

func TestPeriodKeyParityAndSingleCountPerPeriod(t *testing.T) {
	// Non-UTC timestamp near month boundary must format in UTC YYYY-MM,
	// matching Python metering and usage ingest.
	ist := time.FixedZone("UTC+05:30", 5*3600+1800)
	boundary := time.Date(2026, 12, 1, 2, 0, 0, 0, ist) // 2026-11-30 20:30 UTC
	if got := MonthlyUsageKey("org-1", "tracing_events", boundary); got != "usage:org-1:tracing_events:2026-11" {
		t.Fatalf("MonthlyUsageKey = %q, want usage:org-1:tracing_events:2026-11", got)
	}
	if got := ResolveUsageKey("org-1", "tracing_events", boundary, false); got != "usage:org-1:tracing_events:2026-11" {
		t.Fatalf("ResolveUsageKey(monthly) = %q, want usage:org-1:tracing_events:2026-11", got)
	}
	if got := ResolveUsageKey("org-1", "tracing_events", boundary, true); got != "usage:org-1:tracing_events:lifetime" {
		t.Fatalf("ResolveUsageKey(lifetime) = %q, want usage:org-1:tracing_events:lifetime", got)
	}
	if got := ResolveUsageKey("org-1", "observe_ingest_gb", boundary, false); got != "obsbytes:org-1:2026-11" {
		t.Fatalf("ResolveUsageKey(observe_ingest_gb) = %q, want obsbytes:org-1:2026-11", got)
	}

	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()
	now := time.Now().UTC()

	// Developer org with only a monthly counter enforces that counter.
	orgMonthly := "org-dev-monthly-only"
	_ = mr.Set("plan:"+orgMonthly, "developer")
	_ = mr.Set(MonthlyUsageKey(orgMonthly, "tracing_events", now), "49999")
	if res := m.CheckUsage(ctx, orgMonthly, "tracing_event", 1); !res.Allowed {
		t.Fatalf("expected 49999+1 <= 50000 allowed, got %+v", res)
	}
	if res := m.CheckUsage(ctx, orgMonthly, "tracing_event", 2); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected 49999+2 > 50000 denied, got %+v", res)
	}

	// When both monthly and lifetime keys exist, CheckUsage reads lifetime once
	// (no double-counting monthly + lifetime).
	orgBoth := "org-dev-both-keys"
	_ = mr.Set("plan:"+orgBoth, "developer")
	_ = mr.Set(MonthlyUsageKey(orgBoth, "tracing_events", now), "30000")
	_ = mr.Set(LifetimeUsageKey(orgBoth, "tracing_events"), "30000")
	if res := m.CheckUsage(ctx, orgBoth, "tracing_event", 20000); !res.Allowed {
		t.Fatalf("expected 30000+20000 <= 50000 allowed (not 60000 double-counted), got %+v", res)
	}

	// CheckIngestBytes (read-only) + duplicate EmitIngestionClaimed for the same
	// request counts that request's bytes exactly once per period.
	orgOnce := "org-dev-count-once"
	_ = mr.Set("plan:"+orgOnce, "developer")
	setTracingMode(t, rdb, orgOnce, "storage")
	emitter := NewUsageEmitter(rdb, nil, slog.Default(), 0)
	claim := &BilledClaim{KeyPrefix: "test-claim:", TTL: time.Minute}
	if res := m.CheckIngestBytes(ctx, orgOnce, 4096); !res.Allowed {
		t.Fatalf("pre-check should allow 4096 bytes, got %+v", res)
	}
	emitter.EmitIngestionClaimed(orgOnce, 1, 2, 4096, "req-once-1", claim)
	emitter.EmitIngestionClaimed(orgOnce, 1, 2, 4096, "req-once-1", claim)
	gotBytes, err := mr.Get(ObserveIngestKey(orgOnce, time.Now().UTC()))
	if err != nil || gotBytes != "4096" {
		t.Fatalf("duplicate request must be counted once per period: got %q (err=%v), want 4096", gotBytes, err)
	}
}

func TestObserveIngestBytePathHonorsDimensionPause(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	m := NewMetering(rdb, nil, slog.Default())
	u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
	ctx := context.Background()

	for _, plan := range []string{"free", "developer", "team"} {
		t.Run("plan_"+plan, func(t *testing.T) {
			mr.FlushAll()
			orgID := "org-gb-pause-" + plan
			now := time.Now().UTC()
			period := now.Format("2006-01")
			gbKey := fmt.Sprintf("usage:%s:observe_ingest_gb:%s", orgID, period)
			byteKey := ObserveIngestKey(orgID, now)

			if err := mr.Set("plan:"+orgID, plan); err != nil {
				t.Fatal(err)
			}
			if err := mr.Set(gbKey, "0.75"); err != nil {
				t.Fatal(err)
			}
			setTracingMode(t, rdb, orgID, "storage")

			u.EmitIngestion(orgID, 1, 1, 4096, "gb-pause-1")

			if got, err := mr.Get(gbKey); err != nil || got != "0.75" {
				t.Fatalf("billed GB key changed to %q (err=%v), want 0.75", got, err)
			}
			if got, err := mr.Get(byteKey); err != nil || got != "4096" {
				t.Fatalf("byte counter = %q (err=%v), want 4096", got, err)
			}
			if ttl := mr.TTL(byteKey); ttl <= 0 {
				t.Fatalf("byte counter has no expiry (ttl=%v)", ttl)
			}
			if res := m.CheckIngestBytes(ctx, orgID, 1024); !res.Allowed {
				t.Fatalf("plan=%s byte check under cap must be allowed before pause, got %+v", plan, res)
			}

			// A per-dimension budget pause on observe_ingest_gb must refuse byte-path admission.
			if err := mr.Set("pause:"+orgID+":observe_ingest_gb", "1"); err != nil {
				t.Fatal(err)
			}
			res := m.CheckIngestBytes(ctx, orgID, 1024)
			if res.Allowed || res.ErrorCode != "BUDGET_PAUSED" || res.Dimension != "observe_ingest_gb" {
				t.Fatalf("plan=%s observe_ingest_gb pause must refuse with BUDGET_PAUSED on observe_ingest_gb, got %+v", plan, res)
			}
		})
	}
}
