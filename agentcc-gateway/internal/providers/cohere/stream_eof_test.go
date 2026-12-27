package cohere

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that its server closes in good order is complete, also without a
// message-end. One whose connection breaks is an error.
func TestStreamChatCompletionCleanEOFCompletes(t *testing.T) {
	for name, broken := range map[string]bool{"closed in good order": false, "broken": true} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte("data: {\"type\":\"message-start\",\"id\":\"c1\"}\n\n" +
					"data: {\"type\":\"content-delta\",\"index\":0,\"delta\":{\"message\":{\"content\":{\"text\":\"whole answer\"}}}}\n\n"))
				if broken {
					w.(http.Flusher).Flush()
					panic(http.ErrAbortHandler)
				}
			}))
			defer srv.Close()

			chunks, errs := newTestProvider(t, srv.URL).StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "command-r-plus",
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
