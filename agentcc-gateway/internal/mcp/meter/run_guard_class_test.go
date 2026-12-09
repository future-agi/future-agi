package meter

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestRunGuardRefusalsShareTheLimitClass: every run guard refusal is a run
// limit, so its record and span carry the gateway's budget class, the same
// class as a run over its envelope. A paused run's refusal parks nothing for a
// person to approve, so it is never classed approval_required.
func TestRunGuardRefusalsShareTheLimitClass(t *testing.T) {
	envelope := Classify(Input{Denied: true, Code: "agent_envelope_exceeded"})
	if envelope.ErrorClass != string(models.ErrClassBudget) {
		t.Fatalf("agent_envelope_exceeded class = %q, want %q", envelope.ErrorClass, models.ErrClassBudget)
	}
	for _, code := range []string{"agent_run_paused", "agent_run_stopped", "agent_envelope_exceeded"} {
		got := Classify(Input{Denied: true, Code: code})
		want := Class{Outcome: OutcomeDenied, ErrorClass: envelope.ErrorClass, ErrorOrigin: OriginGateway, ErrorCode: code}
		if got != want {
			t.Errorf("Classify(%s) = %+v, want %+v", code, got, want)
		}
		if got.ErrorClass == "approval_required" {
			t.Errorf("%s is classed approval_required, but it created no approval", code)
		}
	}
}

// TestOnlyApprovalCodesAreClassedApprovalRequired: approval_required is the
// class of a call held for a person's approval, and of no other refusal.
func TestOnlyApprovalCodesAreClassedApprovalRequired(t *testing.T) {
	approval := map[string]bool{"approval_required": true, "approval_mismatch": true}
	for code, class := range denialClasses {
		if (class == "approval_required") != approval[code] {
			t.Errorf("%s is classed %q; approval_required is only for %v", code, class, approval)
		}
	}
}
