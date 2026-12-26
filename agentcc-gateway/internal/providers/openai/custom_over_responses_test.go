package openai

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func chatRequest(t *testing.T, body string) *models.ChatCompletionRequest {
	t.Helper()
	req := &models.ChatCompletionRequest{}
	if err := json.Unmarshal([]byte(body), req); err != nil {
		t.Fatal(err)
	}
	return req
}

// A custom tool, the choice of one, a call of one and its result go to the Responses
// API in its own form, beside those of a function.
func TestACustomToolGoesOverTheResponsesAPI(t *testing.T) {
	req := chatRequest(t, `{"model":"gpt-6.3-astra","messages":[
		{"role":"user","content":"go"},
		{"role":"assistant","content":null,"tool_calls":[
			{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(\"<a>\")\n"}},
			{"id":"c2","type":"function","function":{"name":"lookup","arguments":"{\"id\":7}"}}]},
		{"role":"tool","tool_call_id":"c2","content":"found"},
		{"role":"tool","tool_call_id":"c1","content":"<a>"}],
		"tools":[
			{"type":"custom","custom":{"name":"run_code","description":"Runs code.","format":{"type":"text"}}},
			{"type":"custom","custom":{"name":"date","format":{"type":"grammar","grammar":{"syntax":"regex","definition":"[0-9]{4}"}}}},
			{"type":"custom","custom":{"name":"plain"}},
			{"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}]}`)
	out := mustResponsesRequest(t, req)
	tools, _ := json.Marshal(out.Tools)
	if want := `[{"type":"custom","name":"run_code","description":"Runs code.","format":{"type":"text"}},` +
		`{"type":"custom","name":"date","format":{"type":"grammar","syntax":"regex","definition":"[0-9]{4}"}},` +
		`{"type":"custom","name":"plain"},` +
		`{"type":"function","name":"lookup","parameters":{"type":"object"},"strict":false}]`; string(tools) != want {
		t.Errorf("tools\n%s, want\n%s", tools, want)
	}
	input, _ := json.Marshal(out.Input[1:])
	if want := `[{"type":"custom_tool_call","call_id":"c1","name":"run_code","input":"print(\"\u003ca\u003e\")\n"},` +
		`{"type":"function_call","call_id":"c2","name":"lookup","arguments":"{\"id\":7}"},` +
		`{"type":"function_call_output","call_id":"c2","output":"found"},` +
		`{"type":"custom_tool_call_output","call_id":"c1","output":"\u003ca\u003e"}]`; string(input) != want {
		t.Errorf("input\n%s, want\n%s", input, want)
	}
	for choice, want := range map[string]string{
		`{"type":"custom","custom":{"name":"run_code"}}`: `{"type":"custom","name":"run_code"}`,
		`{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"custom","custom":{"name":"run_code"}},{"type":"function","function":{"name":"lookup"}}]}}`: `{"type":"allowed_tools","mode":"required","tools":[{"type":"custom","name":"run_code"},{"type":"function","name":"lookup"}]}`,
	} {
		req.ToolChoice = json.RawMessage(choice)
		if got := mustResponsesRequest(t, req).ToolChoice; string(got) != want {
			t.Errorf("tool_choice %s, want %s", got, want)
		}
	}
}

// Its call comes back in the form of chat completions, whole and in parts.
func TestACustomCallComesBackFromTheResponsesAPI(t *testing.T) {
	const (
		custom   = `{"id":"ctc_1","type":"custom_tool_call","status":"completed","call_id":"c1","name":"run_code","input":"print(1)\n"}`
		function = `{"id":"fc_1","type":"function_call","status":"completed","call_id":"c2","name":"lookup","arguments":"{}"}`
		final    = `{"id":"resp_1","object":"response","created_at":1761580000,"status":"completed","model":"gpt-6.3-astra","output":[` + custom + `,` + function + `],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`
		created  = `{"type":"response.created","response":{"id":"resp_1","status":"in_progress","model":"gpt-6.3-astra","output":[]}}`
		done     = `{"type":"response.completed","response":` + final + `}`
	)
	for name, events := range map[string][]string{
		"whole": nil,
		"in parts": {created,
			`{"type":"response.output_item.added","output_index":0,"item":{"id":"ctc_1","type":"custom_tool_call","status":"in_progress","call_id":"c1","name":"run_code","input":""}}`,
			`{"type":"response.custom_tool_call_input.delta","item_id":"ctc_1","output_index":0,"delta":"print("}`,
			`{"type":"response.custom_tool_call_input.delta","item_id":"ctc_1","output_index":0,"delta":"1)\n"}`,
			`{"type":"response.custom_tool_call_input.done","item_id":"ctc_1","output_index":0,"input":"print(1)\n"}`,
			`{"type":"response.output_item.done","output_index":0,"item":` + custom + `}`, done},
		"only at the end": {created, done},
	} {
		t.Run(name, func(t *testing.T) {
			ts := fakeOpenAI(t, func(w http.ResponseWriter, _ *http.Request) {
				if events == nil {
					_, _ = io.WriteString(w, final)
					return
				}
				sse(w, events...)
			})
			defer ts.Close()
			p := newTestProvider(t, ts.URL)
			req := chatRequest(t, `{"model":"gpt-6.3-astra","messages":[{"role":"user","content":"go"}],"tools":[{"type":"custom","custom":{"name":"run_code"}}]}`)
			var calls []models.ToolCall
			finish := ""
			if events == nil {
				resp, err := p.ChatCompletionViaResponses(context.Background(), req)
				if err != nil {
					t.Fatal(err)
				}
				calls, finish = resp.Choices[0].Message.ToolCalls, resp.Choices[0].FinishReason
			} else {
				chunks, err := collect(p.StreamChatCompletionViaResponses(context.Background(), req))
				if err != nil {
					t.Fatal(err)
				}
				for _, chunk := range chunks {
					for _, choice := range chunk.Choices {
						for _, d := range choice.Delta.ToolCalls {
							if d.ID != "" {
								calls = append(calls, models.ToolCall{ID: d.ID, Type: d.Type})
							}
							if d.Custom != calls[d.Index].IsCustom() {
								t.Errorf("a part of the call %s has the other form: %+v", calls[d.Index].ID, d)
							}
							calls[d.Index].Function.Name += d.Function.Name
							calls[d.Index].Function.Arguments += d.Function.Arguments
						}
						if choice.FinishReason != nil {
							finish = *choice.FinishReason
						}
					}
				}
			}
			got, _ := json.Marshal(calls)
			if want := `[{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(1)\n"}},{"id":"c2","type":"function","function":{"name":"lookup","arguments":"{}"}}]`; string(got) != want || finish != "tool_calls" {
				t.Errorf("calls %s, finish %q; want %s", got, finish, want)
			}
		})
	}
}

// A model that takes no tools on chat completions takes no custom ones there either.
func TestCustomToolsFollowTheRouteOfTheModel(t *testing.T) {
	for model, want := range map[string]map[string]bool{
		"gpt-6.3-astra": {"": true, "none": true, "low": true},
		"gpt-5.6-terra": {"": true, "none": false, "low": true},
		"gpt-5.4":       {"": false, "none": false, "low": true},
		"gpt-5.2":       {"": false, "none": false, "low": false},
	} {
		for effort, over := range want {
			body := `{"model":"` + model + `","messages":[{"role":"user","content":"go"}],"tools":[{"type":"custom","custom":{"name":"run_code"}}]`
			if effort != "" {
				body += `,"reasoning_effort":"` + effort + `"`
			}
			if got := NeedsResponses(chatRequest(t, body+"}")); got != over {
				t.Errorf("%s with effort %q: over the Responses API %v, want %v", model, effort, got, over)
			}
		}
	}
	if NeedsResponses(chatRequest(t, strings.ReplaceAll(`{"model":"gpt-6.3-astra","messages":[],"tools":[{"type":"web_search"}]}`, "\n", ""))) {
		t.Error("a tool of another kind left chat completions")
	}
}

// Hosts count their calls from call_0 in each answer: a result is of the latest call.
func TestAResultIsOfTheLatestCallWithItsID(t *testing.T) {
	req := chatRequest(t, `{"model":"gpt-6.3-astra","messages":[
		{"role":"user","content":"go"},
		{"role":"assistant","content":null,"tool_calls":[{"id":"call_0","type":"custom","custom":{"name":"run_code","input":"1"}}]},
		{"role":"tool","tool_call_id":"call_0","content":"1"},
		{"role":"assistant","content":null,"tool_calls":[{"id":"call_0","type":"function","function":{"name":"lookup","arguments":"{}"}}]},
		{"role":"tool","tool_call_id":"call_0","content":"found"},
		{"role":"assistant","content":null,"tool_calls":[{"id":"call_0","type":"custom","custom":{"name":"run_code","input":"2"}}]},
		{"role":"tool","tool_call_id":"call_0","content":"2"}]}`)
	var kinds []string
	for _, item := range mustResponsesRequest(t, req).Input[1:] {
		raw, _ := json.Marshal(item)
		var it struct{ Type string }
		_ = json.Unmarshal(raw, &it)
		kinds = append(kinds, it.Type)
	}
	if got, want := strings.Join(kinds, " "), "custom_tool_call custom_tool_call_output function_call function_call_output custom_tool_call custom_tool_call_output"; got != want {
		t.Errorf("sent %s, want %s", got, want)
	}
}
