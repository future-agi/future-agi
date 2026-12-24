package openai

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestChatCompletion_HTTP200WithErrorObjectAndNoChoices(t *testing.T) {
	tests := []struct {
		name               string
		body               string
		wantStatus         int
		wantUpstreamStatus int
		wantMessageSub     string
		wantUsageTotal     int
	}{
		{
			name:               "numeric HTTP error code in error object",
			body:               `{"error":{"message":"provider overloaded","type":"server_error","code":503}}`,
			wantStatus:         http.StatusBadGateway,
			wantUpstreamStatus: http.StatusServiceUnavailable,
			wantMessageSub:     "provider overloaded",
		},
		{
			name:               "string HTTP error code in error object",
			body:               `{"error":{"message":"rate limited","type":"rate_limit_error","code":"429"}}`,
			wantStatus:         http.StatusTooManyRequests,
			wantUpstreamStatus: http.StatusTooManyRequests,
			wantMessageSub:     "rate limited",
		},
		{
			name:               "non-HTTP error code defaults to 502",
			body:               `{"error":{"message":"upstream failure","type":"server_error","code":"internal_error"}}`,
			wantStatus:         http.StatusBadGateway,
			wantUpstreamStatus: http.StatusBadGateway,
			wantMessageSub:     "upstream failure",
		},
		{
			name:               "missing error code with usage preserves billing evidence",
			body:               `{"id":"chatcmpl-err-1","model":"gpt-4o","choices":null,"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20},"error":{"message":"mid-generation failure"}}`,
			wantStatus:         http.StatusBadGateway,
			wantUpstreamStatus: http.StatusBadGateway,
			wantMessageSub:     "mid-generation failure",
			wantUsageTotal:     20,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer ts.Close()

			p := newTestProvider(t, ts.URL)
			resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model: "gpt-4o",
				Messages: []models.Message{
					{Role: "user", Content: json.RawMessage(`"hello"`)},
				},
			})
			if resp != nil {
				t.Fatalf("expected nil response, got %+v", resp)
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %T: %v", err, err)
			}
			if apiErr.Status != tc.wantStatus {
				t.Errorf("Status = %d, want %d", apiErr.Status, tc.wantStatus)
			}
			if apiErr.UpstreamStatus != tc.wantUpstreamStatus {
				t.Errorf("UpstreamStatus = %d, want %d", apiErr.UpstreamStatus, tc.wantUpstreamStatus)
			}
			if !apiErr.ProviderRejected {
				t.Errorf("ProviderRejected = false, want true")
			}
			if !strings.Contains(apiErr.Message, tc.wantMessageSub) {
				t.Errorf("Message = %q, want substring %q", apiErr.Message, tc.wantMessageSub)
			}
			if tc.wantUsageTotal > 0 {
				if apiErr.BillingEvidence == nil || apiErr.BillingEvidence.Usage == nil {
					t.Fatalf("expected BillingEvidence.Usage to be populated, got %+v", apiErr.BillingEvidence)
				}
				if got := apiErr.BillingEvidence.Usage.TotalTokens; got != tc.wantUsageTotal {
					t.Errorf("BillingEvidence.Usage.TotalTokens = %d, want %d", got, tc.wantUsageTotal)
				}
			}
		})
	}
}

func TestChatCompletion_HTTP200WithChoicesAndErrorFieldStillSucceeds(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"id":"chatcmpl-ok-1","object":"chat.completion","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"error":{"message":"non-fatal warning","code":503}}`))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "gpt-4o",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hello"`)},
		},
	})
	if err != nil {
		t.Fatalf("expected success when choices are present, got error: %v", err)
	}
	if resp == nil || len(resp.Choices) != 1 {
		t.Fatalf("expected 1 choice, got %+v", resp)
	}
}
