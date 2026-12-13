package anthropic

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

// An error event that is the first thing on a stream is still an answer from
// Anthropic: it carries an upstream status, so the server does not word it as
// a provider that "could not be reached" (the wording for UpstreamStatus and
// ProviderStatus both 0).
func TestB3StreamChatCompletion_ErrorAtStreamStartCarriesUpstreamStatus(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n")
	}))
	defer ts.Close()

	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`), &req); err != nil {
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
	if apiErr.UpstreamStatus != 529 || apiErr.ProviderStatus != 0 || !apiErr.ProviderRejected {
		t.Errorf("UpstreamStatus = %d, ProviderStatus = %d, ProviderRejected = %v; want 529, 0, true",
			apiErr.UpstreamStatus, apiErr.ProviderStatus, apiErr.ProviderRejected)
	}
	if apiErr.Message != "Overloaded" || apiErr.Code != "provider_overloaded_error" {
		t.Errorf("error = %s %q, want provider_overloaded_error %q", apiErr.Code, apiErr.Message, "Overloaded")
	}
}

// Each error type's upstream status is the one Anthropic documents for it,
// 502 for one it does not name; an unparsable event is a 502 too.
func TestB3ParseStreamError_UpstreamStatusByType(t *testing.T) {
	for _, tc := range []struct {
		data string
		want int
	}{
		{`{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}`, http.StatusTooManyRequests},
		{`{"type":"error","error":{"type":"api_error","message":"boom"}}`, http.StatusInternalServerError},
		{`{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}`, 529},
		{`{"type":"error","error":{"type":"invalid_request_error","message":"bad"}}`, http.StatusBadRequest},
		{`{"type":"error","error":{"type":"something_new","message":"odd"}}`, http.StatusBadGateway},
		{`not json`, http.StatusBadGateway},
	} {
		e := parseStreamError([]byte(tc.data))
		if e == nil {
			t.Fatalf("parseStreamError(%s) = nil", tc.data)
		}
		if e.UpstreamStatus != tc.want || e.ProviderStatus != 0 || !e.ProviderRejected {
			t.Errorf("parseStreamError(%s): UpstreamStatus = %d, ProviderStatus = %d, ProviderRejected = %v; want %d, 0, true",
				tc.data, e.UpstreamStatus, e.ProviderStatus, e.ProviderRejected, tc.want)
		}
	}
}
