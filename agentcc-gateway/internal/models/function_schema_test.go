package models

import (
	"encoding/json"
	"testing"
)

func TestAFunctionWithoutParametersHasASchema(t *testing.T) {
	const none, strictNone = `{"type":"object","properties":{}}`, `{"type":"object","properties":{},"additionalProperties":false}`
	yes, no := true, false
	for given, want := range map[string]string{
		"": none, "null": none, " null ": none, "{}": none, " { \n } ": none,
		`{"type":"object"}`:                      `{"type":"object"}`,
		none:                                     none,
		`{"properties":{"a":{"type":"string"}}}`: `{"properties":{"a":{"type":"string"}}}`, // no type is made up
		`{"type":"object","properties":{"a":{}}}`: `{"type":"object","properties":{"a":{}}}`,
		`{"":1}`: `{"":1}`,
		`true`:   `true`,
		`[]`:     `[]`,
		`"{}"`:   `"{}"`,
	} {
		for _, strict := range []*bool{nil, &no} {
			if got := string(FunctionSchema(json.RawMessage(given), strict)); got != want {
				t.Errorf("%q: the schema is %s, want %s", given, got, want)
			}
		}
		if want == none && given != none {
			want = strictNone
		}
		if got := string(FunctionSchema(json.RawMessage(given), &yes)); got != want {
			t.Errorf("%q, strict: the schema is %s, want %s", given, got, want)
		}
	}
	if got := string(FunctionSchema(nil, nil)); got != none {
		t.Errorf("nothing: the schema is %s", got)
	}
}
