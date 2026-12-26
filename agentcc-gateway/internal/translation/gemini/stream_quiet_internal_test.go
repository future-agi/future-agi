package gemini

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that brings only fragments of a long call shows from time to time that it
// lives, with an event that adds nothing to the answer.
func TestALongCallDoesNotLeaveTheStreamQuiet(t *testing.T) {
	a := &streamAccumulator{toolArgs: map[int]*toolCallAccum{}, sentAt: time.Now()}
	fragment := models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{Function: &models.FunctionCallDelta{Name: "write", Arguments: "{"}}}}}}}
	for i, tc := range []struct {
		quiet time.Duration
		want  string
	}{{time.Second, ""}, {longestQuiet, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"\"}]}}]}\n\n"}, {0, ""}} {
		if tc.quiet > 0 {
			a.sentAt = time.Now().Add(-tc.quiet)
		}
		got, err := a.handleChunk(fragment)
		if err != nil || string(got) != tc.want {
			t.Errorf("fragment %d after %s: %q, %v; want %q", i+1, tc.quiet, got, err, tc.want)
		}
	}
}
