package cost

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TestCostPlugin_OrgCustomPricingDottedClaudeCacheRatioByProvider verifies that
// org custom pricing resolves prompt-cache ratios for dotted Claude model names
// strictly through the serving provider's entry (anthropic, vertex_ai/vertex,
// bedrock), never borrowing the bare Anthropic ratio on another provider.
func TestCostPlugin_OrgCustomPricingDottedClaudeCacheRatioByProvider(t *testing.T) {
	t.Parallel()

	const (
		dashedARN = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0"
		dottedARN = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4.5-20251001-v1:0"
	)

	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"claude-sonnet-4-5": {
			ID:       "claude-sonnet-4-5",
			Provider: "anthropic",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       3e-6,
				OutputPerToken:      15e-6,
				CachedInputPerToken: 3e-7, // 10% cache-read ratio
			},
		},
		"anthropic/claude-sonnet-4-5": {
			ID:       "anthropic/claude-sonnet-4-5",
			Provider: "anthropic",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       3e-6,
				OutputPerToken:      15e-6,
				CachedInputPerToken: 3e-7, // 10% cache-read ratio
			},
		},
		"vertex_ai/claude-sonnet-4-5": {
			ID:       "vertex_ai/claude-sonnet-4-5",
			Provider: "vertex_ai",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       3e-6,
				OutputPerToken:      15e-6,
				CachedInputPerToken: 6e-7, // 20% cache-read ratio
			},
		},
		"bedrock/claude-sonnet-4-5": {
			ID:       "bedrock/claude-sonnet-4-5",
			Provider: "bedrock",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       3e-6,
				OutputPerToken:      15e-6,
				CachedInputPerToken: 9e-7, // 30% cache-read ratio
			},
		},
		"us.anthropic.claude-haiku-4-5-20251001-v1:0": {
			ID:       "us.anthropic.claude-haiku-4-5-20251001-v1:0",
			Provider: "bedrock",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       1e-6,
				OutputPerToken:      5e-6,
				CachedInputPerToken: 4e-7, // 40% cache-read ratio
			},
		},
		dashedARN: {
			ID:       dashedARN,
			Provider: "bedrock",
			Mode:     modeldb.ModeChat,
			Pricing: modeldb.PricingInfo{
				InputPerToken:       1e-6,
				OutputPerToken:      5e-6,
				CachedInputPerToken: 5e-7, // 50% cache-read ratio
			},
		},
	}, nil)

	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"claude-sonnet-4.5": {InputPerMTok: 10.0, OutputPerMTok: 20.0},
				dottedARN:           {InputPerMTok: 10.0, OutputPerMTok: 20.0},
			},
		},
	})
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)

	// 1000 prompt tokens (800 cached, 200 uncached) at $10/MTok + 500 output at $20/MTok:
	//   uncached = 200 * 10e-6 = 0.002000
	//   output   = 500 * 20e-6 = 0.010000
	//   cached   = 800 * 10e-6 * ratio
	cases := []struct {
		name     string
		provider string
		model    string
		wantCost string
	}{
		{
			name:     "anthropic",
			provider: "anthropic",
			model:    "claude-sonnet-4.5",
			wantCost: "0.012800", // 10% ratio -> 0.000800 cached
		},
		{
			name:     "vertex_ai",
			provider: "vertex_ai",
			model:    "claude-sonnet-4.5",
			wantCost: "0.013600", // 20% ratio -> 0.001600 cached
		},
		{
			name:     "vertex preset alias",
			provider: "vertex",
			model:    "claude-sonnet-4.5",
			wantCost: "0.013600", // DBPrefix("vertex") -> vertex_ai 20% ratio
		},
		{
			name:     "bedrock",
			provider: "bedrock",
			model:    "claude-sonnet-4.5",
			wantCost: "0.014400", // 30% ratio -> 0.002400 cached
		},
		{
			name:     "bedrock dotted inference-profile ARN prefers full profile ratio",
			provider: "bedrock",
			model:    dottedARN,
			wantCost: "0.016000", // 50% ratio -> 0.004000 cached (not regional 40% = 0.015200)
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rc := newRC(tc.model, 1000, 500)
			rc.Provider = tc.provider
			rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(800)
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

			p.ProcessResponse(context.Background(), rc)

			if rc.Metadata["cost"] != tc.wantCost || rc.Metadata["cost_source"] != CostSourceOrgCustom {
				t.Fatalf("provider=%s model=%s: cost=%q source=%q, want %q %q",
					tc.provider, tc.model, rc.Metadata["cost"], rc.Metadata["cost_source"], tc.wantCost, CostSourceOrgCustom)
			}
		})
	}

	t.Run("bedrock without own entry never borrows bare anthropic ratio", func(t *testing.T) {
		t.Parallel()
		anthropicOnly := modeldb.New(map[string]*modeldb.ModelInfo{
			"claude-sonnet-4-5": {
				ID:       "claude-sonnet-4-5",
				Provider: "anthropic",
				Mode:     modeldb.ModeChat,
				Pricing: modeldb.PricingInfo{
					InputPerToken:       3e-6,
					OutputPerToken:      15e-6,
					CachedInputPerToken: 3e-7,
				},
			},
			"anthropic/claude-sonnet-4-5": {
				ID:       "anthropic/claude-sonnet-4-5",
				Provider: "anthropic",
				Mode:     modeldb.ModeChat,
				Pricing: modeldb.PricingInfo{
					InputPerToken:       3e-6,
					OutputPerToken:      15e-6,
					CachedInputPerToken: 3e-7,
				},
			},
		}, nil)
		isolated := New(true, func() *modeldb.ModelDB { return anthropicOnly }, store, nil)
		rc := newRC("claude-sonnet-4.5", 1000, 500)
		rc.Provider = "bedrock"
		rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(800)
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

		isolated.ProcessResponse(context.Background(), rc)

		// Without a Bedrock catalog entry, org pricing falls back to unscaled org rates:
		// 1000 * $10/MTok + 500 * $20/MTok = $0.020000 (NOT Anthropic's $0.012800).
		if rc.Metadata["cost"] != "0.020000" || rc.Metadata["cost_source"] != CostSourceOrgCustom {
			t.Fatalf("bedrock isolated: cost=%q source=%q, want 0.020000 %q",
				rc.Metadata["cost"], rc.Metadata["cost_source"], CostSourceOrgCustom)
		}
	})
}
