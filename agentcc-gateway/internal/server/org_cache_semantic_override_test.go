package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An org cache override with no semantic block keeps the gateway's semantic
// setting; only an explicit block turns the semantic tier on or off.
func TestApplyOrgCacheOverridesSemanticBlock(t *testing.T) {
	h := &Handlers{}
	for _, tc := range []struct {
		name          string
		semantic      *tenant.SemanticCacheConfig
		wantEnabled   string
		wantSet       bool
		wantThreshold string
	}{
		{name: "no semantic block inherits", semantic: nil, wantSet: false},
		{name: "explicit off", semantic: &tenant.SemanticCacheConfig{Enabled: false}, wantEnabled: "false", wantSet: true},
		{name: "explicit on with threshold", semantic: &tenant.SemanticCacheConfig{Enabled: true, Threshold: 0.93}, wantEnabled: "true", wantSet: true, wantThreshold: "0.9300"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{Metadata: map[string]string{}}
			h.applyOrgCacheOverrides(&tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true, Semantic: tc.semantic}}, rc)
			got, ok := rc.Metadata["org_cache_semantic_enabled"]
			if ok != tc.wantSet || got != tc.wantEnabled {
				t.Fatalf("org_cache_semantic_enabled = %q (set %v), want %q (set %v)", got, ok, tc.wantEnabled, tc.wantSet)
			}
			if th := rc.Metadata["org_cache_semantic_threshold"]; th != tc.wantThreshold {
				t.Fatalf("org_cache_semantic_threshold = %q, want %q", th, tc.wantThreshold)
			}
		})
	}
}
