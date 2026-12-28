package guardrails

import (
	"context"
	"encoding/json"
	"maps"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Position decides what a string of a schema is, not its key: a property can be
// called "description" or "enum", and a default can hold a "description".
func TestRewriteSchema_PositionDecidesWhatADescriptionIs(t *testing.T) {
	for _, tc := range []struct{ name, schema, want string }{
		{"the schema's own", `{"type":"object","description":"X"}`, `{"type":"object","description":"[X]"}`},
		{"a property's", `{"properties":{"a":{"description":"X"}}}`, `{"properties":{"a":{"description":"[X]"}}}`},
		{"a property called description", `{"properties":{"description":{"type":"X","description":"X"}}}`, `{"properties":{"description":{"type":"X","description":"[X]"}}}`},
		{"a property called enum", `{"properties":{"enum":{"description":"X"}}}`, `{"properties":{"enum":{"description":"[X]"}}}`},
		{"a property called properties", `{"properties":{"properties":{"description":"X"}}}`, `{"properties":{"properties":{"description":"[X]"}}}`},
		{"items, a list of schemas and shared ones", `{"items":{"description":"X"},"anyOf":[{"description":"X"}],"$defs":{"d":{"description":"X"}}}`,
			`{"items":{"description":"[X]"},"anyOf":[{"description":"[X]"}],"$defs":{"d":{"description":"[X]"}}}`},
		{"in a default", `{"default":{"description":"X"}}`, ""},
		{"in an example", `{"examples":[{"description":"X"}]}`, ""},
		{"in a const, an enum", `{"const":{"properties":{"a":{"description":"X"}}},"enum":[{"description":"X"}]}`, ""},
		{"in a field the gateway does not know", `{"x-ui":{"description":"X"}}`, ""},
		{"a description that is not a string", `{"description":{"description":"X"}}`, ""},
		{"a list of properties", `{"properties":[{"description":"X"}]}`, ""},
		{"every other byte stays", "{ \"a\" : 1.50,\n\"b\":\"\\u003c<\\/\", \"description\" :\"\\u0058\" , \"c\":[true,null,-1e3] }", "{ \"a\" : 1.50,\n\"b\":\"\\u003c<\\/\", \"description\" :\"[X]\" , \"c\":[true,null,-1e3] }"},
		{"not JSON", `{"description":"X"`, `{"description":"[X]"`},
		{"not JSON, a bracket too many", `}{"description":"X"}`, ""},
		{"nothing", ``, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, changed := RewriteSchema(json.RawMessage(tc.schema), func(text string, _ SchemaPlace) string {
				return strings.ReplaceAll(text, "X", "[X]")
			})
			want := tc.want
			if want == "" {
				want = tc.schema
			}
			if string(got) != want || changed != (want != tc.schema) {
				t.Errorf("got %s (changed %v), want %s", got, changed, want)
			}
		})
	}
}

// A schema nested deeper than the checks read a tool call's arguments is read.
func TestRewriteSchema_Deep(t *testing.T) {
	const depth = 100
	schema := strings.Repeat(`{"items":`, depth) + `{"description":"X"}` + strings.Repeat(`}`, depth)
	got, changed := RewriteSchema(json.RawMessage(schema), func(string, SchemaPlace) string { return "Y" })
	if want := strings.Replace(schema, "X", "Y", 1); !changed || string(got) != want {
		t.Errorf("got %s", got)
	}
}

func TestRewriteSchema_NamesThePlaceOfEachString(t *testing.T) {
	const schema = `{"type":"object","required":["r"],"properties":{"p":{"enum":["e",1],"const":"c","default":{"dk":"dv"},"examples":["x"],"title":"t"}}}`
	got := map[string]SchemaPlace{}
	RewriteSchema(json.RawMessage(schema), func(text string, at SchemaPlace) string { got[text] = at; return text })
	for text, want := range map[string]SchemaPlace{"p": SchemaName, "e": SchemaEnum, "c": SchemaConst, "dk": SchemaDefault, "dv": SchemaDefault, "x": SchemaExamples, "t": SchemaOther, "r": SchemaOther, "required": SchemaOther} {
		if got[text] != want {
			t.Errorf("%q is at %q, want %q", text, got[text], want)
		}
	}
	got = map[string]SchemaPlace{}
	RewriteResponseSchema(json.RawMessage(`{"name":"n","description":"d","strict":true,"schema":{"description":"sd","properties":{"p":{}}}}`),
		func(text string, at SchemaPlace) string { got[text] = at; return text })
	for text, want := range map[string]SchemaPlace{"n": SchemaName, "d": SchemaDescription, "sd": SchemaDescription, "p": SchemaName} {
		if got[text] != want {
			t.Errorf("response schema: %q is at %q, want %q", text, got[text], want)
		}
	}
}

// Only the descriptions a check rewrote in its copy go into the request: the
// bytes beside them stay, and so do the list and the format that a check which
// outlived its timeout may still read.
func TestPublishDescriptions_KeepsEveryOtherByte(t *testing.T) {
	params := json.RawMessage(`{ "type":"object", "properties":{"a":{"description":"one <b>","enum":["<X>"]}, "b":{"description":"X"}} }`)
	format := json.RawMessage(`{ "name":"n", "schema":{"description":"X", "enum":["<X>"]} }`)
	raw := json.RawMessage(`{ "type":"web_search", "function":{"name":"g","description":"X"} }`)
	req := &models.ChatCompletionRequest{
		Tools: []models.Tool{
			{Type: "function", Function: models.ToolFunction{Name: "f", Description: "X", Parameters: params}},
			{Type: "web_search", Raw: raw},
		},
		ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: format},
	}
	oldTools, oldFormat := req.Tools, req.ResponseFormat
	owned, err := req.Clone()
	if err != nil {
		t.Fatal(err)
	}
	before := definitionsOf(owned)
	if before.rewrittenIn(owned) {
		t.Fatal("a copy no check wrote counts as rewritten")
	}
	mask := func(text string, _ SchemaPlace) string { return strings.ReplaceAll(text, "X", "***") }
	owned.Tools[0].Function.Description = "***"
	owned.Tools[0].Function.Parameters, _ = RewriteSchema(owned.Tools[0].Function.Parameters, mask)
	owned.ResponseFormat.JSONSchema, _ = RewriteResponseSchema(owned.ResponseFormat.JSONSchema, mask)
	if !before.rewrittenIn(owned) {
		t.Fatal("a rewritten description does not count")
	}
	publishDescriptions(req, owned, before)

	fn := req.Tools[0].Function
	if want := strings.Replace(string(params), `"b":{"description":"X"`, `"b":{"description":"***"`, 1); fn.Description != "***" || string(fn.Parameters) != want {
		t.Errorf("tool: %q, %s\nwant %s", fn.Description, fn.Parameters, want)
	}
	if want := strings.Replace(string(format), `"description":"X"`, `"description":"***"`, 1); string(req.ResponseFormat.JSONSchema) != want {
		t.Errorf("response schema: %s\nwant %s", req.ResponseFormat.JSONSchema, want)
	}
	if string(req.Tools[1].Raw) != string(raw) {
		t.Errorf("another tool's bytes: %s", req.Tools[1].Raw)
	}
	if oldTools[0].Function.Description != "X" || !reflect.DeepEqual(oldTools[0].Function.Parameters, params) || string(oldFormat.JSONSchema) != string(format) {
		t.Error("the list or the format that a late check reads was written")
	}
}

// Of a rewritten description only the words around the difference are counted, and
// the count is the same as for all of its words.
func TestChangedDescriptions_CountsLikeTheWholeTexts(t *testing.T) {
	long := strings.Repeat("the state of an order, ", 1000)
	for _, text := range []string{
		"KEY", "use KEY", "KEY now", "use KEY now", "useKEY now", "use KEYnow", "KEY KEY", "a KEY b KEY c", "say \u00abKEY\u00bb", "\u00e9KEY\u00e8",
		"\u3002KEY\u3001 KEY", "x-KEY-x", `use {"a":"KEY"}`, `{"a":"KEY","b":"KEY too"}`, `["KEY"]`, long + "KEY", "KEY " + long, long + "KEY " + long,
	} {
		for _, mask := range []string{"***", "", "[REDACTED:key]", "KE", "EY"} {
			masked := strings.ReplaceAll(text, "KEY", mask)
			schema := func(text string) json.RawMessage {
				raw, _ := json.Marshal(map[string]any{"description": text, "enum": []string{long}, "title": "an order"})
				return raw
			}
			before, after := changedDescriptions([]models.ToolFunction{{Description: "same"}, {Description: text, Parameters: schema(text)}},
				[]models.ToolFunction{{Description: "same"}, {Description: masked, Parameters: schema(masked)}})
			got, err := removedWords(context.Background(), before, after)
			want, _ := removedWords(context.Background(), []string{text, text}, []string{masked, masked})
			for _, counts := range []map[string]int{got, want} {
				maps.DeleteFunc(counts, func(_ string, n int) bool { return n == 0 })
			}
			if err != nil || !maps.Equal(got, want) {
				t.Errorf("%.40q with %q: %v (%v), want %v", text, mask, got, err, want)
			}
			if size := len(strings.Join(append(before, after...), "")); size > 400 {
				t.Errorf("%.40q with %q: %d bytes are counted", text, mask, size)
			}
		}
	}
}
