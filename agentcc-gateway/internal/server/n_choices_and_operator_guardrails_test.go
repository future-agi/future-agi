package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing/reqopts"
)

// TestProviderRejectsMultipleChoices: the n > 1 guard decides by the routed
// provider's adapter, type and upstream host, never by the name an operator
// or org gave the provider.
func TestProviderRejectsMultipleChoices(t *testing.T) {
	h := &Handlers{}
	openaiFormat := func(name, typ, baseURL string) providers.Provider {
		t.Helper()
		p, err := openai.New(name, config.ProviderConfig{APIFormat: "openai", Type: typ, BaseURL: baseURL, APIKey: "synthetic-key"})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		return p
	}
	claude, err := anthropic.New("my-claude", config.ProviderConfig{APIFormat: "anthropic", BaseURL: "https://llm.internal.example", APIKey: "synthetic-key"})
	if err != nil {
		t.Fatal(err)
	}
	command, err := cohere.New("my-cohere", config.ProviderConfig{APIFormat: "cohere", BaseURL: "https://llm.internal.example", APIKey: "synthetic-key"})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name     string
		provider providers.Provider
		want     bool
	}{
		{"a custom-named OpenRouter-type provider", openaiFormat("team-router", "openrouter", "http://127.0.0.1:9"), true},
		{"a custom-named provider on openrouter.ai", openaiFormat("team-router", "", "https://openrouter.ai/api"), true},
		{"a custom-named groq-type provider", openaiFormat("fast", "groq", "http://127.0.0.1:9"), true},
		{"a custom-named provider on api.deepseek.com", openaiFormat("ds", "", "https://api.deepseek.com"), true},
		{"a custom-named perplexity-type provider", openaiFormat("search", "perplexity", "http://127.0.0.1:9"), true},
		{"a custom-named Anthropic-format provider", claude, true},
		{"a custom-named Cohere-format provider", command, true},
		{"an OpenAI-format provider merely named openrouter", openaiFormat("openrouter", "", "https://api.openai.com"), false},
		{"an OpenAI-format provider merely named anthropic", openaiFormat("anthropic", "", "https://api.openai.com"), false},
		{"a plain OpenAI provider", openaiFormat("openai", "", "https://api.openai.com"), false},
		{"together, which accepts n", openaiFormat("together", "together", "https://api.together.xyz"), false},
		{"fireworks, which accepts n", openaiFormat("fireworks", "fireworks", "https://api.fireworks.ai/inference"), false},
		{"xai, which accepts n", openaiFormat("xai", "xai", "https://api.x.ai"), false},
		{"mistral, which accepts n", openaiFormat("mistral", "mistral", "https://api.mistral.ai"), false},
	} {
		if got := h.providerRejectsMultipleChoices(&models.RequestContext{Provider: tc.provider.ID()}, tc.provider); got != tc.want {
			t.Errorf("%s: providerRejectsMultipleChoices = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// TestMultipleChoicesGuardOnRoutedRequests: n > 1 to a BYOK OpenRouter route
// is a 400 naming n before anything is sent; to a provider that takes n it
// passes; a managed request keeps the managed allowlist's refusal.
func TestMultipleChoicesGuardOnRoutedRequests(t *testing.T) {
	g := newRoutingGateway(t, byokOrg())
	before := len(g.openrouter.received())
	expect400(t, g.chat(t, body(managedModel, `"n":2`)), "unsupported_parameter", "n")
	if len(g.openrouter.received()) != before {
		t.Fatal("a refused n > 1 request reached the OpenRouter upstream")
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
