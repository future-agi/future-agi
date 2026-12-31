package server

import (
	"encoding/json"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A run of the platform is made because the org has a key of its own for it, so
// it is never sent on Future AGI credits, with a rule of the org or without.
// The answer names no rule: the platform then sends the run to the org's
// provider itself. An application of the same org is served on credits.
func TestAPlatformRunIsNeverSentOnCredits(t *testing.T) {
	const platformKey = "fixture-platform-key"
	for _, tc := range []struct {
		name, key string
		routing   tenant.RoutingConfig
		headers   map[string]string
		credits   bool
	}{
		{"application", managedOrgKey, tenant.RoutingConfig{}, nil, true},
		{"run", platformKey, tenant.RoutingConfig{}, nil, false},
		{"run_with_a_lock", platformKey, tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, AllowedProviders: []string{"openai"}}}, nil, false},
		{"run_with_zdr", platformKey, tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}}, nil, false},
		{"run_that_names_the_provider", platformKey, tenant.RoutingConfig{}, map[string]string{"x-agentcc-provider-lock": "openrouter"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			org := managedOptIn()
			org.Routing = &tc.routing
			org.Providers = map[string]*tenant.ProviderConfig{"openai": {Enabled: true, APIKey: "org-own-key", Models: []string{"gpt-4o"}}}
			g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
				cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: "platform", Key: platformKey, Owner: "platform", KeyType: "byok",
					Metadata: map[string]string{"org_id": "org-m", "auth_platform_byok": "true"}})
			}})
			g.grant(t, "org-m", 50_000_000)
			before := g.account(t, "org-m")
			headers := map[string]string{"Authorization": "Bearer " + tc.key}
			for name, value := range tc.headers {
				headers[name] = value
			}
			w := g.chat(t, `{"model":"openai/gpt-6-sol","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}`, headers)
			charged := g.account(t, "org-m") != before
			if tc.credits {
				if w.Code != http.StatusOK || !charged {
					t.Errorf("status %d, charged=%t, want 200 on credits: %s", w.Code, charged, w.Body)
				}
				return
			}
			var answer struct {
				Error struct {
					Metadata map[string]string `json:"metadata"`
				} `json:"error"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil {
				t.Fatal(err)
			}
			if called := g.managed.lastModel(); w.Code != http.StatusForbidden || called != "" || charged || answer.Error.Metadata["reason"] != "" {
				t.Errorf("status %d, managed call %q, charged=%t, want a 403 without a rule's reason, no call and no charge: %s", w.Code, called, charged, w.Body)
			}
		})
	}
}
