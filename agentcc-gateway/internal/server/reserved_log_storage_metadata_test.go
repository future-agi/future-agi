package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// OME-1480: Callers must never be able to spoof ZDR / log-storage control flags
// through either the x-agentcc-metadata header or the request body metadata
// object. Reserved keys are dropped before reaching rc.Metadata or
// rc.CustomMetadataKeys, while ordinary caller dimensions remain untouched.
func TestCallerCannotInjectLogStorageControlMetadata(t *testing.T) {
	blockedKeys := []string{
		"gateway_log_storage_mode",
		"GATEWAY_LOG_STORAGE_MODE",
		"gateway_logs_storage_mode",
		"gateway_log_storage_enabled",
	}

	for _, source := range []string{"header", "body"} {
		for _, blockedKey := range blockedKeys {
			t.Run(source+"/"+blockedKey, func(t *testing.T) {
				payload := map[string]string{
					blockedKey:       "off",
					"team":           "platform",
					"gateway_region": "us-central1",
				}
				raw, err := json.Marshal(payload)
				if err != nil {
					t.Fatalf("marshal payload: %v", err)
				}

				rc := &models.RequestContext{Metadata: map[string]string{}}

				r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
				var body json.RawMessage
				if source == "header" {
					r.Header.Set("x-agentcc-metadata", string(raw))
				} else {
					body = raw
				}

				applyCallerMetadata(rc, r, body)

				if got, exists := rc.Metadata[blockedKey]; exists {
					t.Errorf("rc.Metadata[%q] = %q, want key stripped", blockedKey, got)
				}
				lowerKey := strings.ToLower(blockedKey)
				if got, exists := rc.Metadata[lowerKey]; exists {
					t.Errorf("rc.Metadata[%q] = %q, want key stripped", lowerKey, got)
				}
				if slices.Contains(rc.CustomMetadataKeys, blockedKey) || slices.Contains(rc.CustomMetadataKeys, lowerKey) {
					t.Errorf("CustomMetadataKeys = %v, must not contain %q", rc.CustomMetadataKeys, blockedKey)
				}
				if rc.Metadata["team"] != "platform" {
					t.Errorf("rc.Metadata[team] = %q, want %q", rc.Metadata["team"], "platform")
				}
				if rc.Metadata["gateway_region"] != "us-central1" {
					t.Errorf("rc.Metadata[gateway_region] = %q, want %q", rc.Metadata["gateway_region"], "us-central1")
				}
				if !slices.Contains(rc.CustomMetadataKeys, "team") || !slices.Contains(rc.CustomMetadataKeys, "gateway_region") {
					t.Errorf("CustomMetadataKeys = %v, want ordinary dimensions preserved", rc.CustomMetadataKeys)
				}
			})
		}
	}
}
