package auth

import (
	"context"
	"log/slog"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

// Monthly limits are compared with the month's usage even when a lifetime
// counter exists, also while the quota key is live.
func TestMonthlyLimitsIgnoreLifetimeCounter(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	m := NewMetering(rdb, nil, slog.Default())
	ctx := context.Background()
	now := time.Now().UTC()

	orgID := "org-long-lived"
	_ = mr.Set("plan:"+orgID, "free")
	_ = mr.Set("quota:"+orgID+":storage", "53687091200.0")
	_ = mr.Set("quota:"+orgID+":tracing_events", "50000.0")
	_ = mr.Set(LifetimeUsageKey(orgID, "storage"), "900000000000")
	_ = mr.Set(LifetimeUsageKey(orgID, "tracing_events"), "9000000")
	_ = mr.Set(MonthlyUsageKey(orgID, "storage", now), "1024")
	_ = mr.Set(MonthlyUsageKey(orgID, "tracing_events", now), "10")

	if res := m.CheckUsage(ctx, orgID, "observe_add", 1024); !res.Allowed {
		t.Fatalf("storage must be compared with this month's bytes, got %+v", res)
	}
	if res := m.CheckUsage(ctx, orgID, "tracing_event", 1); !res.Allowed {
		t.Fatalf("events must be compared with this month's count, got %+v", res)
	}
}
