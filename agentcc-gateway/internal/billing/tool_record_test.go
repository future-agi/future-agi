package billing

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func toolRecord() Settlement {
	return Settlement{Kind: KindSpend, RequestID: "req-1.1", GenerationID: "req-1", OrgID: "org-1", APIKeyID: "key-1",
		BilledMicros: 20000, UpstreamMicros: 20000, HoldMicros: 40000, Provider: "exa", Model: "search.neural", CostSource: "price_card",
		Product: "tool", Dimension: "search", Quantity: "2.000000", Unit: "result", ChargeState: "priced", PlatformLossMicros: 0,
		IdempotencyKey: "tool:req-1.1", CatalogSnapshotID: "card:search/exa", PolicyVersion: "terms:2026-10-16", TsMs: 1792056612419,
		Dimensional: &DimensionalReceipt{Contract: "tool-v1", Model: "search.neural", Endpoint: "capability:search:exa", Snapshot: "card:search/exa", State: "measured", Lines: []DimensionalLine{}}}
}

// A tool record is the existing spend kind plus product, dimension, quantity,
// unit, charge_state and platform_loss_micros; model records gain nothing.
func TestToolRecordCarriesAdditiveToolFields(t *testing.T) {
	got := toolRecord().FieldMap()
	want := map[string]string{"v": "2", "kind": "spend", "product": "tool", "dimension": "search", "provider": "exa", "model": "search.neural",
		"quantity": "2.000000", "unit": "result", "charge_state": "priced", "platform_loss_micros": "0", "idempotency_key": "tool:req-1.1"}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
	for _, k := range []string{"product", "dimension", "quantity", "unit", "charge_state", "platform_loss_micros"} {
		if _, ok := (Settlement{RequestID: "r", OrgID: "o"}).FieldMap()[k]; ok {
			t.Errorf("a model record carries %s", k)
		}
	}
	if v := (Settlement{RequestID: "r", OrgID: "o"}).FieldMap()["v"]; v != "1" {
		t.Errorf("a model record is v%s", v)
	}
}

// The tool fields are properties of the v2 schema and of its tool example,
// and a tool record emits nothing the schema does not name.
func TestToolRecordFieldsAreInTheV2Schema(t *testing.T) {
	dir := filepath.Join("..", "..", "..", "api_contracts", "gateway", "examples")
	var schema struct {
		Properties map[string]json.RawMessage `json:"properties"`
		Examples   []map[string]string        `json:"examples"`
	}
	raw, err := os.ReadFile(filepath.Join(dir, "managed-settlement-v2.schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &schema); err != nil {
		t.Fatal(err)
	}
	for k := range toolRecord().FieldMap() {
		if _, ok := schema.Properties[k]; !ok {
			t.Errorf("a tool record emits %q, which the v2 schema does not declare", k)
		}
	}
	// The contract goldens directory pairs every example file with a schema, so the tool example is
	// the schema's own "examples" entry.
	if len(schema.Examples) != 1 {
		t.Fatalf("the v2 schema carries %d examples, want the one tool example", len(schema.Examples))
	}
	example := schema.Examples[0]
	for k := range example {
		if _, ok := schema.Properties[k]; !ok {
			t.Errorf("the example has %q, which the schema does not declare", k)
		}
	}
	want := toolRecord().FieldMap()
	for k := range want {
		if _, ok := example[k]; !ok {
			t.Errorf("the example lacks %q", k)
		}
	}
	if example["product"] != "tool" || example["kind"] != "spend" {
		t.Errorf("the example is not a tool spend: %v", example)
	}
}
