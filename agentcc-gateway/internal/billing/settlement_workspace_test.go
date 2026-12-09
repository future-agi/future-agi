package billing

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestSettlementWorkspaceOptionalOnWireAndDurableJSON(t *testing.T) {
	for _, workspace := range []string{"", "workspace-one"} {
		for _, kind := range []string{KindSpend, KindVoid} {
			rec := Settlement{Kind: kind, RequestID: "req-workspace", OrgID: "org-one", WorkspaceID: workspace}
			if kind == KindVoid {
				rec = rec.asVoid()
			}
			for _, dimensional := range []bool{false, true} {
				if dimensional {
					rec.Dimensional = &DimensionalReceipt{}
				}
				value, present := rec.FieldMap()["workspace_id"]
				if value != workspace || present != (workspace != "") {
					t.Fatalf("wire workspace=%q present=%v", value, present)
				}
			}
			data, err := json.Marshal(rec)
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]any
			if err := json.Unmarshal(data, &wire); err != nil {
				t.Fatal(err)
			}
			_, present := wire["workspace_id"]
			if present != (workspace != "") {
				t.Fatal("empty durable workspace must be omitted")
			}
			var restored Settlement
			if err := json.Unmarshal(data, &restored); err != nil || restored.WorkspaceID != workspace {
				t.Fatal("workspace lost on durable round trip")
			}
		}
	}
}

func TestSettlementSchemasAllowOptionalWorkspace(t *testing.T) {
	for _, version := range []string{"v1", "v2"} {
		base := filepath.Join("..", "..", "..", "api_contracts", "gateway", "examples", "managed-settlement-"+version)
		data, err := os.ReadFile(base + ".schema.json")
		if err != nil {
			t.Fatal(err)
		}
		var schema struct {
			Properties map[string]struct {
				Type      string `json:"type"`
				MinLength int    `json:"minLength"`
			} `json:"properties"`
			Required []string `json:"required"`
		}
		if err := json.Unmarshal(data, &schema); err != nil {
			t.Fatal(err)
		}
		if p := schema.Properties["workspace_id"]; p.Type != "string" || p.MinLength != 1 {
			t.Fatal("schema does not describe nonempty optional workspace")
		}
		for _, name := range schema.Required {
			if name == "workspace_id" {
				t.Fatal("workspace became required for ordinary settlements")
			}
		}
	}
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "api_contracts", "gateway", "examples", "managed-settlement-v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture map[string]string
	if err := json.Unmarshal(data, &fixture); err != nil || fixture["workspace_id"] == "" || fixture["api_key_id"] != "internal-service" {
		t.Fatal("service settlement fixture must name its validated workspace")
	}
}
