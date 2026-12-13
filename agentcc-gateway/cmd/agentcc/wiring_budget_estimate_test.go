package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestOrgAdmissionEstimatorPricesTheWorstCase(t *testing.T) {
	prices := func(providerID, model, endpointID string) (models.PriceCard, bool) {
		if model != "m1" {
			return models.PriceCard{}, false
		}
		return models.PriceCard{Prompt: 0.000001, Completion: 0.000002, Source: "test"}, true
	}
	max := 100
	rc := func(model, mode string) *models.RequestContext {
		return &models.RequestContext{
			EndpointType: "chat", Model: model, Provider: "p",
			Request:  &models.ChatCompletionRequest{Model: model, MaxTokens: &max},
			Metadata: map[string]string{"billing_mode": mode},
		}
	}
	est := orgAdmissionEstimator(prices, nil, 10, 4096)

	byok, ok := est(rc("m1", models.BillingModeBYOK))
	if !ok || byok <= 0 {
		t.Fatalf("BYOK estimate = %v, %v; want a positive priced estimate", byok, ok)
	}
	managed, _ := est(rc("m1", models.BillingModeManaged))
	if want := byok * 1.1; managed < want-0.000002 || managed > want+0.000002 {
		t.Errorf("managed estimate %v, want BYOK %v plus the 10%% markup", managed, byok)
	}
	if _, ok := est(rc("unknown", models.BillingModeBYOK)); ok {
		t.Error("an unpriced model must not be ok")
	}
	nonChat := rc("m1", models.BillingModeBYOK)
	nonChat.EndpointType = "embeddings"
	if usd, ok := est(nonChat); !ok || usd != 0 {
		t.Errorf("non-chat estimate = %v, %v; want 0, true", usd, ok)
	}
}
