package cohere

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestChatCompletionStream_MarksStreamAccepted(t *testing.T) {
	t.Run("200 OK marks stream accepted before first chunk", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			// Close immediately without emitting any data chunks.
		}))
		defer srv.Close()

		p := newTestProvider(t, srv.URL)
		ctx, accepted := models.ObserveStreamAcceptance(context.Background())
		chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
			Model:    "command-r-plus",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		for range chunks {
		}
		for err := range errs {
			t.Fatalf("unexpected stream error: %v", err)
		}
		if !accepted.Load() {
			t.Fatal("expected MarkStreamAccepted(ctx) to be called after HTTP 200 headers")
		}
	})

	t.Run("non-200 does not mark stream accepted", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"message":"rate limited"}`))
		}))
		defer srv.Close()

		p := newTestProvider(t, srv.URL)
		ctx, accepted := models.ObserveStreamAcceptance(context.Background())
		chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
			Model:    "command-r-plus",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		for range chunks {
		}
		var gotErr error
		for err := range errs {
			gotErr = err
		}
		if gotErr == nil {
			t.Fatal("expected error for HTTP 429")
		}
		if accepted.Load() {
			t.Fatal("expected MarkStreamAccepted(ctx) NOT to be called on HTTP 429")
		}
	})
}
