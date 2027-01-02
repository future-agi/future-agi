package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A provider has two sets of defaults: its preset (type in config.yaml) and its
// default endpoint (an org's key for a provider that config.yaml does not have).
// Both must call the same URL.
func TestDefaultEndpointsMatchThePresets(t *testing.T) {
	t.Parallel()
	shared := 0
	for name, preset := range config.KnownProviders {
		baseURL, format, ok := defaultProviderEndpoint(name)
		if !ok {
			continue
		}
		shared++
		if format != preset.APIFormat {
			t.Errorf("%s: format %q, the preset has %q", name, format, preset.APIFormat)
		}
		byPreset := config.ProviderConfig{Type: name}
		config.ApplyProviderPreset(&byPreset)
		byDefault := config.ProviderConfig{BaseURL: baseURL, APIFormat: format}
		for _, path := range []string{"/v1/chat/completions", "/v1/models"} {
			if got, want := byDefault.EndpointURL(path), byPreset.EndpointURL(path); got != want {
				t.Errorf("%s: the default endpoint calls %q, the preset %q", name, got, want)
			}
		}
	}
	if shared < 7 {
		t.Errorf("only %d providers have both", shared)
	}
}

// Together's API is at two addresses. Providers saved with the older one are still
// Together's, for prices too.
func TestTogethersOlderAddressIsStillTogether(t *testing.T) {
	t.Parallel()
	for _, baseURL := range []string{"https://api.together.ai", "https://api.together.xyz", "https://api.together.xyz/v1"} {
		p, err := createProvider("team-models", config.ProviderConfig{BaseURL: baseURL, APIFormat: "openai"})
		if err != nil {
			t.Fatal(err)
		}
		if got := Vendor(p); got != "together" {
			t.Errorf("%s: vendor %q, want together", baseURL, got)
		}
		_ = p.Close()
	}
}
