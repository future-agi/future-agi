package bedrock

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A model that is not Claude's is asked through Converse, whole and streamed,
// in Converse's own form, and its answer comes back. An ARN is asked for as it
// stands, with or without the provider's name in front.
func TestModelsOfOtherFamiliesAreAskedInConversesForm(t *testing.T) {
	const profile = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123"
	event := func(kind, payload string) []byte {
		return encodeEventStreamMessage(map[string]string{":message-type": "event", ":event-type": kind}, []byte(payload))
	}
	for _, c := range []struct{ asked, id string }{
		{"bedrock/amazon.nova-pro-v1:0", "amazon.nova-pro-v1:0"},
		{"apac.amazon.nova-pro-v1:0", "apac.amazon.nova-pro-v1:0"},
		{"meta.llama3-3-70b-instruct-v1:0", "meta.llama3-3-70b-instruct-v1:0"},
		{"us-gov.openai.gpt-oss-120b-1:0", "us-gov.openai.gpt-oss-120b-1:0"},
		{profile, profile},
		{"bedrock/" + profile, profile},
	} {
		for _, stream := range []bool{false, true} {
			name := c.asked + "/whole"
			want := "/model/" + c.id + "/converse"
			if stream {
				name, want = c.asked+"/stream", want+"-stream"
			}
			t.Run(name, func(t *testing.T) {
				var path, body string
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					path, body = r.URL.Path, string(b)
					if !stream {
						w.Header().Set("Content-Type", "application/json")
						io.WriteString(w, `{"output":{"message":{"role":"assistant","content":[{"text":"ok"}]}},"stopReason":"end_turn","usage":{"inputTokens":3,"outputTokens":1,"totalTokens":4}}`)
						return
					}
					w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
					w.Write(event("messageStart", `{"role":"assistant"}`))
					w.Write(event("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"text":"ok"}}`))
					w.Write(event("messageStop", `{"stopReason":"end_turn"}`))
					w.Write(event("metadata", `{"usage":{"inputTokens":3,"outputTokens":1,"totalTokens":4}}`))
				}))
				defer server.Close()
				p := newTestProvider(t, server.URL)
				defer p.Close()
				req := &models.ChatCompletionRequest{
					Model: c.asked, Stream: stream,
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
					Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{
						Name: "get_weather", Parameters: json.RawMessage(`{"type":"object","properties":{"city":{"type":"string"}}}`)}}},
				}
				var answer string
				if stream {
					chunks, errs := p.StreamChatCompletion(t.Context(), req)
					for chunk := range chunks {
						for _, choice := range chunk.Choices {
							if choice.Delta.Content != nil {
								answer += *choice.Delta.Content
							}
						}
					}
					for err := range errs {
						t.Fatal(err)
					}
				} else {
					resp, err := p.ChatCompletion(t.Context(), req)
					if err != nil {
						t.Fatal(err)
					}
					answer = extractTextContent(resp.Choices[0].Message.Content)
				}
				if path != want {
					t.Errorf("asked %s, want %s", path, want)
				}
				if !strings.Contains(body, `"toolSpec"`) || strings.Contains(body, "anthropic_version") {
					t.Errorf("the body is not in Converse's form: %s", body)
				}
				if answer != "ok" {
					t.Errorf("answer = %q, want ok", answer)
				}
			})
		}
	}
}

// A Claude that is named by its ARN is asked with InvokeModel by its plain id, so a
// request that allows one call at a time is not refused.
func TestARNsThatNameAClaudeAreAskedByThePlainID(t *testing.T) {
	one := false
	for _, resource := range []string{
		"foundation-model/anthropic.claude-3-5-sonnet-20240620-v1:0",
		"inference-profile/apac.anthropic.claude-sonnet-4-20250514-v1:0",
		"inference-profile/jp.anthropic.claude-sonnet-4-5-20250929-v1:0",
		"inference-profile/au.anthropic.claude-sonnet-4-5-20250929-v1:0",
		"inference-profile/ca.anthropic.claude-sonnet-4-5-20250929-v1:0",
		"inference-profile/us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0",
	} {
		for _, stream := range []bool{false, true} {
			_, id, _ := strings.Cut(resource, "/")
			want := "/model/" + id + "/invoke"
			if stream {
				want += "-with-response-stream"
			}
			t.Run(want, func(t *testing.T) {
				var path, body string
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					path, body = r.URL.Path, string(b)
					w.WriteHeader(http.StatusBadRequest) // the call is enough here
				}))
				defer server.Close()
				p := newTestProvider(t, server.URL)
				defer p.Close()
				req := &models.ChatCompletionRequest{
					Model: "arn:aws:bedrock:us-east-1:123456789012:" + resource, Stream: stream, ParallelToolCalls: &one,
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
					Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{
						Name: "get_weather", Parameters: json.RawMessage(`{"type":"object"}`)}}},
				}
				if stream {
					chunks, errs := p.StreamChatCompletion(t.Context(), req)
					for range chunks {
					}
					<-errs
				} else {
					_, _ = p.ChatCompletion(t.Context(), req)
				}
				if path != want || !strings.Contains(body, `"disable_parallel_tool_use":true`) {
					t.Errorf("asked %q with %s, want %s", path, body, want)
				}
			})
		}
	}
}
