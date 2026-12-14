package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestProviderSupportsMultipleChoices_UsesAPIFormat(t *testing.T) {
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"custom-oai":     {APIFormat: "openai", BaseURL: "https://oai.example"},
		"custom-claude":  {APIFormat: "anthropic", BaseURL: "https://claude.example"},
		"openai-aliased": {APIFormat: "anthropic", BaseURL: "https://alias.example"},
		"vertex-global":  {APIFormat: "gemini", BaseURL: "https://vertex.example"},
	}, false)

	h := &Handlers{orgProviderCache: cache}

	if !h.providerSupportsMultipleChoices("custom-oai", nil) {
		t.Fatal("expected custom-oai (api_format=openai) to support n > 1")
	}
	if h.providerSupportsMultipleChoices("custom-claude", nil) {
		t.Fatal("expected custom-claude (api_format=anthropic) to reject n > 1")
	}
	if h.providerSupportsMultipleChoices("openai-aliased", nil) {
		t.Fatal("expected openai-aliased (api_format=anthropic) to reject n > 1")
	}
	if !h.providerSupportsMultipleChoices("vertex-global", nil) {
		t.Fatal("expected vertex-global (api_format=gemini) to support n > 1")
	}

	orgCfg := &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"tenant-oai": {
				Enabled:   true,
				APIKey:    "k",
				BaseURL:   "https://tenant.example",
				APIFormat: "openai",
			},
			"tenant-anthropic": {
				Enabled:   true,
				APIKey:    "k",
				BaseURL:   "https://tenant-anth.example",
				APIFormat: "anthropic",
			},
		},
	}
	if !h.providerSupportsMultipleChoices("tenant-oai", orgCfg) {
		t.Fatal("expected tenant-oai (api_format=openai) to support n > 1")
	}
	if h.providerSupportsMultipleChoices("tenant-anthropic", orgCfg) {
		t.Fatal("expected tenant-anthropic (api_format=anthropic) to reject n > 1")
	}
}
