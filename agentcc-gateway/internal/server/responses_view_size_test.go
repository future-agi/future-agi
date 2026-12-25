package server

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The view of a Responses input gets the size of the input at once. An input
// without any text has no list at all.
func TestResponsesViewHasTheSizeOfItsInput(t *testing.T) {
	const n = 1000
	view := selectedResponsesGuardrailRequest(&models.ResponsesRequest{Input: json.RawMessage(`[` + strings.Repeat(`{},`, n-1) + `{}]`)})
	if len(view.Messages) != n || cap(view.Messages) != n {
		t.Errorf("%d messages, room for %d; want %d", len(view.Messages), cap(view.Messages), n)
	}
	view = selectedResponsesGuardrailRequest(&models.ResponsesRequest{Input: json.RawMessage(`[{"type":"reasoning"},{"type":"reasoning"}]`)})
	if view.Messages != nil {
		t.Errorf("a list of %d messages for an input without text", len(view.Messages))
	}
}
