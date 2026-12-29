package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An error the upstream sends mid-stream must end the stream with that error.
// Skipped, or passed on as an ordinary chunk, it left a failed stream to read
// as a finished one, and the request was logged as a success.
func TestB3StreamChatCompletion_UpstreamErrorMidStreamEndsTheStream(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}]}\n\ndata: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n")
	}))
	defer ts.Close()

	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"gemini-3.7-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
		t.Fatal(err)
	}
	chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), &req)

	got := 0
	for range chunks {
		got++
	}
	err := <-errs
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("stream ended with %v after %d chunks, want the upstream's error", err, got)
	}
	if apiErr.Message != "backend exploded" || apiErr.Status < http.StatusInternalServerError {
		t.Errorf("error = %d %q, want a 5xx carrying %q", apiErr.Status, apiErr.Message, "backend exploded")
	}
	if got == 0 {
		t.Error("the chunks before the error were not delivered")
	}
}

// On our line the error object is the provider's own error envelope
// (ProviderRejected), not an HTTP error answer: the upstream answered 200, so
// no ProviderStatus is claimed for it. A chunk whose text merely mentions an
// "error" is still an ordinary chunk.
func TestB3StreamChatCompletion_UpstreamErrorObjectIsProviderEnvelope(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"\\\"error\\\": none\"}]}}]}\n\ndata: {\"error\":{\"code\":429,\"message\":\"quota gone\",\"status\":\"RESOURCE_EXHAUSTED\"}}\n\n")
	}))
	defer ts.Close()

	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"gemini-3.7-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
		t.Fatal(err)
	}
	chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), &req)
	var text string
	for c := range chunks {
		for _, ch := range c.Choices {
			if ch.Delta.Content != nil {
				text += *ch.Delta.Content
			}
		}
	}
	if text != `"error": none` {
		t.Errorf("streamed text = %q, want the chunk that mentions an error delivered as text", text)
	}
	err := <-errs
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("stream ended with %v, want the upstream's error", err)
	}
	if !apiErr.ProviderRejected || apiErr.ProviderStatus != 0 {
		t.Errorf("ProviderRejected = %v, ProviderStatus = %d; want true, 0", apiErr.ProviderRejected, apiErr.ProviderStatus)
	}
	if apiErr.Status != http.StatusTooManyRequests || apiErr.Message != "quota gone" || apiErr.Code != "provider_RESOURCE_EXHAUSTED" {
		t.Errorf("error = %d %s %q, want 429 provider_RESOURCE_EXHAUSTED %q", apiErr.Status, apiErr.Code, apiErr.Message, "quota gone")
	}
}
