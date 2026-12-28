package main

import (
	"context"
	"encoding/json"
	"math"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

// With the gateway's own wiring, a call on an own key costs what the bundled list says
// for the service tier that its answer names, for every model with such prices.
func TestEveryServiceTierIsRecordedAtTheListedPrice(t *testing.T) {
	data, err := os.ReadFile("../../internal/modeldb/litellm.json")
	if err != nil {
		t.Fatal(err)
	}
	var list map[string]map[string]any
	if err := json.Unmarshal(data, &list); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	d, _ := ownKeyGateway(t, ctx, catalog.NewStore(), &mdb)
	cost := costplugin.New(true, mdb.Load, nil, nil)
	cost.SetPricer(costplugin.NewPricer(mdb.Load, func() models.PriceLookup { return d.handlers.Deps().Prices }))

	const tokens = 90_000 // below every price step for a long prompt
	checked := map[string]int{}
	// A chat answer has no count of the images it made, so a model with a price for each
	// image it makes is recorded without a cost, at any tier.
	var pricedByImage []string
	for model, entry := range list {
		provider, _ := entry["litellm_provider"].(string)
		switch {
		case strings.HasPrefix(provider, "bedrock"):
			provider = "bedrock"
		case strings.HasPrefix(provider, "vertex_ai"):
			provider = "vertex_ai"
		}
		if own, ok := list[provider+"/"+model]; ok {
			entry = own // the provider's own entry prices its calls
		}
		for _, tier := range []string{"priority", "flex", "ultrafast"} {
			in, _ := entry["input_cost_per_token_"+tier].(float64)
			out, _ := entry["output_cost_per_token_"+tier].(float64)
			if listed, _ := entry["input_cost_per_token"].(float64); in == 0 || out == 0 || listed == 0 {
				continue
			}
			recorded := func(tier string) string {
				rc := ownKeyCall(model)
				rc.Provider = provider
				rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: tokens, CompletionTokens: tokens, ServiceTier: tier}}
				rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: provider, Model: model, StartedAt: rc.StartTime,
					CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
				cost.ProcessResponse(ctx, rc)
				return rc.Metadata["cost"]
			}
			if entry["output_cost_per_image"] != nil && recorded("") == "" {
				pricedByImage = append(pricedByImage, model)
				continue
			}
			got, _ := strconv.ParseFloat(recorded(tier), 64)
			if want := tokens * (in + out); math.Abs(got-want) > 2e-6 {
				t.Errorf("%s on %s at %s costs $%.6f, the list says $%.6f", model, provider, tier, got, want)
			}
			checked[tier]++
		}
	}
	t.Log(checked, "not covered, priced by the image:", pricedByImage)
	if checked["priority"] < 200 || checked["flex"] < 200 || checked["ultrafast"] < 6 {
		t.Errorf("only %v prices were compared", checked)
	}
}
