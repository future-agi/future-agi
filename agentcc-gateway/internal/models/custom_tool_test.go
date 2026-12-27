package models

import (
	"encoding/json"
	"reflect"
	"testing"
)

const customInput = "print(\"<a> & b\")\n"

// A custom call goes out as it came in, and between the two its name and its input
// are where every reader of calls looks.
func TestACustomCallKeepsItsNameAndItsInput(t *testing.T) {
	const wire = `{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(\"\u003ca\u003e \u0026 b\")\n"}}`
	var m Message
	if err := json.Unmarshal([]byte(`{"role":"assistant","tool_calls":[`+wire+`]}`), &m); err != nil {
		t.Fatal(err)
	}
	calls := m.FunctionCalls()
	if len(calls) != 1 || *calls[0] != (FunctionCall{Name: "run_code", Arguments: customInput}) || !m.ToolCalls[0].IsCustom() {
		t.Fatalf("read %+v", m.ToolCalls)
	}
	if got, err := json.Marshal(m.ToolCalls[0]); err != nil || string(got) != wire {
		t.Errorf("written as %s (%v), want %s", got, err, wire)
	}

	var d Delta
	const first, next = `{"index":0,"id":"c1","type":"custom","custom":{"name":"run_code","input":""}}`, `{"index":0,"custom":{"input":"print"}}`
	if err := json.Unmarshal([]byte(`{"tool_calls":[`+first+`,`+next+`]}`), &d); err != nil {
		t.Fatal(err)
	}
	if d.CallBytes() != len("run_codeprint") {
		t.Errorf("counted %d bytes of the call", d.CallBytes())
	}
	for i, want := range []string{first, next} {
		if got, err := json.Marshal(d.ToolCalls[i]); err != nil || string(got) != want {
			t.Errorf("part %d is written as %s (%v), want %s", i, got, err, want)
		}
	}
}

// What a call says of the other type is not what the provider or the client acts on.
func TestACallHasOneForm(t *testing.T) {
	for name, tc := range map[string]struct{ in, want string }{
		"a function": {`{"id":"c","type":"function","function":{"name":"f","arguments":"{\"a\":\"\u003c\"}"}}`,
			`{"id":"c","type":"function","function":{"name":"f","arguments":"{\"a\":\"\u003c\"}"}}`},
		"a function with a custom part": {`{"id":"c","type":"function","function":{"name":"f","arguments":"{}"},"custom":{"name":"x","input":"y"}}`,
			`{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}`},
		"a custom call with a function part": {`{"id":"c","type":"custom","function":{"name":"f","arguments":"{}"},"custom":{"name":"x","input":"y"}}`,
			`{"id":"c","type":"custom","custom":{"name":"x","input":"y"}}`},
		"a custom call without a type": {`{"id":"c","custom":{"name":"x","input":"y"}}`,
			`{"id":"c","type":"custom","custom":{"name":"x","input":"y"}}`},
		"a function with a text named custom": {`{"id":"c","type":"function","function":{"name":"f","arguments":"{}"},"custom":""}`,
			`{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}`},
		"a custom call that cannot be read": {`{"id":"c","type":"custom","custom":false}`,
			`{"id":"c","type":"custom","custom":{"name":"","input":""}}`},
		"an input that is no text": {`{"id":"c","type":"custom","custom":{"name":"x","input":{"a":1}}}`,
			`{"id":"c","type":"custom","custom":{"name":"x","input":"{\"a\":1}"}}`},
		"a signature": {`{"id":"c","type":"custom","custom":{"name":"x","input":"y"},"extra_content":{"a":1}}`,
			`{"id":"c","type":"custom","custom":{"name":"x","input":"y"},"extra_content":{"a":1}}`},
	} {
		var c ToolCall
		if err := json.Unmarshal([]byte(tc.in), &c); err != nil {
			t.Errorf("%s: %v", name, err)
		}
		if got, _ := json.Marshal(c); string(got) != tc.want {
			t.Errorf("%s: written as %s, want %s", name, got, tc.want)
		}
	}
	for part, want := range map[string]string{
		`{"index":0,"type":"function","function":{"name":"f","arguments":""},"custom":{"name":"x","input":"y"}}`: `{"index":0,"type":"function","function":{"name":"f","arguments":""}}`,
		`{"index":0,"type":"function","function":{"name":"f","arguments":""},"custom":false}`:                    `{"index":0,"type":"function","function":{"name":"f","arguments":""}}`,
		`{"index":0,"id":"c","type":"function","custom":""}`:                                                     `{"index":0,"id":"c","type":"function"}`,
		`{"index":0,"custom":{"input":{"a":1}}}`:                                                                 `{"index":0,"custom":{"input":"{\"a\":1}"}}`,
	} {
		var d ToolCallDelta
		if err := json.Unmarshal([]byte(part), &d); err != nil {
			t.Errorf("%s: %v", part, err)
		}
		if got, _ := json.Marshal(d); string(got) != want {
			t.Errorf("%s: written as %s, want %s", part, got, want)
		}
	}
}

// A policy knows a custom tool by the name that the application gave it, as it is
// written in the bytes that the provider gets.
func TestACustomToolIsKnownByItsOwnName(t *testing.T) {
	for name, tc := range map[string]struct {
		tool, own, capability string
		custom, contradicts   bool
	}{
		"OpenAI's form":          {tool: `{"type":"custom","custom":{"name":"run_code","description":"Runs code."}}`, own: "run_code", capability: "run_code", custom: true},
		"Anthropic's form":       {tool: `{"type":"custom","name":"run_code","input_schema":{"type":"object"}}`, own: "run_code", capability: "run_code"},
		"the name of a built-in": {tool: `{"type":"custom","custom":{"name":"googleSearch"}}`, own: "googleSearch", capability: "googleSearch", custom: true},
		"another spelling after": {tool: `{"type":"custom","custom":{"name":"run_code","Name":"other"},"Custom":{"name":"other"}}`, own: "run_code", capability: "run_code", custom: true},
		"two names":              {tool: `{"type":"custom","name":"other","custom":{"name":"run_code"}}`, own: "run_code", capability: "run_code", custom: true, contradicts: true},
		"a function's name too":  {tool: `{"type":"custom","function":{"name":"other"},"custom":{"name":"run_code"}}`, own: "run_code", capability: "run_code", custom: true, contradicts: true},
		"only a function's name": {tool: `{"type":"custom","function":{"name":"other"}}`, capability: "custom", contradicts: true},
		"no name":                {tool: `{"type":"custom","custom":{}}`, capability: "custom", custom: true},
		"a function":             {tool: `{"type":"function","function":{"name":"f"}}`, own: "f", capability: "f"},
		"a built-in":             {tool: `{"type":"web_search_20250305","name":"web_search"}`, capability: "web_search_20250305"},
	} {
		var tool Tool
		if err := json.Unmarshal([]byte(tc.tool), &tool); err != nil {
			t.Fatal(err)
		}
		_, custom := tool.Custom()
		if tool.OwnName() != tc.own || tool.Capability() != tc.capability || custom != tc.custom || tool.reading().ContradictsItsType() != tc.contradicts || tc.custom && tool.NamesBuiltinCapability() {
			t.Errorf("%s: own name %q, capability %q, custom %v, contradicts %v, built-in %v", name, tool.OwnName(), tool.Capability(), custom, tool.reading().ContradictsItsType(), tool.NamesBuiltinCapability())
		}
		if got, _ := json.Marshal(tool); string(got) != tc.tool {
			t.Errorf("%s: written as %s, want the caller's bytes", name, got)
		}
	}
}

func TestAllowedToolsCanNameACustomTool(t *testing.T) {
	var tools []Tool
	if err := json.Unmarshal([]byte(`[{"type":"function","function":{"name":"lookup"}},{"type":"custom","custom":{"name":"run_code"}},{"type":"custom","custom":{"name":"other"}}]`), &tools); err != nil {
		t.Fatal(err)
	}
	for names, want := range map[string][]string{
		`{"type":"custom","custom":{"name":"run_code"}}`:                                                  {"run_code"},
		`{"type":"function","function":{"name":"lookup"}},{"type":"custom","custom":{"name":"run_code"}}`: {"lookup", "run_code"},
		`{"type":"custom","custom":{"name":"lookup"}}`:                                                    nil, // a function has this name
		`{"type":"custom","custom":{"name":"run_code"}},{"type":"custom","custom":{"name":"run_code"}}`:   nil,
		`{"type":"function","function":{"name":"run_code"}}`:                                              nil,
	} {
		choice, err := ParseAllowedToolsChoice(json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[` + names + `]}}`))
		var got []string
		if err == nil {
			var kept []Tool
			kept, err = choice.Filter(tools)
			for _, tool := range kept {
				got = append(got, tool.OwnName())
			}
		}
		if !reflect.DeepEqual(got, want) || (err != nil) != (want == nil) {
			t.Errorf("%s keeps %q (%v), want %q", names, got, err, want)
		}
	}
}

// A part of a custom call is a part of the answer, as that of a function is.
func TestAPartOfACustomCallIsAPartOfTheAnswer(t *testing.T) {
	for delta, want := range map[string]bool{
		`{"tool_calls":[{"index":0,"type":"custom","custom":{"input":"ls"}}]}`:        true,
		`{"tool_calls":[{"index":0,"type":"custom","custom":{"name":"run"}}]}`:        true,
		`{"tool_calls":[{"index":0,"type":"function","function":{"arguments":"1"}}]}`: true,
		`{"role":"assistant"}`: false,
	} {
		var chunk StreamChunk
		if err := json.Unmarshal([]byte(`{"choices":[{"index":0,"delta":`+delta+`}]}`), &chunk); err != nil {
			t.Fatal(err)
		}
		if chunk.CarriesAnswer() != want {
			t.Errorf("%s: %t", delta, !want)
		}
	}
}
