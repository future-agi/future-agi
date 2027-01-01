package auth

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

func newTestRedis(t *testing.T) *redis.Client {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })
	return rdb
}

func newTestMetering(t *testing.T) *Metering {
	t.Helper()
	return NewMetering(newTestRedis(t), nil, slog.Default())
}

func TestNewMeteringNilRedis(t *testing.T) {
	m := NewMetering(nil, nil, slog.Default())
	if m != nil {
		t.Fatal("expected nil for nil redis")
	}
}

func TestCheckUsageNilMetering(t *testing.T) {
	var m *Metering
	r := m.CheckUsage(context.Background(), "org-1", "tracing_event", 1)
	if !r.Allowed {
		t.Fatal("nil metering must allow")
	}
}

func TestCheckUsageUnknownEventType(t *testing.T) {
	m := newTestMetering(t)

	r := m.CheckUsage(context.Background(), "org-1", "unknown_event", 1)
	if !r.Allowed {
		t.Fatal("unknown event type must be allowed")
	}
}

func TestCheckUsageEventTypeToDimension(t *testing.T) {
	tests := []struct {
		eventType string
		dimension string
	}{
		{"tracing_event", "tracing_events"},
		{"observe_add", "storage"},
	}
	for _, tt := range tests {
		dim, ok := eventTypeToDimension[tt.eventType]
		if !ok || dim != tt.dimension {
			t.Errorf("eventTypeToDimension[%q] = %q, want %q", tt.eventType, dim, tt.dimension)
		}
	}
}

func TestCheckUsageFreeTierUnderLimit(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-free-under"
	period := time.Now().UTC().Format("2006-01")
	usageKey := "usage:" + orgID + ":tracing_events:" + period
	planKey := "plan:" + orgID

	m.rdb.Set(ctx, planKey, "free", time.Minute)
	m.rdb.Set(ctx, usageKey, "100", time.Minute)
	defer m.rdb.Del(ctx, planKey, usageKey)

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed {
		t.Fatalf("expected allowed under limit, got: %+v", r)
	}
	if r.Dimension != "tracing_events" {
		t.Errorf("dimension = %q, want tracing_events", r.Dimension)
	}
}

func TestCheckUsageFreeTierAtLimit(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-free-at"
	period := time.Now().UTC().Format("2006-01")
	usageKey := "usage:" + orgID + ":tracing_events:" + period
	planKey := "plan:" + orgID

	m.rdb.Set(ctx, planKey, "free", time.Minute)
	m.rdb.Set(ctx, usageKey, "50000", time.Minute)
	defer m.rdb.Del(ctx, planKey, usageKey)

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if r.Allowed {
		t.Fatal("expected blocked at 50000, got allowed")
	}
	if r.ErrorCode != "FREE_TIER_LIMIT" {
		t.Errorf("error_code = %q, want FREE_TIER_LIMIT", r.ErrorCode)
	}
	if r.Unavailable {
		t.Error("a used-up quota must not read as an unavailable quota backend")
	}
}

func TestCheckUsageFreeTierExactBoundary(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-free-boundary"
	period := time.Now().UTC().Format("2006-01")
	usageKey := "usage:" + orgID + ":tracing_events:" + period
	planKey := "plan:" + orgID

	m.rdb.Set(ctx, planKey, "free", time.Minute)
	defer m.rdb.Del(ctx, planKey, usageKey)

	// At 49999, adding 1 should be allowed (49999+1 = 50000, not > 50000)
	m.rdb.Set(ctx, usageKey, "49999", time.Minute)
	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed {
		t.Fatal("49999 + 1 = 50000, should be allowed (not > limit)")
	}

	// At 50000, adding 1 should be blocked (50000+1 > 50000)
	m.rdb.Set(ctx, usageKey, "50000", time.Minute)
	r = m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if r.Allowed {
		t.Fatal("50000 + 1 > 50000, should be blocked")
	}
}

func TestCheckUsagePaidPlanNotBlocked(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-paid"
	period := time.Now().UTC().Format("2006-01")
	usageKey := "usage:" + orgID + ":tracing_events:" + period
	planKey := "plan:" + orgID

	for _, plan := range []string{"payg", "enterprise", "team"} {
		m.rdb.Set(ctx, planKey, plan, time.Minute)
		m.rdb.Set(ctx, usageKey, "999999", time.Minute)

		r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
		if !r.Allowed {
			t.Errorf("plan %q should not have hard cap, got blocked: %+v", plan, r)
		}
	}

	m.rdb.Del(ctx, planKey, usageKey)
}

func TestCheckUsageBudgetPause(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-pause"
	planKey := "plan:" + orgID
	pauseKey := "pause:" + orgID + ":tracing_events"

	m.rdb.Set(ctx, planKey, "enterprise", time.Minute)
	m.rdb.Set(ctx, pauseKey, "1", time.Minute)
	defer m.rdb.Del(ctx, planKey, pauseKey)

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if r.Allowed {
		t.Fatal("paused org should be blocked")
	}
	if r.ErrorCode != "BUDGET_PAUSED" {
		t.Errorf("error_code = %q, want BUDGET_PAUSED", r.ErrorCode)
	}

	// Remove pause, should be allowed
	m.rdb.Del(ctx, pauseKey)
	r = m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed {
		t.Fatal("unpaused org should be allowed")
	}
}

func TestCheckUsageBudgetPauseAndFreeTier(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-pause-free"
	planKey := "plan:" + orgID
	pauseKey := "pause:" + orgID + ":tracing_events"

	m.rdb.Set(ctx, planKey, "free", time.Minute)
	m.rdb.Set(ctx, pauseKey, "1", time.Minute)
	defer m.rdb.Del(ctx, planKey, pauseKey)

	// Free tier under limit but paused — should be blocked with BUDGET_PAUSED
	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if r.Allowed {
		t.Fatal("paused free-tier org should be blocked")
	}
	if r.ErrorCode != "BUDGET_PAUSED" {
		t.Errorf("error_code = %q, want BUDGET_PAUSED", r.ErrorCode)
	}
}

func TestGetCachedPlanFromRedis(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-plan-cache"
	planKey := "plan:" + orgID

	m.rdb.Set(ctx, planKey, "enterprise", time.Minute)
	defer m.rdb.Del(ctx, planKey)

	plan, err := m.getCachedPlan(ctx, orgID)
	if err != nil {
		t.Fatal(err)
	}
	if plan != "enterprise" {
		t.Errorf("plan = %q, want enterprise", plan)
	}
}

func TestGetCachedPlanDefaultsFree(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	// No PG pool, no Redis cache → defaults to "free"
	plan, err := m.getCachedPlan(ctx, "nonexistent-org-"+time.Now().Format("150405"))
	if err != nil {
		t.Fatal(err)
	}
	if plan != "free" {
		t.Errorf("plan = %q, want free (default)", plan)
	}
}

func TestCheckUsageStorageDimension(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-storage"
	period := time.Now().UTC().Format("2006-01")
	usageKey := "usage:" + orgID + ":storage:" + period
	planKey := "plan:" + orgID

	m.rdb.Set(ctx, planKey, "free", time.Minute)
	m.rdb.Set(ctx, usageKey, "0", time.Minute)
	defer m.rdb.Del(ctx, planKey, usageKey)

	r := m.CheckUsage(ctx, orgID, "observe_add", 1)
	if !r.Allowed {
		t.Fatalf("storage under limit should be allowed: %+v", r)
	}
	if r.Dimension != "storage" {
		t.Errorf("dimension = %q, want storage", r.Dimension)
	}
}

func TestFreeTierAllowances(t *testing.T) {
	if freeTierAllowances["tracing_events"] != 50_000 {
		t.Errorf("tracing_events allowance = %d, want 50000", freeTierAllowances["tracing_events"])
	}
	if freeTierAllowances["storage"] != 50*1024*1024*1024 {
		t.Errorf("storage allowance = %d, want 50GB", freeTierAllowances["storage"])
	}
}

func TestHardCapPlans(t *testing.T) {
	if !hardCapPlans["free"] {
		t.Error("free plan should have hard cap")
	}
	if hardCapPlans["payg"] {
		t.Error("payg plan should not have hard cap")
	}
	if hardCapPlans["enterprise"] {
		t.Error("enterprise plan should not have hard cap")
	}
}

// A restarted Redis has lost the loaded script and answers EVALSHA with
// NOSCRIPT. Quota checks keep enforcing, without a warning per span.
func TestCheckUsageSurvivesARedisThatLostTheScript(t *testing.T) {
	var logs bytes.Buffer
	rdb := newTestRedis(t)
	m := NewMetering(rdb, nil, slog.New(slog.NewTextHandler(&logs, nil)))
	ctx := context.Background()

	orgID := "test-org-noscript"
	usageKey := "usage:" + orgID + ":tracing_events:" + time.Now().UTC().Format("2006-01")
	rdb.Set(ctx, "plan:"+orgID, "free", time.Minute)
	rdb.Set(ctx, usageKey, "50000", time.Minute)
	if err := rdb.ScriptFlush(ctx).Err(); err != nil {
		t.Fatal(err)
	}

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if r.Allowed || r.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("over the free tier after SCRIPT FLUSH: got %+v, want FREE_TIER_LIMIT", r)
	}
	if strings.Contains(logs.String(), "level=WARN") {
		t.Fatalf("NOSCRIPT must be handled, not logged: %s", logs.String())
	}
}

// Redis down when the collector starts: quota checks load the script later.
func TestCheckUsageLoadsTheScriptWhenStartedWithoutRedis(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })
	mr.SetError("LOADING Redis is loading the dataset in memory")
	m := NewMetering(rdb, nil, slog.Default())
	mr.SetError("")
	ctx := context.Background()

	orgID := "test-org-late-redis"
	usageKey := "usage:" + orgID + ":tracing_events:" + time.Now().UTC().Format("2006-01")
	rdb.Set(ctx, "plan:"+orgID, "free", time.Minute)
	rdb.Set(ctx, usageKey, "50000", time.Minute)

	// FREE_TIER_LIMIT, not QUOTA_UNAVAILABLE: the script ran.
	if r := m.CheckUsage(ctx, orgID, "tracing_event", 1); r.Allowed || r.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("the script must be loaded by the first quota check: got %+v", r)
	}
}

// The quota Redis does not answer: every check is admitted unchecked (fail
// open), whatever the org's plan, and checked again once Redis answers.
func TestCheckUsageFailsOpenWhileRedisIsDown(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })
	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()

	orgs := []string{"test-org-down-free", "test-org-down-paid"}
	rdb.Set(ctx, "plan:"+orgs[0], "free", time.Minute)
	rdb.Set(ctx, "plan:"+orgs[1], "enterprise", time.Minute)

	mr.SetError("ERR test outage")
	for _, orgID := range orgs {
		r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
		if !r.Allowed || !r.Unchecked || r.Unavailable || r.ErrorCode != "" {
			t.Fatalf("%s with Redis down: got %+v, want allowed unchecked", orgID, r)
		}
		if r.Dimension != "tracing_events" {
			t.Errorf("dimension = %q, want tracing_events", r.Dimension)
		}
	}

	mr.SetError("")
	for _, orgID := range orgs {
		if r := m.CheckUsage(ctx, orgID, "tracing_event", 1); !r.Allowed || r.Unavailable || r.Unchecked {
			t.Fatalf("%s once Redis answers: got %+v, want allowed and checked", orgID, r)
		}
	}
}

// The quota script fails (here: the usage key holds a hash). The counter
// cannot be read, so the action is admitted unchecked (fail open).
func TestCheckUsageFailsOpenWhenTheQuotaScriptFails(t *testing.T) {
	m := newTestMetering(t)
	ctx := context.Background()

	orgID := "test-org-script-error"
	usageKey := "usage:" + orgID + ":tracing_events:" + time.Now().UTC().Format("2006-01")
	m.rdb.Set(ctx, "plan:"+orgID, "free", time.Minute)
	m.rdb.HSet(ctx, usageKey, "count", "1")

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed || !r.Unchecked || r.Unavailable {
		t.Fatalf("quota script error: got %+v, want allowed unchecked", r)
	}

	m.rdb.Del(ctx, usageKey)
	if r := m.CheckUsage(ctx, orgID, "tracing_event", 1); !r.Allowed || r.Unavailable || r.Unchecked {
		t.Fatalf("quota script answers again: got %+v, want allowed", r)
	}
}

// The budget pause flag cannot be read (here: the key holds a hash). A paid
// plan skips the free-tier script, so this read alone decides: the action is
// admitted unchecked (fail open).
func TestCheckUsageFailsOpenWhenThePauseFlagCannotBeRead(t *testing.T) {
	m := newTestMetering(t)
	ctx := context.Background()

	orgID := "test-org-pause-error"
	pauseKey := "pause:" + orgID + ":tracing_events"
	m.rdb.Set(ctx, "plan:"+orgID, "enterprise", time.Minute)
	m.rdb.HSet(ctx, pauseKey, "paused", "1")

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed || !r.Unchecked || r.Unavailable {
		t.Fatalf("pause flag read error: got %+v, want allowed unchecked", r)
	}

	m.rdb.Del(ctx, pauseKey)
	if r := m.CheckUsage(ctx, orgID, "tracing_event", 1); !r.Allowed || r.Unavailable || r.Unchecked {
		t.Fatalf("no pause flag: got %+v, want allowed", r)
	}
}

// The cached plan cannot be read (here: the plan key holds a hash). The plan
// is unknown, so the action is admitted unchecked (fail open), not checked as
// free.
func TestCheckUsageFailsOpenWhenThePlanCannotBeRead(t *testing.T) {
	m := newTestMetering(t)
	ctx := context.Background()

	orgID := "test-org-plan-read-error"
	planKey := "plan:" + orgID
	m.rdb.HSet(ctx, planKey, "plan", "enterprise")

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed || !r.Unchecked || r.Unavailable {
		t.Fatalf("plan cache read error: got %+v, want allowed unchecked", r)
	}
	if r.Dimension != "tracing_events" {
		t.Errorf("dimension = %q, want tracing_events", r.Dimension)
	}

	m.rdb.Del(ctx, planKey)
	m.rdb.Set(ctx, planKey, "enterprise", time.Minute)
	if r := m.CheckUsage(ctx, orgID, "tracing_event", 1); !r.Allowed || r.Unavailable || r.Unchecked {
		t.Fatalf("plan readable again: got %+v, want allowed", r)
	}
}

// PostgreSQL does not answer the plan lookup on a cache miss. The plan is
// unknown, so the action is refused as unavailable and no plan is cached: the
// next check reads it again.
func TestCheckUsageRefusesWhenThePlanLookupFails(t *testing.T) {
	rdb := newTestRedis(t)
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, "postgres://test@127.0.0.1:1/test?connect_timeout=1")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	m := NewMetering(rdb, pool, slog.Default())

	orgID := "test-org-plan-lookup-error"
	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if r.Allowed || !r.Unavailable || r.ErrorCode != "QUOTA_UNAVAILABLE" {
		t.Fatalf("plan lookup error: got %+v, want QUOTA_UNAVAILABLE", r)
	}
	if n, err := rdb.Exists(ctx, "plan:"+orgID).Result(); err != nil || n != 0 {
		t.Fatalf("a failed plan lookup must not be cached: exists = %d, err = %v", n, err)
	}
}

func TestCheckUsageZeroUsageKey(t *testing.T) {
	m := newTestMetering(t)

	ctx := context.Background()

	orgID := "test-org-zero-usage"
	planKey := "plan:" + orgID

	m.rdb.Set(ctx, planKey, "free", time.Minute)
	defer m.rdb.Del(ctx, planKey)
	// No usage key set at all → current=0, 0+1 <= 50000 → allowed

	r := m.CheckUsage(ctx, orgID, "tracing_event", 1)
	if !r.Allowed {
		t.Fatal("zero usage should be allowed")
	}
}

func TestMetering_PaymentPauseAndStaleMonthRollover(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	m := NewMetering(rdb, nil, slog.Default())
	m.now = func() time.Time { return time.Date(2027, 1, 3, 0, 0, 0, 0, time.UTC) }
	ctx := context.Background()
	orgID := "org-fc-pause"
	_ = mr.Set("plan:"+orgID, "team")

	// Stale prior-month total_spend and dimension pause keys must NOT block January ingest.
	_ = mr.Set("pause:"+orgID+":total_spend", "2026-12")
	_ = mr.Set("pause:"+orgID+":observe_ingest_gb", "2026-12")
	if res := m.CheckIngestBytes(ctx, orgID, 128); !res.Allowed {
		t.Fatalf("stale December pause must not block January ingest, got %+v", res)
	}

	// Current-month total_spend pause MUST block.
	_ = mr.Set("pause:"+orgID+":total_spend", "2027-01")
	if res := m.CheckIngestBytes(ctx, orgID, 128); res.Allowed || res.ErrorCode != "BUDGET_PAUSED" {
		t.Fatalf("current-month total_spend pause must block with BUDGET_PAUSED, got %+v", res)
	}
	mr.Del("pause:" + orgID + ":total_spend")

	// Payment pause NEVER auto-clears on month roll (even with prior-month timestamp).
	_ = mr.Set("pause:"+orgID+":payment", "2026-11")
	if res := m.CheckIngestBytes(ctx, orgID, 128); res.Allowed || res.ErrorCode != "PAYMENT_PAUSED" {
		t.Fatalf("payment pause must block with PAYMENT_PAUSED across month roll, got %+v", res)
	}

	// Clearing payment pause restores ingest.
	mr.Del("pause:" + orgID + ":payment")
	if res := m.CheckIngestBytes(ctx, orgID, 128); !res.Allowed {
		t.Fatalf("clearing payment pause must restore ingest, got %+v", res)
	}
}

func TestIsCloudDeployment(t *testing.T) {
	for _, tc := range []struct {
		value string
		want  bool
	}{
		{"US", true},
		{"EU", true},
		{"DEV", true},
		{" us ", true},
		{"eu", true},
		{"Dev", true},
		{"", false},
		{"   ", false},
		{"false", false},
		{"self-hosted", false},
		{"aws", false},
		{"staging", false},
		{"PROD", false},
	} {
		if got := IsCloudDeployment(tc.value); got != tc.want {
			t.Errorf("IsCloudDeployment(%q) = %v, want %v", tc.value, got, tc.want)
		}
		if got := (Config{CloudDeployment: tc.value}).CloudDeploymentOn(); got != tc.want {
			t.Errorf("Config{CloudDeployment: %q}.CloudDeploymentOn() = %v, want %v", tc.value, got, tc.want)
		}
	}
}

func TestMeteringSelfHostedDisablesFreeTierHardCaps(t *testing.T) {
	var nilMetering *Metering
	nilMetering.SetEnforceHardCaps(true)
	if nilMetering.EnforceHardCaps() {
		t.Fatal("nil Metering must report EnforceHardCaps() == false")
	}

	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	now := time.Date(2026, 6, 15, 12, 0, 0, 0, time.UTC)
	m := NewMetering(rdb, nil, slog.Default())
	m.now = func() time.Time { return now }
	if !m.EnforceHardCaps() {
		t.Fatal("NewMetering must default to EnforceHardCaps() == true for Cloud compatibility")
	}

	ctx := context.Background()
	for _, plan := range []string{"free", "developer"} {
		t.Run("plan="+plan, func(t *testing.T) {
			mr.FlushAll()
			orgID := "org-selfhost-" + plan
			_ = mr.Set("plan:"+orgID, plan)
			obsKey := ObserveIngestKey(orgID, now)
			storageKey := MonthlyUsageKey(orgID, "storage", now)
			eventsKey := MonthlyUsageKey(orgID, "tracing_events", now)
			// Exceed all three Cloud free-tier caps (1 GB ingest, 50 GiB storage, 50k events).
			_ = mr.Set(obsKey, "2000000000")
			_ = mr.Set(storageKey, "60000000000")
			_ = mr.Set(eventsKey, "60000")
			_ = mr.Set(LifetimeUsageKey(orgID, "observe_ingest_gb"), "2000000000")

			// Cloud mode (enforceHardCaps=true): all three Cloud free-tier caps reject.
			m.SetEnforceHardCaps(true)
			if res, held := m.ReserveIngestBytes(ctx, orgID, 1024); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" || held != nil {
				t.Fatalf("Cloud ReserveIngestBytes: got res=%+v held=%v, want FREE_TIER_LIMIT with nil reservation", res, held)
			}
			if res := m.CheckIngestBytes(ctx, orgID, 1024); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
				t.Fatalf("Cloud CheckIngestBytes: got %+v, want FREE_TIER_LIMIT", res)
			}
			_ = mr.Set("tracing_billing_mode:"+orgID, "storage")
			if res := m.CheckIngest(ctx, orgID, 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" || res.Dimension != "storage" {
				t.Fatalf("Cloud CheckIngest(storage): got %+v, want FREE_TIER_LIMIT on storage", res)
			}
			_ = mr.Set("tracing_billing_mode:"+orgID, "events")
			if res := m.CheckIngest(ctx, orgID, 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" || res.Dimension != "tracing_events" {
				t.Fatalf("Cloud CheckIngest(events): got %+v, want FREE_TIER_LIMIT on tracing_events", res)
			}

			// Self-hosted mode (enforceHardCaps=false): none of the Cloud hard caps block or reserve.
			m.SetEnforceHardCaps(false)
			if m.EnforceHardCaps() {
				t.Fatal("SetEnforceHardCaps(false) did not disable hard caps")
			}
			_ = mr.Set("quota:"+orgID+":observe_ingest_gb", "0")
			if res, held := m.ReserveIngestBytes(ctx, orgID, 1024); !res.Allowed || res.ErrorCode != "" || held != nil {
				t.Fatalf("self-hosted ReserveIngestBytes: got res=%+v held=%v, want allowed with nil reservation", res, held)
			}
			if mr.Exists(ingestReservationsKey(obsKey)) {
				t.Fatal("self-hosted ReserveIngestBytes must not create Redis reservation keys")
			}
			if res := m.CheckIngestBytes(ctx, orgID, 1024); !res.Allowed || res.ErrorCode != "" {
				t.Fatalf("self-hosted CheckIngestBytes: got %+v, want allowed", res)
			}
			_ = mr.Set("tracing_billing_mode:"+orgID, "storage")
			if res := m.CheckIngest(ctx, orgID, 1); !res.Allowed || res.ErrorCode != "" || res.Dimension != "storage" {
				t.Fatalf("self-hosted CheckIngest(storage): got %+v, want allowed on storage", res)
			}
			if res := m.CheckIngestPayload(ctx, orgID, 10, 1024); !res.Allowed || res.ErrorCode != "" {
				t.Fatalf("self-hosted CheckIngestPayload(storage): got %+v, want allowed", res)
			}
			_ = mr.Set("tracing_billing_mode:"+orgID, "events")
			if res := m.CheckIngest(ctx, orgID, 1); !res.Allowed || res.ErrorCode != "" || res.Dimension != "tracing_events" {
				t.Fatalf("self-hosted CheckIngest(events): got %+v, want allowed on tracing_events", res)
			}
			if res := m.CheckIngestPayload(ctx, orgID, 10, 1024); !res.Allowed || res.ErrorCode != "" {
				t.Fatalf("self-hosted CheckIngestPayload(events): got %+v, want allowed", res)
			}

			// Explicit pause flags remain honored when hard caps are off.
			_ = mr.Set("pause:"+orgID+":total_spend", "2026-06")
			if res := m.CheckIngestBytes(ctx, orgID, 1024); res.Allowed || res.ErrorCode != "BUDGET_PAUSED" {
				t.Fatalf("self-hosted total_spend pause: got %+v, want BUDGET_PAUSED", res)
			}
			mr.Del("pause:" + orgID + ":total_spend")
			_ = mr.Set("pause:"+orgID+":payment", "2026-06")
			if res := m.CheckIngestBytes(ctx, orgID, 1024); res.Allowed || res.ErrorCode != "PAYMENT_PAUSED" {
				t.Fatalf("self-hosted payment pause: got %+v, want PAYMENT_PAUSED", res)
			}
		})
	}

	t.Run("self_hosted_skips_pg_lookups", func(t *testing.T) {
		mr.FlushAll()
		pool, err := pgxpool.New(ctx, "postgres://test@127.0.0.1:1/test?connect_timeout=1")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(pool.Close)

		mPG := NewMetering(rdb, pool, slog.Default())
		mPG.SetEnforceHardCaps(false)
		if res, held := mPG.ReserveIngestBytes(ctx, "org-no-sub-row", 4096); !res.Allowed || res.Unavailable || held != nil {
			t.Fatalf("self-hosted ReserveIngestBytes with unreachable PG: got res=%+v held=%v, want allowed", res, held)
		}
		if res := mPG.CheckIngest(ctx, "org-no-sub-row", 1); !res.Allowed || res.Unavailable || res.Dimension != "storage" {
			t.Fatalf("self-hosted CheckIngest with unreachable PG: got %+v, want allowed on storage", res)
		}
		if res := mPG.CheckIngestPayload(ctx, "org-no-sub-row", 10, 1024); !res.Allowed || res.Unavailable || res.Dimension != "storage" {
			t.Fatalf("self-hosted CheckIngestPayload with unreachable PG: got %+v, want allowed on storage", res)
		}
		if mr.Exists("plan:org-no-sub-row") {
			t.Fatal("self-hosted check must not query or cache plan keys")
		}
		if mr.Exists("tracing_billing_mode:org-no-sub-row") {
			t.Fatal("self-hosted check must not query or cache tracing_billing_mode keys")
		}

		// Cloud mode keeps failing closed on PG billing-mode lookup failure.
		mPG.SetEnforceHardCaps(true)
		if res := mPG.CheckIngest(ctx, "org-no-sub-row", 1); res.Allowed || !res.Unavailable || res.ErrorCode != "QUOTA_UNAVAILABLE" {
			t.Fatalf("Cloud CheckIngest with unreachable PG: got %+v, want QUOTA_UNAVAILABLE", res)
		}
	})
}
