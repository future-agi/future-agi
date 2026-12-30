package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The limits routes show what a key with limits of its own has used, and when the limit
// that refuses it reopens, whether or not its organization has limits.
func TestLimitsRoutesShowWhatAKeyHasUsed(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"id":"c","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":20,"total_tokens":30}}`)
	}))
	defer upstream.Close()
	for name, section := range map[string]*tenant.RateLimitConfig{
		"no rate_limiting":           nil,
		"rate_limiting off":          {Enabled: false, GlobalRPM: 50},
		"rate_limiting with a total": {Enabled: true, GlobalRPM: 50, GlobalTPM: 5000},
		"the key listed too":         {Enabled: true, Keys: map[string]*tenant.RateLimitBucket{"app": {TPM: 900}}},
	} {
		for _, backend := range []string{"memory", "redis"} {
			t.Run(name+"/"+backend, func(t *testing.T) {
				var limiter ratelimit.Limiter = ratelimit.NewRateLimiter()
				if backend == "redis" {
					client, prefix := batchRedis(t)
					limiter = redisstate.NewRateLimiter(client, ratelimit.NewRateLimiter(), prefix+"rl:")
					// Redis windows are clock minutes: do not start at the end of one.
					if left := time.Until(time.Now().Truncate(time.Minute).Add(time.Minute)); left < 4*time.Second {
						time.Sleep(left + 50*time.Millisecond)
					}
				}
				t.Cleanup(limiter.Stop)
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = true
				cfg.Admin.Token = adminToken
				cfg.RateLimiting = config.RateLimitConfig{Enabled: true}
				cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-4o"}}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				keys, tenants := auth.NewKeyStore(cfg.Auth), tenant.NewStore()
				tenants.Set("org-1", &tenant.OrgConfig{RateLimiting: section, Providers: map[string]*tenant.ProviderConfig{
					"openai": {APIKey: "org-key", APIFormat: "openai", Models: []string{"gpt-4o"}, Enabled: true}}})
				limits := ratelimit.New(cfg.RateLimiting, keys, limiter)
				srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), limits), keys, nil, nil, nil, testModelDBPtr(), tenants, nil)
				releaseTestServer(t, srv)
				srv.ready.Store(true)

				var made struct{ ID, Key string }
				w := callerAPIReq(t, srv, http.MethodPost, "/-/keys", adminToken, map[string]any{"name": "app", "metadata": map[string]string{
					"org_id": "org-1", "user_id": "u-1", "rate_limit_rpm": "2", "rate_limit_tpm": "500", "rate_limits_enforced": "rate_limit_rpm,rate_limit_tpm"}})
				if err := json.Unmarshal(w.Body.Bytes(), &made); err != nil || made.Key == "" {
					t.Fatalf("make a key: %d %s", w.Code, w.Body)
				}
				chat := func() *httptest.ResponseRecorder {
					return callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", made.Key, `{"model":"gpt-4o","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}`)
				}
				for range 2 {
					if w := chat(); w.Code != http.StatusOK {
						t.Fatalf("HTTP %d: %s", w.Code, w.Body)
					}
				}
				w = chat()
				wait, err := strconv.Atoi(w.Header().Get("Retry-After"))
				if w.Code != http.StatusTooManyRequests || err != nil {
					t.Fatalf("the third call: HTTP %d, Retry-After %q, want a 429", w.Code, w.Header().Get("Retry-After"))
				}
				told := time.Now().Add(time.Duration(wait) * time.Second)

				type dimension struct {
					Limit, Used, Remaining int64
					ResetsAt               time.Time `json:"resets_at"`
				}
				for path, token := range map[string]string{
					"/v1/limits": made.Key,
					"/-/orgs/org-1/limits/usage?org_id=org-1&key_id=" + made.ID: adminToken,
				} {
					w := callerAPIReq(t, srv, http.MethodGet, path, token, nil)
					var got struct {
						RateLimits struct{ RPM, TPM dimension } `json:"rate_limits"`
					}
					if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil || w.Code != http.StatusOK {
						t.Fatalf("GET %s = %d: %s", path, w.Code, w.Body)
					}
					rpm, tpm := got.RateLimits.RPM, got.RateLimits.TPM
					if rpm.Limit != 2 || rpm.Used != 2 || rpm.Remaining != 0 {
						t.Errorf("GET %s: rpm = %+v, want 2 of 2 used", path, rpm)
					}
					if tpm.Limit != 500 || tpm.Used != 60 || tpm.Remaining != 440 {
						t.Errorf("GET %s: tpm = %+v, want 60 of 500 used", path, tpm)
					}
					if off := rpm.ResetsAt.Sub(told).Abs(); off > 1500*time.Millisecond {
						t.Errorf("GET %s: rpm resets at %s, but the 429 said to retry after %d s (%s)", path, rpm.ResetsAt, wait, told.UTC())
					}
				}

				var self struct {
					Data struct {
						RateLimits struct {
							UsedRPM      int64     `json:"used_rpm"`
							UsedTPM      int64     `json:"used_tpm"`
							RemainingTPM int64     `json:"remaining_tpm"`
							ResetsAt     time.Time `json:"resets_at"`
						} `json:"rate_limits"`
					}
				}
				w = callerAPIReq(t, srv, http.MethodGet, "/v1/key", made.Key, nil)
				if err := json.Unmarshal(w.Body.Bytes(), &self); err != nil {
					t.Fatalf("GET /v1/key = %d: %s", w.Code, w.Body)
				}
				if got := self.Data.RateLimits; got.UsedRPM != 2 || got.UsedTPM != 60 || got.RemainingTPM != 440 || got.ResetsAt.Before(told.Add(-1500*time.Millisecond)) {
					t.Errorf("GET /v1/key: %+v, want 2 requests and 60 tokens used, 440 left, until %s", got, told.UTC())
				}
			})
		}
	}
}
