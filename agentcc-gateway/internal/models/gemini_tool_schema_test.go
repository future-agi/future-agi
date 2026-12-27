package models

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"
)

// What a function's schema says reaches Gemini in words that it takes, and the rest is
// told. The earlier form is what the gateway always sent.
func TestGeminiToolSchema(t *testing.T) {
	object := func(properties string) string { return `{"type":"object","properties":{` + properties + `}}` }
	const defs = `,"$defs":{"day":{"type":"string","enum":["mon","tue"],"description":"a day"},"tree":{"type":"object","properties":{"kids":{"type":"array","items":{"$ref":"#/$defs/tree"}}}}}}`
	const day = `"$defs":{"day":{"description":"a day","enum":["mon","tue"],"type":"string"}},`
	with := func(properties string) string { return strings.TrimSuffix(object(properties), "}") + defs }
	for _, tc := range []struct {
		name, schema, sent, before string
		missing                    bool
	}{
		{"nothing to change", object(`"a":{"type":"string"}`), object(`"a":{"type":"string"}`), object(`"a":{"type":"string"}`), false},
		{"closed, with a draft and a default", `{"$schema":"s","type":"object","additionalProperties":false,"properties":{"a":{"type":"string","default":"x"}}}`,
			`{"properties":{"a":{"type":"string"}},"type":"object"}`, `{"properties":{"a":{"type":"string"}},"type":"object"}`, false},
		{"a reference", with(`"a":{"$ref":"#/$defs/day","description":"when"}`),
			`{` + day + `"properties":{"a":{"anyOf":[{"$ref":"#/$defs/day"}],"description":"when"}},"type":"object"}`, `{"properties":{"a":{"description":"when"}},"type":"object"}`, false},
		{"one that Pydantic writes", with(`"a":{"allOf":[{"$ref":"#/$defs/day"}],"default":"mon"}`),
			`{` + day + `"properties":{"a":{"$ref":"#/$defs/day"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, false},
		{"one that leads back", with(`"a":{"$ref":"#/$defs/tree"}`),
			`{"$defs":{"tree":{"properties":{"kids":{"items":{"$ref":"#/$defs/tree"},"type":"array"}},"type":"object"}},"properties":{"a":{"$ref":"#/$defs/tree"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, false},
		{"the folder of older drafts", `{"type":"object","properties":{"a":{"$ref":"#/definitions/a~1b"}},"definitions":{"a/b":{"const":"x","description":"~","anyOf":[{"$ref":"#/definitions/c~0d"}]},"c~d":{"type":"string"},"unused":{"type":"string"}}}`,
			`{"$defs":{"a/b":{"anyOf":[{"$ref":"#/$defs/c~0d"}],"description":"~","enum":["x"],"type":"string"},"c~d":{"type":"string"}},"properties":{"a":{"$ref":"#/$defs/a~1b"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, false},
		{"the whole schema is a reference", `{"$ref":"#/definitions/args","definitions":{"args":{"type":"object","properties":{"a":{"$ref":"#/definitions/id"}}},"id":{"type":"string"}}}`,
			`{"$defs":{"id":{"type":"string"}},"properties":{"a":{"$ref":"#/$defs/id"}},"type":"object"}`, `{}`, false},
		{"the whole schema is an allOf of a reference", `{"allOf":[{"$ref":"#/$defs/P"}],"$defs":{"P":{"type":"object","properties":{"a":{"type":"string"}}}}}`,
			`{"properties":{"a":{"type":"string"}},"type":"object"}`, `{}`, false},
		{"the whole schema leads back to itself", `{"$ref":"#/$defs/A","$defs":{"A":{"$ref":"#/$defs/B","title":"x"},"B":{"$ref":"#/$defs/A"}}}`, `{"title":"x"}`, `{}`, true},
		{"a tuple alone", `{"type":"object","properties":{"a":{"type":"array","items":{},"prefixItems":[{"$ref":"#/$defs/p"}]}},"$defs":{"p":{"type":"string"}}}`,
			`{"$defs":{"p":{"type":"string"}},"properties":{"a":{"items":{},"prefixItems":[{"$ref":"#/$defs/p"}],"type":"array"}},"type":"object"}`,
			`{"properties":{"a":{"items":{},"prefixItems":[{"$ref":"#/$defs/p"}],"type":"array"}},"type":"object"}`, false},
		{"a tuple that says what an argument is", `{"type":"object","properties":{"a":{"type":"array","prefixItems":[{"const":"q"},{"type":["string","null"]}],"items":false}}}`,
			`{"properties":{"a":{"items":false,"prefixItems":[{"enum":["q"],"type":"string"},{"type":["string","null"]}],"type":"array"}},"type":"object"}`,
			`{"type":"object","properties":{"a":{"type":"array","prefixItems":[{"const":"q"},{"type":["string","null"]}],"items":false}}}`, false},
		{"one name in both folders, and a place in the middle", `{"type":"object","properties":{"a":{"$ref":"#/$defs/x"},"b":{"$ref":"#/$defs/x/properties/y"}},"$defs":{"x":{"type":"string"}},"definitions":{"x":{"type":"number"}}}`,
			`{"properties":{"a":{},"b":{}},"type":"object"}`, `{"properties":{"a":{},"b":{}},"type":"object"}`, true},
		{"a name that only the other folder has, and an anyOf beside a reference", `{"type":"object","properties":{"a":{"$ref":"#/$defs/x"},"b":{"$ref":"#/definitions/x"},"c":{"$ref":"#/definitions/x","anyOf":[{"type":"string"}]}},"definitions":{"x":{"type":"number"}}}`,
			`{"$defs":{"x":{"type":"number"}},"properties":{"a":{},"b":{"$ref":"#/$defs/x"},"c":{"anyOf":[{"type":"string"}]}},"type":"object"}`, `{"properties":{"a":{},"b":{},"c":{"anyOf":[{"type":"string"}]}},"type":"object"}`, true},
		{"a definition that says more than Gemini takes", `{"type":"object","properties":{"a":{"$ref":"#/$defs/x"}},"$defs":{"x":{"type":"string","not":{"const":"y"}}}}`,
			`{"$defs":{"x":{"type":"string"}},"properties":{"a":{"$ref":"#/$defs/x"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, true},
		{"a name in percent signs", `{"type":"object","properties":{"a":{"$ref":"#/$defs/Foo%5Bint%5D"}},"$defs":{"Foo[int]":{"type":"string"}}}`,
			`{"$defs":{"Foo[int]":{"type":"string"}},"properties":{"a":{"$ref":"#/$defs/Foo[int]"}},"type":"object"}`, `{"properties":{"a":{}},"type":"object"}`, false},
		{"arguments beside an allOf", `{"type":"object","allOf":[{"type":"object","properties":{"a":{"type":"string"}},"required":["a"],"description":"inner"}],"properties":{"b":{"type":"string"}},"required":["b","a"],"description":"outer"}`,
			`{"description":"outer","properties":{"a":{"type":"string"},"b":{"type":"string"}},"required":["a","b"],"type":"object"}`, `{"description":"outer","properties":{"b":{"type":"string"}},"required":["b","a"],"type":"object"}`, false},
		{"two things about one argument", `{"type":"object","allOf":[{"properties":{"a":{"type":"string"}}}],"properties":{"a":{"type":"number"}}}`,
			`{"properties":{"a":{"type":"number"}},"type":"object"}`, `{"properties":{"a":{"type":"number"}},"type":"object"}`, true},
		{"arguments beside a reference", `{"type":"object","properties":{"x":{"$ref":"#/$defs/p","properties":{"b":{"type":"string"}}}},"$defs":{"p":{"type":"object","properties":{"a":{"type":"string"}},"required":["a"]}}}`,
			`{"$defs":{"p":{"properties":{"a":{"type":"string"}},"required":["a"],"type":"object"}},"properties":{"x":{"anyOf":[{"$ref":"#/$defs/p"}],"properties":{"b":{"type":"string"}}}},"type":"object"}`, `{"properties":{"x":{"properties":{"b":{"type":"string"}}}},"type":"object"}`, false},
		{"a list that may be null", object(`"a":{"type":["array","null"]},"b":{"type":["null","array"],"items":{"type":"string"}}`),
			`{"properties":{"a":{"items":{},"type":["array","null"]},"b":{"items":{"type":"string"},"type":["null","array"]}},"type":"object"}`, `{"properties":{"a":{"items":{},"type":"array"},"b":{"items":{"type":"string"},"type":"array"}},"type":"object"}`, false},
		{"a reference in a tuple", `{"type":"object","properties":{"a":{"type":"array","items":{},"prefixItems":[{"$ref":"#/$defs/p"},{"$ref":"#/$defs/q"}]},"b":{"const":"x"}},"$defs":{"p":{"const":"q"}}}`,
			`{"$defs":{"p":{"enum":["q"],"type":"string"}},"properties":{"a":{"items":{},"prefixItems":[{"$ref":"#/$defs/p"},{}],"type":"array"},"b":{"enum":["x"],"type":"string"}},"type":"object"}`, `{"properties":{"a":{"items":{},"prefixItems":[{"$ref":"#/$defs/p"},{"$ref":"#/$defs/q"}],"type":"array"},"b":{}},"type":"object"}`, true},
		{"one that leads nowhere", with(`"a":{"$ref":"#/$defs/night"},"b":{"$ref":"https://example.invalid/a.json"}`),
			`{"properties":{"a":{},"b":{}},"type":"object"}`, `{"properties":{"a":{},"b":{}},"type":"object"}`, true},
		{"const", object(`"a":{"const":"x"},"b":{"const":7}`), `{"properties":{"a":{"enum":["x"],"type":"string"},"b":{}},"type":"object"}`, `{"properties":{"a":{},"b":{}},"type":"object"}`, true},
		{"null", object(`"a":{"type":["string","null"]},"b":{"type":["null","integer"],"exclusiveMinimum":0}`),
			`{"properties":{"a":{"type":["string","null"]},"b":{"minimum":1,"type":["null","integer"]}},"type":"object"}`, `{"properties":{"a":{"type":"string"},"b":{"type":"integer"}},"type":"object"}`, false},
		{"several types", object(`"a":{"type":["string","integer"]}`), `{"properties":{"a":{"type":"string"}},"type":"object"}`, `{"properties":{"a":{"type":"string"}},"type":"object"}`, true},
		{"limits that are excluded", object(`"a":{"type":"integer","exclusiveMinimum":0,"exclusiveMaximum":10},"b":{"type":"number","exclusiveMinimum":0}`),
			`{"properties":{"a":{"maximum":9,"minimum":1,"type":"integer"},"b":{"type":"number"}},"type":"object"}`, `{"properties":{"a":{"type":"integer"},"b":{"type":"number"}},"type":"object"}`, true},
		{"argument names that are keywords", with(`"const":{"$ref":"#/$defs/day"},"default":{"type":"string"}`),
			`{` + day + `"properties":{"const":{"$ref":"#/$defs/day"},"default":{"type":"string"}},"type":"object"}`, `{"properties":{"const":{},"default":{"type":"string"}},"type":"object"}`, false},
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

// What is used at many places goes out once, also when its parts use each other.
func TestAGeminiToolSchemaKeepsItsLength(t *testing.T) {
	var places, chain strings.Builder
	for i := range 100 {
		fmt.Fprintf(&places, `,"p%d":{"$ref":"#/$defs/address"}`, i)
	}
	for i := range 40 {
		fmt.Fprintf(&chain, `"d%d":{"type":"object","properties":{"l":{"$ref":"#/$defs/d%d"},"r":{"$ref":"#/$defs/d%d"}}},`, i, i+1, i+1)
	}
	for name, schema := range map[string]string{
		"1,000 characters at 100 places":     `{"type":"object","properties":{` + places.String()[1:] + `},"$defs":{"address":{"type":"string","description":"` + strings.Repeat("a", 1_000) + `"}}}`,
		"40 definitions, each with the next": `{"type":"object","properties":{"a":{"$ref":"#/$defs/d0"}},"$defs":{` + chain.String() + `"d40":{"type":"string"}}}`,
	} {
		sent, missing := GeminiToolSchema(json.RawMessage(schema), false)
		if len(sent) != len(schema) || missing {
			t.Errorf("%s: %d characters are sent for %d, missing %t", name, len(sent), len(schema), missing)
		}
	}
}

// Where the words for Gemini are longer than the client's, a hold counts what is sent.
func TestALongerToolSchemaIsCounted(t *testing.T) {
	short, grows := json.RawMessage(`{"type":"object","properties":{"a":{"type":"string"}}}`), json.RawMessage(`{"type":"object","properties":{"a":{"const":"x"}}}`)
	sent, _ := GeminiToolSchema(grows, false)
	if len(sent) <= len(grows) {
		t.Fatalf("%d characters are sent for %d", len(sent), len(grows))
	}
	for _, asBefore := range []bool{false, true} {
		req := &ChatCompletionRequest{ToolsAsBefore: asBefore, Tools: []Tool{{Type: "function", Function: ToolFunction{Name: "f", Parameters: short}}, {Type: "function", Function: ToolFunction{Name: "g", Parameters: grows}}}}
		want := map[bool]json.RawMessage{false: sent, true: grows}[asBefore]
		tools := WithGeminiToolSchemas(req).Tools
		if string(tools[0].Function.Parameters) != string(short) || string(tools[1].Function.Parameters) != string(want) || string(req.Tools[1].Function.Parameters) != string(grows) {
			t.Errorf("as before %t: counted %s and %s, the request has %s", asBefore, tools[0].Function.Parameters, tools[1].Function.Parameters, req.Tools[1].Function.Parameters)
		}
	}
}

// The time that a schema takes grows with its length and not faster, whoever wrote it. Each
// takes less than a second, on a busy machine a few; with the square of the length it would
// be many minutes.
func TestALongToolSchemaTakesLittleTime(t *testing.T) {
	const many = 20_000
	var row, chain, one, two strings.Builder
	for i := range many {
		fmt.Fprintf(&row, `"d%d":{"$ref":"#/$defs/d%d","k%d":1},`, i, i+1, i)
		fmt.Fprintf(&chain, `"d%d":{"allOf":[{"$ref":"#/$defs/d%d"}],"description":"x"},`, i, i+1)
		fmt.Fprintf(&one, `,"a%d"`, i)
		fmt.Fprintf(&two, `,"b%d"`, i)
	}
	for name, schema := range map[string]string{
		"a row at the root":    `{"$ref":"#/$defs/d0","type":"object","$defs":{` + row.String() + fmt.Sprintf(`"d%d":{"type":"object"}}}`, many),
		"a row in an argument": `{"type":"object","properties":{"a":{"$ref":"#/$defs/d0"}},"$defs":{` + chain.String() + fmt.Sprintf(`"d%d":{"type":"object"}}}`, many),
		"tuples in tuples":     strings.Repeat(`{"type":"array","items":{},"prefixItems":[`, 4_000) + `{"type":"object","properties":{"a":{"const":"` + strings.Repeat("x", 500_000) + `"}}}` + strings.Repeat(`]}`, 4_000),
		"what both require":    `{"type":"object","allOf":[{"required":[` + one.String()[1:] + `]}],"required":[` + two.String()[1:] + one.String() + `]}`,
	} {
		start := time.Now()
		if sent, _ := GeminiToolSchema(json.RawMessage(schema), false); len(sent) == 0 || time.Since(start) > time.Minute {
			t.Errorf("%s: %d characters after %s", name, len(sent), time.Since(start))
		}
	}
}

func BenchmarkGeminiToolSchema(b *testing.B) {
	raw := json.RawMessage(`{"type":"object","properties":{"day":{"$ref":"#/$defs/day","description":"when"},"who":{"type":["string","null"]},"note":{"type":"string","description":"` + strings.Repeat("a word ", 60) + `"}},"$defs":{"day":{"type":"string","enum":["mon","tue","wed"]}},"additionalProperties":false,"required":["day"]}`)
	for b.Loop() {
		GeminiToolSchema(raw, false)
	}
}
