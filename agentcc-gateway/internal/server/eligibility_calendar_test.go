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
