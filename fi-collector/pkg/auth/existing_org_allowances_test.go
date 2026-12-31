package auth

import (
	"context"
	"log/slog"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/jackc/pgx/v5/pgxpool"
)

// An organization from before Pricing V2 keeps the free allowances it had, per
// month. A newer one gets those of its plan, and its lifetime counter counts.
func TestExistingOrgKeepsItsMonthlyFreeAllowances(t *testing.T) {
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
			('org-existing', 'free'),
			('org-new', 'free'),
			('org-unmarked', 'free'),
			('org-saml', 'free'),
			('org-own-limit', 'free');
		INSERT INTO usage_planentitlement (feature, plan, value_int, organization_id) VALUES
			('free_storage_gb', 'free', 1, NULL),
			('free_tracing_events', 'free', 1000, NULL),
			('free_observe_ingest_gb', 'free', 2, NULL),
			('free_storage_gb', 'custom', 1, 'org-own-limit'),
			('free_storage_gb', 'free', 1, 'org-own-limit');
		-- Only existed_before_pricing_v2 with value_bool = false marks a newer org;
		-- org-unmarked has no row and still counts as pre-Pricing-V2.
		INSERT INTO usage_planentitlement (feature, plan, value_bool, organization_id, deleted) VALUES
			('existed_before_pricing_v2', 'custom', true, 'org-existing', false),
			('existed_before_pricing_v2', 'custom', true, 'org-own-limit', false),
			('has_saml_sso', 'grandfathered', true, 'org-saml', false),
			('existed_before_pricing_v2', 'custom', false, 'org-saml', false),
			('existed_before_pricing_v2', 'custom', false, 'org-new', false);
	`)
	if err != nil {
		t.Fatal(err)
	}

	now := time.Now().UTC()
	const gib = int64(storageBytesPerGiB)
	check := func(t *testing.T, org, event string, amount int64, redis map[string]string) bool {
		t.Helper()
		mr := miniredis.RunT(t)
		for key, value := range redis {
			_ = mr.Set(key, value)
		}
		rdb := NewRedisClient(mr.Addr(), "")
		t.Cleanup(func() { _ = rdb.Close() })
		m := NewMetering(rdb, pool, slog.Default())
		first := m.CheckUsage(ctx, org, event, amount)
		if first.Unavailable || first.Unchecked {
			t.Fatalf("the limit was not checked: %+v", first)
		}
		// The second check answers the same from the cached lookups.
		if again := m.CheckUsage(ctx, org, event, amount); again.Allowed != first.Allowed {
			t.Fatalf("cached check = %+v, first check = %+v", again, first)
		}
		return first.Allowed
	}

	for name, tc := range map[string]struct {
		org     string
		event   string
		amount  int64
		redis   map[string]string
		allowed bool
	}{
		"existing org, storage up to the kept limit": {
			org: "org-existing", event: "observe_add", amount: 50 * gib, allowed: true,
		},
		"existing org, storage above it": {
			org: "org-existing", event: "observe_add", amount: 50*gib + 1,
		},
		"existing org, events up to the kept limit": {
			org: "org-existing", event: "tracing_event", amount: 50_000, allowed: true,
		},
		"existing org, a larger limit of the plan": {
			org: "org-existing", event: "observe_ingest_bytes", amount: 2_000_000_000, allowed: true,
		},
		"new org, storage up to the limit of the plan": {
			org: "org-new", event: "observe_add", amount: gib, allowed: true,
		},
		"new org, storage above it": {
			org: "org-new", event: "observe_add", amount: gib + 1,
		},
		"the saml row alone does not mark an existing org": {
			org: "org-saml", event: "observe_add", amount: gib + 1,
		},
		"a limit set for the org itself": {
			org: "org-own-limit", event: "observe_add", amount: gib + 1,
		},
		"existing org, usage since it joined does not count": {
			org: "org-existing", event: "tracing_event", amount: 1, allowed: true,
			redis: map[string]string{
				LifetimeUsageKey("org-existing", "tracing_events"):     "9000000",
				MonthlyUsageKey("org-existing", "tracing_events", now): "10",
			},
		},
		"existing org, also with a published limit": {
			org: "org-existing", event: "observe_add", amount: 1024, allowed: true,
			redis: map[string]string{
				"quota:org-existing:storage":                    "53687091200.0",
				LifetimeUsageKey("org-existing", "storage"):     "900000000000",
				MonthlyUsageKey("org-existing", "storage", now): "1024",
			},
		},
		"existing org, this month's usage counts": {
			org: "org-existing", event: "tracing_event", amount: 1,
			redis: map[string]string{
				LifetimeUsageKey("org-existing", "tracing_events"):     "10",
				MonthlyUsageKey("org-existing", "tracing_events", now): "50000",
			},
		},
		"new org, usage since it joined counts": {
			org: "org-new", event: "tracing_event", amount: 1,
			redis: map[string]string{
				LifetimeUsageKey("org-new", "tracing_events"):     "1000",
				MonthlyUsageKey("org-new", "tracing_events", now): "10",
			},
		},
		"unmarked org, usage since it joined does not count": {
			org: "org-unmarked", event: "tracing_event", amount: 1, allowed: true,
			redis: map[string]string{
				LifetimeUsageKey("org-unmarked", "tracing_events"):     "9000000",
				MonthlyUsageKey("org-unmarked", "tracing_events", now): "10",
			},
		},
	} {
		t.Run(name, func(t *testing.T) {
			if got := check(t, tc.org, tc.event, tc.amount, tc.redis); got != tc.allowed {
				t.Fatalf("allowed = %v, want %v", got, tc.allowed)
			}
		})
	}
}

// With a lifetime counter, the check has to know whether the organization is
// from before Pricing V2, also when its limit is published. Without PostgreSQL
// it answers with a retry, without that Redis key it admits unchecked.
func TestExistingOrgLookupThatFails(t *testing.T) {
	ctx := context.Background()
	const org = "org-lookup"
	const cacheKey = "existing_org:" + org
	setUp := func(t *testing.T) (*miniredis.Miniredis, *Metering) {
		t.Helper()
		mr := miniredis.RunT(t)
		_ = mr.Set("plan:"+org, "free")
		_ = mr.Set("quota:"+org+":storage", "1073741824.0")
		_ = mr.Set(LifetimeUsageKey(org, "storage"), "10")
		rdb := NewRedisClient(mr.Addr(), "")
		t.Cleanup(func() { _ = rdb.Close() })
		pool, err := pgxpool.New(ctx, "postgres://test@127.0.0.1:1/test?connect_timeout=1")
		if err != nil {
			t.Fatal(err)
		}
		pool.Close()
		return mr, NewMetering(rdb, pool, slog.Default())
	}

	t.Run("PostgreSQL does not answer", func(t *testing.T) {
		mr, m := setUp(t)
		res := m.CheckUsage(ctx, org, "observe_add", 1)
		if res.Allowed || !res.Unavailable || res.ErrorCode != "QUOTA_UNAVAILABLE" {
			t.Fatalf("check = %+v, want QUOTA_UNAVAILABLE", res)
		}
		if mr.Exists(cacheKey) {
			t.Fatal("a failed lookup must not be cached")
		}
	})

	t.Run("the cached answer cannot be read", func(t *testing.T) {
		mr, m := setUp(t)
		// A list at the key makes GET fail with WRONGTYPE while Redis answers.
		if _, err := mr.Push(cacheKey, "1"); err != nil {
			t.Fatal(err)
		}
		if res := m.CheckUsage(ctx, org, "observe_add", 1); !res.Allowed || !res.Unchecked {
			t.Fatalf("check = %+v, want allowed and unchecked", res)
		}
	})
}
