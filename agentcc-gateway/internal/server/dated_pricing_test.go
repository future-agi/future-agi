package server

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

var (
	datedLastSecondOf2026 = time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	datedFirstInstantOf27 = time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
)

// datedInstants are the two sides of the Gemini Flash price change, with the
// per-token input, output, cache-read and reasoning prices in force at each.
var datedInstants = []struct {
	name                      string
	at                        time.Time
	in, out, read, reasoning  float64
	inPerM, outPerM, readPerM float64
}{
	{"2026", datedLastSecondOf2026, 7.5e-07, 3.75e-06, 7.5e-08, 3.75e-06, 0.75, 3.75, 0.075},
	{"2027", datedFirstInstantOf27, 1.5e-06, 7.5e-06, 1.5e-07, 7.5e-06, 1.5, 7.5, 0.15},
}

func datedClock(t *testing.T, at time.Time) {
	t.Helper()
	t.Cleanup(modeldb.SetPricingClock(func() time.Time { return at }))
}

func datedNear(a, b float64) bool {
	d := a - b
	return d < 1e-9 && d > -1e-9
}

// The default price lookup, which the managed reserve card is taken from at
// admission, reads Gemini Flash's price as of now, reasoning price included.
func TestModelDBPriceLookupReadsTheScheduleAtNow(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	lookup := ModelDBPriceLookup(func() *modeldb.ModelDB { return db })
	for _, tc := range datedInstants {
		t.Run(tc.name, func(t *testing.T) {
			datedClock(t, tc.at)
			for _, provider := range []string{"gemini", "vertex", "vertex_ai", ""} {
				card, ok := lookup(provider, "gemini-3.7-flash", "")
				if !ok || card.Prompt != tc.in || card.Completion != tc.out || card.CacheRead != tc.read || card.Reasoning != tc.reasoning {
					t.Errorf("%q: card = %+v, ok = %v", provider, card, ok)
				}
			}
		})
	}
}

// For a model the schedule does not name, the lookup's card is what it was:
// the entry's token and image prices, and no reasoning price.
func TestModelDBPriceLookupUnscheduledCardsUnchanged(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	lookup := ModelDBPriceLookup(func() *modeldb.ModelDB { return db })
	datedClock(t, datedFirstInstantOf27)
	for _, c := range []struct{ provider, model, entry string }{
		{"openai", "gpt-4o", "gpt-4o"},
		{"github_copilot", "gemini-3.7-flash", "github_copilot/gemini-3.7-flash"},
		{"aihubmix", "gemini-3.7-flash", "aihubmix/gemini-3.7-flash"},
		{"openrouter", "google/gemini-3.7-flash", "openrouter/google/gemini-3.7-flash"},
		{"", "gemini-3.8-flash-cyber", "gemini-3.8-flash-cyber"},
		{"openai", "dall-e-3", "dall-e-3"},
	} {
		info, ok := db.Get(c.entry)
		if !ok {
			t.Fatalf("fixture: no %s", c.entry)
		}
		p := info.Pricing
		want := models.PriceCard{Prompt: p.InputPerToken, Completion: p.OutputPerToken, CacheRead: p.CachedInputPerToken, Image: p.OutputPerImage, Source: models.PriceSourceModelDB}
		if card, _ := lookup(c.provider, c.model, ""); card != want {
			t.Errorf("%s %s: card = %+v, want %+v", c.provider, c.model, card, want)
		}
	}
}

// GET /v1/models shows Gemini Flash's price as of now.
func TestListModelsShowsTheScheduledPriceAtNow(t *testing.T) {
	cfg := routingFixtureConfig()
	cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIFormat: "openai", Models: []string{"gemini-3.7-flash"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	for _, tc := range datedInstants {
		t.Run(tc.name, func(t *testing.T) {
			datedClock(t, tc.at)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest("GET", "/v1/models", nil))
			var resp models.EnrichedModelListResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || w.Code != 200 {
				t.Fatalf("status %d: %v: %s", w.Code, err, w.Body.String())
			}
			for _, m := range resp.Data {
				if m.ID != "gemini-3.7-flash" {
					continue
				}
				if m.Pricing == nil || !datedNear(m.Pricing.InputPerMTokens, tc.inPerM) || !datedNear(m.Pricing.OutputPerMTokens, tc.outPerM) ||
					m.Pricing.CachedInputPerMTokens == nil || !datedNear(*m.Pricing.CachedInputPerMTokens, tc.readPerM) {
					t.Errorf("pricing = %+v", m.Pricing)
				}
				return
			}
			t.Fatal("gemini-3.7-flash is not listed")
		})
	}
}

// An account pool charges a call that reported no cost at Gemini Flash's
// price as of now.
func TestAccountPoolUsageReadsTheScheduledPriceAtNow(t *testing.T) {
	for _, tc := range datedInstants {
		t.Run(tc.name, func(t *testing.T) {
			datedClock(t, tc.at)
			h, mgr, _ := newReauthAttributionHarness(t)
			h.modelDB = testModelDBPtr()
			rc := reauthAttrRC()
			rc.Model = "gemini-3.7-flash"
			rc.Response = &models.ChatCompletionResponse{Usage: models.MeasuredUsage(1_000_000, 1_000_000)}
			h.recordAccountPoolOutcome(context.Background(), rc, nil)
			acct := &accountpool.Account{ID: reauthAttrAccount}
			if got, want := mgr.Quota().Snapshot(acct).MonthlyUSDUsed, tc.inPerM+tc.outPerM; !datedNear(got, want) {
				t.Errorf("usd used = %v, want %v", got, want)
			}
		})
	}
}

// RefreshModelDB rebuilds the database from a refreshed base whose Gemini
// Flash price moved; the schedule's row still prices it.
func TestRefreshModelDBKeepsTheSchedule(t *testing.T) {
	t.Cleanup(modeldb.ResetRuntimeModels)
	moved := `{"gemini/gemini-3.7-flash": {"litellm_provider": "gemini", "mode": "chat", "input_cost_per_token": 9e-07, "output_cost_per_token": 9e-06},
		"gpt-4o": {"litellm_provider": "openai", "mode": "chat", "input_cost_per_token": 2.5e-06, "output_cost_per_token": 1e-05}}`
	if _, err := modeldb.ApplyRuntimeLiteLLM([]byte(moved), "test"); err != nil {
		t.Fatal(err)
	}
	var ptr atomic.Pointer[modeldb.ModelDB]
	ptr.Store(modeldb.New(modeldb.BundledModels, nil))
	srv := &Server{handlers: &Handlers{modelDB: &ptr}}
	srv.RefreshModelDB()
	db := ptr.Load()
	if m, _ := db.Get("gpt-4o"); m == nil || m.Pricing.InputPerToken != 2.5e-06 {
		t.Fatal("fixture: the refresh did not rebuild from the new base")
	}
	for _, tc := range datedInstants {
		datedClock(t, tc.at)
		want := 1000*tc.in + 100*tc.out
		if got, ok := db.CalculateCost("gemini/gemini-3.7-flash", 1000, 100, modeldb.CostOptions{}); !ok || !datedNear(got, want) {
			t.Errorf("%s: cost %v, want %v", tc.name, got, want)
		}
	}
}
