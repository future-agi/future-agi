package responses

import (
	"errors"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An output names its call by call_id alone, so each output must have exactly one call
// that waits for it.
func TestCallIDsThatDoNotPairCallsAndOutputsAreRefused(t *testing.T) {
	const (
		search = `{"type":"function_call","call_id":"dup","name":"search","arguments":"{}"}`
		remove = `{"type":"function_call","call_id":"dup","name":"delete","arguments":"{}"}`
		other  = `{"type":"function_call","call_id":"other","name":"lookup","arguments":"{}"}`
		output = `{"type":"function_call_output","call_id":"dup","output":"ok"}`
		answer = `{"type":"message","role":"assistant","content":"One moment."}`
	)
	const repeated, unmatched = "function_call repeats the call_id", "function_call_output must have the call_id"
	for _, tc := range []struct {
		name  string
		items []string
		at    string
		want  string
	}{
		{"one output for two calls", []string{search, remove, output}, "input[1]", repeated},
		{"an output for each of two calls", []string{search, remove, output, output}, "input[1]", repeated},
		{"two calls of one function", []string{search, search, output}, "input[1]", repeated},
		{"two calls and no output", []string{search, remove}, "input[1]", repeated},
		{"another call between the two", []string{search, other, remove, output}, "input[2]", repeated},
		{"a message between the two", []string{search, answer, remove, output}, "input[2]", repeated},
		{"spaces around one of them", []string{search, strings.Replace(remove, `"dup"`, `" dup "`, 1), output}, "input[1]", repeated},
		{"an item id that is the call_id of another call", []string{search, strings.Replace(remove, `"call_id"`, `"id"`, 1), output}, "input[1]", repeated},
		{"a call in a later turn while the first waits", []string{search, `{"role":"user","content":"Go on."}`, remove, output}, "input[2]", repeated},
		{"an output without a call", []string{output}, "input[0]", unmatched},
		{"an output for an unknown call", []string{other, output}, "input[1]", unmatched},
		{"an output ahead of its call", []string{output, search}, "input[0]", unmatched},
		{"a second output for one call", []string{search, output, output}, "input[2]", unmatched},
		{"an output with the item id of a call that has a call_id", []string{`{"type":"function_call","id":"dup","call_id":"c1","name":"search","arguments":"{}"}`, output}, "input[1]", unmatched},
		{"an output for a call without an id", []string{`{"type":"function_call","name":"search","arguments":"{}"}`, output}, "input[1]", unmatched},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req, _, err := New().RequestToCanonical([]byte(`{"model":"m","input":[` + strings.Join(tc.items, ",") + `]}`))
			var refusal *models.APIError
			if !errors.As(err, &refusal) || refusal.Status != http.StatusBadRequest || refusal.Code != "invalid_input" {
				t.Fatalf("request %+v, error %v, want 400 invalid_input", req, err)
			}
			if !strings.HasPrefix(refusal.Message, tc.at+": "+tc.want) {
				t.Errorf("message %q, want %s: %s", refusal.Message, tc.at, tc.want)
			}
		})
	}
}

func TestCallIDsThatPairCallsAndOutputsAreKept(t *testing.T) {
	const (
		callA   = `{"type":"function_call","call_id":"a","name":"search","arguments":"{}"}`
		callB   = `{"type":"function_call","call_id":"b","name":"delete","arguments":"{}"}`
		outputA = `{"type":"function_call_output","call_id":"a","output":"1"}`
		outputB = `{"type":"function_call_output","call_id":"b","output":"2"}`
		again   = `{"type":"function_call","call_id":"a","name":"delete","arguments":"{}"}`
	)
	for _, tc := range []struct {
		name  string
		items []string
		want  []string // "id=function" is a call, "<id" an output
	}{
		{"one call", []string{callA, outputA}, []string{"a=search", "<a"}},
		{"parallel calls", []string{callA, callB, outputA, outputB}, []string{"a=search", "b=delete", "<a", "<b"}},
		{"outputs in another order", []string{callA, callB, outputB, outputA}, []string{"a=search", "b=delete", "<b", "<a"}},
		{"a call that waits for its output", []string{callA}, []string{"a=search"}},
		{"one of two calls waits", []string{callA, callB, outputB}, []string{"a=search", "b=delete", "<b"}},
		{"a message ahead of the output", []string{callA, `{"role":"user","content":"Go on."}`, outputA}, []string{"a=search", "<a"}},
		{"an id again in a later turn", []string{callA, outputA, again, outputA}, []string{"a=search", "<a", "a=delete", "<a"}},
		{"an id again while another call waits", []string{callA, callB, outputA, again, outputB, outputA}, []string{"a=search", "b=delete", "<a", "a=delete", "<b", "<a"}},
		{"spaces around the id", []string{callA, strings.Replace(outputA, `"a"`, `" a "`, 1)}, []string{"a=search", "<a"}},
		{"the item id of a call without a call_id", []string{strings.Replace(callA, `"call_id"`, `"id"`, 1), outputA}, []string{"a=search", "<a"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req, _, err := New().RequestToCanonical([]byte(`{"model":"m","input":[` + strings.Join(tc.items, ",") + `]}`))
			if err != nil {
				t.Fatal(err)
			}
			var got []string
			for _, msg := range req.Messages {
				for _, call := range msg.ToolCalls {
					got = append(got, call.ID+"="+call.Function.Name)
				}
				if msg.Role == "tool" {
					got = append(got, "<"+msg.ToolCallID)
				}
			}
			if !slices.Equal(got, tc.want) {
				t.Errorf("calls and outputs %q, want %q", got, tc.want)
			}
		})
	}
}

// Calls without any id get one each, so they never stand in each other's way.
func TestCallsWithoutIDsGetIDsOfTheirOwn(t *testing.T) {
	const call = `{"type":"function_call","name":"search","arguments":"{}"}`
	req, _, err := New().RequestToCanonical([]byte(`{"model":"m","input":[` + call + `,` + call + `]}`))
	if err != nil {
		t.Fatal(err)
	}
	if len(req.Messages) != 1 || len(req.Messages[0].ToolCalls) != 2 {
		t.Fatalf("messages %+v, want one with two calls", req.Messages)
	}
	first, second := req.Messages[0].ToolCalls[0].ID, req.Messages[0].ToolCalls[1].ID
	if first == "" || second == "" || first == second {
		t.Errorf("ids %q and %q, want two different ones", first, second)
	}
}
