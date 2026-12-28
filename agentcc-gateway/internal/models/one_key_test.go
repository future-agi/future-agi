package models

import (
	"encoding/json"
	"fmt"
	"math/rand"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestOneKeyPerField(t *testing.T) {
	nested := &KeyShape{Fields: []string{"input", "messages"}, In: map[string]*KeyShape{
		"input": {Fields: []string{"content"}, In: map[string]*KeyShape{"content": ContentPartShape}},
	}}
	open := &KeyShape{Each: ContentPartShape}
	only := &KeyShape{Fields: []string{"text"}, OnlyFields: true}
	for _, tc := range []struct {
		name     string
		shape    *KeyShape
		in, want string // want "" = the same bytes
	}{
		{"plain", ContentPartShape, ` { "type" : "text", "text" : "a", "other": {"Text":1,"text":2} } `, ""},
		{"escaped once", ContentPartShape, `{"te\u0078t":"a"}`, ""},
		{"another key repeated", ContentPartShape, `{"kind":"a", "n":1,"k\u0069nd":"b"}`, `{"n":1,"k\u0069nd":"b"}`},
		{"another key in two spellings", ContentPartShape, `{"kind":"a","Kind":"b"}`, ""},
		{"repeated anywhere", nil, `{"a":[{"b":{"c":1,"c":2,"C":3}, "b":[{"d":1,"d":2} ]}]}`, `{"a":[{"b":[{"d":2} ]}]}`},
		{"all but one dropped", nil, ` {"a":1, "a":2, "a" : 3 } `, ` {"a" : 3 }`},
		{"dropped first, in the middle and last", ContentPartShape, `{"text":"a","n":1,"text":"b","m":2,"Text":"c", "TEXT":"d"}`, `{"n":1,"text":"b","m":2}`},
		{"dropped with a change in it", ContentPartShape, `{"image_url":{"Url":"a"},"image_url":{"URL":"b"}}`, `{"image_url":{"url":"b"}}`},
		{"not an object", ContentPartShape, `[null,1,"text",[{"Text":"a"}],{}]`, ""},
		{"empty", ContentPartShape, `[ ]`, ""},
		{"repeated", ContentPartShape, `{"type":"text","text":"a","text":"b"}`, `{"type":"text","text":"b"}`},
		{"repeated, escaped", ContentPartShape, `{"text":"a","te\u0078t":"b"}`, `{"te\u0078t":"b"}`},
		{"plain spelling first", ContentPartShape, `{"text":"a", "n":1, "Text":"b"}`, `{"text":"a", "n":1}`},
		{"plain spelling last", ContentPartShape, `{"Text":"b","text":"a"}`, `{"text":"a"}`},
		{"other spellings only", ContentPartShape, `{"TEXT":"a","Text":"b","Type":"text"}`, `{"text":"b","type":"text"}`},
		{"null last", ContentPartShape, `{"text":"a","text":null}`, `{"text":null}`},
		{"one part of a list", ContentPartShape, `[{"text":"a"},{"Text":"b","x":[1, 2]}, 3]`, `[{"text":"a"},{"text":"b","x":[1, 2]}, 3]`},
		{"long s", nested, `{"me\u017f\u017fages":[1],"messages":[2]}`, `{"messages":[2]}`},
		{"in a list", nested, `{"input":[{"content":[{"text":"a","Text":"b"}]}],"n":1}`, `{"input":[{"content":[{"text":"a"}]}],"n":1}`},
		{"in a dropped member", nested, `{"Input":[{"content":[{"text":"a","Text":"b"}]}],"input":"c"}`, `{"input":"c"}`},
		{"only the fields", only, `{"n":0,"n":{"a":1,"a":2},"Text":"b","text":{"a":1,"a":2},"n":3}`, `{"n":0,"n":{"a":1,"a":2},"text":{"a":2},"n":3}`},
		{"in every member", open, `{"a":{"Text":"a"},"b":"c"}`, `{"a":{"text":"a"},"b":"c"}`},
	} {
		in := []byte(tc.in)
		got := OneKeyPerField(in, tc.shape)
		if string(in) != tc.in {
			t.Errorf("%s: the input was changed in place", tc.name)
		}
		if tc.want == "" {
			if &got[0] != &in[0] || len(got) != len(in) {
				t.Errorf("%s: got %s, want the same bytes", tc.name, got)
			}
		} else if string(got) != tc.want {
			t.Errorf("%s: got %s, want %s", tc.name, got, tc.want)
		}
	}
}

// Whatever the spellings, a reader that matches keys exactly and one that
// matches them as encoding/json does read the same value, and it is the one an
// exact reader found before, if there was one.
func TestOneKeyPerFieldReadsTheSameEveryWay(t *testing.T) {
	rng := rand.New(rand.NewSource(1))
	keys := []string{`"text"`, `"Text"`, `"TEXT"`, `"te\u0078t"`, `"type"`, `"tYpe"`, `"other"`, `"Other"`}
	for _, long := range []string{"k", "é", `\u00e9`, "\xff"} { // the last is read as U+FFFD
		keys = append(keys, `"`+strings.Repeat(long, 300)+`"`)
	}
	for range 20000 {
		var members []string
		for i := range rng.Intn(6) {
			members = append(members, fmt.Sprintf(`%s: "%d"`, keys[rng.Intn(len(keys))], i))
		}
		in := []byte("{" + strings.Join(members, " , ") + "}")
		out := OneKeyPerField(in, ContentPartShape)
		var before, after map[string]string
		var folded struct{ Type, Text string }
		if json.Unmarshal(in, &before) != nil || json.Unmarshal(out, &after) != nil || json.Unmarshal(out, &folded) != nil {
			t.Fatalf("%s -> %s: not JSON", in, out)
		}
		for name, read := range map[string]string{"text": folded.Text, "type": folded.Type} {
			if want, ok := before[name]; read != after[name] || ok && read != want {
				t.Fatalf("%s -> %s: %s reads %q and %q, was %q", in, out, name, after[name], read, want)
			}
		}
		if after["other"] != before["other"] || after["Other"] != before["Other"] {
			t.Fatalf("%s -> %s: another field changed", in, out)
		}
	}
}

// The cost of a body does not depend on how deep its values are nested or how
// often a key repeats, and an object with very many keys is read like one with a
// few.
func TestOneKeyPerFieldDeepAndWide(t *testing.T) {
	const deep = 9000
	in := strings.Repeat(`{"a":1,"a":`, deep) + `"` + strings.Repeat("x", 1<<20) + `"` + strings.Repeat("}", deep)
	want := strings.ReplaceAll(in, `"a":1,`, "")
	if got := string(OneKeyPerField([]byte(in), nil)); got != want {
		t.Errorf("deep: got %d bytes, want %d", len(got), len(want))
	}
	in = `{"text":"a"` + strings.Repeat(`,"Text":"b","n":1`, 1<<18) + `}`
	if got, want := string(OneKeyPerField([]byte(in), ContentPartShape)), `{"text":"a","n":1}`; got != want {
		t.Errorf("often: got %.60s, want %s", got, want)
	}
	var wide, last []string
	for i := range 3 * manyKeys {
		wide = append(wide, fmt.Sprintf(`"k%d":0`, i))
		last = append(last, fmt.Sprintf(`"k%d":1`, i))
	}
	in = "{" + strings.Join(append(append(wide, `"text":0`), last...), ",") + "}"
	want = "{" + `"text":0,` + strings.Join(last, ",") + "}"
	if got := string(OneKeyPerField([]byte(in), ContentPartShape)); got != want {
		t.Errorf("wide: got %s, want %s", got, want)
	}
}

// The time for a key grows with its length, whatever its letters are.
func TestOneKeyPerFieldLongKey(t *testing.T) {
	const size = 1 << 17
	read := func(letter string) time.Duration {
		key := `"` + strings.Repeat(letter, size/len(letter)) + `"`
		in := `{` + key + `:1,"text":"a",` + key + `:2}`
		start := time.Now()
		got := string(OneKeyPerField([]byte(in), ContentPartShape))
		took := time.Since(start)
		if want := `{"text":"a",` + key + `:2}`; got != want {
			t.Errorf("%s: got %d bytes, want %d", letter, len(got), len(want))
		}
		return took
	}
	limit := 20*read("k") + 500*time.Millisecond
	for _, letter := range []string{"é", "\u20ac", `\u00e9`, "\xff"} {
		if took := read(letter); took > limit {
			t.Errorf("%s: took %v, want at most %v", letter, took, limit)
		}
	}
}

// The memory for a body stays in proportion to its size, also when it is one
// object with very many keys.
func TestOneKeyPerFieldMemory(t *testing.T) {
	const n = 1 << 17
	object := func(member func(i int) string) string {
		var b strings.Builder
		b.WriteString(`{"x":0`)
		for i := range n {
			b.WriteString("," + member(i))
		}
		return b.String() + "}"
	}
	for name, in := range map[string]string{
		"many keys":   object(func(i int) string { return fmt.Sprintf(`"k%d":1`, i) }),
		"one key":     object(func(int) string { return `"a":1` }),
		"one field":   object(func(int) string { return `"Text":1` }),
		"many repeat": "[" + strings.Repeat(`{"a":1,"a":2},`, n) + "0]",
	} {
		data := []byte(in)
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		OneKeyPerField(data, ContentPartShape)
		runtime.ReadMemStats(&after)
		if used, limit := after.TotalAlloc-before.TotalAlloc, uint64(20*len(data)); used > limit {
			t.Errorf("%s: %d bytes of memory for a body of %d, want at most %d", name, used, len(data), limit)
		}
	}
}

func TestContentText(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{``, ""}, {`null`, ""}, {`""`, ""}, {`"a"`, "a"}, {`7`, ""}, {`[]`, ""}, {`[{"text":"a"}`, ""},
		{`[{"type":"text","text":"a"},{"type":"text","text":""},{"type":"text","text":"b"}]`, "a b"},
		{`[{"type":"image_url","image_url":{"url":"u"}},{"type":"text","text":"a"}]`, "a"},
		{`[{"type":"input_text","text":"a"},{"type":"output_text","text":"b"},{"type":"summary_text","text":"c"}]`, "a b c"},
		{`[{"type":"refusal","refusal":"a"},{"type":"refusal","text":"b"}]`, "a b"},
		{`["a", {"type":"text","text":"b"} , "", "c\u0064"]`, "a b cd"},
		{` {"type":"text","text":"a"} `, "a"}, {`{"type":"refusal","refusal":"a"}`, "a"}, {`{"type":"text"}`, ""},
		{`[{"type":"other","text":"a","title":"b","more":[{"Content":["c",{"refusal":"d"}],"name":"n"}]}]`, "a b c d"},
		{`[{"type":"other","input":{"text":"a"},"arguments":{"text":"b"},"id":"c","text":"d"}]`, "d"},
		{`[{"type":"text","text":"a","title":"b"},{"type":"output_text","text":"c","annotations":[{"title":"d"}]}]`, "a c"},
		{`[{"type":"file","text":"a","title":"b","file":{"text":"c"}},{"type":"document","title":"d","source":{"content":"e"}}]`, "a d e"},
		{`[{"type":"thinking","thinking":[{"type":"text","text":"a"}]},{"type":"reasoning","summary":[{"text":"b"}],"text":"c"},{"type":"text","text":"d"}]`, "c d"},
		{`[{"text":"a"},{"type":null,"text":"b"},{"type":5,"text":"c"}]`, "a b c"},
		{`[[{"type":null,"Type":"image_url","content":"a"}],{"type":"image_url","TYPE":"new","title":"b"},{"type":"text","type":"file","content":"c"}]`, "a b c"},
		{`[{"type":"text","text":5},{"type":"text","text":"a"}]`, "a"},
		{`[{"type":"text","text":"a"},{"type":"text","text":{"value":"b"}}]`, "a b"},
		{`[{"type":"refusal","refusal":["a",{"x":"b","n":["b"],"value":["c"]}]},{"type":"other","in":{"text":{"value":"c"}},"output":{"data":"d","value":"d","text":"e"}}]`, "a c c e"},
		{`[{"type":"text","text":"a"},{"type":"text","text":["b"]},null,1,"c",[{"text":"d"}]]`, "a b c d"},
		{`[{"type":"image_url","text":5},{"type":"text","text":"a"}]`, "a"},
		{`["a",{"type":"input_audio","text":{"n":1},"input_audio":{"data":"b","text":"c"}},{"type":"video_url","text":["d",7]},{"type":"file","text":null},"e"]`, "a d e"},
	} {
		if got, ok := ContentText(json.RawMessage(tc.in)); got != tc.want || ok != (tc.want != "" || tc.in == `""` || tc.in == `null`) {
			t.Errorf("%s: got %q %v, want %q", tc.in, got, ok, tc.want)
		}
	}
}

func TestRewriteContent(t *testing.T) {
	upper := func(s string) string { return strings.ReplaceAll(s, "a", "A") }
	for _, tc := range []struct{ in, want string }{
		{``, ``}, {`null`, `null`}, {`""`, `""`}, {`"b"`, `"b"`}, {` "ba"`, `"bA"`}, {`[]`, `[]`},
		{`{"text":"a","n":1}`, `{"text":"A","n":1}`},
		{`["a", "b", "\u0061"]`, `["A", "b", "A"]`},
		{`[{"refusal":"a","type":"refusal"}]`, `[{"refusal":"A","type":"refusal"}]`},
		{`[{"type":"other","more":{"lines":["a","b"]},"id":"a"}]`, `[{"type":"other","more":{"lines":["A","b"]},"id":"a"}]`},
		{`[{"type":"text","text":"b"}]`, `[{"type":"text","text":"b"}]`},
		{`[{"type":"text","text":{"value":"a","annotations":[{"type":"a", "url":"https://a.example","text":"a"}]}}]`,
			`[{"type":"text","text":{"value":"A","annotations":[{"type":"a", "url":"https://a.example","text":"A"}]}}]`},
		{`[{"type":"text","text":{"annotations":[{"type":"a","url":"a"}],"value":"a"}}]`, `[{"type":"text","text":{"annotations":[{"type":"a","url":"a"}],"value":"A"}}]`},
		{` [null, {"text":"a"}, {"type":"image_url","text":"a"}, {"type":"text","text":"b"}, {"type":"text","text":"a","TEXT":"a","n":1}]`,
			` [null, {"text":"A"}, {"type":"image_url","text":"A"}, {"type":"text","text":"b"}, {"type":"text","text":"A","TEXT":"A","n":1}]`},
	} {
		in := json.RawMessage(tc.in)
		got, changed := RewriteContent(in, upper)
		if string(got) != tc.want || changed != (tc.in != tc.want) || string(in) != tc.in {
			t.Errorf("%s: got %s %v, want %s", tc.in, got, changed, tc.want)
		}
	}
}

func TestOnlyText(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{`"a"`, `"a"`}, {``, ``}, {`[]`, `[]`}, {`{"type":"text","text":"a"}`, `{"type":"text","text":"a"}`},
		{`[{"type":"text","text":"a"}, {"type":"image_url"}, "b", {"type":"refusal","refusal":"c"}, {"type":"other"}, 7, ["d"], null]`,
			`[{"type":"text","text":"a"},"b",{"type":"refusal","refusal":"c"}]`},
		{`["a",{"type":"file","text":"b"},{"type":"document","title":"c"},{"type":"pdf","title":"d","text":"d","data":"e"},{"type":"IMAGE_URL","text":"f"}]`, `["a"]`},
		{`[{"text":"a"},{"type":null,"text":"b"},{"text":""},{"title":"c","data":"d"},{"type":5,"text":"e"},{"type":"text","Type":"file","text":"f"}]`, `[{"text":"a"},{"type":null,"text":"b"}]`},
		{`[{"type":"image_url","text":"a"}]`, `""`}, {`{"type":"image_url","text":"a"}`, `""`},
	} {
		if got := string(OnlyText(json.RawMessage(tc.in))); got != tc.want {
			t.Errorf("%s: got %s, want %s", tc.in, got, tc.want)
		}
	}
}

func TestTextPartsOnly(t *testing.T) {
	for in, want := range map[string][]string{
		`"a"`: {`"a"`},
		`[{"type":"text","text":"a","n":1}, {"type":"image_url"}]`:                                 {`[{"type":"text","text":"a","n":1}]`},
		`[{"type":"text","text":"a"},{"type":"new","title":"b"},{"type":"refusal","refusal":"c"}]`: {`[{"type":"text","text":"a"}]`, "b", "c"},
		`[{"text":"a","title":"abc"}]`:                                                             {`[{"type":"text","text":"a"}]`, "abc"}, // as long as before
		`[{"type":"text","type":"new","text":"a"},"b"]`:                                            {``, "a", "b"},
		`{"type":"text","text":"a"}`:                                                               {``, "a"},
		`{"type":"new","title":"b"}`:                                                               {``, "b"},
		`[{"type":"text","text":{"value":"a"}},{"text":""}]`:                                       {`[{"text":""}]`, "a"},
	} {
		content, texts := TextPartsOnly(json.RawMessage(in))
		if got := append([]string{string(content)}, texts...); !slices.Equal(got, want) {
			t.Errorf("%s: got %q, want %q", in, got, want)
		}
	}
}

func TestWithoutRefusals(t *testing.T) {
	for _, tc := range []struct{ in, want, refusals string }{
		{`"a"`, `"a"`, ""}, {``, ``, ""}, {`null`, `null`, ""}, {`[{"type":"text","text":"a"}]`, `[{"type":"text","text":"a"}]`, ""},
		{`[{"type":"refusal","refusal":"a"}]`, ``, "a"}, {`{"type":"refusal","text":"a"}`, ``, "a"},
		{`["a", {"type":"refusal","refusal":"b"}, {"type":"text","refusal":"c"}, {"Type":"refusal","Refusal":"d"}]`, `["a",{"type":"text","refusal":"c"}]`, "b|d"},
	} {
		got, refusals := WithoutRefusals(json.RawMessage(tc.in))
		if string(got) != tc.want || strings.Join(refusals, "|") != tc.refusals {
			t.Errorf("%s: got %s and %q, want %s and %q", tc.in, got, refusals, tc.want, tc.refusals)
		}
	}
}

// Whatever the form and the spelling of a part, the text that a message is sent
// with is the text that is read and rewritten.
func TestEveryTextOfAPartIsRead(t *testing.T) {
	names := map[string][]string{"refusal": {"refusal", "Refusal"}, "input_text": {"text", "TEXT"}, "text": {"text", "te\\u0078t"}, "image_url": {"text", "Text"}}
	for _, field := range ContentPartShape.Fields[partText:] {
		names["other"] = append(names["other"], field, strings.ToUpper(field))
	}
	for typ, fields := range names {
		for _, a := range fields {
			for _, b := range fields {
				for _, part := range []string{
					`{"type":"` + typ + `","` + a + `":"MARK","` + b + `":"b"}`,
					`{"` + a + `":"a","` + b + `":"MARK","Type":"` + typ + `"}`,
					`{"type":"other","in":[{"type":"` + typ + `","` + a + `":"MARK","` + b + `":["MARK"]}]}`,
				} {
					for _, content := range []string{part, "[" + part + "]", `["a",` + part + `]`} {
						var r ChatCompletionRequest
						if err := json.Unmarshal([]byte(`{"messages":[{"role":"user","content":`+content+`}]}`), &r); err != nil {
							t.Fatal(err)
						}
						sent := r.Messages[0].Content
						marks := strings.Count(string(sent), "MARK")
						text, _ := ContentText(sent)
						if got := strings.Count(text, "MARK"); got != marks {
							t.Errorf("%s: %d of %d texts read in %s", content, got, marks, sent)
						}
						out, _ := RewriteContent(sent, func(s string) string { return strings.ReplaceAll(s, "MARK", "x") })
						if strings.Contains(string(out), "MARK") {
							t.Errorf("%s: rewritten to %s", content, out)
						}
					}
				}
			}
		}
	}
}

// Each field that is read as text is in the shape that sends it once.
func TestPartShapeHasEveryTextField(t *testing.T) {
	fields := slices.Clone(textFields)
	for _, known := range partTypes {
		fields = append(fields, known...)
	}
	for _, field := range fields {
		if !slices.Contains(ContentPartShape.Fields[partText:], field) || !slices.Contains(textObjectShape.Fields[textValue:], field) {
			t.Errorf("%s is read as text, but not in the shapes", field)
		}
		for typ, known := range partTypes {
			_, read := ContentText(json.RawMessage(`{"type":"` + typ + `","` + field + `":"a"}`))
			if want := slices.Contains(known, field); read != want {
				t.Errorf("%s of a part of type %s: read %v, want %v", field, typ, read, want)
			}
		}
	}
	if ContentPartShape.Fields[partKind] != "type" || ContentPartShape.Fields[partText] != textFields[0] || textObjectShape.Fields[partKind] != "type" {
		t.Error("the numbers of the fields are not those of the shapes")
	}
	for _, holder := range []string{"text", "refusal"} {
		for _, field := range textObjectShape.Fields[textValue:] {
			in := `[{"` + holder + `":{"` + strings.ToUpper(field) + `":"a","` + field + `":"b","n":1,"` + field + `":"c"}}]`
			sent := OneKeyPerField([]byte(in), ContentPartShape)
			if want := `[{"` + holder + `":{"n":1,"` + field + `":"c"}}]`; string(sent) != want {
				t.Errorf("%s: sent %s, want %s", in, sent, want)
			}
			if text, _ := ContentText(sent); text != "c" {
				t.Errorf("%s: read %q", sent, text)
			}
		}
	}
}

func TestRewriteContentKeepsTheData(t *testing.T) {
	url := `"image_url":{"url":"data:image/png;base64,` + strings.Repeat("QUFB", 1<<20) + `"}`
	in := `[{"type":"image_url", ` + url + `,"text":"a b"}, {"type":"file","file":{"filename":"a"},"text":"c"}]`
	got, _ := RewriteContent(json.RawMessage(in), func(s string) string { return strings.ReplaceAll(s, "a", "x") })
	if want := strings.Replace(in, `"text":"a b"`, `"text":"x b"`, 1); string(got) != want {
		t.Errorf("got %d bytes, want %d, with only the text changed", len(got), len(want))
	}
}
