package providers

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

func TestStreamParseWarningsOmitProviderText(t *testing.T) {
	// The decoder quotes this number in its error; the frame also carries
	// unrelated text that must not appear as a separate log attribute.
	const number = "1e76543"
	for _, tc := range []struct {
		route, format, badField, nextEvent string
		checkChunks                        func(t *testing.T, got []models.StreamChunk)
	}{
		{
			route:     "anthropic",
			format:    "anthropic",
			badField:  `"index":` + number,
			nextEvent: `{"type":"message_start","message":{"id":"anthropic-ok","model":"claude-test"}}`,
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if got[0].ID != "anthropic-ok" || got[0].Model != "claude-test" {
					t.Errorf("chunk id/model = %q/%q, want anthropic-ok/claude-test", got[0].ID, got[0].Model)
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].Delta.Role != "assistant" || got[0].Choices[0].Delta.Content != nil || got[0].Choices[0].FinishReason != nil {
					t.Errorf("chunk choices = %+v, want single assistant role delta", got[0].Choices)
				}
			},
		},
		{
			route:     "cohere",
			format:    "cohere",
			badField:  `"index":` + number,
			nextEvent: `{"type":"message-end","finish_reason":"MAX_TOKENS"}`,
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].FinishReason == nil || *got[0].Choices[0].FinishReason != "length" || got[0].Choices[0].Delta.Role != "" || got[0].Choices[0].Delta.Content != nil {
					t.Errorf("chunk choices = %+v, want single choice with finish_reason=length", got[0].Choices)
				}
			},
		},
		{
			route:     "gemini",
			format:    "gemini",
			badField:  `"usageMetadata":{"promptTokenCount":` + number + `}`,
			nextEvent: `{"candidates":[{"content":{"parts":[{"text":"gemini-ok"}]},"finishReason":"STOP"}]}`,
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if len(got[0].Choices) != 1 {
					t.Fatalf("choices len = %d, want 1", len(got[0].Choices))
				}
				ch := got[0].Choices[0]
				if ch.Delta.Content == nil || *ch.Delta.Content != "gemini-ok" {
					t.Errorf("delta content = %v, want %q", ch.Delta.Content, "gemini-ok")
				}
				if ch.FinishReason == nil || *ch.FinishReason != "stop" {
					t.Errorf("finish_reason = %v, want %q", ch.FinishReason, "stop")
				}
			},
		},
		{
			route:     "azure",
			format:    "azure",
			badField:  `"created":` + number,
			nextEvent: `{"id":"azure-ok","choices":[{"index":0,"delta":{"content":"after-bad"}}]}`,
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if got[0].ID != "azure-ok" {
					t.Errorf("chunk id = %q, want %q", got[0].ID, "azure-ok")
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].Delta.Content == nil || *got[0].Choices[0].Delta.Content != "after-bad" || got[0].Choices[0].FinishReason != nil {
					t.Errorf("chunk choices = %+v, want single content delta %q", got[0].Choices, "after-bad")
				}
			},
		},
		{
			route:     "openai",
			format:    "openai",
			badField:  `"created":` + number,
			nextEvent: `{"id":"openai-ok","choices":[{"index":0,"delta":{"content":"after-bad"}}]}`,
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if got[0].ID != "openai-ok" {
					t.Errorf("chunk id = %q, want %q", got[0].ID, "openai-ok")
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].Delta.Content == nil || *got[0].Choices[0].Delta.Content != "after-bad" || got[0].Choices[0].FinishReason != nil {
					t.Errorf("chunk choices = %+v, want single content delta %q", got[0].Choices, "after-bad")
				}
			},
		},
		{
			route:     "responses",
			format:    "openai",
			badField:  `"response":{"created_at":` + number + `}`,
			nextEvent: `{"type":"response.completed","response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}}`,
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 2 {
					t.Fatalf("got %d chunks, want 2 (finish + usage)", len(got))
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].FinishReason == nil || *got[0].Choices[0].FinishReason != "length" || got[0].Choices[0].Delta.Content != nil {
					t.Errorf("chunk[0] choices = %+v, want single choice with finish_reason=length", got[0].Choices)
				}
				if len(got[1].Choices) != 0 || got[1].Usage == nil || got[1].Usage.PromptTokens != 3 || got[1].Usage.CompletionTokens != 2 || got[1].Usage.TotalTokens != 5 {
					t.Errorf("chunk[1] = %+v, want empty choices with usage 3/2/5", got[1])
				}
			},
		},
	} {
		t.Run(tc.route, func(t *testing.T) {
			logs := captureProviderLogs(t)
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: {%s,\"detail\":\"sample-frame-text\"}\n\ndata: %s\n\n", tc.badField, tc.nextEvent)
				// OpenAI-format chat streams always end with [DONE]; one that
				// closes without it is reported as an incomplete stream.
				if tc.route == "azure" || tc.route == "openai" {
					fmt.Fprint(w, "data: [DONE]\n\n")
				}
			}))
			defer srv.Close()
			p, err := createProvider("test-provider", configFor(tc.format, srv.URL))
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			stream := p.StreamChatCompletion
			if tc.route == "responses" {
				stream = p.(*openai.Provider).StreamChatCompletionViaResponses
			}
			chunks, errs := stream(t.Context(), &models.ChatCompletionRequest{
				Model:    "test-model",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})
			var got []models.StreamChunk
			for chunk := range chunks {
				got = append(got, chunk)
			}
			for err := range errs {
				t.Fatal(err)
			}
			tc.checkChunks(t, got)
			out := logs.String()
			if strings.Contains(out, number) || strings.Contains(out, "sample-frame-text") || strings.Contains(out, "cannot unmarshal") {
				t.Error("provider frame or decoder message appeared in logs")
			}
			if strings.Count(out, "error_type=*json.UnmarshalTypeError") != 1 || !strings.Contains(out, "provider=test-provider") {
				t.Error("parse warning did not identify the error type and provider")
			}
		})
	}
}

func TestStreamSilentEventsEmitNoParseWarning(t *testing.T) {
	for _, tc := range []struct {
		route, format string
		events        []string
		checkChunks   func(t *testing.T, got []models.StreamChunk)
	}{
		{
			route:  "anthropic",
			format: "anthropic",
			events: []string{
				`{"type":"ping"}`,
				`{"type":"content_block_stop","index":0}`,
				`{"type":"message_start","message":{"id":"anthropic-silent-ok","model":"claude-test"}}`,
			},
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if got[0].ID != "anthropic-silent-ok" || got[0].Model != "claude-test" {
					t.Errorf("chunk id/model = %q/%q, want anthropic-silent-ok/claude-test", got[0].ID, got[0].Model)
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].Delta.Role != "assistant" || got[0].Choices[0].Delta.Content != nil || got[0].Choices[0].FinishReason != nil {
					t.Errorf("chunk choices = %+v, want single assistant role delta", got[0].Choices)
				}
			},
		},
		{
			route:  "cohere",
			format: "cohere",
			events: []string{
				`{"type":"tool-call-end"}`,
				`{"type":"citation-start"}`,
				`{"type":"message-end","finish_reason":"MAX_TOKENS"}`,
			},
			checkChunks: func(t *testing.T, got []models.StreamChunk) {
				t.Helper()
				if len(got) != 1 {
					t.Fatalf("got %d chunks, want 1", len(got))
				}
				if len(got[0].Choices) != 1 || got[0].Choices[0].FinishReason == nil || *got[0].Choices[0].FinishReason != "length" || got[0].Choices[0].Delta.Role != "" || got[0].Choices[0].Delta.Content != nil {
					t.Errorf("chunk choices = %+v, want single choice with finish_reason=length", got[0].Choices)
				}
			},
		},
	} {
		t.Run(tc.route, func(t *testing.T) {
			logs := captureProviderLogs(t)
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				for _, ev := range tc.events {
					fmt.Fprintf(w, "data: %s\n\n", ev)
				}
			}))
			defer srv.Close()
			p, err := createProvider("test-provider", configFor(tc.format, srv.URL))
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			chunks, errs := p.StreamChatCompletion(t.Context(), &models.ChatCompletionRequest{
				Model:    "test-model",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})
			var got []models.StreamChunk
			for chunk := range chunks {
				got = append(got, chunk)
			}
			for err := range errs {
				t.Fatal(err)
			}
			tc.checkChunks(t, got)
			if out := logs.String(); out != "" {
				t.Errorf("valid non-chunk stream events emitted unexpected log output: %q", out)
			}
		})
	}
}

func TestCitationParseWarningOmitsProviderText(t *testing.T) {
	logs := captureProviderLogs(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		io.WriteString(w, `{"content":[{"type":"text","text":"answer","citations":"sample-citation-text"}]}`)
	}))
	defer srv.Close()
	p, err := createProvider("test-provider", configFor("anthropic", srv.URL))
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	_, err = p.ChatCompletion(t.Context(), &models.ChatCompletionRequest{
		Model:    "test-model",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	})
	if err != nil {
		t.Fatal(err)
	}
	out := logs.String()
	if !strings.Contains(out, "error_type=*json.UnmarshalTypeError") || strings.Contains(out, "cannot unmarshal") || strings.Contains(out, "sample-citation-text") {
		t.Error("citation warning must identify the error type without the decoder message or payload")
	}
}
