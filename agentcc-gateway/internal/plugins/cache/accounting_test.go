package cache

import (
	"context"
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

func TestCachedProviderWorkIsChargedOnce(t *testing.T) {
	const model = "gpt-4o"
	const token = "synthetic-cache-accounting"
	const prompt = "what is the capital of France"
	keys := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys:    []config.AuthKeyConfig{{Key: token, KeyType: "managed", CreditBalance: 1}},
	})
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		model: {ID: model, Mode: modeldb.ModeChat, Pricing: modeldb.PricingInfo{InputPerToken: 0.001, OutputPerToken: 0.002}},
	}, nil)
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org:           &config.BudgetLevelConfig{Limit: 1, Period: "monthly"},
	})
	p, _, _ := newTestSemanticPlugin()
	p.SetEdgeHandler(NewEdgeCacheHandler(config.CacheEdgeConfig{Enabled: true}))
	engine := pipeline.NewEngine(
		authplugin.New(keys, true),
		budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
		p,
		cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil),
		credits.New(true, keys),
	)

	providerCalls := 0
	send := func(prompt, etag string) *models.RequestContext {
		t.Helper()
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Model = model
		rc.Request = makeReq(model, prompt)
		rc.Metadata["authorization"] = "Bearer " + token
		if etag != "" {
			rc.Metadata["if_none_match"] = etag
		}
		err := engine.Process(context.Background(), rc, func(_ context.Context, rc *models.RequestContext) error {
			providerCalls++
			rc.Response = makeResp("fresh")
			rc.Response.Usage = &models.Usage{PromptTokens: 2, CompletionTokens: 3, TotalTokens: 5}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
		return rc
	}

	first := send(prompt, "")
	if got := first.Metadata["cache_status"]; got != "miss" {
		t.Fatalf("first request: cache status = %q, want miss", got)
	}
	key := keys.Get(first.Metadata["auth_key_id"])
	// One dollar less two input tokens at $0.001 and three output tokens at $0.002.
	const wantBalance = 992_000
	const wantSpend = 0.008
	if got := key.BalanceMicros(); got != wantBalance {
		t.Fatalf("first request: balance = %d micros, want %d", got, wantBalance)
	}
	if spend, _ := tracker.GetSpend("org", ""); math.Abs(spend-wantSpend) > 1e-9 {
		t.Fatalf("first request: budget spend = %v, want %v", spend, wantSpend)
	}
	for _, tc := range []struct{ status, prompt, etag string }{
		{"hit_exact", prompt, ""},
		{"hit_semantic", "What is the capital of France.", ""},
		{"hit_conditional", prompt, first.Metadata["edge_cache_etag"]},
	} {
		rc := send(tc.prompt, tc.etag)
		if got := rc.Metadata["cache_status"]; !rc.Flags.CacheHit || got != tc.status {
			t.Fatalf("repeat request: hit = %t, status = %q, want %s", rc.Flags.CacheHit, got, tc.status)
		}
		// post_cost is skipped on cache hits; post_credits runs to settle any
		// pre-cache reservation to zero without charging (verified by balance below).
		if _, ran := rc.Timings["post_cost"]; ran {
			t.Errorf("%s: post_cost ran on cached work", tc.status)
		}
		if got := key.BalanceMicros(); got != wantBalance {
			t.Errorf("%s: balance = %d micros, want %d", tc.status, got, wantBalance)
		}
		if spend, _ := tracker.GetSpend("org", ""); math.Abs(spend-wantSpend) > 1e-9 {
			t.Errorf("%s: budget spend = %v, want %v", tc.status, spend, wantSpend)
		}
	}
	if providerCalls != 1 {
		t.Errorf("provider calls = %d, want 1", providerCalls)
	}
}
