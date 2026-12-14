package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestTelemetryDropsHandlerRequiresAdminAuthAndReportsDrops(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", "test-admin-token")
	s := &Server{
		cfg: &config.Config{
			Admin: config.AdminConfig{Token: "test-admin-token"},
		},
	}
	s.SetTelemetryDropSources(func() int64 { return 17 })

	// Unauthenticated request must be refused.
	reqNoAuth := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	recNoAuth := httptest.NewRecorder()
	s.telemetryDropsHandler(recNoAuth, reqNoAuth)
	if recNoAuth.Code != http.StatusUnauthorized && recNoAuth.Code != http.StatusForbidden {
		t.Fatalf("unauthenticated status = %d, want 401/403", recNoAuth.Code)
	}

	// Admin token returns dropped counter.
	reqAuth := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	reqAuth.Header.Set("Authorization", "Bearer test-admin-token")
	recAuth := httptest.NewRecorder()
	s.telemetryDropsHandler(recAuth, reqAuth)
	if recAuth.Code != http.StatusOK {
		t.Fatalf("authenticated status = %d, want 200", recAuth.Code)
	}
	var body map[string]int64
	if err := json.NewDecoder(recAuth.Body).Decode(&body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if got := body["log_flusher_dropped_records"]; got != 17 {
		t.Fatalf("log_flusher_dropped_records = %d, want 17", got)
	}
}
