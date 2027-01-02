package mcp

import (
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestBuildRecordDropsErrorMessageOutsideFullContentMode(t *testing.T) {
	srv := &Server{}
	canary := "CANARY_SECRET_CUSTOMER_ARG_9921"
	now := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)

	makeCC := func(mode models.ContentMode) *CallContext {
		return &CallContext{
			ToolCallID: "tc-1",
			RequestID:  "req-1",
			OrgConfig: &tenant.OrgConfig{
				Privacy: &tenant.PrivacyConfig{ContentMode: string(mode)},
			},
			Principal: Principal{OrgID: "org-1", KeyID: "key-1"},
			Timings:   CallTimings{Started: now.Add(-10 * time.Millisecond)},
			Decision: &Denial{
				Type:    "upstream_error",
				Code:    "upstream_rpc_error",
				Message: "invalid argument value: " + canary,
			},
		}
	}

	// Metadata-only mode: keep stable error code/class/origin, drop free-text error message.
	metaRec := srv.buildRecord(makeCC(models.ContentModeMetadata), now, now)
	if metaRec.ContentMode != string(models.ContentModeMetadata) {
		t.Fatalf("expected metadata content mode, got %q", metaRec.ContentMode)
	}
	if metaRec.ErrorMessage != "" {
		t.Fatalf("metadata mode leaked error message: %q", metaRec.ErrorMessage)
	}
	if strings.Contains(metaRec.ErrorMessage, canary) {
		t.Fatalf("metadata mode error message contains canary")
	}
	if metaRec.ErrorCode == "" || metaRec.ErrorClass == "" || metaRec.ErrorOrigin == "" {
		t.Fatalf("metadata mode dropped error classification: code=%q class=%q origin=%q", metaRec.ErrorCode, metaRec.ErrorClass, metaRec.ErrorOrigin)
	}

	// None mode: also drop free-text error message.
	noneRec := srv.buildRecord(makeCC(models.ContentModeNone), now, now)
	if noneRec.ErrorMessage != "" {
		t.Fatalf("none mode leaked error message: %q", noneRec.ErrorMessage)
	}

	// Full mode: preserve scrubbed error message.
	fullRec := srv.buildRecord(makeCC(models.ContentModeFull), now, now)
	if fullRec.ContentMode != string(models.ContentModeFull) {
		t.Fatalf("expected full content mode, got %q", fullRec.ContentMode)
	}
	if !strings.Contains(fullRec.ErrorMessage, canary) {
		t.Fatalf("full mode should retain error message, got %q", fullRec.ErrorMessage)
	}
}
