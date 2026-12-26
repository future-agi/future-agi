package models

import (
	"encoding/json"
	"testing"
)

// The three pieces of a stream with reasoning, as Mistral's page shows them, and what a
// piece is otherwise.
func TestAPieceOfAStreamWhoseContentIsAList(t *testing.T) {
	str := func(s string) *string { return &s }
	for _, tc := range []struct {
		name, delta     string
		text, reasoning *string
		fails           bool
	}{
		{"thinking", `{"role":"assistant","content":[{"type":"thinking","thinking":[{"type":"text","text":"17 times "},{"type":"text","text":"20"}]}]}`, nil, str("17 times 20"), false},
		{"the end of it with the first text", `{"content":[{"type":"thinking","thinking":[{"type":"text","text":" is 340."}],"closed":true},{"type":"text","text":"17 * 23"}]}`, str("17 * 23"), str(" is 340."), false},
		{"text", `{"content":" = 391."}`, str(" = 391."), nil, false},
		{"a text with its source", `{"content":[{"type":"text","text":"a"},{"type":"reference","reference_ids":[1]}]}`, str("a"), nil, false},
		{"an empty list", `{"content":[]}`, nil, nil, false},
		{"none", `{"tool_calls":[{"index":0,"id":"c"}]}`, nil, nil, false},
		{"a text beside another kind of part", `{"content":[{"type":"text","text":"Look: "},{"type":"image_url","image_url":"x"}]}`, str("Look: "), nil, false},
		{"another kind of part alone", `{"content":[{"type":"image_url"}]}`, nil, nil, false},
		{"a bare string", `{"content":["a",{"type":"text","text":"b"},7]}`, str("ab"), nil, false},
		{"another fault", `{"content":[{"type":"text","text":"a"}],"role":7}`, nil, nil, true},
	} {
		var got Delta
		err := json.Unmarshal([]byte(tc.delta), &got)
		if (err != nil) != tc.fails {
			t.Errorf("%s: %v", tc.name, err)
			continue
		}
		same := func(a, b *string) bool { return (a == nil) == (b == nil) && (a == nil || *a == *b) }
		if !same(got.Content, tc.text) || !same(got.ReasoningContent, tc.reasoning) {
			t.Errorf("%s: %+v", tc.name, got)
		}
	}
	var chunk StreamChunk
	if err := json.Unmarshal([]byte(`{"id":"c","choices":[{"index":0,"delta":{"content":[{"type":"text","text":"a"}],"tool_calls":[{"index":0,"id":"c1"}]},"finish_reason":"tool_calls"}],"usage":{"total_tokens":3}}`), &chunk); err != nil {
		t.Fatal(err)
	}
	if c := chunk.Choices[0]; *c.Delta.Content != "a" || len(c.Delta.ToolCalls) != 1 || *c.FinishReason != "tool_calls" || chunk.Usage.TotalTokens != 3 {
		t.Errorf("what stands beside the list is lost: %+v", chunk)
	}
}

func TestJoinAnswerParts(t *testing.T) {
	const list = `[{"type":"thinking","thinking":[{"type":"text","text":"hm"}]},{"type":"text","text":"a"},{"type":"text","text":"b"}]`
	for content, want := range map[string]string{list: `"ab"`, `"a"`: `"a"`, `null`: `null`, `[]`: `[]`, `[{"type":"image_url"}]`: `[{"type":"image_url"}]`,
		`[{"type":"text","text":"Look: "},{"type":"image_url"}]`: `"Look: "`} {
		resp := &ChatCompletionResponse{Choices: []Choice{{Message: Message{Content: json.RawMessage(content)}}}}
		resp.JoinAnswerParts()
		if m := resp.Choices[0].Message; string(m.Content) != want || (m.ReasoningContent == "hm") != (content == list) {
			t.Errorf("%s: %s, reasoning %q", content, m.Content, m.ReasoningContent)
		}
	}
	if got := AnswerText(json.RawMessage(list)); got != "ab" {
		t.Errorf("AnswerText = %q", got)
	}
	if got := AnswerText(json.RawMessage(`[{"type":"image_url"}]`)); got != `[{"type":"image_url"}]` {
		t.Errorf("AnswerText without a text = %q", got)
	}
}
