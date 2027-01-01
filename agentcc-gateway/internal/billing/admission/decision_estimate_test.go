package admission

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestDecisionWorstCaseNeverZero(t *testing.T) {
	raw := []byte(`{"model":"typesafe-ai/jev","state":{"ticket":"charged twice"},"questions":{"q1":{"type":"noul"}}}`)
	decReq, apiErr := models.ParseDecisionRequest(raw)
	if apiErr != nil {
		t.Fatalf("ParseDecisionRequest: %v", apiErr)
	}
	jevCard := models.PriceCard{Prompt: 4.2e-8, Completion: 0, Source: models.PriceSourceCatalog}

	t.Run("endpoint_set", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "decision"
		rc.DecisionRequest = decReq
		rc.Billing.EndpointSet = []models.EndpointRef{{ID: "vercel:typesafe-ai/jev", Price: jevCard}}

		est := WorstCase(rc, "vercel", "typesafe-ai/jev", nil, 0, 4096)
		if !est.Priced || est.Micros <= 0 {
			t.Fatalf("Estimate = %+v, want Priced=true and Micros > 0", est)
		}
		if est.Card == nil || est.Card.Prompt != jevCard.Prompt {
			t.Fatalf("Card = %+v, want %+v", est.Card, jevCard)
		}
	})

	t.Run("reserve_price_without_endpoint_set", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "decision"
		rc.DecisionRequest = decReq
		rc.Billing.ReservePrice = &jevCard

		est := WorstCase(rc, "typesafe", "jev-latest", nil, 500, 4096)
		if !est.Priced || est.Micros <= 0 {
			t.Fatalf("Estimate = %+v, want Priced=true and Micros > 0", est)
		}
	})

	t.Run("tiny_rate_floors_to_one_micro", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "decision"
		rc.DecisionRequest = decReq
		tiny := models.PriceCard{Prompt: 1e-12, Completion: 0, Source: models.PriceSourceCatalog}
		rc.Billing.ReservePrice = &tiny

		est := WorstCase(rc, "vercel", "typesafe-ai/jev", nil, 0, 4096)
		if !est.Priced || est.Micros < 1 {
			t.Fatalf("Estimate = %+v, want Priced=true and Micros >= 1", est)
		}
	})

	t.Run("unpriced_returns_unpriced", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.EndpointType = "decision"
		rc.DecisionRequest = decReq

		est := WorstCase(rc, "vercel", "typesafe-ai/jev", nil, 0, 4096)
		if est.Priced || !est.Unpriced {
			t.Fatalf("Estimate = %+v, want Priced=false Unpriced=true", est)
		}
	})
}
