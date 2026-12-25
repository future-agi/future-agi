package server

import (
	"fmt"
	"net/http"
	"strings"
	"testing"
)

// Gemini sends a call only whole, so the token limit that ends its answer cuts none. A
// rule on the answer reads such a call. One of another provider that was cut in its
// arguments it cannot read.
func TestAnswerCheck_AWholeCallBeforeTheTokenLimitIsRead(t *testing.T) {
	limited := func(arguments string) http.HandlerFunc {
		return callingUpstream("", fmt.Sprintf(`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":%q}}]`, arguments), "length")
	}
	gemini := func(tool string) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"functionCall\":{\"name\":%q,\"args\":{\"id\":7}}}]},\"finishReason\":\"MAX_TOKENS\"}],\"usageMetadata\":{\"promptTokenCount\":5,\"candidatesTokenCount\":9,\"totalTokenCount\":14}}\n\n", tool)
			}
		}
	}
	for name, tc := range map[string]struct {
		upstream http.HandlerFunc
		model    string
		want     string // the error, or "" for a call that is served
	}{
		"Gemini, allowed":              {gemini("lookup"), postBlockGemini, ""},
		"Gemini, forbidden":            {gemini(legacyForbidden), postBlockGemini, "content_blocked"},
		"another provider, whole":      {limited(`{"id":7}`), "gpt-4o", ""},
		"another provider, cut":        {limited(`{"id":`), "gpt-4o", "answer_unavailable"},
		"another provider, only named": {limited(""), "gpt-4o", "answer_unavailable"},
	} {
		t.Run(name, func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(tc.upstream))
			code, body := g.do(t, "/v1/chat/completions", strings.Replace(answerChatBody(true), "gpt-4o", tc.model, 1))
			if tc.want == "" {
				if !strings.Contains(body, `"lookup"`) || strings.Contains(body, `"error"`) {
					t.Errorf("status %d, body %s; want the call served", code, body)
				}
				return
			}
			if strings.Contains(body, `"arguments"`) || !strings.Contains(body, tc.want) {
				t.Errorf("status %d, body %s; want %s", code, body, tc.want)
			}
		})
	}
}
