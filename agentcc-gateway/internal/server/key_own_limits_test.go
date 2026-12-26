package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A key that the control plane makes with a limit is held to it. The limit cannot lift
// the one that the organization or the node sets for every key: any member may make a
// key. A key made before has the number without the mark, and is not held to it.
func TestAKeyIsHeldToTheLimitItWasMadeWith(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"id":"c","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":600,"completion_tokens":600,"total_tokens":1200}}`)
	}))
	defer upstream.Close()
	const calls = 6
	for _, tc := range []struct {
		name     string
		metadata map[string]string
		org      *tenant.RateLimitConfig
		node     int
		off      bool // the gateway counts no limits
		served   int  // of 6 calls, before the first 429
		rpm, tpm int  // what GET /v1/key names
		edit     map[string]string
	}{
		{name: "requests", metadata: map[string]string{"rate_limit_rpm": "2", "rate_limits_enforced": "rate_limit_rpm"}, served: 2, rpm: 2},
		{name: "tokens", metadata: map[string]string{"rate_limit_tpm": "2000", "rate_limits_enforced": "rate_limit_tpm"}, served: 2, tpm: 2000},
		{name: "a note of an older key", metadata: map[string]string{"rate_limit_rpm": "2", "rate_limit_tpm": "1000"}, served: calls},
		{name: "one held and one note", metadata: map[string]string{"rate_limit_rpm": "2", "rate_limit_tpm": "9000", "rate_limits_enforced": "rate_limit_tpm"}, served: calls, tpm: 9000},
		{name: "no number", metadata: map[string]string{"rate_limit_rpm": "many", "rate_limits_enforced": "rate_limit_rpm"}, served: calls},
		{name: "above the organization's", metadata: map[string]string{"rate_limit_rpm": "1000", "rate_limits_enforced": "rate_limit_rpm"}, org: &tenant.RateLimitConfig{Enabled: true, PerKeyRPM: 3}, served: 3, rpm: 3},
		{name: "below the organization's", metadata: map[string]string{"rate_limit_rpm": "2", "rate_limits_enforced": "rate_limit_rpm"}, org: &tenant.RateLimitConfig{Enabled: true, PerKeyRPM: 5}, served: 2, rpm: 2},
		{name: "the organization's alone", org: &tenant.RateLimitConfig{Enabled: true, PerKeyRPM: 3}, served: 3, rpm: 3},
		{name: "above the node's", metadata: map[string]string{"rate_limit_rpm": "1000", "rate_limits_enforced": "rate_limit_rpm"}, node: 4, served: 4, rpm: 4},
		{name: "the node's alone", node: 4, served: 4, rpm: 4},
		{name: "above the node's, in an organization with another", metadata: map[string]string{"rate_limit_rpm": "1000", "rate_limits_enforced": "rate_limit_rpm"}, org: &tenant.RateLimitConfig{Enabled: true, PerKeyTPM: 90000}, node: 4, served: 4, rpm: 4, tpm: 90000},
		{name: "limits are off", metadata: map[string]string{"rate_limit_rpm": "2", "rate_limits_enforced": "rate_limit_rpm"}, org: &tenant.RateLimitConfig{Enabled: true, PerKeyRPM: 1}, node: 1, off: true, served: calls},
		{name: "changed", metadata: map[string]string{"rate_limit_rpm": "5", "rate_limits_enforced": "rate_limit_rpm"}, edit: map[string]string{"rate_limit_rpm": "1"}, served: 1, rpm: 1},
		{name: "taken off", metadata: map[string]string{"rate_limit_rpm": "1", "rate_limits_enforced": "rate_limit_rpm"}, edit: map[string]string{"rate_limit_rpm": "0"}, served: calls},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Admin.Token = adminToken
			cfg.RateLimiting = config.RateLimitConfig{Enabled: !tc.off, GlobalRPM: tc.node}
			cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-4o"}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			keys, tenants := auth.NewKeyStore(cfg.Auth), tenant.NewStore()
			tenants.Set("org-1", &tenant.OrgConfig{RateLimiting: tc.org, Providers: map[string]*tenant.ProviderConfig{
				"openai": {APIKey: "org-key", APIFormat: "openai", Models: []string{"gpt-4o"}, Enabled: true}}})
			limits := ratelimit.New(cfg.RateLimiting, keys, nil)
			limits.SetTenantStore(tenants)
			srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), limits), keys, nil, nil, nil, testModelDBPtr(), tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			metadata := map[string]string{"org_id": "org-1", "user_id": "u-1"}
			for name, value := range tc.metadata {
				metadata[name] = value
			}
			var made struct{ ID, Key string }
			w := callerAPIReq(t, srv, http.MethodPost, "/-/keys", adminToken, map[string]any{"name": "app", "metadata": metadata})
			if err := json.Unmarshal(w.Body.Bytes(), &made); err != nil || made.Key == "" {
				t.Fatalf("make a key: %d %s", w.Code, w.Body)
			}
			if tc.edit != nil {
				if w := callerAPIReq(t, srv, http.MethodPut, "/-/keys/"+made.ID, adminToken, map[string]any{"metadata": tc.edit}); w.Code != http.StatusOK {
					t.Fatalf("change the key: %d %s", w.Code, w.Body)
				}
			}
			served := 0
			for range calls {
				w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", made.Key, `{"model":"gpt-4o","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}`)
				if w.Code != http.StatusOK {
					if w.Code != http.StatusTooManyRequests {
						t.Fatalf("HTTP %d: %s", w.Code, w.Body)
					}
					break
				}
				served++
			}
			if served != tc.served {
				t.Errorf("%d of %d calls were served, want %d", served, calls, tc.served)
			}
			var self struct {
				Data struct {
					RateLimits struct{ RPM, TPM int } `json:"rate_limits"`
				}
			}
			w = callerAPIReq(t, srv, http.MethodGet, "/v1/key", made.Key, nil)
			if err := json.Unmarshal(w.Body.Bytes(), &self); err != nil || self.Data.RateLimits.RPM != tc.rpm || self.Data.RateLimits.TPM != tc.tpm {
				t.Errorf("GET /v1/key names %+v, want %d and %d: %s", self.Data.RateLimits, tc.rpm, tc.tpm, w.Body)
			}
		})
	}
}
