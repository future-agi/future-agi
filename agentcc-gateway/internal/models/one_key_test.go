package models

import (
	"encoding/json"
	"fmt"
	"math/rand"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestOneKeyPerField(t *testing.T) {
	nested := &KeyShape{Fields: []string{"input", "messages"}, In: map[string]*KeyShape{
		"input": {Fields: []string{"content"}, In: map[string]*KeyShape{"content": contentPartShape}},
	}}
	open := &KeyShape{Each: contentPartShape}
	only := &KeyShape{Fields: []string{"text"}, OnlyFields: true}
	for _, tc := range []struct {
		name     string
		shape    *KeyShape
		in, want string // want "" = the same bytes
	}{
		{"plain", contentPartShape, ` { "type" : "text", "text" : "a", "other": {"Text":1,"text":2} } `, ""},
		{"escaped once", contentPartShape, `{"te\u0078t":"a"}`, ""},
		{"another key repeated", contentPartShape, `{"kind":"a", "n":1,"k\u0069nd":"b"}`, `{"n":1,"k\u0069nd":"b"}`},
		{"another key in two spellings", contentPartShape, `{"kind":"a","Kind":"b"}`, ""},
		{"repeated anywhere", nil, `{"a":[{"b":{"c":1,"c":2,"C":3}, "b":[{"d":1,"d":2} ]}]}`, `{"a":[{"b":[{"d":2} ]}]}`},
		{"all but one dropped", nil, ` {"a":1, "a":2, "a" : 3 } `, ` {"a" : 3 }`},
		{"dropped first, in the middle and last", contentPartShape, `{"text":"a","n":1,"text":"b","m":2,"Text":"c", "TEXT":"d"}`, `{"n":1,"text":"b","m":2}`},
		{"dropped with a change in it", contentPartShape, `{"image_url":{"Url":"a"},"image_url":{"URL":"b"}}`, `{"image_url":{"url":"b"}}`},
		{"not an object", contentPartShape, `[null,1,"text",[{"Text":"a"}],{}]`, ""},
		{"empty", contentPartShape, `[ ]`, ""},
		{"repeated", contentPartShape, `{"type":"text","text":"a","text":"b"}`, `{"type":"text","text":"b"}`},
		{"repeated, escaped", contentPartShape, `{"text":"a","te\u0078t":"b"}`, `{"te\u0078t":"b"}`},
		{"plain spelling first", contentPartShape, `{"text":"a", "n":1, "Text":"b"}`, `{"text":"a", "n":1}`},
		{"plain spelling last", contentPartShape, `{"Text":"b","text":"a"}`, `{"text":"a"}`},
		{"other spellings only", contentPartShape, `{"TEXT":"a","Text":"b","Type":"text"}`, `{"text":"b","type":"text"}`},
		{"null last", contentPartShape, `{"text":"a","text":null}`, `{"text":null}`},
		{"one part of a list", contentPartShape, `[{"text":"a"},{"Text":"b","x":[1, 2]}, 3]`, `[{"text":"a"},{"text":"b","x":[1, 2]}, 3]`},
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
		out := OneKeyPerField(in, contentPartShape)
		var before, after map[string]string
		var folded TextPart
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
	if got, want := string(OneKeyPerField([]byte(in), contentPartShape)), `{"text":"a","n":1}`; got != want {
		t.Errorf("often: got %.60s, want %s", got, want)
	}
	var wide, last []string
	for i := range 3 * manyKeys {
		wide = append(wide, fmt.Sprintf(`"k%d":0`, i))
		last = append(last, fmt.Sprintf(`"k%d":1`, i))
	}
	in = "{" + strings.Join(append(append(wide, `"text":0`), last...), ",") + "}"
	want = "{" + `"text":0,` + strings.Join(last, ",") + "}"
	if got := string(OneKeyPerField([]byte(in), contentPartShape)); got != want {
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
		got := string(OneKeyPerField([]byte(in), contentPartShape))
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
		OneKeyPerField(data, contentPartShape)
		runtime.ReadMemStats(&after)
		if used, limit := after.TotalAlloc-before.TotalAlloc, uint64(20*len(data)); used > limit {
			t.Errorf("%s: %d bytes of memory for a body of %d, want at most %d", name, used, len(data), limit)
		}
	}
}

func TestContentText(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{``, ""}, {`null`, ""}, {`""`, ""}, {`"a"`, "a"}, {`7`, ""}, {`[]`, ""},
		{`[{"type":"text","text":"a"},{"type":"text","text":""},{"type":"text","text":"b"}]`, "a b"},
		{`[{"type":"image_url","image_url":{"url":"u"}},{"type":"text","text":"a"}]`, "a"},
		{`[{"type":"other","text":"a"}]`, ""},
		{`[{"text":"a"},{"type":null,"text":"b"},{"type":5,"text":"c"}]`, "a b c"},
		{`[{"type":"text","text":5},{"type":"text","text":"a"}]`, "a"},
		{`[{"type":"text","text":"a"},{"type":"text","text":{"value":"b"}}]`, "a"},
		{`[{"type":"text","text":"a"},{"type":"text","text":["b"]},null,1,"c",[{"text":"d"}]]`, "a"},
		{`[{"type":"image_url","text":5},{"type":"text","text":"a"}]`, "a"},
	} {
		if got, ok := ContentText(json.RawMessage(tc.in)); got != tc.want || ok != (tc.want != "" || tc.in == `""` || tc.in == `null`) {
			t.Errorf("%s: got %q %v, want %q", tc.in, got, ok, tc.want)
		}
	}
}

func TestRewriteContent(t *testing.T) {
	upper := func(s string) string { return strings.ReplaceAll(s, "a", "A") }
	for _, tc := range []struct{ in, want string }{
		{``, ``}, {`null`, `null`}, {`""`, `""`}, {`"b"`, `"b"`}, {` "ba"`, `"bA"`}, {`[]`, `[]`}, {`{"text":"a"}`, `{"text":"a"}`},
		{`[{"type":"text","text":"b"}]`, `[{"type":"text","text":"b"}]`},
		{` [null, {"text":"a"}, {"type":"image_url","text":"a"}, {"type":"text","text":"b"}, {"type":"text","text":"a","n":1}]`,
			`[null,{"text":"A"},{"type":"image_url","text":"a"},{"type":"text","text":"b"},{"n":1,"text":"A","type":"text"}]`},
	} {
		got, changed := RewriteContent(json.RawMessage(tc.in), upper)
		if string(got) != tc.want || changed != (tc.in != tc.want) {
			t.Errorf("%s: got %s %v, want %s", tc.in, got, changed, tc.want)
		}
	}
}

func TestSetPartText(t *testing.T) {
	got, err := SetPartText(json.RawMessage(`{"type":"text","text":"a","TEXT":"b","cache":{"n":1}}`), "c")
	if want := `{"cache":{"n":1},"text":"c","type":"text"}`; err != nil || string(got) != want {
		t.Errorf("got %s %v, want %s", got, err, want)
	}
	if _, err := SetPartText(json.RawMessage(`null`), "c"); err == nil {
		t.Error("null became a part")
	}
}
