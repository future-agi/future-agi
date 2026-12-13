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

func TestObserveIngestSharedPoolWithGatewayLogsAndFundedWallet(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()
	orgID := "org-dev-shared-pool"
	now := time.Now().UTC()
	period := now.Format("2006-01")

	_ = mr.Set("plan:"+orgID, "developer")
	// 0.6 GB already used in gateway_logs_gb + 350 MB in obsbytes = 950 MB used.
	_ = mr.Set(fmt.Sprintf("usage:%s:gateway_logs_gb:%s", orgID, period), "0.6")
	_ = mr.Set(ObserveIngestKey(orgID, now), "350000000")

	if res := m.CheckIngestBytes(ctx, orgID, 50_000_000); !res.Allowed {
		t.Fatalf("exact 1GB shared pool boundary must be allowed, got %+v", res)
	}
	if res := m.CheckIngestBytes(ctx, orgID, 50_000_001); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("shared pool over 1GB with empty wallet must be refused, got %+v", res)
	}

	// Zero balance in ledger cache still refuses over the 1 GB free pool.
	_ = mr.Set("ledger:balance:"+orgID, "1:0:")
	if res := m.CheckIngestBytes(ctx, orgID, 50_000_001); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("zero wallet balance over 1GB must be refused, got %+v", res)
	}

	// Positive wallet balance admits Developer ingestion beyond the 1 GB free pool.
	_ = mr.Set("ledger:balance:"+orgID, "2:5000000:")
	if res := m.CheckIngestBytes(ctx, orgID, 50_000_001); !res.Allowed {
		t.Fatalf("funded developer wallet must be admitted beyond 1GB free pool, got %+v", res)
	}

	// Budget pause still blocks funded wallets.
	_ = mr.Set("pause:"+orgID+":total_spend", "1")
	if res := m.CheckIngestBytes(ctx, orgID, 100); res.Allowed || res.ErrorCode != "BUDGET_PAUSED" {
		t.Fatalf("total_spend pause must still block funded wallet, got %+v", res)
	}
}
