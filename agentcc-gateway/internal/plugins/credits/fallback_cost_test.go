package credits

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

// A prepaid key is debited the request's cost, so neither the second price
// list nor a cost the provider states may set one.
func TestFallbackCostNeverDebitsAPrepaidKey(t *testing.T) {
	first := modeldb.New(modeldb.BundledModels, nil)
	second := modeldb.New(map[string]*modeldb.ModelInfo{
		"acme/second-list": {Provider: "acme", Mode: modeldb.ModeChat, Pricing: modeldb.PricingInfo{InputPerToken: 1e-3, OutputPerToken: 1e-3}},
	}, nil)
	for _, model := range []string{"second-list", "nobody-lists-this"} {
		for keyType, wantCost := range map[string]bool{"managed": false, "byok": true} {
			t.Run(model+"/"+keyType, func(t *testing.T) {
				ks := newKeyStore()
				key := findKey(ks, keyType)
				before := key.BalanceMicros()
				cost := costplugin.New(true, func() *modeldb.ModelDB { return first }, nil, nil)
				cost.SetFallbackModelDB(func() *modeldb.ModelDB { return second })
				cost.SetStatedCostProviders(func(*models.RequestContext) bool { return true })

				rc := makeRC(key.ID, keyType)
				defer rc.Release()
				rc.Provider, rc.Model = "acme", model
				var usage models.Usage
				if err := json.Unmarshal([]byte(`{"prompt_tokens":1000,"completion_tokens":100,"cost":5}`), &usage); err != nil {
					t.Fatal(err)
				}
				rc.Response = &models.ChatCompletionResponse{Usage: &usage}
				cost.ProcessResponse(context.Background(), rc)
				New(true, ks).ProcessResponse(context.Background(), rc)

				if got := key.BalanceMicros(); got != before {
					t.Errorf("balance went from %d to %d micros", before, got)
				}
				if _, priced := rc.Metadata["cost"]; priced != wantCost {
					t.Errorf("metadata = %v, want a cost: %t", rc.Metadata, wantCost)
				}
			})
		}
	}
}
