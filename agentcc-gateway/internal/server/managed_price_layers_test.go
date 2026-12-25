package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

// The daily price list and the managed providers' models are refreshed apart
// from each other. Neither refresh, nor a config reload, drops the other's.
func TestAPriceRefreshKeepsTheOtherLayers(t *testing.T) {
	srv, ptr, c := newCatalogueTestServer(t)
	store := catalog.NewStore()
	store.Put(&catalog.Snapshot{ProviderID: "openrouter", Source: catalog.OriginBundled, CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: time.Now(), Models: testCatalogModels})
	srv.handlers.catalog = store
	managed := ""
	for id := range store.Load().ModelInfos() {
		if _, bundled := modeldb.BundledModels[id]; !bundled {
			managed = id
		}
	}
	if managed == "" {
		t.Fatal("fixture: every managed model is bundled too")
	}
	steps := []struct {
		name string
		do   func()
	}{
		{"managed refresh", srv.RefreshModelDB},
		{"daily fetch", func() { c.Overlay(fetchedOnly(), "https://catalogue.test/litellm.json") }},
		{"managed refresh after the fetch", srv.RefreshModelDB},
		{"config reload", func() {
			if err := srv.handlers.ReloadRouting(srv.cfg, srv.registry); err != nil {
				t.Fatal(err)
			}
		}},
	}
	for i, step := range steps {
		step.do()
		if m, ok := ptr.Load().Get(managed); !ok || m.ID != managed {
			t.Errorf("%s: %s is gone", step.name, managed)
		}
		if _, ok := ptr.Load().Get("fetched-only"); i > 0 && !ok {
			t.Errorf("%s: the fetched model is gone", step.name)
		}
	}
}

// A model that both the price list and a managed provider's catalog have, under
// one provider name: an own-key call pays the list's prices, cache writes and
// long prompts included, and a managed call the catalog's. The managed entry's
// output limit stays, which holds a managed call.
func TestAnOwnKeyCallPaysTheListedPriceOfAManagedModel(t *testing.T) {
	const model = "anthropic/claude-sonnet-4.5"
	key := "openrouter/" + model
	list := modeldb.BundledModels[key]
	if list == nil || list.MaxOutputTokens == 32000 {
		t.Fatalf("fixture: %s = %+v", key, list)
	}
	srv, ptr, c := newCatalogueTestServer(t)
	store := catalog.NewStore()
	store.Put(&catalog.Snapshot{ProviderID: "openrouter", Source: catalog.OriginBundled, CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: time.Now(), Models: map[string]*catalog.Model{
			model:               {ID: model, ContextLength: 1000000, MaxOutputTokens: 32000, InputPerToken: 2e-6, OutputPerToken: 10e-6},
			"acme/only-managed": {ID: "acme/only-managed", ContextLength: 1000000, InputPerToken: 2e-6, OutputPerToken: 10e-6},
		}})
	srv.handlers.catalog = store

	plugin := cost.New(true, ptr.Load, nil, nil)
	charge := func(model string, prompt, writes int) string {
		usage := models.MeasuredUsage(prompt, 0)
		usage.PromptDetails.CacheWriteTokens = writes
		rc := &models.RequestContext{Model: model, Provider: "openrouter", EndpointType: "chat",
			Request:  &models.ChatCompletionRequest{Model: model, Messages: []models.Message{{Role: "user", Content: []byte(`"hi"`)}}},
			Response: &models.ChatCompletionResponse{Usage: usage},
			Metadata: map[string]string{"billing_mode": models.BillingModeBYOK}, Timings: map[string]time.Duration{}}
		plugin.ProcessResponse(context.Background(), rc)
		return rc.Metadata["cost"]
	}
	pricer := cost.NewPricer(ptr.Load, func() models.PriceLookup { return store.PriceLookup(ModelDBPriceLookup(ptr.Load)) })
	for _, step := range []struct {
		name string
		do   func()
	}{
		{"start", func() { ptr.Store(BuildModelDB(nil, store)) }},
		{"managed refresh", srv.RefreshModelDB},
		{"daily fetch", func() { c.Overlay(fetchedOnly(), "https://catalogue.test/litellm.json") }},
		{"managed refresh after the fetch", srv.RefreshModelDB},
	} {
		step.do()
		for _, tc := range []struct {
			name, model    string
			prompt, writes int
			want           string
		}{
			{"cache writes", model, 1000, 1000, "0.003750"},
			{"a long prompt", model, 300000, 0, "1.800000"},
			{"a model the list lacks", "acme/only-managed", 1000, 0, "0.002000"},
		} {
			if got := charge(tc.model, tc.prompt, tc.writes); got != tc.want {
				t.Errorf("%s: %s cost %q, want %q", step.name, tc.name, got, tc.want)
			}
		}
		if card, source, _ := pricer.Card("openrouter", model, "", true); card.Prompt != 2e-6 || source != models.CostSourceCatalog {
			t.Errorf("%s: a managed call pays %v from %s, want the catalog's", step.name, card.Prompt, source)
		}
		if m, _ := ptr.Load().Get(key); m.MaxOutputTokens != 32000 {
			t.Errorf("%s: output limit %d, want the managed model's", step.name, m.MaxOutputTokens)
		}
	}
}

// An admin price refresh replaces the list, and a later managed refresh and
// config reload keep it. A model the new list states is free stays free: a
// call to it is recorded from the catalogue, not as one with no price.
func TestAnAdminPriceRefreshStaysAndKeepsWhatIsFree(t *testing.T) {
	t.Cleanup(modeldb.ResetRuntimeModels)
	srv, ptr, c := newCatalogueTestServer(t)
	srv.cfg.Admin.Token = "admin-secret"
	c.Overlay(fetchedOnly(), "https://catalogue.test/litellm.json")

	const list = `{"acme/paid":{"litellm_provider":"acme","mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":2e-6},
		"acme/gratis":{"litellm_provider":"acme","mode":"chat","input_cost_per_token":0,"output_cost_per_token":0}}`
	req := httptest.NewRequest(http.MethodPost, "/-/modeldb/refresh", strings.NewReader(list))
	req.Header.Set("Authorization", "Bearer admin-secret")
	w := httptest.NewRecorder()
	srv.router.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("refresh = %d: %s", w.Code, w.Body.String())
	}
	check := func(when string) {
		t.Helper()
		if _, ok := ptr.Load().Get("acme/paid"); !ok {
			t.Errorf("%s: the refreshed list is gone", when)
		}
		if _, ok := ptr.Load().Get("fetched-only"); ok {
			t.Errorf("%s: the replaced list is back", when)
		}
		rc := &models.RequestContext{Model: "gratis", Provider: "acme", EndpointType: "chat",
			Response: &models.ChatCompletionResponse{Usage: models.MeasuredUsage(1000, 100)},
			Metadata: map[string]string{"billing_mode": models.BillingModeBYOK}, Timings: map[string]time.Duration{}}
		cost.New(true, ptr.Load, nil, nil).ProcessResponse(context.Background(), rc)
		if got := rc.Metadata["cost_source"]; got != "catalogue" || rc.Metadata["cost"] != "" {
			t.Errorf("%s: free model recorded as %q, cost %q", when, got, rc.Metadata["cost"])
		}
	}
	check("after the refresh")
	if info := c.Info(); info.Source != modeldb.SourceRefreshed || info.URL != "" || info.Fetched != 0 {
		t.Errorf("after the refresh the source endpoint still says %+v", info)
	}
	srv.RefreshModelDB()
	check("after a managed refresh")
	if err := srv.handlers.ReloadRouting(srv.cfg, srv.registry); err != nil {
		t.Fatal(err)
	}
	check("after a config reload")
}
