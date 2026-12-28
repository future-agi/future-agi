package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

var (
	datedStart2026 = time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	datedStart2027 = time.Date(2027, 1, 1, 0, 0, 1, 0, time.UTC)
	// datedFinish is after midnight: a stream that started at datedStart2026
	// finishes here.
	datedFinish = time.Date(2027, 1, 1, 0, 0, 30, 0, time.UTC)
)

// Gemini 3.7 Flash, 1,000 tokens in and 100 out.
const (
	flashCost2026 = "0.001125" // 1000*7.5e-7 + 100*3.75e-6
	flashCost2027 = "0.002250" // 1000*1.5e-6 + 100*7.5e-6
)

func datedPricingClock(t *testing.T, at time.Time) {
	t.Helper()
	t.Cleanup(modeldb.SetPricingClock(func() time.Time { return at }))
}

// datedCase is one request: when it started (zero: unknown), when it is
// priced (the clock), and the cost it must bill.
type datedCase struct {
	name         string
	start, clock time.Time
	want         string
}

// straddleCases price a request that starts on either side of midnight and
// is priced after it, and one whose start is unknown, priced by the clock.
func straddleCases(cost26, cost27 string) []datedCase {
	return []datedCase{
		{"started 2026, priced 2027", datedStart2026, datedFinish, cost26},
		{"started 2027", datedStart2027, datedFinish, cost27},
		{"no start, clock 2026", time.Time{}, datedStart2026, cost26},
		{"no start, clock 2027", time.Time{}, datedFinish, cost27},
	}
}

func runDated(t *testing.T, cases []datedCase, price func(start time.Time) *models.RequestContext) {
	t.Helper()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			datedPricingClock(t, c.clock)
			rc := price(c.start)
			if got := rc.Metadata["cost"]; got != c.want {
				t.Errorf("cost = %q, want %q (cost_source %q)", got, c.want, rc.Metadata["cost_source"])
			}
		})
	}
}

func flashRC(provider, model string, start time.Time) *models.RequestContext {
	rc := newRC(model, 1000, 100)
	rc.Provider = provider
	rc.StartTime = start
	return rc
}

// An own-key Gemini call is priced on the provider's card (Pricer.Card) at
// the prices in force when the request started, not when it finished.
func TestCardPricesAtTheRequestStart(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	runDated(t, straddleCases(flashCost2026, flashCost2027), func(start time.Time) *models.RequestContext {
		rc := flashRC("gemini", "gemini-3.7-flash", start)
		p.ProcessResponse(context.Background(), rc)
		return rc
	})
}

// An own-key call to a provider listing the model under its own prefix is
// priced by the model database's cost (finalize's CalculateProviderCostAt) at
// the request's start.
func TestModelDBCostPricesAtTheRequestStart(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	runDated(t, straddleCases(flashCost2026, flashCost2027), func(start time.Time) *models.RequestContext {
		rc := flashRC("vertex_ai", "gemini-3.7-flash", start)
		p.ProcessResponse(context.Background(), rc)
		return rc
	})
}

// A known vendor serving another vendor's scheduled model has no price of its
// own: an own-key call is priced at the model vendor's list price, at the
// request's start.
func TestUnsourcedProviderIsPricedAtTheListPriceAcrossTheChange(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	runDated(t, straddleCases(flashCost2026, flashCost2027), func(start time.Time) *models.RequestContext {
		rc := flashRC("groq", "gemini-3.7-flash", start)
		p.ProcessResponse(context.Background(), rc)
		return rc
	})
}

// An org's own input price on a cached call is scaled by the catalogue's
// cache-read to input ratio (OrgPromptCost), read at the request's start.
// The config prices cache reads at a fixed 3e-7, so the ratio is 0.4 in 2026
// and 0.2 in 2027.
func TestOrgPromptRatioReadsTheRequestStart(t *testing.T) {
	cached := 3e-7
	ov := modeldb.ModelOverride{Pricing: &modeldb.PricingOverride{CachedInputPerToken: &cached}}
	db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"gemini-3.7-flash": ov, "gemini/gemini-3.7-flash": ov})
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"gemini-3.7-flash": {InputPerMTok: 1, OutputPerMTok: 1}}}})
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
	// 500 uncached and 500 cached tokens at $1/M, the cached ones at the
	// ratio, and 100 out at $1/M.
	const cost26, cost27 = "0.000800", "0.000700"
	runDated(t, straddleCases(cost26, cost27), func(start time.Time) *models.RequestContext {
		rc := flashRC("gemini", "gemini-3.7-flash", start)
		raw := json.RawMessage(`{"cached_tokens":500}`)
		rc.Response.Usage.PromptTokensDetails = &raw
		rc.Response.Usage.PromptDetails.CachedTokens = 500
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost_source"] != "org_custom" {
			t.Errorf("cost_source = %q, want org_custom", rc.Metadata["cost_source"])
		}
		return rc
	})
}

// A Gemini provider named for itself ("vertex_ai_global") is priced under the
// table's name for it ("vertex_ai", tableCard) at the request's start. The
// table here lists the model only as "vertex_ai/gemini-3.7-flash", so the
// provider's own lookup finds nothing.
func TestTableCardPricesAtTheRequestStart(t *testing.T) {
	const key = "vertex_ai/gemini-3.7-flash"
	db := modeldb.New(map[string]*modeldb.ModelInfo{key: modeldb.BundledModels[key]}, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	p.SetPriceTables(func(_, providerID string) string {
		if providerID == "vertex_ai_global" {
			return "vertex_ai"
		}
		return ""
	})
	if _, ok := db.Prices("vertex_ai_global", "gemini-3.7-flash"); ok {
		t.Fatal("fixture: the provider's own lookup must find nothing")
	}
	runDated(t, straddleCases(flashCost2026, flashCost2027), func(start time.Time) *models.RequestContext {
		rc := flashRC("vertex_ai_global", "gemini-3.7-flash", start)
		p.ProcessResponse(context.Background(), rc)
		return rc
	})
}

// A reseller with its own entry for a Gemini model is priced at that entry
// when it reports the bare model, never at the vendor's bare price, which
// doubles on 1 Jan 2027.
func TestResellerBareGeminiBillsItsOwnEntry(t *testing.T) {
	datedPricingClock(t, datedFinish)
	t.Run("bundled entries", func(t *testing.T) {
		db := modeldb.New(modeldb.BundledModels, nil)
		p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
		for _, provider := range []string{"github_copilot", "aihubmix"} {
			if key := db.PriceKey("gemini-3.7-flash", provider, ""); key != provider+"/gemini-3.7-flash" {
				t.Errorf("%s: price key = %q", provider, key)
			}
			if cost, ok := db.CalculateProviderCostAt("gemini-3.7-flash", provider, "", 1000, 100, modeldb.CostOptions{}, datedFinish); !ok || fmt.Sprintf("%.6f", cost) != flashCost2026 {
				t.Errorf("%s: provider cost = %v", provider, cost)
			}
			rc := flashRC(provider, "gemini-3.7-flash", time.Time{})
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != flashCost2026 {
				t.Errorf("%s: cost = %q, want its own entry's %q", provider, rc.Metadata["cost"], flashCost2026)
			}
		}
	})
	// After a sync moved the reseller's own price, its card carries no
	// extended prices and the call is priced by the model database's cost,
	// which picks the entry by PriceKey.
	t.Run("synced entries", func(t *testing.T) {
		for _, provider := range []string{"github_copilot", "aihubmix"} {
			var ptr atomic.Pointer[modeldb.ModelDB]
			c := modeldb.NewCatalogue(&ptr, nil)
			key := provider + "/gemini-3.7-flash"
			c.Overlay(map[string]*modeldb.ModelInfo{key: {ID: key, Provider: provider, Mode: modeldb.ModeChat,
				Pricing: modeldb.PricingInfo{InputPerToken: 8e-7, OutputPerToken: 4e-6}}}, "https://catalogue.test/litellm.json")
			p := New(true, ptr.Load, nil, nil)
			rc := flashRC(provider, "gemini-3.7-flash", time.Time{})
			p.ProcessResponse(context.Background(), rc)
			if want := "0.001200"; rc.Metadata["cost"] != want { // 1000*8e-7 + 100*4e-6
				t.Errorf("%s: cost = %q, want its own entry's %q", provider, rc.Metadata["cost"], want)
			}
		}
	})
}

// Azure sells OpenAI, xAI and Anthropic models the table has no Azure price
// for. An own-key call to one keeps a cost, which key limits and budgets
// count, as before the release; a managed call stays unpriced.
func TestOwnKeyCallWithoutAProviderPriceKeepsTheListPrice(t *testing.T) {
	// A list with these models at their own vendors only: the bundled one gets Azure's
	// prices for them with time.
	bundled, own := modeldb.New(modeldb.BundledModels, nil), map[string]*modeldb.ModelInfo{}
	for _, id := range []string{"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "grok-4.7", "claude-sonnet-4-5"} {
		info, ok := bundled.Get(id)
		if !ok {
			t.Fatalf("%s is not in the list", id)
		}
		own[id] = info
	}
	db := modeldb.New(own, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, model := range []string{"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "grok-4.7", "claude-sonnet-4.5"} {
		if _, ok := db.ProviderPricing(model, "azure", ""); ok {
			t.Errorf("%s has an Azure price now: this case no longer shows the list price", model)
		}
		list, ok := db.CalculateCost(model, 1000, 100, modeldb.CostOptions{})
		if !ok {
			t.Fatalf("%s has no list price", model)
		}
		rc := newRC(model, 1000, 100)
		rc.Provider = "azure"
		p.ProcessResponse(context.Background(), rc)
		if want := fmt.Sprintf("%.6f", list); rc.Metadata["cost"] != want || rc.Metadata["cost_source"] != "catalogue" {
			t.Errorf("%s on Azure: cost %q (%s), want %s (catalogue)", model, rc.Metadata["cost"], rc.Metadata["cost_source"], want)
		}

		managed := newRC(model, 1000, 100)
		managed.Provider = "azure"
		managed.Metadata["billing_mode"] = models.BillingModeManaged
		p.ProcessResponse(context.Background(), managed)
		if managed.Metadata["cost_source"] != "unpriced" || managed.Billing.BilledMicros != 0 {
			t.Errorf("managed %s on Azure: cost_source %q, billed %d micros, want unpriced and 0", model, managed.Metadata["cost_source"], managed.Billing.BilledMicros)
		}
	}
}

// An org's own price for such a model still discounts cached tokens by the
// list price's cache ratio.
func TestOrgPriceWithoutAProviderPriceKeepsTheCacheDiscount(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	list, ok := db.GetPricing("gpt-6.2-sol")
	if !ok || list.CachedInputPerToken <= 0 || list.CachedInputPerToken >= list.InputPerToken {
		t.Fatalf("gpt-6.2-sol list price %+v (%t) shows no cache discount", list, ok)
	}
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"gpt-6.2-sol": {InputPerMTok: 1, OutputPerMTok: 1}}}})
	p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
	rc := newRC("gpt-6.2-sol", 1000, 100)
	rc.Provider = "azure"
	raw := json.RawMessage(`{"cached_tokens":500}`)
	rc.Response.Usage.PromptTokensDetails = &raw
	rc.Response.Usage.PromptDetails.CachedTokens = 500
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	p.ProcessResponse(context.Background(), rc)
	want := fmt.Sprintf("%.6f", (500+500*list.CachedInputPerToken/list.InputPerToken+100)/1e6)
	if rc.Metadata["cost"] != want || rc.Metadata["cost_source"] != "org_custom" {
		t.Errorf("cost %q (%s), want %s (org_custom)", rc.Metadata["cost"], rc.Metadata["cost_source"], want)
	}
}
