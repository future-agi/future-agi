package anthropic

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

// Only a function of the caller without a schema changes in a body that is passed on, and
// a body without one goes on as the same bytes, whatever stands in it.
func TestAPassedOnFunctionWithoutASchemaGetsOne(t *testing.T) {
	const whole = `{"name":"b", "input_schema": {"type":"object","properties":{"a":{"type":"string"}}}}`
	const given = `"input_schema":{"type":"object","properties":{}}`
	body := func(tools string) string {
		return `{ "model":"m",  "messages":[{"role":"user","content":"\"tools\" <b> \u00e9 {"}], "tools" : ` + tools + ` ,"max_tokens":1.0e1}`
	}
	for tools, want := range map[string]string{
		`[{"name":"a"}]`:                                    `[{` + given + `,"name":"a"}]`,
		`[{"name":"a","input_schema":null}]`:                `[{` + given + `,"name":"a"}]`,
		`[{"name":"a","input_schema": { } }]`:               `[{` + given + `,"name":"a"}]`,
		`[{"type":"custom","name":"a"}]`:                    `[{` + given + `,"name":"a","type":"custom"}]`,
		`[{"name":"a","strict":true}]`:                      `[{"input_schema":{"type":"object","properties":{},"additionalProperties":false},"name":"a","strict":true}]`,
		`[ ` + whole + ` , {"name":"a"} , ` + whole + ` ]`:  `[ ` + whole + ` , {` + given + `,"name":"a"} , ` + whole + ` ]`,
		`[{"name":"a"}, {"name":"c","input_schema":null} ]`: `[{` + given + `,"name":"a"}, {` + given + `,"name":"c"} ]`,
		// These stay.
		`[` + whole + `]`: "", `[]`: "", `null`: "", `{}`: "", `["a"]`: "", `[null]`: "", `[{}`: "",
		`[{"type":"web_search_20250305","name":"web_search","max_uses":3}]`:        "",
		"[{\"typ\\u0065\":\"web_search_20250305\",\"name\":\"web_search\"}]":       "",
		`[{"type":"mcp_toolset","mcp_server_name":"x"}]`:                           "",
		`[{"type":"bash_20250124","name":"bash"}, {"type":null,"name":"a"}]`:       "",
		`[{"name":"a","input_schema":{"properties":{"a":{"type":"string"}}}}]`:     "",
		`[{"name":"a","input_schema":{"type":"object"}}]`:                          "",
		`[{"name":"a","input_schema":true},{"name":"b","input_schema":[ ]}]`:       "",
		`[{"type":"function","function":{"name":"a"}},{"type":"","name":"empty"}]`: "",
	} {
		if want == "" {
			want = tools
		}
		if got := string(withToolSchemas([]byte(body(tools)))); got != body(want) {
			t.Errorf("%s:\n got %s\nwant %s", tools, got, body(want))
		}
	}
	for _, same := range []string{``, `{}`, `[]`, `null`, `"tools"`, `{"tools"`, `{"a":{"tools":[{"name":"a"}]}}`, `{"messages":[{"tools":[{"name":"a"}]}],"model":"m"}`, `{"a":1,"tools":[{"name":"a"}`, `{"a":,"tools":[{"name":"a"}]}`} {
		if got := string(withToolSchemas([]byte(same))); got != same {
			t.Errorf("%s became %s", same, got)
		}
	}
}

// The walk over a body finds the members that the decoder finds, for any object.
func FuzzEachMember(f *testing.F) {
	for _, seed := range []string{`{"a":1,"b":[{"c":"\\\""},[]], "tools":[{"name":"x"}] }`, `{"a\\":"\\","b":{}}`, `{}`, `{"a":"}"`, `{"a":-1.5e3,"b":true,"c":null}`} {
		f.Add([]byte(seed))
	}
	f.Fuzz(func(t *testing.T, body []byte) {
		got := map[string]string{}
		whole := eachMember(body, 0, func(key []byte, from, to int) { got[string(key)] = string(body[from:to]) })
		withToolSchemas(body)
		var want map[string]json.RawMessage
		if json.Unmarshal(body, &want) != nil || want == nil {
			return
		}
		if !whole {
			t.Fatalf("%q is no whole object", body)
		}
		for key, value := range got {
			var name string
			if json.Unmarshal([]byte(`"`+key+`"`), &name) != nil {
				t.Fatalf("%q: the key %q", body, key)
			}
			if name == key && len(got) == len(want) && value != string(want[key]) {
				t.Fatalf("%q: %q is %q, want %q", body, key, value, want[key])
			}
		}
		if len(got) < len(want) {
			t.Fatalf("%q: %d members, want %d", body, len(got), len(want))
		}
	})
}

func BenchmarkWithToolSchemas(b *testing.B) {
	tool := `{"name":"t","description":"` + strings.Repeat("d", 2000) + `","input_schema":{"type":"object","properties":{"a":{"type":"string"}}}}`
	message := `{"role":"user","content":"` + strings.Repeat("text and more ", 5000) + `"}`
	for _, size := range []int{1, 15} {
		body := []byte(`{"model":"m","tools":[` + strings.Repeat(tool+",", 29) + tool + `],"messages":[` + strings.Repeat(message+",", size-1) + message + `]}`)
		b.Run(fmt.Sprintf("%dKB", len(body)/1000), func(b *testing.B) {
			b.SetBytes(int64(len(body)))
			for b.Loop() {
				withToolSchemas(body)
			}
		})
	}
}
