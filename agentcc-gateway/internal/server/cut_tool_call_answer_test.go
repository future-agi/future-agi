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

// An answer that its length limit cuts in the middle of a tool call reaches each client as
// an answer: with its text, with the reason of the end, and with the cut call in the form
// that the client can read. The Messages one is the form that Anthropic itself gives.
func TestAnAnswerCutInAToolCallReachesTheClient(t *testing.T) {
	const cut = `{"path":"notes/a.txt","mode":420,"content":"The harbour wa`
	arguments, _ := json.Marshal(cut)
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		if r.URL.Path == "/v1/responses" {
			fmt.Fprintf(w, `{"id":"r","object":"response","model":"cut","status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"output":[{"type":"function_call","id":"fc","call_id":"call_1","name":"write_file","status":"incomplete","arguments":%s}],"usage":{"input_tokens":5,"output_tokens":30,"total_tokens":35}}`, arguments)
			return
		}
		const usage = `"usage":{"prompt_tokens":5,"completion_tokens":30,"total_tokens":35}`
		if !strings.Contains(string(body), `"stream":true`) {
			fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"I write it.","tool_calls":[{"id":"call_1","type":"function","function":{"name":"write_file","arguments":%s}}]},"finish_reason":"length"}],%s}`, arguments, usage)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, delta := range []string{
			`{"delta":{"role":"assistant","content":"I write it."}`,
			`{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"write_file","arguments":""}}]}`,
			`{"delta":{"tool_calls":[{"index":0,"function":{"arguments":` + string(arguments) + `}}]}`,
			`{"delta":{},"finish_reason":"length"`,
		} {
			fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[%s,\"index\":0}]}\n\n", delta)
		}
		fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[],%s}\n\ndata: [DONE]\n\n", usage)
	}))
	defer up.Close()
	const schema = `{"type":"object","properties":{"path":{"type":"string"},"mode":{"type":"integer"},"content":{"type":"string"}}}`
	const messages = `{"model":"cut","max_tokens":30,%s"tools":[{"name":"write_file","input_schema":` + schema + `}],"messages":[{"role":"user","content":"write"}]}`
	const contents = `{"contents":[{"role":"user","parts":[{"text":"write"}]}],"generationConfig":{"maxOutputTokens":30},"tools":[{"functionDeclarations":[{"name":"write_file","parameters":` + schema + `}]}]}`
	long := strings.Repeat("write_", 15) + "file" // the provider gets a shorter name
	for _, format := range []string{"openai", "azure"} {
		srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, nil, func(c *config.Config) {
			c.Providers["cutting"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: format, Models: []string{"cut"}}
		})
		for _, tc := range []struct {
			name, path, body string
			want             []string
		}{
			{"messages", "/v1/messages", fmt.Sprintf(messages, ""), []string{
				`"content":[{"type":"text","text":"I write it."},{"type":"tool_use","id":"call_1","name":"write_file","input":{"path":"notes/a.txt","mode":420}}]`,
				`"stop_reason":"max_tokens"`, `"output_tokens":30`}},
			{"messages with a long name of a tool", "/v1/messages", strings.ReplaceAll(fmt.Sprintf(messages, ""), "write_file", long), []string{
				`"input":{"path":"notes/a.txt","mode":420}}]`, `"stop_reason":"max_tokens"`}},
			{"messages, streamed", "/v1/messages", fmt.Sprintf(messages, `"stream":true,`), []string{
				`"text":"I write it."`, `"partial_json":` + string(arguments), `"stop_reason":"max_tokens"`, `"type":"message_stop"`}},
			{"generateContent", "/v1beta/models/cut:generateContent", contents, []string{ // without the call
				`"parts":[{"text":"I write it."}]`, `"finishReason":"MAX_TOKENS"`}},
			{"streamGenerateContent", "/v1beta/models/cut:streamGenerateContent?alt=sse", contents, []string{
				`"parts":[{"text":"I write it."}]`, `"parts":[{"text":""}]`, `"finishReason":"MAX_TOKENS"`}},
			{"chat", "/v1/chat/completions", `{"model":"cut","max_tokens":30,"messages":[{"role":"user","content":"write"}]}`, []string{
				`"content":"I write it."`, `"arguments":` + string(arguments), `"finish_reason":"length"`}},
			{"responses", "/v1/responses", `{"model":"cut","max_output_tokens":30,"input":"write"}`, []string{
				`"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"}`, `"arguments":` + string(arguments)}},
		} {
			if format == "azure" && tc.name == "responses" {
				continue // it has an address of its own there
			}
			t.Run(format+"/"+tc.name, func(t *testing.T) {
				r := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
				r.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
				r.Header.Set("anthropic-version", "2023-06-01")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, r)
				if w.Code != http.StatusOK {
					t.Fatalf("HTTP %d: %s", w.Code, w.Body)
				}
				for _, want := range tc.want {
					if !strings.Contains(w.Body.String(), want) {
						t.Errorf("no %s in %s", want, w.Body)
					}
				}
				if strings.Contains(w.Body.String(), "functionCall") {
					t.Errorf("a client in Google's format got the call: %s", w.Body)
				}
			})
		}
		srv.asyncWorker.Stop()
	}
}
