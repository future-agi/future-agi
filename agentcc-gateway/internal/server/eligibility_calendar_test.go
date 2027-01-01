package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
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
	// serving provider's host, never its gateway id.
	h := g.srv.handlers
	org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"own":          {Enabled: true, APIKey: "k", BaseURL: "https://api.openai.com/v1", APIFormat: "openai"},
		"azure-eastus": {Enabled: true, APIKey: "k", BaseURL: "https://acme-eastus.openai.azure.com", APIFormat: "azure"},
	}}
	if apiErr := h.shutDownModel(org, "own", "own/dall-e-3"); apiErr == nil ||
		apiErr.Status != http.StatusGone || apiErr.Code != eligibility.CodeModelExpired {
		t.Fatalf("dall-e-3 on OpenAI's own API: %+v, want 410 model_expired", apiErr)
	}
	for provider, model := range map[string]string{"own": "gpt-image-2", "operator": "dall-e-3"} { // the operator's is at another address
		if apiErr := h.shutDownModel(org, provider, model); apiErr != nil {
			t.Fatalf("%s on %s refused: %+v", model, provider, apiErr)
		}
	}
	if host := h.deprecationHost(org, "azure-eastus"); host != "azure" {
		t.Fatalf("an org's Azure provider named azure-eastus has host %q, want azure", host)
	}
	if host := h.deprecationHost(nil, "openrouter"); host != "openai" {
		t.Fatalf("the configured openrouter provider (api_format openai) has host %q", host)
	}
}

// OpenAI's days hold for a provider at OpenAI's own API, by its address: the gateway's
// or an org's, whatever its name. Azure, OpenRouter, an own base URL and a proxy go on.
func TestOpenAIsOwnDaysFollowTheAddress(t *testing.T) {
	const refused, left = "dall-e-3", "gpt-5" // shut down 2026-05-12 and 2026-12-11; OpenAI refuses the second itself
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
		"operator":     {Enabled: true, APIKey: "k", BaseURL: "https://api.openai.com/v1", APIFormat: "openai", Models: []string{refused}},
	}
	g := newEligGateway(t, eligOpts{org: org, orModels: map[string]*catalog.Model{"openai/" + refused: eligModel("openai/"+refused, 0.3e-6)}})
	h := g.srv.handlers

	for id, own := range map[string]bool{
		"openai": true, "openai-named": true, "openai-eu": true, "operator": true,
		"azure-east": false, "router": false, "proxy": false, "lookalike": false, "groq": false,
	} {
		for _, model := range []string{refused, left} {
			apiErr := h.shutDownModel(org, id, id+"/"+model)
			if (apiErr != nil) != (own && model == refused) || h.isModelShutDown(org, id, model) != own {
				t.Errorf("%s through %s (%s): refused %v, left out of the list %t; the day holds there: %t",
					model, id, org.Providers[id].BaseURL, apiErr, h.isModelShutDown(org, id, model), own)
			}
		}
	}
	if t.Failed() {
		return // a request that is not refused would go to OpenAI
	}

	// A chat request on the org's own OpenAI key is refused before any
	// upstream. The operator's provider at another address and OpenRouter
	// serve the same name.
	expectRefused(t, g.chat(t, eligChat("operator/"+refused, "")), http.StatusGone, eligibility.CodeModelExpired, eligibility.CodeModelExpired)
	if n := len(g.or.received()) + len(g.operator.received()); n != 0 {
		t.Fatalf("the refused request reached an upstream %d time(s)", n)
	}
	elsewhere := optedIn()
	elsewhere.Providers = map[string]*tenant.ProviderConfig{"operator": {Enabled: true, APIKey: "k", Models: []string{refused}}}
	g.tenants.Set(eligOrg, elsewhere)
	for name, up := range map[string]*hookUpstream{"operator/" + refused: g.operator, "openai/" + refused: g.or} {
		if w := g.chat(t, eligChat(name, "")); w.Code != http.StatusOK || len(up.received()) != 1 {
			t.Errorf("%s: status %d, %d upstream calls, body %s", name, w.Code, len(up.received()), w.Body)
		}
	}
}

// OpenAI shut down gpt-5-mini on 2026-12-11. The gateway does not refuse a
// call for it: OpenRouter may still serve it, and OpenAI's own 404 moves the
// call on to the caller's fallback model, as it did before.
func TestOpenAIRetiredTextModelReachesTheProvider(t *testing.T) {
	const viaRouter = "openai/gpt-5-mini"
	g := newEligGateway(t, eligOpts{org: optedIn(), orModels: map[string]*catalog.Model{viaRouter: eligModel(viaRouter, 0.3e-6)}})
	if w := g.chat(t, eligChat(viaRouter, "")); w.Code != http.StatusOK || len(g.or.received()) != 1 {
		t.Fatalf("%s through openrouter: status %d, %d upstream calls, body %s", viaRouter, w.Code, len(g.or.received()), w.Body)
	}
	g.snapshot(t)

	const retired, current = "gpt-5-mini", "gpt-6.2-sol"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		w.Header().Set("Content-Type", "application/json")
		if body.Model == retired {
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"error":{"message":"The model gpt-5-mini has been deprecated","type":"invalid_request_error","param":null,"code":"model_not_found"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","created":1,"model":"` + body.Model + `","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`))
	}))
	defer upstream.Close()
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{retired, current}, AutoDiscover: &off}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.handlers.deprecations = g.srv.handlers.deprecations
	srv.ready.Store(true)
	for extra, want := range map[string]int{"": http.StatusNotFound, `"models":["` + current + `"]`: http.StatusOK} {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(eligChat(retired, extra)))
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != want || strings.Contains(w.Body.String(), eligibility.CodeModelExpired) {
			t.Errorf("%s with %q: status %d, want %d, body %s", retired, extra, w.Code, want, w.Body)
		}
	}
}
