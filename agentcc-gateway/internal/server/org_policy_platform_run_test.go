package server

import (
	"fmt"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A run of the platform for an org whose rules hold on chat completions and
// Messages is served by the provider of its model, also when the rules refuse
// that one. Where the gateway has a choice, they hold: another provider of the
// model, a failover target and a model fallback are the ones they allow.
func TestAPlatformRunKeepsItsProviderAndTheOrgRulesHoldOnTheRest(t *testing.T) {
	const (
		allowed  = choiceAllowed
		model    = "run-model"
		fallback = "run-fallback-model"
	)
	first, second := choiceRefused[0], choiceRefused[1]
	noFailover := func(r *tenant.RoutingConfig) *tenant.RoutingConfig { return r }
	failover := func(r *tenant.RoutingConfig) *tenant.RoutingConfig { return customerFailoverRouting(*r, 2) }
	for _, tc := range []struct {
		name, refused       string
		providers           []string
		allowedStatus       int // what the allowed provider answers
		routing             func(*tenant.RoutingConfig) *tenant.RoutingConfig
		models              map[string][]string // of a provider that serves another model
		fallbacks           map[string][]string
		status              int
		calls, refusedCalls int
	}{
		{"choice", first, []string{allowed, first}, http.StatusOK, noFailover, nil, nil, http.StatusOK, 1, 0},
		{"failover", second, []string{allowed, second}, http.StatusServiceUnavailable, failover, nil, nil, http.StatusBadGateway, 1, 0},
		{"model_fallback", second, []string{allowed, second}, http.StatusServiceUnavailable, noFailover,
			map[string][]string{second: {fallback}}, map[string][]string{model: {fallback}}, http.StatusBadGateway, 1, 0},
		{"only_provider", second, []string{second}, 0, noFailover, nil, nil, http.StatusOK, 0, 1},
		{"only_provider_with_failover", second, []string{second}, 0, failover, nil, nil, http.StatusOK, 0, 1},
	} {
		for _, rule := range orgPolicyRulesFor(tc.refused) {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%t", tc.name, rule.name, stream), func(t *testing.T) {
					hosts := map[string]*failoverHost{}
					srv, _ := newChoiceGateway(t, "", tc.providers, []string{model}, func(cfg *config.Config, org *tenant.OrgConfig) {
						for _, id := range tc.providers {
							status := http.StatusOK
							if id == allowed {
								status = tc.allowedStatus
							}
							hosts[id] = startFailoverHost(t, status)
							p := cfg.Providers[id]
							p.BaseURL = hosts[id].URL
							if models := tc.models[id]; models != nil {
								p.Models, org.Providers[id].Models = models, models
							}
							cfg.Providers[id] = p
						}
						org.Routing.ModelFallbacks, org.Routing.FallbackEnabled = tc.fallbacks, tc.fallbacks != nil
						org.Routing = tc.routing(org.Routing)
						onChatOnly(rule.refuse)(org.Routing, org.Providers[tc.refused])
					})
					w := orgPolicyPost(srv, orgPolicyKey, "/v1/chat/completions",
						fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, model, stream))
					calls := 0
					if h := hosts[allowed]; h != nil {
						calls = len(h.calls())
					}
					if refused := len(hosts[tc.refused].calls()); w.Code != tc.status || calls != tc.calls || refused != tc.refusedCalls {
						t.Errorf("status %d after %d calls of the allowed and %d of the refused provider, want %d after %d and %d: %s",
							w.Code, calls, refused, tc.status, tc.calls, tc.refusedCalls, w.Body)
					}
				})
			}
		}
	}
}
