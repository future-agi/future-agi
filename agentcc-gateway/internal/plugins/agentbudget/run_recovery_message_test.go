package agentbudget

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRunStoppedNamesRecoveryPath(t *testing.T) {
	refusal := ErrRunStopped("test-run:1", "manual_review")
	want := "This run was stopped (manual_review). An Owner or Admin can resume it in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/test-run%3A1/resume/. Or start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope)."
	if refusal.Message != want {
		t.Fatalf("stopped message = %q; want %q", refusal.Message, want)
	}
	if refusal.Code != "agent_run_stopped" || refusal.Type != models.ErrTypePaymentRequired || refusal.Status != http.StatusPaymentRequired {
		t.Fatalf("stop refusal = %+v; want 402 agent_run_stopped payment_required", refusal)
	}
	meta, ok := refusal.Metadata.(models.PaymentMeta)
	if !ok || meta.Reason != "manual_review" || meta.Scope != "run:test-run:1" || meta.RemedyHint != "start_new_run" || meta.LimitSource != models.LimitSourceRunStop {
		t.Fatalf("stop refusal metadata = %+v", refusal.Metadata)
	}
}
