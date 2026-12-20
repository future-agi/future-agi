package auth

import (
	"context"
	"log/slog"
	"testing"

	"github.com/alicebob/miniredis/v2"
)

func TestPostgresSlowPlanLookupLeavesTimeForQuotaChecks(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()
	// Both plans arrive after the 100 ms Redis budget.
	_, err := pool.Exec(ctx, `CREATE VIEW usage_organizationsubscription AS
		SELECT organization_id, plan, false AS deleted
		FROM (VALUES ('org-free', 'free'), ('org-paid', 'enterprise')) AS plans(organization_id, plan),
		     pg_sleep(0.3)`)
	if err != nil {
		t.Fatal(err)
	}
	mr := miniredis.RunT(t)
	rdb := NewRedisClient(mr.Addr(), "")
	defer rdb.Close()
	m := NewMetering(rdb, pool, slog.Default())

	for _, tt := range []struct {
		org, plan string
		amount    int64
	}{
		{"org-free", "free", 1},
		{"org-paid", "enterprise", 50001},
	} {
		if got := m.CheckUsage(ctx, tt.org, "tracing_event", tt.amount); !got.Allowed {
			t.Errorf("%s after slow plan lookup: got %+v, want allowed", tt.org, got)
		}
		if got, err := mr.Get("plan:" + tt.org); err != nil || got != tt.plan {
			t.Errorf("%s cached plan = %q, err = %v; want %q", tt.org, got, err, tt.plan)
		}
	}
}

func TestPostgresPlanLookupErrorDoesNotCacheFallback(t *testing.T) {
	pool := routingDatabase(t) // No subscription table in this fixture.
	rdb := newTestRedis(t)
	m := NewMetering(rdb, pool, slog.Default())
	ctx := context.Background()
	got := m.CheckUsage(ctx, "org", "tracing_event", 50001)
	if got.Allowed || !got.Unavailable || got.ErrorCode != "QUOTA_UNAVAILABLE" {
		t.Fatalf("failed plan lookup: got %+v, want QUOTA_UNAVAILABLE", got)
	}
	if n, err := rdb.Exists(ctx, "plan:org").Result(); err != nil || n != 0 {
		t.Fatalf("a failed plan lookup must not be cached: exists = %d, err = %v", n, err)
	}

	// The next check reads the plan again once PostgreSQL can answer.
	if _, err := pool.Exec(ctx, `CREATE VIEW usage_organizationsubscription AS
		SELECT organization_id, plan, false AS deleted
		FROM (VALUES ('org', 'enterprise')) AS plans(organization_id, plan)`); err != nil {
		t.Fatal(err)
	}
	if got := m.CheckUsage(ctx, "org", "tracing_event", 50001); !got.Allowed {
		t.Fatalf("plan readable again: got %+v, want allowed", got)
	}
	if plan, err := rdb.Get(ctx, "plan:org").Result(); err != nil || plan != "enterprise" {
		t.Fatalf("cached plan = %q, err = %v; want enterprise", plan, err)
	}
}

func TestPostgresPlanReadErrorDoesNotFallbackWhenPostgresAnswers(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()
	if _, err := pool.Exec(ctx, `CREATE VIEW usage_organizationsubscription AS
		SELECT organization_id, plan, false AS deleted
		FROM (VALUES ('org', 'enterprise')) AS plans(organization_id, plan)`); err != nil {
		t.Fatal(err)
	}

	rdb := newTestRedis(t)
	planKey := "plan:org"
	if err := rdb.HSet(ctx, planKey, "plan", "enterprise").Err(); err != nil {
		t.Fatal(err)
	}

	m := NewMetering(rdb, pool, slog.Default())
	got := m.CheckUsage(ctx, "org", "tracing_event", 50001)
	if got.Allowed || !got.Unavailable || got.ErrorCode != "QUOTA_UNAVAILABLE" {
		t.Fatalf("plan cache read error with live postgres: got %+v, want QUOTA_UNAVAILABLE", got)
	}
	if keyType, err := rdb.Type(ctx, planKey).Result(); err != nil || keyType != "hash" {
		t.Fatalf("plan key type = %q, err = %v; want hash unchanged", keyType, err)
	}
	if val, err := rdb.HGet(ctx, planKey, "plan").Result(); err != nil || val != "enterprise" {
		t.Fatalf("plan hash value = %q, err = %v; want enterprise unchanged", val, err)
	}

	// Deleting only the corrupt Redis key turns the next check into a genuine
	// cache miss, which loads and caches the enterprise plan from PostgreSQL.
	if err := rdb.Del(ctx, planKey).Err(); err != nil {
		t.Fatal(err)
	}
	if got := m.CheckUsage(ctx, "org", "tracing_event", 50001); !got.Allowed || got.Unavailable {
		t.Fatalf("after deleting corrupt plan key: got %+v, want allowed", got)
	}
	if plan, err := rdb.Get(ctx, planKey).Result(); err != nil || plan != "enterprise" {
		t.Fatalf("cached plan = %q, err = %v; want enterprise", plan, err)
	}
}
