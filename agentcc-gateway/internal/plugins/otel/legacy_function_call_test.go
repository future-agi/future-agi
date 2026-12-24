package otel

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// A span's bodies mask the arguments of the legacy function_call as they mask
// those of tool_calls, also where the value is written with JSON escapes.
func TestSpanMasksTheLegacyFunctionCall(t *testing.T) {
	p, _ := bodyPlugin(t, true)
	t.Cleanup(p.Close)
	rc := newTestRC()
	rc.Privacy.ContentMode = models.ContentModeFull
	sent := `{"value":"` + c26EscapedMarker() + `"}`
	msg := models.Message{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "lookup", Arguments: sent}}
	rc.Request.Messages = []models.Message{msg}
	rc.Response.Choices = []models.Choice{{Message: msg}}
	c26Policy(p, rc, "global", privacy.ModePatterns)
	attrs := c26Export(t, p, rc)
	for _, key := range []string{"input.value", "output.value"} {
		value, _ := attrs[key].(string)
		if !strings.Contains(value, `"function_call"`) {
			t.Fatalf("%s lost the call: %s", key, value)
		}
		c26Masked(t, value)
		if strings.Contains(value, "u0040") {
			t.Errorf("%s keeps the value: %s", key, value)
		}
	}
	if msg.FunctionCall.Arguments != sent {
		t.Errorf("the export changed the live message: %+v", msg.FunctionCall)
	}
}
