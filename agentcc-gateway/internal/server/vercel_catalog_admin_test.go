package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestCatalogViewOmitsMarkupFields(t *testing.T) {
	off := false
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.Providers["vercel"] = config.ProviderConfig{
		Type:          "vercel",
		BaseURL:       "https://ai-gateway.vercel.sh",
		APIFormat:     "openai",
		APIKey:        "synthetic-vercel-key",
		Managed:       true,
		CatalogSource: catalog.SourceVercel,
		AutoDiscover:  &off,
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	store := catalog.NewStore()
	store.Put(&catalog.Snapshot{
		ProviderID:    "vercel",
		Source:        catalog.OriginBundled,
		CatalogSource: catalog.SourceVercel,
		FetchedAt:     time.Now(),
		Models: map[string]*catalog.Model{
			"openai/gpt-4o": {
				ID:            "openai/gpt-4o",
				ContextLength: 128000,
				Prices:        catalog.Prices{Prompt: 2.5e-6, Completion: 10e-6, CacheRead: 1.25e-6},
				Endpoints: []catalog.Endpoint{{
					ID:               catalog.EndpointID(catalog.SourceVercel, catalog.SourceVercel, "openai/gpt-4o"),
					Source:           catalog.SourceVercel,
					UpstreamProvider: catalog.SourceVercel,
					Tag:              catalog.SourceVercel,
					Prices:           catalog.Prices{Prompt: 2.5e-6, Completion: 10e-6, CacheRead: 1.25e-6},
					DataCollection:   catalog.DataCollectionUnknown,
				}},
			},
		},
	})

	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(BuildModelDB(nil, store))
	srv := New(cfg, "", reg, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, &mdb, tenant.NewStore(), nil)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	})
	// Even if a caller passes a non-zero MarkupPercent in ManagedSettings, the
	// catalog view must omit markup_percent and keep billed_* equal to list price.
	srv.EnableManaged(ManagedSettings{
		Catalog:        store,
		Ledger:         creditsplugin.NewOrgLedger(nil),
		MarkupPercent:  5,
		RequireCredits: true,
	})

	req := httptest.NewRequest(http.MethodGet, "/-/catalog", nil)
	req.Header.Set("Authorization", "Bearer "+adminToken)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /-/catalog = %d %s", w.Code, w.Body.String())
	}

	var raw map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &raw); err != nil {
		t.Fatalf("decode catalog: %v", err)
	}
	if _, hasMarkup := raw["markup_percent"]; hasMarkup {
		t.Fatalf("GET /-/catalog emitted markup_percent=%v; must omit markup fields", raw["markup_percent"])
	}

	rows, ok := raw["models"].([]any)
	if !ok || len(rows) != 1 {
		t.Fatalf("models = %v, want 1 model", raw["models"])
	}
	row := rows[0].(map[string]any)
	if row["input_per_mtok"] != 2.5 || row["output_per_mtok"] != 10.0 {
		t.Fatalf("list prices = (%v, %v), want (2.5, 10)", row["input_per_mtok"], row["output_per_mtok"])
	}
	if row["billed_input_per_mtok"] != 2.5 || row["billed_output_per_mtok"] != 10.0 {
		t.Fatalf("billed_*_per_mtok = (%v, %v), want equal to list price (2.5, 10)", row["billed_input_per_mtok"], row["billed_output_per_mtok"])
	}
}
