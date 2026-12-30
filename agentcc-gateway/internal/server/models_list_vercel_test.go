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

// The console saves Vercel's key under "vercel-ai-gateway". Without a list of its own it
// gets Vercel's catalog too, whichever of the two names that is kept under.
func TestOrgModelsUsesVercelCatalogForTheConsolesName(t *testing.T) {
	for name, snapshot := range map[string]*catalog.Snapshot{
		"its own catalog":           {ProviderID: "vercel-ai-gateway", CatalogSource: catalog.SourceOpenAICompatible},
		"kept as vercel":            {ProviderID: "vercel", CatalogSource: catalog.SourceOpenAICompatible},
		"kept under a managed name": {ProviderID: "fagi-managed", CatalogSource: catalog.SourceVercel},
	} {
		t.Run(name, func(t *testing.T) {
			org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
				"vercel-ai-gateway": {APIKey: "vercel-byok-key", Enabled: true},
				"some-proxy":        {APIKey: "proxy-key", Enabled: true},
			}}
			g := newManagedTestGateway(t, org)
			snapshot.Source, snapshot.FetchedAt = catalog.OriginLive, time.Now()
			snapshot.Models = map[string]*catalog.Model{"anthropic/claude-sonnet-4": sellableModel("anthropic/claude-sonnet-4")}
			g.srv.handlers.catalog.Put(snapshot)

			owner := ""
			for _, model := range g.srv.handlers.orgModelObjectsForID("org-m", nil, org) {
				if model.ID == "anthropic/claude-sonnet-4" {
					owner = model.OwnedBy
				}
				if model.OwnedBy == "some-proxy" {
					t.Errorf("%s is listed for a provider that is not Vercel", model.ID)
				}
			}
			if owner != "vercel-ai-gateway" {
				t.Errorf("the catalog's model is listed under %q, want vercel-ai-gateway", owner)
			}
		})
	}
}
