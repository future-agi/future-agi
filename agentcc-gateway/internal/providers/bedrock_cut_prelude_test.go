package providers

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
)

// A Bedrock stream that closes within the first bytes of a message is broken, also when
// nothing came before. An answer that is already finished stays whole.
func TestABedrockStreamCutAtTheStartOfAMessage(t *testing.T) {
	const cut = "\x00\x00\x00\x40"
	const invoke, converse = "anthropic.claude-x", "us.anthropic.claude-x"
	text := awsEvent("chunk", `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"half"}}`)
	finish := awsEvent("chunk", `{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}`)
	converseText := awsEvent("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"text":"half"}}`)
	converseFinish := awsEvent("messageStop", `{"stopReason":"end_turn"}`)
	for _, tc := range []struct {
		name, model, sent, length string
		chunks                    int
		broken                    bool
	}{
		{"clean empty body", invoke, "", "0", 0, false},
		{"short HTTP body", invoke, "", "1", 0, true},
		{"before any event", invoke, cut, "", 0, true},
		{"before the finish", invoke, text + cut, "", 1, true},
		{"after the finish", invoke, text + finish + cut, "", 2, false},
		{"converse, clean empty body", converse, "", "0", 0, false},
		{"converse, short HTTP body", converse, "", "1", 0, true},
		{"converse, before any event", converse, cut, "", 0, true},
		{"converse, before the finish", converse, converseText + cut, "", 1, true},
		{"converse, after the finish", converse, converseText + converseFinish + cut, "", 2, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				w.Header().Set("Content-Type", r.Header.Get("Accept"))
				// With no bytes, net/http returns io.EOF for length 0 and io.ErrUnexpectedEOF for 1.
				if tc.length != "" {
					w.Header().Set("Content-Length", tc.length)
				}
				_, _ = io.WriteString(w, tc.sent)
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
			var last models.StreamChunk
			for last = range chunks {
				got++
			}
			err = <-errs
			if got != tc.chunks {
				t.Errorf("got %d chunks, want %d", got, tc.chunks)
			}
			if tc.chunks == 2 {
				if len(last.Choices) != 1 || last.Choices[0].Index != 0 || last.Choices[0].FinishReason == nil || *last.Choices[0].FinishReason != "stop" {
					t.Errorf("last choices = %+v, want choice 0 finished with stop", last.Choices)
				}
				if tc.model == invoke && (last.Usage == nil || last.Usage.CompletionTokens != 2) {
					t.Errorf("finish usage = %+v, want 2 completion tokens", last.Usage)
				}
				if tc.model == converse && last.Usage != nil {
					t.Errorf("finish usage = %+v, want none before metadata", last.Usage)
				}
			}
			var apiErr *models.APIError
			if tc.broken && (!errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway ||
				apiErr.Code != "provider_0" || !strings.HasSuffix(apiErr.Message, "upstream connection closed")) {
				t.Errorf("error = %+v, want 502 provider_0: upstream connection closed", err)
			}
			if !tc.broken && err != nil {
				t.Errorf("error = %v, want none", err)
			}
		})
	}
}
