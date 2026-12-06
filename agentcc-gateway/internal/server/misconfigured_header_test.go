package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

const misconfiguredHeader = "x-agentcc-guardrail-misconfigured"

// misconfiguredServer runs, as static rules, a check whose provider the
// gateway does not know at unknownStage (none when empty), then Secret
// Detection as a blocking pre rule, under misconfigured_action warn.
func misconfiguredServer(t *testing.T, up *httptest.Server, unknownStage string) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-5.5"}}
	registry := map[string]guardrails.Guardrail{"secret-detection": secrets.New(nil)}
	var rules []config.GuardrailRuleConfig
	if unknownStage != "" {
		registry["unknown-provider"] = external.New("unknown-provider", map[string]interface{}{"provider": "synthetic-unknown"})
		rules = append(rules, config.GuardrailRuleConfig{Name: "unknown-provider", Stage: unknownStage, Mode: "sync", Action: "block", Threshold: 0.5})
	}
	rules = append(rules, config.GuardrailRuleConfig{Name: "secret-detection", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5})
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, FailOpen: false, MisconfiguredAction: guardrails.MisconfiguredWarn, DefaultTimeout: 5 * time.Second, Rules: rules}
	grEngine := guardrails.NewEngine(cfg.Guardrails, registry)
	providerRegistry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", providerRegistry, pipeline.NewEngine(guardrails.NewPlugin(grEngine, registry, nil, nil, nil)), nil, grEngine, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

// The x-agentcc-guardrail-misconfigured header reaches the client on every
// chat response of a request with a check left out: a success, a refusal by
// another check, streamed or not.
func TestMisconfiguredHeaderOnChatResponses(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, tc := range []struct {
			name, prompt string
			status       int
		}{
			{"admitted", "deploy it", http.StatusOK},
			{"refused by another check", "deploy with " + awsKey, http.StatusForbidden},
		} {
			t.Run(tc.name+map[bool]string{true: "/stream", false: ""}[stream], func(t *testing.T) {
				up := &dialectUpstream{reply: "ok"}
				upSrv := httptest.NewServer(up)
				defer upSrv.Close()
				srv := misconfiguredServer(t, upSrv, "pre")

				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, guardedRoutes[0].request(stream, tc.prompt))
				if w.Code != tc.status {
					t.Fatalf("status %d, want %d: %s", w.Code, tc.status, w.Body.String())
				}
				if got := w.Header().Get(misconfiguredHeader); got != "1" {
					t.Fatalf("%s = %q, want 1", misconfiguredHeader, got)
				}
			})
		}
	}
}

// A post-stage check left out of a stream is counted in the header, which
// goes out before the post stage runs, and in the terminal metadata.
func TestMisconfiguredHeaderOnStreamWithPostStageSkip(t *testing.T) {
	up := &dialectUpstream{reply: "ok"}
	upSrv := httptest.NewServer(up)
	defer upSrv.Close()
	srv := misconfiguredServer(t, upSrv, "post")

	req := guardedRoutes[0].request(true, "deploy it")
	req.Header.Set("x-agentcc-include-metadata", "true")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get(misconfiguredHeader); got != "1" {
		t.Fatalf("%s = %q, want 1 (the post-stage check)", misconfiguredHeader, got)
	}
	if !strings.Contains(w.Body.String(), `"guardrail_misconfigured":1`) {
		t.Fatalf("terminal metadata lacks the count: %s", w.Body.String())
	}
}

// A caller cannot set the count: guardrail_ metadata keys are reserved, in
// any case, so x-agentcc-metadata neither adds a header nor changes the count.
func TestMisconfiguredHeaderIgnoresCallerMetadata(t *testing.T) {
	for _, tc := range []struct {
		name, unknownStage, want string
	}{
		{"no check left out", "", ""},
		{"one check left out", "pre", "1"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := &dialectUpstream{reply: "ok"}
			upSrv := httptest.NewServer(up)
			defer upSrv.Close()
			srv := misconfiguredServer(t, upSrv, tc.unknownStage)

			req := guardedRoutes[0].request(false, "deploy it")
			req.Header.Set("x-agentcc-metadata", `{"guardrail_misconfigured":"9","GUARDRAIL_MISCONFIGURED":"9","Guardrail_Misconfigured":9}`)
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
