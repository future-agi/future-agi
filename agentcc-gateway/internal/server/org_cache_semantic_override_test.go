package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Per-org semantic caching defaults OFF when cache.semantic is omitted or
// disabled, and only activates (with an optional valid threshold in (0, 1])
// when an org explicitly sets cache.semantic.enabled=true.
func TestApplyOrgCacheOverridesSemanticDefaultOffAndOptIn(t *testing.T) {
	h := &Handlers{}
	for _, tc := range []struct {
		name          string
		semantic      *tenant.SemanticCacheConfig
		wantEnabled   string
		wantThreshold string
	}{
		{
			name:        "no semantic block defaults off",
			semantic:    nil,
			wantEnabled: "false",
		},
		{
			name:        "explicit off",
			semantic:    &tenant.SemanticCacheConfig{Enabled: false, Threshold: 0.92},
			wantEnabled: "false",
		},
		{
			name:          "explicit on with valid threshold",
			semantic:      &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.93},
			wantEnabled:   "true",
			wantThreshold: "0.9300",
		},
		{
			name:        "explicit on without threshold",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true},
			wantEnabled: "true",
		},
		{
			name:        "explicit on ignores out-of-range threshold",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true, Threshold: 1.5},
			wantEnabled: "true",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{Metadata: map[string]string{}}
			h.applyOrgCacheOverrides(&tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true, Semantic: tc.semantic}}, rc)
			got, ok := rc.Metadata["org_cache_semantic_enabled"]
			if !ok || got != tc.wantEnabled {
				t.Fatalf("org_cache_semantic_enabled = %q (set %v), want %q (set true)", got, ok, tc.wantEnabled)
			}
			if th := rc.Metadata["org_cache_semantic_threshold"]; th != tc.wantThreshold {
				t.Fatalf("org_cache_semantic_threshold = %q, want %q", th, tc.wantThreshold)
			}
		})
	}
}
