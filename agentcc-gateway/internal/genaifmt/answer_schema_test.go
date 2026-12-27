package genaifmt

import (
	"encoding/json"
	"runtime"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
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
	if !FitsResponseSchema([]byte(deep)) {
		t.Error("a schema that is nested too deep stays in the field that it always had")
	}
}

// The text is read once: memory grows with its length, not with its depth, and
// what no provider would take is not read at all.
func TestReadingASchemaTakesLittleMemory(t *testing.T) {
	nested := func(levels, size int) json.RawMessage {
		return json.RawMessage(strings.Repeat(`{"type":"OBJECT","properties":{"a":`, levels) + `{"type":"STRING","description":"` + strings.Repeat("x", size) + `"}` + strings.Repeat(`}}`, levels))
	}
	for _, tc := range []struct {
		name         string
		levels, size int
		most         uint64
	}{
		{"30 levels, 1 MB", 30, 1<<20 - 4096, 24 << 20},
		{"30 levels, 5 MB", 30, 5 << 20, 1 << 20},
		{"99 levels, 5 MB", 99, 5 << 20, 1 << 20},
		{"9000 levels", 9000, 10, 8 << 20},
	} {
		schema := nested(tc.levels, tc.size)
		request := &models.ChatCompletionRequest{TranslatedFrom: "google", ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: schema}}
		for name, read := range map[string]func(){
			"JSON Schema": func() { AnswerJSONSchema(schema) }, "fits": func() { FitsResponseSchema(schema) },
			"Claude": func() { models.ClaudeAnswerSchema(request) }, "Cohere": func() { models.CohereAnswerSchema(request) },
		} {
			most := tc.most
			if name == "Claude" || name == "Cohere" {
				most += 3 * uint64(len(schema)) // the schema is taken out of its wrapper
			}
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			read()
			runtime.ReadMemStats(&after)
			if used := after.TotalAlloc - before.TotalAlloc; used > most {
				t.Errorf("%s, %s: %d kB for a schema of %d kB", tc.name, name, used>>10, len(schema)>>10)
			}
		}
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
