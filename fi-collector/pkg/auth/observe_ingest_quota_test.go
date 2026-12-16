package auth

import (
	"context"
	"encoding/json"
	"log/slog"
	"strconv"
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

	// Both storage and events modes increment usage:{org}:observe_ingest_bytes:{period}
	// and events-mode tracing_event carries accurate byte telemetry in properties.
	mr.FlushAll()
	setTracingMode(t, rdb, "org-storage", "storage")
	setTracingMode(t, rdb, "org-events", "events")

	u.EmitIngestion("org-storage", 1, 2, 1200, "trace-s-1")
	u.EmitIngestion("org-events", 1, 3, 2400, "trace-e-1")
	u.Close()

	storageCountStr, err := mr.Get(ObserveIngestKey("org-storage", time.Now().UTC()))
	if err != nil {
		t.Fatalf("missing storage observe_ingest_bytes counter: %v", err)
	}
	if storageCountStr != "1200" {
		t.Fatalf("storage observe_ingest_bytes counter = %s, want 1200", storageCountStr)
	}

	eventsCountStr, err := mr.Get(ObserveIngestKey("org-events", time.Now().UTC()))
	if err != nil {
		t.Fatalf("missing events observe_ingest_bytes counter: %v", err)
	}
	if eventsCountStr != "2400" {
		t.Fatalf("events observe_ingest_bytes counter = %s, want 2400", eventsCountStr)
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

// The billing consumer writes GB (as a float) to usage:{org}:observe_ingest_gb:{period}.
// The byte counter must not share that key: bytes there would be billed as GB, and a
// float value there would make INCRBY fail.
func TestObserveIngestByteCounterIsSeparateFromBilledGBKey(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	m := NewMetering(rdb, nil, slog.Default())
	u := NewUsageEmitter(rdb, nil, slog.Default(), 0)

	orgID := "org-gb-key"
	period := time.Now().UTC().Format("2006-01")
	gbKey := "usage:" + orgID + ":observe_ingest_gb:" + period
	_ = mr.Set("plan:"+orgID, "free")
	_ = mr.Set(gbKey, "0.75")
	setTracingMode(t, rdb, orgID, "storage")

	u.EmitIngestion(orgID, 1, 1, 4096, "gb-key-1")

	if got, _ := mr.Get(gbKey); got != "0.75" {
		t.Fatalf("billed GB key changed to %q, want 0.75", got)
	}
	if got, _ := mr.Get(ObserveIngestKey(orgID, time.Now().UTC())); got != "4096" {
		t.Fatalf("byte counter = %q, want 4096", got)
	}
	if ttl := mr.TTL(ObserveIngestKey(orgID, time.Now().UTC())); ttl <= 0 {
		t.Fatalf("byte counter has no expiry (ttl=%v)", ttl)
	}
	if res := m.CheckIngestBytes(context.Background(), orgID, 1024); !res.Allowed {
		t.Fatalf("byte check under the cap must be allowed, got %+v", res)
	}
	// A pause budget on the billed dimension still stops ingest.
	_ = mr.Set("pause:"+orgID+":observe_ingest_gb", "1")
	if res := m.CheckIngestBytes(context.Background(), orgID, 1024); res.Allowed || res.ErrorCode != "BUDGET_PAUSED" {
		t.Fatalf("observe_ingest_gb pause must refuse, got %+v", res)
	}
}
