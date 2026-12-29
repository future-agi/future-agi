package cost

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type servedPriceTableStub struct{}

func (servedPriceTableStub) PriceTableName() string { return "gemini" }

func TestPriceTableNameUsesServedByForGeminiDirect(t *testing.T) {
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"gemini/gemini-4-argon": {
			ID:      "gemini/gemini-4-argon",
			Pricing: modeldb.PricingInfo{InputPerToken: 2e-6, OutputPerToken: 1e-5},
		},
	}, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	p.SetPriceTables(func(_, _ string) string { return "" })

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "chat"
	rc.Provider = "gemini_direct"
	rc.Model = "gemini-4-argon"
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	rc.ServedBy = servedPriceTableStub{}
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100}}

	if got := p.priceTableName(rc, rc.Provider); got != "gemini" {
		t.Fatalf("priceTableName = %q, want %q", got, "gemini")
	}
	p.ProcessResponse(context.Background(), rc)
	if got := rc.Metadata["cost"]; got != "0.003000" {
		t.Fatalf("cost = %q, want %q", got, "0.003000")
	}
}
