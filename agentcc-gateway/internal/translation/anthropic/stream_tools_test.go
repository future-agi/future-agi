package anthropic

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestStreamToolStateBounds(t *testing.T) {
	ctx := context.Background()
	events := make(chan []byte, 16)
	state := &streamState{currentBlockIdx: -1}
	if err := toolDelta(ctx, state, models.ToolCallDelta{Index: 0, ID: strings.Repeat("x", maxPendingToolBytes)}, events); err != nil {
		t.Fatal(err)
	}
	if err := toolDelta(ctx, state, models.ToolCallDelta{Index: 0, Function: &models.FunctionCallDelta{Name: "a"}}, events); err == nil {
		t.Fatal("unbounded incomplete metadata")
	}
	state = &streamState{currentBlockIdx: -1}
	for i := 0; i < maxStreamTools; i++ {
		if err := toolDelta(ctx, state, models.ToolCallDelta{Index: i}, events); err != nil {
			t.Fatal(err)
		}
	}
	if err := toolDelta(ctx, state, models.ToolCallDelta{Index: maxStreamTools}, events); err == nil {
		t.Fatal("unbounded tool indices")
	}
	if err := finishTools(ctx, state, events); err == nil {
		t.Fatal("incomplete identity silently emitted")
	}
}

// Only what waits counts: a call that can begin goes out at once, however long it is, also
// when its id and its name came before. One without a name, or an id, waits with its limit.
func TestALongCallThatCanBeginDoesNotCountAsWaiting(t *testing.T) {
	long, small := strings.Repeat("Z", 3*maxPendingToolBytes), `{"a`
	call := func(id, name, args string) models.ToolCallDelta {
		return models.ToolCallDelta{ID: id, Function: &models.FunctionCallDelta{Name: name, Arguments: args}}
	}
	for _, tc := range []struct {
		name   string
		deltas []models.ToolCallDelta
		sent   string // the arguments that went out
		fails  bool
	}{
		{"in one piece", []models.ToolCallDelta{call("c", "run", long)}, long, false},
		{"after its id and name", []models.ToolCallDelta{call("c", "run", ""), call("", "", long)}, long, false},
		{"after a small piece", []models.ToolCallDelta{call("c", "run", small), call("", "", long)}, small + long, false},
		{"its name comes after a small piece", []models.ToolCallDelta{call("c", "", small), call("", "run", long)}, small + long, false},
		{"without a name", []models.ToolCallDelta{call("c", "", long)}, "", true},
		{"without an id", []models.ToolCallDelta{call("", "run", long)}, "", true},
		{"a long name", []models.ToolCallDelta{call("c", long, small)}, "", true},
	} {
		events, state := make(chan []byte, 16), &streamState{currentBlockIdx: -1}
		var err error
		for _, delta := range tc.deltas {
			if err == nil {
				err = toolDelta(context.Background(), state, delta, events)
			}
		}
		close(events)
		sent := 0
		for ev := range events {
			if strings.Contains(string(ev), "input_json_delta") {
				sent += strings.Count(string(ev), "Z")
			}
		}
		if (err != nil) != tc.fails || sent != strings.Count(tc.sent, "Z") {
			t.Errorf("%s: %d bytes went out, error %v; want %d, an error: %t", tc.name, sent, err, strings.Count(tc.sent, "Z"), tc.fails)
		}
		if !tc.fails && state.toolBytes != len("c")+len("run") {
			t.Errorf("%s: %d bytes still count as waiting", tc.name, state.toolBytes)
		}
	}
}
