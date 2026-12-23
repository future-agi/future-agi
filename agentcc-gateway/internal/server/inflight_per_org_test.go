package server

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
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
			entered := make(chan struct{})
			var enterOnce sync.Once
			releaseSlow := make(chan struct{})

			badProvider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"object":"list","data":[]}`)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				enterOnce.Do(func() { close(entered) })
				if tc.mode == "retry" {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusServiceUnavailable)
					fmt.Fprint(w, `{"error":{"message":"upstream down","type":"server_error"}}`)
					return
				}
				select {
				case <-releaseSlow:
				case <-r.Context().Done():
				}
			}))
			defer badProvider.Close()

			goodProvider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"object":"list","data":[]}`)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				writeProbeResponse(w, false, "ok")
			}))
			defer goodProvider.Close()

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			// Global gate of 4 -> default per-org cap is 1 (4/4).
			cfg.Server.MaxInFlight = 4
			cfg.Providers = map[string]config.ProviderConfig{
				"bad":  {BaseURL: badProvider.URL, APIFormat: "openai", Models: []string{"bad-model"}},
				"good": {BaseURL: goodProvider.URL, APIFormat: "openai", Models: []string{"good-model"}},
			}
			if tc.mode == "retry" {
				cfg.Routing.Retry = config.RetryConfig{
					Enabled:       true,
					MaxRetries:    2,
					InitialDelay:  3 * time.Second,
					MaxDelay:      3 * time.Second,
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
			ks := auth.NewKeyStore(cfg.Auth)
			_, keyA := ks.Create("org-a-key", "org-a", nil, nil, map[string]string{"org_id": "org-a"})
			_, keyB := ks.Create("org-b-key", "org-b", nil, nil, map[string]string{"org_id": "org-b"})

			srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
			releaseTestServer(t, srv, nil)
			handler := srv.httpServer.Handler

			// Hold org-a's single per-org slot in retry backoff or slow upstream.
			orgACtx, cancelOrgA := context.WithCancel(context.Background())
			orgADone := make(chan struct{})
			go func() {
				defer close(orgADone)
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"bad-model","messages":[{"role":"user","content":"hi"}]}`)).WithContext(orgACtx)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+keyA)
				handler.ServeHTTP(httptest.NewRecorder(), req)
			}()

			select {
			case <-entered:
			case <-time.After(5 * time.Second):
				cancelOrgA()
				close(releaseSlow)
				t.Fatal("org-a request never reached bad provider")
			}
			t.Cleanup(func() {
				cancelOrgA()
				close(releaseSlow)
				<-orgADone
			})

			// Additional concurrent requests from org-a are immediately shed by the
			// per-org cap rather than filling the remaining global slots.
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
