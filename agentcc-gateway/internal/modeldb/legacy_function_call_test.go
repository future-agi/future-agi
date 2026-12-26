package modeldb

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestValidateRequestChecksLegacyFunctionsCapability(t *testing.T) {
	caps := &CapabilityFlags{FunctionCalling: false}
	req := &models.ChatCompletionRequest{
		Model: "no-tools-model",
		Extra: map[string]json.RawMessage{
			"functions": json.RawMessage(`[{"name":"get_weather","parameters":{"type":"object"}}]`),
		},
	}
	if _, ok := caps.ValidateRequest(req); ok {
		t.Fatal("ValidateRequest allowed legacy functions on a model without FunctionCalling")
	}
}
