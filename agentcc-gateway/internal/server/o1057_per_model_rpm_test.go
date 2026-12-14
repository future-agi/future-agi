package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// alias-target-guard (fi-sec R3): the org's per_model_rpm counts a request that a
// routing override (routing.targets or a conditional route's model_override)
// sends from OLD to NEW under both names, so NEW's per-model RPM cannot be
// bypassed through OLD. The refusal is the 429 a direct request gets and does
// not name the routed target.

func newOME1057RPMGateway(t *testing.T, route func(*config.RoutingConfig), org string, keys []config.AuthKeyConfig, rpm int) *ome1005Gateway {
	t.Helper()
	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rl := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, limiter)
	g := newOME1005Gateway(t, route, ome1005Setup{keys: keys, extra: []pipeline.Plugin{rl}})
	store := tenant.NewStore()
	if err := store.Set(org, &tenant.OrgConfig{RateLimiting: &tenant.RateLimitConfig{Enabled: true, PerModelRPM: rpm}}); err != nil {
		t.Fatal(err)
	}
	g.srv.handlers.tenantStore = store
	return g
}

func TestOME1057PerModelRPMResolvedModel(t *testing.T) {
	const org = "org-ome1057"
	keys := []config.AuthKeyConfig{
		ome1005Key("rpm-k1", map[string]string{"org_id": org}),
		ome1005Key("rpm-k2", map[string]string{"org_id": org}),
	}
	k1, k2 := "fixture-rpm-k1", "fixture-rpm-k2"
	refused := func(t *testing.T, g *ome1005Gateway, key, model string) {
		t.Helper()
		w := g.expect(t, key, model, http.StatusTooManyRequests, "rate_limit_exceeded")
		if w.Code != http.StatusTooManyRequests {
			return
		}
		body := w.Body.String()
		if !strings.Contains(body, "per_model_rpm") {
			t.Errorf("refusal does not name per_model_rpm: %s", body)
		}
		if strings.Contains(body, bedrockAliasARN) {
			t.Errorf("refusal names the routed target: %s", body)
		}
	}
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			t.Run("new_direct_then_old_alias_refused", func(t *testing.T) {
				g := newOME1057RPMGateway(t, mechanism.configure, org, keys, 1)
				g.expect(t, k1, bedrockAliasNew, http.StatusOK, "")
				refused(t, g, k2, bedrockAliasOld)
			})
			t.Run("old_alias_then_new_direct_refused", func(t *testing.T) {
				g := newOME1057RPMGateway(t, mechanism.configure, org, keys, 1)
				g.expect(t, k1, bedrockAliasOld, http.StatusOK, "")
				refused(t, g, k2, bedrockAliasNew)
			})
			// Pins: direct requests are unchanged.
			t.Run("direct_unchanged", func(t *testing.T) {
				g := newOME1057RPMGateway(t, mechanism.configure, org, keys, 2)
				g.expect(t, k1, bedrockAliasNew, http.StatusOK, "")
				g.expect(t, k2, bedrockAliasNew, http.StatusOK, "")
				refused(t, g, k1, bedrockAliasNew)
			})
			t.Run("old_alias_rpm_2", func(t *testing.T) {
				g := newOME1057RPMGateway(t, mechanism.configure, org, keys, 2)
				g.expect(t, k1, bedrockAliasOld, http.StatusOK, "")
				g.expect(t, k2, bedrockAliasOld, http.StatusOK, "")
				refused(t, g, k1, bedrockAliasOld)
			})
		})
	}
}
