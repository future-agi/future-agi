package providers

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgProviderCache_KeyRotationEvictsCachedProvider(t *testing.T) {
	cache := NewOrgProviderCache(map[string]config.ProviderConfig{
		"openai": {
			BaseURL:   "https://api.openai.com/v1",
			APIFormat: "openai",
		},
	}, false)
	defer cache.EvictAll()

	p1, err := cache.GetOrCreate("org-rot", "openai", "org-key-initial-1111")
	if err != nil {
		t.Fatalf("first GetOrCreate: %v", err)
	}

	// Same key hits the cache and returns the same instance.
	p1Again, err := cache.GetOrCreate("org-rot", "openai", "org-key-initial-1111")
	if err != nil {
		t.Fatalf("repeat GetOrCreate: %v", err)
	}
	if p1Again != p1 {
		t.Fatalf("expected same cached provider instance for unchanged key")
	}

	// Rotating the API key without calling Evict must replace the cached instance.
	p2, err := cache.GetOrCreate("org-rot", "openai", "org-key-rotated-2222")
	if err != nil {
		t.Fatalf("rotated GetOrCreate: %v", err)
	}
	if p2 == p1 {
		t.Fatalf("expected key rotation to evict and rebuild cached provider instance")
	}

	// Rotating tenant-config credentials (e.g. AWS secret) also evicts.
	tc1 := &tenant.ProviderConfig{APIKey: "org-key-rotated-2222", AWSSecretAccessKey: "aws-secret-1"}
	tc2 := &tenant.ProviderConfig{APIKey: "org-key-rotated-2222", AWSSecretAccessKey: "aws-secret-2"}
	p3, err := cache.GetOrCreateWithTenantConfig("org-rot", "openai", tc1.APIKey, tc1)
	if err != nil {
		t.Fatalf("tenant cfg 1: %v", err)
	}
	p4, err := cache.GetOrCreateWithTenantConfig("org-rot", "openai", tc2.APIKey, tc2)
	if err != nil {
		t.Fatalf("tenant cfg 2: %v", err)
	}
	if p4 == p3 {
		t.Fatalf("expected tenant credential rotation to evict cached provider instance")
	}
}
