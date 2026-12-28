package main

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Before a call to another vendor's model a hard budget holds its max_tokens at the list
// price: here two at once have no room. After it the budget counts the tokens that were used.
func TestABudgetHoldsAndGivesBackAtTheListPrice(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	for _, name := range []string{"openai", "azure", "openrouter", "our-proxy"} {
		for _, model := range []string{"claude-opus-4-5", "claude-sonnet-4.5", "grok-4.7"} {
			list, ok := db.ProviderPricing(model, "our-proxy", "")
			if !ok {
				t.Fatalf("%s has no list price", model)
			}
			most := 4096
			cost := costplugin.New(true, getDB, tenant.NewStore(), nil)
			p := burstPlugin(1.5*float64(most)*list.OutputPerToken, false)
			p.SetAdmissionEstimator(orgAdmissionEstimator(server.ModelDBPriceLookup(getDB), cost.AdmissionPrice, nil, 0, most))
			call := func() *models.RequestContext {
				rc := estimateRC(model, name, models.BillingModeBYOK, "chat")
				rc.Request.MaxTokens = &most
				return rc
			}
			for i := range 6 {
				rc := call()
				first, second := burst(t, p, 1, func() *models.RequestContext { return rc }), burst(t, p, 1, call)
				if first != 1 || second != 0 {
					t.Errorf("%s, %s, round %d: let through %d, and %d beside it, want 1 and 0", name, model, i+1, first, second)
				}
				rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50}}
				cost.ProcessResponse(context.Background(), rc)
				p.ProcessResponse(context.Background(), rc)
			}
		}
	}
}
