package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgKeyProviderServer serves "adaptive-sample" through the org's own
// credentials for each of orgProviders, to a byok key whose provider list is
// keyProviders. Each org provider answers from its own upstream, which fails
// when its id is in failing.
func orgKeyProviderServer(t *testing.T, keyProviders []string, orgProviders []string, failing map[string]bool) (*httptest.Server, map[string]*atomic.Int64) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{}
	orgUpstreams := map[string]config.ProviderConfig{}
	orgConfig := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}}
	calls := map[string]*atomic.Int64{}
	targets := []config.RoutingTargetConfig{}
	for _, id := range orgProviders {
		var operatorCalls atomic.Int64
		operator := adaptiveUpstream(t, false, 0, &operatorCalls)
		calls[id] = &atomic.Int64{}
		org := adaptiveUpstream(t, failing[id], 0, calls[id])
		cfg.Providers[id] = config.ProviderConfig{BaseURL: operator.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}}
		orgUpstreams[id] = config.ProviderConfig{BaseURL: org.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}}
		orgConfig.Providers[id] = &tenant.ProviderConfig{Enabled: true, APIKey: "synthetic-org-key", Models: []string{"adaptive-sample"}}
		targets = append(targets, config.RoutingTargetConfig{Provider: id})
	}
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "synthetic-org", Key: "synthetic-org-probe", KeyType: "byok", Providers: keyProviders, Metadata: map[string]string{"org_id": "synthetic-org"}}}
	cfg.Routing = config.RoutingConfig{
		DefaultStrategy: "least-latency",
		Failover:        config.FailoverConfig{Enabled: true, MaxAttempts: len(orgProviders)},
		CircuitBreaker:  config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour},
	}
	if len(orgProviders) > 1 {
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"adaptive-sample": targets}
	}
	srv, gateway := creditedAdaptiveServer(t, cfg)
	if router := srv.handlers.registry.Router(); router != nil {
		// The first listed provider is tried first.
		for i, id := range orgProviders {
			router.RecordLatency(id, time.Duration(i+1)*time.Millisecond)
		}
	}
	store := tenant.NewStore()
	store.Set("synthetic-org", orgConfig)
	orgCache := providers.NewOrgProviderCache(orgUpstreams, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.tenantStore, srv.handlers.orgProviderCache = store, orgCache
	return gateway, calls
}

// The key's own provider list holds for the provider the requested model is
// resolved to, before the pipeline runs.
func TestRequestedModelRespectsKeyProviderList(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			gateway, calls := orgKeyProviderServer(t, []string{"a"}, []string{"b"}, nil)
			status, body := adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-org-probe", stream)
			if status != http.StatusForbidden || !strings.Contains(body, "does not have access to provider") {
				t.Fatalf("status=%d body=%s, want the key's provider refusal", status, body)
			}
			if calls["b"].Load() != 0 {
				t.Fatalf("provider outside the key's list called %d times", calls["b"].Load())
			}

			gateway, calls = orgKeyProviderServer(t, []string{"b"}, []string{"b"}, nil)
			status, body = adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-org-probe", stream)
			if status != http.StatusOK || !strings.Contains(body, "synthetic response") || calls["b"].Load() != 1 {
				t.Fatalf("status=%d body=%s calls=%d, want the listed provider's answer", status, body, calls["b"].Load())
			}
		})
	}
}

// The same holds on the legacy completions endpoint.
func TestLegacyCompletionRespectsKeyProviderList(t *testing.T) {
	gateway, calls := orgKeyProviderServer(t, []string{"a"}, []string{"b"}, nil)
	req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/completions", strings.NewReader(`{"model":"adaptive-sample","prompt":"synthetic probe"}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer synthetic-org-probe")
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusForbidden || !strings.Contains(string(body), "does not have access to provider") {
		t.Fatalf("status=%d body=%s, want the key's provider refusal", resp.StatusCode, body)
	}
	if calls["b"].Load() != 0 {
		t.Fatalf("provider outside the key's list called %d times", calls["b"].Load())
	}
}

// Failover to another provider for the same model is held to the key's
// provider list.
func TestProviderFailoverRespectsKeyProviderList(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			failing := map[string]bool{"a": true}
			gateway, calls := orgKeyProviderServer(t, []string{"a"}, []string{"a", "b"}, failing)
			if status, body := adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-org-probe", stream); status == http.StatusOK {
				t.Fatalf("status=%d body=%s, want the request refused or failed", status, body)
			}
			if calls["b"].Load() != 0 {
				t.Fatalf("failover reached a provider outside the key's list %d times", calls["b"].Load())
			}

			gateway, calls = orgKeyProviderServer(t, []string{"a", "b"}, []string{"a", "b"}, failing)
			status, body := adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-org-probe", stream)
			if status != http.StatusOK || !strings.Contains(body, "synthetic response") || calls["b"].Load() != 1 {
				t.Fatalf("status=%d body=%s calls=%d, want the listed provider's answer", status, body, calls["b"].Load())
			}
		})
	}
}

// routedFailoverServer routes "primary" to the failing "probe" provider and
// then to "shared", which answers, with probe tried first.
func routedFailoverServer(t *testing.T, stream bool) (*Server, *httptest.Server, *fallbackUpstream) {
	t.Helper()
	srv, gateway, up := newFallbackAdmissionServerWith(t, stream, false, nil, nil, func(cfg *config.Config) {
		shared := cfg.Providers["shared"]
		shared.Models = append(slices.Clone(shared.Models), "primary")
		cfg.Providers["shared"] = shared
		cfg.Routing.DefaultStrategy = "least-latency"
		cfg.Routing.Failover.MaxAttempts = 2
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"primary": {{Provider: "probe"}, {Provider: "shared"}}}
	})
	srv.handlers.registry.Router().RecordLatency("probe", time.Millisecond)
	srv.handlers.registry.Router().RecordLatency("shared", 2*time.Millisecond)
	return srv, gateway, up
}

// Failover to another provider for the same model is held to the role's
// provider permissions, and the refused provider is not named.
func TestProviderFailoverRespectsRoleProviderPermissions(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			srv, gateway, up := routedFailoverServer(t, stream)
			withRolePermissions(srv, "models:primary", "providers:probe")
			status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
			if status == http.StatusOK {
				t.Fatalf("status=%d body=%s, want the primary failure", status, body)
			}
			if strings.Contains(body, "shared") {
				t.Errorf("error body names the refused provider: %s", body)
			}
			if got := up.served(); len(got) != 0 {
				t.Fatalf("failover reached a provider the role does not hold: %v", got)
			}

			srv, gateway, up = routedFailoverServer(t, stream)
			withRolePermissions(srv, "models:primary", "providers:probe", "providers:shared")
			status, body = probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
			if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
				t.Fatalf("status=%d body=%s, want the permitted provider's answer", status, body)
			}
			if got := up.served(); len(got) != 1 {
				t.Fatalf("permitted provider served %v, want one answer", got)
			}
		})
	}
}

// splitFallbackProviders serves "fallback" from "shared" and
// "allowed-fallback" from "other".
func splitFallbackProviders(cfg *config.Config) {
	shared := cfg.Providers["shared"]
	cfg.Providers["shared"] = config.ProviderConfig{BaseURL: shared.BaseURL, APIFormat: "openai", Models: []string{"fallback"}}
	cfg.Providers["other"] = config.ProviderConfig{BaseURL: shared.BaseURL, APIFormat: "openai", Models: []string{"allowed-fallback"}}
}

// A fallback resolved before the pipeline ran, on a provider the role does
// not hold, gives way to a later fallback on one it does; when none is
// permitted the caller gets the requested model's own error.
func TestResolvedModelFallbackOnRefusedProviderTriesLaterFallbacks(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, splitFallbackProviders)
		withRolePermissions(srv, "models:missing", "models:fallback", "models:allowed-fallback", "providers:other")
		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the later fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("served %v, want only the fallback on the permitted provider", got)
		}

		srv, gateway, up = newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, splitFallbackProviders)
		withRolePermissions(srv, "models:missing", "models:fallback", "models:allowed-fallback", "providers:probe")
		status, body = probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		assertNoFallbackDetail(t, body)
		for _, provider := range []string{"shared", "other"} {
			if strings.Contains(body, provider) {
				t.Errorf("error body names provider %q: %s", provider, body)
			}
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("served %v on providers the role does not hold", got)
		}
	})
}
