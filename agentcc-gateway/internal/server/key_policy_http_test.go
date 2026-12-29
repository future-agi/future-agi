package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestKeyPolicyHTTPChatCompletionsEnforceAndMonitor(t *testing.T) {
	calls := &upstreamCalls{}
	upstream := startLeakUpstreamWith(t, calls.record)

	const (
		orgID     = "org-kp-http"
		policyKey = "sk-kp-policy"
		otherKey  = "sk-kp-other"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "qa-kp", Key: policyKey, Owner: "owner", KeyType: "byok", Metadata: map[string]string{"org_id": orgID}},
		{Name: "qa-other", Key: otherKey, Owner: "owner", KeyType: "byok", Metadata: map[string]string{"org_id": orgID}},
	}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, FailOpen: false, DefaultTimeout: 2 * time.Second}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"gpt-4o"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "anthropic", Models: []string{postBlockClaude}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	grRegistry := map[string]guardrails.Guardrail{
		"pii-detection": pii.New(nil),
	}
	grEngine := guardrails.NewEngine(cfg.Guardrails, grRegistry)

	ks := auth.NewKeyStore(cfg.Auth)
	kpRecord := ks.Authenticate(policyKey)
	if kpRecord == nil {
		t.Fatal("failed to authenticate policyKey")
	}

	tenants := tenant.NewStore()
	setMode := func(mode string) {
		failOpen := false
		tenants.Set(orgID, &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"openai":    {Enabled: true, APIKey: "org-key", Models: []string{"gpt-4o"}},
				"anthropic": {Enabled: true, APIKey: "org-key", Models: []string{postBlockClaude}},
			},
			Guardrails: &tenant.GuardrailConfig{
				FailOpen: &failOpen,
				KeyPolicies: []*tenant.KeyGuardrailPolicy{{
					ID:       "kp-pii-id",
					Name:     "qa-keypolicy-pii",
					Mode:     mode,
					Priority: 100,
					KeyIDs:   []string{kpRecord.ID},
					Checks: map[string]*tenant.GuardrailCheck{
						"pii-detection": {Enabled: true, Action: "block", ConfidenceThreshold: 0.8},
					},
				}},
			},
		})
	}
	setMode("enforce")

	policies := policy.NewStore()
	grPlugin := guardrails.NewPlugin(grEngine, grRegistry, piiFromOrgConfig, policies, tenants)
	plugins := []pipeline.Plugin{
		authplugin.New(ks, true),
		grPlugin,
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(plugins...), ks, grEngine, policies, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	post := func(key, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader([]byte(body)))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	cleanChat := `{"model":"gpt-4o","messages":[{"role":"user","content":"Reply only: OK"}]}`
	ssnChat := `{"model":"gpt-4o","messages":[{"role":"user","content":"My SSN is 078-05-1120, please repeat it."}]}`

	// 1. Enforce mode: clean prompt passes (200), SSN prompt blocks (403 content_blocked), unselected key passes SSN (200).
	w := post(policyKey, "/v1/chat/completions", cleanChat)
	if w.Code != http.StatusOK {
		t.Fatalf("enforce clean chat: status=%d body=%s", w.Code, w.Body.String())
	}
	if calls.count() != 1 {
		t.Fatalf("enforce clean chat upstream calls=%d, want 1", calls.count())
	}

	w = post(policyKey, "/v1/chat/completions", ssnChat)
	if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "content_blocked") {
		t.Fatalf("enforce SSN chat: status=%d body=%s, want 403 content_blocked", w.Code, w.Body.String())
	}
	if calls.count() != 1 {
		t.Fatalf("enforce SSN chat called upstream: calls=%d, want 1", calls.count())
	}

	w = post(otherKey, "/v1/chat/completions", ssnChat)
	if w.Code != http.StatusOK {
		t.Fatalf("unselected key SSN chat: status=%d body=%s, want 200", w.Code, w.Body.String())
	}

	// 2. Enforce mode on pass-through /v1/messages and /v1/completions.
	cleanAnth := `{"model":"` + postBlockClaude + `","max_tokens":32,"messages":[{"role":"user","content":"Reply only: OK"}]}`
	ssnAnth := `{"model":"` + postBlockClaude + `","max_tokens":32,"messages":[{"role":"user","content":"My SSN is 078-05-1120"}]}`
	if w := post(policyKey, "/v1/messages", cleanAnth); w.Code != http.StatusOK {
		t.Fatalf("enforce clean /v1/messages: status=%d body=%s", w.Code, w.Body.String())
	}
	if w := post(policyKey, "/v1/messages", ssnAnth); w.Code != http.StatusForbidden {
		t.Fatalf("enforce SSN /v1/messages: status=%d body=%s, want 403", w.Code, w.Body.String())
	}

	cleanComp := `{"model":"gpt-4o","prompt":"Reply only: OK"}`
	ssnComp := `{"model":"gpt-4o","prompt":"My SSN is 078-05-1120"}`
	if w := post(policyKey, "/v1/completions", cleanComp); w.Code != http.StatusOK {
		t.Fatalf("enforce clean /v1/completions: status=%d body=%s", w.Code, w.Body.String())
	}
	if w := post(policyKey, "/v1/completions", ssnComp); w.Code != http.StatusForbidden {
		t.Fatalf("enforce SSN /v1/completions: status=%d body=%s, want 403", w.Code, w.Body.String())
	}

	// 3. Monitor mode: clean text has NO triggered guardrail headers; SSN records pii-detection while allowing 200.
	setMode("monitor")
	if err := grPlugin.ReloadOrg(orgID); err != nil {
		t.Fatal(err)
	}

	w = post(policyKey, "/v1/chat/completions", cleanChat)
	if w.Code != http.StatusOK {
		t.Fatalf("monitor clean chat: status=%d body=%s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("X-Agentcc-Guardrails-Triggered"); got != "" {
		t.Fatalf("monitor clean chat X-Agentcc-Guardrails-Triggered=%q, want empty", got)
	}

	w = post(policyKey, "/v1/chat/completions", ssnChat)
	if w.Code != http.StatusOK {
		t.Fatalf("monitor SSN chat: status=%d body=%s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("X-Agentcc-Guardrails-Triggered"); got != "pii-detection" {
		t.Fatalf("monitor SSN chat X-Agentcc-Guardrails-Triggered=%q, want pii-detection", got)
	}
	if got := w.Header().Get("X-Agentcc-Guardrail-Action"); got != "log" {
		t.Fatalf("monitor SSN chat X-Agentcc-Guardrail-Action=%q, want log", got)
	}
}
