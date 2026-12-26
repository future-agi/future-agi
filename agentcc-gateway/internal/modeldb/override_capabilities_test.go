package modeldb

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestPriceOnlyOverrideLeavesCapabilitiesUnstated(t *testing.T) {
	inPrice := 1e-6
	outPrice := 2e-6
	db := newWithZero(map[string]*ModelInfo{}, map[string]ModelOverride{
		"my-host/mistral-large": {
			Pricing: &PricingOverride{
				InputPerToken:  &inPrice,
				OutputPerToken: &outPrice,
			},
		},
	}, nil)

	m, ok := db.Get("my-host/mistral-large")
	if !ok {
		t.Fatal("override model not found")
	}
	if !m.Capabilities.FunctionCallingUnstated || !m.Capabilities.VisionUnstated || !m.Capabilities.ResponseSchemaUnstated {
		t.Fatalf("expected unstated capability flags on price-only override, got %+v", m.Capabilities)
	}

	req := &models.ChatCompletionRequest{
		Model: "my-host/mistral-large",
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`[{"type":"image_url","image_url":{"url":"https://example.com/a.png"}}]`),
		}},
		Tools:          []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}},
		ResponseFormat: &models.ResponseFormat{Type: "json_schema"},
	}
	if reason, ok := m.Capabilities.ValidateRequest(req); !ok {
		t.Fatalf("price-only override unexpectedly rejected capabilities: %s", reason)
	}

	// An explicit false capability in the override still clears the Unstated
	// flag and enforces rejection.
	falseVal := false
	dbExplicit := newWithZero(map[string]*ModelInfo{}, map[string]ModelOverride{
		"my-host/no-tools": {
			Pricing: &PricingOverride{InputPerToken: &inPrice, OutputPerToken: &outPrice},
			Capabilities: &CapOverride{
				FunctionCalling: &falseVal,
			},
		},
	}, nil)
	m2, ok := dbExplicit.Get("my-host/no-tools")
	if !ok {
		t.Fatal("explicit override model not found")
	}
	if m2.Capabilities.FunctionCallingUnstated {
		t.Fatal("explicit FunctionCalling=false should clear FunctionCallingUnstated")
	}
	if _, ok := m2.Capabilities.ValidateRequest(&models.ChatCompletionRequest{
		Model: "my-host/no-tools",
		Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}},
	}); ok {
		t.Fatal("expected explicit FunctionCalling=false to reject tools")
	}
}
