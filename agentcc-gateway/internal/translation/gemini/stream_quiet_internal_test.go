package gemini

import (
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An answer that comes at once after a long silence is no sign of life: an empty text in
// front of it would cost an older SDK's chat the turn.
func TestALateAnswerHasNoEmptyTextInFrontOfIt(t *testing.T) {
	stop, none, text := "stop", "", "a"
	call := []models.ToolCallDelta{{Function: &models.FunctionCallDelta{Name: "look", Arguments: "{}"}}}
	for name, c := range map[string]models.StreamChoice{
		"a text beside a finish_reason":         {Delta: models.Delta{Content: &text}, FinishReason: &stop},
		"a text beside an empty finish_reason":  {Delta: models.Delta{Content: &text}, FinishReason: &none},
		"a whole call beside the finish_reason": {Delta: models.Delta{ToolCalls: call}, FinishReason: &stop},
	} {
		a := &streamAccumulator{toolArgs: map[int]*toolCallAccum{}, sentAt: time.Now().Add(-longestQuiet)}
		if got, err := a.handleChunk(models.StreamChunk{Choices: []models.StreamChoice{c}}); got != nil || err != nil {
			t.Errorf("%s: %q, %v; want no event yet", name, got, err)
		}
		if got := string(a.end()); strings.Contains(got, `"text":""`) || !strings.Contains(got, `"finishReason":"STOP"`) {
			t.Errorf("%s: the end is %q", name, got)
		}
	}
}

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
