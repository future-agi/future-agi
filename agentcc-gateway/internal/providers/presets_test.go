package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// ---------------------------------------------------------------------------
// 1. applyProviderPreset — empty Type does nothing
// ---------------------------------------------------------------------------

func TestPreset_EmptyType(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type:      "",
		BaseURL:   "",
		APIFormat: "",
	}
	applyProviderPreset(cfg)

	if cfg.BaseURL != "" {
		t.Errorf("BaseURL = %q, want empty (no preset applied)", cfg.BaseURL)
	}
	if cfg.APIFormat != "" {
		t.Errorf("APIFormat = %q, want empty (no preset applied)", cfg.APIFormat)
	}
}

// ---------------------------------------------------------------------------
// 2. applyProviderPreset — unknown Type does nothing
// ---------------------------------------------------------------------------

func TestPreset_UnknownType(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type:      "nonexistent-provider-xyz",
		BaseURL:   "",
		APIFormat: "",
	}
	applyProviderPreset(cfg)

	if cfg.BaseURL != "" {
		t.Errorf("BaseURL = %q, want empty (unknown type)", cfg.BaseURL)
	}
	if cfg.APIFormat != "" {
		t.Errorf("APIFormat = %q, want empty (unknown type)", cfg.APIFormat)
	}
}

// ---------------------------------------------------------------------------
// 3. applyProviderPreset — known type "groq" fills BaseURL and APIFormat
// ---------------------------------------------------------------------------

func TestPreset_Groq(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type: "groq",
	}
	applyProviderPreset(cfg)

	wantURL := "https://api.groq.com/openai"
	wantFmt := "openai"

	if cfg.BaseURL != wantURL {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, wantURL)
	}
	if cfg.APIFormat != wantFmt {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, wantFmt)
	}
}

func TestPreset_GreenPT(t *testing.T) {
	cfg := &config.ProviderConfig{Type: "greenpt"}
	applyProviderPreset(cfg)

	if cfg.BaseURL != "https://api.greenpt.ai" {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, "https://api.greenpt.ai")
	}
	if cfg.APIFormat != "openai" {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, "openai")
	}
	if cfg.APIPathPrefix == nil || *cfg.APIPathPrefix != "/v1" {
		t.Errorf("APIPathPrefix = %v, want /v1", cfg.APIPathPrefix)
	}
}

func TestPreset_Morse(t *testing.T) {
	cfg := &config.ProviderConfig{Type: "morse"}
	applyProviderPreset(cfg)

	if cfg.BaseURL != "https://inference.trymorse.ai" {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, "https://inference.trymorse.ai")
	}
	if cfg.APIFormat != "openai" {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, "openai")
	}
	if cfg.APIPathPrefix == nil || *cfg.APIPathPrefix != "/v1" {
		t.Errorf("APIPathPrefix = %v, want /v1", cfg.APIPathPrefix)
	}

	wantChat := "https://inference.trymorse.ai/v1/chat/completions"
	if got := cfg.EndpointURL("/v1/chat/completions"); got != wantChat {
		t.Errorf("EndpointURL(/v1/chat/completions) = %q, want %q", got, wantChat)
	}

	custom := &config.ProviderConfig{
		Type:      "morse",
		BaseURL:   "https://custom.example.com",
		APIFormat: "custom-format",
	}
	applyProviderPreset(custom)
	if custom.BaseURL != "https://custom.example.com" {
		t.Errorf("BaseURL = %q, want explicit custom URL", custom.BaseURL)
	}
	if custom.APIFormat != "custom-format" {
		t.Errorf("APIFormat = %q, want explicit custom format", custom.APIFormat)
	}
}

// ---------------------------------------------------------------------------
// 4. applyProviderPreset — "azure" fills only APIFormat (no BaseURL in preset)
// ---------------------------------------------------------------------------

func TestPreset_Azure(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type: "azure",
	}
	applyProviderPreset(cfg)

	if cfg.BaseURL != "" {
		t.Errorf("BaseURL = %q, want empty (azure preset has no BaseURL)", cfg.BaseURL)
	}
	wantFmt := "azure"
	if cfg.APIFormat != wantFmt {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, wantFmt)
	}
}

// ---------------------------------------------------------------------------
// 4b. applyProviderPreset — known type "telnyx" fills BaseURL and APIFormat
// ---------------------------------------------------------------------------

func TestPreset_Telnyx(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type: "telnyx",
	}
	applyProviderPreset(cfg)

	// Telnyx serves the OpenAI routes under /v2/ai/openai with no version
	// segment; .../v2/ai/v1/chat/completions returns 404.
	wantURL := "https://api.telnyx.com/v2/ai"
	wantFmt := "openai"
	wantPrefix := "/openai"

	if cfg.BaseURL != wantURL {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, wantURL)
	}
	if cfg.APIFormat != wantFmt {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, wantFmt)
	}
	if cfg.APIPathPrefix == nil {
		t.Fatal("APIPathPrefix = nil, want a stated prefix")
	}
	if *cfg.APIPathPrefix != wantPrefix {
		t.Errorf("APIPathPrefix = %q, want %q", *cfg.APIPathPrefix, wantPrefix)
	}

	wantChat := "https://api.telnyx.com/v2/ai/openai/chat/completions"
	if got := cfg.EndpointURL("/v1/chat/completions"); got != wantChat {
		t.Errorf("EndpointURL(/v1/chat/completions) = %q, want %q", got, wantChat)
	}
}

// ---------------------------------------------------------------------------
// 4c. applyProviderPreset — known type "atlascloud" fills BaseURL and APIFormat
// ---------------------------------------------------------------------------

func TestPreset_AtlasCloud(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type: "atlascloud",
	}
	applyProviderPreset(cfg)

	wantURL := "https://api.atlascloud.ai"
	wantFmt := "openai"
	wantPrefix := "/v1"

	if cfg.BaseURL != wantURL {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, wantURL)
	}
	if cfg.APIFormat != wantFmt {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, wantFmt)
	}
	// The version segment lives in APIPathPrefix rather than in BaseURL.
	// Leaving it unset would resolve to "" and strip /v1 from every request.
	if cfg.APIPathPrefix == nil {
		t.Fatal("APIPathPrefix = nil, want a stated prefix")
	}
	if *cfg.APIPathPrefix != wantPrefix {
		t.Errorf("APIPathPrefix = %q, want %q", *cfg.APIPathPrefix, wantPrefix)
	}

	wantChat := "https://api.atlascloud.ai/v1/chat/completions"
	if got := cfg.EndpointURL("/v1/chat/completions"); got != wantChat {
		t.Errorf("EndpointURL(/v1/chat/completions) = %q, want %q", got, wantChat)
	}
}

// ---------------------------------------------------------------------------
// 4d. applyProviderPreset — known type "deepinfra" uses /v1/openai prefix
// ---------------------------------------------------------------------------

func TestPreset_DeepInfra(t *testing.T) {
	cfg := &config.ProviderConfig{
		Type: "deepinfra",
	}
	applyProviderPreset(cfg)

	// DeepInfra serves OpenAI-compatible routes under /v1/openai.
	wantURL := "https://api.deepinfra.com"
	wantFmt := "openai"
	wantPrefix := "/v1/openai"

	if cfg.BaseURL != wantURL {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, wantURL)
	}
	if cfg.APIFormat != wantFmt {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, wantFmt)
	}
	if cfg.APIPathPrefix == nil {
		t.Fatal("APIPathPrefix = nil, want a stated prefix")
	}
	if *cfg.APIPathPrefix != wantPrefix {
		t.Errorf("APIPathPrefix = %q, want %q", *cfg.APIPathPrefix, wantPrefix)
	}

	wantChat := "https://api.deepinfra.com/v1/openai/chat/completions"
	if got := cfg.EndpointURL("/v1/chat/completions"); got != wantChat {
		t.Errorf("EndpointURL(/v1/chat/completions) = %q, want %q", got, wantChat)
	}
}

// ---------------------------------------------------------------------------
// 5. applyProviderPreset — explicit BaseURL is NOT overridden by preset
// ---------------------------------------------------------------------------

func TestPreset_ExplicitBaseURLPreserved(t *testing.T) {
	customURL := "https://my-custom-groq-proxy.example.com"
	cfg := &config.ProviderConfig{
		Type:    "groq",
		BaseURL: customURL,
	}
	applyProviderPreset(cfg)

	if cfg.BaseURL != customURL {
		t.Errorf("BaseURL = %q, want %q (explicit value must not be overridden)", cfg.BaseURL, customURL)
	}
	// APIFormat should still be filled from the preset since it was empty.
	if cfg.APIFormat != "openai" {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, "openai")
	}
}

// ---------------------------------------------------------------------------
// 6. applyProviderPreset — explicit APIFormat is NOT overridden by preset
// ---------------------------------------------------------------------------

func TestPreset_ExplicitAPIFormatPreserved(t *testing.T) {
	customFmt := "custom-format"
	cfg := &config.ProviderConfig{
		Type:      "groq",
		APIFormat: customFmt,
	}
	applyProviderPreset(cfg)

	if cfg.APIFormat != customFmt {
		t.Errorf("APIFormat = %q, want %q (explicit value must not be overridden)", cfg.APIFormat, customFmt)
	}
	// BaseURL should still be filled from the preset since it was empty.
	if cfg.BaseURL != "https://api.groq.com/openai" {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, "https://api.groq.com/openai")
	}
}

// ---------------------------------------------------------------------------
// 7. KnownProviders — verify all expected providers exist with correct values
// ---------------------------------------------------------------------------

func TestPreset_KnownProvidersComplete(t *testing.T) {
	expected := map[string]ProviderPreset{
		"groq":        {BaseURL: "https://api.groq.com/openai", APIFormat: "openai", PathPrefix: "/v1"},
		"mistral":     {BaseURL: "https://api.mistral.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"together":    {BaseURL: "https://api.together.xyz", APIFormat: "openai", PathPrefix: "/v1"},
		"fireworks":   {BaseURL: "https://api.fireworks.ai/inference", APIFormat: "openai", PathPrefix: "/v1"},
		"deepinfra":   {BaseURL: "https://api.deepinfra.com", APIFormat: "openai", PathPrefix: "/v1/openai"},
		"perplexity":  {BaseURL: "https://api.perplexity.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"cerebras":    {BaseURL: "https://api.cerebras.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"xai":         {BaseURL: "https://api.x.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"huggingface": {BaseURL: "https://router.huggingface.co", APIFormat: "openai", PathPrefix: "/v1"},
		"anyscale":    {BaseURL: "https://api.endpoints.anyscale.com", APIFormat: "openai", PathPrefix: "/v1"},
		"replicate":   {BaseURL: "https://api.replicate.com", APIFormat: "openai", PathPrefix: "/v1"},
		"openrouter":  {BaseURL: "https://openrouter.ai/api", APIFormat: "openai", PathPrefix: "/v1"},
		"minimax":     {BaseURL: "https://api.minimax.io", APIFormat: "openai", PathPrefix: "/v1"},
		"vercel":      {BaseURL: "https://ai-gateway.vercel.sh", APIFormat: "openai", PathPrefix: "/v1"},
		"orcarouter":  {BaseURL: "https://api.orcarouter.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"telnyx":      {BaseURL: "https://api.telnyx.com/v2/ai", APIFormat: "openai", PathPrefix: "/openai"},
		"api-route":   {BaseURL: "https://global.api-route.com", APIFormat: "openai", PathPrefix: "/v1"},
		"atlascloud":  {BaseURL: "https://api.atlascloud.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"nodecode":    {BaseURL: "https://api.nodecode.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"greenpt":     {BaseURL: "https://api.greenpt.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"morse":       {BaseURL: "https://inference.trymorse.ai", APIFormat: "openai", PathPrefix: "/v1"},
		"azure":       {BaseURL: "", APIFormat: "azure", PathPrefix: ""},
		"twelvelabs":  {BaseURL: "https://api.twelvelabs.io/v1.3", APIFormat: "twelvelabs", PathPrefix: ""},
	}

	// Verify every expected provider is present with the correct values.
	for name, want := range expected {
		t.Run(name, func(t *testing.T) {
			got, ok := KnownProviders[name]
			if !ok {
				t.Fatalf("KnownProviders[%q] not found", name)
			}
			if got.BaseURL != want.BaseURL {
				t.Errorf("BaseURL = %q, want %q", got.BaseURL, want.BaseURL)
			}
			if got.APIFormat != want.APIFormat {
				t.Errorf("APIFormat = %q, want %q", got.APIFormat, want.APIFormat)
			}
			// PathPrefix is a plain string, so a row that simply omits it reads
			// as "" — which means "no version segment" and silently strips /v1.
			// Assert it per row so that omission fails here rather than in prod.
			if got.PathPrefix != want.PathPrefix {
				t.Errorf("PathPrefix = %q, want %q", got.PathPrefix, want.PathPrefix)
			}
		})
	}

	// Verify no unexpected providers are in the map.
	for name := range KnownProviders {
		if _, ok := expected[name]; !ok {
			t.Errorf("unexpected provider %q found in KnownProviders", name)
		}
	}

	// Verify counts match.
	if len(KnownProviders) != len(expected) {
		t.Errorf("KnownProviders has %d entries, want %d", len(KnownProviders), len(expected))
	}
}

// ---------------------------------------------------------------------------
// 8. Table-driven test for all known providers — BaseURL and APIFormat
//    are non-empty where expected
// ---------------------------------------------------------------------------

func TestPreset_AllKnownProviders_ApplyDefaults(t *testing.T) {
	// For every known provider, verify that applyProviderPreset fills in
	// BaseURL and APIFormat correctly when the config starts empty.
	for name, preset := range KnownProviders {
		t.Run(name, func(t *testing.T) {
			cfg := &config.ProviderConfig{Type: name}
			applyProviderPreset(cfg)

			// APIFormat must always be set by a preset.
			if cfg.APIFormat == "" {
				t.Errorf("APIFormat is empty after applying preset for %q", name)
			}
			if cfg.APIFormat != preset.APIFormat {
				t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, preset.APIFormat)
			}

			// BaseURL should match the preset (may be empty for azure).
			if cfg.BaseURL != preset.BaseURL {
				t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, preset.BaseURL)
			}

			// For non-azure providers, BaseURL must be non-empty.
			if name != "azure" && cfg.BaseURL == "" {
				t.Errorf("BaseURL is empty after applying preset for %q (expected non-empty)", name)
			}

			// The preset's prefix must reach the config, and an openai-format
			// preset must state one: an omitted row would resolve to "" and
			// drop the version segment from every URL the provider builds.
			if preset.APIFormat == "openai" {
				if cfg.APIPathPrefix == nil {
					t.Fatalf("APIPathPrefix is nil after applying preset for %q", name)
				}
				if *cfg.APIPathPrefix != preset.PathPrefix {
					t.Errorf("APIPathPrefix = %q, want %q", *cfg.APIPathPrefix, preset.PathPrefix)
				}
				if preset.PathPrefix == "" {
					t.Errorf("preset %q states no PathPrefix; an openai-format preset "+
						"must state one explicitly, or every URL loses its version segment", name)
				}
			}
		})
	}
}

// ---------------------------------------------------------------------------
// 10. A preset prefix is a default, not an override — an explicit
//     api_path_prefix in the config must survive applyProviderPreset.
// ---------------------------------------------------------------------------

func TestPreset_ExplicitPathPrefixPreserved(t *testing.T) {
	for _, want := range []string{"", "/v1/openai"} {
		t.Run("prefix="+want, func(t *testing.T) {
			explicit := want
			cfg := &config.ProviderConfig{Type: "groq", APIPathPrefix: &explicit}
			applyProviderPreset(cfg)

			if cfg.APIPathPrefix == nil {
				t.Fatal("APIPathPrefix became nil")
			}
			if *cfg.APIPathPrefix != want {
				t.Errorf("APIPathPrefix = %q, want %q (explicit value must not be overridden)", *cfg.APIPathPrefix, want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// 9. Both explicit BaseURL and APIFormat preserved simultaneously
// ---------------------------------------------------------------------------

func TestPreset_BothExplicitFieldsPreserved(t *testing.T) {
	customURL := "https://proxy.example.com"
	customFmt := "custom"
	cfg := &config.ProviderConfig{
		Type:      "groq",
		BaseURL:   customURL,
		APIFormat: customFmt,
	}
	applyProviderPreset(cfg)

	if cfg.BaseURL != customURL {
		t.Errorf("BaseURL = %q, want %q", cfg.BaseURL, customURL)
	}
	if cfg.APIFormat != customFmt {
		t.Errorf("APIFormat = %q, want %q", cfg.APIFormat, customFmt)
	}
}

func TestPreset_MiniMax(t *testing.T) {
	tests := []struct {
		name         string
		cfg          config.ProviderConfig
		wantURL      string
		wantFmt      string
		wantEndpoint string
	}{
		{
			name:         "global OpenAI default",
			cfg:          config.ProviderConfig{Type: "minimax"},
			wantURL:      "https://api.minimax.io",
			wantFmt:      "openai",
			wantEndpoint: "https://api.minimax.io/v1/chat/completions",
		},
		{
			name: "China OpenAI override",
			cfg: config.ProviderConfig{
				Type:      "minimax",
				BaseURL:   "https://api.minimaxi.com",
				APIFormat: "openai",
			},
			wantURL:      "https://api.minimaxi.com",
			wantFmt:      "openai",
			wantEndpoint: "https://api.minimaxi.com/v1/chat/completions",
		},
		{
			name: "global Anthropic override",
			cfg: config.ProviderConfig{
				Type:      "minimax",
				BaseURL:   "https://api.minimax.io/anthropic",
				APIFormat: "anthropic",
			},
			wantURL: "https://api.minimax.io/anthropic",
			wantFmt: "anthropic",
		},
		{
			name: "China Anthropic override",
			cfg: config.ProviderConfig{
				Type:      "minimax",
				BaseURL:   "https://api.minimaxi.com/anthropic",
				APIFormat: "anthropic",
			},
			wantURL: "https://api.minimaxi.com/anthropic",
			wantFmt: "anthropic",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			applyProviderPreset(&tt.cfg)
			if tt.cfg.BaseURL != tt.wantURL {
				t.Errorf("BaseURL = %q, want %q", tt.cfg.BaseURL, tt.wantURL)
			}
			if tt.cfg.APIFormat != tt.wantFmt {
				t.Errorf("APIFormat = %q, want %q", tt.cfg.APIFormat, tt.wantFmt)
			}
			if tt.wantEndpoint != "" {
				if got := tt.cfg.EndpointURL("/v1/chat/completions"); got != tt.wantEndpoint {
					t.Errorf("EndpointURL = %q, want %q", got, tt.wantEndpoint)
				}
			}
		})
	}
}
