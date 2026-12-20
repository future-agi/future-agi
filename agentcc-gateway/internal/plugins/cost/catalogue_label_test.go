package cost

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A BYOK request priced from the model database names its price source
// "catalogue" in the request metadata, as production does: the request log,
// its API and the console read that value. The attempt and the request's
// internal record keep the precise source, modeldb.
func TestCatalogueSourceLabelOnModelDatabasePrice(t *testing.T) {
	p := customPricingPlugin(tenant.NewStore())
	rc := byokRequest("org-without-prices", "gpt-4o", byokServedAttempt("gpt-4o"))
	p.ProcessResponse(context.Background(), rc)

	if got := rc.Metadata["cost_source"]; got != "catalogue" {
		t.Fatalf("metadata cost_source = %q, want %q", got, "catalogue")
	}
	attempts := rc.AttemptsSnapshot()
	if len(attempts) != 1 || attempts[0].CostSource != models.CostSourceModelDB {
		t.Fatalf("attempts = %+v, want one attempt priced from %q", attempts, models.CostSourceModelDB)
	}
	if rc.Billing.CostSource != models.CostSourceModelDB {
		t.Fatalf("request record source = %q, want %q", rc.Billing.CostSource, models.CostSourceModelDB)
	}
}
