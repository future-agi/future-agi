package cost

import (
	"context"
	"fmt"
	"maps"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestStatedFreeSource(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, tc := range []struct {
		name, model, served, provider, endpoint, source, cost string
		failover                                              bool
	}{
		{"ollama-full", "ollama/llama3", "", "ollama", "chat", "catalogue", "", false},
		{"ollama-bare", "llama3", "", "ollama", "chat", "catalogue", "", false},
		{"codegeex-full", "ollama/codegeex4", "", "ollama", "chat", "catalogue", "", false},
		{"codegeex-bare", "codegeex4", "", "ollama", "chat", "catalogue", "", false},
		{"embedding", "doubao-embedding", "", "unrelated-provider", "embedding", "catalogue", "", false},
		{"evaluation", "bespoke/nimble-latest", "", "bespoke", "chat", "catalogue", "", false},
		{"missing", "unknown", "", "ollama", "chat", "unpriced", "", false},
		{"input-only-zero", "perplexity/pplx-7b-online", "", "perplexity", "chat", "unpriced", "", false},
		{"other-positive-rate", "gemini/lyria-3-clip-preview", "", "gemini", "chat", "unpriced", "", false},
		{"perplexity/pplx-70b-online", "perplexity/pplx-70b-online", "", "perplexity", "chat", "unpriced", "", false},
		{"perplexity/sonar-medium-online", "perplexity/sonar-medium-online", "", "perplexity", "chat", "unpriced", "", false},
		{"perplexity/sonar-small-online", "perplexity/sonar-small-online", "", "perplexity", "chat", "unpriced", "", false},
		{"gemini/lyria-3-pro-preview", "gemini/lyria-3-pro-preview", "", "gemini", "chat", "unpriced", "", false},
		{"gemini/lyria-3.5-clip-preview", "gemini/lyria-3.5-clip-preview", "", "gemini", "chat", "unpriced", "", false},
		{"gemini/lyria-3.5-pro-preview", "gemini/lyria-3.5-pro-preview", "", "gemini", "chat", "unpriced", "", false},
		{"gemini/lyria-3.5", "gemini/lyria-3.5", "", "gemini", "chat", "unpriced", "", false},
		{"gemini/lyria-realtime-exp", "gemini/lyria-realtime-exp", "", "gemini", "chat", "unpriced", "", false},
		{"requested-price", "gpt-4o-mini", "unknown-served", "openai", "chat", "catalogue", "0.000450", true},
		{"requested-price-with-free-served", "gpt-4o-mini", "ollama/llama3", "openai", "chat", "catalogue", "0.000450", true},
		{"requested-price-no-failover", "gpt-4o-mini", "ollama/llama3", "openai", "chat", "catalogue", "0.000450", false},
		{"free-served", "unknown", "ollama/llama3", "ollama", "chat", "catalogue", "", true},
		{"free-requested", "ollama/llama3", "unknown-served", "ollama", "chat", "catalogue", "", true},
		{"both-missing", "unknown", "unknown-served", "ollama", "chat", "unpriced", "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := newRC(tc.model, 1000, 500)
			rc.Provider, rc.EndpointType, rc.ResolvedModel = tc.provider, tc.endpoint, tc.served
			rc.Flags.FallbackUsed = tc.failover
			if tc.failover {
				rc.Metadata["fallback_model"] = tc.served
			}
			if tc.endpoint == "embedding" {
				rc.EmbeddingResponse = &models.EmbeddingResponse{Usage: &models.EmbeddingUsage{PromptTokens: 1000}}
			}
			p.ProcessResponse(context.Background(), rc)
			cost, present := rc.Metadata["cost"]
			_, audit := rc.Metadata[MetadataCatalogue]
			if rc.Metadata["cost_source"] != tc.source || present != (tc.cost != "") || cost != tc.cost || audit {
				t.Fatalf("cost_source=%q cost=%q present=%t audit=%t; want %q %q", rc.Metadata["cost_source"], cost, present, audit, tc.source, tc.cost)
			}
		})
	}
}

func TestNewCodestralRowTaggedCatalogueNotUnpriced(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	rc := newRC("codestral/codestral-2405", 1000, 500)
	p.ProcessResponse(context.Background(), rc)
	if _, ok := rc.Metadata["cost"]; ok || rc.Metadata["cost_source"] != "catalogue" {
		t.Fatalf("new codestral row: want catalogue without cost, got %v", rc.Metadata)
	}
}

func TestStatedFreeDoesNotShadowPricedTwin(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, suffix := range []string{"exp-1206", "1.5-flash-exp-0827", "2.0-flash-exp", "2.0-pro-exp-02-05", "2.5-pro-exp-03-25"} {
		bare := "gemini-" + suffix
		cost, ok := db.CalculateCost(bare, 1000, 500, modeldb.CostOptions{})
		if !ok || cost <= 0 {
			t.Fatalf("missing priced control %s", bare)
		}
		rc := newRC("gemini/"+bare, 1000, 500)
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != fmt.Sprintf("%.6f", cost) || rc.Metadata["cost_source"] != "catalogue" {
			t.Errorf("%s: %v", bare, rc.Metadata)
		}
	}
}

// PriceKey selects an exact bare override before attempting provider names.
// A different, free provider entry must not replace that non-free selection.
func TestBareOverrideKeepsExactPriceKey(t *testing.T) {
	one := 1.0
	db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"llama3": {Pricing: &modeldb.PricingOverride{OutputPerToken: &one}}})
	if key := db.PriceKey("llama3", "ollama", ""); key != "llama3" {
		t.Fatalf("price key = %q", key)
	}
	rc := newRC("llama3", 1000, 500)
	rc.Provider = "ollama"
	New(true, func() *modeldb.ModelDB { return db }, nil, nil).ProcessResponse(context.Background(), rc)
	if _, present := rc.Metadata["cost"]; present || rc.Metadata["cost_source"] != "unpriced" {
		t.Fatalf("exact non-free override: cost=%q present=%t source=%q", rc.Metadata["cost"], present, rc.Metadata["cost_source"])
	}
}

// embeddingRC is an embedding request the caller sent as alias, served by
// provider, that used 1000 tokens. req is the request the handler recorded,
// whose model is the one sent upstream; nil when none was recorded.
func embeddingRC(alias, provider string, req *models.EmbeddingRequest) *models.RequestContext {
	return &models.RequestContext{
		Model:             alias,
		Provider:          provider,
		EndpointType:      "embedding",
		EmbeddingRequest:  req,
		EmbeddingResponse: &models.EmbeddingResponse{Usage: &models.EmbeddingUsage{PromptTokens: 1000, TotalTokens: 1000}},
		Metadata:          make(map[string]string),
	}
}

// An embedding alias with no price, routed to a model the catalogue states is
// free, is labelled catalogue from the exact name it was sent upstream as.
// Nothing is priced on either label.
func TestRoutedEmbeddingServedKeyLabel(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	if !db.StatedFree("doubao-embedding", "volcengine", "") || db.StatedFree("team-embed-alias", "volcengine", "") {
		t.Fatal("fixture: doubao-embedding must be stated free and team-embed-alias unknown")
	}
	if _, ok := db.CalculateCost("text-embedding-3-small", 1000, 0, modeldb.CostOptions{}); !ok {
		t.Fatal("fixture: text-embedding-3-small must have a token price")
	}
	served := func(model string) *models.EmbeddingRequest { return &models.EmbeddingRequest{Model: model} }
	priceServed := map[string]*tenant.CustomPricing{"doubao-embedding": {InputPerMTok: 1}}
	for _, tc := range []struct {
		name, endpoint, alias, provider string
		req                             *models.EmbeddingRequest
		org                             *tenant.CostTrackingConfig
		source                          string
	}{
		{"stated-free-served", "embedding", "team-embed-alias", "volcengine", served("doubao-embedding"), nil, "catalogue"},
		{"priced-served", "embedding", "team-embed-alias", "openai", served("text-embedding-3-small"), nil, "unpriced"},
		{"unknown-served", "embedding", "team-embed-alias", "volcengine", served("unknown-served-embed"), nil, "unpriced"},
		{"prefixed-served-bare-only-entry", "embedding", "team-embed-alias", "volcengine", served("volcengine/doubao-embedding"), nil, "unpriced"},
		{"served-is-alias-unknown", "embedding", "team-embed-alias", "volcengine", served("team-embed-alias"), nil, "unpriced"},
		{"served-is-alias-free", "embedding", "doubao-embedding", "volcengine", served("doubao-embedding"), nil, "catalogue"},
		{"no-request", "embedding", "team-embed-alias", "volcengine", nil, nil, "unpriced"},
		{"empty-served", "embedding", "team-embed-alias", "volcengine", served(""), nil, "unpriced"},
		{"no-provider", "embedding", "team-embed-alias", "", served("doubao-embedding"), nil, "unpriced"},
		{"chat", "chat", "team-embed-alias", "volcengine", served("doubao-embedding"), nil, "unpriced"},
		{"org-prices-served", "embedding", "team-embed-alias", "volcengine", served("doubao-embedding"), &tenant.CostTrackingConfig{Enabled: true, CustomPricing: priceServed}, "unpriced"},
		{"org-prices-other-model", "embedding", "team-embed-alias", "volcengine", served("doubao-embedding"), &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{"other-embed": {InputPerMTok: 1}}}, "catalogue"},
		{"org-pricing-disabled", "embedding", "team-embed-alias", "volcengine", served("doubao-embedding"), &tenant.CostTrackingConfig{CustomPricing: priceServed}, "catalogue"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := tenant.NewStore()
			if tc.org != nil {
				store.Set("org-1", &tenant.OrgConfig{CostTracking: tc.org})
			}
			p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
			rc := embeddingRC(tc.alias, tc.provider, tc.req)
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
			if tc.endpoint == "chat" {
				rc.EndpointType = "chat"
				rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 500, TotalTokens: 1500}}
			}
			p.ProcessResponse(context.Background(), rc)
			cost, present := rc.Metadata["cost"]
			_, audit := rc.Metadata[MetadataCatalogue]
			if rc.Metadata["cost_source"] != tc.source || present || audit {
				t.Fatalf("cost_source=%q cost=%q present=%t audit=%t; want %q with no cost", rc.Metadata["cost_source"], cost, present, audit, tc.source)
			}
			if rc.ResolvedModel != "" || rc.Model != tc.alias {
				t.Fatalf("ResolvedModel=%q Model=%q; the served key must not replace the alias", rc.ResolvedModel, rc.Model)
			}
		})
	}
}

// The served key changes the label and nothing else. The same request with
// and without it records the same metadata apart from cost_source. With an
// unpriced alias neither run has a "cost" (the x-agentcc-cost header) or a
// ResolvedModel (the x-agentcc-model-used header), so the request log's
// resolved model stays the alias (record.go falls back to Model).
func TestRoutedEmbeddingServedKeyChangesOnlyTheLabel(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	aliasPrice, ok := db.CalculateCost("text-embedding-3-small", 1000, 0, modeldb.CostOptions{})
	if !ok {
		t.Fatal("fixture: text-embedding-3-small must have a token price")
	}
	for _, tc := range []struct {
		name, alias, provider string
		plainSource, source   string
		cost                  string
	}{
		{"unpriced-alias", "team-embed-alias", "volcengine", "unpriced", "catalogue", ""},
		// An alias with its own token price is charged it, served key or not.
		{"priced-alias", "text-embedding-3-small", "openai", "catalogue", "catalogue", fmt.Sprintf("%.6f", aliasPrice)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
			plain := embeddingRC(tc.alias, tc.provider, &models.EmbeddingRequest{})
			routed := embeddingRC(tc.alias, tc.provider, &models.EmbeddingRequest{Model: "doubao-embedding"})
			p.ProcessResponse(context.Background(), plain)
			p.ProcessResponse(context.Background(), routed)
			if plain.Metadata["cost_source"] != tc.plainSource || routed.Metadata["cost_source"] != tc.source {
				t.Fatalf("cost_source without/with served key = %q/%q, want %q/%q", plain.Metadata["cost_source"], routed.Metadata["cost_source"], tc.plainSource, tc.source)
			}
			withoutLabel := func(m map[string]string) map[string]string {
				out := maps.Clone(m)
				delete(out, "cost_source")
				return out
			}
			if !maps.Equal(withoutLabel(plain.Metadata), withoutLabel(routed.Metadata)) {
				t.Fatalf("metadata other than cost_source differs:\nwithout: %v\nwith:    %v", plain.Metadata, routed.Metadata)
			}
			for _, rc := range []*models.RequestContext{plain, routed} {
				cost, present := rc.Metadata["cost"]
				_, audit := rc.Metadata[MetadataCatalogue]
				if cost != tc.cost || present != (tc.cost != "") || audit {
					t.Fatalf("cost=%q present=%t audit=%t; want cost %q", cost, present, audit, tc.cost)
				}
				if rc.ResolvedModel != "" || rc.Model != tc.alias || rc.Provider != tc.provider {
					t.Fatalf("ResolvedModel=%q Model=%q Provider=%q; want \"\" %q %q", rc.ResolvedModel, rc.Model, rc.Provider, tc.alias, tc.provider)
				}
			}
			if routed.EmbeddingRequest.Model != "doubao-embedding" {
				t.Fatalf("served key rewritten to %q", routed.EmbeddingRequest.Model)
			}
		})
	}
}
