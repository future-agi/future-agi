package providers

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
)

// A Bedrock stream that closes within the first bytes of a message is broken, also when
// nothing came before. An answer that is already finished stays whole.
func TestABedrockStreamCutAtTheStartOfAMessage(t *testing.T) {
	text := awsEvent("chunk", `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"half"}}`)
	finish := awsEvent("chunk", `{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}`)
	converseText := awsEvent("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"text":"half"}}`)
	converseFinish := awsEvent("messageStop", `{"stopReason":"end_turn"}`)
	for _, tc := range []struct {
		name, model, sent string
		chunks            int
		broken            bool
	}{
		{"before any event", "anthropic.claude-x", "", 0, true},
		{"before the finish", "anthropic.claude-x", text, 1, true},
		{"after the finish", "anthropic.claude-x", text + finish, 2, false},
		{"converse, before any event", "us.anthropic.claude-x", "", 0, true},
		{"converse, before the finish", "us.anthropic.claude-x", converseText, 1, true},
		{"converse, after the finish", "us.anthropic.claude-x", converseText + converseFinish, 2, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", r.Header.Get("Accept"))
				_, _ = io.WriteString(w, tc.sent+"\x00\x00\x00\x40")
			}))
			defer upstream.Close()
			p, err := bedrock.New("p", config.ProviderConfig{
				BaseURL: upstream.URL, AWSRegion: "us-east-1", DefaultTimeout: 10 * time.Second,
				AWSAccessKeyID: "SYNTHETIC", AWSSecretAccessKey: "synthetic",
			})
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()

			chunks, errs := p.StreamChatCompletion(t.Context(), &models.ChatCompletionRequest{
				Model:    tc.model,
				Stream:   true,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			got := 0
			for range chunks {
				got++
			}
			err = <-errs
			if got != tc.chunks {
				t.Errorf("got %d chunks, want %d", got, tc.chunks)
			}
			var apiErr *models.APIError
			if tc.broken && (!errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway) {
				t.Errorf("error = %v, want a 502", err)
			}
			if !tc.broken && err != nil {
				t.Errorf("error = %v, want none", err)
			}
		})
	}
}
