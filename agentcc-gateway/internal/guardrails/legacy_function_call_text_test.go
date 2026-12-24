package guardrails

import (
	"context"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// What the plugin itself reads of a request's calls, it reads in both forms.
func TestLegacyFunctionCallArgumentsAreRead(t *testing.T) {
	with := func(arguments string) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{Messages: []models.Message{{Role: "assistant",
			FunctionCall: &models.FunctionCall{Name: "f", Arguments: arguments}}}}
	}
	if !makesToolCalls(with(`{"a":"b"}`)) || makesToolCalls(with("")) {
		t.Error("makesToolCalls does not follow the function call's arguments")
	}
	if UnreadableArguments(context.Background(), with(nested(MaxArgumentsDepth+1, "1"))) == "" {
		t.Error("arguments nested deeper than the checks read were called readable")
	}
	if got := messageTexts(with(`{"a":"b"}`).Messages[0]); !reflect.DeepEqual(got, []string{`{"a":"b"}`}) {
		t.Errorf("messageTexts = %q, want the function call's arguments", got)
	}
}
