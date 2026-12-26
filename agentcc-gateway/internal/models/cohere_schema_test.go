package models

import (
	"encoding/json"
	"testing"
)

func TestCohereAnswerSchema(t *testing.T) {
	const city = `{"type":"object","properties":{"city":{"type":"string"}},"required":["city"],"additionalProperties":false}`
	object := func(property string) string {
		return `{"type":"object","properties":{"a":` + property + `},"required":["a"]}`
	}
	for _, tc := range []struct {
		name, schema string
		sent         bool
	}{
		{"plain", city, true},
		{"references, choices, lists", `{"type":"object","properties":{"a":{"$ref":"#/$defs/day"},"b":{"anyOf":[{"type":"string","format":"date"},{"type":"null"}]},"c":{"type":"array","items":` + city + `}},"required":["a"],"$defs":{"day":{"type":"string","enum":["mon","tue"]}}}`, true},
		{"a property called minimum", `{"type":"object","properties":{"minimum":{"type":"integer"}},"required":["minimum"]}`, true},
		{"no object at the top", `{"type":"array","items":{"type":"string"}}`, false},
		{"no required field", `{"type":"object","properties":{"city":{"type":"string"}}}`, false},
		{"no required field further in", object(`{"type":"array","items":{"type":"object","properties":{"b":{"type":"string"}}}}`), false},
		{"minimum", object(`{"type":"integer","minimum":1}`), false},
		{"list length", object(`{"type":"array","items":{"type":"string"},"maxItems":3}`), false},
		{"text length", object(`{"type":"string","minLength":1}`), false},
		{"oneOf", object(`{"oneOf":[{"type":"string"}]}`), false},
		{"format", object(`{"type":"string","format":"email"}`), false},
		{"anchored pattern", object(`{"type":"string","pattern":"^a"}`), false},
		{"list of types", object(`{"type":["string","null"]}`), false},
		{"no schema", `null`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &ChatCompletionRequest{ResponseFormat: &ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"name":"a","strict":true,"schema":` + tc.schema + `}`)}}
			got := string(CohereAnswerSchema(req))
			if (got != "") != tc.sent || (tc.sent && got != tc.schema) {
				t.Errorf("schema = %s, want it sent: %v", got, tc.sent)
			}
			if named := len(OmittedParams(RouteCohere, req)) > 0; named == tc.sent {
				t.Errorf("named as left out: %v, sent: %v", named, tc.sent)
			}
			req.Tools = []Tool{{Type: "function", Function: ToolFunction{Name: "f"}}}
			if CohereAnswerSchema(req) != nil || len(OmittedParams(RouteCohere, req)) == 0 {
				t.Error("with tools the schema must be left out and named")
			}
		})
	}
}
