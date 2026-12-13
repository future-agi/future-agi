package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestDisabledProviderLockStopsChatBeforeRouting(t *testing.T) {
	var calls atomic.Int64
	upstream := adaptiveUpstream(t, false, 0, &calls)
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"a": {BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"primary-model"}},
	}
	cfg.Routing.ProviderLock = config.ProviderLockConfig{}
	srv, _ := adaptiveServer(t, cfg)
	for _, source := range []string{"header", "metadata-header", "metadata-body"} {
		t.Run(source, func(t *testing.T) {
			body := map[string]any{
				"model":    "primary-model",
				"messages": []map[string]string{{"role": "user", "content": "Hello"}},
			}
			if source == "metadata-body" {
				body["metadata"] = map[string]string{"provider_lock": "a"}
			}
			data, err := json.Marshal(body)
			if err != nil {
				t.Fatal(err)
			}
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(data))
			req.Header.Set("Content-Type", "application/json")
			switch source {
			case "header":
				req.Header.Set("x-agentcc-provider-lock", "a")
			case "metadata-header":
				req.Header.Set("x-agentcc-metadata", `{"provider_lock":"a"}`)
			}
			rr := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(rr, req)
			expectError(t, rr, http.StatusBadRequest, "provider_lock_disabled")
			if n := calls.Load(); n != 0 {
				t.Fatalf("got %d upstream calls for a disabled lock", n)
			}
		})
	}
}

func TestProviderLockRoutingPerOrganization(t *testing.T) {
	for _, tc := range []struct {
		name          string
		global        bool
		globalAllowed []string
		orgEnabled    bool
		orgAllowed    []string
		target        string
		wantStatus    int
	}{
		{"org cannot enable globally disabled lock", false, []string{"a"}, true, nil, "a", http.StatusBadRequest},
		{"org cannot enable disabled lock with org list", false, []string{"a"}, true, []string{"b"}, "b", http.StatusBadRequest},
		{"org cannot widen global allowlist", true, []string{"a"}, true, []string{"b"}, "b", http.StatusForbidden},
		{"org cannot widen global allowlist when org disabled", true, []string{"a"}, false, []string{"b"}, "b", http.StatusForbidden},
		{"org excludes global target", true, []string{"a"}, true, []string{"b"}, "a", http.StatusForbidden},
		{"org narrows multi-provider global allowlist", true, []string{"a", "b"}, true, []string{"b"}, "b", http.StatusOK},
		{"org narrows open global allowlist", true, nil, true, []string{"b"}, "b", http.StatusOK},
		{"org narrowing excludes open global target", true, nil, true, []string{"b"}, "a", http.StatusForbidden},
		{"org list ignored when org lock disabled", true, nil, false, []string{"b"}, "a", http.StatusOK},
		{"empty org list inherits global allowlist", true, []string{"a"}, true, nil, "b", http.StatusForbidden},
		{"global list with no org override", true, []string{"a"}, false, nil, "a", http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var aCalls, bCalls atomic.Int64
			a := adaptiveUpstream(t, false, 0, &aCalls)
			b := adaptiveUpstream(t, false, 0, &bCalls)
			cfg := lockedFallbackConfig(a.URL, b.URL, false)
			cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: tc.global, AllowedProviders: tc.globalAllowed}
			bConfig := cfg.Providers["b"]
			bConfig.Models = []string{"primary-model"}
			cfg.Providers["b"] = bConfig
			org := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{
				ProviderLock: &tenant.ProviderLockConfig{Enabled: tc.orgEnabled, AllowedProviders: tc.orgAllowed},
			}}
			_, gateway := lockedFallbackServer(t, cfg, org, nil)
			status, _, headers := lockedFallbackRequest(t, gateway, false, tc.target, "", lockedFallbackManagedKey)
			if status != tc.wantStatus {
				t.Fatalf("status = %d, want %d", status, tc.wantStatus)
			}
			var wantA, wantB int64
			if tc.wantStatus == http.StatusOK {
				if got := headers.Get("x-agentcc-provider-locked"); got != tc.target {
					t.Fatalf("locked provider = %q, want %q", got, tc.target)
				}
				if tc.target == "a" {
					wantA = 1
				} else {
					wantB = 1
				}
			}
			if aCalls.Load() != wantA || bCalls.Load() != wantB {
				t.Fatalf("calls to a/b = %d/%d, want %d/%d", aCalls.Load(), bCalls.Load(), wantA, wantB)
			}
		})
	}
}

func TestCallerMetadataPreservesProviderLockResults(t *testing.T) {
	for _, source := range []string{"header", "body"} {
		for _, accepted := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/accepted=%t", source, accepted), func(t *testing.T) {
				rc := &models.RequestContext{Metadata: make(map[string]string)}
				if accepted {
					rc.Metadata["provider_locked"] = "true"
					rc.Metadata["provider_lock_target"] = "a"
				}
				r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
				raw := json.RawMessage(`{"provider_locked":"false","provider_lock_target":"b","provider_lock":"a","provider_region":"synthetic-region"}`)
				var body json.RawMessage
				if source == "header" {
					r.Header.Set("x-agentcc-metadata", string(raw))
				} else {
					body = raw
				}
				applyCallerMetadata(rc, r, body)
				for key, want := range map[string]string{"provider_locked": "true", "provider_lock_target": "a"} {
					got, exists := rc.Metadata[key]
					if exists != accepted || (accepted && got != want) {
						t.Errorf("%s=%q present=%t, want present=%t with value %q", key, got, exists, accepted, want)
					}
					if slices.Contains(rc.CustomMetadataKeys, key) {
						t.Errorf("server result %s recorded as a caller dimension", key)
					}
				}
				if rc.Metadata["provider_lock"] != "a" || rc.Metadata["provider_region"] != "synthetic-region" {
					t.Fatalf("caller lock request or ordinary dimension changed: %v", rc.Metadata)
				}
			})
		}
	}
}

func TestCallerMetadataDoesNotSelectOperatorModelFallback(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, source := range []string{"none", "header", "body"} {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, source), func(t *testing.T) {
				var operatorACalls, operatorBCalls, orgCalls atomic.Int64
				operatorA := adaptiveUpstream(t, false, 0, &operatorACalls)
				operatorB := adaptiveUpstream(t, false, 0, &operatorBCalls)
				orgPrimary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					orgCalls.Add(1)
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusServiceUnavailable)
					io.WriteString(w, `{"error":{"message":"synthetic primary unavailable","type":"server_error"}}`)
				}))
				t.Cleanup(orgPrimary.Close)
				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"a": {BaseURL: operatorA.URL, APIFormat: "openai", Models: []string{"primary-model"}},
					"b": {BaseURL: operatorB.URL, APIFormat: "openai", Models: []string{"backup-model"}},
				}
				cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "synthetic-org", Key: "synthetic-org-probe", KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}}}
				cfg.Routing = config.RoutingConfig{
					DefaultStrategy: "round-robin",
					Targets: map[string][]config.RoutingTargetConfig{
						"primary-model": {{Provider: "a"}},
					},
					ModelFallbacks: map[string][]string{"primary-model": {"backup-model"}},
					ProviderLock:   config.ProviderLockConfig{Enabled: true},
					Failover:       config.FailoverConfig{Enabled: true, MaxAttempts: 1},
				}
				srv, gateway := adaptiveServer(t, cfg)
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
					"a": {Enabled: true, APIKey: "synthetic-org-key", Models: []string{"primary-model"}},
				}})
				orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
					"a": {BaseURL: orgPrimary.URL, APIFormat: "openai", Models: []string{"primary-model"}},
				}, false)
				t.Cleanup(orgCache.EvictAll)
				srv.handlers.tenantStore, srv.handlers.orgProviderCache = store, orgCache
				srv.handlers.keyStore = auth.NewKeyStore(cfg.Auth)

				body := map[string]any{
					"model": "primary-model", "stream": stream,
					"messages": []map[string]string{{"role": "user", "content": "synthetic probe"}},
				}
				metadata := map[string]string{"provider_locked": "true", "provider_lock_target": "b"}
				if source == "body" {
					body["metadata"] = metadata
				}
				encoded, err := json.Marshal(body)
				if err != nil {
					t.Fatal(err)
				}
				req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", bytes.NewReader(encoded))
				if err != nil {
					t.Fatal(err)
				}
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer synthetic-org-probe")
				if source == "header" {
					encoded, err := json.Marshal(metadata)
					if err != nil {
						t.Fatal(err)
					}
					req.Header.Set("x-agentcc-metadata", string(encoded))
				}
				resp, err := gateway.Client().Do(req)
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				data, err := io.ReadAll(resp.Body)
				if err != nil {
					t.Fatal(err)
				}
				if resp.StatusCode != http.StatusBadGateway || !strings.Contains(string(data), "synthetic primary unavailable") || orgCalls.Load() != 1 || operatorACalls.Load() != 0 || operatorBCalls.Load() != 0 {
					t.Fatalf("fallback eligibility: status=%d org_calls=%d operator_a=%d operator_b=%d body=%s", resp.StatusCode, orgCalls.Load(), operatorACalls.Load(), operatorBCalls.Load(), data)
				}
			})
		}
	}
}

func TestProviderLockOrgDenyProvidersAndWhitespace(t *testing.T) {
	var aCalls, bCalls atomic.Int64
	a := adaptiveUpstream(t, false, 0, &aCalls)
	b := adaptiveUpstream(t, false, 0, &bCalls)
	cfg := lockedFallbackConfig(a.URL, b.URL, false)
	cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true, AllowedProviders: []string{"a", "b"}}
	bConfig := cfg.Providers["b"]
	bConfig.Models = []string{"primary-model"}
	cfg.Providers["b"] = bConfig
	org := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{
		ProviderLock: &tenant.ProviderLockConfig{
			Enabled:          true,
			AllowedProviders: []string{"a", "b"},
			DenyProviders:    []string{"a"},
		},
	}}
	_, gateway := lockedFallbackServer(t, cfg, org, nil)

	status, _, _ := lockedFallbackRequest(t, gateway, false, "a", "", lockedFallbackManagedKey)
	if status != http.StatusForbidden {
		t.Fatalf("org-denied provider status = %d, want 403", status)
	}
	if aCalls.Load() != 0 || bCalls.Load() != 0 {
		t.Fatalf("unexpected upstream calls for org-denied provider: a=%d b=%d", aCalls.Load(), bCalls.Load())
	}

	status, _, headers := lockedFallbackRequest(t, gateway, false, "  b  ", "", lockedFallbackManagedKey)
	if status != http.StatusOK {
		t.Fatalf("trimmed provider status = %d, want 200", status)
	}
	if got := headers.Get("x-agentcc-provider-locked"); got != "b" {
		t.Fatalf("locked provider = %q, want b", got)
	}
	if bCalls.Load() != 1 {
		t.Fatalf("calls to b = %d, want 1", bCalls.Load())
	}
}

func TestRequestedProviderLockAllowsUnlockedWhenResolverNil(t *testing.T) {
	h := &Handlers{}
	org := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{
		ProviderLock: &tenant.ProviderLockConfig{Enabled: true},
	}}
	rc := &models.RequestContext{Metadata: map[string]string{}}
	target, apiErr := h.requestedProviderLock(rc, http.Header{}, org)
	if apiErr != nil || target != "" {
		t.Fatalf("unlocked request with nil resolver = (%q, %v), want empty target and nil err", target, apiErr)
	}

	rcWithMeta := &models.RequestContext{Metadata: map[string]string{"provider_lock": "openai"}}
	emptyHdr := http.Header{}
	emptyHdr.Set("x-agentcc-provider-lock", "")
	hEnabled := &Handlers{providerLockResolver: routing.NewProviderLockResolver(config.ProviderLockConfig{Enabled: true})}
	if got, err := hEnabled.requestedProviderLock(rcWithMeta, emptyHdr, org); err == nil || err.Code != "invalid_provider_lock" || got != "" {
		t.Fatalf("explicit empty header = (%q, %v), want invalid_provider_lock", got, err)
	}
}
