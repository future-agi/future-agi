package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestResolveManagedHonoursPriority(t *testing.T) {
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers["openrouter"] = config.ProviderConfig{
		Type:         "openrouter",
		BaseURL:      "https://openrouter.example.invalid/api",
		APIFormat:    "openai",
		APIKey:       "synthetic-or-key",
		Managed:      true,
		Priority:     2,
		AutoDiscover: &off,
	}
	cfg.Providers["vercel"] = config.ProviderConfig{
		Type:         "vercel",
		BaseURL:      "https://vercel.example.invalid",
		APIFormat:    "openai",
		APIKey:       "synthetic-vc-key",
		Managed:      true,
		Priority:     1,
		AutoDiscover: &off,
	}

	reg, err := NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}

	inBoth := func(providerID, model string) bool {
		return model == "openai/gpt-4o" && (providerID == "openrouter" || providerID == "vercel")
	}
	p, upstreamModel, ok := reg.ResolveManaged("openai/gpt-4o", inBoth)
	if !ok {
		t.Fatal("ResolveManaged returned ok=false")
	}
	if p.ID() != "vercel" || upstreamModel != "openai/gpt-4o" {
		t.Fatalf("ResolveManaged picked (%q, %q), want (vercel, openai/gpt-4o) because vercel priority=1 < openrouter priority=2",
			p.ID(), upstreamModel)
	}

	// Explicit positive priority beats unset (0) priority even when the unset
	// provider sorts alphabetically earlier ("openrouter" < "vercel").
	cfgUnset := config.DefaultConfig()
	cfgUnset.Providers["openrouter"] = config.ProviderConfig{
		Type:         "openrouter",
		BaseURL:      "https://openrouter.example.invalid/api",
		APIFormat:    "openai",
		APIKey:       "synthetic-or-key",
		Managed:      true,
		AutoDiscover: &off,
	}
	cfgUnset.Providers["vercel"] = config.ProviderConfig{
		Type:         "vercel",
		BaseURL:      "https://vercel.example.invalid",
		APIFormat:    "openai",
		APIKey:       "synthetic-vc-key",
		Managed:      true,
		Priority:     1,
		AutoDiscover: &off,
	}
	regUnset, err := NewRegistry(cfgUnset)
	if err != nil {
		t.Fatalf("NewRegistry(unset): %v", err)
	}
	p2, _, ok := regUnset.ResolveManaged("openai/gpt-4o", inBoth)
	if !ok || p2.ID() != "vercel" {
		t.Fatalf("explicit priority=1 did not beat unset priority=0: got (%v, %v)", p2, ok)
	}

	// Equal priorities tie-break deterministically by sorted provider ID.
	cfgTie := config.DefaultConfig()
	cfgTie.Providers["openrouter"] = config.ProviderConfig{
		Type:         "openrouter",
		BaseURL:      "https://openrouter.example.invalid/api",
		APIFormat:    "openai",
		APIKey:       "synthetic-or-key",
		Managed:      true,
		Priority:     1,
		AutoDiscover: &off,
	}
	cfgTie.Providers["vercel"] = config.ProviderConfig{
		Type:         "vercel",
		BaseURL:      "https://vercel.example.invalid",
		APIFormat:    "openai",
		APIKey:       "synthetic-vc-key",
		Managed:      true,
		Priority:     1,
		AutoDiscover: &off,
	}
	regTie, err := NewRegistry(cfgTie)
	if err != nil {
		t.Fatalf("NewRegistry(tie): %v", err)
	}
	p3, _, ok := regTie.ResolveManaged("openai/gpt-4o", inBoth)
	if !ok || p3.ID() != "openrouter" {
		t.Fatalf("equal priorities did not tie-break by ID: got (%v, %v), want openrouter", p3, ok)
	}
}
