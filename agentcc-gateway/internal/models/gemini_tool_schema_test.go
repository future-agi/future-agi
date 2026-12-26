package models

import (
	"encoding/json"
	"strings"
	"testing"
)

// What a function's schema says reaches Gemini in words that it takes, and the rest is
// told. The earlier form is what the gateway always sent.
func TestGeminiToolSchema(t *testing.T) {
	object := func(properties string) string { return `{"type":"object","properties":{` + properties + `}}` }
	const defs = `,"$defs":{"day":{"type":"string","enum":["mon","tue"],"description":"a day"},"tree":{"type":"object","properties":{"kids":{"type":"array","items":{"$ref":"#/$defs/tree"}}}}}}`
	with := func(properties string) string { return strings.TrimSuffix(object(properties), "}") + defs }
	for _, tc := range []struct {
		name, schema, sent, before string
		missing                    bool
	}{
		{"nothing to change", object(`"a":{"type":"string"}`), object(`"a":{"type":"string"}`), object(`"a":{"type":"string"}`), false},
		{"closed, with a draft and a default", `{"$schema":"s","type":"object","additionalProperties":false,"properties":{"a":{"type":"string","default":"x"}}}`,
			`{"properties":{"a":{"type":"string"}},"type":"object"}`, `{"properties":{"a":{"type":"string"}},"type":"object"}`, false},
		{"a reference", with(`"a":{"$ref":"#/$defs/day","description":"when"}`),
			`{"properties":{"a":{"description":"when","enum":["mon","tue"],"type":"string"}},"type":"object"}`, `{"properties":{"a":{"description":"when"}},"type":"object"}`, false},
		{"one that Pydantic writes", with(`"a":{"allOf":[{"$ref":"#/$defs/day"}],"default":"mon"}`),
			`{"properties":{"a":{"description":"a day","enum":["mon","tue"],"type":"string"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, false},
		{"one that leads back", with(`"a":{"$ref":"#/$defs/tree"}`),
			`{"properties":{"a":{"properties":{"kids":{"items":{},"type":"array"}},"type":"object"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, true},
		{"one that leads nowhere", with(`"a":{"$ref":"#/$defs/night"},"b":{"$ref":"https://example.invalid/a.json"}`),
			`{"properties":{"a":{},"b":{}},"type":"object"}`, `{"properties":{"a":{},"b":{}},"type":"object"}`, true},
		{"const", object(`"a":{"const":"x"},"b":{"const":7}`), `{"properties":{"a":{"enum":["x"],"type":"string"},"b":{}},"type":"object"}`, `{"properties":{"a":{},"b":{}},"type":"object"}`, true},
		{"null", object(`"a":{"type":["string","null"]},"b":{"type":["null","integer"],"exclusiveMinimum":0}`),
			`{"properties":{"a":{"type":["string","null"]},"b":{"minimum":1,"type":["null","integer"]}},"type":"object"}`, `{"properties":{"a":{"type":"string"},"b":{"type":"integer"}},"type":"object"}`, false},
		{"several types", object(`"a":{"type":["string","integer"]}`), `{"properties":{"a":{"type":"string"}},"type":"object"}`, `{"properties":{"a":{"type":"string"}},"type":"object"}`, true},
		{"limits that are excluded", object(`"a":{"type":"integer","exclusiveMinimum":0,"exclusiveMaximum":10},"b":{"type":"number","exclusiveMinimum":0}`),
			`{"properties":{"a":{"maximum":9,"minimum":1,"type":"integer"},"b":{"type":"number"}},"type":"object"}`, `{"properties":{"a":{"type":"integer"},"b":{"type":"number"}},"type":"object"}`, true},
		{"argument names that are keywords", with(`"const":{"$ref":"#/$defs/day"},"default":{"type":"string"}`),
			`{"properties":{"const":{"description":"a day","enum":["mon","tue"],"type":"string"},"default":{"type":"string"}},"type":"object"}`, `{"properties":{"const":{},"default":{"type":"string"}},"type":"object"}`, false},
		{"other keywords", object(`"a":{"type":"object","patternProperties":{"^x":{"type":"string"}}}`), `{"properties":{"a":{"type":"object"}},"type":"object"}`, `{"properties":{"a":{"type":"object"}},"type":"object"}`, true},
		{"no schema", ``, ``, ``, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sent, missing := GeminiToolSchema(json.RawMessage(tc.schema), false)
			before, _ := GeminiToolSchema(json.RawMessage(tc.schema), true)
			if string(sent) != tc.sent || missing != tc.missing {
				t.Errorf("sent %s\nwant %s\nmissing %t, want %t", sent, tc.sent, missing, tc.missing)
			}
			if string(before) != tc.before {
				t.Errorf("before %s\nwant   %s", before, tc.before)
			}
			named := strings.Contains(strings.Join(GeminiOmittedParams(&ChatCompletionRequest{Tools: []Tool{{Type: "function", Function: ToolFunction{Name: "f", Parameters: json.RawMessage(tc.schema)}}}}), ","), "tool_schema")
			if named != tc.missing {
				t.Errorf("named = %t, want %t", named, tc.missing)
			}
		})
	}
}

// Definitions that use each other many times would fill the memory when each is
// written out. Such a schema goes out as before.
func TestAGeminiToolSchemaDoesNotGrowWithoutEnd(t *testing.T) {
	var b strings.Builder
	b.WriteString(`{"type":"object","properties":{"a":{"$ref":"#/$defs/d0"}},"$defs":{`)
	for i := range 40 {
		next := `"#/$defs/d` + string(rune('0'+(i+1)/10)) + string(rune('0'+(i+1)%10)) + `"`
		name := `"d` + string(rune('0'+i/10)) + string(rune('0'+i%10)) + `"`
		if i == 0 {
			name = `"d0"`
		}
		b.WriteString(name + `:{"type":"object","properties":{"l":{"$ref":` + next + `},"r":{"$ref":` + next + `}}},`)
	}
	b.WriteString(`"d40":{"type":"string"}}}`)
	sent, missing := GeminiToolSchema(json.RawMessage(b.String()), false)
	if want := `{"properties":{"a":{}},"type":"object"}`; string(sent) != want || !missing {
		t.Errorf("sent %d bytes, missing %t, want %s", len(sent), missing, want)
	}
}

// A definition that is used many times is longer on its way to Gemini than what the client
// wrote, and a hold counts what is sent.
func TestALongerToolSchemaIsHeld(t *testing.T) {
	day := `{"$ref":"#/$defs/day"}`
	raw := json.RawMessage(`{"type":"object","properties":{"a":` + day + `,"b":` + day + `,"c":` + day + `,"d":` + day + `},"$defs":{"day":{"type":"string","enum":["monday","tuesday","wednesday","thursday","friday"]}}}`)
	sent, _ := GeminiToolSchema(raw, false)
	if len(sent) <= len(raw) {
		t.Fatalf("%d bytes are sent for %d", len(sent), len(raw))
	}
	short := json.RawMessage(`{"type":"object","properties":{"a":{"type":"string"}}}`)
	for _, tc := range []struct {
		provider, model string
		asBefore        bool
		want            json.RawMessage
	}{
		{"own", "gemini-3.5-flash", false, sent},
		{"own", "gemini-3.5-flash", true, raw},
		{"own", "gpt-4o", false, raw},
		{"openrouter", "google/gemini-3.5-flash", false, raw},
	} {
		rc := &RequestContext{Request: &ChatCompletionRequest{Model: tc.model, SchemaAsBefore: tc.asBefore, Tools: []Tool{
			{Type: "function", Function: ToolFunction{Name: "f", Parameters: short}}, {Type: "function", Function: ToolFunction{Name: "g", Parameters: raw}}}}}
		tools := rc.FirstForm(tc.provider, tc.model).Tools
		if string(tools[1].Function.Parameters) != string(tc.want) || string(tools[0].Function.Parameters) != string(short) {
			t.Errorf("%s at %s: held with %s, want %s", tc.model, tc.provider, tools[1].Function.Parameters, tc.want)
		}
		if string(rc.Request.Tools[1].Function.Parameters) != string(raw) {
			t.Errorf("%s: the request itself has changed", tc.model)
		}
	}
}
