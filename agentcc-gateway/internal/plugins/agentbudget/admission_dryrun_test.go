package agentbudget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestAdmissionDryRunCallCapDoesNotKeepRunState(t *testing.T) {
	p := New(Deps{})
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
	rc.Request = &models.ChatCompletionRequest{Model: "vendor/model"}
	rc.Metadata["org_id"] = "org"
	capUSD := 2.0
	org := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, MaxCallCostUSD: &capUSD}}
	if err := p.CallCap(rc, org); err != nil {
		t.Fatal(err)
	}
	if rc.Billing.CallCapUSD == nil || *rc.Billing.CallCapUSD != capUSD {
		t.Fatalf("dry-run skipped the actual cap decision: %+v", rc.Billing.CallCapUSD)
	}
	p.ProcessRequest(context.Background(), rc)
	p.ProcessResponse(context.Background(), rc)
	if _, retained := p.states.Load(rc); retained {
		t.Fatal("dry-run retained request state outside the request")
	}
}
