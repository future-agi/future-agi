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

// A native stream the provider refuses with a status in 400-599 preserves the
// real upstream status (mapping 5xx to 502) and marks the error so
// InspectedUpstreamRejection reconstructs a gateway-owned refusal with none of
// the provider's response body carried.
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
			if apiErr.UpstreamStatus != tt.status || apiErr.ProviderStatus != tt.status {
				t.Errorf("UpstreamStatus=%d ProviderStatus=%d, want %d", apiErr.UpstreamStatus, apiErr.ProviderStatus, tt.status)
			}
			safe := apiErr.InspectedUpstreamRejection()
			if safe == nil {
				t.Fatalf("InspectedUpstreamRejection() = nil for %+v", apiErr)
			}
			if safe.Status != tt.wantStatus || safe.Type != tt.wantType || safe.UpstreamStatus != tt.status {
				t.Errorf("safe = %+v, want status=%d type=%q upstream=%d", safe, tt.wantStatus, tt.wantType, tt.status)
			}
			if want := models.UpstreamRejection(tt.wantStatus); safe.Code != want.Code || safe.Message != want.Message {
				t.Errorf("safe = %+v, want code=%q message=%q", safe, want.Code, want.Message)
			}
			if strings.Contains(safe.Message, "provider-detail-marker") {
				t.Errorf("inspected message %q carries the provider body", safe.Message)
			}
		})
	}
}
