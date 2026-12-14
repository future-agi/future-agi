package server

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestIsBlockedMetadataKeyLicenseInspectionAndEdgeCache(t *testing.T) {
	blocked := []string{
		"inspection_complete", "inspection_operation", "INSPECTION_COMPLETE",
		"edge_cache", "edge_cache_control", "edge_cache_vary", "edge_cache_etag",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but is reserved for the server", k)
		}
	}

	// license_id is written by the auth plugin after intake and
	// edge_cache_opt_in is the caller's own opt-in (callerSettableMetadataKeys).
	allowed := []string{"license", "inspection", "edge_region", "customer_id", "license_id", "edge_cache_opt_in"}
	for _, k := range allowed {
		if isBlockedMetadataKey(k) {
			t.Errorf("%q is a caller dimension and must not be reserved", k)
		}
	}
}

func TestParseMetadataHeaderDropsLicenseInspectionAndEdgeCacheKeys(t *testing.T) {
	reserved := []string{
		"inspection_complete",
		"inspection_operation",
		"edge_cache",
		"edge_cache_control",
	}
	for _, key := range reserved {
		for _, variant := range []string{key, strings.ToUpper(key), strings.ToUpper(key[:1]) + key[1:]} {
			t.Run(variant, func(t *testing.T) {
				header, err := json.Marshal(map[string]string{
					variant:       "true",
					"customer_id": "cust-42",
				})
				if err != nil {
					t.Fatalf("marshal header: %v", err)
				}
				rc := &models.RequestContext{
					Metadata: map[string]string{
						"license_id":           "lic-server",
						"inspection_operation": "server-op",
					},
				}
				parseMetadataHeader(string(header), rc)

				if rc.Metadata["inspection_operation"] != "server-op" {
					t.Errorf("inspection_operation = %q, want server-op", rc.Metadata["inspection_operation"])
				}
				if _, exists := rc.Metadata["inspection_complete"]; exists {
					t.Errorf("inspection_complete should not be set by caller: %v", rc.Metadata)
				}
				if rc.Metadata["customer_id"] != "cust-42" {
					t.Errorf("customer_id = %q, want cust-42", rc.Metadata["customer_id"])
				}
				if len(rc.CustomMetadataKeys) != 1 || rc.CustomMetadataKeys[0] != "customer_id" {
					t.Errorf("CustomMetadataKeys = %v, want [customer_id]", rc.CustomMetadataKeys)
				}
			})
		}
	}
}
