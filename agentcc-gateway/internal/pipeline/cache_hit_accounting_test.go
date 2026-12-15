package pipeline_test

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

// On dev the engine skipped cost and credits only for cache_status ==
// "hit_exact", and budget never skipped: semantic and conditional hits were
// charged and every hit counted toward budget spend. accountAttempt now skips
// all attempt accounting for any cache hit, because no provider call was made.
// This pins that contract with the real cost, credits and budget plugins.
func TestCacheHitsRecordNoCostCreditsOrBudgetSpend(t *testing.T) {
	for _, tc := range []struct {
		status   string
		cacheHit bool
		charged  bool
	}{
		{status: "", charged: true}, // control: a real provider call is charged
		{status: "hit_exact", cacheHit: true},
		{status: "hit_semantic", cacheHit: true},
		{status: "hit_conditional", cacheHit: true},
	} {
		name := tc.status
		if name == "" {
			name = "miss"
		}
		t.Run(name, func(t *testing.T) {
			db := modeldb.New(map[string]*modeldb.ModelInfo{"gpt-4o": {
				ID: "gpt-4o", Provider: "openai", Mode: modeldb.ModeChat,
				Pricing: modeldb.PricingInfo{InputPerToken: 2.50 / 1_000_000, OutputPerToken: 10.00 / 1_000_000},
			}}, nil)
			keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{{
				Name: "managed", Key: "sk-agentcc-managed-test", KeyType: "managed", CreditBalance: 10,
			}}})
			key := keys.List()[0]
			tracker := budgetpkg.NewTracker(config.BudgetsConfig{
				Enabled: true, DefaultPeriod: "monthly",
				Users: map[string]config.BudgetLevelConfig{"alice": {Limit: 500}},
			})
			engine := pipeline.NewEngine(
				budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
				cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil),
				credits.New(true, keys),
			)

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model, rc.Provider = "gpt-4o", "openai"
			rc.Metadata["auth_key_id"] = key.ID
			rc.Metadata["key_type"] = "managed"
			rc.Metadata["auth_key_owner"] = "alice"
			if tc.status != "" {
				rc.Metadata["cache_status"] = tc.status
			}
			rc.Flags.CacheHit = tc.cacheHit
			rc.Flags.ShortCircuited = tc.cacheHit
			// A cached response still reports the usage of the call that filled it.
			rc.Response = &models.ChatCompletionResponse{
				Model:   "gpt-4o",
				Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: []byte(`"cached"`)}, FinishReason: "stop"}},
				Usage:   &models.Usage{PromptTokens: 1000, CompletionTokens: 500, TotalTokens: 1500},
			}

			if err := engine.RunPostPlugins(context.Background(), rc); err != nil {
				t.Fatal(err)
			}

			_, costed := rc.Metadata["cost"]
			balance := key.BalanceUSD()
			spend, _ := tracker.GetSpend("user", "alice")
			if tc.charged {
				if !costed || balance >= 10 || spend <= 0 {
					t.Fatalf("provider call not charged: cost=%t balance=%f spend=%f", costed, balance, spend)
				}
				return
			}
			if costed || rc.Metadata["credits_used"] != "" || balance != 10 || spend != 0 {
				t.Fatalf("%s charged: cost=%q credits_used=%q balance=%f budget spend=%f",
					tc.status, rc.Metadata["cost"], rc.Metadata["credits_used"], balance, spend)
			}
		})
	}
}
