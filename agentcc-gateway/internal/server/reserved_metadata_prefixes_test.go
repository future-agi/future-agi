package server

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The release notes (C40) name the dimensions that stay the caller's. A
// caller keeps sending those, so the gateway must not drop any of them.
func TestReleaseNotesCallerMetadataNamesAreNotReserved(t *testing.T) {
	raw, err := os.ReadFile("../../../docs/gateway/release-notes.md")
	if os.IsNotExist(err) {
		t.Skip("the release notes are not in this checkout")
	}
	if err != nil {
		t.Fatal(err)
	}
	const lead = "\n- Still yours, although the gateway uses them too:"
	_, item, found := strings.Cut(string(raw), lead)
	if !found {
		t.Fatalf("the release notes have no item %q", strings.TrimSpace(lead))
	}
	item, _, _ = strings.Cut(item, "\n- ")
	// The names are in backticks, so they are the odd parts.
	for i, name := range strings.Split(item, "`") {
		if i%2 == 1 && isBlockedMetadataKey(name) {
			t.Errorf("the release notes say %q stays the caller's, but the gateway drops it", name)
		}
	}
}

func TestIsBlockedMetadataKeyLicenseInspectionAndEdgeCache(t *testing.T) {
	blocked := []string{
		"license_id", "license_tier", "LICENSE_GRANT", "License_Status",
		"inspection_complete", "inspection_operation", "INSPECTION_COMPLETE",
		"edge_cache", "edge_cache_opt_in", "edge_cache_control",
		"edge_cache_vary", "edge_cache_etag", "EDGE_CACHE_OPT_IN",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but is reserved for the server", k)
		}
	}

	allowed := []string{"license", "inspection", "edge_region", "customer_id"}
	for _, k := range allowed {
		if isBlockedMetadataKey(k) {
			t.Errorf("%q is a caller dimension and must not be reserved", k)
		}
	}
}

func TestParseMetadataHeaderDropsLicenseInspectionAndEdgeCacheKeys(t *testing.T) {
	reserved := []string{
		"license_id",
		"inspection_complete",
		"inspection_operation",
		"edge_cache",
		"edge_cache_opt_in",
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

				if rc.Metadata["license_id"] != "lic-server" {
					t.Errorf("license_id = %q, want lic-server", rc.Metadata["license_id"])
				}
				if rc.Metadata["inspection_operation"] != "server-op" {
					t.Errorf("inspection_operation = %q, want server-op", rc.Metadata["inspection_operation"])
				}
				if _, exists := rc.Metadata["edge_cache_opt_in"]; exists {
					t.Errorf("edge_cache_opt_in should not be set by caller: %v", rc.Metadata)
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
