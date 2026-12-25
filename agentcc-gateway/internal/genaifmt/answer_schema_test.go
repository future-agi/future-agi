package genaifmt

import (
	"strings"
	"testing"
)

func TestAnswerJSONSchema(t *testing.T) {
	for _, tc := range []struct{ name, in, want string }{
		{"JSON Schema stays as it is", `{ "type":"object", "properties":{"b":{"type":["string","null"]},"a":{"$ref":"#/$defs/x"}},"additionalProperties":false}`, `{ "type":"object", "properties":{"b":{"type":["string","null"]},"a":{"$ref":"#/$defs/x"}},"additionalProperties":false}`},
		{"type names, order kept", `{"type":"OBJECT","properties":{"reason":{"type":"STRING"},"answer":{"type":"INTEGER"}},"required":["reason"]}`, `{"type":"object","properties":{"reason":{"type":"string"},"answer":{"type":"integer"}},"required":["reason"]}`},
		{"propertyOrdering", `{"type":"OBJECT","properties":{"a":{"type":"STRING"},"b":{"type":"STRING"},"c":{"type":"STRING"}},"property_ordering":["c","b"]}`, `{"type":"object","properties":{"c":{"type":"string"},"b":{"type":"string"},"a":{"type":"string"}}}`},
		{"nullable", `{"type":"STRING","nullable":true,"description":"d"}`, `{"anyOf":[{"type":"string","description":"d"},{"type":"null"}]}`},
		{"not nullable", `{"type":"string","nullable":false}`, `{"type":"string"}`},
		{"limits as text", `{"type":"ARRAY","items":{"type":"NUMBER","minimum":0.5},"min_items":"2","maxItems":3}`, `{"type":"array","items":{"type":"number","minimum":0.5},"minItems":2,"maxItems":3}`},
		{"choices", `{"anyOf":[{"type":"STRING","format":"enum","enum":["A","B"]},{"type":"INTEGER","enum":["1","2"]}]}`, `{"anyOf":[{"type":"string","enum":["A","B"]},{"type":"integer","enum":[1,2]}]}`},
		{"unset fields", `{"type":"STRING","title":null,"example":"x","default":null}`, `{"type":"string","examples":["x"],"default":null}`},
		{"names of properties are not touched", `{"type":"OBJECT","properties":{"type":{"type":"STRING"},"nullable":{"type":"BOOLEAN"},"min_items":{"type":"STRING"}}}`, `{"type":"object","properties":{"type":{"type":"string"},"nullable":{"type":"boolean"},"min_items":{"type":"string"}}}`},
		{"no schema", `"x"`, `"x"`},
		{"broken", `{"type":`, `{"type":`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := string(AnswerJSONSchema([]byte(tc.in))); got != tc.want {
				t.Errorf("got  %s\nwant %s", got, tc.want)
			}
		})
	}
	deep := strings.Repeat(`{"type":"ARRAY","items":`, 5000) + `{"type":"STRING"}` + strings.Repeat(`}`, 5000)
	if got := string(AnswerJSONSchema([]byte(deep))); got != deep {
		t.Error("a schema that is nested too deep must be handed on as it is")
	}
	if FitsResponseSchema([]byte(deep)) {
		t.Error("a schema that is nested too deep does not fit")
	}
}

func TestFitsResponseSchema(t *testing.T) {
	for schema, want := range map[string]bool{
		`{"type":"object","properties":{"a":{"type":"string","enum":["x"]},"b":{"type":"array","items":{"type":"integer"}}},"required":["a"]}`: true,
		`{"type":"OBJECT","properties":{"a":{"type":"STRING","nullable":true}},"propertyOrdering":["a"]}`:                                      true,
		`{"type":"object","properties":{"additionalProperties":{"type":"string"}}}`:                                                            true,
		`{"type":"object","properties":{"a":{"type":"string"}},"additionalProperties":false}`:                                                  false,
		`{"type":"object","properties":{"a":{"type":["string","null"]}}}`:                                                                      false,
		`{"type":"object","properties":{"a":{"$ref":"#/$defs/a"}},"$defs":{"a":{"type":"string"}}}`:                                            false,
		`{"type":"object","properties":{"a":{"type":"string","const":"x"}}}`:                                                                   false,
		`{"type":"object","properties":{"a":{"type":"integer","enum":[1,2]}}}`:                                                                 false,
		`{"type":"object","properties":{"a":{"type":"string","enum":["x",null]}}}`:                                                             false,
		`{"type":"object"}`: false,
		`{"type":"array"}`:  false,
		`{"type":"array","items":{"oneOf":[{"type":"null"}]}}`: false,
		`true`: false,
	} {
		if got := FitsResponseSchema([]byte(schema)); got != want {
			t.Errorf("%s: %v, want %v", schema, got, want)
		}
	}
}
