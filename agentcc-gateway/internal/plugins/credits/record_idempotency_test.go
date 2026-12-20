package credits

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestSettlementIdempotencyUsesValidatedServiceIdentityOnly(t *testing.T) {
	for _, tc := range []struct {
		name     string
		identity *models.InternalServiceIdentity
		want     string
	}{
		{"service", &models.InternalServiceIdentity{OrgID: "org-one"}, "dsx:one"},
		{"ordinary", nil, ""},
		{"other-org", &models.InternalServiceIdentity{OrgID: "org-other"}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.InternalService = tc.identity
			rc.Billing.IdempotencyKey = "dsx:one"
			rc.Metadata["idempotency_key"] = "forged"
			rec := settlementOf(rc, "org-one")
			value, exists := rec.FieldMap()["idempotency_key"]
			if rec.IdempotencyKey != tc.want || value != tc.want || exists != (tc.want != "") {
				t.Fatal("settlement idempotency_key escaped the service identity boundary")
			}
		})
	}
}
