package server

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An org that omits cache.semantic, or its enabled, leaves the choice to the
// gateway's own setting. One that has it gets what it says, whatever threshold
// it stored.
func TestApplyOrgCacheOverridesSemanticChoice(t *testing.T) {
	h := &Handlers{}
	for _, tc := range []struct {
		name, cache string
		wantEnabled string // empty: the gateway's own setting
	}{
		{"no semantic block", `{"enabled":true}`, ""},
		{"empty block", `{"enabled":true,"semantic":{}}`, ""},
		{"only a threshold", `{"enabled":true,"semantic":{"threshold":0.9}}`, ""},
		{"only a backend", `{"enabled":true,"semantic":{"backend":"qdrant"}}`, ""},
		{"enabled is null", `{"enabled":true,"semantic":{"enabled":null}}`, ""},
		{"explicit off", `{"enabled":true,"semantic":{"enabled":false,"threshold":0.92}}`, "false"},
		{"explicit on", `{"enabled":true,"semantic":{"enabled":true}}`, "true"},
		{"explicit on with a threshold", `{"enabled":true,"semantic":{"enabled":true,"threshold":0.5}}`, "true"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var cache tenant.CacheConfig
			if err := json.Unmarshal([]byte(tc.cache), &cache); err != nil {
				t.Fatal(err)
			}
			rc := &models.RequestContext{Metadata: map[string]string{}}
			h.applyOrgCacheOverrides(&tenant.OrgConfig{Cache: &cache}, rc)
			got, ok := rc.Metadata["org_cache_semantic_enabled"]
			if got != tc.wantEnabled || ok != (tc.wantEnabled != "") {
				t.Fatalf("org_cache_semantic_enabled = %q (set %v), want %q", got, ok, tc.wantEnabled)
			}
		})
	}
}
