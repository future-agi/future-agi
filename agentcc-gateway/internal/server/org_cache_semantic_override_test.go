package server

import (
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Per-org semantic caching defaults OFF when cache.semantic is omitted or
// disabled, and only activates (with an optional valid threshold in [0.50, 1.00])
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
			name:          "explicit on with lower boundary 0.50",
			semantic:      &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.50},
			wantEnabled:   "true",
			wantThreshold: "0.5000",
		},
		{
			name:          "explicit on with mid-range 0.85",
			semantic:      &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.85},
			wantEnabled:   "true",
			wantThreshold: "0.8500",
		},
		{
			name:          "explicit on with valid threshold 0.93",
			semantic:      &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.93},
			wantEnabled:   "true",
			wantThreshold: "0.9300",
		},
		{
			name:          "explicit on with upper boundary 1.00",
			semantic:      &tenant.SemanticCacheConfig{Enabled: true, Threshold: 1.00},
			wantEnabled:   "true",
			wantThreshold: "1.0000",
		},
		{
			name:        "explicit on without threshold",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true},
			wantEnabled: "true",
		},
		{
			name:        "explicit on ignores below-min threshold 0.25",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.25},
			wantEnabled: "true",
		},
		{
			name:        "explicit on ignores below-min threshold 0.4999",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.4999},
			wantEnabled: "true",
		},
		{
			name:        "explicit on ignores above-max threshold 1.01",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true, Threshold: 1.01},
			wantEnabled: "true",
		},
		{
			name:        "explicit on ignores out-of-range threshold 1.5",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true, Threshold: 1.5},
			wantEnabled: "true",
		},
		{
			name:        "explicit on ignores NaN threshold",
			semantic:    &tenant.SemanticCacheConfig{Enabled: true, Threshold: math.NaN()},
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
