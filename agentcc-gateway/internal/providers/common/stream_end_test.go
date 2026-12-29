package common

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"syscall"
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

func TestAStreamIsBrokenUntilEveryChoiceIsFinished(t *testing.T) {
	const first, second = `{"choices":[{"index":0,"delta":{"content":"a"}}]}`, `{"choices":[{"index":1,"delta":{"content":"b"}}]}`
	const firstEnd, secondEnd = `{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`, `{"choices":[{"index":1,"delta":{},"finish_reason":"length"}]}`
	const bothEnd = `{"choices":[{"index":0,"delta":{},"finish_reason":"stop"},{"index":1,"delta":{},"finish_reason":"stop"}]}`
	const secondRole = `{"choices":[{"index":1,"delta":{"role":"assistant"}}]}`
	const usage = `{"choices":[],"usage":{"prompt_tokens":1}}`
	for _, tc := range []struct {
		name   string
		chunks []string
		broken bool
	}{
		{"neither choice is finished", []string{first, second}, true},
		{"only the first is finished", []string{first, second, firstEnd}, true},
		{"only the second is finished", []string{first, second, secondEnd}, true},
		{"a usage after one finish", []string{first, second, firstEnd, usage}, true},
		{"more of the other after one finish", []string{first, firstEnd, second}, true},
		{"one finish and no output", []string{secondRole, firstEnd}, true},
		{"both are finished", []string{first, second, firstEnd, secondEnd}, false},
		{"both are finished in one chunk", []string{first, second, bothEnd}, false},
		{"a usage after both", []string{first, second, firstEnd, secondEnd, usage}, false},
	} {
		var stream StreamEnd
		for _, c := range tc.chunks {
			var chunk models.StreamChunk
			if err := json.Unmarshal([]byte(c), &chunk); err != nil {
				t.Fatal(err)
			}
			stream.Sees(&chunk)
		}
		err := stream.Err(context.Background())
		if (err != nil) != tc.broken || tc.broken && (!err.StreamEnded() || err.Status != http.StatusBadGateway) {
			t.Errorf("%s: the error is %v, want a 502: %t", tc.name, err, tc.broken)
		}
		if stream.Complete() == tc.broken {
			t.Errorf("%s: the answer is complete: %t, want %t", tc.name, tc.broken, !tc.broken)
		}
	}
}

func TestAFailedReadIsNoErrorOfAWholeAnswer(t *testing.T) {
	left, leave := context.WithCancel(context.Background())
	leave()
	const text, end = `{"choices":[{"index":0,"delta":{"content":"a"}}]}`, `{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`
	const second, secondEnd = `{"choices":[{"index":1,"delta":{"content":"b"}}]}`, `{"choices":[{"index":1,"delta":{},"finish_reason":"length"}]}`
	const usage = `{"choices":[],"usage":{"prompt_tokens":1}}`
	for _, tc := range []struct {
		name   string
		ctx    context.Context
		chunks []string
		err    error
		failed bool
	}{
		{"before any chunk", context.Background(), nil, syscall.ECONNRESET, true},
		{"in the answer", context.Background(), []string{text}, syscall.ECONNRESET, true},
		{"after the end", context.Background(), []string{text, end}, syscall.ECONNRESET, false},
		{"after the usage", context.Background(), []string{text, end, usage}, io.ErrUnexpectedEOF, false},
		{"after the end of one choice of two", context.Background(), []string{text, second, end}, syscall.ECONNRESET, true},
		{"after the end of both choices", context.Background(), []string{text, second, end, secondEnd}, syscall.ECONNRESET, false},
		{"a timeout after the end", context.Background(), []string{text, end}, os.ErrDeadlineExceeded, true},
		{"the caller left", left, []string{text}, context.Canceled, false},
	} {
		var stream StreamEnd
		for _, c := range tc.chunks {
			var chunk models.StreamChunk
			if err := json.Unmarshal([]byte(c), &chunk); err != nil {
				t.Fatal(err)
			}
			stream.Sees(&chunk)
		}
		if failed := stream.ReadFailed(tc.ctx, tc.err); failed != tc.failed {
			t.Errorf("%s: the read failed the stream: %t, want %t", tc.name, failed, tc.failed)
		}
	}
}
