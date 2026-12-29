package server

import (
	"context"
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
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

// b3StreamFirstError streams one request from p against an upstream that
// answers 200 and then sends only body, and returns the error the stream
// ended with.
func b3StreamFirstError(t *testing.T, stream func(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error), model string) error {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"`+model+`","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
		t.Fatal(err)
	}
	chunks, errs := stream(context.Background(), &req)
	for range chunks {
	}
	return <-errs
}

func b3SSEUpstream(t *testing.T, body string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, body)
	}))
	t.Cleanup(ts.Close)
	return ts
}

// An Anthropic or Gemini error event as the first thing on a stream reaches
// the client as the provider's failure ("Provider ... failed: <its message>"),
// as the OpenAI and Azure stream errors do, not as a provider that "could not
// be reached": the provider answered.
func TestB3ProviderFailure_StreamStartErrorEventIsNotUnreachable(t *testing.T) {
	cfg := func(url string) config.ProviderConfig {
		return config.ProviderConfig{BaseURL: url, APIKey: "test-api-key", DefaultTimeout: 10 * time.Second, MaxConcurrent: 10, ConnPoolSize: 5}
	}

	anthropicUp := b3SSEUpstream(t, "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n")
	ap, err := anthropic.New("p1", cfg(anthropicUp.URL))
	if err != nil {
		t.Fatal(err)
	}
	geminiUp := b3SSEUpstream(t, "data: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n")
	gp, err := gemini.New("p1", cfg(geminiUp.URL))
	if err != nil {
		t.Fatal(err)
	}

	for _, tc := range []struct {
		name    string
		err     error
		message string
	}{
		{"anthropic", b3StreamFirstError(t, ap.StreamChatCompletion, "claude-sonnet-5-5"), "Overloaded"},
		{"gemini", b3StreamFirstError(t, gp.StreamChatCompletion, "gemini-3.7-flash"), "backend exploded"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := providerFailure(&models.RequestContext{Provider: "p1"}, tc.err)
			var apiErr *models.APIError
			if !errors.As(got, &apiErr) {
				t.Fatalf("providerFailure = %v, want an APIError", got)
			}
			want := `Provider "p1" failed: ` + tc.message
			if apiErr.Message != want || strings.Contains(apiErr.Message, "could not be reached") {
				t.Errorf("message = %q, want %q", apiErr.Message, want)
			}
			if apiErr.Status != http.StatusBadGateway || apiErr.Type != models.ErrTypeUpstream {
				t.Errorf("error = %d %s, want 502 %s", apiErr.Status, apiErr.Type, models.ErrTypeUpstream)
			}
		})
	}
}
