package auth

import (
	"context"
	"log/slog"
	"testing"

	"github.com/alicebob/miniredis/v2"
)

func TestPostgresColdBillingModeWaitsForAuthoritativeResult(t *testing.T) {
	pool := routingDatabase(t)
	// The authoritative result arrives after the old 200 ms lookup deadline.
	_, err := pool.Exec(context.Background(), `CREATE VIEW usage_organizationsubscription AS
		SELECT 'org'::text AS organization_id, false AS deleted, 'events'::text AS tracing_billing_mode
		FROM pg_sleep(0.3)`)
	if err != nil {
		t.Fatal(err)
	}
	mr := miniredis.RunT(t)
	rdb := NewRedisClient(mr.Addr(), "")
	defer rdb.Close()
	u := NewUsageEmitter(rdb, pool, slog.Default(), 0)
	if got := u.ingestionBillingMode("org"); got != "events" {
		t.Fatalf("cold lookup returned %q, want events", got)
	}
	if got, err := mr.Get("tracing_billing_mode:org"); err != nil || got != "events" {
		t.Fatalf("shared cache after slow lookup: mode=%q err=%v", got, err)
	}
}
