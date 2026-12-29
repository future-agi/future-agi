package cost_test

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type removeEmbeddingAtPolicy struct{}

func (*removeEmbeddingAtPolicy) Name() string      { return "owned-embedding-policy" }
func (*removeEmbeddingAtPolicy) Priority() int     { return 50 }
func (*removeEmbeddingAtPolicy) PostPriority() int { return 0 }
func (*removeEmbeddingAtPolicy) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Flags.CacheHit {
		return pipeline.PluginResult{Action: pipeline.ShortCircuit}
	}
	return pipeline.ResultContinue()
}
func (*removeEmbeddingAtPolicy) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	rc.EmbeddingResponse = nil
	rc.AddError(models.ErrGuardrailBlocked("content_blocked", "embedding output blocked"))
	return pipeline.ResultContinue()
}

func TestEmbeddingEarlyPolicyRemovalChargesDetachedUsage(t *testing.T) {
	for _, scope := range []string{"global", "tenant"} {
		for _, cache := range []bool{false, true} {
			name := scope + "/fresh"
			if cache {
				name = scope + "/semantic-cache"
			}
			t.Run(name, func(t *testing.T) {
				keys := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Key: "synthetic-embedding", KeyType: "managed", CreditBalance: 1}}})
				key := keys.List()[0]
				tenants := tenant.NewStore()
				db := modeldb.New(map[string]*modeldb.ModelInfo{"owned-embedding": {ID: "owned-embedding", Mode: modeldb.ModeEmbedding, Pricing: modeldb.PricingInfo{InputPerToken: .001}}}, nil)
				want := int64(100000)
				if scope == "tenant" {
					want = 50000
					tenants.Set("owned-org", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{"owned-embedding": {InputPerMTok: 500}}}})
				}
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Model = "owned-embedding"
				rc.EndpointType = "embedding"
				rc.Metadata[tenant.MetadataKeyOrgID] = "owned-org"
				rc.Metadata["key_type"] = "managed"
				rc.Metadata["auth_key_id"] = key.ID
				populate := func() {
					rc.EmbeddingResponse = &models.EmbeddingResponse{Usage: &models.EmbeddingUsage{PromptTokens: 100, TotalTokens: 100}}
				}
				if cache {
					want = 0
					rc.Flags.CacheHit = true
					rc.Metadata["cache_status"] = "hit_semantic"
					populate()
				}
				engine := pipeline.NewEngine(&removeEmbeddingAtPolicy{}, costPlugin.New(true, func() *modeldb.ModelDB { return db }, tenants, nil), creditsPlugin.New(true, keys))
				calls := 0
				if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { calls++; populate(); return nil }); err != nil {
					t.Fatal(err)
				}
				if got := 1000000 - auth.USDToMicros(key.BalanceUSD()); got != want {
					t.Fatalf("charged=%d want=%d metadata=%v", got, want, rc.Metadata)
				}
				if rc.EmbeddingResponse != nil {
					t.Fatal("policy output restored")
				}
				if cache && (rc.ProviderUsage != nil || calls != 0) {
					t.Fatal("cache hit invented provider work")
				}
				if !cache && (rc.ProviderUsage == nil || rc.ProviderUsage.PromptTokens != 100 || calls != 1) {
					t.Fatal("lost detached usage")
				}
			})
		}
	}
}

func TestEmbeddingEarlyPolicyRemovalSettlesManagedOrgLedger(t *testing.T) {
	for _, cache := range []bool{false, true} {
		name := "fresh"
		if cache {
			name = "cached"
		}
		t.Run(name, func(t *testing.T) {
			mem := billing.NewMemoryLedger()
			orgLedger := creditsPlugin.NewOrgLedger(mem)
			orgLedger.SetMicros("org-emb", 1_000_000)

			db := modeldb.New(map[string]*modeldb.ModelInfo{
				"owned-embedding": {
					ID:      "owned-embedding",
					Mode:    modeldb.ModeEmbedding,
					Pricing: modeldb.PricingInfo{InputPerToken: 0.001},
				},
			}, nil)
			costP := costPlugin.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
			creditsP := creditsPlugin.New(true, nil)
			creditsP.SetOrgLedger(orgLedger, true)
			creditsP.SetPrices(func(string, string, string) (models.PriceCard, bool) {
				return models.PriceCard{Prompt: 0.001, Source: models.PriceSourceModelDB}, true
			})
			engine := pipeline.NewEngine(&removeEmbeddingAtPolicy{}, costP, creditsP)

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.RequestID = "req-emb-" + name
			rc.Model = "owned-embedding"
			rc.Provider = "openai"
			rc.EndpointType = "embedding"
			rc.EmbeddingRequest = &models.EmbeddingRequest{Model: "owned-embedding", Input: json.RawMessage(`"hello world"`)}
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-emb"
			rc.Metadata["billing_mode"] = models.BillingModeManaged

			populate := func() {
				rc.EmbeddingResponse = &models.EmbeddingResponse{
					Model: "owned-embedding",
					Usage: &models.EmbeddingUsage{PromptTokens: 100, TotalTokens: 100},
				}
			}
			if cache {
				rc.Flags.CacheHit = true
				rc.Metadata["cache_status"] = "hit_exact"
				populate()
			}
			if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
				populate()
				return nil
			}); err != nil {
				t.Fatal(err)
			}

			acct, err := orgLedger.Account(context.Background(), "org-emb")
			if err != nil {
				t.Fatalf("account: %v", err)
			}
			if acct.HeldMicros != 0 {
				t.Fatalf("held_micros=%d want 0", acct.HeldMicros)
			}
			if cache {
				if acct.SpentMicros != 0 {
					t.Fatalf("cached denied embedding spent=%d want 0", acct.SpentMicros)
				}
				return
			}
			if acct.SpentMicros != 100_000 {
				t.Fatalf("withheld embedding settled spent=%d want 100000 (billing=%+v metadata=%v)", acct.SpentMicros, rc.Billing, rc.Metadata)
			}
		})
	}
}
