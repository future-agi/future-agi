package logging

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRequestLogOriginIsGatewayOwnedAndOptional(t *testing.T) {
	for _, service := range []bool{false, true} {
		for _, mode := range []models.ContentMode{models.ContentModeFull, models.ContentModeMetadata, models.ContentModeNone} {
			rc := models.AcquireRequestContext()
			rc.Metadata["request_origin"] = "forged-metadata"
			rc.Metadata["auth_type"] = "internal_service"
			if service {
				rc.InternalService = &models.InternalServiceIdentity{OrgID: "org-one", WorkspaceID: "workspace-one"}
			}
			rec := buildRecord(rc, config.RequestLoggingConfig{})
			v2 := rc.SnapshotV2()
			rc.Release()
			entry := buildLogEntry(rec, &v2, nil, LogEntryOptions{ContentMode: mode})
			data, err := json.Marshal(entry)
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]any
			if err := json.Unmarshal(data, &wire); err != nil {
				t.Fatal(err)
			}
			origin, present := wire["request_origin"]
			if present != service || (service && origin != "fa_internal_service") {
				t.Fatalf("origin=%v present=%v service=%v", origin, present, service)
			}
		}
	}
}

func TestRequestLogSchemaAllowsOnlyServiceOrigin(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "api_contracts", "gateway", "examples", "log-entry-v2.schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	var schema struct {
		Properties map[string]struct {
			Const string `json:"const"`
		} `json:"properties"`
		Required []string `json:"required"`
	}
	if err := json.Unmarshal(data, &schema); err != nil {
		t.Fatal(err)
	}
	if schema.Properties["request_origin"].Const != "fa_internal_service" {
		t.Fatal("request_origin must have the fixed service value")
	}
	for _, name := range schema.Required {
		if name == "request_origin" {
			t.Fatal("ordinary request logs must omit request_origin")
		}
	}
}
