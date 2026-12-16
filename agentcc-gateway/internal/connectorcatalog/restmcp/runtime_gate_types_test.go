package restmcp

import (
	"encoding/json"
	"strings"
	"testing"
)

// TestValidatorRefusesUnknownTypeNamesAtCompile: a type name JSON Schema does
// not define would leave the value's type unchecked, so a tool that uses one
// is not served. The refusal says where, and does not repeat the name.
func TestValidatorRefusesUnknownTypeNamesAtCompile(t *testing.T) {
	for _, c := range []struct{ schema, where string }{
		{`{"type":"object","x-origin":"https://api.example.test","properties":{"body":{"type":"object","properties":{"f":{"type":"strng7c1e"}}}}}`,
			"/properties/body/properties/f"},
		{`{"type":"object","x-origin":"https://api.example.test","properties":{"body":{"type":"object","properties":{"f":{"type":["string","fyle7c1e"]}}}}}`,
			"/properties/body/properties/f"},
		{`{"type":"object","x-origin":"https://api.example.test","properties":{"body":{"type":"objekt7c1e"}}}`,
			"/properties/body"},
		{`{"type":"object","x-origin":"https://api.example.test","properties":{"body":{"type":"object","items":{"type":"array"},"properties":{"f":{"anyOf":[{"type":"string"},{"type":"dait7c1e"}]}}}}}`,
			"/properties/body/properties/f/anyOf/1"},
		{`{"type":"object","x-origin":"https://api.example.test","properties":{"limit":{"type":"int7c1e"}}}`,
			"limit"},
	} {
		_, err := parseInputSchema(json.RawMessage(c.schema))
		if err == nil {
			t.Errorf("a schema with an unknown type name compiled: %s", c.schema)
			continue
		}
		if !strings.Contains(err.Error(), c.where) {
			t.Errorf("refusal %q does not say where (%s)", err, c.where)
		}
		if strings.Contains(err.Error(), "7c1e") {
			t.Errorf("refusal %q repeats the type name", err)
		}
	}
	// Every type JSON Schema defines still compiles, alone and in a list.
	ok := `{"type":"object","x-origin":"https://api.example.test","properties":{"n":{"type":["integer","null"]},"body":{"type":"object","properties":{
	  "a":{"type":"null"},"b":{"type":"boolean"},"c":{"type":"object"},"d":{"type":"array"},"e":{"type":"number"},"f":{"type":"string"},
	  "g":{"type":"integer"},"h":{"type":["string","null"]}}}}}`
	if _, err := parseInputSchema(json.RawMessage(ok)); err != nil {
		t.Errorf("the defined types are refused: %v", err)
	}
}
