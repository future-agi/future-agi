package anthropic

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The input of a call that was cut off has the parameters that came whole and no part of
// the next one, as Anthropic's own answers have.
func TestACutToolCallKeepsTheParametersThatCameWhole(t *testing.T) {
	for _, tc := range []struct{ arguments, want string }{
		{`{"path":"notes/a.txt","content":"The har`, `{"path":"notes/a.txt"}`},
		{`{"path":"notes/a.txt","content":"half an escape \u00`, `{"path":"notes/a.txt"}`},
		{`{"path":"notes/a.txt","content":"a \"quoted\" word}`, `{"path":"notes/a.txt"}`},
		{`{"path":"notes/a.txt","lines":["one","two"`, `{"path":"notes/a.txt"}`},
		{`{"path":"notes/a.txt","at":{"line":3},"to":{"line":4`, `{"path":"notes/a.txt","at":{"line":3}}`},
		{`{"path":"notes/a.txt","mode":42`, `{"path":"notes/a.txt"}`}, // it can go on: 420
		{`{"path":"notes/a.txt","mode":420,`, `{"path":"notes/a.txt","mode":420}`},
		{`{"id":12345678901234567890,"all":true`, `{"id":12345678901234567890,"all":true}`},
		{`{"all":tru`, `{}`},
		{`{"path"`, `{}`},
		{`{"pa`, `{}`},
		{`{`, `{}`},
		{` {"path": "notes/a.txt" `, `{"path":"notes/a.txt"}`},
		{`[1,2`, `{}`},
		{`{'path': 'a'`, `{}`},
		{`{"path":"a"} "b" 5`, `{"path":"a"}`},
	} {
		for _, names := range []map[string]string{nil, {"write": "write_file"}} {
			block, stop := onlyCall(t, "length", tc.arguments, names)
			if string(block.Input) != tc.want || stop != "max_tokens" {
				t.Errorf("%s: input %s, stop_reason %s, want %s and max_tokens", tc.arguments, block.Input, stop, tc.want)
			}
			if want := map[bool]string{true: "write_file", false: "write"}[names != nil]; block.Name != want || block.ID != "call_1" {
				t.Errorf("%s: the call is %q with the id %q", tc.arguments, block.Name, block.ID)
			}
		}
	}
}

// Wherever an answer is cut, its call is an object, and each parameter in it is the whole one.
func TestACallCutAnywhereHasNoHalfParameter(t *testing.T) {
	const whole = `{"path":"notes/\"a\"\\.txt","mode":-4.20e+1,"lines":["one, {two}","\u00e4"],"at":{"line":3,"of":[{}]},"none":null,"all":false,"note":"end"}`
	var want map[string]any
	if err := json.Unmarshal([]byte(whole), &want); err != nil {
		t.Fatal(err)
	}
	most := 0
	for end := 1; end < len(whole); end++ {
		block, stop := onlyCall(t, "length", whole[:end], nil)
		var got map[string]any
		if err := json.Unmarshal(block.Input, &got); err != nil || got == nil || stop != "max_tokens" {
			t.Fatalf("cut after %q: input %s, stop_reason %s, %v", whole[:end], block.Input, stop, err)
		}
		for name, value := range got {
			if !reflect.DeepEqual(value, want[name]) {
				t.Errorf("cut after %q: %s is %v, want %v", whole[:end], name, value, want[name])
			}
		}
		if len(got) < most {
			t.Errorf("cut after %q: %d parameters, and %d before", whole[:end], len(got), most)
		}
		most = len(got)
	}
	if most != len(want) {
		t.Errorf("at most %d of %d parameters", most, len(want))
	}
}

// What stop_reason says beside a call: a client runs the calls of an answer that says
// tool_use, so one with a cut call never does. Everything else is as before.
func TestStopReasonBesideACall(t *testing.T) {
	const cut, whole = `{"path":"a","content":"b`, `{"path":"a"}`
	for _, tc := range []struct{ finish, arguments, stop, input string }{
		{"length", whole, "max_tokens", whole},
		{"length", ``, "max_tokens", `{}`},
		{"tool_calls", whole, "tool_use", whole},
		{"tool_calls", ``, "tool_use", `{}`},
		{"tool_calls", ` null `, "tool_use", `{}`},
		{"tool_calls", ` `, "tool_use", `{}`},
		{"stop", whole, "end_turn", whole},
		{"tool_calls", cut, "max_tokens", whole}, // some servers write it beside each call
		{"tool_calls", `{"path":"a",`, "max_tokens", whole},
		{"stop", cut, "max_tokens", whole},
		{"", cut, "max_tokens", whole},
		{"content_filter", cut, "refusal", whole},
	} {
		if block, stop := onlyCall(t, tc.finish, tc.arguments, nil); stop != tc.stop || string(block.Input) != tc.input {
			t.Errorf("%q with %s: stop_reason %s, input %s, want %s and %s", tc.finish, tc.arguments, stop, block.Input, tc.stop, tc.input)
		}
	}
	body, err := New().ResponseFromCanonical(answerWithCalls("tool_calls", cut, whole))
	if err != nil || !strings.Contains(string(body), `"stop_reason":"max_tokens"`) {
		t.Errorf("the first of two calls is cut: %s, %v", body, err)
	}
	// Arguments that were not cut and are no JSON: no call may be made up of them.
	for _, arguments := range []string{`{'path': 'a'}`, `{"path":"a",}`, `{"path":"a"} "b"`, `{"path":"a"} and more`, `path=a`} {
		if body, err := New().ResponseFromCanonical(answerWithCalls("tool_calls", arguments)); err == nil {
			t.Errorf("%s: %s", arguments, body)
		}
	}
}

// The text and the calls before the cut one stay what they are.
func TestAnAnswerCutInItsSecondCallKeepsTheFirst(t *testing.T) {
	resp := answerWithCalls("length", `{"path":"a","content":"whole"}`, `{"path":"b","content":"ha`)
	resp.Choices[0].Message.Content = json.RawMessage(`"I write both."`)
	body, err := New().ResponseFromCanonical(resp)
	if err != nil {
		t.Fatal(err)
	}
	const want = `"content":[{"type":"text","text":"I write both."},` +
		`{"type":"tool_use","id":"call_1","name":"write","input":{"path":"a","content":"whole"}},` +
		`{"type":"tool_use","id":"call_2","name":"write","input":{"path":"b"}}]`
	if !strings.Contains(string(body), want) || !strings.Contains(string(body), `"stop_reason":"max_tokens"`) {
		t.Errorf("the answer is %s", body)
	}
}

func answerWithCalls(finish string, arguments ...string) *models.ChatCompletionResponse {
	message := models.Message{Role: "assistant"}
	for i, args := range arguments {
		message.ToolCalls = append(message.ToolCalls, models.ToolCall{ID: "call_" + string(rune('1'+i)), Type: "function", Function: models.FunctionCall{Name: "write", Arguments: args}})
	}
	return &models.ChatCompletionResponse{ID: "c", Model: "m", Choices: []models.Choice{{Message: message, FinishReason: finish}}}
}

// onlyCall is the one block of an answer with one call, and its stop_reason.
func onlyCall(t *testing.T, finish, arguments string, names map[string]string) (ContentBlock, string) {
	t.Helper()
	translate := New().ResponseFromCanonical
	if names != nil {
		translate = func(resp *models.ChatCompletionResponse) ([]byte, error) {
			return New().ResponseFromCanonicalWithMapping(resp, names)
		}
	}
	body, err := translate(answerWithCalls(finish, arguments))
	if err != nil {
		t.Fatalf("%q with %s: %v", finish, arguments, err)
	}
	var answer struct {
		Content    []ContentBlock `json:"content"`
		StopReason string         `json:"stop_reason"`
	}
	if err := json.Unmarshal(body, &answer); err != nil || len(answer.Content) != 1 {
		t.Fatalf("%q with %s: %s", finish, arguments, body)
	}
	return answer.Content[0], answer.StopReason
}
