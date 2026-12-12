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

// An error object that is the first thing on a stream is still an answer
// from Gemini: it carries an upstream status, so the server does not word it
// as a provider that "could not be reached" (the wording for UpstreamStatus
// and ProviderStatus both 0).
func TestB3StreamChatCompletion_ErrorAtStreamStartCarriesUpstreamStatus(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n")
	}))
	defer ts.Close()

	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"gemini-3.7-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
		t.Fatal(err)
	}
	chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), &req)
	for range chunks {
	}
	err := <-errs
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("stream ended with %v, want the upstream's error", err)
	}
	if apiErr.UpstreamStatus != http.StatusInternalServerError || apiErr.ProviderStatus != 0 || !apiErr.ProviderRejected {
		t.Errorf("UpstreamStatus = %d, ProviderStatus = %d, ProviderRejected = %v; want 500, 0, true",
			apiErr.UpstreamStatus, apiErr.ProviderStatus, apiErr.ProviderRejected)
	}
	if apiErr.Message != "backend exploded" || apiErr.Code != "provider_INTERNAL" {
		t.Errorf("error = %s %q, want provider_INTERNAL %q", apiErr.Code, apiErr.Message, "backend exploded")
	}
}

// The upstream status is the error object's code when that is an HTTP error
// status, else its RPC status's HTTP mapping, else 502.
func TestB3ParseStreamError_UpstreamStatusFromCodeOrRPCStatus(t *testing.T) {
	for _, tc := range []struct {
		data string
		want int
	}{
		{`{"error":{"code":503,"message":"busy","status":"UNAVAILABLE"}}`, http.StatusServiceUnavailable},
		{`{"error":{"message":"quota gone","status":"RESOURCE_EXHAUSTED"}}`, http.StatusTooManyRequests},
		{`{"error":{"code":8,"message":"quota gone","status":"RESOURCE_EXHAUSTED"}}`, http.StatusTooManyRequests},
		{`{"error":{"message":"late","status":"DEADLINE_EXCEEDED"}}`, http.StatusGatewayTimeout},
		{`{"error":{"message":"odd"}}`, http.StatusBadGateway},
		{`{"error":"a bare string"}`, http.StatusBadGateway},
	} {
		e := parseStreamError(tc.data)
		if e == nil {
			t.Fatalf("parseStreamError(%s) = nil", tc.data)
		}
		if e.UpstreamStatus != tc.want || e.ProviderStatus != 0 || !e.ProviderRejected {
			t.Errorf("parseStreamError(%s): UpstreamStatus = %d, ProviderStatus = %d, ProviderRejected = %v; want %d, 0, true",
				tc.data, e.UpstreamStatus, e.ProviderStatus, e.ProviderRejected, tc.want)
		}
	}
}
