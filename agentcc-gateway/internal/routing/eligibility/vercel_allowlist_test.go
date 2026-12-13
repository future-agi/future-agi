package eligibility

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestSavedOpenRouterAllowlistStillMatches(t *testing.T) {
	vercelModel := func(id string) *catalog.Model {
		return &catalog.Model{
			ID:     id,
			Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			Endpoints: []catalog.Endpoint{{
				ID:               catalog.EndpointID(catalog.SourceVercel, catalog.SourceVercel, id),
				Source:           catalog.SourceVercel,
				UpstreamProvider: catalog.SourceVercel,
				Tag:              catalog.SourceVercel,
				Prices:           catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
				DataCollection:   catalog.DataCollectionUnknown,
			}},
		}
	}

	cases := []struct {
		name     string
		policy   tenant.ManagedModelsConfig
		vercelID string
		wantOK   bool
	}{
		{
			name:     "exact OpenRouter allowlist matches Vercel spacexai model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"x-ai/grok-4.6"}},
			vercelID: "spacexai/grok-4.6",
			wantOK:   true,
		},
		{
			name:     "exact OpenRouter allowlist matches Vercel zai model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"z-ai/glm-5"}},
			vercelID: "zai/glm-5",
			wantOK:   true,
		},
		{
			name:     "exact OpenRouter allowlist matches Vercel alibaba qwen model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"qwen/qwen3-32b"}},
			vercelID: "alibaba/qwen-3-32b",
			wantOK:   true,
		},
		{
			name:     "exact OpenRouter allowlist matches Vercel meta llama model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"meta-llama/llama-3.3-70b-instruct"}},
			vercelID: "meta/llama-3.3-70b",
			wantOK:   true,
		},
		{
			name:     "exact OpenRouter allowlist matches Vercel amazon nova model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"amazon/nova-pro-v1"}},
			vercelID: "amazon/nova-pro",
			wantOK:   true,
		},
		{
			name:     "OpenRouter vendor glob matches Vercel model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"x-ai/*"}},
			vercelID: "spacexai/grok-4.6",
			wantOK:   true,
		},
		{
			name:     "OpenRouter AllowVendors matches Vercel model",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowVendors: []string{"z-ai", "qwen"}},
			vercelID: "alibaba/qwen3.6-plus",
			wantOK:   true,
		},
		{
			name:     "unlisted model still denied by saved allowlist",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"x-ai/grok-4.6"}},
			vercelID: "zai/glm-5",
			wantOK:   false,
		},
		{
			name:     "OpenRouter DenyModels denies Vercel alias",
			policy:   tenant.ManagedModelsConfig{Enabled: true, AllowVendors: []string{"x-ai"}, DenyModels: []string{"x-ai/grok-4.6"}},
			vercelID: "spacexai/grok-4.6",
			wantOK:   false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			policy := tc.policy
			policy.AllowDataCollection = true
			in := &Input{
				Model:      tc.vercelID,
				ProviderID: "vercel",
				Org:        &tenant.OrgConfig{ManagedModels: &policy},
				Managed:    true,
				Entry:      vercelModel(tc.vercelID),
			}
			v := Check(in)
			if v.OK != tc.wantOK {
				t.Errorf("Check(%s) OK=%v (code=%s reason=%s), want %v", tc.vercelID, v.OK, v.Code, v.Reason, tc.wantOK)
			}
		})
	}

	// Base allowlist still must NOT grant a :free variant.
	t.Run("base allow still excludes variant", func(t *testing.T) {
		in := &Input{
			Model:      "openai/gpt-4o:free",
			ProviderID: "openrouter",
			Org: &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{
				Enabled:             true,
				AllowModels:         []string{"openai/gpt-4o"},
				AllowDataCollection: true,
			}},
			Managed: true,
			Entry:   &catalog.Model{ID: "openai/gpt-4o:free", Prices: catalog.Prices{}},
		}
		if v := Check(in); v.OK {
			t.Fatal("base allowlist granted :free variant")
		}
	})
}
