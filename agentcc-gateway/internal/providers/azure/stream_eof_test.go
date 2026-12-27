package azure

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that its server closes in good order is complete, with or without a finish
// reason and [DONE].
func TestAzureStreamChatCompletionCleanEOFCompletes(t *testing.T) {
	cases := []struct {
		name       string
		body       string
		wantChunks int
	}{
		{
			name:       "text_without_done_or_finish_reason",
			body:       "data: {\"id\":\"a1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n",
			wantChunks: 1,
		},
		{
			name:       "legacy_function_call_without_done_or_finish_reason",
			body:       "data: {\"id\":\"a1\",\"choices\":[{\"index\":0,\"delta\":{\"function_call\":{\"name\":\"f\",\"arguments\":\"{\"}}}]}\n\n",
			wantChunks: 1,
		},
		{
			name: "finish_reason_without_done_succeeds",
			body: "data: {\"id\":\"a1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n" +
				"data: {\"id\":\"a1\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
			wantChunks: 2,
		},
		{
			name: "done_sentinel_succeeds",
			body: "data: {\"id\":\"a1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n" +
				"data: [DONE]\n\n",
			wantChunks: 1,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer srv.Close()

			p, err := New("azure-eof-test", config.ProviderConfig{
				BaseURL: srv.URL,
				APIKey:  "test-key",
				Headers: map[string]string{"api-version": "2024-06-01"},
			})
			if err != nil {
				t.Fatalf("New: %v", err)
			}
			defer p.Close()

			chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})

			var gotChunks int
			for range chunks {
				gotChunks++
			}
			var gotErr error
			for err := range errs {
				gotErr = err
			}

			if gotChunks != tc.wantChunks {
				t.Errorf("got %d chunks, want %d", gotChunks, tc.wantChunks)
			}
			if gotErr != nil {
				t.Fatalf("unexpected error: %v", gotErr)
			}
		})
	}
}
