package modeldb

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// What MiniMax's rows do not know is not stated, so the request goes on, and a
// row of the price list is not replaced.
func TestMiniMaxRowsRefuseNothingUnknown(t *testing.T) {
	db := New(BundledModels, nil)
	tool := []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}
	schema := &models.ResponseFormat{Type: "json_schema"}
	for _, id := range []string{"minimax/MiniMax-M2.7", "minimax/MiniMax-M3.1-Flash", "minimax/MiniMax-M3"} {
		caps, ok := db.GetCapabilities(id)
		if !ok {
			t.Fatalf("no %s", id)
		}
		for what, req := range map[string]*models.ChatCompletionRequest{"tools": {Tools: tool}, "a JSON schema": {ResponseFormat: schema}} {
			if reason, ok := caps.ValidateRequest(req); !ok {
				t.Errorf("%s with %s is refused: %s", id, what, reason)
			}
		}
	}
	for _, id := range []string{"minimax/MiniMax-M2.7", "minimax/MiniMax-M3.1-Flash"} {
		if caps, _ := db.GetCapabilities(id); !caps.FunctionCalling {
			t.Errorf("%s does not state tools", id)
		}
	}
	listed := map[string]*ModelInfo{"minimax/MiniMax-M3.1-Flash": {ID: "minimax/MiniMax-M3.1-Flash", MaxInputTokens: 7,
		Pricing: PricingInfo{InputPerToken: 3}, Capabilities: CapabilityFlags{ResponseSchema: true}}}
	addMiniMaxModels(listed)
	if m := listed["minimax/MiniMax-M3.1-Flash"]; m.Pricing.InputPerToken != 3 || m.MaxInputTokens != 7 || !m.Capabilities.ResponseSchema || m.MaxOutputTokens != 524_288 {
		t.Errorf("the list's row was changed: %+v", m)
	}
}
