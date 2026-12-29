package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Per-org semantic caching defaults OFF when cache.semantic is omitted or
// disabled, and only activates when an org explicitly sets
// cache.semantic.enabled=true, whatever threshold it stored.
func TestApplyOrgCacheOverridesSemanticDefaultOffAndOptIn(t *testing.T) {
	h := &Handlers{}
	for _, tc := range []struct {
		name        string
		semantic    *tenant.SemanticCacheConfig
		wantEnabled string
	}{
		{"no semantic block defaults off", nil, "false"},
		{"explicit off", &tenant.SemanticCacheConfig{Enabled: false, Threshold: 0.92}, "false"},
		{"explicit on", &tenant.SemanticCacheConfig{Enabled: true}, "true"},
		{"explicit on with a threshold", &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.50}, "true"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{Metadata: map[string]string{}}
			h.applyOrgCacheOverrides(&tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true, Semantic: tc.semantic}}, rc)
			got, ok := rc.Metadata["org_cache_semantic_enabled"]
			if !ok || got != tc.wantEnabled {
				t.Fatalf("org_cache_semantic_enabled = %q (set %v), want %q (set true)", got, ok, tc.wantEnabled)
			}
		})
	}
}
