package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing/reqopts"
)

// TestMultipleChoicesOnRoutedRequests: n > 1 reaches every OpenAI-format
// upstream as sent, OpenRouter included, streamed or not, and that upstream
// decides; a managed request keeps the managed allowlist's refusal.
func TestMultipleChoicesOnRoutedRequests(t *testing.T) {
	g := newRoutingGateway(t, byokOrg())
	for _, fields := range []string{`"n":2`, `"n":2,"stream":true`} {
		if w := g.chat(t, body(managedModel, fields)); w.Code != http.StatusOK {
			t.Fatalf("%s to the organization's OpenRouter key: status %d body %s", fields, w.Code, w.Body)
		}
		if got := lastBody(t, g.openrouter)["n"]; got != float64(2) {
			t.Fatalf("%s: OpenRouter upstream n = %v, want 2", fields, got)
		}
	}

	if w := g.chat(t, body("gpt-4o", `"n":2`)); w.Code != http.StatusOK {
		t.Fatalf("n > 1 to the operator provider: status %d body %s", w.Code, w.Body)
	}
	if got := lastBody(t, g.operator)["n"]; got != float64(2) {
		t.Fatalf("operator upstream n = %v, want 2", got)
	}

	m := newRoutingGateway(t, managedOrg())
	expect400(t, m.chat(t, body(managedModel, `"n":3`)), reqopts.CodeUnsupportedFieldForManaged, "n")
}

// TestMultipleChoicesOnAnAnthropicProvider: the Anthropic API has no n, so the
// request is answered with the one choice that API returns, and n is not sent.
func TestMultipleChoicesOnAnAnthropicProvider(t *testing.T) {
	const model = "claude-sonnet-5-5"
	sent := make(chan map[string]any, 4)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/v1/messages" {
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		var request map[string]any
		_ = json.NewDecoder(r.Body).Decode(&request)
		sent <- request
		_, _ = w.Write([]byte(`{"id":"msg_1","type":"message","role":"assistant","model":"` + model +
			`","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":1}}`))
	}))
	defer upstream.Close()

	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "choices", Key: "sk-choices", Owner: "t", KeyType: "internal"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic-key",
		APIFormat: "anthropic", Models: []string{model}, AutoDiscover: &off}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body(model, `"n":2`)))
	req.Header.Set("Authorization", "Bearer sk-choices")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	var answer struct {
		Choices []json.RawMessage `json:"choices"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil || w.Code != http.StatusOK || len(answer.Choices) != 1 {
		t.Fatalf("status %d, %d choices, want 200 with one; body %s", w.Code, len(answer.Choices), w.Body)
	}
	if len(sent) != 1 {
		t.Fatalf("the upstream received %d requests, want 1", len(sent))
	}
	if _, ok := (<-sent)["n"]; ok {
		t.Fatal("n was sent to the Anthropic API")
	}
}

func TestOperatorGuardrailChecksOmitsSecrets(t *testing.T) {
	checks := operatorGuardrailChecks(&config.Config{
		Guardrails: config.GuardrailsConfig{
			Enabled: true,
			Rules: []config.GuardrailRuleConfig{
				{Name: "pii-detection", Stage: "pre", Action: "block", Config: map[string]interface{}{"api_key": "top-secret"}},
			},
		},
	})
	if len(checks) != 1 || checks[0]["name"] != "pii-detection" || checks[0]["action"] != "block" {
		t.Fatalf("unexpected checks: %+v", checks)
	}
	if _, leaked := checks[0]["config"]; leaked {
		t.Fatal("operatorGuardrailChecks must not include rule config or secrets")
	}
}
