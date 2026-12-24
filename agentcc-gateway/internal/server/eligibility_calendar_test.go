package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A request for a model that catalog/deprecations.json
// lists past its shutdown date is refused with 410 model_expired before any
// upstream is called, on a chat route (eligibility rule 4) and on the image
// route (which runs no eligibility), even when no catalog entry carries an
// expiration date. The gone model is imagen-3.0-generate-002, shut down on
// 2025-11-10: gemini-2.5-flash-image serves until
// 2027-03-15 in the corrected calendar.
func TestCalendarShutdownRefusedBeforeUpstream(t *testing.T) {
	const gone, live = "google/imagen-3.0-generate-002", "google/gemini-3.1-flash-image"
	g := newEligGateway(t, eligOpts{org: optedIn(), orModels: map[string]*catalog.Model{
		gone: eligModel(gone, 0.3e-6), live: eligModel(live, 0.3e-6),
	}})

	expectRefused(t, g.chat(t, eligChat(gone, "")), http.StatusGone, eligibility.CodeModelExpired, eligibility.CodeModelExpired)
	if n := len(g.or.received()); n != 0 {
		t.Fatalf("a shut-down model reached the upstream %d time(s)", n)
	}

	w := g.chat(t, eligChat(live, ""))
	if w.Code != http.StatusOK {
		t.Fatalf("the replacement %s: status %d, body %s", live, w.Code, w.Body)
	}
	g.snapshot(t)

	// The image handler runs no eligibility; it asks shutDownModel, by the
	// serving provider's type, never its gateway id.
	h := g.srv.handlers
	if apiErr := h.shutDownModel(nil, "operator", "operator/dall-e-3"); apiErr == nil ||
		apiErr.Status != http.StatusGone || apiErr.Code != eligibility.CodeModelExpired {
		t.Fatalf("dall-e-3 on the operator's openai provider: %+v, want 410 model_expired", apiErr)
	}
	if apiErr := h.shutDownModel(nil, "operator", "gpt-image-2"); apiErr != nil {
		t.Fatalf("gpt-image-2 refused: %+v", apiErr)
	}
	org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"azure-eastus": {Enabled: true, APIKey: "k", BaseURL: "https://acme-eastus.openai.azure.com", APIFormat: "azure"},
	}}
	if host := h.deprecationHost(org, "azure-eastus"); host != "azure" {
		t.Fatalf("an org's Azure provider named azure-eastus has host %q, want azure", host)
	}
	if host := h.deprecationHost(nil, "openrouter"); host != "openai-compatible" {
		t.Fatalf("the configured openrouter provider (api_format openai) has host %q", host)
	}
	// An org's own provider that names no address is called at its vendor's.
	org = &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"groq":   {Enabled: true, APIKey: "k", APIFormat: "openai"},
		"openai": {Enabled: true, APIKey: "k", APIFormat: "openai"},
	}}
	for id, want := range map[string]string{"groq": "openai-compatible", "openai": "openai"} {
		if host := h.deprecationHost(org, id); host != want {
			t.Fatalf("an org's %s provider with no base_url has host %q, want %q", id, host, want)
		}
	}
}

// OpenAI shut down gpt-5-mini on 2026-12-11. OpenRouter, Azure and customers'
// proxies speak OpenAI's format and answer for themselves, so a call for the
// model through one of them reaches it; only OpenAI's own API is refused.
func TestOpenAIShutdownDoesNotRefuseOtherServices(t *testing.T) {
	const model = "openai/gpt-5-mini"
	g := newEligGateway(t, eligOpts{org: optedIn(), orModels: map[string]*catalog.Model{model: eligModel(model, 0.3e-6)}})
	if w := g.chat(t, eligChat(model, "")); w.Code != http.StatusOK || len(g.or.received()) != 1 {
		t.Fatalf("%s through openrouter: status %d, %d upstream calls, body %s", model, w.Code, len(g.or.received()), w.Body)
	}
	g.snapshot(t)

	h := g.srv.handlers
	org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}}
	for id, base := range map[string]string{
		"openai": "https://api.openai.com/v1", "my-openrouter": "https://openrouter.ai/api",
		"azure-v1": "https://acme.openai.azure.com/openai/v1", "proxy": "http://litellm.internal:4000",
	} {
		org.Providers[id] = &tenant.ProviderConfig{Enabled: true, APIKey: "k", BaseURL: base, APIFormat: "openai"}
	}
	for id, wantGone := range map[string]bool{"openai": true, "my-openrouter": false, "azure-v1": false, "proxy": false, "a-connected-account": false} {
		if gone := h.isModelShutDown(org, id, model); gone != wantGone {
			t.Errorf("%s through %s: shut down = %t, want %t", model, id, gone, wantGone)
		}
	}
}
