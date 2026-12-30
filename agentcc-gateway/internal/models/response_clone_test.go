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
	resp := &ChatCompletionResponse{ID: "id", Object: "chat.completion", Created: 7, Model: pick(), SchemaMissed: r.IntN(2) == 0}
	if r.IntN(8) > 0 {
		resp.Choices = []Choice{}
		for i := range r.IntN(4) {
			c := Choice{Index: i, Message: randomMessage(r), FinishReason: "stop"}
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
// and in memory of its own, also a field that is new.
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
			if other, shared := original[address]; shared {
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
	content, _ := json.Marshal(strings.Repeat("Words of an answer, \"quoted\".\n", size/31))
	return &ChatCompletionResponse{Choices: []Choice{{Message: Message{Role: "assistant", Content: content}, FinishReason: "stop"}}}
}

// The text of an answer is written once for a copy.
func TestCloneOfALongAnswerWritesItsTextOnce(t *testing.T) {
	resp := answerOfText(1 << 20)
	got := allocated.PerByte(len(resp.Choices[0].Message.Content), func() {
		if _, err := resp.Clone(); err != nil {
			t.Fatal(err)
		}
	})
	t.Logf("%.1f bytes for each byte of the text", got)
	if got > 4 {
		t.Errorf("the copy takes %.1f bytes for each byte of the text, want 4 at most", got)
	}
}

func BenchmarkCloneOfAnAnswer(b *testing.B) {
	for name, size := range map[string]int{"1 MB": 1 << 20, "9 MB": 9 << 20} {
		resp := answerOfText(size)
		for way, clone := range map[string]func(*ChatCompletionResponse) (*ChatCompletionResponse, error){"json": answerViaJSON, "clone": (*ChatCompletionResponse).Clone} {
			b.Run(name+"/"+way, func(b *testing.B) {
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
