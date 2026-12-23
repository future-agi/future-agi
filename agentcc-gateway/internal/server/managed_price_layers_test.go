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
	srv.RefreshModelDB()
	check("after a managed refresh")
	if err := srv.handlers.ReloadRouting(srv.cfg, srv.registry); err != nil {
		t.Fatal(err)
	}
	check("after a config reload")
}
