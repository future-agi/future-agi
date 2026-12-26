package anthropic

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An answer that stops before its end must not read as a finished one.
func TestStreamChatCompletion_EndWithoutMessageStop(t *testing.T) {
	const (
		start = "data: {\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"model\":\"claude\",\"usage\":{\"input_tokens\":5}}}\n\n"
		text  = "data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\"}}\n\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"The answer is\"}}\n\n"
		end   = "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":3}}\n\n"
		stop  = "data: {\"type\":\"message_stop\"}\n\n"
	)
	for _, tc := range []struct {
		name, body string
		cut        bool
	}{
		{"cut in the text", start + text, true},
		{"whole", start + text + end + stop, false},
		{"only the last event is missing", start + text + end, false},
		{"nothing was written yet", start, false}, // the server's wait for the first output answers this one
	} {
		t.Run(tc.name, func(t *testing.T) {
			ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, tc.body)
			}))
			defer ts.Close()
			chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model: "claude", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			for range chunks {
			}
			if err := <-errs; (err != nil) != tc.cut {
				t.Errorf("error = %v, want one: %v", err, tc.cut)
			}
		})
	}
}
