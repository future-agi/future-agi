package common

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestAStreamIsBrokenWhenItBroughtOutputAndNoEnd(t *testing.T) {
	left, leave := context.WithCancel(context.Background())
	leave()
	const role, text = `{"choices":[{"delta":{"role":"assistant","content":""}}]}`, `{"choices":[{"delta":{"content":"a"}}]}`
	const end = `{"choices":[{"delta":{},"finish_reason":"stop"}]}`
	for name, tc := range map[string]struct {
		ctx    context.Context
		chunks []string
		broken bool
	}{
		"a text":                 {context.Background(), []string{role, text}, true},
		"thoughts":               {context.Background(), []string{`{"choices":[{"delta":{"reasoning_content":"hm"}}]}`}, true},
		"the name of a call":     {context.Background(), []string{`{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"run","arguments":""}}]}}]}`}, true},
		"a custom call's text":   {context.Background(), []string{`{"choices":[{"delta":{"tool_calls":[{"index":0,"custom":{"input":"print"}}]}}]}`}, true},
		"an empty finish_reason": {context.Background(), []string{text, `{"choices":[{"delta":{},"finish_reason":""}]}`}, true},
		"the end":                {context.Background(), []string{text, end}, false},
		"a usage after the end":  {context.Background(), []string{text, end, `{"choices":[],"usage":{"prompt_tokens":1}}`}, false},
		"no output":              {context.Background(), []string{role, `{"choices":[],"usage":{"prompt_tokens":1}}`}, false},
		"nothing":                {context.Background(), nil, false},
		"the caller left":        {left, []string{text}, false},
	} {
		var stream StreamEnd
		for _, c := range tc.chunks {
			var chunk models.StreamChunk
			if err := json.Unmarshal([]byte(c), &chunk); err != nil {
				t.Fatal(err)
			}
			stream.Sees(&chunk)
		}
		if err := stream.Err(tc.ctx); (err != nil) != tc.broken || tc.broken && !err.StreamEnded() {
			t.Errorf("%s: the error is %v, want one: %t", name, err, tc.broken)
		}
	}
}
