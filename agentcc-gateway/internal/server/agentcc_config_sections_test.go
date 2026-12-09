package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	cfgSecOrg      = "org-cfg-sec"
	cfgSecByokKey  = "sk-agentcc-cfg-sec-byok-0123456789abcdef"
	cfgSecIntlKey  = "sk-agentcc-cfg-sec-intl-0123456789abcdef"
	cfgSecLimitKey = "sk-agentcc-cfg-sec-limit-0123456789abcdef"
)

type cfgSecCall struct {
	Model string
	Auth  string
}

type cfgSecUpstream struct {
	*httptest.Server
	mu    sync.Mutex
	calls []cfgSecCall
	fail  func(model string, n int) int
}

func startCfgSecUpstream(t *testing.T, fail func(model string, n int) int) *cfgSecUpstream {
	t.Helper()
	u := &cfgSecUpstream{fail: fail}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		u.mu.Lock()
		u.calls = append(u.calls, cfgSecCall{Model: req.Model, Auth: r.Header.Get("Authorization")})
		n := len(u.calls)
		u.mu.Unlock()

		if u.fail != nil {
			if status := u.fail(req.Model, n); status != 0 {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				fmt.Fprintf(w, `{"error":{"message":"upstream failure %d","type":"server_error"}}`, status)
				return
			}
		}
		if req.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":null}]}\n\n", req.Model)
			fmt.Fprintf(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\n", req.Model)
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","created":1,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, req.Model)
	}))
	t.Cleanup(u.Close)
	return u
}

func (u *cfgSecUpstream) snapshot() []cfgSecCall {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]cfgSecCall(nil), u.calls...)
}

func (u *cfgSecUpstream) count() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.calls)
}

func (u *cfgSecUpstream) reset() {
	u.mu.Lock()
	u.calls = nil
	u.mu.Unlock()
}

type cfgSecGateway struct {
	srv     *Server
	alpha   *cfgSecUpstream
	beta    *cfgSecUpstream
	shadow  *cfgSecUpstream
	node    *cfgSecUpstream
	managed *cfgSecUpstream
}

func newCfgSecGateway(t *testing.T, orgRouting *tenant.RoutingConfig, mutate func(*config.Config)) *cfgSecGateway {
	t.Helper()
	g := &cfgSecGateway{
		alpha:   startCfgSecUpstream(t, nil),
		beta:    startCfgSecUpstream(t, nil),
		shadow:  startCfgSecUpstream(t, nil),
		node:    startCfgSecUpstream(t, nil),
		managed: startCfgSecUpstream(t, nil),
	}
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "byok", Key: cfgSecByokKey, Owner: "t", KeyType: "byok", Metadata: map[string]string{"org_id": cfgSecOrg}},
		{Name: "intl", Key: cfgSecIntlKey, Owner: "t", KeyType: "internal", Metadata: map[string]string{"org_id": cfgSecOrg}},
		{Name: "limit", Key: cfgSecLimitKey, Owner: "t", KeyType: "internal", Models: []string{"m-primary"}, Metadata: map[string]string{"org_id": cfgSecOrg}},
	}
	off := false
	cfg.Providers["alpha"] = config.ProviderConfig{BaseURL: g.alpha.URL, APIKey: "op-alpha-key", APIFormat: "openai", Models: []string{"m-primary", "m-backup"}, AutoDiscover: &off}
	cfg.Providers["beta"] = config.ProviderConfig{BaseURL: g.beta.URL, APIKey: "op-beta-key", APIFormat: "openai", Models: []string{"m-primary", "m-backup", "m-third"}, AutoDiscover: &off}
	cfg.Providers["shadow"] = config.ProviderConfig{BaseURL: g.shadow.URL, APIKey: "op-shadow-key", APIFormat: "openai", Models: []string{"m-shadow"}, AutoDiscover: &off}
	cfg.Providers["node-only"] = config.ProviderConfig{BaseURL: g.node.URL, APIKey: "op-node-key", APIFormat: "openai", Models: []string{"m-node"}, AutoDiscover: &off}
	cfg.Providers["managed-up"] = config.ProviderConfig{BaseURL: g.managed.URL, APIKey: "op-managed-key", APIFormat: "openai", Models: []string{"m-managed"}, Managed: true, AutoDiscover: &off}
	if mutate != nil {
		mutate(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })

	tenants := tenant.NewStore()
	if err := tenants.Set(cfgSecOrg, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"alpha":  {APIKey: "org-alpha-key", Enabled: true, Models: []string{"m-primary", "m-backup"}},
			"beta":   {APIKey: "org-beta-key", Enabled: true, Models: []string{"m-primary", "m-third"}},
			"shadow": {APIKey: "org-shadow-key", Enabled: true, Models: []string{"m-shadow"}},
		},
		Routing: orgRouting,
	}); err != nil {
		t.Fatalf("setting tenant: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	g.srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(ks, true)), ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	return g
}

func cfgSecChat(srv *Server, key, model string, stream bool, extraBody string, hdr map[string]string) *httptest.ResponseRecorder {
	body := fmt.Sprintf(`{"model":%q,"stream":%v%s,"messages":[{"role":"user","content":"hi"}]}`, model, stream, extraBody)
	return r7Do(srv, http.MethodPost, "/v1/chat/completions", body, key, hdr)
}

func TestAgentccConfigFallbackFailsOverAndClearsIgnoredHeader(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("targets_model/stream=%v", stream), func(t *testing.T) {
			g := newCfgSecGateway(t, nil, nil)
			g.alpha.fail = func(model string, _ int) int {
				if model == "m-primary" {
					return http.StatusServiceUnavailable
				}
				return 0
			}
			w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", stream, "", map[string]string{
				"x-agentcc-config": `{"fallback":{"targets":[{"model":"m-backup"}]}}`,
			})
			if w.Code != http.StatusOK {
				t.Fatalf("status %d body %s; want 200 after failing over to m-backup", w.Code, w.Body.String())
			}
			if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
				t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
			}
			if got := w.Header().Get("x-agentcc-fallback-used"); got != "true" {
				t.Errorf("x-agentcc-fallback-used = %q, want true", got)
			}
			calls := g.alpha.snapshot()
			if len(calls) != 2 || calls[0].Model != "m-primary" || calls[1].Model != "m-backup" {
				t.Fatalf("alpha calls = %+v, want m-primary then m-backup", calls)
			}
		})
	}

	t.Run("targets_provider_and_model_switches_provider", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(string, int) int { return http.StatusServiceUnavailable }
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"targets":[{"provider":"beta","model":"m-primary"}]}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200 from beta", w.Code, w.Body.String())
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
		if calls := g.beta.snapshot(); len(calls) != 1 || calls[0].Model != "m-primary" || calls[0].Auth != "Bearer org-beta-key" {
			t.Fatalf("beta calls = %+v, want one org-beta-key call for m-primary", calls)
		}
	})

	t.Run("models_list_fails_over", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(string, int) int { return http.StatusServiceUnavailable }
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"models":["m-third"]}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200 from m-third", w.Code, w.Body.String())
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
		if calls := g.beta.snapshot(); len(calls) != 1 || calls[0].Model != "m-third" {
			t.Fatalf("beta calls = %+v, want one call for m-third", calls)
		}
	})

	t.Run("on_status_codes_restricts_trigger", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"targets":[{"model":"m-backup"}],"on_status_codes":[429]}}`,
		})
		if w.Code == http.StatusOK {
			t.Fatalf("503 with fallback on_status_codes [429] returned 200; want failure")
		}
		if calls := g.alpha.snapshot(); len(calls) != 1 || calls[0].Model != "m-primary" {
			t.Fatalf("alpha calls = %+v, want only primary", calls)
		}

		g.alpha.reset()
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusTooManyRequests
			}
			return 0
		}
		w = cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"targets":[{"model":"m-backup"}],"on_status_codes":[429]}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("429 with fallback on_status_codes [429] returned %d %s; want 200", w.Code, w.Body.String())
		}
		if calls := g.alpha.snapshot(); len(calls) != 2 || calls[1].Model != "m-backup" {
			t.Fatalf("alpha calls = %+v, want m-primary then m-backup", calls)
		}
	})

	t.Run("disabled_fallback_suppresses_org_chain", func(t *testing.T) {
		g := newCfgSecGateway(t, &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"m-primary": {"m-backup"}},
		}, nil)
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"enabled":false}}`,
		})
		if w.Code == http.StatusOK {
			t.Fatalf("fallback.enabled=false returned 200; want primary error")
		}
		if calls := g.alpha.snapshot(); len(calls) != 1 || calls[0].Model != "m-primary" {
			t.Fatalf("alpha calls = %+v, want only primary", calls)
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
	})

	t.Run("org_fallback_disabled_suppresses_config_fallback", func(t *testing.T) {
		r := &tenant.RoutingConfig{}
		r.SetFallbackEnabled(false)
		g := newCfgSecGateway(t, r, nil)
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"targets":[{"model":"m-backup"}]}}`,
		})
		if w.Code == http.StatusOK {
			t.Fatalf("org fallback_enabled=false returned 200; want primary error")
		}
		if calls := g.alpha.snapshot(); len(calls) != 1 {
			t.Fatalf("alpha calls = %+v, want only primary", calls)
		}
	})

	t.Run("body_models_wins_over_config_fallback", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, `,"models":["m-third"]`, map[string]string{
			"x-agentcc-config": `{"fallback":{"targets":[{"model":"m-backup"}]}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200 from body models[] m-third", w.Code, w.Body.String())
		}
		if calls := g.beta.snapshot(); len(calls) != 1 || calls[0].Model != "m-third" {
			t.Fatalf("beta calls = %+v, want body models[] target m-third", calls)
		}
	})

	t.Run("key_model_acl_refuses_disallowed_config_fallback", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecLimitKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"fallback":{"targets":[{"model":"m-backup"}]}}`,
		})
		if w.Code == http.StatusOK {
			t.Fatalf("disallowed fallback model served 200; want primary error")
		}
		for _, c := range g.alpha.snapshot() {
			if c.Model == "m-backup" {
				t.Fatalf("disallowed fallback model m-backup was dispatched")
			}
		}
	})
}

func TestAgentccConfigRetryHonouredAndNotIgnored(t *testing.T) {
	t.Run("retries_flaky_upstream_without_org_retry_config", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(_ string, n int) int {
			if n == 1 {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"max_retries":2,"initial_delay":"1ms","on_status_codes":[503]}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200 after retry", w.Code, w.Body.String())
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
		if got := g.alpha.count(); got != 2 {
			t.Fatalf("alpha calls = %d, want 2 (initial + 1 retry)", got)
		}
	})

	t.Run("on_status_codes_filters_retries", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(string, int) int { return http.StatusServiceUnavailable }
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"max_retries":2,"initial_delay":"1ms","on_status_codes":[429]}}`,
		})
		if w.Code == http.StatusOK {
			t.Fatalf("503 with retry on_status_codes [429] returned 200; want failure")
		}
		if got := g.alpha.count(); got != 1 {
			t.Fatalf("alpha calls = %d, want 1 (no retry on 503)", got)
		}
	})

	t.Run("tightens_and_never_exceeds_org_retry_limit", func(t *testing.T) {
		g := newCfgSecGateway(t, &tenant.RoutingConfig{
			Retry: &tenant.RetryConfig{
				Enabled:       true,
				MaxRetries:    2,
				InitialDelay:  "1ms",
				MaxDelay:      "2ms",
				Multiplier:    1,
				OnStatusCodes: []int{503},
			},
		}, nil)
		g.alpha.fail = func(string, int) int { return http.StatusServiceUnavailable }

		_ = cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"max_retries":1}}`,
		})
		if got := g.alpha.count(); got != 2 {
			t.Fatalf("max_retries=1 against org max_retries=2: calls = %d, want 2", got)
		}

		g.alpha.reset()
		_ = cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"max_retries":4}}`,
		})
		if got := g.alpha.count(); got != 3 {
			t.Fatalf("max_retries=4 against org max_retries=2: calls = %d, want org cap 3", got)
		}

		g.alpha.reset()
		_ = cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"enabled":false}}`,
		})
		if got := g.alpha.count(); got != 1 {
			t.Fatalf("retry.enabled=false: calls = %d, want 1", got)
		}
	})

	t.Run("org_explicit_retry_disabled_stays_off", func(t *testing.T) {
		g := newCfgSecGateway(t, &tenant.RoutingConfig{
			Retry: &tenant.RetryConfig{Enabled: false},
		}, nil)
		g.alpha.fail = func(string, int) int { return http.StatusServiceUnavailable }
		_ = cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"max_retries":2,"initial_delay":"1ms"}}`,
		})
		if got := g.alpha.count(); got != 1 {
			t.Fatalf("org retry.enabled=false: calls = %d, want 1", got)
		}
	})

	t.Run("retry_then_fallback_together", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		g.alpha.fail = func(model string, _ int) int {
			if model == "m-primary" {
				return http.StatusServiceUnavailable
			}
			return 0
		}
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"retry":{"max_retries":1,"initial_delay":"1ms","on_status_codes":[503]},"fallback":{"targets":[{"model":"m-backup"}]}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200 after retry then fallback", w.Code, w.Body.String())
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
		calls := g.alpha.snapshot()
		if len(calls) != 3 || calls[0].Model != "m-primary" || calls[1].Model != "m-primary" || calls[2].Model != "m-backup" {
			t.Fatalf("alpha calls = %+v, want m-primary twice then m-backup", calls)
		}
	})
}

func waitForUpstreamCalls(t *testing.T, u *cfgSecUpstream, want int) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for u.count() < want && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
}

func TestAgentccConfigMirrorHonouredAndGuardHeld(t *testing.T) {
	t.Run("internal_key_mirrors_to_non_managed_target", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		w := cfgSecChat(g.srv, cfgSecIntlKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"mirror":{"target_provider":"shadow","target_model":"m-shadow","sample_rate":1.0}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200", w.Code, w.Body.String())
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
		waitForUpstreamCalls(t, g.shadow, 1)
		calls := g.shadow.snapshot()
		if len(calls) != 1 || calls[0].Model != "m-shadow" || calls[0].Auth != "Bearer op-shadow-key" {
			t.Fatalf("shadow calls = %+v, want 1 call for m-shadow with op-shadow-key", calls)
		}
	})

	t.Run("customer_key_mirrors_to_own_provider_only", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"mirror":{"target_provider":"shadow","target_model":"m-shadow","sample_rate":1.0}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200", w.Code, w.Body.String())
		}
		if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
			t.Errorf("x-agentcc-config-ignored = %q, want absent", got)
		}
		waitForUpstreamCalls(t, g.shadow, 1)
		calls := g.shadow.snapshot()
		if len(calls) != 1 || calls[0].Model != "m-shadow" || calls[0].Auth != "Bearer org-shadow-key" {
			t.Fatalf("shadow calls = %+v, want 1 call for m-shadow with org-shadow-key", calls)
		}

		// Operator-only provider is never called for a customer key.
		w = cfgSecChat(g.srv, cfgSecByokKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"mirror":{"target_provider":"node-only","target_model":"m-node","sample_rate":1.0}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200", w.Code, w.Body.String())
		}
		time.Sleep(150 * time.Millisecond)
		if got := g.node.count(); got != 0 {
			t.Fatalf("node-only provider received %d calls from customer mirror, want 0", got)
		}
	})

	t.Run("managed_target_never_mirrored", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, nil)
		w := cfgSecChat(g.srv, cfgSecIntlKey, "m-primary", false, "", map[string]string{
			"x-agentcc-config": `{"mirror":{"target_provider":"managed-up","target_model":"m-managed","sample_rate":1.0}}`,
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status %d body %s; want 200", w.Code, w.Body.String())
		}
		time.Sleep(150 * time.Millisecond)
		if got := g.managed.count(); got != 0 {
			t.Fatalf("managed provider received %d mirror calls, want 0", got)
		}
	})

	t.Run("mirror_disabled_or_zero_rate_suppresses_global_mirror", func(t *testing.T) {
		g := newCfgSecGateway(t, nil, func(cfg *config.Config) {
			cfg.Routing.Mirror = config.MirrorConfig{
				Enabled: true,
				Rules: []config.MirrorRule{
					{SourceModel: "*", TargetProvider: "shadow", TargetModel: "m-shadow", SampleRate: 1.0},
				},
			}
		})
		for _, hdrVal := range []string{`{"mirror":{"enabled":false}}`, `{"mirror":{"sample_rate":0}}`} {
			w := cfgSecChat(g.srv, cfgSecIntlKey, "m-primary", false, "", map[string]string{
				"x-agentcc-config": hdrVal,
			})
			if w.Code != http.StatusOK {
				t.Fatalf("%s: status %d body %s; want 200", hdrVal, w.Code, w.Body.String())
			}
			if got := w.Header().Get("x-agentcc-config-ignored"); got != "" {
				t.Errorf("%s: x-agentcc-config-ignored = %q, want absent", hdrVal, got)
			}
		}
		time.Sleep(150 * time.Millisecond)
		if got := g.shadow.count(); got != 0 {
			t.Fatalf("shadow calls = %d, want 0 when per-request mirror disabled or rate 0", got)
		}
	})
}
