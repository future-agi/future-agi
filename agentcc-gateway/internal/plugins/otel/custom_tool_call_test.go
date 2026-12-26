package otel

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// A span's bodies mask the free text of a custom tool's call, and an image that a
// tool was given in it, as they do in a function's arguments.
func TestSpanMasksACustomCall(t *testing.T) {
	p, _ := bodyPlugin(t, true)
	t.Cleanup(p.Close)
	rc := newTestRC()
	rc.Privacy.ContentMode = models.ContentModeFull
	sent := "print(\"" + c26QuotedMarker() + "\")"
	msg := models.Message{Role: "assistant", ToolCalls: []models.ToolCall{
		{ID: "c1", Type: "custom", Function: models.FunctionCall{Name: "run_code", Arguments: sent}},
		{ID: "c2", Type: "custom", Function: models.FunctionCall{Name: "show", Arguments: `{"input_audio":{"data":"c2VjcmV0LWF1ZGlv"}}`}},
	}}
	rc.Request.Messages = []models.Message{msg}
	rc.Response.Choices = []models.Choice{{Message: msg}}
	c26Policy(p, rc, "global", privacy.ModePatterns)
	attrs := c26Export(t, p, rc)
	for _, key := range []string{"input.value", "output.value"} {
		value, _ := attrs[key].(string)
		if !strings.Contains(value, `"custom":{"`) || !strings.Contains(value, "print(") {
			t.Fatalf("%s lost the call: %s", key, value)
		}
		c26Masked(t, value)
		if strings.Contains(value, "c2VjcmV0LWF1ZGlv") {
			t.Errorf("%s keeps the audio: %s", key, value)
		}
	}
	if msg.ToolCalls[0].Function.Arguments != sent {
		t.Errorf("the export changed the live message: %+v", msg.ToolCalls)
	}
}
