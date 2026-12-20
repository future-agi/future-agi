package billing

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestSettlementIdempotencyOptionalWireAndDurableJSON(t *testing.T) {
	for _, key := range []string{"", "dsx:one"} {
		for _, kind := range []string{KindSpend, KindVoid} {
			for _, dimensional := range []bool{false, true} {
				rec := Settlement{Kind: kind, RequestID: "req-idem", OrgID: "org-one", IdempotencyKey: key}
				if kind == KindVoid {
					rec = rec.asVoid()
				}
				if dimensional {
					rec.Dimensional = &DimensionalReceipt{}
				}
				value, exists := rec.FieldMap()["idempotency_key"]
				if value != key || exists != (key != "") {
					t.Fatal("wire idempotency_key is not optional")
				}
				data, err := json.Marshal(rec)
				if err != nil {
					t.Fatal(err)
				}
				var wire map[string]json.RawMessage
				if err := json.Unmarshal(data, &wire); err != nil {
					t.Fatal(err)
				}
				if _, exists := wire["idempotency_key"]; exists != (key != "") {
					t.Fatal("durable idempotency_key is not optional")
				}
				var restored Settlement
				if err := json.Unmarshal(data, &restored); err != nil || restored.IdempotencyKey != key {
					t.Fatal("durable round trip lost idempotency_key")
				}
			}
		}
	}
}

func TestSettlementSchemasAllowOptionalIdempotency(t *testing.T) {
	for _, version := range []string{"v1", "v2"} {
		base := filepath.Join("..", "..", "..", "api_contracts", "gateway", "examples", "managed-settlement-"+version)
		data, err := os.ReadFile(base + ".schema.json")
		if err != nil {
			t.Fatal(err)
		}
		var schema struct {
			Required   []string `json:"required"`
			Properties map[string]struct {
				Type      string `json:"type"`
				MinLength int    `json:"minLength"`
				MaxLength int    `json:"maxLength"`
				Pattern   string `json:"pattern"`
			} `json:"properties"`
		}
		if err := json.Unmarshal(data, &schema); err != nil {
			t.Fatal(err)
		}
		p := schema.Properties["idempotency_key"]
		if p.Type != "string" || p.MinLength != 1 || p.MaxLength != 128 || p.Pattern != "^[A-Za-z0-9:_.-]+$" {
			t.Fatal("schema does not constrain the service idempotency key")
		}
		for _, field := range schema.Required {
			if field == "idempotency_key" {
				t.Fatal("ordinary settlements must not require idempotency_key")
			}
		}
		data, err = os.ReadFile(base + ".json")
		if err != nil {
			t.Fatal(err)
		}
		var fixture map[string]string
		if err := json.Unmarshal(data, &fixture); err != nil || fixture["idempotency_key"] == "" || fixture["api_key_id"] != "internal-service" {
			t.Fatal("fixture must illustrate the service-only idempotency_key")
		}
	}
}
