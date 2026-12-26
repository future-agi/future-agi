package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A Vertex AI provider of the registry routes its partner models by the name that
// Vertex AI knows, publisher included, and starts with a header the adapters refuse.
func TestRegistryVertexPartnerModels(t *testing.T) {
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	registry, err := NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{
		"vertex_ai": {APIFormat: "gemini", BaseURL: "https://aiplatform.googleapis.com", APIKey: "fixture",
			Headers: map[string]string{"x-gcp-project": "p-1", "x-gcp-location": "global"},
			Models:  []string{"gemini-3.8-flash", "claude-sonnet-5-6", "meta/llama-4-scout-17b-16e-instruct-maas"}},
		"vertex_odd": {APIFormat: "gemini", BaseURL: "https://aiplatform.googleapis.com", APIKey: "fixture",
			Headers: map[string]string{"x-note": "two\nlines"}, Models: []string{"gemini-3.8-pro"}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	defer registry.Close()
	p, ok := registry.GetProvider("vertex_ai")
	if !ok {
		t.Fatal("no provider")
	}
	for model, want := range map[string]string{
		"vertex_ai/claude-sonnet-5-6":                              "claude-sonnet-5-6",
		"vertex_ai/meta/llama-4-scout-17b-16e-instruct-maas":       "meta/llama-4-scout-17b-16e-instruct-maas",
		"vertex_ai/mistralai/codestral-2@001":                      "codestral-2@001",
		"vertex_ai/gemini-3.8-flash":                               "gemini-3.8-flash",
		"vertex_ai/publishers-other/model-of-a-new-publisher-maas": "publishers-other/model-of-a-new-publisher-maas",
	} {
		if got := registry.prefixUpstreamModel("vertex_ai", p, model); got != want {
			t.Errorf("%s is routed as %q, want %q", model, got, want)
		}
	}
	if _, ok := registry.GetProvider("vertex_odd"); !ok {
		t.Error("the provider with an odd header is gone")
	}
}
