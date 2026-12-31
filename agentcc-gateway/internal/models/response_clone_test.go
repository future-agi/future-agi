package models

import (
	"bytes"
	"encoding/json"
	"math/rand/v2"
	"reflect"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/testutil/allocated"
)

// answerViaJSON is the copy that Clone of an answer must equal.
func answerViaJSON(resp *ChatCompletionResponse) (*ChatCompletionResponse, error) {
	out, err := viaJSON(resp)
	if err != nil {
		return nil, err
	}
	for i := range min(len(out.Choices), len(resp.Choices)) { // no JSON has them
		out.Choices[i].MessageTexts = append([]string(nil), resp.Choices[i].MessageTexts...)
	}
	return out, nil
}

func randomAnswer(r *rand.Rand) *ChatCompletionResponse {
	pick := func() string { return cloneTexts[r.IntN(len(cloneTexts))] }
	piece := func() string { return encodedPieces[r.IntN(len(encodedPieces))] }
	resp := &ChatCompletionResponse{ID: "id", Object: "chat.completion", Created: 7, Model: pick(), SchemaMissed: r.IntN(2) == 0}
	if r.IntN(8) > 0 {
		resp.Choices = []Choice{}
		for i := range r.IntN(4) {
			c := Choice{Index: i, Message: randomMessage(r), FinishReason: "stop"}
			if r.IntN(2) == 0 {
				c.Message.Content = json.RawMessage(`"` + piece() + piece() + `"`)
			}
			switch r.IntN(8) {
			case 0:
				c.Message.Content = nil
			case 1:
				c.Message.Content = json.RawMessage{}
			case 2:
				logprobs := json.RawMessage(`{ "content" : [ { "token" : "<b>", "logprob" : -0.5 } ] }`)
				c.Logprobs = &logprobs
			case 3:
				c.MessageTexts = []string{pick(), pick(), pick()}
			}
			resp.Choices = append(resp.Choices, c)
		}
	}
	if r.IntN(3) == 0 {
		resp.Usage = &Usage{PromptTokens: 3, CompletionTokens: r.IntN(3), TotalTokens: 5}
	}
	other := json.RawMessage(`[{"index":4,"message":{"role":"assistant","content":"other"}},{},{},{},{}]`)
	switch r.IntN(16) {
	case 0:
		resp.Extra = map[string]json.RawMessage{"citations": json.RawMessage(`[ "https://user:pass@example.com/<a>" ]`)}
	case 1:
		resp.Extra = map[string]json.RawMessage{"choices": other}
	case 2:
		resp.Extra = map[string]json.RawMessage{"Choices": other}
	case 3:
		resp.Extra = map[string]json.RawMessage{"choice\u017f": other} // decoding takes it for choices, after them
	case 4:
		resp.Extra = map[string]json.RawMessage{"bad": json.RawMessage(`{`)}
	}
	return resp
}

// Checks read copies of an answer. A text that is copied without JSON must be the one
// that JSON gives, byte for byte, and fail where that fails.
func TestCloneOfAnAnswerEqualsTheCopyThroughJSON(t *testing.T) {
	r := rand.New(rand.NewPCG(3, 4))
	copied, failed := 0, 0
	for range 60000 {
		resp := randomAnswer(r)
		before, _ := json.Marshal(resp)
		want, wantErr := answerViaJSON(resp)
		got, err := resp.Clone()
		if (err == nil) != (wantErr == nil) {
			t.Fatalf("Clone error %v, through JSON %v: %+v", err, wantErr, resp)
		}
		if after, _ := json.Marshal(resp); !bytes.Equal(before, after) {
			t.Fatalf("the copy changed the answer:\n now %s\nwas %s", after, before)
		}
		if err != nil {
			failed++
			continue
		}
		copied += len(resp.Choices)
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("Clone differs\n got %+v\nwant %+v", got, want)
		}
	}
	if copied < 10000 || failed < 1000 {
		t.Fatalf("the answers do not cover both ways: %d choices copied, %d answers failed", copied, failed)
	}
	if clone, err := (*ChatCompletionResponse)(nil).Clone(); clone != nil || err != nil {
		t.Fatalf("a nil answer: %v, %v", clone, err)
	}
}

// encodedPieces are what a text can have between its quotes, and what it cannot.
var encodedPieces = []string{
	"plain", " ", "\x7f", "日本語 🙂", "é", `\n`, `\"`, `\\`, `\/`, `\b\f\r\t`, `\u003c`, `\u2028`, `\uD83D\ude42`, `\uD83D`, `\u00Ff`,
	"<", ">", "&", "\u2028", "\u2029", "\u2027", "\u202a", "\xe2", "\xe2\x80", "\xff", "\n", "\x00", "\x1f",
	`"`, `\`, `\q`, `\u`, `\u12`, `\u123`, `\u12g4`, `\u@123`, `\U0041`, "{", "é\\",
}

func checkEncodedText(t *testing.T, content []byte) (asItIs bool) {
	t.Helper()
	before := bytes.Clone(content)
	want, wantErr := json.Marshal(json.RawMessage(content))
	got, err := encodedText(content)
	if (err == nil) != (wantErr == nil) || !bytes.Equal(got, want) {
		t.Fatalf("the copy of %q is %q, error %v; JSON gives %q, error %v", content, got, err, want, wantErr)
	}
	if !bytes.Equal(content, before) {
		t.Fatalf("the copy changed %q to %q", before, content)
	}
	if asItIs = isEncodedText(content); asItIs != (wantErr == nil && len(before) > 0 && before[0] == '"' && bytes.Equal(want, before)) {
		t.Fatalf("%q is copied as it is: %v; JSON gives %q, error %v", content, asItIs, want, wantErr)
	}
	if asItIs && (&got[0] != &content[0] || cap(got) != len(got)) {
		t.Fatalf("%q is copied, or has room for %d bytes more", content, cap(got)-len(got))
	}
	return asItIs
}

// A text is copied as it is when JSON would not change it, and only then.
func TestEncodedTextIsTheOneThatJSONGives(t *testing.T) {
	r := rand.New(rand.NewPCG(5, 6))
	asItIs := 0
	for _, content := range cloneContents {
		checkEncodedText(t, []byte(content))
	}
	for _, first := range encodedPieces {
		for _, second := range encodedPieces {
			checkEncodedText(t, []byte(`"`+first+second+`"`))
			checkEncodedText(t, []byte(`"`+first+second))
		}
	}
	for range 60000 {
		text := []byte(`"`)
		for range r.IntN(6) {
			text = append(text, encodedPieces[r.IntN(len(encodedPieces))]...)
		}
		if checkEncodedText(t, append(text, []string{`"`, `"`, `"`, "", `" `, `""`}[r.IntN(6)]...)) {
			asItIs++
		}
	}
	if asItIs < 5000 || asItIs > 55000 {
		t.Errorf("%d of 60000 texts were copied as they are, want many that are and many that are not", asItIs)
	}
}

func FuzzEncodedText(f *testing.F) {
	for _, piece := range encodedPieces {
		f.Add([]byte(`"` + piece + `"`))
	}
	f.Fuzz(func(t *testing.T, content []byte) {
		checkEncodedText(t, content)
		checkEncodedText(t, append(append([]byte(`"`), content...), '"'))
	})
}

// A content that JSON can only just nest is copied, and one level more is an error.
func TestCloneOfADeepAnswerFailsWhereJSONFails(t *testing.T) {
	copies := 0
	for depth := 9990; depth <= 10001; depth++ {
		content := json.RawMessage(strings.Repeat("[", depth) + strings.Repeat("]", depth))
		resp := &ChatCompletionResponse{Choices: []Choice{{Message: Message{Role: "assistant", Content: content}}}}
		_, wantErr := answerViaJSON(resp)
		got, err := resp.Clone()
		if (err == nil) != (wantErr == nil) {
			t.Fatalf("%d levels: Clone error %v, through JSON %v", depth, err, wantErr)
		}
		if err == nil {
			copies++
			if !bytes.Equal(got.Choices[0].Message.Content, content) {
				t.Errorf("%d levels: another content", depth)
			}
		}
	}
	if copies == 0 || copies == 12 {
		t.Errorf("%d of 12 answers were copied, want some that are and some that are not", copies)
	}
}

// Every field of an answer, of a choice and of a message is in the copy as JSON gives it,
// and in memory of its own, also a field that is new. Only a content that is one text is
// the same.
func TestCloneOfAnAnswerCopiesEveryField(t *testing.T) {
	text := Choice{Message: Message{Role: "assistant", Content: json.RawMessage(`"text"`)}, MessageTexts: []string{"te", "xt"}}
	answers := map[string]*ChatCompletionResponse{"every field": {}}
	fill(t, reflect.ValueOf(answers["every field"]).Elem())
	for i := range reflect.TypeFor[ChatCompletionResponse]().NumField() {
		resp := &ChatCompletionResponse{}
		fill(t, reflect.ValueOf(resp).Elem().Field(i))
		answers["answer."+reflect.TypeFor[ChatCompletionResponse]().Field(i).Name] = resp
	}
	for i := range reflect.TypeFor[Choice]().NumField() {
		c := text
		fill(t, reflect.ValueOf(&c).Elem().Field(i))
		answers["choice."+reflect.TypeFor[Choice]().Field(i).Name] = &ChatCompletionResponse{Choices: []Choice{text, c, text}}
	}
	for i := range reflect.TypeFor[Message]().NumField() {
		c := text
		fill(t, reflect.ValueOf(&c.Message).Elem().Field(i))
		answers["message."+reflect.TypeFor[Message]().Field(i).Name] = &ChatCompletionResponse{Choices: []Choice{text, c, text}}
	}
	var decoded ChatCompletionResponse // with a field of the usage that reflection cannot set
	if err := json.Unmarshal([]byte(`{"usage":{"prompt_tokens":1,"cache_creation":{"new":1}},"choices":[{"message":{"content":"text"}}]}`), &decoded); err != nil {
		t.Fatal(err)
	}
	answers["a decoded answer"] = &decoded
	for name, resp := range answers {
		got, err := resp.Clone()
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		want, err := answerViaJSON(resp)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s:\n got %+v\nwant %+v", name, got, want)
		}
		original, copied := map[uintptr]string{}, map[uintptr]string{}
		memory(reflect.ValueOf(resp), original, "answer")
		memory(reflect.ValueOf(got), copied, "answer")
		for address, path := range copied {
			if other, shared := original[address]; shared && (path != other || !strings.HasSuffix(path, ".Message.Content")) {
				t.Errorf("%s: %s of the copy is %s of the answer", name, path, other)
			}
		}
	}
}

// Checks that run at the same time copy one answer: a copy writes nothing into it.
func TestCopiesOfAnAnswerAreMadeAtTheSameTime(t *testing.T) {
	resp := answerOfText(1000)
	resp.Choices[0].MessageTexts = []string{"te", "xt"}
	want, err := answerViaJSON(resp)
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() {
			for range 200 {
				if got, err := resp.Clone(); err != nil || !reflect.DeepEqual(got, want) {
					t.Errorf("another answer, error %v", err)
					return
				}
			}
		})
	}
	wg.Wait()
}

func answerOfText(size int) *ChatCompletionResponse {
	return answerOf("Words of an answer, \"quoted\".\n", size)
}

func answerOf(line string, size int) *ChatCompletionResponse {
	content, _ := json.Marshal(strings.Repeat(line, size/len(line)))
	return &ChatCompletionResponse{Choices: []Choice{{Message: Message{Role: "assistant", Content: content}, FinishReason: "stop"}}}
}

// answerLines are a line of each kind of text that an answer can have.
var answerLines = map[string]string{
	"plain":     "Words of an answer without a quote. ",
	"escapes":   "Words of an answer, \"quoted\".\n",
	"html":      "if a < b && b > c { return <b>d</b> } ",
	"not ascii": "日本語の答え、naïve café “quoted” — ",
}

// The text of an answer is not written again for a copy, also when it has escapes.
func TestCloneOfALongAnswerDoesNotWriteItsText(t *testing.T) {
	for name, line := range answerLines {
		resp := answerOf(line, 1<<20)
		if !isEncodedText(resp.Choices[0].Message.Content) {
			t.Errorf("%s: the text is not copied as it is", name)
		}
		got := allocated.PerByte(len(resp.Choices[0].Message.Content), func() {
			if _, err := resp.Clone(); err != nil {
				t.Fatal(err)
			}
		})
		t.Logf("%s: %.1f bytes for each byte of the text", name, got)
		if got > 0.1 {
			t.Errorf("%s: the copy takes %.1f bytes for each byte of the text, want none", name, got)
		}
	}
}

func BenchmarkCloneOfAnAnswer(b *testing.B) {
	for size, bytes := range map[string]int{"1 MB": 1 << 20, "9 MB": 9 << 20} {
		for name, line := range answerLines {
			resp := answerOf(line, bytes)
			for way, clone := range map[string]func(*ChatCompletionResponse) (*ChatCompletionResponse, error){"json": answerViaJSON, "clone": (*ChatCompletionResponse).Clone} {
				b.Run(size+"/"+name+"/"+way, func(b *testing.B) {
					b.ReportAllocs()
					for b.Loop() {
						if _, err := clone(resp); err != nil {
							b.Fatal(err)
						}
					}
				})
			}
		}
	}
}
