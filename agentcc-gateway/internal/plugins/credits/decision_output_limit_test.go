package credits

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestDecisionReserveNilChatRequestWithOutputCeilingDoesNotPanic(t *testing.T) {
	ledger := NewOrgLedger(nil)
	if _, err := ledger.Grant(context.Background(), "org-dec", billing.GrantPush{
		GrantedTotalMicros: 1_000_000,
		Version:            1,
	}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	p := New(true, nil)
	p.SetOrgLedger(ledger, true)

	decReq, apiErr := models.ParseDecisionRequest([]byte(`{"model":"typesafe-ai/jev","state":"hello","questions":{"q1":{"type":"noul"}}}`))
	if apiErr != nil {
		t.Fatalf("ParseDecisionRequest: %v", apiErr)
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "req-dec-ceiling"
	rc.EndpointType = "decision"
	rc.Provider = "vercel"
	rc.Model = "typesafe/jev-latest"
	rc.DecisionRequest = decReq
	rc.DecisionRequest.SetUpstreamModel("typesafe-ai/jev")
	rc.Metadata["billing_mode"] = models.BillingModeManaged
	rc.Metadata["org_id"] = "org-dec"
	rc.Metadata["key_org_id"] = "org-dec"
	// Regression: OutputCeiling > 0 with rc.Request == nil previously panicked
	// dereferencing rc.Request.MaxTokens in holdOutput.
	rc.Billing.OutputCeiling = 1024
	jevCard := models.PriceCard{Prompt: 4.2e-8, Completion: 0, Source: models.PriceSourceCatalog}
	rc.Billing.ReservePrice = &jevCard
	rc.Billing.EndpointSet = []models.EndpointRef{{ID: "vercel:typesafe-ai/jev", Price: jevCard}}

	if refused := p.reserve(context.Background(), rc); refused != nil {
		t.Fatalf("reserve refused: %+v", refused)
	}
	if !rc.Billing.Reserved || rc.Billing.HoldMicros <= 0 {
		t.Fatalf("Reserved=%v HoldMicros=%d, want reserved positive hold", rc.Billing.Reserved, rc.Billing.HoldMicros)
	}
	if got := modelOf(rc); got != "typesafe-ai/jev" {
		t.Errorf("modelOf(rc) = %q, want typesafe-ai/jev", got)
	}
	rc.RunFinalizers()
}
