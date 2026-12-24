package server

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestPerOrgInFlightCapProtectsHealthyOrgFromFailingAndSlowProviders(t *testing.T) {
	cases := []struct {
		name string
		mode string // "retry" or "slow"
	}{
		{name: "failing provider with retries", mode: "retry"},
		{name: "slow provider", mode: "slow"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			entered := make(chan struct{}, 64)
			var badCalls atomic.Int64
			releaseSlow := make(chan struct{})
			var releaseOnce sync.Once
			closeRelease := func() { releaseOnce.Do(func() { close(releaseSlow) }) }

			badProvider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"object":"list","data":[]}`)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				// Org-a's requests start one at a time, so each one's first
				// attempt fails and its retry holds the slot.
				if tc.mode == "retry" && badCalls.Add(1)%2 == 1 {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusServiceUnavailable)
					fmt.Fprint(w, `{"error":{"message":"upstream down","type":"server_error"}}`)
					return
				}
				entered <- struct{}{}
				select {
				case <-releaseSlow:
				case <-r.Context().Done():
				}
			}))
			t.Cleanup(badProvider.Close)

			goodProvider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"object":"list","data":[]}`)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				writeProbeResponse(w, false, "ok")
			}))
			t.Cleanup(goodProvider.Close)

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			// Set here and not through Load, it counts as the default, not as an
			// operator's limit: per-org share 1 (4/4), ceiling 6.
			cfg.Server.MaxInFlight = 4
			cfg.Providers = map[string]config.ProviderConfig{
				"bad":  {BaseURL: badProvider.URL, APIKey: "operator-bad", APIFormat: "openai", Models: []string{"bad-model"}},
				"good": {BaseURL: goodProvider.URL, APIKey: "operator-good", APIFormat: "openai", Models: []string{"good-model"}},
			}
			if tc.mode == "retry" {
				cfg.Routing.Retry = config.RetryConfig{
					Enabled:       true,
					MaxRetries:    1,
					InitialDelay:  time.Millisecond,
					MaxDelay:      time.Millisecond,
					Multiplier:    1,
					OnStatusCodes: []int{http.StatusServiceUnavailable},
				}
			} else {
				cfg.Routing.Retry.Enabled = false
			}
			cfg.Routing.CircuitBreaker.Enabled = false

			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("NewRegistry: %v", err)
			}
			t.Cleanup(func() { registry.Close() })

			// An org provider may not point at loopback, so both orgs use the
			// gateway's own providers.
			const keyA, keyB = "sk-org-a-0123456789", "sk-org-b-0123456789"
			cfg.Auth.Keys = []config.AuthKeyConfig{
				{Name: "org-a", Key: keyA, Owner: "org-a", KeyType: "internal", Metadata: map[string]string{"org_id": "org-a", "access_groups": "internal"}},
				{Name: "org-b", Key: keyB, Owner: "org-b", KeyType: "internal", Metadata: map[string]string{"org_id": "org-b", "access_groups": "internal"}},
			}
			ks := auth.NewKeyStore(cfg.Auth)

			tenants := tenant.NewStore()
			if tc.mode == "retry" {
				tenants.Set("org-a", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{
					Retry: &tenant.RetryConfig{
						Enabled:       true,
						MaxRetries:    1,
						InitialDelay:  "1ms",
						MaxDelay:      "1ms",
						Multiplier:    1,
						OnStatusCodes: []int{http.StatusServiceUnavailable},
					},
				}})
			}

			engine := pipeline.NewEngine(authplugin.New(ks, true))
			srv := New(cfg, "", registry, engine, ks, nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenants, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)
			handler := srv.httpServer.Handler

			// Org-a, alone, fills every one of the global slots with retries or a
			// slow upstream.
			orgACtx, cancelOrgA := context.WithCancel(context.Background())
			orgARecs := make(chan *httptest.ResponseRecorder, cfg.Server.MaxInFlight)
			var orgA sync.WaitGroup
			t.Cleanup(func() {
				cancelOrgA()
				closeRelease()
				orgA.Wait()
			})
			for i := range cfg.Server.MaxInFlight {
				orgA.Go(func() {
					req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"bad-model","messages":[{"role":"user","content":"hi"}]}`)).WithContext(orgACtx)
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set("Authorization", "Bearer "+keyA)
					rr := httptest.NewRecorder()
					handler.ServeHTTP(rr, req)
					orgARecs <- rr
				})
				select {
				case <-entered:
				case rr := <-orgARecs:
					t.Fatalf("org-a request %d finished before reaching bad provider: %d %s", i, rr.Code, rr.Body.String())
				case <-time.After(5 * time.Second):
					t.Fatalf("org-a request %d never reached bad provider", i)
				}
			}

			// Additional concurrent requests from org-a are immediately shed: the
			// slots past the global limit are for organizations below their share.
			for i := 0; i < 3; i++ {
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"bad-model","messages":[{"role":"user","content":"hi"}]}`))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+keyA)
				rr := httptest.NewRecorder()
				handler.ServeHTTP(rr, req)
				if rr.Code != http.StatusServiceUnavailable || !strings.Contains(rr.Body.String(), "org_overloaded") {
					t.Fatalf("extra org-a request %d = %d %s, want 503 org_overloaded", i, rr.Code, rr.Body.String())
				}
			}

			// Healthy org-b keeps getting 200 OK while org-a is blocked.
			for i := 0; i < 3; i++ {
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"good-model","messages":[{"role":"user","content":"hi"}]}`))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+keyB)
				rr := httptest.NewRecorder()
				handler.ServeHTTP(rr, req)
				if rr.Code != http.StatusOK {
					t.Fatalf("org-b request %d = %d %s, want 200 OK", i, rr.Code, rr.Body.String())
				}
			}
		})
	}
}

// The settings, from the environment to the answer: a cap per organization holds
// on a gateway with room, but not for the internal key, on which the backend
// sends managed AI, evals and Falcon calls of many customers. A limit an
// operator set is not exceeded, and one organization may reach it.
func TestInFlightLimitsFromTheEnvironment(t *testing.T) {
	const internalKey, orgKey = "itest-internal-0123456789abcdef0123456789abcdef", "sk-org-a-0123456789"
	for _, tc := range []struct {
		name, key, limit, perOrg string
		served                   int
		refusal                  string // code of the call after those, "" to send none
	}{
		{"internal key under a cap per organization", internalKey, "8", "1", 6, ""},
		{"organization under a cap per organization", orgKey, "8", "1", 1, "org_overloaded"},
		{"organization alone under the operator's limit", orgKey, "4", "", 4, "server_overloaded"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entered := make(chan struct{}, 8)
			release := make(chan struct{})
			provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"object":"list","data":[]}`)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				entered <- struct{}{}
				<-release
				writeProbeResponse(w, false, "ok")
			}))
			t.Cleanup(provider.Close)

			t.Setenv(config.EnvInternalAPIKey, internalKey)
			t.Setenv("AGENTCC_ADMIN_TOKEN", "itest-admin-0123456789abcdef0123456789abcdef")
			t.Setenv("AGENTCC_MAX_IN_FLIGHT", tc.limit)
			t.Setenv("AGENTCC_MAX_IN_FLIGHT_PER_ORG", tc.perOrg)
			cfg, err := config.Load("")
			if err != nil {
				t.Fatalf("Load: %v", err)
			}
			cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{
				Name: "org-a", Key: orgKey, Owner: "org-a", KeyType: "internal",
				Metadata: map[string]string{"org_id": "org-a", "access_groups": "internal"},
			})
			cfg.Providers = map[string]config.ProviderConfig{
				"managed": {BaseURL: provider.URL, APIKey: "operator-managed", APIFormat: "openai", Models: []string{"managed-model"}},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("NewRegistry: %v", err)
			}
			t.Cleanup(func() { registry.Close() })
			ks := auth.NewKeyStore(cfg.Auth)
			srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(ks, true)), ks, nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)
			call := func() *httptest.ResponseRecorder {
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"managed-model","messages":[{"role":"user","content":"hi"}]}`))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+tc.key)
				rr := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(rr, req)
				return rr
			}

			answers := make(chan *httptest.ResponseRecorder, tc.served)
			var held sync.WaitGroup
			var releaseOnce sync.Once
			finish := func() { releaseOnce.Do(func() { close(release) }); held.Wait() }
			t.Cleanup(finish)
			for i := range tc.served {
				held.Go(func() { answers <- call() })
				select {
				case <-entered:
				case rr := <-answers:
					t.Fatalf("call %d = %d %s, want it served", i, rr.Code, rr.Body.String())
				case <-time.After(5 * time.Second):
					t.Fatalf("call %d never reached the provider", i)
				}
			}
			if tc.refusal != "" {
				refused := make(chan *httptest.ResponseRecorder, 1)
				held.Go(func() { refused <- call() })
				select {
				case rr := <-refused:
					if rr.Code != http.StatusServiceUnavailable || !strings.Contains(rr.Body.String(), tc.refusal) {
						t.Errorf("call past the limit = %d %s, want 503 %s", rr.Code, rr.Body.String(), tc.refusal)
					}
				case <-entered:
					t.Errorf("call past the limit reached the provider, want 503 %s", tc.refusal)
				}
			}
			finish()
			for range tc.served {
				if rr := <-answers; rr.Code != http.StatusOK {
					t.Errorf("held call = %d %s, want 200", rr.Code, rr.Body.String())
				}
			}
		})
	}
}
