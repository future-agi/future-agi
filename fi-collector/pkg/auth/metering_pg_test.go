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
	if got := m.CheckUsage(ctx, "org", "tracing_event", 50001); got.Allowed || got.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("failed plan lookup: got %+v, want free-tier limit", got)
	}
	if n, err := rdb.Exists(ctx, "plan:org").Result(); err != nil || n != 0 {
		t.Fatalf("fallback should be retried, not cached: exists = %d, err = %v", n, err)
	}
}
