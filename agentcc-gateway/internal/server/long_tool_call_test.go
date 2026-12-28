package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Google's models send each tool call in one piece, and some servers in OpenAI's format do.
// A long one, a whole file for example, reaches a Messages client that streams as it is.
func TestALongToolCallInOnePieceReachesAMessagesClient(t *testing.T) {
	content := strings.Repeat("0123456789\n", 20_000)
	arguments, _ := json.Marshal(map[string]string{"path": "a.txt", "content": content})
	whole := func(call string) bool {
		var got struct{ Path, Content string }
		return json.Unmarshal([]byte(call), &got) == nil && got.Path == "a.txt" && got.Content == content
	}
	quoted, _ := json.Marshal(string(arguments))
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[],"models":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		if strings.Contains(r.URL.Path, "streamGenerateContent") {
			for _, name := range []string{"write_file", "read_file"} {
				fmt.Fprintf(w, `data: {"candidates":[{"index":0,"content":{"role":"model","parts":[{"functionCall":{"name":"%s","args":%s}}]}}]}`+"\n\n", name, arguments)
			}
			fmt.Fprint(w, `data: {"candidates":[{"index":0,"content":{"role":"model","parts":[{"text":""}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":3,"totalTokenCount":8}}`+"\n\n")
			return
		}
		for i, name := range []string{"write_file", "read_file"} {
			fmt.Fprintf(w, `data: {"id":"c","model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":%d,"id":"call_%d","type":"function","function":{"name":"%s","arguments":%s}}]}}]}`+"\n\n", i, i, name, quoted)
		}
		fmt.Fprint(w, `data: {"id":"c","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer up.Close()
	for _, format := range []string{"openai", "azure", "gemini"} {
		srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, nil, func(c *config.Config) {
			c.Providers["long"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: format, Models: []string{"long"}}
		})
		w := policyRouteSend(srv, "/v1/messages", `{"model":"long","max_tokens":90000,"stream":true,"messages":[{"role":"user","content":"write"}],"tools":[{"name":"write_file","input_schema":{"type":"object"}},{"name":"read_file","input_schema":{"type":"object"}}]}`, "")
		srv.asyncWorker.Stop()
		calls, reason := map[int]string{}, ""
		for _, line := range strings.Split(w.Body.String(), "\n") {
			data, ok := strings.CutPrefix(line, "data: ")
			var ev struct {
				Type  string
				Index int
				Delta struct {
					PartialJSON string `json:"partial_json"`
					StopReason  string `json:"stop_reason"`
				}
			}
			if !ok || json.Unmarshal([]byte(data), &ev) != nil {
				continue
			}
			if ev.Type == "error" {
				t.Errorf("%s: %s", format, data)
			}
			calls[ev.Index] += ev.Delta.PartialJSON
			reason += ev.Delta.StopReason
		}
		if w.Code != http.StatusOK || reason != "tool_use" || !whole(calls[0]) || !whole(calls[1]) {
			t.Errorf("%s: HTTP %d, stop_reason %q, calls of %d and %d bytes, want tool_use and two of %d", format, w.Code, reason, len(calls[0]), len(calls[1]), len(arguments))
		}
	}
}
