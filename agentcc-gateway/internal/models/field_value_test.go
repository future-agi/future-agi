package models

import (
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
)

func TestFieldValue(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{` { "a" : 1, "metadata" : {"x": [1, 2]} , "b":2}`, `{"x": [1, 2]}`},
		{`{"metadata":1,"Metadata":2}`, `1`},
		{`{"Metadata":2,"metadata":1}`, `1`},
		{`{"metadata":1,"met\u0061data":3,"METADATA":2}`, `3`},
		{`{"METADATA":1,"Metadata":2}`, `2`},
		{`{"metadata":null,"Metadata":2}`, `null`},
		{`{"a":{"metadata":1},"b":["metadata"],"c":"metadata"}`, ``},
		{`{}`, ``}, {`[{"metadata":1}]`, ``}, {`null`, ``}, {``, ``},
	} {
		got := FieldValue([]byte(tc.in), "metadata")
		if string(got) != tc.want {
			t.Errorf("%s: got %s, want %s", tc.in, got, tc.want)
		}
		// The value that is read is the value that is sent.
		if len(tc.in) > 0 {
			var sent map[string]json.RawMessage
			_ = json.Unmarshal(OneKeyPerField([]byte(tc.in), &KeyShape{Fields: []string{"metadata"}, OnlyFields: true}), &sent)
			if string(sent["metadata"]) != string(got) {
				t.Errorf("%s: %s is sent, %s is read", tc.in, sent["metadata"], got)
			}
		}
	}
	if got := FieldValue([]byte(`{"\u017fession_id":"s"}`), "session_id"); string(got) != `"s"` {
		t.Errorf("long s: got %s", got)
	}
}

func TestChatFieldsHaveOneSpelling(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{`"metadata":{"a":1},"background":true,"session_id":"s"`, `"background":true,"metadata":{"a":1},"session_id":"s"`},
		{`"Metadata":{"a":1}`, `"metadata":{"a":1}`},
		{`"Metadata":{"a":1},"METADATA":{"a":2}`, `"metadata":{"a":2}`},
		{`"metadata":{"a":1},"Metadata":{"a":2}`, `"metadata":{"a":1}`},
		{`"Metadata":{"a":2},"metadata":{"a":1}`, `"metadata":{"a":1}`},
		{`"stream":true,"Stream":false`, `"stream":true`},
		{`"Stream":true,"Background":true,"\u017fession_id":"s","bac\u212aground":true`, ``},
		{`"Other":1,"other":2`, `"Other":1,"other":2`},
		{`"Max_Tokens":10,"TEMPERATURE":0.5`, `"max_tokens":10,"temperature":0.5`},
		{`"max_tokens":10,"Max_Tokens":20,"Other":1`, `"max_tokens":10,"Other":1`},
		{`"Max_Tokens":20,"max_tokens":10`, `"max_tokens":10`},
		{`"Model":"other","MODEL":"another"`, ``},
		{`"stream":true,"Top_K":3,"Stream":false,"top_\u212a":4`, `"stream":true,"top_k":4`},
		{`"providerOptions":{"Order":1},"provideroptions":{}`, `"providerOptions":{"Order":1}`},
	} {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[],`+tc.in+`}`), &req); err != nil {
			t.Fatalf("%s: %v", tc.in, err)
		}
		if req.Extra != nil && len(req.Extra) == 0 {
			t.Errorf("%s: Extra is empty, want nil", tc.in)
		}
		sent, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		want := `{"model":"m","messages":[]}`
		if tc.want != "" {
			want = `{"model":"m","messages":[],` + tc.want + `}`
		}
		if !sameJSON(t, sent, []byte(want)) {
			t.Errorf("%s: sent %s, want %s", tc.in, sent, want)
		}
	}
	var req ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"Stream":"yes"}`), &req); err == nil {
		t.Error("a stream that is not a boolean is refused in every spelling")
	}
}

// Each field of the request is read in every spelling, or is known to be read by
// its exact name only.
func TestEveryChatFieldHasASpellingRule(t *testing.T) {
	exactOnly := []string{"model", "messages", "stream"}
	request := reflect.TypeFor[ChatCompletionRequest]()
	for i := range request.NumField() {
		name, _, _ := strings.Cut(request.Field(i).Tag.Get("json"), ",")
		if n, _ := chatShape.field([]byte(name)); name != "-" && (n >= 0) == slices.Contains(exactOnly, name) {
			t.Errorf("%s: in chatShape %v, want it there or in exactOnly", name, n >= 0)
		}
	}
	if len(chatShape.Fields) > maxFields {
		t.Errorf("%d fields, at most %d", len(chatShape.Fields), maxFields)
	}
}

// The lookup of an indexed shape gives the answer of the loop over its fields.
func TestIndexedShapeFindsTheSameFields(t *testing.T) {
	for _, shape := range []*KeyShape{
		chatShape, ContentPartShape,
		// The shapes of the Responses API, in package requestview.
		{Fields: []string{"instructions", "input", "prompt", "tools", "stream", "background", "metadata", "session_id"}},
		{Fields: []string{
			"type", "role", "name", "content", "output", "outputs", "error", "input", "arguments", "code",
			"action", "operation", "text", "title", "stdout", "stderr", "logs", "lines",
		}},
		{Fields: []string{
			"type", "text", "refusal", "title", "output", "content", "stdout", "stderr", "logs", "lines", "image_url",
		}},
		{Fields: []string{"type", "name", "description", "server_label", "function"}},
	} {
		loop, index := &KeyShape{Fields: shape.Fields}, indexed(&KeyShape{Fields: shape.Fields})
		found := 0
		same := func(name string) {
			wantN, wantPlain := loop.field([]byte(name))
			if n, plain := index.field([]byte(name)); n != wantN || plain != wantPlain {
				t.Errorf("%q: %d %v, want %d %v", name, n, plain, wantN, wantPlain)
			}
			if wantN >= 0 {
				found++
			}
		}
		for _, field := range shape.Fields {
			letters := []string{"", "a", "A", "s", "S", "\u017f", "k", "K", "\u212a", "_", "-", "\x00", "\x80", "\xff", "\u0130", "\u00e9", "@", "[", "`", "{"}
			for at := range len(field) + 1 {
				for _, letter := range letters {
					same(field[:at] + letter + field[at:])
					if at < len(field) {
						same(field[:at] + letter + field[at+1:])
						same(strings.ToUpper(field[:at]) + letter + field[at+1:])
						same(field[:at] + letter + strings.ToUpper(field[at+1:]))
					}
				}
				same(strings.ToUpper(field[:at]) + field[at:])
				same(field[:at] + strings.ToUpper(field[at:]))
			}
			same(strings.NewReplacer("s", "\u017f", "k", "\u212a").Replace(field))
			same(strings.Repeat(field, 5))
			same(string(jsonKeyName([]byte(fmt.Sprintf(`"\u%04x%s"`, field[0]-32, field[1:])))))
		}
		if found < 4*len(shape.Fields) {
			t.Errorf("only %d names were fields", found)
		}
	}
}

// After one pass no field has another spelling, so the decoder reads a body at
// most twice.
func TestChatBodyIsRewrittenOnce(t *testing.T) {
	for _, field := range chatShape.Fields {
		title := strings.ToUpper(field[:1]) + field[1:]
		escaped := fmt.Sprintf(`\u%04x%s`, field[0], field[1:])
		for _, other := range []string{
			strings.ToUpper(field), title, strings.Replace(field, "s", "\u017f", 1), strings.Replace(field, "k", "\u212a", 1),
			fmt.Sprintf(`\u%04x%s`, title[0], field[1:]), escaped,
		} {
			body := []byte(`{"` + other + `":1,"x":{"` + other + `":2},"` + other + `":3}`)
			once := ChatOneKey(body)
			name := field
			if other == escaped {
				name = escaped // it is the exact name, and stays as it came
			}
			if want := `{"x":{"` + other + `":2},"` + name + `":3}`; string(once) != want {
				t.Errorf("%s: %s, want %s", body, once, want)
			}
			for pos := skipJSONWS(once, 1); once[pos] != '}'; pos = nextJSONMember(once, pos) {
				keyEnd := skipJSONString(once, pos)
				var key string
				if err := json.Unmarshal(once[pos:keyEnd], &key); err != nil {
					t.Fatal(err)
				}
				if n, plain := chatShape.field([]byte(key)); n >= 0 && !plain {
					t.Errorf("%s: %s still has another spelling", body, once)
				}
				pos = skipJSONValue(once, jsonMemberValue(once, keyEnd))
			}
		}
	}
}

func sameJSON(t *testing.T, a, b []byte) bool {
	t.Helper()
	var x, y any
	if err := json.Unmarshal(a, &x); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, &y); err != nil {
		t.Fatal(err)
	}
	return reflect.DeepEqual(x, y)
}
