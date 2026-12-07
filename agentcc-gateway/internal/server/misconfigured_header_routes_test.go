package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// routesMisconfiguredServer runs, as static rules, a check whose provider the
// gateway does not know at unknownStage, then Secret Detection as a blocking
// pre rule, under misconfigured_action action and the given streaming
// checker settings. Its provider serves chat, speech and image models.
func routesMisconfiguredServer(t *testing.T, up *httptest.Server, action, unknownStage string, streaming config.StreamingGuardrailConfig) *Server {
	t.Helper()
	return routesServerWith(t, up, action, unknownStage, streaming, external.New("unknown-provider", map[string]interface{}{"provider": "synthetic-unknown"}))
}

// routesServerWith is routesMisconfiguredServer with check, registered under
// the name "unknown-provider", in place of the check whose provider is
// unknown.
func routesServerWith(t *testing.T, up *httptest.Server, action, unknownStage string, streaming config.StreamingGuardrailConfig, check guardrails.Guardrail) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-5.5", "tts-1", "dall-e-3"}}
	registry := map[string]guardrails.Guardrail{
		"secret-detection": secrets.New(nil),
		"unknown-provider": check,
	}
	rules := []config.GuardrailRuleConfig{
		{Name: "unknown-provider", Stage: unknownStage, Mode: "sync", Action: "block", Threshold: 0.5},
		{Name: "secret-detection", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
	}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, FailOpen: true, MisconfiguredAction: action, DefaultTimeout: 5 * time.Second, Rules: rules, Streaming: streaming}
	grEngine := guardrails.NewEngine(cfg.Guardrails, registry)
	providerRegistry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", providerRegistry, pipeline.NewEngine(guardrails.NewPlugin(grEngine, registry, nil, nil, nil)), nil, grEngine, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

// Each error writer that sets x-agentcc-guardrail-misconfigured carries it on
// an error response: a refusal by another check on completions and on
// responses (streamed or not), as on chat, and a provider error on image
// generation, a route whose upstream here has no such endpoint.
func TestMisconfiguredHeaderOnErrorsOfOtherRoutes(t *testing.T) {
	refused := "deploy with " + awsKey
	for _, tc := range []struct {
		name, path, body string
		refusal          bool
	}{
		{"completions", "/v1/completions", fmt.Sprintf(`{"model":"gpt-5.5","prompt":%q}`, refused), true},
		{"responses", "/v1/responses", fmt.Sprintf(guardedRoutes[3].body, false, refused), true},
		{"responses stream", "/v1/responses", fmt.Sprintf(guardedRoutes[3].body, true, refused), true},
		{"images", "/v1/images/generations", `{"model":"dall-e-3","prompt":"a synthetic landscape"}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := &dialectUpstream{reply: "ok"}
			upSrv := httptest.NewServer(up)
			defer upSrv.Close()
			srv := routesMisconfiguredServer(t, upSrv, guardrails.MisconfiguredWarn, "pre", config.StreamingGuardrailConfig{})

			req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if tc.refusal && (w.Code != http.StatusForbidden || up.served() != 0) {
				t.Fatalf("status %d, upstream calls %d; want 403 and none: %s", w.Code, up.served(), w.Body.String())
			}
			if w.Code < http.StatusBadRequest {
				t.Fatalf("status %d, want an error response: %s", w.Code, w.Body.String())
			}
			if got := w.Header().Get(misconfiguredHeader); got != "1" {
				t.Fatalf("%s = %q, want 1", misconfiguredHeader, got)
			}
		})
	}
}

// A caller cannot send the header itself: a request header of that name is
// ignored, and the response carries the gateway's own count only.
func TestMisconfiguredHeaderIgnoresCallerHeader(t *testing.T) {
	for _, tc := range []struct{ name, unknownStage, want string }{
		{"no check left out", "", ""},
		{"one check left out", "pre", "1"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := &dialectUpstream{reply: "ok"}
			upSrv := httptest.NewServer(up)
			defer upSrv.Close()
			srv := misconfiguredServer(t, upSrv, tc.unknownStage)

			req := guardedRoutes[0].request(false, "deploy it")
			req.Header.Set("X-Agentcc-Guardrail-Misconfigured", "9")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("status %d: %s", w.Code, w.Body.String())
			}
			if got := w.Header().Get(misconfiguredHeader); got != tc.want {
				t.Fatalf("%s = %q, want %q", misconfiguredHeader, got, tc.want)
			}
		})
	}
}

// Under misconfigured_action block, a static post-stage rule that can never
// run refuses a streamed chat request before any content goes out, with
// streaming checks off, with the disclaimer action, and with the stop action
// on output shorter than the check interval: the unavailable 503, no SSE
// data and no upstream call. fail_open does not admit it.
func TestBlockRefusesAStreamWithAPostRuleThatCannotRun(t *testing.T) {
	for name, streaming := range map[string]config.StreamingGuardrailConfig{
		"streaming checks off": {},
		"disclaimer":           {Enabled: true, CheckInterval: 100, FailureAction: "disclaimer"},
		"stop, short output":   {Enabled: true, CheckInterval: 10000, FailureAction: "stop"},
	} {
		t.Run(name, func(t *testing.T) {
			up := &dialectUpstream{reply: "synthetic streamed reply"}
			upSrv := httptest.NewServer(up)
			defer upSrv.Close()
			srv := routesMisconfiguredServer(t, upSrv, guardrails.MisconfiguredBlock, "post", streaming)

			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, guardedRoutes[0].request(true, "deploy it"))
			body := w.Body.String()
			if w.Code != http.StatusServiceUnavailable || !strings.Contains(body, "guardrail_unavailable") {
				t.Fatalf("status %d, want the unavailable 503: %s", w.Code, body)
			}
			if strings.Contains(body, "data:") || strings.Contains(body, "synthetic streamed reply") || up.served() != 0 {
				t.Fatalf("content went out (upstream calls %d): %s", up.served(), body)
			}
		})
	}
}

// The same holds for a post-stage rule of a real check type known, before any
// call, never to run: a webhook with no url or a negative retry count, an
// external check missing its credential, a llama_guard check with no endpoint,
// an evaluation check missing its keys. Under block the streamed request is
// refused with the unavailable 503 before any data event and before the
// upstream is called, on chat and on the Responses route.
func TestBlockRefusesAStreamWithAPostRuleMissingItsConfig(t *testing.T) {
	t.Setenv("FI_API_KEY", "")
	t.Setenv("FI_SECRET_KEY", "")
	checks := map[string]guardrails.Guardrail{
		"webhook without url":         webhook.New("unknown-provider", map[string]interface{}{"url": ""}),
		"webhook negative retry":      webhook.New("unknown-provider", map[string]interface{}{"url": "https://synthetic-host.example.test/check", "retry": -1}),
		"external without credential": external.New("unknown-provider", map[string]interface{}{"provider": "lakera"}),
		"llama_guard no endpoint":     external.New("unknown-provider", map[string]interface{}{"provider": "llama_guard"}),
		"evaluation without keys":     futureagi.New("unknown-provider", map[string]interface{}{"eval_id": "synthetic"}),
	}
	for name, check := range checks {
		for _, route := range []guardedRoute{guardedRoutes[0], guardedRoutes[3]} {
			t.Run(name+"/"+route.name, func(t *testing.T) {
				up := &dialectUpstream{reply: "synthetic streamed reply"}
				upSrv := httptest.NewServer(up)
				defer upSrv.Close()
				srv := routesServerWith(t, upSrv, guardrails.MisconfiguredBlock, "post", config.StreamingGuardrailConfig{}, check)

				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, route.request(true, "deploy it"))
				body := w.Body.String()
				if w.Code != http.StatusServiceUnavailable || !strings.Contains(body, "guardrail_unavailable") {
					t.Fatalf("status %d, want the unavailable 503: %s", w.Code, body)
				}
				if strings.Contains(body, "data:") || strings.Contains(body, "synthetic streamed reply") || up.served() != 0 {
					t.Fatalf("content went out (upstream calls %d): %s", up.served(), body)
				}
			})
		}
	}
}

// Under warn, a post-stage rule known before any call never to run (here
// llama_guard with no endpoint) is left out of a streamed chat request rather
// than run at its end: the stream is relayed, and its response header counts
// the check, so the skip is flagged before any content goes out. fail_open
// (on here) plays no part.
func TestWarnFlagsAStreamWithAPostRuleWithoutAnEndpoint(t *testing.T) {
	up := &dialectUpstream{reply: "synthetic streamed reply"}
	upSrv := httptest.NewServer(up)
	defer upSrv.Close()
	check := external.New("unknown-provider", map[string]interface{}{"provider": "llama_guard"})
	srv := routesServerWith(t, upSrv, guardrails.MisconfiguredWarn, "post", config.StreamingGuardrailConfig{}, check)

	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, guardedRoutes[0].request(true, "deploy it"))
	body := w.Body.String()
	if w.Code != http.StatusOK || !strings.Contains(body, "data:") || !strings.Contains(body, "synthetic streamed reply") {
		t.Fatalf("status %d, want the stream relayed: %s", w.Code, body)
	}
	// The headers as they went out with the status, not the recorder's live
	// map, which a handler can still change after the stream has started.
	if got := w.Result().Header.Get(misconfiguredHeader); got != "1" {
		t.Fatalf("%s = %q, want 1", misconfiguredHeader, got)
	}
}

// A speech session's upgrade response carries the number of checks left out
// of it; a refused session's error response carries it too.
func TestMisconfiguredHeaderOnSpeechSessions(t *testing.T) {
	leftOut := func(cfg *config.GuardrailsConfig, checks map[string]guardrails.Guardrail) {
		checks["unknown-provider"] = external.New("unknown-provider", map[string]interface{}{"provider": "synthetic-unknown"})
		cfg.Rules = append(cfg.Rules, config.GuardrailRuleConfig{Name: "unknown-provider", Stage: "pre", Mode: "sync", Action: "block"})
	}
	for _, tc := range []struct {
		name, stage string
		status      int
	}{
		{"upgrade", "pre", http.StatusSwitchingProtocols},
		// A blocking check on synthesis output, which the relay cannot read.
		{"refusal", "post", http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newSpeechFixture(t, "cartesia", tc.stage, "static", "block", nil, leftOut)
			client, resp, _ := f.dial(t, "/cartesia/tts/websocket", nil)
			if client != nil {
				defer func() { _ = client.Close() }()
			}
			if resp == nil {
				t.Fatal("no response")
			}
			defer func() { _ = resp.Body.Close() }()
			if resp.StatusCode != tc.status {
				t.Fatalf("status %d, want %d", resp.StatusCode, tc.status)
			}
			if got := resp.Header.Get(misconfiguredHeader); got != "1" {
				t.Fatalf("%s = %q, want 1", misconfiguredHeader, got)
			}
		})
	}
}
