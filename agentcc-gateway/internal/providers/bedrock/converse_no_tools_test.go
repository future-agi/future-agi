package bedrock

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestNoToolNowAfterACall: Converse refuses a request without toolConfig whose history
// has toolUse or toolResult blocks, and it has no toolChoice for none.
func TestNoToolNowAfterACall(t *testing.T) {
	const (
		tools   = `,"tools":[{"type":"function","function":{"name":"get_weather","parameters":{"type":"object","properties":{}}}}]`
		none    = `,"tool_choice":"none"`
		asIs    = `[{"role":"user","content":[{"text":"Weather?"}]},{"role":"assistant","content":[{"text":"I look."},{"toolUse":{"toolUseId":"c1","name":"get_weather","input":{"city":"Paris"}}}]},{"role":"user","content":[{"toolResult":{"toolUseId":"c1","content":[{"text":"21 C"}]}}]}]`
		asText  = `[{"role":"user","content":[{"text":"Weather?"}]},{"role":"assistant","content":[{"text":"I look."},{"text":"[Called get_weather with parameters: {\"city\":\"Paris\"}]"}]},{"role":"user","content":[{"text":"[Tool output of get_weather: 21 C]"}]}]`
		history = `{"role":"user","content":"Weather?"},{"role":"assistant","content":"I look.","tool_calls":[{"id":"c1","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Paris\"}"}}]},{"role":"tool","tool_call_id":"c1","content":"21 C"}`
		claude  = "us.anthropic.claude-sonnet-5-5"
		nova    = "us.amazon.nova-pro-v1:0"
		sent    = `{"tools":[{"toolSpec":{"name":"get_weather","inputSchema":{"json":{"type":"object","properties":{}}}}}]}`
	)
	for _, tc := range []struct {
		name, model, messages, rest string
		// what is sent; "" is a field that is not there
		toMessages, toolConfig, fields string
	}{
		{"Claude, none", claude, history, tools + none, asIs, sent, `{"tool_choice":{"type":"none"}}`},
		{"Claude, Anthropic's none", claude, history, tools + `,"tool_choice":{"type":"none"}`, asIs, sent, `{"tool_choice":{"type":"none"}}`},
		{"Claude by an ARN, none", "arn:aws:bedrock:us-east-1:123456789012:inference-profile/" + claude, history, tools + none, asIs, sent, `{"tool_choice":{"type":"none"}}`},
		{"Claude, none and one call at a time", claude, history, tools + none + `,"parallel_tool_calls":false`, asIs, sent, `{"tool_choice":{"type":"none"}}`},
		{"Claude, none with an effort", claude, history, tools + none + `,"reasoning_effort":"low"`, asIs, sent, `{"output_config":{"effort":"low"},"tool_choice":{"type":"none"}}`},
		{"Claude, no tools", claude, history, ``, asText, "", ""},
		{"Claude, none without tools", claude, history, none, asText, "", ""},
		{"Claude, auto", claude, history, tools, asIs, sent, ""},
		{"Claude, none before any call", claude, `{"role":"user","content":"Hi"}`, tools + none, `[{"role":"user","content":[{"text":"Hi"}]}]`, "", ""},
		{"Nova, none", nova, history, tools + none, asText, "", ""},
		{"Nova, no tools", nova, history, ``, asText, "", ""},
		{"Nova, auto", nova, history, tools, asIs, sent, ""},
	} {
		for _, stream := range []bool{false, true} {
			var got struct {
				Messages, ToolConfig, AdditionalModelRequestFields json.RawMessage
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
					t.Error(err)
				}
				w.WriteHeader(http.StatusTeapot) // only the request counts
			}))
			p, err := New("bedrock", config.ProviderConfig{BaseURL: server.URL, AWSRegion: "us-east-1", AWSAccessKeyID: "synthetic", AWSSecretAccessKey: "synthetic"})
			if err != nil {
				t.Fatal(err)
			}
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(`{"model":"`+tc.model+`","messages":[`+tc.messages+`]`+tc.rest+`}`), &req); err != nil {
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
			for _, field := range []struct{ name, got, want string }{
				{"messages", string(got.Messages), tc.toMessages},
				{"toolConfig", string(got.ToolConfig), tc.toolConfig},
				{"additionalModelRequestFields", string(got.AdditionalModelRequestFields), tc.fields},
			} {
				if field.got != field.want {
					t.Errorf("%s, stream %v: %s is\n%s\nwant\n%s", tc.name, stream, field.name, field.got, field.want)
				}
			}
		}
	}
}

// TestToolBlocksAsText: which tool a result belongs to, an error and the pictures stay.
func TestToolBlocksAsText(t *testing.T) {
	text := func(s string) *string { return &s }
	picture := &converseImagePart{Format: "png"}
	got, _ := json.Marshal(withoutToolBlocks([]converseMessage{
		{Role: "assistant", Content: []converseContentPart{
			{ToolUse: &converseToolUse{ToolUseID: "a", Name: "look", Input: json.RawMessage(`{}`)}},
			{ToolUse: &converseToolUse{ToolUseID: "b", Name: "read", Input: json.RawMessage(`{"n":12345678901234567890}`)}},
		}},
		{Role: "user", Content: []converseContentPart{
			{ToolResult: &converseToolResult{ToolUseID: "b", Status: "error", Content: []converseContentPart{{Text: text("not found")}}}},
			{ToolResult: &converseToolResult{ToolUseID: "a", Content: []converseContentPart{{Image: picture}, {Text: text("a cat")}}}},
			{ToolResult: &converseToolResult{ToolUseID: "c", Content: []converseContentPart{{Text: text("")}}}},
			{Text: text("Sum it up.")},
		}},
	}))
	want := `[{"role":"assistant","content":[{"text":"[Called look with parameters: {}]"},{"text":"[Called read with parameters: {\"n\":12345678901234567890}]"}]},` +
		`{"role":"user","content":[{"text":"[Tool error of read: not found]"},{"text":"[Tool output of look: a cat]"},{"image":{"format":"png","source":{}}},{"text":"[Tool output: ]"},{"text":"Sum it up."}]}]`
	if string(got) != want {
		t.Errorf("got\n%s\nwant\n%s", got, want)
	}
}
