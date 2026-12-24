package openai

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
func TestStreamChatCompletion_UpstreamErrorMidStreamEndsTheStream(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\ndata: {\"error\":{\"message\":\"upstream exploded\",\"type\":\"server_error\",\"code\":\"server_error\"}}\n\n")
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
	if apiErr.Message != "upstream exploded" || apiErr.Status < http.StatusInternalServerError {
		t.Errorf("error = %d %q, want a 5xx carrying %q", apiErr.Status, apiErr.Message, "upstream exploded")
	}
	if got == 0 {
		t.Error("the chunks before the error were not delivered")
	}
}

// An invalid request reported in place of a chunk is a 400; other failures and
// a refused key keep the 502.
func TestStreamErrorEnvelope_BadRequestStays400(t *testing.T) {
	for _, tc := range []struct {
		data, code string
		status     int
		upstream   int
	}{
		{`{"error":{"message":"m","type":"invalid_request_error","code":"json_validate_failed"}}`, "json_validate_failed", 400, 400},
		{`{"error":{"message":"m","type":"invalid_request_error","code":null}}`, "provider_400", 400, 400},
		{`{"error":{"message":"m","code":400}}`, "provider_400", 400, 400},
		{`{"error":{"message":"m","type":"invalid_request_error","code":"invalid_api_key"}}`, "provider_502", 502, 502},
		{`{"error":{"message":"m","type":"invalid_request_error","code":429}}`, "provider_429", 502, 429},
		{`{"error":{"message":"m","type":"invalid_request_error","code":"400"}}`, "provider_400", 400, 400},
		{`{"error":{"message":"m","type":"invalid_request_error","code":"429"}}`, "provider_502", 502, 502},
		{`{"error":{"message":"Incorrect API key provided: x","type":"invalid_request_error","code":null}}`, "provider_502", 502, 502},
		{`{"error":{"message":"API key not valid.","code":400}}`, "provider_400", 502, 400},
		{`{"error":{"message":"m","type":500,"code":"internal"}}`, "provider_502", 502, 502},
		{`{"error":{"message":"m","type":"server_error"}}`, "provider_502", 502, 502},
	} {
		e, _ := streamErrorEnvelope([]byte(tc.data))
		if e == nil || e.Status != tc.status || e.UpstreamStatus != tc.upstream || e.Code != tc.code || !e.ProviderRejected || e.BillingEvidence == nil {
			t.Errorf("%s: got %+v; want status %d, upstream %d, code %s", tc.data, e, tc.status, tc.upstream, tc.code)
		}
	}
}
