package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgRateLimitStampsPerKeyMaxParallel(t *testing.T) {
	h := &Handlers{}
	stamp := func(n int) (string, bool) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		h.applyOrgRateLimitOverrides(&tenant.OrgConfig{RateLimiting: &tenant.RateLimitConfig{Enabled: true, PerKeyMaxParallel: n}}, rc)
		v, ok := rc.Metadata["org_rate_limit_per_key_max_parallel"]
		return v, ok
	}
	if v, ok := stamp(2); !ok || v != "2" {
		t.Errorf("PerKeyMaxParallel 2 stamped %q (set %v), want \"2\"", v, ok)
	}
	if v, ok := stamp(0); ok {
		t.Errorf("PerKeyMaxParallel 0 stamped %q, want no stamp", v)
	}
}
