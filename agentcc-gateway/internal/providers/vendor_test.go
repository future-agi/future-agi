package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The address says whose API a connection calls, whatever its name; the type
// says it where the address is a proxy's.
func TestVendorIsReadFromTheAddress(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		id   string
		cfg  config.ProviderConfig
		want string
	}{
		{"openrouter", config.ProviderConfig{Type: "openrouter"}, "openrouter"},
		{"team-router", config.ProviderConfig{BaseURL: "https://openrouter.ai/api", APIFormat: "openai"}, "openrouter"},
		{"openai", config.ProviderConfig{Type: "openai", BaseURL: "https://OpenRouter.ai/api", APIFormat: "openai"}, "openrouter"},
		{"router", config.ProviderConfig{Type: "openrouter", BaseURL: "https://proxy.example.com"}, "openrouter"},
		{"local", config.ProviderConfig{Type: "openai", BaseURL: "https://models.example.com", APIFormat: "openai"}, ""},
		{"claude", config.ProviderConfig{BaseURL: "https://api.anthropic.com", APIFormat: "anthropic"}, ""},
	} {
		config.ApplyProviderPreset(&tc.cfg)
		p, err := createProvider(tc.id, tc.cfg)
		if err != nil {
			t.Fatal(err)
		}
		if got := Vendor(p); got != tc.want {
			t.Errorf("%s at %s: vendor %q, want %q", tc.id, tc.cfg.BaseURL, got, tc.want)
		}
		_ = p.Close()
	}
	if got := Vendor(nil); got != "" {
		t.Errorf("no provider: vendor %q", got)
	}
}
