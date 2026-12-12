package azure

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

// An "error" that is not an error object (a bare string) still ends the
// stream with an error, as public's check of a non-null "error" does; it is
// not relayed as an ordinary chunk.
func TestB3StreamChatCompletion_NonObjectErrorEndsTheStream(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\ndata: {\"error\":\"upstream exploded\"}\n\ndata: [DONE]\n\n")
	}))
	defer ts.Close()

	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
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
	if apiErr.Message != "upstream exploded" || apiErr.Status < http.StatusInternalServerError || apiErr.UpstreamStatus == 0 {
		t.Errorf("error = %d (upstream %d) %q, want a 5xx with an upstream status carrying %q",
			apiErr.Status, apiErr.UpstreamStatus, apiErr.Message, "upstream exploded")
	}
	if !apiErr.ProviderRejected || apiErr.ProviderStatus != 0 {
		t.Errorf("ProviderRejected = %v, ProviderStatus = %d; want true, 0", apiErr.ProviderRejected, apiErr.ProviderStatus)
	}
	if got != 1 {
		t.Errorf("chunks = %d, want only the 1 before the error", got)
	}
}
