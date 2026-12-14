package logging

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBuildRecord_NonStreamClientCancelOverrides502(t *testing.T) {
	rc := models.NewRequestContext("req-cancel-502", "chat", "openai", "gpt-4o", false)
	rc.Errors = append(rc.Errors, models.ErrUpstreamProvider(502, "upstream request failed: context canceled"))
	rc.Metadata["call_end"] = "client_cancelled"

	rec := buildRecord(rc, config.RequestLoggingConfig{})
	if rec.StatusCode != 499 {
		t.Fatalf("StatusCode = %d, want 499", rec.StatusCode)
	}
	if rec.ErrorCode != "client_cancelled" {
		t.Fatalf("ErrorCode = %q, want client_cancelled", rec.ErrorCode)
	}
}
