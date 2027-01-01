package logging

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The log masks the arguments of the legacy function_call as it masks those of
// tool_calls, in its own copy.
func TestLogMasksTheLegacyFunctionCall(t *testing.T) {
	for mode, want := range map[string]string{
		privacy.ModePatterns: `{"label":"[REDACTED:sample]"}`,
		privacy.ModeFull:     "[REDACTED]",
		privacy.ModeNone:     `{"label":"sample-sensitive"}`,
	} {
		t.Run(mode, func(t *testing.T) {
			rc := newRC()
			rc.Privacy.ContentMode = models.ContentModeFull
			msg := models.Message{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "lookup", Arguments: `{"label":"sample-sensitive"}`}}
			rc.Request = &models.ChatCompletionRequest{Model: rc.Model, Messages: []models.Message{msg}}
			rc.Response = &models.ChatCompletionResponse{Model: rc.Model, Choices: []models.Choice{{Message: msg}}}
			record, entry := w2B1Log(t, rc, tenant.NewStore(), privacy.New(mode, []privacy.PatternConfig{{Name: "sample", Pattern: "sample-sensitive"}}))
			for place, m := range map[string]models.Message{"request": record.RequestBody.Messages[0], "answer": record.ResponseBody.Choices[0].Message} {
				if m.FunctionCall == nil || m.FunctionCall.Arguments != want {
					t.Errorf("record %s keeps %+v, want arguments %s", place, m.FunctionCall, want)
				}
			}
			sent, _ := json.Marshal(entry)
			if strings.Contains(string(sent), "sample-sensitive") != (mode == privacy.ModeNone) {
				t.Errorf("log entry %s", sent)
			}
			if msg.FunctionCall.Arguments != `{"label":"sample-sensitive"}` {
				t.Errorf("logging changed the live message: %+v", msg.FunctionCall)
			}
		})
	}
}
