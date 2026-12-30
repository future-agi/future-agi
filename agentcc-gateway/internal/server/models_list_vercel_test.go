package server

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgModelsUsesVercelCatalogWhenModelsAreEmpty(t *testing.T) {
	org := managedOptIn()
	org.Providers = map[string]*tenant.ProviderConfig{
		"vercel": {APIKey: "vercel-byok-key", Enabled: true},
	}
	g := newManagedTestGateway(t, org)
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID:    "vercel",
		Source:        catalog.OriginLive,
		CatalogSource: catalog.SourceOpenAICompatible,
		FetchedAt:     time.Now(),
		Models: map[string]*catalog.Model{
			"vercel/anthropic/claude-sonnet-4": sellableModel("vercel/anthropic/claude-sonnet-4"),
			"vercel/openai/gpt-5":              sellableModel("vercel/openai/gpt-5"),
		},
	})

	got := g.srv.handlers.orgModelObjectsForID("org-m", nil, org)
	ids := make(map[string]bool, len(got))
	for _, model := range got {
		ids[model.ID] = true
	}
	for _, want := range []string{"vercel/anthropic/claude-sonnet-4", "vercel/openai/gpt-5"} {
		if !ids[want] {
			t.Errorf("catalog model %q missing from org listing: %v", want, ids)
		}
	}
}
