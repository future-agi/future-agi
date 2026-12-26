package mcpsec

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Arguments without a name cannot be told from those of a blocked tool.
func TestMCPSecGuardrail_ResponseCallWithoutAName(t *testing.T) {
	for _, tc := range []struct {
		blocked, arguments string
		pass               bool
	}{{"delete_all", "{}", false}, {"", "{}", true}, {"delete_all", "", true}} {
		answer := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{ToolCalls: []models.ToolCall{{Function: models.FunctionCall{Arguments: tc.arguments}}}}}}}
		g := New("mcp", map[string]interface{}{"blocked_tools": tc.blocked})
		if got := g.Check(context.Background(), &guardrails.CheckInput{Response: answer}); got.Pass != tc.pass {
			t.Errorf("%+v: pass %t: %s", tc, got.Pass, got.Message)
		}
	}
}
