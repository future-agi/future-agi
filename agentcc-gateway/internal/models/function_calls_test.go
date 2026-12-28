package models

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func functionMessage(tools []string, legacy *FunctionCall) *Message {
	m := &Message{Role: "assistant", FunctionCall: legacy}
	for _, name := range tools {
		m.ToolCalls = append(m.ToolCalls, ToolCall{ID: "id-" + name, Type: "function", Function: FunctionCall{Name: name, Arguments: "{}"}})
	}
	return m
}

func TestFunctionCallsListsBothForms(t *testing.T) {
	legacy := &FunctionCall{Name: "old", Arguments: "{}"}
	for _, tc := range []struct {
		name string
		m    *Message
		want []string
	}{
		{"no call", functionMessage(nil, nil), nil},
		{"tool_calls", functionMessage([]string{"a", "b"}, nil), []string{"a", "b"}},
		{"function_call", functionMessage(nil, legacy), []string{"old"}},
		{"both", functionMessage([]string{"a"}, legacy), []string{"a", "old"}},
		{"an empty function_call is no call", functionMessage(nil, &FunctionCall{}), nil},
		{"arguments without a name are a call", functionMessage(nil, &FunctionCall{Arguments: "{}"}), []string{""}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var got []string
			for _, call := range tc.m.FunctionCalls() {
				got = append(got, call.Name)
			}
			if !reflect.DeepEqual(got, tc.want) || tc.m.HasCalls() != (len(tc.want) > 0) {
				t.Errorf("calls %q, HasCalls %v; want %q", got, tc.m.HasCalls(), tc.want)
			}
		})
	}
}

func TestFunctionCallsPointIntoTheMessageAndCloneCallsParts(t *testing.T) {
	m := *functionMessage([]string{"a"}, &FunctionCall{Name: "old", Arguments: "{}"})
	copied := m
	copied.CloneCalls()
	for _, call := range copied.FunctionCalls() {
		call.Arguments = "changed"
	}
	if copied.ToolCalls[0].Function.Arguments != "changed" || copied.FunctionCall.Arguments != "changed" {
		t.Errorf("a write through FunctionCalls did not reach the message: %+v %+v", copied.ToolCalls, copied.FunctionCall)
	}
	if m.ToolCalls[0].Function.Arguments != "{}" || m.FunctionCall.Arguments != "{}" {
		t.Errorf("a write to the copy reached the original: %+v %+v", m.ToolCalls, m.FunctionCall)
	}
}

func TestDeltaCallBytesCountsBothForms(t *testing.T) {
	part := &FunctionCallDelta{Name: "ab", Arguments: "cde"}
	for name, tc := range map[string]struct {
		d    Delta
		want int
	}{
		"none":                {Delta{}, 0},
		"tool_calls":          {Delta{ToolCalls: []ToolCallDelta{{Function: part}, {ID: "only an id"}}}, 5},
		"function_call":       {Delta{FunctionCall: part}, 5},
		"empty function_call": {Delta{FunctionCall: &FunctionCallDelta{}}, 0},
		"both":                {Delta{ToolCalls: []ToolCallDelta{{Function: part}}, FunctionCall: part}, 10},
	} {
		if got := tc.d.CallBytes(); got != tc.want {
			t.Errorf("%s: %d bytes, want %d", name, got, tc.want)
		}
	}
}

func TestOfferedToolsReadsTheLegacyFunctions(t *testing.T) {
	for _, tc := range []struct {
		name, functions string
		want            []string
		unreadable      bool
	}{
		{name: "absent", want: []string{"tool"}},
		{name: "null", functions: `null`, want: []string{"tool"}},
		{name: "empty", functions: `[]`, want: []string{"tool"}},
		{name: "two functions", functions: `[{"name":"a","parameters":{"name":"not this one"}},{"description":"d","name":"b"}]`, want: []string{"tool", "a", "b"}},
		{name: "a name written twice", functions: `[{"name":"a","name":"b"}]`, want: []string{"tool", "a", "b"}},
		{name: "a name in another letter case", functions: `[{"name":"a","NAME":"b"}]`, want: []string{"tool", "a", "b"}},
		{name: "an escaped key", functions: `[{"n\u0061me":"a"}]`, want: []string{"tool", "a"}},
		{name: "no name", functions: `[{"description":"d"},{"name":"b"}]`, want: []string{"tool", "b"}, unreadable: true},
		{name: "a blank name", functions: `[{"name":" "}]`, want: []string{"tool"}, unreadable: true},
		{name: "a name that is no text", functions: `[{"name":1}]`, want: []string{"tool"}, unreadable: true},
		{name: "one readable and one unreadable name", functions: `[{"name":"a","name":null}]`, want: []string{"tool"}, unreadable: true},
		{name: "no object", functions: `["a"]`, want: []string{"tool"}, unreadable: true},
		{name: "no list", functions: `{"name":"a"}`, want: []string{"tool"}, unreadable: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// Room for one more tool, so an append would write into the request's own.
			req := &ChatCompletionRequest{Tools: append(make([]Tool, 0, 2), Tool{Type: "function", Function: ToolFunction{Name: "tool"}})}
			if tc.functions != "" {
				req.Extra = map[string]json.RawMessage{"functions": json.RawMessage(tc.functions)}
			}
			tools, ok := req.OfferedTools()
			var got []string
			for _, tool := range tools {
				got = append(got, tool.Capability())
			}
			if !reflect.DeepEqual(got, tc.want) || ok == tc.unreadable {
				t.Errorf("offered %q, readable %v; want %q, readable %v", got, ok, tc.want, !tc.unreadable)
			}
			if len(req.Tools) != 1 || req.Tools[:2][1].Function.Name != "" {
				t.Errorf("the request's tools changed: %+v", req.Tools[:2])
			}
		})
	}
}

func TestOfferedToolsReadsTheKeysInAnyLetterCase(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		want       []string
		unreadable bool
	}{
		{name: "Tools", body: `{"Tools":[{"type":"function","function":{"name":"a"}}]}`, want: []string{"a"}},
		{name: "Functions", body: `{"Functions":[{"name":"a"}]}`, want: []string{"a"}},
		{name: "each key twice", body: `{"tools":[{"type":"function","function":{"name":"a"}}],"TOOLS":[{"type":"function","function":{"name":"b"}}],"functions":[{"name":"c"}],"FUNCTIONS":[{"name":"d"}]}`,
			want: []string{"a", "c"}},
		{name: "null", body: `{"Tools":null,"Functions":null}`},
		{name: "no list", body: `{"tools":[{"type":"function","function":{"name":"a"}}],"Functions":"b"}`, want: []string{"a"}, unreadable: true},
		{name: "another key", body: `{"tool":[{"type":"function","function":{"name":"a"}}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var req ChatCompletionRequest
			if err := json.Unmarshal([]byte(tc.body), &req); err != nil {
				t.Fatal(err)
			}
			tools, ok := req.OfferedTools()
			var got []string
			for _, tool := range tools {
				got = append(got, tool.Capability())
			}
			if !reflect.DeepEqual(got, tc.want) || ok == tc.unreadable {
				t.Errorf("offered %q, readable %v; want %q, readable %v", got, ok, tc.want, !tc.unreadable)
			}
		})
	}
}

func TestMessageKeepsFunctionCallOnTheWire(t *testing.T) {
	const body = `{"model":"m","messages":[{"role":"assistant","content":null,"function_call":{"name":"f","arguments":"{\"a\":1}"}}],"functions":[{"name":"f"}]}`
	var req ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	out, err := json.Marshal(&req)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"function_call":{"name":"f","arguments":"{\"a\":1}"}`, `"functions":[{"name":"f"}]`} {
		if !strings.Contains(string(out), want) {
			t.Errorf("request %s lost %s", out, want)
		}
	}
	var folded ChatCompletionRequest
	if err := json.Unmarshal([]byte(strings.Replace(body, "function_call", "Function_Call", 1)), &folded); err != nil {
		t.Fatal(err)
	}
	if call := folded.Messages[0].FunctionCall; call == nil || call.Name != "f" {
		t.Errorf("the field in another letter case was read as %+v", call)
	}
	answer, err := json.Marshal(Choice{Message: Message{Role: "assistant", FunctionCall: &FunctionCall{Name: "f", Arguments: "{}"}}, FinishReason: "function_call"})
	if err != nil || !strings.Contains(string(answer), `"content":null`) {
		t.Errorf("answer %s (%v), want content null beside a function_call", answer, err)
	}
	for _, tools := range []string{
		`{"role":"assistant","content":null,"tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}]}`,
		`{"role":"user","content":"hi"}`,
	} {
		var m Message
		if err := json.Unmarshal([]byte(tools), &m); err != nil {
			t.Fatal(err)
		}
		if out, _ := json.Marshal(m); string(out) != tools {
			t.Errorf("a message without function_call changed: %s, want %s", out, tools)
		}
	}
}

func TestNormalizeLegacyFunctionCalls(t *testing.T) {
	orig := []Message{
		{Role: "user", Content: json.RawMessage(`"weather?"`)},
		{Role: "assistant", FunctionCall: &FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
		{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		{Role: "assistant", ToolCalls: []ToolCall{{ID: "call_legacy_1", Type: "function", Function: FunctionCall{Name: "other", Arguments: `{}`}}}, FunctionCall: &FunctionCall{Name: "get_weather", Arguments: `{"city":"SF"}`}},
		{Role: "function", Name: "get_weather", Content: json.RawMessage(`"60F"`)},
	}

	got := NormalizeLegacyFunctionCalls(orig)
	if len(got) != len(orig) {
		t.Fatalf("len(got) = %d, want %d", len(got), len(orig))
	}
	// Original messages are untouched so guardrails see the original call before translation.
	if orig[1].FunctionCall == nil || len(orig[1].ToolCalls) != 0 || orig[2].Role != "function" {
		t.Fatalf("NormalizeLegacyFunctionCalls mutated original slice: %+v %+v", orig[1], orig[2])
	}

	if got[1].FunctionCall != nil || len(got[1].ToolCalls) != 1 {
		t.Fatalf("msg[1] = %+v, want 1 tool_call and nil function_call", got[1])
	}
	id1 := got[1].ToolCalls[0].ID
	if id1 == "" || id1 == "call_legacy_1" {
		t.Fatalf("id1 = %q, want non-empty ID avoiding existing call_legacy_1", id1)
	}
	if got[2].Role != "tool" || got[2].ToolCallID != id1 || got[2].Name != "get_weather" {
		t.Fatalf("msg[2] = %+v, want role=tool paired with %q", got[2], id1)
	}
	if got[3].FunctionCall != nil || len(got[3].ToolCalls) != 2 {
		t.Fatalf("msg[3] = %+v, want existing + legacy tool_call", got[3])
	}
	id2 := got[3].ToolCalls[1].ID
	if id2 == "" || id2 == id1 || id2 == "call_legacy_1" {
		t.Fatalf("id2 = %q, want distinct synthetic ID", id2)
	}
	if got[4].Role != "tool" || got[4].ToolCallID != id2 {
		t.Fatalf("msg[4] = %+v, want role=tool paired with %q", got[4], id2)
	}
}
