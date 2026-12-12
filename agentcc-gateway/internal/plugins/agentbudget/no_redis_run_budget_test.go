package agentbudget

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// With no Redis a run budget limits calls in memory: calls are admitted until
// the run's spend reaches the limit, then the next is refused with the
// budget-exhausted 402, not the 503 and not admitted unheld.
func TestAgentBudgetNoRedisRunBudgetLimitsCallsInMemory(t *testing.T) {
	p := testPlugin(nil, cardFee10k, nil)
	for i := 0; i < 3; i++ {
		rc := inRun(call(t, 0), "run-mem", 0.03)
		if apiErr := admit(p, rc, nil); apiErr != nil {
			t.Fatalf("call %d: refused with %d %s, want admitted", i, apiErr.Status, apiErr.Code)
		}
		rc.Billing.UpstreamMicros = 10_000
		p.ProcessResponse(bg, rc)
		rc.RunFinalizers()
	}
	rc := inRun(call(t, 0), "run-mem", 0.03)
	wantRefusal(t, admit(p, rc, nil), http.StatusPaymentRequired, CodeBudgetExhausted, models.LimitSourceAgentBudget)

	// Another run has its own budget.
	other := inRun(call(t, 0), "run-other", 0.03)
	if apiErr := admit(p, other, nil); apiErr != nil {
		t.Fatalf("another run refused: %d %s", apiErr.Status, apiErr.Code)
	}
}

// Holds count before settlement: concurrent calls cannot hold more than the limit.
func TestAgentBudgetNoRedisHeldCallsCountAgainstTheLimit(t *testing.T) {
	p := testPlugin(nil, cardFee10k, nil)
	a := inRun(call(t, 0), "run-held", 0.015)
	if apiErr := admit(p, a, nil); apiErr != nil {
		t.Fatal(apiErr)
	}
	b := inRun(call(t, 0), "run-held", 0.015)
	wantRefusal(t, admit(p, b, nil), http.StatusPaymentRequired, CodeBudgetExhausted, models.LimitSourceAgentBudget)
}
