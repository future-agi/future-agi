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
// The answer is only the call, without a text, and the client speaks any of the three APIs.
func TestAnswerCheck_AWholeCallBeforeTheTokenLimitIsRead(t *testing.T) {
	limited := func(arguments string) http.HandlerFunc {
		return callingUpstream("", fmt.Sprintf(`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":%q}}]`, arguments), "length")
	}
	named := func(tool string) http.HandlerFunc {
		return callingUpstream("", fmt.Sprintf(`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":%q,"arguments":"{}"}}]`, tool), "length")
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
		"another provider, no object":  {limited(`[7]`), "gpt-4o", "answer_unavailable"},
		"another provider, forbidden":  {named(legacyForbidden), "gpt-4o", "content_blocked"},
		"the older form, cut":          {callingUpstream("", `"function_call":{"name":"lookup","arguments":"{\"id\":"}`, "length"), "gpt-4o", "answer_unavailable"},
		"Gemini, without arguments": {func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"functionCall\":{\"name\":\"lookup\"}}]},\"finishReason\":\"MAX_TOKENS\"}]}\n\n")
			}
		}, postBlockGemini, ""},
	} {
		for client, request := range map[string][2]string{
			"chat":     {"/v1/chat/completions", strings.Replace(answerChatBody(true), "gpt-4o", tc.model, 1)},
			"Messages": {"/v1/messages", `{"model":"` + tc.model + `","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"hello"}]}`},
			"Gemini":   {"/v1beta/models/" + tc.model + ":streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
		} {
			if client == "Gemini" && tc.model == postBlockGemini {
				continue // Gemini's own stream, passed on as it is
			}
			t.Run(name+"/"+client, func(t *testing.T) {
				g := newPostBlockGateway(t, answerToolRule(tc.upstream))
				code, body := g.do(t, request[0], request[1])
				if tc.want == "" {
					if !strings.Contains(body, `"lookup"`) || strings.Contains(body, `"error"`) {
						t.Errorf("status %d, body %s; want the call served", code, body)
					}
					return
				}
				if strings.Contains(body, `"lookup"`) || strings.Contains(body, legacyForbidden) || !strings.Contains(body, tc.want) {
					t.Errorf("status %d, body %s; want %s", code, body, tc.want)
				}
			})
		}
	}
}
