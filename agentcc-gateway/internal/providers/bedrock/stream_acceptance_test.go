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

func TestBedrockStream_MarksStreamAccepted(t *testing.T) {
	cases := []struct {
		name  string
		model string
	}{
		{
			name:  "InvokeModel",
			model: "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
		},
		{
			name:  "Converse",
			model: "bedrock/us.anthropic.claude-3-5-sonnet-20240620-v1:0",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name+"_200_marks_accepted", func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
				w.WriteHeader(http.StatusOK)
				// Close immediately without emitting any eventstream frames.
			}))
			defer srv.Close()

			p, err := New("test-bedrock", withTestAWSCredentials(config.ProviderConfig{
				BaseURL:   srv.URL,
				APIFormat: "bedrock",
			}))
			if err != nil {
				t.Fatalf("New() error: %v", err)
			}
			defer p.Close()

			ctx, accepted := models.ObserveStreamAcceptance(context.Background())
			chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
				Model:    tc.model,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			for range chunks {
			}
			for err := range errs {
				t.Fatalf("unexpected stream error: %v", err)
			}
			if !accepted.Load() {
				t.Fatalf("%s: expected MarkStreamAccepted(ctx) after HTTP 200 headers", tc.name)
			}
		})

		t.Run(tc.name+"_non_200_not_accepted", func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(http.StatusTooManyRequests)
				_, _ = w.Write([]byte(`{"message":"throttled"}`))
			}))
			defer srv.Close()

			p, err := New("test-bedrock", withTestAWSCredentials(config.ProviderConfig{
				BaseURL:   srv.URL,
				APIFormat: "bedrock",
			}))
			if err != nil {
				t.Fatalf("New() error: %v", err)
			}
			defer p.Close()

			ctx, accepted := models.ObserveStreamAcceptance(context.Background())
			chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
				Model:    tc.model,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			for range chunks {
			}
			var gotErr error
			for err := range errs {
				gotErr = err
			}
			if gotErr == nil {
				t.Fatalf("%s: expected error for HTTP 429", tc.name)
			}
			if accepted.Load() {
				t.Fatalf("%s: expected MarkStreamAccepted(ctx) NOT to be called on HTTP 429", tc.name)
			}
		})
	}
}
