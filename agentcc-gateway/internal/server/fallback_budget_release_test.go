package server

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

type refuseBudgetPlugin struct {
	refuseModel string
}

func (p *refuseBudgetPlugin) Name() string     { return "test-budget" }
func (p *refuseBudgetPlugin) Priority() int    { return 1 }
func (p *refuseBudgetPlugin) Enabled() bool    { return true }
func (p *refuseBudgetPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *refuseBudgetPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *refuseBudgetPlugin) HoldAttempt(_ context.Context, _ *models.RequestContext, _ models.AttemptKind, _, model string) *models.APIError {
	if model == p.refuseModel {
		return models.ErrTooManyRequests("budget refused fallback")
	}
	return nil
}

type recordingReleaseBilling struct {
	released []int64
}

func (b *recordingReleaseBilling) ReserveAdd(_ *models.RequestContext, _, _ string) (bool, error) {
	return true, nil
}
func (b *recordingReleaseBilling) Void(_ *models.RequestContext, _ string) {}
func (b *recordingReleaseBilling) ReleaseLastAdd(rc *models.RequestContext) {
	if !rc.Billing.LastAddPending {
		return
	}
	rc.Billing.LastAddPending = false
	b.released = append(b.released, rc.Billing.LastAddMicros)
	rc.Billing.HoldMicros = max(rc.Billing.HoldMicros-rc.Billing.LastAddMicros, 0)
	rc.Billing.LastAddMicros = 0
}

func TestStartAttempt_ReleasesSkippedFallbackHoldWhenBudgetRefuses(t *testing.T) {
	eng := pipeline.NewEngine()
	eng.Register(&refuseBudgetPlugin{refuseModel: "expensive-fallback"})

	bill := &recordingReleaseBilling{}
	h := &Handlers{engine: eng}
	h.SetBilling(bill)

	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.RequestID = "req-fallback-budget-skip"
	rc.Request = &models.ChatCompletionRequest{Model: "primary-model"}
	rc.Billing.Reserved = true
	rc.Billing.HoldMicros = 43_000 + 108_000
	rc.Billing.LastAddPending = true
	rc.Billing.LastAddMicros = 108_000

	// First fallback is refused by budget: startAttempt must release its 108_000 hold.
	_, finish, refusal := h.startAttempt(context.Background(), rc, models.AttemptModelFallback, models.ReasonStatus5xx, "openai", "expensive-fallback", models.CredentialManaged)
	if refusal != models.ReasonSkippedBudget || finish != nil {
		t.Fatalf("got refusal=%q finish=%v, want %q and nil", refusal, finish != nil, models.ReasonSkippedBudget)
	}
	if len(bill.released) != 1 || bill.released[0] != 108_000 {
		t.Fatalf("released=%v, want [108000]", bill.released)
	}
	if rc.Billing.HoldMicros != 43_000 || rc.Billing.LastAddPending {
		t.Fatalf("HoldMicros=%d LastAddPending=%v, want 43000 and false", rc.Billing.HoldMicros, rc.Billing.LastAddPending)
	}

	// Second fallback is admitted and dispatched: its hold must stay and LastAddPending clears.
	rc.Billing.HoldMicros += 600
	rc.Billing.LastAddPending = true
	rc.Billing.LastAddMicros = 600
	_, finish, refusal = h.startAttempt(context.Background(), rc, models.AttemptModelFallback, models.ReasonStatus5xx, "openai", "cheap-fallback", models.CredentialManaged)
	if refusal != "" || finish == nil {
		t.Fatalf("second fallback refused=%q finish=%v, want dispatched", refusal, finish != nil)
	}
	defer finish(nil, nil, nil)
	if len(bill.released) != 1 {
		t.Fatalf("dispatched fallback hold was unexpectedly released: %v", bill.released)
	}
	if rc.Billing.HoldMicros != 43_600 || rc.Billing.LastAddPending {
		t.Fatalf("HoldMicros=%d LastAddPending=%v, want 43600 and false", rc.Billing.HoldMicros, rc.Billing.LastAddPending)
	}
}
