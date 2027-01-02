package models

import (
	"encoding/json"
	"math/rand/v2"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"unsafe"
)

// viaJSON is the copy Clone must equal.
func viaJSON[T any](v *T) (*T, error) {
	data, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	var out T
	if err := json.Unmarshal(data, &out); err != nil {
		return nil, err
	}
	return &out, nil
}

var cloneTexts = []string{"", "user", "a plain text", "naïve 日本語 🙂", "line\nbreak \"quoted\" \\", "a\u2028b\u2029c", "<b>&amp;</b>", "bad \xff utf-8", "\u0000\x1f"}

var cloneContents = []string{
	``, `null`, `""`, `"plain"`, `"日本語"`, `"<b>"`, `"a&b"`, `"\u003cb\u003e"`, "\"a\u2028b\"", "\"a\u2029b\"", "\"\xff\"",
	` "space before"`, `"space after" `, `"half`, `half"`, `"`, `"a"b"`, "\"raw\nbreak\"", `"\q"`, `1`, `{}`, `[]`, `[{}]`, `{"a": [1, 2]}`,
	`[{"type":"text","text":"a"}]`, `[ {"type":"text", "text":"first","text":"second"} ]`, `[{"Type":"text","TEXT":"spelled"}]`, `{"type":"text","Text":"a","text":"b"}`,
	strings.Repeat("[", maxJSONNestingDepth-3) + strings.Repeat("]", maxJSONNestingDepth-3), strings.Repeat("[", maxJSONNestingDepth-2) + strings.Repeat("]", maxJSONNestingDepth-2), `[{"type":"image_url","image_url":{"url":"data:image/png;base64,AA=="}}]`,
}

func randomMessage(r *rand.Rand) Message {
	pick := func() string { return cloneTexts[r.IntN(len(cloneTexts))] }
	m := Message{Role: pick()}
	if r.IntN(3) == 0 {
		m.Name = pick()
	}
	if content := cloneContents[r.IntN(len(cloneContents))]; r.IntN(2) == 0 {
		m.Content = json.RawMessage(content)
	} else if r.IntN(8) > 0 {
		m.Content, _ = json.Marshal(pick())
	}
	switch r.IntN(20) { // a message with another field goes through JSON
	case 0:
		m.ToolCalls = []ToolCall{{ID: "c", Type: "function", Function: FunctionCall{Name: pick(), Arguments: `{"a":1}`}, ExtraContent: json.RawMessage(`{ "x" : 1 }`)}}
	case 1:
		m.ToolCalls = []ToolCall{}
	case 2:
		m.ToolCallID, m.Prefix = "id", true
	case 3:
		refusal := pick()
		m.Refusal, m.Audio = &refusal, &MessageAudio{ID: "a"}
	case 4:
		m.ThinkingBlocks, m.Reasoning, m.ReasoningContent = json.RawMessage(`[1]`), "r", "c"
	case 5:
		m.ReasoningDetails, m.Annotations, m.Images = json.RawMessage(`[{}]`), json.RawMessage(`[]`), json.RawMessage(`[2]`)
	case 6:
		m.FunctionCall = &FunctionCall{Name: "f"}
	}
	return m
}

func randomRequest(r *rand.Rand) *ChatCompletionRequest {
	req := &ChatCompletionRequest{Model: "m", TranslatedFrom: "google", HasUnknownMessageFields: r.IntN(2) == 0}
	if r.IntN(6) > 0 {
		req.Messages = []Message{}
		for range r.IntN(6) {
			req.Messages = append(req.Messages, randomMessage(r))
		}
	}
	if r.IntN(3) == 0 {
		temperature := r.Float64()
		req.Temperature, req.Stop, req.User = &temperature, json.RawMessage(`["a", "<b>"]`), cloneTexts[r.IntN(len(cloneTexts))]
		req.Tools = []Tool{{Type: "function", Function: ToolFunction{Name: "f", Parameters: json.RawMessage(`{ }`)}}}
	}
	switch r.IntN(12) {
	case 0:
		req.Extra = map[string]json.RawMessage{"metadata": json.RawMessage(`{ "k" : "<v>" }`), "store": json.RawMessage(`true`)}
	case 1:
		req.Extra = map[string]json.RawMessage{"messages": json.RawMessage(`[{"role":"system","content":"extra"}]`)}
	case 2:
		req.Extra = map[string]json.RawMessage{"Messages": json.RawMessage(`[1]`), "bad": json.RawMessage(`{`)}
	case 3:
		req.Extra = map[string]json.RawMessage{}
	}
	return req
}

// Checks read copies of a request. A copy made without JSON must be the one
// that JSON gives, byte for byte, and fail where that fails.
func TestCloneEqualsTheCopyThroughJSON(t *testing.T) {
	r := rand.New(rand.NewPCG(1, 2))
	direct, failed := 0, 0
	for range 60000 {
		req := randomRequest(r)
		want, wantErr := viaJSON(req)
		got, err := req.Clone()
		if (err == nil) != (wantErr == nil) {
			t.Fatalf("Clone error %v, through JSON %v: %+v", err, wantErr, req)
		}
		if err != nil {
			failed++
			continue
		}
		for _, m := range req.Messages {
			if m.onlyContent() {
				direct++
			}
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("Clone differs\n got %+v\nwant %+v", got, want)
		}
	}
	if direct < 1000 || failed < 1000 {
		t.Fatalf("the requests do not cover both ways: %d copied directly, %d failed", direct, failed)
	}
	if clone, err := (*ChatCompletionRequest)(nil).Clone(); clone != nil || err != nil {
		t.Fatalf("a nil request: %v, %v", clone, err)
	}
}

// fill sets v and everything in it to a value that is not its zero value.
func fill(t *testing.T, v reflect.Value) {
	t.Helper()
	if v.Type() == reflect.TypeFor[json.RawMessage]() {
		v.SetBytes([]byte(`{"text" : [ "<b>" ]}`))
		return
	}
	if v.Type() == reflect.TypeFor[ToolWords]() {
		return // it fills itself, and a copy has none
	}
	switch v.Kind() {
	case reflect.String:
		v.SetString("text <b>")
	case reflect.Bool:
		v.SetBool(true)
	case reflect.Int, reflect.Int64:
		v.SetInt(7)
	case reflect.Float64:
		v.SetFloat(0.5)
	case reflect.Pointer:
		v.Set(reflect.New(v.Type().Elem()))
		fill(t, v.Elem())
	case reflect.Slice:
		v.Set(reflect.MakeSlice(v.Type(), 2, 3))
		fill(t, v.Index(0))
		fill(t, v.Index(1))
	case reflect.Map:
		v.Set(reflect.MakeMap(v.Type()))
		value := reflect.New(v.Type().Elem()).Elem()
		fill(t, value)
		v.SetMapIndex(reflect.ValueOf("7"), value)
	case reflect.Struct:
		for i := range v.NumField() {
			if v.Field(i).CanSet() { // reflection cannot set the others
				fill(t, v.Field(i))
			}
		}
	default:
		t.Fatalf("fill does not know the kind of %s", v.Type())
	}
}

// memory adds the address of each list, map and pointer in v to seen.
func memory(v reflect.Value, seen map[uintptr]string, path string) {
	switch v.Kind() {
	case reflect.Pointer:
		if !v.IsNil() {
			seen[v.Pointer()] = path
			memory(v.Elem(), seen, path)
		}
	case reflect.Slice:
		if v.Cap() > 0 {
			seen[v.Pointer()] = path
		}
		for i := range v.Len() {
			memory(v.Index(i), seen, path+"[]")
		}
	case reflect.Map:
		if !v.IsNil() {
			seen[v.Pointer()] = path
		}
		for _, key := range v.MapKeys() {
			memory(v.MapIndex(key), seen, path+"{}")
		}
	case reflect.Struct:
		for i := range v.NumField() {
			memory(v.Field(i), seen, path+"."+v.Type().Field(i).Name)
		}
	}
}

// Every field of a request and of a message is in the copy as JSON gives it,
// and in memory of its own, also a field that is new.
func TestCloneCopiesEveryField(t *testing.T) {
	requests := map[string]*ChatCompletionRequest{"every field": {}}
	fill(t, reflect.ValueOf(requests["every field"]).Elem())
	for i := range reflect.TypeFor[Message]().NumField() {
		m := Message{Role: "user", Content: json.RawMessage(`"text"`)}
		field := reflect.ValueOf(&m).Elem().Field(i)
		fill(t, field)
		text := Message{Role: "user", Content: json.RawMessage(`"text"`), Name: "bob"}
		requests["message."+reflect.TypeFor[Message]().Field(i).Name] = &ChatCompletionRequest{Messages: []Message{text, m, text}}
	}
	for i := range reflect.TypeFor[ChatCompletionRequest]().NumField() {
		req := &ChatCompletionRequest{}
		fill(t, reflect.ValueOf(req).Elem().Field(i))
		requests["request."+reflect.TypeFor[ChatCompletionRequest]().Field(i).Name] = req
	}
	functions := &ChatCompletionRequest{}
	fill(t, reflect.ValueOf(&functions.Tools).Elem())
	for i := range functions.Tools {
		functions.Tools[i].Raw = nil // it is sent in place of the other fields
	}
	requests["request.Tools, functions"] = functions
	for name, req := range requests {
		got, err := req.Clone()
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		want, err := viaJSON(req)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		for i := range want.Messages { // the one field that JSON does not give
			want.Messages[i].Option, want.Messages[i].Sample = req.Messages[i].Option, req.Messages[i].Sample
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s:\n got %+v\nwant %+v", name, got, want)
		}
		sent, _ := json.Marshal(req)
		if copied, _ := json.Marshal(got); string(copied) != string(sent) {
			t.Errorf("%s: a field is not in the copy:\n got %s\nwant %s", name, copied, sent)
		}
		original, copied := map[uintptr]string{}, map[uintptr]string{}
		memory(reflect.ValueOf(req), original, "request")
		memory(reflect.ValueOf(got), copied, "request")
		for address, path := range copied {
			if other, shared := original[address]; shared {
				t.Errorf("%s: %s of the copy is %s of the request", name, path, other)
			}
		}
	}
}

// The lists of a request can be long, whatever its messages hold.
var cloneLists = map[string]func(i int) Message{
	"text":       func(int) Message { return Message{Role: "user", Content: json.RawMessage(`"a"`)} },
	"escaped":    func(int) Message { return Message{Role: "user", Content: json.RawMessage(`"<"`)} },
	"name":       func(int) Message { return Message{Role: "user", Name: "bob", Content: json.RawMessage(`"a"`)} },
	"no content": func(int) Message { return Message{} },
	"null":       func(int) Message { return Message{Role: "assistant", Content: json.RawMessage(`null`)} },
	"no parts":   func(int) Message { return Message{Role: "user", Content: json.RawMessage(`[]`)} },
	"parts": func(int) Message {
		return Message{Role: "user", Content: json.RawMessage(`[{"type":"text", "text":"a"}]`)}
	},
	"tool results": func(int) Message { return Message{Role: "tool", ToolCallID: "c", Content: json.RawMessage(`"a"`)} },
	"tool calls": func(int) Message {
		return Message{Role: "assistant", ToolCalls: []ToolCall{{ID: "c", Type: "function", Function: FunctionCall{Name: "f", Arguments: "{}"}}}}
	},
	"text and tool results in turn": func(i int) Message {
		if i%2 == 0 {
			return Message{Role: "user", Content: json.RawMessage(`"a"`)}
		}
		return Message{Role: "tool", ToolCallID: "c", Content: json.RawMessage(`"a"`)}
	},
	"first text, then tool results": func(i int) Message {
		if i < 10000 {
			return Message{Role: "user", Content: json.RawMessage(`"a"`)}
		}
		return Message{Role: "tool", ToolCallID: "c", Content: json.RawMessage(`"a"`)}
	},
}

func cloneList(message func(int) Message) *ChatCompletionRequest {
	req := &ChatCompletionRequest{Model: "m"}
	for i := range 20000 {
		req.Messages = append(req.Messages, message(i))
	}
	return req
}

func TestCloneOfALongListTakesLessThanJSON(t *testing.T) {
	allocated := func(f func() (*ChatCompletionRequest, error)) uint64 {
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		if _, err := f(); err != nil {
			t.Fatal(err)
		}
		runtime.ReadMemStats(&after)
		return after.TotalAlloc - before.TotalAlloc
	}
	for name, message := range cloneLists {
		req := cloneList(message)
		clone, throughJSON := allocated(req.Clone), allocated(func() (*ChatCompletionRequest, error) { return viaJSON(req) })
		t.Logf("%-30s %6.1f MB, through JSON %6.1f MB", name, float64(clone)/1e6, float64(throughJSON)/1e6)
		if clone > throughJSON {
			t.Errorf("%s: the copy allocates %d bytes, through JSON %d", name, clone, throughJSON)
		}
	}
}

func BenchmarkClone(b *testing.B) {
	for name, message := range cloneLists {
		req := cloneList(message)
		for way, clone := range map[string]func(*ChatCompletionRequest) (*ChatCompletionRequest, error){"json": viaJSON[ChatCompletionRequest], "clone": (*ChatCompletionRequest).Clone} {
			b.Run(name+"/"+way, func(b *testing.B) {
				b.ReportAllocs()
				for b.Loop() {
					if _, err := clone(req); err != nil {
						b.Fatal(err)
					}
				}
			})
		}
	}
}

// A copy of a long chat has no more entries than the chat has, however its
// messages are copied. See TestShortMessagesTakeLittleMemory.
func TestCloneOfShortMessagesTakesLittleMemory(t *testing.T) {
	const messages, most = 20_000, 120
	inUse := func() int64 {
		runtime.GC()
		runtime.GC()
		var m runtime.MemStats
		runtime.ReadMemStats(&m)
		return int64(m.HeapAlloc)
	}
	const image = `"content":[{"type":"image_url","image_url":{"url":"a"}}]}`
	for name, message := range map[string]string{
		"copied directly": `{"role":"user",` + image,
		"through JSON":    `{"role":"tool","tool_call_id":"c",` + image,
	} {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"messages":[`+strings.Repeat(message+",", messages-1)+message+`]}`), &req); err != nil {
			t.Fatal(err)
		}
		before := inUse()
		own, err := req.Clone()
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range own.Messages {
			m.ParsedContent()
		}
		list := int64(cap(own.Messages)) * int64(unsafe.Sizeof(Message{}))
		beside := (inUse() - before - list) / messages
		t.Logf("%s: %d bytes for each message beside the list", name, beside)
		if beside > most {
			t.Errorf("%s: %d bytes for each message beside the list, want at most %d", name, beside, most)
		}
		runtime.KeepAlive(&req)
		runtime.KeepAlive(own)
	}
}

// The marks of an option keep its message off the slow way through JSON.
func TestAMarkedMessageIsCopiedDirectly(t *testing.T) {
	m := Message{Role: "user", Content: []byte("\"a\""), Option: true, Sample: true}
	if !m.onlyContent() {
		t.Error("a marked message goes through JSON")
	}
}
