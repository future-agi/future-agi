package providers

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestCredentialDigestAndResolveOrgConfig_OAuthBearer(t *testing.T) {
	keyCfg := &tenant.ProviderConfig{Enabled: true, APIKey: "tok-same", OAuthBearer: false}
	oauthCfg := &tenant.ProviderConfig{Enabled: true, APIKey: "tok-same", OAuthBearer: true}

	if credentialDigest("tok-same", keyCfg) == credentialDigest("tok-same", oauthCfg) {
		t.Fatal("credentialDigest must distinguish OAuthBearer=false from OAuthBearer=true")
	}

	baseCfg := config.ProviderConfig{
		BaseURL:     "https://api.anthropic.com",
		APIFormat:   "anthropic",
		OAuthBearer: true,
	}
	if got := resolveOrgConfig(baseCfg, "tok", nil); got.OAuthBearer {
		t.Fatal("resolveOrgConfig must clear base OAuthBearer when tenantCfg is nil")
	}
	if got := resolveOrgConfig(baseCfg, "tok", keyCfg); got.OAuthBearer {
		t.Fatal("resolveOrgConfig must apply tenantCfg.OAuthBearer=false")
	}
	if got := resolveOrgConfig(baseCfg, "tok", oauthCfg); !got.OAuthBearer {
		t.Fatal("resolveOrgConfig must apply tenantCfg.OAuthBearer=true")
	}

	cache := NewOrgProviderCache(map[string]config.ProviderConfig{
		"anthropic": {BaseURL: "https://api.anthropic.com", APIFormat: "anthropic"},
	}, false)
	t.Cleanup(cache.EvictAll)

	p1, err := cache.GetOrCreateWithTenantConfig("org-1", "anthropic", "tok-same", keyCfg)
	if err != nil {
		t.Fatalf("GetOrCreate(key): %v", err)
	}
	p2, err := cache.GetOrCreateWithTenantConfig("org-1", "anthropic", "tok-same", oauthCfg)
	if err != nil {
		t.Fatalf("GetOrCreate(oauth): %v", err)
	}
	if p1 == p2 {
		t.Fatal("expected distinct cached provider instances when OAuthBearer flips")
	}
}

func TestCredentialDigestAndResolveOrgConfig_Headers(t *testing.T) {
	noHeaders := &tenant.ProviderConfig{Enabled: true, APIKey: "tok-same", OAuthBearer: true}
	headersA := &tenant.ProviderConfig{
		Enabled:     true,
		APIKey:      "tok-same",
		OAuthBearer: true,
		Headers:     map[string]string{"User-Agent": "cli-a", "X-Client-Version": "1.0"},
	}
	headersASame := &tenant.ProviderConfig{
		Enabled:     true,
		APIKey:      "tok-same",
		OAuthBearer: true,
		Headers:     map[string]string{"X-Client-Version": "1.0", "User-Agent": "cli-a"},
	}
	headersB := &tenant.ProviderConfig{
		Enabled:     true,
		APIKey:      "tok-same",
		OAuthBearer: true,
		Headers:     map[string]string{"User-Agent": "cli-b", "X-Client-Version": "1.0"},
	}

	if credentialDigest("tok-same", headersA) != credentialDigest("tok-same", headersASame) {
		t.Fatal("credentialDigest must be deterministic across map insertion orders")
	}
	if credentialDigest("tok-same", noHeaders) == credentialDigest("tok-same", headersA) {
		t.Fatal("credentialDigest must distinguish empty headers from populated headers")
	}
	if credentialDigest("tok-same", headersA) == credentialDigest("tok-same", headersB) {
		t.Fatal("credentialDigest must distinguish different header values")
	}

	baseHeaders := map[string]string{
		"X-Base-Only": "keep",
		"user-agent":  "base-agent",
	}
	baseCfg := config.ProviderConfig{
		BaseURL:   "https://api.example.com/v1",
		APIFormat: "openai",
		Headers:   baseHeaders,
	}
	got := resolveOrgConfig(baseCfg, "tok-same", headersA)
	if got.Headers["X-Base-Only"] != "keep" {
		t.Fatalf("expected base header preserved, got %v", got.Headers)
	}
	if got.Headers["User-Agent"] != "cli-a" {
		t.Fatalf("expected tenant header override, got %v", got.Headers)
	}
	if _, dup := got.Headers["user-agent"]; dup {
		t.Fatalf("expected case-insensitive base header replaced, got %v", got.Headers)
	}
	if got.Headers["X-Client-Version"] != "1.0" {
		t.Fatalf("expected tenant-only header added, got %v", got.Headers)
	}
	if baseCfg.Headers["user-agent"] != "base-agent" || len(baseCfg.Headers) != 2 {
		t.Fatalf("resolveOrgConfig mutated baseCfg.Headers: %v", baseCfg.Headers)
	}
	got.Headers["X-Mutate"] = "nope"
	if _, leaked := baseCfg.Headers["X-Mutate"]; leaked {
		t.Fatal("mutating resolved headers leaked into baseCfg.Headers")
	}

	cache := NewOrgProviderCache(map[string]config.ProviderConfig{
		"openai": {BaseURL: "https://api.openai.com/v1", APIFormat: "openai"},
	}, false)
	t.Cleanup(cache.EvictAll)

	p1, err := cache.GetOrCreateWithTenantConfig("org-1", "openai", "tok-same", headersA)
	if err != nil {
		t.Fatalf("GetOrCreate(headersA): %v", err)
	}
	p2, err := cache.GetOrCreateWithTenantConfig("org-1", "openai", "tok-same", headersASame)
	if err != nil {
		t.Fatalf("GetOrCreate(headersASame): %v", err)
	}
	if p1 != p2 {
		t.Fatal("expected cache hit for identical header sets")
	}
	p3, err := cache.GetOrCreateWithTenantConfig("org-1", "openai", "tok-same", headersB)
	if err != nil {
		t.Fatalf("GetOrCreate(headersB): %v", err)
	}
	if p1 == p3 {
		t.Fatal("expected distinct cached provider instances when tenant headers change")
	}
}

func TestGetOrCreateWithTenantConfig_DefaultProviderEndpointFallback(t *testing.T) {
	cases := []struct {
		providerID string
		wantURL    string
		wantFormat string
	}{
		{"github-models", "https://models.inference.ai.azure.com", "openai"},
		{"kimi", "https://api.moonshot.ai/v1", "openai"},
		{"moonshot", "https://api.moonshot.ai/v1", "openai"},
		{"qwen", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "openai"},
		{"dashscope", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "openai"},
		{"meta", "https://api.llama.com/v1", "openai"},
		{"llama", "https://api.llama.com/v1", "openai"},
		{"devin", "https://api.devin.ai/v1", "openai"},
		{"gemini", "https://generativelanguage.googleapis.com", "gemini"},
	}

	if url, format, ok := defaultProviderEndpoint("azure"); ok {
		t.Fatalf("defaultProviderEndpoint(azure) = (%q, %q, true), want false so API-key Azure orgs without base_url fail closed", url, format)
	}

	cache := NewOrgProviderCache(nil, false)
	t.Cleanup(cache.EvictAll)

	for _, tc := range cases {
		t.Run(tc.providerID, func(t *testing.T) {
			url, format, ok := defaultProviderEndpoint(tc.providerID)
			if !ok || url != tc.wantURL || format != tc.wantFormat {
				t.Fatalf("defaultProviderEndpoint(%q) = (%q, %q, %v), want (%q, %q, true)",
					tc.providerID, url, format, ok, tc.wantURL, tc.wantFormat)
			}
			tenantCfg := &tenant.ProviderConfig{Enabled: true, APIKey: "tok-test"}
			base, ok := cache.baseConfig(tc.providerID, tenantCfg)
			if !ok || base.BaseURL != tc.wantURL || base.APIFormat != tc.wantFormat {
				t.Fatalf("baseConfig(%q) = (%+v, %v), want BaseURL=%q APIFormat=%q",
					tc.providerID, base, ok, tc.wantURL, tc.wantFormat)
			}
			if _, err := cache.GetOrCreateWithTenantConfig("org-1", tc.providerID, "tok-test", tenantCfg); err != nil {
				t.Fatalf("GetOrCreateWithTenantConfig(%q) returned unexpected error: %v", tc.providerID, err)
			}
			customFormatCfg := &tenant.ProviderConfig{Enabled: true, APIKey: "tok-test", APIFormat: "anthropic"}
			customBase, ok := cache.baseConfig(tc.providerID, customFormatCfg)
			if !ok || customBase.APIFormat != "anthropic" || customBase.BaseURL != "" {
				t.Fatalf("baseConfig(%q, override format) = (%+v, %v), want APIFormat=anthropic BaseURL=\"\"",
					tc.providerID, customBase, ok)
			}
		})
	}
}

func TestBaseConfig_InheritsOperatorDefaultTimeoutWhenBaseURLSet(t *testing.T) {
	cache := NewOrgProviderCache(map[string]config.ProviderConfig{
		"anthropic": {
			BaseURL:        "https://api.anthropic.com",
			APIFormat:      "anthropic",
			DefaultTimeout: 240 * time.Second,
		},
	}, false)
	t.Cleanup(cache.EvictAll)

	if got := cache.BaseDefaultTimeout("anthropic"); got != 240*time.Second {
		t.Fatalf("BaseDefaultTimeout(anthropic) = %v, want 240s", got)
	}
	if got := cache.BaseDefaultTimeout("missing"); got != 0 {
		t.Fatalf("BaseDefaultTimeout(missing) = %v, want 0", got)
	}
	base, ok := cache.baseConfig("anthropic", &tenant.ProviderConfig{
		Enabled:     true,
		APIKey:      "tok",
		BaseURL:     "https://api.anthropic.com",
		OAuthBearer: true,
	})
	if !ok || base.DefaultTimeout != 240*time.Second {
		t.Fatalf("baseConfig(anthropic with BaseURL) DefaultTimeout = %v, want 240s", base.DefaultTimeout)
	}
}
