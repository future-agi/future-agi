package cohere

import (
	"encoding/json"
	"testing"
)

// Cohere describes its counts as doubles. One in a form that is no count costs neither
// the others nor the end of the stream that it comes with, in the present place of the
// usage and in the older one.
func TestAStreamEndsWithAnyUsage(t *testing.T) {
	const none = -1
	for usage, want := range map[string][3]int{ // input, output, and how much of the input was cached
		`{"tokens":{"input_tokens":10.0,"output_tokens":5.0}}`:                                {10, 5, 0},
		`{"tokens":{"input_tokens":"10","output_tokens":[]}}`:                                 {10, none, 0},
		`{"tokens":[],"billed_units":{"input_tokens":9.0,"output_tokens":4}}`:                 {9, 4, 0},
		`{"tokens":{"output_tokens":5},"billed_units":{"input_tokens":9,"search_units":1.0}}`: {9, 5, 0},
		`{"tokens":{"input_tokens":300,"output_tokens":5},"cached_tokens":200.0}`:             {300, 5, 200},
		`{"tokens":{"input_tokens":300.0,"output_tokens":5},"cached_tokens":"200"}`:           {300, 5, 200},
		`{"tokens":{"input_tokens":300,"output_tokens":5},"cached_tokens":[]}`:                {300, 5, 0},
		`{"tokens":null}`: {none, none, 0},
		`"none"`:          {none, none, 0},
	} {
		for _, event := range []string{
			`{"type":"message-end","finish_reason":"COMPLETE","usage":` + usage + `}`,
			`{"type":"message-end","delta":{"finish_reason":"COMPLETE","usage":` + usage + `}}`,
		} {
			chunk, done, err := newStreamState("command-a").parseStreamData(event)
			if err != nil || !done || chunk == nil || *chunk.Choices[0].FinishReason != "stop" {
				t.Errorf("%s: done %t, %v: %+v", event, done, err, chunk)
				continue
			}
			got := [3]int{none, none, chunk.Usage.CachedTokens()}
			if chunk.Usage.HasPromptTokens() {
				got[0] = chunk.Usage.PromptTokens
			}
			if chunk.Usage.HasCompletionTokens() {
				got[1] = chunk.Usage.CompletionTokens
			}
			if got != want {
				t.Errorf("%s: %v tokens, want %v", event, got, want)
			}
		}
	}
	var answer cohereResponse
	if err := json.Unmarshal([]byte(`{"id":"c","finish_reason":"COMPLETE","usage":{"tokens":{"input_tokens":10.0,"output_tokens":{}}}}`), &answer); err != nil || answer.Usage.toUsage().PromptTokens != 10 {
		t.Errorf("a whole answer: %v, %+v", err, answer.Usage)
	}
}
