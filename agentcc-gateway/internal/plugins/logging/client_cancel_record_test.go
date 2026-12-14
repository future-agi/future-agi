package logging

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBuildRecord_NonStreamClientCancelOverrides502(t *testing.T) {
	rc := &models.RequestContext{
		RequestID:    "req-cancel-502",
		EndpointType: "chat",
		Provider:     "openai",
		Model:        "gpt-4o",
		Metadata:     map[string]string{"call_end": "client_cancelled"},
		Errors:       []error{models.ErrUpstreamProvider(502, "upstream request failed: context canceled")},
	}

	rec := buildRecord(rc, config.RequestLoggingConfig{})
	if rec.StatusCode != 499 {
		t.Fatalf("StatusCode = %d, want 499", rec.StatusCode)
	}
	if rec.ErrorCode != "client_cancelled" {
		t.Fatalf("ErrorCode = %q, want client_cancelled", rec.ErrorCode)
	}
}
