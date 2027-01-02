package server

import (
	"maps"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/catalog/sources"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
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

// Every model of Vercel's catalog is listed with its kind, also one without a price, so that
// the console can tell which ones run a chat.
func TestOrgModelsStateTheKindOfVercelModels(t *testing.T) {
	list, err := sources.ParseVercel([]byte(`{"data":[
		{"id":"a/talks","type":"language"},{"id":"a/films","type":"video"},{"id":"a/judges","type":"evaluation"},
		{"id":"a/priced","type":"language","pricing":{"input":"0.000001","output":"0.000002"}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"a/talks": "chat", "a/films": "video", "a/judges": "evaluation", "a/priced": "chat"}
	for name, chosen := range map[string][]string{"its whole catalog": nil, "models of its own": {"a/talks", "a/films", "a/judges", "a/priced"}} {
		t.Run(name, func(t *testing.T) {
			org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{"vercel": {APIKey: "vercel-byok-key", Enabled: true, Models: chosen}}}
			g := newManagedTestGateway(t, org)
			g.srv.handlers.catalog.Put(&catalog.Snapshot{ProviderID: "vercel", CatalogSource: catalog.SourceVercel, Source: catalog.OriginLive, FetchedAt: time.Now(), Models: list})
			got := map[string]string{}
			for _, m := range g.srv.handlers.orgModelObjectsForID("org-m", nil, org) {
				if _, ok := want[m.ID]; ok {
					got[m.ID] = m.Mode
				}
			}
			if !maps.Equal(got, want) {
				t.Errorf("modes = %v, want %v", got, want)
			}
		})
	}
}

// Where the price table files a Vercel model as another kind than Vercel does, Vercel's kind
// is listed. A model whose kind Vercel does not state keeps the table's.
func TestOrgModelsPreferVercelsKindToThePriceTables(t *testing.T) {
	list, err := sources.ParseVercel([]byte(`{"data":[
		{"id":"perplexity/pplx-decider-v1.2","type":"evaluation"},
		{"id":"google/gemini-3-pro-image","type":"language"},
		{"id":"google/gemini-2.5-flash-image"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"perplexity/pplx-decider-v1.2": "evaluation", "google/gemini-3-pro-image": "chat", "google/gemini-2.5-flash-image": "image_generation"}
	for name, chosen := range map[string][]string{"its whole catalog": nil, "models of its own": slices.Collect(maps.Keys(want))} {
		t.Run(name, func(t *testing.T) {
			org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{"vercel": {APIKey: "vercel-byok-key", Enabled: true, Models: chosen}}}
			g := newManagedTestGateway(t, org)
			h := g.srv.handlers
			h.modelDB = &atomic.Pointer[modeldb.ModelDB]{}
			h.modelDB.Store(modeldb.New(modeldb.BundledModels, nil))
			h.catalog.Put(&catalog.Snapshot{ProviderID: "vercel", CatalogSource: catalog.SourceVercel, Source: catalog.OriginLive, FetchedAt: time.Now(), Models: list})
			got := map[string]string{}
			for _, m := range h.orgModelObjectsForID("org-m", nil, org) {
				if _, ok := want[m.ID]; ok {
					got[m.ID] = m.Mode
				}
			}
			if !maps.Equal(got, want) {
				t.Errorf("modes = %v, want %v", got, want)
			}
		})
	}
}
