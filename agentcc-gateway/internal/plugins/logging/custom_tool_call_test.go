package logging

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The log keeps a custom tool's call in its own form and masks its free text.
func TestLogMasksACustomCall(t *testing.T) {
	const sent = "find(\"sample-sensitive\")\n"
	for mode, want := range map[string]string{
		privacy.ModePatterns: "find(\"[REDACTED:sample]\")\n",
		privacy.ModeFull:     "[REDACTED]",
		privacy.ModeNone:     sent,
	} {
		t.Run(mode, func(t *testing.T) {
			rc := newRC()
			rc.Privacy.ContentMode = models.ContentModeFull
			msg := models.Message{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "c1", Type: "custom", Function: models.FunctionCall{Name: "run_code", Arguments: sent}}}}
			rc.Request = &models.ChatCompletionRequest{Model: rc.Model, Messages: []models.Message{msg}}
			rc.Response = &models.ChatCompletionResponse{Model: rc.Model, Choices: []models.Choice{{Message: msg}}}
			_, entry := w2B1Log(t, rc, tenant.NewStore(), privacy.New(mode, []privacy.PatternConfig{{Name: "sample", Pattern: "sample-sensitive"}}))
			logged, _ := json.Marshal(entry)
			input, _ := json.Marshal(want)
			if strings.Count(string(logged), `"input":`+string(input)) != 2 || strings.Contains(string(logged), `"arguments"`) {
				t.Errorf("log entry %s, want the call with the input %s in the request and in the answer", logged, input)
			}
			if msg.ToolCalls[0].Function.Arguments != sent {
				t.Errorf("logging changed the live message: %+v", msg.ToolCalls)
			}
		})
	}
}
