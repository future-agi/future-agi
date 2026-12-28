package cohere

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestAToolHistoryIsWhatCohereReads: Cohere refuses words in the content of a message
// with tool calls ("messages with non-empty 'tool_calls' cannot contain content items
// of type 'text'"), and a tool message without a content.
func TestAToolHistoryIsWhatCohereReads(t *testing.T) {
	const calls = `,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{}"}}]`
	sentCalls := []any{map[string]any{"id": "call_1", "type": "function", "function": map[string]any{"name": "get_weather", "arguments": "{}"}}}
	nothing := []any{map[string]any{"type": "document", "document": map[string]any{"data": map[string]any{"output": ""}}}}

	for _, tc := range []struct {
		name, assistant, result string
		plan, content           any // of the assistant's message
		output                  any
	}{
		{"words beside the call", `"content":"I look it up."`, `"content":"21 C"`, "I look it up.", nil, "21 C"},
		{"words in parts beside the call", `"content":[{"type":"text","text":"I look "},{"type":"text","text":"it up."}]`, `"content":"21 C"`, "I look it up.", nil, "21 C"},
		{"a call alone", `"content":null`, `"content":"21 C"`, nil, nil, "21 C"},
		{"line ends beside the call", `"content":"\n\n"`, `"content":"21 C"`, nil, nil, "21 C"},
		{"an empty result", `"content":null`, `"content":""`, nil, nil, nothing},
		{"a result of no parts", `"content":null`, `"content":[]`, nil, nil, nothing},
		{"a result of null", `"content":null`, `"content":null`, nil, nil, nothing},
	} {
		for _, stream := range []bool{false, true} {
			var sent struct {
				Messages []map[string]any `json:"messages"`
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if err := json.NewDecoder(r.Body).Decode(&sent); err != nil {
					t.Error(err)
				}
				w.WriteHeader(http.StatusTeapot) // only the request counts
			}))
			p, err := New("cohere", config.ProviderConfig{BaseURL: server.URL, APIKey: "synthetic-key"})
			if err != nil {
				t.Fatal(err)
			}
			var req models.ChatCompletionRequest
			body := `{"model":"command-a-03-2025","messages":[{"role":"user","content":"Weather?"},{"role":"assistant",` + tc.assistant + calls +
				`},{"role":"tool","tool_call_id":"call_1",` + tc.result + `}]}`
			if err := json.Unmarshal([]byte(body), &req); err != nil {
				t.Fatal(err)
			}
			if stream {
				chunks, errs := p.StreamChatCompletion(context.Background(), &req)
				for range chunks {
				}
				<-errs
			} else {
				_, _ = p.ChatCompletion(context.Background(), &req)
			}
			server.Close()
			if len(sent.Messages) != 3 {
				t.Fatalf("%s, stream %v: %d messages were sent: %v", tc.name, stream, len(sent.Messages), sent.Messages)
			}
			assistant, result := sent.Messages[1], sent.Messages[2]
			if assistant["tool_plan"] != tc.plan || assistant["content"] != tc.content || !reflect.DeepEqual(assistant["tool_calls"], sentCalls) {
				t.Errorf("%s, stream %v: the assistant's message is %v", tc.name, stream, assistant)
			}
			if !reflect.DeepEqual(result["content"], tc.output) || result["tool_call_id"] != "call_1" {
				t.Errorf("%s, stream %v: the result is %v", tc.name, stream, result)
			}
		}
	}
}
