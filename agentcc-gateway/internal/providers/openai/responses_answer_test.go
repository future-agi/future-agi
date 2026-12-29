package openai

import (
	"encoding/json"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The answer the output checks read from a Responses API body: the text of
// every output_text part of its message items (not a refusal, not reasoning),
// and its calls of functions and custom tools.
func TestResponsesAnswer(t *testing.T) {
	body := []byte(`{"id":"resp_1","status":"completed","output":[
		{"type":"reasoning","summary":[{"type":"summary_text","text":"not the answer"}]},
		{"type":"message","role":"assistant","content":[{"type":"output_text","text":"You can run DROP "},{"type":"refusal","refusal":"no"},{"type":"output_text","text":"TABLE users;"}]},
		{"type":"function_call","call_id":"call_1","name":"db_write","arguments":"{\"sql\":\"DROP` + ` TABLE users\"}"},
		{"type":"custom_tool_call","call_id":"call_2","name":"run_code","input":"print(1)\n"}],
		"usage":{"input_tokens":5,"output_tokens":9,"total_tokens":14}}`)
	answer, err := ResponsesAnswer(body)
	if err != nil {
		t.Fatal(err)
	}
	if len(answer.Choices) != 1 {
		t.Fatalf("choices %+v, want one", answer.Choices)
	}
	var text string
	if err := json.Unmarshal(answer.Choices[0].Message.Content, &text); err != nil || text != "You can run DROP "+"TABLE users;" {
		t.Errorf("text %q (%v), want the output_text parts joined", text, err)
	}
	calls := answer.Choices[0].Message.ToolCalls
	if len(calls) != 2 || calls[0].Function.Name != "db_write" || calls[0].ID != "call_1" ||
		calls[1].ID != "call_2" || !calls[1].IsCustom() || calls[1].Function != (models.FunctionCall{Name: "run_code", Arguments: "print(1)\n"}) {
		t.Errorf("tool calls %+v, want db_write and run_code", calls)
	}
	if answer.Choices[0].FinishReason != "tool_calls" {
		t.Errorf("finish %q, want tool_calls", answer.Choices[0].FinishReason)
	}
	if _, err := ResponsesAnswer([]byte("not json")); err == nil {
		t.Error("a body that is not JSON was read")
	}
}

// An answer of several messages is one choice with their joined text. The text of each is
// beside it, for the checks alone: the choice's JSON does not have it.
func TestResponsesAnswerKeepsTheTextOfEachMessage(t *testing.T) {
	const first = `{"type":"message","content":[{"type":"output_text","text":"one "},{"type":"output_text","text":"two"}]}`
	const empty = `{"type":"message","content":[{"type":"refusal","refusal":"no"}]}`
	const second = `{"type":"message","content":[{"type":"output_text","text":"three"}]}`
	for _, tc := range []struct {
		output, text string
		messages     []string
	}{
		{first + "," + empty + "," + second, "one twothree", []string{"one two", "three"}},
		{empty + "," + first, "one two", nil},
	} {
		answer, err := ResponsesAnswer([]byte(`{"status":"completed","output":[` + tc.output + `]}`))
		if err != nil {
			t.Fatal(err)
		}
		if len(answer.Choices) != 1 || !slices.Equal(answer.Choices[0].MessageTexts, tc.messages) {
			t.Errorf("choices %+v, want one with the messages %q", answer.Choices, tc.messages)
		}
		got, _ := json.Marshal(answer.Choices)
		want := `[{"index":0,"message":{"role":"assistant","content":"` + tc.text + `"},"finish_reason":"stop"}]`
		if string(got) != want {
			t.Errorf("choices in JSON %s, want %s", got, want)
		}
	}
}

// Each item that the caller's own program carries out is a call, by the name that the tool
// has in a request, and what it asks for are the arguments. What the provider runs is none.
func TestResponsesAnswerReadsTheCallersCalls(t *testing.T) {
	for item, want := range map[string]string{
		`{"type":"local_shell_call","id":"i","call_id":"c","action":{"type":"exec","command":["ls"]}}`:                  `c local_shell {"type":"exec","command":["ls"]}`,
		`{"type":"shell_call","call_id":"c","action":{"commands":["ls"]},"environment":null}`:                           `c shell {"commands":["ls"]}`,
		`{"type":"shell_call","call_id":"c","action":{"commands":["ls"]},"environment":{"type":"container_reference"}}`: ``,
		`{"type":"apply_patch_call","call_id":"c","operation":{"type":"delete_file","path":"a"}}`:                       `c apply_patch {"type":"delete_file","path":"a"}`,
		`{"type":"computer_call","call_id":"c","action":{"type":"type","text":"x"}}`:                                    `c computer {"type":"type","text":"x"}`,
		`{"type":"computer_call","call_id":"c","action":{"type":"wait"},"actions":[{"type":"type","text":"x"}]}`:        `c computer [{"type":"wait"},[{"type":"type","text":"x"}]]`,
		`{"type":"mcp_approval_request","id":"m","server_label":"s","name":"drop","arguments":"{\"a\":1}"}`:             `m drop {"a":1}`,
		`{"type":"tool_search_call","id":"s","execution":"server","arguments":{"query":"x"}}`:                           ``,
		`{"type":"tool_search_call","id":"s","arguments":{"query":"x"}}`:                                                ``,
		`{"type":"tool_search_call","id":"s","call_id":"c","execution":"client","arguments":{"query":"x"}}`:             `c tool_search {"query":"x"}`,
		`{"type":"mcp_call","id":"m","name":"drop","arguments":"{}"}`:                                                   ``,
		`{"type":"web_search_call","id":"w","action":{"type":"search","query":"x"}}`:                                    ``,
		`{"type":"code_interpreter_call","id":"w","code":"x"}`:                                                          ``,
	} {
		answer, err := ResponsesAnswer([]byte(`{"status":"completed","output":[` + item + `]}`))
		if err != nil {
			t.Errorf("%s: %v", item, err)
			continue
		}
		got := ""
		for _, call := range answer.Choices[0].Message.ToolCalls {
			got += call.ID + " " + call.Function.Name + " " + call.Function.Arguments
		}
		if got != want {
			t.Errorf("%s: %q, want %q", item, got, want)
		}
	}
}
