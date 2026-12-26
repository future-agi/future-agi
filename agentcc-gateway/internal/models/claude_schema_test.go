package models

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestClaudeAnswerSchema(t *testing.T) {
	object := func(property string) string {
		return `{"type":"object","properties":{"b":` + property + `,"a":{"type":"string"}},"required":["b","a"],"additionalProperties":false}`
	}
	many := func(n int) string {
		fields := make([]string, n)
		for i := range fields {
			fields[i] = fmt.Sprintf(`"f%d":{"type":"string"}`, i)
		}
		return `{"type":"object","properties":{` + strings.Join(fields, ",") + `},"additionalProperties":false}`
	}
	for _, tc := range []struct{ name, schema, want string }{
		{"closed already, order kept", object(`{"type":"integer"}`), object(`{"type":"integer"}`)},
		{"objects are closed, further in too", `{"type":"object","properties":{"x":{"type":"array","items":{"type":"object","properties":{"y":{"type":"string"}}}}}}`,
			`{"type":"object","properties":{"x":{"type":"array","items":{"type":"object","properties":{"y":{"type":"string"}},"additionalProperties":false}}},"additionalProperties":false}`},
		{"references, choices, formats", `{"type":"object","properties":{"d":{"$ref":"#/$defs/day"},"n":{"anyOf":[{"type":"string","format":"date"},{"type":"null"}]},"l":{"type":["string","null"]}},"$defs":{"day":{"type":"string","enum":["mon"]}},"additionalProperties":false}`,
			`{"type":"object","properties":{"d":{"$ref":"#/$defs/day"},"n":{"anyOf":[{"type":"string","format":"date"},{"type":"null"}]},"l":{"type":["string","null"]}},"$defs":{"day":{"type":"string","enum":["mon"]}},"additionalProperties":false}`},
		{"a property called minimum", object(`{"type":"object","properties":{"minimum":{"type":"integer"}},"required":["minimum"],"additionalProperties":false}`),
			object(`{"type":"object","properties":{"minimum":{"type":"integer"}},"required":["minimum"],"additionalProperties":false}`)},
		{"one item at least", object(`{"type":"array","items":{"type":"string"},"minItems":1}`), object(`{"type":"array","items":{"type":"string"},"minItems":1}`)},
		{"24 optional fields", many(24), many(24)},
		{"25 optional fields", many(25), ""},
		{"a limit on a number", object(`{"type":"integer","minimum":1}`), ""},
		{"a limit on a length", object(`{"type":"string","maxLength":9}`), object(`{"type":"string","maxLength":9}`)},
		{"a pattern", object(`{"type":"string","pattern":"^[0-9]{5}(-\\d+)?$"}`), object(`{"type":"string","pattern":"^[0-9]{5}(-\\d+)?$"}`)},
		{"a pattern that looks ahead", object(`{"type":"string","pattern":"^(?=a)"}`), ""},
		{"a pattern with the edge of a word", object(`{"type":"string","pattern":"\\bword"}`), ""},
		{"a pattern that repeats a group", object(`{"type":"string","pattern":"(a|b)\\1"}`), ""},
		{"a reference with a description", `{"type":"object","properties":{"a":{"allOf":[{"$ref":"#/$defs/x"}],"description":"d"}},"required":["a"],"$defs":{"x":{"type":"string"}},"additionalProperties":false}`,
			`{"type":"object","properties":{"a":{"allOf":[{"$ref":"#/$defs/x"}],"description":"d"}},"required":["a"],"$defs":{"x":{"type":"string"}},"additionalProperties":false}`},
		{"all of two", object(`{"allOf":[{"type":"string"},{"title":"t"}]}`), ""},
		{"two items at least", object(`{"type":"array","items":{"type":"string"},"minItems":2}`), ""},
		{"any fields", object(`{"type":"object","additionalProperties":{"type":"string"}}`), ""},
		{"an object without fields", object(`{"type":"object"}`), ""},
		{"a format of its own", object(`{"type":"string","format":"int64"}`), ""},
		{"a reference elsewhere", object(`{"$ref":"https://example.invalid/a.json"}`), ""},
		{"a reference to nothing", object(`{"$ref":"#/$defs/day"}`), ""},
		{"a definition that uses another one", `{"type":"object","properties":{"a":{"$ref":"#/$defs/x"},"b":{"$ref":"#/$defs/y"}},"$defs":{"x":{"type":"array","items":{"$ref":"#/$defs/y"}},"y":{"type":"string"}},"additionalProperties":false}`,
			`{"type":"object","properties":{"a":{"$ref":"#/$defs/x"},"b":{"$ref":"#/$defs/y"}},"$defs":{"x":{"type":"array","items":{"$ref":"#/$defs/y"}},"y":{"type":"string"}},"additionalProperties":false}`},
		{"a definition that comes back to itself", `{"type":"object","properties":{"a":{"$ref":"#/$defs/x"}},"$defs":{"x":{"type":"array","items":{"$ref":"#/$defs/y"}},"y":{"anyOf":[{"$ref":"#/$defs/x"},{"type":"null"}]}},"additionalProperties":false}`, ""},
		{"choices beside a type", object(`{"type":"string","anyOf":[{"enum":["x"]},{"enum":["y"]}]}`), ""},
		{"choices with a description", object(`{"description":"d","anyOf":[{"type":"string"},{"type":"null"}]}`), object(`{"description":"d","anyOf":[{"type":"string"},{"type":"null"}]}`)},
		{"an enum of objects", object(`{"enum":[{"x":1}]}`), ""},
		{"a constant list", object(`{"const":["x"]}`), ""},
		{"the draft it is written in", `{"$schema":"https://json-schema.org/draft/2020-12/schema",` + many(1)[1:], many(1)},
		{"no schema", `true`, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &ChatCompletionRequest{TranslatedFrom: "google", ResponseFormat: &ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"name":"a","schema":` + tc.schema + `}`)}}
			if got := string(ClaudeAnswerSchema(req)); got != tc.want {
				t.Errorf("got  %s\nwant %s", got, tc.want)
			}
			for _, route := range []ChatRoute{RouteMessages, RouteMiniMax} {
				if named := len(OmittedParams(route, req)) > 0; named != (tc.want == "") {
					t.Errorf("%s: named %v", route, named)
				}
			}
			// A chat client's own schema is the provider's to judge.
			req.TranslatedFrom = ""
			if got := string(ClaudeAnswerSchema(req)); got != tc.schema || len(OmittedParams(RouteMessages, req)) != 0 {
				t.Errorf("a chat client's schema was changed: %s", got)
			}
		})
	}
}

// Bedrock takes half as many optional fields as Anthropic, for every model but
// the Claude models after 5.5, which have no such limit on either.
func TestLimitsOfAnAnswerSchema(t *testing.T) {
	for _, tc := range []struct {
		model  string
		route  ChatRoute
		fields int
		taken  bool
	}{
		{"claude-haiku-4-5", RouteMessages, 24, true},
		{"claude-haiku-4-5", RouteMessages, 25, false},
		{"claude-sonnet-5-6", RouteMessages, 60, true},
		{"us.anthropic.claude-haiku-4-5-20251001-v1:0", RouteBedrock, 12, true},
		{"us.anthropic.claude-haiku-4-5-20251001-v1:0", RouteBedrock, 13, false},
		{"openai.gpt-oss-20b-1:0", RouteBedrock, 13, false},
		{"anthropic.claude-opus-5-6", RouteBedrock, 60, true},
	} {
		fields := make([]string, tc.fields)
		for i := range fields {
			fields[i] = fmt.Sprintf(`"f%d":{"type":"string"}`, i)
		}
		schema := `{"schema":{"type":"object","properties":{` + strings.Join(fields, ",") + `}}}`
		req := &ChatCompletionRequest{Model: tc.model, TranslatedFrom: "google", ResponseFormat: &ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(schema)}}
		if taken := len(OmittedParams(tc.route, req)) == 0; taken != tc.taken {
			t.Errorf("%s over %s, %d fields: taken = %v", tc.model, tc.route, tc.fields, taken)
		}
	}
	length := &ChatCompletionRequest{TranslatedFrom: "google", ResponseFormat: &ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(
		`{"schema":{"type":"object","properties":{"a":{"type":"string","maxLength":9}},"required":["a"]}}`)}}
	if BedrockAnswerSchema(length) != nil {
		t.Error("Bedrock refuses a limit on a text's length")
	}
}
