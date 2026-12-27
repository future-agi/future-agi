package gemini

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A chat stream that its server closes in good order is complete, also without a
// finish reason. One whose connection breaks is an error.
func TestStreamChatCompletionCleanEOFCompletes(t *testing.T) {
	for name, broken := range map[string]bool{"closed in good order": false, "broken": true} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte(`data: {"candidates":[{"content":{"role":"model","parts":[{"text":"whole answer"}]}}],` +
					`"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":2,"totalTokenCount":7}}` + "\n\n"))
				if broken {
					w.(http.Flusher).Flush()
					panic(http.ErrAbortHandler)
				}
			}))
			defer srv.Close()

			p, err := New("gemini-eof-test", config.ProviderConfig{BaseURL: srv.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "gemini-2.5-flash",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			var text string
			for chunk := range chunks {
				for _, c := range chunk.Choices {
					if c.Delta.Content != nil {
						text += *c.Delta.Content
					}
				}
			}
			if err := <-errs; (err != nil) != broken {
				t.Errorf("error = %v, want one: %t", err, broken)
			}
			if text != "whole answer" {
				t.Errorf("text = %q, want the whole answer", text)
			}
		})
	}
}
