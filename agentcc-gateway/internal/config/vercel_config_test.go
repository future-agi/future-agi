package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestVercelPresetFillsBaseURLAndFormat(t *testing.T) {
	t.Setenv("VERCEL_PRESET_TEST_KEY", "synthetic-vercel-credential")
	cfg, err := loadPresetYAML(t, `providers:
  vercel:
    type: vercel
    api_key: ${VERCEL_PRESET_TEST_KEY}
`)
	if err != nil {
		t.Fatalf("Load with vercel preset: %v", err)
	}
	p, ok := cfg.Providers["vercel"]
	if !ok {
		t.Fatal("missing vercel provider after Load")
	}
	if p.BaseURL != "https://ai-gateway.vercel.sh" {
		t.Errorf("BaseURL = %q, want https://ai-gateway.vercel.sh", p.BaseURL)
	}
	if p.APIFormat != "openai" {
		t.Errorf("APIFormat = %q, want openai", p.APIFormat)
	}
	if p.APIPathPrefix == nil || *p.APIPathPrefix != "/v1" {
		t.Errorf("APIPathPrefix = %v, want /v1", p.APIPathPrefix)
	}
	if p.EffectiveUpstreamFeeBps() != 0 {
		t.Errorf("EffectiveUpstreamFeeBps = %d, want 0", p.EffectiveUpstreamFeeBps())
	}

	// Explicit fields still override the preset.
	cfgOverride, err := loadPresetYAML(t, `providers:
  vercel:
    type: vercel
    base_url: https://custom-gateway.invalid
    api_format: openai
    api_path_prefix: /custom
    api_key: ${VERCEL_PRESET_TEST_KEY}
`)
	if err != nil {
		t.Fatalf("Load with explicit override: %v", err)
	}
	po := cfgOverride.Providers["vercel"]
	if po.BaseURL != "https://custom-gateway.invalid" || po.APIPathPrefix == nil || *po.APIPathPrefix != "/custom" {
		t.Errorf("explicit override not preserved: %+v", po)
	}
}

func TestCatalogSourceVercelAccepted(t *testing.T) {
	cfg := DefaultConfig()
	cfg.Providers["vercel"] = ProviderConfig{
		Type:          "vercel",
		Managed:       true,
		CatalogSource: "vercel",
		APIKey:        "synthetic-vercel-credential",
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("Validate refused catalog_source=vercel: %v", err)
	}
	p := cfg.Providers["vercel"]
	if p.CatalogSource != "vercel" {
		t.Errorf("CatalogSource = %q, want vercel", p.CatalogSource)
	}
	if p.EffectiveUpstreamFeeBps() != 0 {
		t.Errorf("EffectiveUpstreamFeeBps = %d, want 0", p.EffectiveUpstreamFeeBps())
	}
}

func TestHostedOneKeyAllowsVercelKind(t *testing.T) {
	t.Setenv("VERCEL_HOSTED_TEST_KEY", "synthetic-vercel-hosted-key")
	providerYAML := `providers:
  vercel:
    type: vercel
    managed: true
    catalog_source: vercel
    api_key: ${VERCEL_HOSTED_TEST_KEY}
`
	// With one-key activation enabled, type: vercel is allowed and preset fills URL/format.
	text := hostedFixture(t) + providerYAML
	t.Setenv(hostedActivationEnv, "true")
	assertHostedOneKeyLoad(t, text, "")

	// Without one-key activation, managed: true stays refused in preparation mode.
	textOff := hostedFixture(t) + providerYAML
	t.Setenv(hostedActivationEnv, "false")
	assertHostedOneKeyLoad(t, textOff, "hosted preparation refuses providers.*.managed=true")
}

func TestManagedMarkupDefaultsToZero(t *testing.T) {
	if got := DefaultConfig().Managed.MarkupPercent; got != 0 {
		t.Fatalf("DefaultConfig().Managed.MarkupPercent = %v, want 0", got)
	}
	path := filepath.Join(t.TempDir(), "empty.yaml")
	if err := os.WriteFile(path, []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load empty config: %v", err)
	}
	if got := cfg.Managed.MarkupPercent; got != 0 {
		t.Fatalf("Load({}).Managed.MarkupPercent = %v, want 0", got)
	}
}

func TestHostedRefusesNonZeroManagedMarkup(t *testing.T) {
	for _, flag := range []string{"true", "false"} {
		t.Run("activation="+flag, func(t *testing.T) {
			text := hostedFixture(t) + "managed:\n  markup_percent: 5\n  spend_guard:\n    max_usd_per_minute: 5\n"
			t.Setenv(hostedActivationEnv, flag)
			err := loadHostedFixture(t, text)
			if err == nil {
				t.Fatalf("hosted profile (activation=%s) accepted managed.markup_percent=5", flag)
			}
			if !strings.Contains(err.Error(), "managed.markup_percent") {
				t.Fatalf("error = %q, want mention of managed.markup_percent", err.Error())
			}
		})
	}

	// Zero markup is allowed under hosted one-key activation.
	t.Run("zero_allowed", func(t *testing.T) {
		text := hostedFixture(t) + "managed:\n  markup_percent: 0\n  spend_guard:\n    max_usd_per_minute: 5\n"
		t.Setenv(hostedActivationEnv, "true")
		assertHostedOneKeyLoad(t, text, "")
	})

	// Self-hosted still allows explicit positive markup_percent.
	t.Run("self_hosted_allows_positive", func(t *testing.T) {
		t.Setenv(EnvDeploymentProfile, "self-hosted")
		path := filepath.Join(t.TempDir(), "self-hosted.yaml")
		if err := os.WriteFile(path, []byte("managed:\n  markup_percent: 5\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		cfg, err := Load(path)
		if err != nil {
			t.Fatalf("self-hosted refused explicit markup_percent=5: %v", err)
		}
		if cfg.Managed.MarkupPercent != 5 {
			t.Fatalf("self-hosted MarkupPercent = %v, want 5", cfg.Managed.MarkupPercent)
		}
	})
}

func TestToolMarkupDefaultStaysZero(t *testing.T) {
	def := DefaultConfig().Managed
	if def.ToolMarkupPercent != 0 || def.ToolMarkupBps() != 0 {
		t.Fatalf("DefaultConfig().Managed tool markup = %v (%d bps), want 0", def.ToolMarkupPercent, def.ToolMarkupBps())
	}

	// Empty YAML keeps managed.tool_markup_percent at 0.
	emptyPath := filepath.Join(t.TempDir(), "empty.yaml")
	if err := os.WriteFile(emptyPath, []byte("{}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	emptyCfg, err := Load(emptyPath)
	if err != nil {
		t.Fatalf("Load empty config: %v", err)
	}
	if emptyCfg.Managed.ToolMarkupPercent != 0 || emptyCfg.Managed.ToolMarkupBps() != 0 {
		t.Fatalf("Load({}).Managed tool markup = %v (%d bps), want 0", emptyCfg.Managed.ToolMarkupPercent, emptyCfg.Managed.ToolMarkupBps())
	}

	// Setting managed.markup_percent on self-hosted does not raise tool_markup_percent above 0 unless -1 is explicit.
	t.Setenv(EnvDeploymentProfile, "self-hosted")
	selfPath := filepath.Join(t.TempDir(), "self.yaml")
	if err := os.WriteFile(selfPath, []byte("managed:\n  markup_percent: 5\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	selfCfg, err := Load(selfPath)
	if err != nil {
		t.Fatalf("Load self-hosted config: %v", err)
	}
	if selfCfg.Managed.ToolMarkupPercent != 0 || selfCfg.Managed.ToolMarkupBps() != 0 {
		t.Fatalf("omitted tool_markup_percent drifted to %v (%d bps), want 0", selfCfg.Managed.ToolMarkupPercent, selfCfg.Managed.ToolMarkupBps())
	}
}

func TestIsVercel(t *testing.T) {
	for name, want := range map[string]bool{
		"vercel": true, "Vercel": true, "vercel-ai-gateway": true, "": false, "openrouter": false, "my-vercel": false,
	} {
		if got := IsVercel(name); got != want {
			t.Errorf("IsVercel(%q) = %v, want %v", name, got, want)
		}
	}
}
