package cost

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

func newRC(model string, promptTokens, completionTokens int) *models.RequestContext {
	return &models.RequestContext{
		Model: model,
		Response: &models.ChatCompletionResponse{
			Usage: models.MeasuredUsage(promptTokens, completionTokens),
		},
		Metadata: make(map[string]string),
		Timings:  make(map[string]time.Duration),
	}
}

// testDB creates a small ModelDB for testing cost calculations.
func testDB() *modeldb.ModelDB {
	return modeldb.New(map[string]*modeldb.ModelInfo{
		"gpt-4o": {
			ID:       "gpt-4o",
			Provider: "openai",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:  2.50 / 1_000_000,
				OutputPerToken: 10.00 / 1_000_000,
			},
		},
		"gpt-4o-mini": {
			ID:       "gpt-4o-mini",
			Provider: "openai",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       0.15 / 1_000_000,
				OutputPerToken:      0.60 / 1_000_000,
				CachedInputPerToken: 0.075 / 1_000_000,
			},
		},
		// An input price below the cached input price, as an operator
		// override of input_per_token alone can leave it.
		"cache-above-input": {
			ID:       "cache-above-input",
			Provider: "openai",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       0.05 / 1_000_000,
				OutputPerToken:      0.60 / 1_000_000,
				CachedInputPerToken: 0.075 / 1_000_000,
			},
		},
		"text-embedding-3-small": {
			ID:       "text-embedding-3-small",
			Provider: "openai",
			Mode:     modeldb.ModeEmbedding,
			Pricing: modeldb.PricingInfo{
				InputPerToken:  0.02 / 1_000_000,
				OutputPerToken: 0,
			},
		},
	}, nil)
}

func testPlugin() *Plugin {
	db := testDB()
	return New(true, func() *modeldb.ModelDB { return db }, nil, nil)
}

func disabledPlugin() *Plugin {
	db := testDB()
	return New(false, func() *modeldb.ModelDB { return db }, nil, nil)
}

// ---------------------------------------------------------------------------
// Plugin basics
// ---------------------------------------------------------------------------

func TestPlugin_Name(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	if got := p.Name(); got != "cost" {
		t.Fatalf("Name() = %q, want %q", got, "cost")
	}
}

func TestPlugin_Priority(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	if got := p.Priority(); got != 500 {
		t.Fatalf("Priority() = %d, want 500", got)
	}
}

func TestPlugin_ProcessRequest_Noop(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("gpt-4o", 100, 50)
	result := p.ProcessRequest(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Fatalf("ProcessRequest Action = %v, want Continue (%v)", result.Action, pipeline.Continue)
	}
}

// ---------------------------------------------------------------------------
// Plugin ProcessResponse
// ---------------------------------------------------------------------------

func TestProcessResponse_CalculatesCost(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("gpt-4o", 1000, 500)

	result := p.ProcessResponse(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Fatalf("ProcessResponse Action = %v, want Continue", result.Action)
	}

	costStr, ok := rc.Metadata["cost"]
	if !ok {
		t.Fatal("Metadata[cost] not set")
	}
	// gpt-4o: 1000 * 2.50/1e6 + 500 * 10.00/1e6 = 0.0025 + 0.005 = 0.0075
	want := "0.007500"
	if costStr != want {
		t.Fatalf("Metadata[cost] = %q, want %q", costStr, want)
	}
}

func TestProcessResponse_NilUsage(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := &models.RequestContext{
		Model: "gpt-4o",
		Response: &models.ChatCompletionResponse{
			Usage: nil,
		},
		Metadata: make(map[string]string),
		Timings:  make(map[string]time.Duration),
	}

	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set when Usage is nil")
	}
}

func TestProcessResponse_NilResponse(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := &models.RequestContext{
		Model:    "gpt-4o",
		Response: nil,
		Metadata: make(map[string]string),
		Timings:  make(map[string]time.Duration),
	}

	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set when Response is nil")
	}
}

func TestProcessResponse_UnknownModel(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("nonexistent-model", 1000, 500)

	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set for unknown model")
	}
}

func TestProcessResponse_Disabled(t *testing.T) {
	t.Parallel()
	p := disabledPlugin()
	rc := newRC("gpt-4o", 1000, 500)

	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set when plugin is disabled")
	}
}

func TestProcessResponse_ZeroTokens(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("gpt-4o", 0, 0)

	p.ProcessResponse(context.Background(), rc)

	costStr, ok := rc.Metadata["cost"]
	if !ok {
		t.Fatal("Metadata[cost] not set for zero tokens")
	}
	if costStr != "0.000000" {
		t.Fatalf("Metadata[cost] = %q, want %q", costStr, "0.000000")
	}
}

func TestProcessResponse_ResolvedModelFallback(t *testing.T) {
	t.Parallel()
	p := testPlugin()

	// ResolvedModel is unknown, Model is known. Should fall back to Model.
	rc := newRC("gpt-4o", 1000, 500)
	rc.ResolvedModel = "some-unknown-resolved-model"

	p.ProcessResponse(context.Background(), rc)

	costStr, ok := rc.Metadata["cost"]
	if !ok {
		t.Fatal("Metadata[cost] not set; should have fallen back to rc.Model")
	}
	want := "0.007500"
	if costStr != want {
		t.Fatalf("Metadata[cost] = %q, want %q (expected fallback to rc.Model pricing)", costStr, want)
	}
}

func TestProcessResponse_ResolvedModelPreferred(t *testing.T) {
	t.Parallel()

	// Use custom models so we can distinguish which was used.
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"resolved-model-x": {
			ID: "resolved-model-x", Provider: "test", Mode: modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{InputPerToken: 100.0 / 1_000_000, OutputPerToken: 200.0 / 1_000_000},
		},
		"requested-model-y": {
			ID: "requested-model-y", Provider: "test", Mode: modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{InputPerToken: 1.0 / 1_000_000, OutputPerToken: 2.0 / 1_000_000},
		},
	}, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)

	rc := newRC("requested-model-y", 1000, 500)
	rc.ResolvedModel = "resolved-model-x"

	p.ProcessResponse(context.Background(), rc)

	costStr, ok := rc.Metadata["cost"]
	if !ok {
		t.Fatal("Metadata[cost] not set")
	}

	// resolved-model-x: 1000*100/1e6 + 500*200/1e6 = 0.1 + 0.1 = 0.2
	want := "0.200000"
	if costStr != want {
		t.Fatalf("Metadata[cost] = %q, want %q (expected resolved model pricing)", costStr, want)
	}
}

func TestGatewayReplayDoesNotRepriceStoredCacheReads(t *testing.T) {
	const model = "gpt-4o-mini"
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
		Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{model: {InputPerMTok: 1, OutputPerMTok: 2}},
	}})
	db := testDB()
	for _, org := range []string{"", "org"} {
		backend := cache.NewMemoryBackend(cache.NewStore(4))
		cached := cacheplugin.New(backend, time.Minute)
		cached.SetSemanticStoreFromConcrete(cache.NewSemanticStore(0.9, 128, 4))
		engine := pipeline.NewEngine(cached, New(true, func() *modeldb.ModelDB { return db }, store, nil))
		request := func() *models.RequestContext {
			rc := newRC(model, 0, 0)
			rc.Response = nil
			rc.Metadata[tenant.MetadataKeyOrgID] = org
			rc.Request = &models.ChatCompletionRequest{Model: model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello there"`)}}}
			return rc
		}
		seed := request()
		if err := engine.Process(t.Context(), seed, func(_ context.Context, rc *models.RequestContext) error {
			rc.Response = newRC(model, 1000, 500).Response
			rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(800)
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		for _, status := range []string{"hit_exact", "hit_semantic"} {
			if status == "hit_semantic" {
				backend.Delete(seed.Metadata["cache_key"]) // leave only the stored semantic entry
			}
			rc := request()
			if err := engine.Process(t.Context(), rc, func(context.Context, *models.RequestContext) error {
				return fmt.Errorf("expected replay, not a provider call")
			}); err != nil {
				t.Fatal(err)
			}
			if rc.Metadata["cache_status"] != status || !rc.Flags.CacheHit || rc.Response.Usage.CachedTokens() != 800 {
				t.Fatalf("expected stored response from %s, got %q", status, rc.Metadata["cache_status"])
			}
			// Both exact and semantic gateway cache hits incur zero upstream cost.
			if got := rc.Metadata["cost"]; got != "0.000000" {
				t.Errorf("org=%q status=%s cost=%q want %q", org, status, got, "0.000000")
			}
			if got := rc.Metadata["cost_source"]; got != CostSourceCacheHit {
				t.Errorf("org=%q status=%s cost_source=%q want %q", org, status, got, CostSourceCacheHit)
			}
		}
	}
}

func TestProcessResponse_CachedCost(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("gpt-4o-mini", 1000, 500)
	rc.Metadata["cache_status"] = "hit"

	p.ProcessResponse(context.Background(), rc)

	costStr, ok := rc.Metadata["cost"]
	if !ok {
		t.Fatal("Metadata[cost] not set for cached request")
	}
	// gpt-4o-mini cached: 1000 * 0.075/1e6 + 500 * 0.60/1e6 = 0.000075 + 0.0003 = 0.000375
	want := "0.000375"
	if costStr != want {
		t.Fatalf("Metadata[cost] = %q, want %q (expected cached pricing)", costStr, want)
	}
}

// prompt_tokens counts the prompt-cache reads in prompt_tokens_details, which
// are billed at the cached input rate.
func TestProcessResponse_PromptCacheReads(t *testing.T) {
	t.Parallel()
	for _, tt := range []struct {
		name, model, cacheStatus string
		cached                   int
		want                     string
	}{
		// 200 * 0.15/1e6 + 800 * 0.075/1e6 + 500 * 0.60/1e6; 0.000450 undiscounted.
		{"reads discounted", "gpt-4o-mini", "", 800, "0.000390"},
		{"whole-request cache hit unchanged", "gpt-4o-mini", "hit", 800, "0.000375"},
		{"no cached rate unchanged", "gpt-4o", "", 800, "0.007500"},
		{"no reads unchanged", "gpt-4o-mini", "", 0, "0.000450"},
		// 1000 * 0.05/1e6 + 500 * 0.60/1e6: a cached rate above input is not applied.
		{"cached rate above input unchanged", "cache-above-input", "", 800, "0.000350"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			rc := newRC(tt.model, 1000, 500)
			rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(tt.cached)
			if tt.cacheStatus != "" {
				rc.Metadata["cache_status"] = tt.cacheStatus
			}
			testPlugin().ProcessResponse(context.Background(), rc)
			if got := rc.Metadata["cost"]; got != tt.want {
				t.Fatalf("Metadata[cost] = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestProcessResponse_NilModelDB(t *testing.T) {
	t.Parallel()
	p := New(true, func() *modeldb.ModelDB { return nil }, nil, nil)
	rc := newRC("gpt-4o", 1000, 500)

	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set when ModelDB is nil")
	}
}

// ---------------------------------------------------------------------------
// Endpoint-type-specific cost tests
// ---------------------------------------------------------------------------

func TestProcessResponse_EmbeddingCost(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := &models.RequestContext{
		Model:        "text-embedding-3-small",
		EndpointType: "embedding",
		EmbeddingResponse: &models.EmbeddingResponse{
			Object: "list",
			Model:  "text-embedding-3-small",
			Usage: &models.EmbeddingUsage{
				PromptTokens: 1000,
				TotalTokens:  1000,
			},
		},
		Metadata: make(map[string]string),
		Timings:  make(map[string]time.Duration),
	}

	result := p.ProcessResponse(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Fatalf("ProcessResponse Action = %v, want Continue", result.Action)
	}

	costStr, ok := rc.Metadata["cost"]
	if !ok {
		t.Fatal("Metadata[cost] not set for embedding endpoint")
	}
	// text-embedding-3-small: 1000 * 0.02/1e6 = 0.000020 (output tokens = 0)
	want := "0.000020"
	if costStr != want {
		t.Fatalf("Metadata[cost] = %q, want %q", costStr, want)
	}
}

func TestProcessResponse_ImageNoCost(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := &models.RequestContext{
		Model:        "gpt-4o",
		EndpointType: "image",
		Metadata:     make(map[string]string),
		Timings:      make(map[string]time.Duration),
	}

	result := p.ProcessResponse(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Fatalf("ProcessResponse Action = %v, want Continue", result.Action)
	}

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set for image endpoint")
	}
}

func TestProcessResponse_RerankNoCost(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := &models.RequestContext{
		Model:        "gpt-4o",
		EndpointType: "rerank",
		Metadata:     make(map[string]string),
		Timings:      make(map[string]time.Duration),
	}

	result := p.ProcessResponse(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Fatalf("ProcessResponse Action = %v, want Continue", result.Action)
	}

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] should not be set for rerank endpoint")
	}
}

func decisionRC(model, upstream, resolved string, input, output int) *models.RequestContext {
	rc := newRC(model, input, output)
	rc.EndpointType = "decision"
	rc.ResolvedModel = resolved
	rc.DecisionRequest = &models.DecisionRequest{Model: model, UpstreamModel: upstream}
	return rc
}

// Decision calls are priced from the "decision:" keys, never from a chat
// model of the same name.
func TestCostPlugin_Decision(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, tt := range []struct {
		name                      string
		model, upstream, resolved string
		input                     int
		want                      string
	}{
		{"resolved", "typesafe/jev-latest", "jev-latest", "jev-1.13.0", 1_000_000, "0.042000"},
		{"upstream_when_resolved_unknown", "typesafe/jev-latest", "jev-latest", "jev-9.9.9", 1_000_000, "0.042000"},
		{"perplexity", "perplexity-decider/pplx-decider-v1.1-27b", "pplx-decider-v1.1-27b", "pplx-decider-v1.1-27b", 500_000, "0.010000"},
		{"openai_luna", "openai/gpt-6-luna", "gpt-6-luna", "gpt-6-luna", 2_000_000, "0.200000"},
		{"openrouter_slash", "openrouter/typesafe/jev-1.13.0", "typesafe/jev-1.13.0", "", 1_000_000, "0.042000"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			rc := decisionRC(tt.model, tt.upstream, tt.resolved, tt.input, 99)
			p.ProcessResponse(context.Background(), rc)
			if got := rc.Metadata["cost"]; got != tt.want {
				t.Fatalf("cost = %q, want %q", got, tt.want)
			}
		})
	}

	// An unpriced decision model has no cost; it is never priced as chat.
	rc := decisionRC("x/gpt-4o", "gpt-4o", "gpt-4o", 1_000_000, 0)
	p.ProcessResponse(context.Background(), rc)
	if got, ok := rc.Metadata["cost"]; ok {
		t.Fatalf("unpriced decision model got cost %q", got)
	}
}

func TestCostPlugin_DecisionPriceDoesNotLeakIntoChat(t *testing.T) {
	const model = "fixture-decider"
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		modeldb.DecisionKeyPrefix + model: {
			Mode:    modeldb.ModeDecision,
			Pricing: modeldb.PricingInfo{InputPerToken: 1.0 / 1_000_000},
		},
	}, nil)
	if cost, ok := db.CalculateDecisionCost(model, 1_000_000, 0); !ok || cost != 1 {
		t.Fatalf("fixture decision cost = %g, %v; want 1, true", cost, ok)
	}
	if _, ok := db.Get(model); ok {
		t.Fatal("decision-only fixture has a chat entry")
	}
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	rc := newRC(model, 1_000_000, 0)
	p.ProcessResponse(context.Background(), rc)
	if got, ok := rc.Metadata["cost"]; ok {
		t.Fatalf("chat call priced at the decision price: %q", got)
	}
}

// The org's custom pricing wins over the bundled decision price, under any
// name the call goes by.
func TestCostPlugin_DecisionOrgCustomPricing(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	for _, key := range []string{"jev-1.13.0", "jev-latest", "typesafe/jev-latest"} {
		t.Run(key, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
				Enabled:       true,
				CustomPricing: map[string]*tenant.CustomPricing{key: {InputPerMTok: 1.0}},
			}})
			p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
			rc := decisionRC("typesafe/jev-latest", "jev-latest", "jev-1.13.0", 1_000_000, 0)
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != "1.000000" || rc.Metadata["cost_source"] != "org_custom" {
				t.Fatalf("cost = %q source = %q", rc.Metadata["cost"], rc.Metadata["cost_source"])
			}
		})
	}
}

func TestCacheReadPricePresence(t *testing.T) {
	const free = "coralbricks/glm-5.3-fast"
	zero, input := 0.0, 1.12e-6
	db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{
		"no-read-rate":      {Pricing: &modeldb.PricingOverride{InputPerToken: &input}},
		"free-reads":        {Pricing: &modeldb.PricingOverride{InputPerToken: &input, CachedInputPerToken: &zero}},
		"zai/glm-4.7-flash": {Pricing: &modeldb.PricingOverride{InputPerToken: &input}},
	})
	for _, tc := range []struct {
		model, global, org string
		reads              int
	}{
		{free, "0.000224", "0.000400", 800},
		{free, "0.000000", "0.000000", 1000},
		{"no-read-rate", "0.001120", "0.002000", 800},
		{"free-reads", "0.000224", "0.000400", 800},
		{"zai/glm-4.7-flash", "0.000000", "0.000000", 1000},
	} {
		store := tenant.NewStore()
		store.Set("org", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
			Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{tc.model: {InputPerMTok: 2}},
		}})
		p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
		for _, org := range []bool{false, true} {
			rc := newRC(tc.model, 1000, 0)
			rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(tc.reads)
			want, source := tc.global, CostSourceCatalogue
			if org {
				rc.Metadata[tenant.MetadataKeyOrgID] = "org"
				want, source = tc.org, CostSourceOrgCustom
			}
			p.ProcessResponse(t.Context(), rc)
			if rc.Metadata["cost"] != want || rc.Metadata["cost_source"] != source {
				t.Errorf("%s %d reads: got %v, want %s %s", tc.model, tc.reads, rc.Metadata, want, source)
			}
		}
	}
}

func TestCacheWriteRatePresenceAndMixedLifetimes(t *testing.T) {
	input := 1e-6
	db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{
		"no-write-rate": {Pricing: &modeldb.PricingOverride{InputPerToken: &input}},
	})
	for _, tc := range []struct{ model, global, org string }{
		// Half of the 10k writes are at each lifetime; the org pays twice the input rate.
		{"claude-haiku-4-5-20251001", "0.016250", "0.032500"},
		{"deepseek/deepseek-chat", "0.000000", "0.000000"}, // explicit free creation
		{"no-write-rate", "0.010000", "0.020000"},
	} {
		store := tenant.NewStore()
		store.Set("org", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
			Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{tc.model: {InputPerMTok: 2}},
		}})
		p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
		for _, org := range []bool{false, true} {
			rc := newRC(tc.model, 10000, 0)
			const wire = `{"prompt_tokens":10000,"cache_creation_input_tokens":10000,"cache_creation":{"ephemeral_5m_input_tokens":5000,"ephemeral_1h_input_tokens":5000}}`
			if err := json.Unmarshal([]byte(wire), rc.Response.Usage); err != nil {
				t.Fatal(err)
			}
			want := tc.global
			if org {
				rc.Metadata[tenant.MetadataKeyOrgID], want = "org", tc.org
			}
			p.ProcessResponse(t.Context(), rc)
			if got := rc.Metadata["cost"]; got != want {
				t.Errorf("%s org=%t cost=%q, want %q", tc.model, org, got, want)
			}
		}
	}
}

func TestLongContextPromptCacheTier(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, tc := range []struct {
		prompt, reads int
		want          string
	}{
		// One ordinary token and two output tokens, the rest are reads.
		{200000, 199999, "0.060033"}, // base: 3 + 199999 * .30 + 2 * 15 microdollars
		{200001, 200000, "0.120051"}, // long: 6 + 200000 * .60 + 2 * 22.5
	} {
		rc := newRC("claude-sonnet-4-20250514", tc.prompt, 2)
		rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(tc.reads)
		p.ProcessResponse(t.Context(), rc)
		if got := rc.Metadata["cost"]; got != tc.want {
			t.Errorf("%d prompt tokens: cost=%s, want %s", tc.prompt, got, tc.want)
		}
	}
}

func TestDeclaredCacheWriteTiers(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, tc := range []struct {
		model           string
		prompt, oneHour int
		want            string
	}{
		{"opencode_go/claude-haiku-5-5", 100000, 0, "0.012500"},
		{"opencode_go/claude-haiku-5-5", 100001, 0, "0.062501"},
		{"claude-haiku-5-5", 120000, 0, "0.075000"},
		{"claude-haiku-5-5", 120000, 120000, "0.120000"},
		{"anthropic.claude-sonnet-4-5-20250929-v1:0", 200000, 100000, "0.975000"},
		{"anthropic.claude-sonnet-4-5-20250929-v1:0", 200001, 100001, "1.950012"},
	} {
		rc := newRC(tc.model, tc.prompt, 0)
		rc.Response.Usage.CacheCreationInputTokens = tc.prompt
		rc.Response.Usage.CacheCreation = &models.CacheCreation{FiveMinuteTokens: tc.prompt - tc.oneHour, OneHourTokens: tc.oneHour}
		p.ProcessResponse(t.Context(), rc)
		if got := rc.Metadata["cost"]; got != tc.want {
			t.Errorf("%s %d prompt (%d one-hour): cost=%s want %s", tc.model, tc.prompt, tc.oneHour, got, tc.want)
		}
	}
}

// Org custom pricing bills prompt-cache reads at the org input rate scaled by
// the catalogue's cached/input ratio.
func TestCostPlugin_OrgCustomPricingPromptCacheReads(t *testing.T) {
	t.Parallel()
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
		Enabled:       true,
		CustomPricing: map[string]*tenant.CustomPricing{"gpt-4o-mini": {InputPerMTok: 1.0, OutputPerMTok: 2.0}},
	}})
	db := testDB()
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
	rc := newRC("gpt-4o-mini", 1000, 500)
	rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(800)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	p.ProcessResponse(context.Background(), rc)
	if rc.Metadata["cost"] != "0.001600" || rc.Metadata["cost_source"] != "org_custom" {
		t.Fatalf("known model: cost=%s source=%s", rc.Metadata["cost"], rc.Metadata["cost_source"])
	}
	rc.ResolvedModel = "unknown-release-revision"
	delete(rc.Metadata, "cost")
	delete(rc.Metadata, "cost_source")
	p.ProcessResponse(context.Background(), rc)
	// The unknown served revision must use the requested model's cache ratio.
	if rc.Metadata["cost"] != "0.001600" || rc.Metadata["cost_source"] != "org_custom" {
		t.Fatalf("cost = %q source = %q, want 0.001600 org_custom", rc.Metadata["cost"], rc.Metadata["cost_source"])
	}
}

// ---------------------------------------------------------------------------
// Unpriced models (#3445): usage with no known price must not look free
// ---------------------------------------------------------------------------

func TestProcessResponse_UnknownModel_MarkedUnpriced(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("glm-5.3-flash", 1000, 500)

	p.ProcessResponse(context.Background(), rc)

	if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
		t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
	}
	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatal("Metadata[cost] must stay unset for an unpriced model, not be recorded as 0")
	}
}

func TestProcessResponse_UnknownModel_EmbeddingMarkedUnpriced(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := &models.RequestContext{
		Model:        "some-custom-embedder",
		EndpointType: "embedding",
		EmbeddingResponse: &models.EmbeddingResponse{
			Usage: &models.EmbeddingUsage{PromptTokens: 800, TotalTokens: 800},
		},
		Metadata: make(map[string]string),
		Timings:  make(map[string]time.Duration),
	}

	p.ProcessResponse(context.Background(), rc)

	if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
		t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
	}
}

func TestProcessResponse_UnknownModel_ZeroTokensNotMarked(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("glm-5.3-flash", 0, 0)

	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost_source"]; ok {
		t.Fatal("a request that consumed no tokens has nothing to price and must not be flagged")
	}
}

func TestProcessResponse_KnownModel_NotMarkedUnpriced(t *testing.T) {
	t.Parallel()
	p := testPlugin()
	rc := newRC("gpt-4o", 1000, 500)

	p.ProcessResponse(context.Background(), rc)

	if got := rc.Metadata["cost_source"]; got != CostSourceCatalogue {
		t.Fatalf("priced model got cost_source=%q, want %q", got, CostSourceCatalogue)
	}
}

// Not parallel: it swaps the process-wide slog default to capture output.
func TestProcessResponse_UnknownModel_WarnsOncePerModel(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	p := testPlugin()
	for i := 0; i < 5; i++ {
		p.ProcessResponse(context.Background(), newRC("glm-5.3-flash", 1000, 500))
	}
	p.ProcessResponse(context.Background(), newRC("another-unpriced-model", 10, 10))
	p.ProcessResponse(context.Background(), newRC("gpt-4o", 1000, 500)) // priced: no warning

	out := buf.String()
	if n := strings.Count(out, "model=glm-5.3-flash"); n != 1 {
		t.Errorf("warned %d times for glm-5.3-flash, want exactly 1\n%s", n, out)
	}
	if n := strings.Count(out, "model=another-unpriced-model"); n != 1 {
		t.Errorf("warned %d times for another-unpriced-model, want exactly 1\n%s", n, out)
	}
	if strings.Contains(out, "model=gpt-4o") {
		t.Errorf("priced model must not warn\n%s", out)
	}
	if !strings.Contains(out, "model_database.overrides") {
		t.Errorf("warning should tell the operator how to fix it\n%s", out)
	}
}

// Not parallel: it swaps the process-wide slog default to capture output.
func TestProcessResponse_UnknownModel_WarningSetIsBounded(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	p := testPlugin()
	for i := 0; i < maxUnpricedWarnings+50; i++ {
		rc := newRC(fmt.Sprintf("unpriced-%d", i), 10, 10)
		p.ProcessResponse(context.Background(), rc)
		// Every request is still flagged; only the log lines are capped.
		if rc.Metadata["cost_source"] != CostSourceUnpriced {
			t.Fatalf("request %d not flagged unpriced", i)
		}
	}

	if got := strings.Count(buf.String(), "no pricing for model"); got != maxUnpricedWarnings {
		t.Fatalf("logged %d warnings, want the cap of %d", got, maxUnpricedWarnings)
	}
}

// ---------------------------------------------------------------------------
// Unpriced audio (#3445): speech is billed in seconds and characters, not
// tokens, so an unpriced speech model must be flagged on those units
// ---------------------------------------------------------------------------

// audioRC is a speech or transcription request carrying its billed amount in
// the metadata key the audio handlers record it under, and, for a
// transcription or translation, the response the handler received.
func audioRC(model, endpoint, key, amount string) *models.RequestContext {
	rc := &models.RequestContext{
		Model:        model,
		EndpointType: endpoint,
		Metadata:     make(map[string]string),
		Timings:      make(map[string]time.Duration),
	}
	switch endpoint {
	case "transcription":
		rc.TranscriptionResp = &models.TranscriptionResponse{}
	case "translation":
		rc.TranslationResp = &models.TranslationResponse{}
	}
	if amount != "" {
		rc.Metadata[key] = amount
	}
	return rc
}

func audioTestPlugin() *Plugin {
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"whisper-1": {
			ID:       "whisper-1",
			Provider: "openai",
			Pricing:  modeldb.PricingInfo{InputPerSecond: 0.0001},
		},
		"tts-1": {
			ID:       "tts-1",
			Provider: "openai",
			Pricing:  modeldb.PricingInfo{InputPerCharacter: 0.000015},
		},
	}, nil)
	return New(true, func() *modeldb.ModelDB { return db }, nil, nil)
}

func TestProcessResponse_UnpricedAudio_MarkedUnpriced(t *testing.T) {
	t.Parallel()
	cases := []struct{ endpoint, key, amount string }{
		{"transcription", "audio_seconds", "12.500000"},
		{"translation", "audio_seconds", "3.000000"},
		{"transcription_relay", "audio_seconds", "0.250000"},
		{"speech", "input_characters", "120"},
		{"speech_stream", "input_characters", "1"},
		{"speech_relay", "input_characters", "4096"},
	}
	for _, tc := range cases {
		t.Run(tc.endpoint, func(t *testing.T) {
			t.Parallel()
			rc := audioRC("custom-speech-model", tc.endpoint, tc.key, tc.amount)

			audioTestPlugin().ProcessResponse(context.Background(), rc)

			if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
				t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
			}
			if _, ok := rc.Metadata["cost"]; ok {
				t.Fatal("Metadata[cost] must stay unset for an unpriced model")
			}
		})
	}
}

func TestProcessResponse_UnpricedAudio_NothingUsedNotMarked(t *testing.T) {
	t.Parallel()
	cases := []struct{ name, endpoint, key, amount string }{
		{"zero seconds", "transcription", "audio_seconds", "0.000000"},
		{"zero characters", "speech", "input_characters", "0"},
		{"no character count", "speech_relay", "input_characters", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rc := audioRC("custom-speech-model", tc.endpoint, tc.key, tc.amount)

			audioTestPlugin().ProcessResponse(context.Background(), rc)

			if got, ok := rc.Metadata["cost_source"]; ok {
				t.Fatalf("nothing billable was used, but cost_source=%q", got)
			}
		})
	}
}

// A relayed speech session that named no model ran on a model the vendor
// picked, which has no price here: it is flagged unpriced, with no cost,
// rather than left looking free.
func TestProcessResponse_RelaySessionWithoutAModel_MarkedUnpriced(t *testing.T) {
	t.Parallel()
	cases := []struct{ endpoint, key, amount string }{
		{"transcription_relay", "audio_seconds", "1.500000"},
		{"speech_relay", "input_characters", "12"},
	}
	for _, tc := range cases {
		t.Run(tc.endpoint, func(t *testing.T) {
			t.Parallel()
			rc := audioRC("", tc.endpoint, tc.key, tc.amount)

			audioTestPlugin().ProcessResponse(context.Background(), rc)

			if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
				t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
			}
			if _, ok := rc.Metadata["cost"]; ok {
				t.Fatal("Metadata[cost] must stay unset for a session with no model")
			}
		})
	}
}

// A transcription whose audio length the gateway could not read may have
// been billable, so it is flagged unpriced rather than left looking free;
// only a reported zero (above) is nothing to price.
func TestProcessResponse_UnmeasuredAudio_MarkedUnpriced(t *testing.T) {
	t.Parallel()
	rc := audioRC("custom-speech-model", "transcription", "audio_seconds", "")

	audioTestPlugin().ProcessResponse(context.Background(), rc)

	if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
		t.Fatalf("Metadata[cost_source] = %q, want %q", got, CostSourceUnpriced)
	}
}

func TestProcessResponse_PricedAudio_NotMarkedUnpriced(t *testing.T) {
	t.Parallel()
	cases := []struct {
		model, endpoint, key, amount, want string
	}{
		{"whisper-1", "transcription", "audio_seconds", "60.000000", "0.006000"}, // 60 s * $0.0001
		{"tts-1", "speech", "input_characters", "1000", "0.015000"},              // 1000 chars * $0.000015
		// A relayed speech session is priced the same way, from what the client sent.
		{"whisper-1", "transcription_relay", "audio_seconds", "60.000000", "0.006000"},
		{"tts-1", "speech_relay", "input_characters", "1000", "0.015000"},
	}
	for _, tc := range cases {
		t.Run(tc.endpoint, func(t *testing.T) {
			t.Parallel()
			rc := audioRC(tc.model, tc.endpoint, tc.key, tc.amount)

			audioTestPlugin().ProcessResponse(context.Background(), rc)

			if got := rc.Metadata["cost"]; got != tc.want {
				t.Fatalf("Metadata[cost] = %q, want %q", got, tc.want)
			}
			if got := rc.Metadata["cost_source"]; got != CostSourceCatalogue {
				t.Fatalf("priced model got cost_source=%q, want %q", got, CostSourceCatalogue)
			}
		})
	}
}

// Not parallel: it swaps the process-wide slog default to capture output.
func TestProcessResponse_UnpricedWarning_HintNamesUnitAndBudgetKey(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	p := audioTestPlugin()
	p.ProcessResponse(context.Background(), newRC("unpriced-chat", 1000, 500))
	p.ProcessResponse(context.Background(), audioRC("unpriced-stt", "transcription", "audio_seconds", "9.000000"))
	p.ProcessResponse(context.Background(), audioRC("unpriced-tts", "speech", "input_characters", "42"))

	warning := func(model string) string {
		for _, line := range strings.Split(buf.String(), "\n") {
			if strings.Contains(line, "model="+model+" ") {
				return line
			}
		}
		t.Fatalf("no warning for %s\n%s", model, buf.String())
		return ""
	}
	for model, field := range map[string]string{
		"unpriced-chat": "input_per_token",
		"unpriced-stt":  "input_per_second",
		"unpriced-tts":  "input_per_character",
	} {
		line := warning(model)
		if !strings.Contains(line, "model_database.overrides") || !strings.Contains(line, field) {
			t.Errorf("%s: hint should name model_database.overrides and %s\n%s", model, field, line)
		}
		// Budgets price from their own table, so the cost plugin can neither
		// claim the request escaped them nor leave out the key they read.
		if !strings.Contains(line, "cost_tracking.custom_pricing") {
			t.Errorf("%s: hint should name cost_tracking.custom_pricing, which budgets price from\n%s", model, line)
		}
		if strings.Contains(line, "not counted against budgets") {
			t.Errorf("%s: cost warning must not claim budgets skip the request\n%s", model, line)
		}
	}
}

// An unpriced decision model is marked unpriced (never recorded as free) and
// the warning names the "decision:" override the decision path reads, not the
// chat override it never consults.
func TestCostPlugin_DecisionUnpriced_MarkedWithDecisionHint(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	rc := decisionRC("selfhosted/decider-x", "decider-x", "decider-x", 1_000, 0)
	p.ProcessResponse(context.Background(), rc)

	if _, ok := rc.Metadata["cost"]; ok {
		t.Fatalf("unpriced decision model got cost %q", rc.Metadata["cost"])
	}
	if got := rc.Metadata["cost_source"]; got != CostSourceUnpriced {
		t.Fatalf("cost_source = %q, want %q", got, CostSourceUnpriced)
	}
	if !strings.Contains(buf.String(), `decision:<model>`) {
		t.Fatalf("warning should name the decision: override key\n%s", buf.String())
	}
}

// A decision model that shares an unpriced chat model's name still warns with
// the decision hint: the chat warning for that name names the wrong key.
func TestCostPlugin_DecisionUnpriced_WarnsAfterChatOfTheSameName(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	p := testPlugin()
	p.ProcessResponse(context.Background(), newRC("decider-x", 1_000, 0))
	p.ProcessResponse(context.Background(), decisionRC("selfhosted/decider-x", "decider-x", "decider-x", 1_000, 0))
	p.ProcessResponse(context.Background(), decisionRC("selfhosted/decider-x", "decider-x", "decider-x", 1_000, 0))

	out := buf.String()
	if n := strings.Count(out, "model=decider-x"); n != 2 {
		t.Fatalf("warned %d times for decider-x, want once as chat and once as a decision\n%s", n, out)
	}
	if !strings.Contains(out, `decision:<model>`) {
		t.Fatalf("the decision warning was swallowed by the chat one\n%s", out)
	}
}

// A caller sending the bare upstream name is charged the org price the
// models listing shows under the provider-qualified id.
func TestCostPlugin_DecisionOrgPricingByProviderQualifiedID(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
		Enabled:       true,
		CustomPricing: map[string]*tenant.CustomPricing{"typesafe/jev-latest": {InputPerMTok: 2.0}},
	}})
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
	rc := decisionRC("jev-latest", "jev-latest", "jev-1.13.0", 1_000_000, 0)
	rc.Provider = "typesafe"
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	p.ProcessResponse(context.Background(), rc)
	if rc.Metadata["cost"] != "2.000000" || rc.Metadata["cost_source"] != "org_custom" {
		t.Fatalf("cost = %q source = %q", rc.Metadata["cost"], rc.Metadata["cost_source"])
	}
}

// A caller sending an entry's bare configured name is charged the
// provider-qualified id's org price, which is the one GET /v1/decisions/models
// lists, even when the bare name has a price of its own.
func TestCostPlugin_DecisionOrgPricingBareCallerPrefersListedID(t *testing.T) {
	for provider, bare := range map[string]string{"typesafe": "jev-1.13.0", "openrouter": "typesafe/jev-1.13"} {
		t.Run(provider, func(t *testing.T) {
			db := modeldb.New(modeldb.BundledModels, nil)
			store := tenant.NewStore()
			store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
				Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{
					bare:                  {InputPerMTok: 0.7},
					provider + "/" + bare: {InputPerMTok: 0.9},
				},
			}})
			p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
			rc := decisionRC(bare, bare, bare, 1_000_000, 0)
			rc.Provider = provider
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != "0.900000" || rc.Metadata["cost_source"] != "org_custom" {
				t.Fatalf("cost = %q source = %q, want the listed 0.900000", rc.Metadata["cost"], rc.Metadata["cost_source"])
			}
		})
	}
}
