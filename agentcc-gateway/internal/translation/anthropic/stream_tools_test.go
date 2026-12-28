package anthropic

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestStreamToolStateBounds(t *testing.T) {
	ctx := context.Background()
	events := make(chan []byte, 16)
	state := &streamState{currentBlockIdx: -1}
	// All calls of a stream share the limit for what waits.
	for i, size := range []int{maxPendingToolBytes - 9, 9} {
		if err := toolDelta(ctx, state, models.ToolCallDelta{Index: i, Function: &models.FunctionCallDelta{Arguments: strings.Repeat("x", size)}}, events); err != nil {
			t.Fatal(err)
		}
	}
	if err := toolDelta(ctx, state, models.ToolCallDelta{Index: 2, Function: &models.FunctionCallDelta{Arguments: "x"}}, events); err == nil {
		t.Fatal("unbounded waiting arguments")
	}
	// The first call begins: what it had waiting makes room.
	if err := toolDelta(ctx, state, models.ToolCallDelta{Index: 0, ID: "c", Function: &models.FunctionCallDelta{Name: "run"}}, events); err != nil || state.toolBytes != 9 {
		t.Fatalf("after the first call began %d bytes wait, error %v", state.toolBytes, err)
	}
	for _, delta := range []models.ToolCallDelta{{ID: strings.Repeat("x", maxToolIdentityBytes+1)}, {Function: &models.FunctionCallDelta{Name: strings.Repeat("x", maxToolIdentityBytes+1)}}} {
		if err := toolDelta(ctx, &streamState{currentBlockIdx: -1}, delta, events); err == nil {
			t.Fatal("unbounded identity")
		}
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
// An id or a name that comes again on a later piece is no other one.
func TestALongCallThatCanBeginDoesNotCountAsWaiting(t *testing.T) {
	long, small := strings.Repeat("Z", 3*maxPendingToolBytes), `{"a`
	call := func(id, name, args string) models.ToolCallDelta {
		return models.ToolCallDelta{ID: id, Function: &models.FunctionCallDelta{Name: name, Arguments: args}}
	}
	for _, tc := range []struct {
		name   string
		deltas []models.ToolCallDelta
		sent   string // the arguments that went out
		begins int    // the piece at which the call begins, 0 for none
		fails  bool
	}{
		{"in one piece", []models.ToolCallDelta{call("c", "run", long)}, long, 1, false},
		{"after its id and name", []models.ToolCallDelta{call("c", "run", ""), call("", "", long)}, long, 2, false},
		{"after a small piece", []models.ToolCallDelta{call("c", "run", small), call("", "", long)}, small + long, 1, false},
		{"its name comes after a small piece", []models.ToolCallDelta{call("c", "", small), call("", "run", long)}, small + long, 2, false},
		{"its name comes alone at the end", []models.ToolCallDelta{call("c", "", small), call("", "run", "")}, small, 2, false},
		{"its id and name come alone at the end", []models.ToolCallDelta{call("", "", small), call("c", "", ""), call("", "run", "")}, small, 3, false},
		{"a long id", []models.ToolCallDelta{call(long, "run", small)}, small, 1, false},
		{"a long id before the rest", []models.ToolCallDelta{call(long, "run", ""), call("", "", small)}, small, 2, false},
		{"the name again", []models.ToolCallDelta{call("c", "run", ""), call("", "run", small), call("", "run", long)}, small + long, 2, false},
		{"the id and name again", []models.ToolCallDelta{call("c", "run", ""), call("c", "run", small), call("c", "run", long)}, small + long, 2, false},
		{"the name in two pieces", []models.ToolCallDelta{call("c", "r", ""), call("", "un", small)}, small, 2, false},
		{"another name", []models.ToolCallDelta{call("c", "run", small), call("", "stop", small)}, small, 1, true},
		{"another id", []models.ToolCallDelta{call("c", "run", small), call("d", "", small)}, small, 1, true},
		{"without a name", []models.ToolCallDelta{call("c", "", long)}, "", 0, true},
		{"without an id", []models.ToolCallDelta{call("", "run", long)}, "", 0, true},
	} {
		events, state := make(chan []byte, 16), &streamState{currentBlockIdx: -1}
		var err error
		var sent, started string
		begun := 0
		for i, delta := range tc.deltas {
			if err == nil {
				err = toolDelta(context.Background(), state, delta, events)
			}
			for len(events) > 0 {
				ev := <-events
				var data struct {
					ContentBlock struct{ ID, Name string } `json:"content_block"`
					Delta        struct {
						PartialJSON string `json:"partial_json"`
					}
				}
				_, raw, _ := strings.Cut(string(ev), "data: ")
				if json.Unmarshal([]byte(raw), &data) != nil {
					t.Fatalf("%s: the event %s", tc.name, ev)
				}
				if strings.HasPrefix(string(ev), "event: content_block_start") {
					begun, started = i+1, data.ContentBlock.Name
				}
				sent += data.Delta.PartialJSON
			}
		}
		if (err != nil) != tc.fails || sent != tc.sent || begun != tc.begins || begun > 0 && started != "run" {
			t.Errorf("%s: %q began at piece %d and %d bytes went out, error %v; want piece %d, %d bytes, an error: %t", tc.name, started, begun, len(sent), err, tc.begins, len(tc.sent), tc.fails)
		}
		if !tc.fails && state.toolBytes != 0 {
			t.Errorf("%s: %d bytes still count as waiting", tc.name, state.toolBytes)
		}
	}
}
