package auth

import (
	"context"
	"fmt"
	"log/slog"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

func TestParseQuotaAllowanceHandlesFloatsScientificAndInvalid(t *testing.T) {
	cases := []struct {
		raw  string
		want int64
		ok   bool
	}{
		{"0", 0, true},
		{"0.0", 0, true},
		{"-1", -1, true},
		{"-1.0", -1, true},
		{"50000", 50000, true},
		{"50000.0", 50000, true},
		{"1e+09", 1_000_000_000, true},
		{" 1073741824.0 ", 1_073_741_824, true},
		{"", 0, false},
		{"NaN", 0, false},
		{"Inf", 0, false},
		{"-Inf", 0, false},
		{"not-a-number", 0, false},
	}
	for _, tc := range cases {
		got, ok := parseQuotaAllowance(tc.raw)
		if ok != tc.ok || (ok && got != tc.want) {
			t.Errorf("parseQuotaAllowance(%q) = (%d, %v), want (%d, %v)", tc.raw, got, ok, tc.want, tc.ok)
		}
	}
}

func TestCheckUsageHonorsScientificAndUnlimitedRedisQuotaOverrides(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()
	now := time.Now().UTC()
	period := now.Format("2006-01")

	// Scientific notation 2e+09 (2 GB) overrides default 1 GB observe_ingest_gb cap.
	orgSci := "org-sci-quota"
	_ = mr.Set("plan:"+orgSci, "developer")
	_ = mr.Set("quota:"+orgSci+":observe_ingest_gb", "2e+09")
	_ = mr.Set(ObserveIngestKey(orgSci, now), "1500000000")
	if res := m.CheckIngestBytes(ctx, orgSci, 100); !res.Allowed {
		t.Fatalf("expected 1.5GB + 100B <= 2e+09 allowed, got %+v", res)
	}
	if res := m.CheckIngestBytes(ctx, orgSci, 500_000_001); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected >2e+09 refused with FREE_TIER_LIMIT, got %+v", res)
	}

	// Negative float "-1.0" marks dimension unlimited on a hard-cap plan.
	orgUnlim := "org-unlim-quota"
	_ = mr.Set("plan:"+orgUnlim, "free")
	_ = mr.Set("quota:"+orgUnlim+":tracing_events", "-1.0")
	_ = mr.Set(fmt.Sprintf("usage:%s:tracing_events:%s", orgUnlim, period), "999999")
	if res := m.CheckUsage(ctx, orgUnlim, "tracing_event", 10); !res.Allowed {
		t.Fatalf("expected -1.0 quota to allow unlimited usage, got %+v", res)
	}
}

func TestEnvAllowanceOverridesApplyBeforeFallback(t *testing.T) {
	t.Setenv(allowancesEnvVarKey, `{"tracing_events":123,"observe_ingest_gb":2048}`)

	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()
	now := time.Now().UTC()
	period := now.Format("2006-01")

	orgID := "org-env-override"
	_ = mr.Set("plan:"+orgID, "developer")
	_ = mr.Set(fmt.Sprintf("usage:%s:tracing_events:%s", orgID, period), "123")
	if res := m.CheckUsage(ctx, orgID, "tracing_event", 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected env override tracing_events=123 to block at 124, got %+v", res)
	}
	_ = mr.Set(ObserveIngestKey(orgID, now), "2048")
	if res := m.CheckIngestBytes(ctx, orgID, 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected env override observe_ingest_gb=2048 bytes to block at 2049, got %+v", res)
	}
}

func TestPostgresPlanEntitlementDrivesHardCapAllowances(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()
	_, err := pool.Exec(ctx, `
		CREATE TABLE usage_organizationsubscription (
			organization_id text NOT NULL,
			plan text NOT NULL,
			deleted boolean NOT NULL DEFAULT false
		);
		CREATE TABLE usage_planentitlement (
			id serial PRIMARY KEY,
			feature text NOT NULL,
			plan text NOT NULL,
			value_int bigint,
			value_bool boolean,
			organization_id text,
			deleted boolean NOT NULL DEFAULT false,
			updated_at timestamptz NOT NULL DEFAULT now()
		);
		INSERT INTO usage_organizationsubscription (organization_id, plan) VALUES
			('org-free-default', 'free'),
			('org-dev-alias', 'developer'),
			('org-custom-zero', 'developer'),
			('org-custom-unlim', 'free'),
			('org-from-before', 'free'),
			('org-not-marked', 'free');
		-- Plan defaults synced from billing.yaml (free_storage_gb=1 GiB, free_tracing_events=25000, free_observe_ingest_gb=2 GB)
		INSERT INTO usage_planentitlement (feature, plan, value_int, organization_id) VALUES
			('free_storage_gb', 'free', 1, NULL),
			('free_tracing_events', 'free', 25000, NULL),
			('free_observe_ingest_gb', 'free', 2, NULL),
			-- Per-org strict zero override on observe_ingest_gb
			('free_observe_ingest_gb', 'developer', 0, 'org-custom-zero'),
			-- Per-org unlimited override on storage
			('free_storage_gb', 'free', -1, 'org-custom-unlim');
		-- Which organizations existed before Pricing V2 (org-not-marked has no row)
		INSERT INTO usage_planentitlement (feature, plan, value_bool, organization_id) VALUES
			('existed_before_pricing_v2', 'custom', false, 'org-free-default'),
			('existed_before_pricing_v2', 'custom', false, 'org-dev-alias'),
			('existed_before_pricing_v2', 'custom', false, 'org-custom-zero'),
			('existed_before_pricing_v2', 'custom', true, 'org-from-before');
	`)
	if err != nil {
		t.Fatal(err)
	}

	mr := miniredis.RunT(t)
	rdb := NewRedisClient(mr.Addr(), "")
	t.Cleanup(func() { _ = rdb.Close() })
	m := NewMetering(rdb, pool, slog.Default())
	now := time.Now().UTC()
	period := now.Format("2006-01")

	// 1. Storage plan default = 1 GiB (not hardcoded 50 GiB).
	_ = mr.Set(fmt.Sprintf("usage:org-free-default:storage:%s", period), fmt.Sprintf("%d", storageBytesPerGiB))
	if res := m.CheckUsage(ctx, "org-free-default", "observe_add", 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected 1 GiB PlanEntitlement default to refuse 1GiB+1B, got %+v", res)
	}
	if cached, err := mr.Get(allowanceCacheKey("org-free-default", "free", "storage")); err != nil || cached != fmt.Sprintf("%d", storageBytesPerGiB) {
		t.Fatalf("expected cached storage allowance %d, got %q (err=%v)", storageBytesPerGiB, cached, err)
	}

	// 2. Developer plan inherits free plan default (2 GB decimal bytes = 2_000_000_000 on obsbytes key).
	_ = mr.Set(ObserveIngestKey("org-dev-alias", now), "1500000000")
	if res := m.CheckIngestBytes(ctx, "org-dev-alias", 500_000_000); !res.Allowed {
		t.Fatalf("expected 2 GB PlanEntitlement to allow exact 2_000_000_000 bytes, got %+v", res)
	}
	if res := m.CheckIngestBytes(ctx, "org-dev-alias", 500_000_001); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected >2_000_000_000 bytes refused, got %+v", res)
	}

	// 3. Per-org strict zero override blocks even 1 byte.
	if res := m.CheckIngestBytes(ctx, "org-custom-zero", 1); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("expected per-org 0 override to block 1 byte, got %+v", res)
	}

	// 4. Per-org -1 override allows storage above 50 GiB.
	_ = mr.Set(fmt.Sprintf("usage:org-custom-unlim:storage:%s", period), fmt.Sprintf("%d", 100*storageBytesPerGiB))
	if res := m.CheckUsage(ctx, "org-custom-unlim", "observe_add", 1024); !res.Allowed {
		t.Fatalf("expected per-org -1 override to allow unlimited storage, got %+v", res)
	}

	// 5. An organization from before Pricing V2 keeps the allowances it joined with,
	// also when nobody marked it. A plan default above them applies to it as well.
	for _, org := range []string{"org-from-before", "org-not-marked"} {
		for _, tc := range []struct {
			dimension, event string
			kept             int64
		}{
			{"storage", "observe_add", freeTierAllowances["storage"]},
			{"tracing_events", "tracing_event", freeTierAllowances["tracing_events"]},
		} {
			_ = mr.Set(fmt.Sprintf("usage:%s:%s:%s", org, tc.dimension, period), fmt.Sprintf("%d", tc.kept-1))
			if res := m.CheckUsage(ctx, org, tc.event, 1); !res.Allowed {
				t.Fatalf("%s: expected the last unit of %s to be allowed, got %+v", org, tc.dimension, res)
			}
			if res := m.CheckUsage(ctx, org, tc.event, 2); res.Allowed || res.ErrorCode != "FREE_TIER_LIMIT" {
				t.Fatalf("%s: expected more than %d of %s refused, got %+v", org, tc.kept, tc.dimension, res)
			}
		}
		_ = mr.Set(ObserveIngestKey(org, now), "1500000000")
		if res := m.CheckIngestBytes(ctx, org, 500_000_000); !res.Allowed {
			t.Fatalf("%s: expected the higher plan default to apply, got %+v", org, res)
		}
	}
}

func TestPostgresEntitlementLookupFailureFailsClosedWithoutCaching(t *testing.T) {
	ctx := context.Background()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })

	// Pre-cache plan so CheckUsage reaches the entitlement lookup against a dead PG pool.
	_ = mr.Set("plan:org-pg-down", "free")
	pool, err := pgxpool.New(ctx, "postgres://test@127.0.0.1:1/test?connect_timeout=1")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)

	m := NewMetering(rdb, pool, slog.Default())
	res := m.CheckUsage(ctx, "org-pg-down", "observe_add", 1)
	if res.Allowed || !res.Unavailable || res.ErrorCode != "QUOTA_UNAVAILABLE" {
		t.Fatalf("expected QUOTA_UNAVAILABLE on PG entitlement failure, got %+v", res)
	}
	if exists := mr.Exists(allowanceCacheKey("org-pg-down", "free", "storage")); exists {
		t.Fatal("failed entitlement lookup must not populate allowance cache")
	}
}
