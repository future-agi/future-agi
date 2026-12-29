package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Some servers say tool_calls beside a call that their length limit cut off. A Messages
// client that streams and a client in Google's format do not hear then that the calls are
// ready: tool runners would run half a call. In Google's format it is not in the answer at
// all. A whole call is ready as before.
func TestAClientHearsThatAToolCallWasCut(t *testing.T) {
	for arguments, want := range map[string]struct{ messages, google string }{
		`{"command":"build","dry_run":tru`:   {"max_tokens", "MAX_TOKENS"},
		`{"command":"build","dry_run":true}`: {"tool_use", "STOP"},
	} {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			if r.Method != http.MethodPost {
				fmt.Fprint(w, `{"data":[]}`)
				return
			}
			const usage = `"usage":{"prompt_tokens":5,"completion_tokens":30,"total_tokens":35}`
			quoted := func(text string) string { b, _ := json.Marshal(text); return string(b) }
			if !strings.Contains(string(body), `"stream":true`) {
				fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"run","arguments":%s}}]},"finish_reason":"tool_calls"}],%s}`, quoted(arguments), usage)
				return
			}
			w.Header().Set("Content-Type", "text/event-stream")
			send := func(choices, more string) {
				fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[%s]%s}\n\n", choices, more)
			}
			send(`{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"run","arguments":""}}]}}`, "")
			for rest := arguments; rest != ""; {
				n := min(5, len(rest))
				send(`{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":`+quoted(rest[:n])+`}}]}}`, "")
				rest = rest[n:]
			}
			send(`{"index":0,"delta":{},"finish_reason":"tool_calls"}`, "")
			send("", ","+usage)
			fmt.Fprint(w, "data: [DONE]\n\n")
		}))
		defer up.Close()
		const contents = `{"contents":[{"role":"user","parts":[{"text":"build"}]}]}`
		for _, format := range []string{"openai", "azure"} {
			srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, nil, func(c *config.Config) {
				c.Providers["cutting"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: format, Models: []string{"cut"}}
			})
			for _, tc := range []struct{ name, path, body, want string }{
				{"messages, streamed", "/v1/messages", `{"model":"cut","max_tokens":30,"stream":true,"messages":[{"role":"user","content":"build"}]}`, `"stop_reason":"` + want.messages + `"`},
				{"generateContent", "/v1beta/models/cut:generateContent", contents, `"finishReason":"` + want.google + `"`},
				{"streamGenerateContent", "/v1beta/models/cut:streamGenerateContent?alt=sse", contents, `"finishReason":"` + want.google + `"`},
				{"chat, streamed", "/v1/chat/completions", `{"model":"cut","max_tokens":30,"stream":true,"messages":[{"role":"user","content":"build"}]}`, `"finish_reason":"tool_calls"`},
			} {
				r := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
				r.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
				r.Header.Set("anthropic-version", "2023-06-01")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, r)
				called := strings.Contains(w.Body.String(), `"functionCall"`)
				if google := strings.HasPrefix(tc.path, "/v1beta"); called != (google && want.google == "STOP") {
					t.Errorf("%s, %s with %s: a call for Google's client: %v, in %s", format, tc.name, arguments, called, w.Body)
				}
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), tc.want) {
					t.Errorf("%s, %s with %s: HTTP %d, no %s in %s", format, tc.name, arguments, w.Code, tc.want, w.Body)
				}
			}
			srv.asyncWorker.Stop()
		}
	}
}
