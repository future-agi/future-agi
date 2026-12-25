package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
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
	if host := h.deprecationHost(nil, "openrouter"); host != "openai" {
		t.Fatalf("the configured openrouter provider (api_format openai) has host %q", host)
	}
}

// The days on OpenAI's page hold for a provider on OpenAI's own API, by its
// address: the gateway's or an org's, whatever its name. Azure, OpenRouter, an
// own base URL and a proxy still serve the same names and go on.
func TestOpenAIsOwnDaysFollowTheAddress(t *testing.T) {
	const model = "gpt-4-turbo" // shut down 2026-10-23 on OpenAI's own API
	org := optedIn()
	org.Providers = map[string]*tenant.ProviderConfig{
		"openai":       {Enabled: true, APIKey: "k"},
		"openai-named": {Enabled: true, APIKey: "k", BaseURL: "https://api.openai.com/v1", APIFormat: "openai"},
		"openai-eu":    {Enabled: true, APIKey: "k", BaseURL: "https://eu.api.openai.com", APIFormat: "openai"},
		"azure-east":   {Enabled: true, APIKey: "k", BaseURL: "https://acme.openai.azure.com", APIFormat: "azure"},
		"router":       {Enabled: true, APIKey: "k", BaseURL: "https://openrouter.ai/api/v1", APIFormat: "openai"},
		"proxy":        {Enabled: true, APIKey: "k", BaseURL: "https://llm.example.com/api.openai.com/v1", APIFormat: "openai"},
		"lookalike":    {Enabled: true, APIKey: "k", BaseURL: "https://api.openai.com.example.com/v1", APIFormat: "openai"},
		"groq":         {Enabled: true, APIKey: "k"},
		"operator":     {Enabled: true, APIKey: "k", BaseURL: "https://api.openai.com/v1", APIFormat: "openai", Models: []string{model}},
	}
	g := newEligGateway(t, eligOpts{org: org, orModels: map[string]*catalog.Model{"openai/" + model: eligModel("openai/"+model, 0.3e-6)}})
	h := g.srv.handlers

	for id, ended := range map[string]bool{
		"openai": true, "openai-named": true, "openai-eu": true, "operator": true,
		"azure-east": false, "router": false, "proxy": false, "lookalike": false, "groq": false,
	} {
		apiErr := h.shutDownModel(org, id, id+"/"+model)
		if (apiErr != nil) != ended || h.isModelShutDown(org, id, model) != ended {
			t.Errorf("%s through %s (%s): refused %v, left out of the list %t, want both %t",
				model, id, org.Providers[id].BaseURL, apiErr, h.isModelShutDown(org, id, model), ended)
		}
	}
	// The operator's own provider of that name, at another address.
	if apiErr := h.shutDownModel(nil, "operator", model); apiErr != nil {
		t.Errorf("%s through the operator's own base URL: refused %+v", model, apiErr)
	}

	hosts := providerHostsFor(&config.Config{Providers: map[string]config.ProviderConfig{
		"main":  {BaseURL: "https://api.openai.com", APIFormat: "openai"},
		"proxy": {BaseURL: "http://127.0.0.1:4000", APIFormat: "openai"},
	}}, nil)
	if hosts["main"] != modeldb.OpenAIAPI || hosts["proxy"] != "openai" {
		t.Errorf("hosts of the configured providers: %v", hosts)
	}

	if t.Failed() {
		return // a request that is not refused would go to OpenAI
	}

	// A chat request on the org's own OpenAI key is refused before any
	// upstream. The operator's provider at another address and OpenRouter
	// serve the same name.
	expectRefused(t, g.chat(t, eligChat("operator/"+model, "")), http.StatusGone, eligibility.CodeModelExpired, eligibility.CodeModelExpired)
	if n := len(g.or.received()) + len(g.operator.received()); n != 0 {
		t.Fatalf("the refused request reached an upstream %d time(s)", n)
	}
	elsewhere := optedIn()
	elsewhere.Providers = map[string]*tenant.ProviderConfig{"operator": {Enabled: true, APIKey: "k", Models: []string{model}}}
	g.tenants.Set(eligOrg, elsewhere)
	for name, up := range map[string]*hookUpstream{"operator/" + model: g.operator, "openai/" + model: g.or} {
		if w := g.chat(t, eligChat(name, "")); w.Code != http.StatusOK || len(up.received()) != 1 {
			t.Errorf("%s: status %d, %d upstream calls, body %s", name, w.Code, len(up.received()), w.Body)
		}
	}
}
