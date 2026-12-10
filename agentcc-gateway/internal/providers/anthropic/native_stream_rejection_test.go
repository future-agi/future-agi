package anthropic

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A native stream the provider refuses with a 4xx reports the provider's
// status mapped to gateway-owned fields; a 5xx reports 502. Neither carries
// any of the provider's response body.
func TestStreamAnthropicMessage_ProviderRejectionKeepsMappedStatus(t *testing.T) {
	tests := []struct {
		name       string
		status     int
		wantType   string
		wantStatus int
	}{
		{"bad request", http.StatusBadRequest, models.ErrTypeInvalidRequest, http.StatusBadRequest},
		{"unauthorized", http.StatusUnauthorized, models.ErrTypeAuthentication, http.StatusUnauthorized},
		{"not found", http.StatusNotFound, models.ErrTypeNotFound, http.StatusNotFound},
		{"rate limited", http.StatusTooManyRequests, models.ErrTypeRateLimit, http.StatusTooManyRequests},
		{"server error", http.StatusInternalServerError, models.ErrTypeUpstream, http.StatusBadGateway},
		{"unavailable", http.StatusServiceUnavailable, models.ErrTypeUpstream, http.StatusBadGateway},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tt.status)
				_, _ = w.Write([]byte(`{"error":"provider-detail-marker"}`))
			}))
			defer ts.Close()

			stream, status, err := newTestProvider(t, ts.URL).StreamAnthropicMessage(
				context.Background(), []byte(`{}`), nil)
			if stream != nil {
				_ = stream.Close()
				t.Fatal("stream is non-nil for a rejected request")
			}
			if status != tt.status {
				t.Errorf("status = %d, want %d", status, tt.status)
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("error = %v, want *models.APIError", err)
			}
			if apiErr.Status != tt.wantStatus {
				t.Errorf("APIError.Status = %d, want %d", apiErr.Status, tt.wantStatus)
			}
			if apiErr.Type != tt.wantType {
				t.Errorf("APIError.Type = %q, want %q", apiErr.Type, tt.wantType)
			}
			if strings.Contains(apiErr.Message, "provider-detail-marker") {
				t.Errorf("message %q carries the provider body", apiErr.Message)
			}
		})
	}
}
