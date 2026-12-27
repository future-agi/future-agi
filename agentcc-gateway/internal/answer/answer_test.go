package answer

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"testing/iotest"
)

const tenMiB = 10 << 20

// filled is a JSON text of about size bytes: before, as many of entry(i) as
// fit, separated by commas, and after.
func filled(size int, before, after string, entry func(i int) string) string {
	var b strings.Builder
	b.WriteString(before)
	for i := 0; b.Len() < size-len(after)-2048; i++ {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(entry(i))
	}
	b.WriteString(after)
	return b.String()
}

func same(s string) func(int) string { return func(int) string { return s } }

func numbers(n int, format func(i int) string) string {
	all := make([]string, n)
	for i := range all {
		all[i] = format(i)
	}
	return "[" + strings.Join(all, ",") + "]"
}

func needs(t *testing.T, text string) int64 {
	t.Helper()
	s := &scan{}
	if _, err := s.Write([]byte(text)); err != nil {
		return MaxMemory + 1
	}
	return s.memory
}

// The largest real answers of each kind, as large as an answer may be. A
// changed weight that brings one of them near the limit fails here.
func TestTheLargestRealAnswersAreFarFromTheLimit(t *testing.T) {
	float := func(i int) string { return fmt.Sprintf("-0.0%07d", i*7919%10000000) }
	token := `{"token":" the","logprob":-0.00321,"bytes":[32,116,104,101]}`
	tests := []struct{ name, text string }{
		{"chat with logprobs and 20 top_logprobs", filled(tenMiB, `{"id":"x","choices":[{"index":0,"message":{"role":"assistant","content":"a"},"logprobs":{"content":[`, `]}}]}`,
			same(`{"token":" the","logprob":-0.00321,"bytes":[32,116,104,101],"top_logprobs":[`+strings.Repeat(token+",", 19)+token+`]}`))},
		{"completions with 5 logprobs", filled(tenMiB, `{"id":"x","choices":[{"text":"a","index":0,"logprobs":{"top_logprobs":[`, `]}}]}`,
			same(`{" the":-0.00321," a":-5.00321," an":-6.00321," this":-7.00321," that":-8.00321}`))},
		{"embeddings, 3,072 numbers for each input", filled(tenMiB, `{"object":"list","data":[`, `],"model":"m"}`,
			func(i int) string {
				return fmt.Sprintf(`{"object":"embedding","index":%d,"embedding":%s}`, i, numbers(3072, float))
			})},
		{"2,048 embeddings of 384 numbers", filled(tenMiB, `{"object":"list","data":[`, `],"model":"m"}`,
			func(i int) string {
				return fmt.Sprintf(`{"object":"embedding","index":%d,"embedding":%s}`, i, numbers(384, float))
			})},
		{"1,000 embeddings of 2,048 whole numbers", filled(8<<20, `{"embeddings":{"int8":[`, `]}}`,
			func(int) string { return numbers(2048, func(i int) string { return fmt.Sprint(i*37%256 - 128) }) })},
		{"Gemini embeddings", filled(tenMiB, `{"embeddings":[`, `]}`,
			func(int) string { return `{"values":` + numbers(3072, float) + `}` })},
		{"128 choices", filled(tenMiB, `{"id":"x","choices":[`, `]}`,
			func(i int) string {
				return fmt.Sprintf(`{"index":%d,"message":{"role":"assistant","content":"%s"},"finish_reason":"stop"}`, i, strings.Repeat("word ", 16000))
			})},
		{"chat with many tool calls", filled(tenMiB, `{"id":"x","choices":[{"message":{"role":"assistant","tool_calls":[`, `]}}]}`,
			func(i int) string {
				return fmt.Sprintf(`{"id":"call_%024d","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Paris\"}"}}`, i)
			})},
		{"Anthropic with many content blocks", filled(tenMiB, `{"id":"x","type":"message","content":[`, `]}`,
			func(i int) string {
				return fmt.Sprintf(`{"type":"tool_use","id":"toolu_%024d","name":"get_weather","input":{"city":"Paris"}}`, i)
			})},
		{"Responses with many items", filled(tenMiB, `{"id":"x","object":"response","output":[`, `]}`,
			func(i int) string {
				return fmt.Sprintf(`{"type":"message","id":"msg_%032d","status":"completed","role":"assistant","content":[{"type":"output_text","text":"Done.","annotations":[]}]}`, i)
			})},
		{"Gemini with grounding", filled(tenMiB, `{"candidates":[{"content":{"parts":[{"text":"a"}]},"groundingMetadata":{"groundingSupports":[`, `]}}]}`,
			same(`{"segment":{"startIndex":10,"endIndex":90,"text":"A sentence."},"groundingChunkIndices":[0,1,2],"confidenceScores":[0.9,0.8,0.7]}`))},
		{"rerank", filled(tenMiB, `{"id":"x","results":[`, `]}`,
			func(i int) string {
				return fmt.Sprintf(`{"index":%d,"relevance_score":0.98765,"document":{"text":"%s"}}`, i, strings.Repeat("word ", 40))
			})},
		{"transcription with words", filled(tenMiB, `{"text":"a","words":[`, `]}`,
			same(`{"word":"the","start":1234.5600000000,"end":1234.7800000000}`))},
		{"vLLM with the token ids of the prompt", filled(tenMiB, `{"id":"x","choices":[{"message":{"role":"assistant","content":"a"},"token_ids":[1,2]}],"prompt_token_ids":[`, `]}`,
			func(i int) string { return fmt.Sprint(i * 7919 % 150000) })},
		{"vLLM with a million token ids of the prompt", `{"choices":[],"prompt_token_ids":` + numbers(1_000_000, func(i int) string { return fmt.Sprint(i * 7919 % 150000) }) + `}`},
		{"vLLM with one logprob for each prompt token", filled(tenMiB, `{"choices":[],"prompt_logprobs":[null,`, `]}`,
			func(i int) string {
				return fmt.Sprintf(`{"%d":{"logprob":-0.0032153,"rank":1,"decoded_token":" the"}}`, i*7919%150000)
			})},
		{"vLLM with five logprobs for each prompt token", filled(tenMiB, `{"choices":[],"prompt_logprobs":[null,`, `]}`,
			func(i int) string {
				value := `"%d":{"logprob":-0.0032153,"rank":1,"decoded_token":" the"}`
				return fmt.Sprintf(`{`+strings.Repeat(value+`,`, 4)+value+`}`, i, i+1, i+2, i+3, i+4)
			})},
		{"Mistral with many parts", filled(tenMiB, `{"id":"x","choices":[{"message":{"role":"assistant","content":[`, `]}}]}`,
			same(`{"type":"thinking","thinking":[{"type":"text","text":"The next step."}]},{"type":"reference","reference_ids":[1,2]},{"type":"text","text":"It is so."}`))},
		{"list of 5,000 models", `{"object":"list","data":[` + strings.Repeat(`{"id":"vendor/model","object":"model","created":1700000000,"owned_by":"vendor","pricing":{"prompt":"0.1","completion":"0.2"},"supported_parameters":["tools","temperature","top_p"]},`, 4999) + `{"id":"m"}]}`},
		{"stream event with a picture", `{"id":"x","choices":[{"index":0,"delta":{"images":[{"image_url":{"url":"data:image/png;base64,` + strings.Repeat("A", tenMiB) + `"}}]}}]}`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			part := float64(needs(t, tt.text)) / MaxMemory
			t.Logf("%.1f MiB of text: %.0f %% of the limit", float64(len(tt.text))/(1<<20), 100*part)
			if part > 0.5 {
				t.Errorf("needs %.0f %% of the limit", 100*part)
			}
			if err := Check(tt.text); err != nil {
				t.Errorf("as an event of a stream: %v", err)
			}
		})
	}
}

func TestReadStopsAnAnswerThatNeedsTooMuchMemory(t *testing.T) {
	top := `{"id":"x","choices":[`
	inner := `{"id":"x","choices":[{"message":{"tool_calls":[`
	tests := []struct{ name, before, entry, after string }{
		{"empty objects near the top", top, `{}`, `]}`},
		{"numbers near the top", top, `1`, `]}`},
		{"negative numbers near the top", top, `-1`, `]}`},
		{"nulls near the top", top, `null`, `]}`},
		{"texts near the top", top, `""`, `]}`},
		{"lists near the top", top, `[]`, `]}`},
		{"spaces between the entries", top, " {\n} ", `]}`},
		{"the answer is a list", `[`, `{}`, `]`},
		{"numbers after the token ids", `{"prompt_token_ids":[1,2],"choices":[`, `1`, `]}`},
		{"numbers under a longer name", `{"prompt_token_ids2":[`, `1`, `]}`},
		{"numbers in a list after a text of that name", `["prompt_token_ids",[`, `1`, `]]`},
		{"numbers beside a text of that name", `{"a":"prompt_token_ids","choices":[`, `1`, `]}`},
		{"empty objects deeper", inner, `{}`, `]}}]}`},
		{"numbers as the parts of a content", `{"id":"x","choices":[{"message":{"content":[`, `1`, `]}}]}`},
		{"texts with brackets and quotes before the list", `{"a":"[{\"]}\\","choices":[`, `{}`, `]}`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			text := filled(tenMiB, tt.before, tt.after, same(tt.entry))
			data, err := Read(t.Context(), response(strings.NewReader(text)), tenMiB)
			if !errors.Is(err, ErrTooManyEntries) {
				t.Fatalf("read %d bytes, error %v", len(data), err)
			}
			if err := Check(text); !errors.Is(err, ErrTooManyEntries) {
				t.Fatalf("Check: %v", err)
			}
			if err := Check([]byte(text)); !errors.Is(err, ErrTooManyEntries) {
				t.Fatalf("Check of bytes: %v", err)
			}
		})
	}
}

// No decoder reads more levels than encoding/json does, so a walk over an answer that was
// read has an end too.
func TestReadStopsAnAnswerOfTooManyLevels(t *testing.T) {
	nested := func(levels int) string { return strings.Repeat("[", levels) + strings.Repeat("]", levels) }
	if _, err := Read(t.Context(), response(strings.NewReader(nested(MaxDepth))), tenMiB); err != nil {
		t.Errorf("%d levels: %v", MaxDepth, err)
	}
	if _, err := Read(t.Context(), response(strings.NewReader(nested(MaxDepth+1))), tenMiB); !errors.Is(err, ErrTooManyEntries) {
		t.Errorf("%d levels: %v", MaxDepth+1, err)
	}
	var v any
	if err := json.Unmarshal([]byte(nested(MaxDepth)), &v); err != nil {
		t.Errorf("encoding/json refuses %d levels: %v", MaxDepth, err)
	}
	if err := json.Unmarshal([]byte(nested(MaxDepth+1)), &v); err == nil {
		t.Errorf("encoding/json reads %d levels", MaxDepth+1)
	}
}

func TestTheScanStaysStopped(t *testing.T) {
	s := &scan{}
	if _, err := s.Write([]byte(strings.Repeat("[", MaxDepth+1))); !errors.Is(err, ErrTooManyEntries) {
		t.Fatalf("got %v", err)
	}
	if n, err := s.Write([]byte("]")); n != 0 || !errors.Is(err, ErrTooManyEntries) {
		t.Errorf("took %d bytes more, %v", n, err)
	}
}

func TestReadIsTheTextUpToItsLimit(t *testing.T) {
	text := `{"choices":[{"message":{"content":"a \"b\" [c]"}}]}`
	for max, want := range map[int64]string{1000: text, int64(len(text)): text, 10: text[:10]} {
		got, err := Read(t.Context(), response(iotest.OneByteReader(strings.NewReader(text))), max)
		if err != nil || string(got) != want {
			t.Errorf("max %d: %q, %v", max, got, err)
		}
	}
	broken := errors.New("reset")
	if _, err := Read(t.Context(), response(io.MultiReader(strings.NewReader(text), iotest.ErrReader(broken))), 1000); !errors.Is(err, broken) {
		t.Errorf("a failed read: %v", err)
	}
}

// How the bytes arrive changes nothing: an entry, a text or an escape can be
// cut at any byte.
func TestTheCountIsTheSameForEveryCut(t *testing.T) {
	text := `{"a":[1,-2.5e3,{"b":[null,"x\\",["\"[,:"]]} , [], true],"c":{"d":{}},"prompt_token_ids" : [12,3,[4],null]}`
	want := needs(t, text)
	// The list of a: five entries. The list of b: null, a text and a list. The
	// innermost list: a text. The token ids: two numbers, a list with a number, a null.
	// Five keys; the values that open are the whole, the list of a, the list of b, the
	// object of c, the object of d and the token ids.
	exact := int64(5*topEntryMemory + 3*entryMemory[4] + entryMemory[5] + 2*deepNumberMemory + 2*topEntryMemory + numberMemory[3] + 5*keyMemory + 6*valueMemory)
	if want != exact {
		t.Errorf("counted %d, want %d", want, exact)
	}
	for cut := range len(text) {
		s := &scan{}
		_, _ = s.Write([]byte(text[:cut]))
		_, _ = s.Write([]byte(text[cut:]))
		if s.memory != want || len(s.open) != 0 {
			t.Fatalf("cut at %d: %d, want %d, %d open", cut, s.memory, want, len(s.open))
		}
	}
}

func TestNumbersOfAnEmbeddingCostLittle(t *testing.T) {
	embedding := `{"data":[{"embedding":` + numbers(1000, same("0.5")) + `}]}`
	if got, most := needs(t, embedding), int64(1000*numberMemory[4]+2*topEntryMemory); got > most {
		t.Errorf("1,000 numbers count %d, at most %d", got, most)
	}
}

func TestSmallIsRight(t *testing.T) {
	worst := `[` + strings.Repeat("1,", smallEvent/2)
	if got := needs(t, worst); got > MaxMemory {
		t.Error("a text that Small accepts needs more than the limit")
	}
	if Small(len(worst) + 4096) {
		t.Error("Small accepts more than it says")
	}
}

func TestDecode(t *testing.T) {
	var got struct {
		Data []struct{ ID string }
	}
	if err := Decode(strings.NewReader(`{"data":[{"id":"a"}]} trailing`), 100, &got); err != nil || len(got.Data) != 1 || got.Data[0].ID != "a" {
		t.Errorf("%+v, %v", got, err)
	}
	exact := `{"data":[]}`
	if err := Decode(strings.NewReader(exact), int64(len(exact)), &got); err != nil {
		t.Errorf("an answer of exactly the limit: %v", err)
	}
	if err := Decode(strings.NewReader(exact), int64(len(exact))-1, &got); !errors.Is(err, ErrTooLarge) {
		t.Errorf("an answer above the limit: %v", err)
	}
	if err := Decode(strings.NewReader(filled(tenMiB, `[`, `]`, same("{}"))), tenMiB, &got); !errors.Is(err, ErrTooManyEntries) {
		t.Errorf("an answer of many entries: %v", err)
	}
	if err := Decode(strings.NewReader(`{"data":[`), 100, &got); err == nil {
		t.Error("a cut answer was accepted")
	}
	// The other side may keep the connection open, or end it badly, after its answer.
	if err := Decode(io.MultiReader(strings.NewReader(exact), iotest.ErrReader(errors.New("reset"))), 100, &got); err != nil {
		t.Errorf("waited for more than the answer: %v", err)
	}
}

func BenchmarkRead(b *testing.B) {
	text := filled(tenMiB, `{"data":[`, `]}`, func(int) string {
		return `{"embedding":` + numbers(3072, func(i int) string { return fmt.Sprintf("-0.0%07d", i*7919%10000000) }) + `}`
	})
	b.Run("counted", func(b *testing.B) {
		b.SetBytes(int64(len(text)))
		for range b.N {
			_, _ = Read(b.Context(), response(strings.NewReader(text)), tenMiB)
		}
	})
	b.Run("plain", func(b *testing.B) {
		b.SetBytes(int64(len(text)))
		for range b.N {
			_, _ = io.ReadAll(io.LimitReader(strings.NewReader(text), tenMiB))
		}
	})
}

// response is the answer whose body is text and whose length is not known.
func response(text io.Reader) *http.Response {
	return &http.Response{Body: io.NopCloser(text), ContentLength: -1}
}
