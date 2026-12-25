package server

import (
	"encoding/json"
	"runtime"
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

// An item that gives no message gets no room for one.
func TestResponsesViewHasNoRoomForItemsWithoutAMessage(t *testing.T) {
	const n = 20000
	for item, gives := range map[string]bool{
		`{}`: true, `null`: true, `{"role":"user"}`: true, `{"type":null}`: true, `{"type":""}`: true, `{"type":"message","content":[]}`: true,
		`""`: false, `"a"`: false, `1`: false, `true`: false, `[]`: false, `[{}]`: false,
		`{"type":1}`: false, `{"type":"x"}`: false, `{"type":"reasoning","summary":[]}`: false, `{"type":"function_call"}`: false,
	} {
		view := selectedResponsesGuardrailRequest(&models.ResponsesRequest{Input: json.RawMessage(`[` + item + `]`)})
		if got := len(view.Messages) == 1; got != gives || got != alwaysGivesMessage(json.RawMessage(item)) {
			t.Errorf("%s: a message %v, want %v; alwaysGivesMessage %v", item, got, gives, alwaysGivesMessage(json.RawMessage(item)))
		}
		if gives {
			continue
		}
		allocated := func(items int) uint64 {
			req := &models.ResponsesRequest{Input: json.RawMessage(`[` + strings.Repeat(item+",", items-1) + item + `]`)}
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			responsesTextView(req, true)
			runtime.ReadMemStats(&after)
			selected := after.TotalAlloc - before.TotalAlloc
			runtime.ReadMemStats(&before)
			responsesTextView(req, false) // reserves nothing
			runtime.ReadMemStats(&after)
			return selected - min(selected, after.TotalAlloc-before.TotalAlloc)
		}
		if extra := allocated(n); extra > n*8 {
			t.Errorf("%s: %d items reserve %d bytes", item, n, extra)
		}
	}
}
