package server

import (
	"bytes"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A request the cache answers made no upstream call. For a managed request
// credits voids its hold and charges nothing, so the gateway budget must
// record nothing for it either: the budget's spend stays what credits
// charged, whatever price table the budget holds for the model
// (cost_tracking.custom_pricing, which main.go hands the budget plugin).
// These run the real cache, cost, credits and budget plugins through the
// gateway's HTTP server and router.

// cacheHitModel is a managed catalogue model the budget's built-in table
// does not price: only custom pricing gives the budget a price for it.
const cacheHitModel = "anthropic/claude-sonnet-5.5"

// cacheHitCustomPricing names cacheHitModel and the own-key model at the
// catalogue's price for cacheHitModel, 2 and 10 USD per million tokens.
func cacheHitCustomPricing() map[string]config.CustomPricing {
	return map[string]config.CustomPricing{
		cacheHitModel: {InputPerMTok: 2, OutputPerMTok: 10},
		"org-model":   {InputPerMTok: 2, OutputPerMTok: 10},
	}
}

// newBudgetCacheHitGateway is newBudgetSpendGateway with the org's cache on,
// the real cache plugin (with a semantic layer when semantic is set) and a
// budget that prices from custom (nil: the built-in table only).
func newBudgetCacheHitGateway(t *testing.T, orgCfg *tenant.OrgConfig, custom map[string]config.CustomPricing, semantic bool) *budgetSpendGateway {
	t.Helper()
	orgCfg.Cache = &tenant.CacheConfig{Enabled: true, Semantic: &tenant.SemanticCacheConfig{Enabled: semantic}}
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org:           &config.BudgetLevelConfig{Limit: 1000},
	})
	budgetTenants := tenant.NewStore()
	budgetTenants.Set("org-m", orgCfg)
	budget := budgetplugin.New(tracker, budgetplugin.NewPricingLookup(custom), true, budgetTenants)
	cachePlugin := cacheplugin.NewFromStore(cache.NewStore(10), time.Minute)
	if semantic {
		cachePlugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(0.8, 256, 1000))
	}
	probe := &budgetSpendProbe{}
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{extraPlugins: []pipeline.Plugin{cachePlugin, budget, probe}})
	// Enough for the full default limit: a lowered answer is not cached.
	g.ledger.SetMicros("org-m", auth.USDToMicros(100))
	return &budgetSpendGateway{managedTestGateway: g, tracker: tracker, probe: probe}
}

// cacheHitPrompt is a non-stream chat body for model with prompt.
func cacheHitPrompt(model, prompt string) string {
	return fmt.Sprintf(`{"model":%q,"temperature":0,"messages":[{"role":"user","content":%q}]}`, model, prompt)
}

// cacheHitStep is one request of a row and the cache status it must get.
type cacheHitStep struct {
	prompt string
	cache  string // x-agentcc-cache
}

const (
	cacheHitPromptA          = "what is the capital of France"
	cacheHitPromptB          = "name the largest planet in the solar system"
	cacheHitPromptParaphrase = "What is the capital of France?"
)

// sendCacheHitStep sends step and checks its status, cache header and the
// upstream call count it must leave behind.
func sendCacheHitStep(t *testing.T, g *budgetSpendGateway, up *recordingUpstream, model string, i int, step cacheHitStep, wantCalls int) {
	t.Helper()
	w := g.chat(t, cacheHitPrompt(model, step.prompt), nil)
	if w.Code != http.StatusOK {
		t.Fatalf("request %d: status = %d body %s", i+1, w.Code, w.Body)
	}
	if got := w.Header().Get("x-agentcc-cache"); got != step.cache {
		t.Fatalf("request %d: x-agentcc-cache = %q, want %q", i+1, got, step.cache)
	}
	if got := up.calls(); got != wantCalls {
		t.Fatalf("request %d: upstream calls = %d, want %d", i+1, got, wantCalls)
	}
}

// TestBudgetRecordsSettledSpendOnManagedCacheHit: after every managed
// request, answered by the upstream or by the cache, the budget's recorded
// spend equals what credits charged.
func TestBudgetRecordsSettledSpendOnManagedCacheHit(t *testing.T) {
	rows := []struct {
		name     string
		custom   map[string]config.CustomPricing
		semantic bool
		steps    []cacheHitStep
	}{
		{
			// (1) The finding: the hit is priced from the budget's custom
			// table although credits voided it.
			name:   "custom priced exact hit",
			custom: cacheHitCustomPricing(),
			steps:  []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptA, "hit_exact"}},
		},
		{
			// (2) Control: no hit, each request priced by the cost plugin.
			name:   "custom priced misses",
			custom: cacheHitCustomPricing(),
			steps:  []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptB, "miss"}},
		},
		{
			// (3) A paraphrase answered by the semantic layer. The cost
			// plugin runs on it (the engine skips it on hit_exact only) but
			// writes no cost for a managed hit, so the budget prices it
			// from its own table, as on an exact hit.
			name:     "custom priced semantic hit",
			custom:   cacheHitCustomPricing(),
			semantic: true,
			steps:    []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptParaphrase, "hit_semantic"}},
		},
		{
			// (4) Control: the budget has no price for the model, so the
			// hit records nothing and the totals agree today.
			name:  "uncustomised exact hit",
			steps: []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptA, "hit_exact"}},
		},
	}
	for _, row := range rows {
		t.Run(row.name, func(t *testing.T) {
			g := newBudgetCacheHitGateway(t, managedOptIn(), row.custom, row.semantic)
			calls := 0
			for i, step := range row.steps {
				if step.cache == "miss" {
					calls++
				}
				sendCacheHitStep(t, g, g.managed, cacheHitModel, i, step, calls)
				if g.operator.calls() != 0 {
					t.Fatalf("request %d reached the operator provider", i+1)
				}
				settled := g.creditsMicros(t)
				recorded := g.budgetMicros()
				t.Logf("SPEND %s request %d (%s): credits %d micros, budget %d micros", row.name, i+1, step.cache, settled, recorded)
				if i == 0 && settled <= 0 {
					t.Fatalf("request 1: credits settled %d micros, want a positive managed spend", settled)
				}
				if recorded != settled {
					t.Errorf("after request %d (%s): budget recorded %d micros, credits settled %d micros; the budget must record what credits settled", i+1, step.cache, recorded, settled)
				}
			}
			obs := g.probe.observations()
			if len(obs) != len(row.steps) {
				t.Fatalf("probe saw %d requests, want %d", len(obs), len(row.steps))
			}
			for i, o := range obs {
				if o.mode != models.BillingModeManaged {
					t.Errorf("request %d billing mode = %q, want managed", i+1, o.mode)
				}
				if row.steps[i].cache != "miss" && o.billed != 0 {
					t.Errorf("request %d (%s) billed %d micros, want 0", i+1, row.steps[i].cache, o.billed)
				}
			}
		})
	}
}

// ownKeyHitPinnedMicros is what the budget records at base for an own-key
// exact hit on org-model with custom pricing naming it: the cost plugin is
// skipped on the hit and the budget prices the cached usage (1000 prompt,
// 500 completion tokens) from its table at 2 and 10 USD per million tokens.
// Pinned so a change to managed cache hits leaves own-key hits alone.
const ownKeyHitPinnedMicros = 0

// TestBudgetOwnKeyCacheHitUnchanged: an own-key request never reaches the
// managed account. The budget records what the cost plugin priced when it
// ran, and an own-key exact hit records what it records today.
func TestBudgetOwnKeyCacheHitUnchanged(t *testing.T) {
	ownKey := func() *tenant.OrgConfig {
		return &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"operator": {APIKey: "org-operator-key", APIFormat: "openai", Models: []string{"org-model"}, Enabled: true},
			},
		}
	}
	rows := []struct {
		name  string
		steps []cacheHitStep
	}{
		{"own key misses", []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptB, "miss"}}},
		{"own key exact hit", []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptA, "hit_exact"}}},
	}
	for _, row := range rows {
		t.Run(row.name, func(t *testing.T) {
			g := newBudgetCacheHitGateway(t, ownKey(), cacheHitCustomPricing(), false)
			calls := 0
			var before int64
			for i, step := range row.steps {
				if step.cache == "miss" {
					calls++
				}
				sendCacheHitStep(t, g, g.operator, "org-model", i, step, calls)
				if g.managed.calls() != 0 {
					t.Fatalf("request %d reached the managed provider", i+1)
				}
				if settled := g.creditsMicros(t); settled != 0 {
					t.Fatalf("request %d: an own-key request settled %d micros on the managed account", i+1, settled)
				}
				obs := g.probe.observations()
				if len(obs) != i+1 {
					t.Fatalf("probe saw %d requests after request %d", len(obs), i+1)
				}
				o := obs[i]
				if o.mode == models.BillingModeManaged || o.billed != 0 {
					t.Fatalf("request %d evidence = %+v, want not managed, nothing billed", i+1, o)
				}
				recorded := g.budgetMicros()
				delta := recorded - before
				before = recorded
				var priced int64
				if o.cost != "" {
					var usd float64
					if _, err := fmt.Sscan(o.cost, &usd); err != nil {
						t.Fatalf("cost metadata %q: %v", o.cost, err)
					}
					priced = models.SpendMicros(usd)
				}
				t.Logf("SPEND %s request %d (%s): cost metadata %q (%d micros), budget recorded %d micros (total %d)", row.name, i+1, step.cache, o.cost, priced, delta, recorded)
				switch step.cache {
				case "miss":
					if priced <= 0 {
						t.Errorf("request %d: the cost plugin priced %q, want a positive own-key cost", i+1, o.cost)
					}
					if delta != priced {
						t.Errorf("request %d (miss): budget recorded %d micros, the cost plugin priced %d", i+1, delta, priced)
					}
				case "hit_exact":
					if delta != ownKeyHitPinnedMicros {
						t.Errorf("request %d (hit_exact): budget recorded %d micros, want %d as today", i+1, delta, ownKeyHitPinnedMicros)
					}
				}
			}
		})
	}
}

// legacyKey is a legacy prepaid key (key_type managed) of org-m with its own
// balance: credits debits the key (chargeKey) for what the cost plugin
// priced, and never debits it for a request the cache answered.
const legacyKey = "budget-legacy-key"

// legacyKeyBalanceMicros is the legacy key's starting balance.
const legacyKeyBalanceMicros = 1_000_000

// newLegacyKeyCacheHitGateway is newBudgetCacheHitGateway with the legacy
// prepaid key configured beside the org's own-key and managed keys.
func newLegacyKeyCacheHitGateway(t *testing.T, orgCfg *tenant.OrgConfig, semantic bool) *budgetSpendGateway {
	t.Helper()
	orgCfg.Cache = &tenant.CacheConfig{Enabled: true, Semantic: &tenant.SemanticCacheConfig{Enabled: semantic}}
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org:           &config.BudgetLevelConfig{Limit: 1000},
	})
	budgetTenants := tenant.NewStore()
	budgetTenants.Set("org-m", orgCfg)
	budget := budgetplugin.New(tracker, budgetplugin.NewPricingLookup(cacheHitCustomPricing()), true, budgetTenants)
	cachePlugin := cacheplugin.NewFromStore(cache.NewStore(10), time.Minute)
	if semantic {
		cachePlugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(0.8, 256, 1000))
	}
	probe := &budgetSpendProbe{}
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
		extraPlugins: []pipeline.Plugin{cachePlugin, budget, probe},
		authPlugin:   true,
		configure: func(cfg *config.Config) {
			cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{
				Name: "org-legacy", Key: legacyKey, Owner: "user", KeyType: "managed",
				CreditBalance: auth.MicrosToUSD(legacyKeyBalanceMicros),
				Metadata:      map[string]string{"org_id": "org-m"},
			})
		},
	})
	// Enough for the full default limit: a lowered answer is not cached.
	g.ledger.SetMicros("org-m", auth.USDToMicros(100))
	return &budgetSpendGateway{managedTestGateway: g, tracker: tracker, probe: probe}
}

// legacyKeyDebitMicros is what credits has debited the legacy key so far.
func (g *budgetSpendGateway) legacyKeyDebitMicros(t *testing.T) int64 {
	t.Helper()
	key := g.srv.keyStore.Authenticate(legacyKey)
	if key == nil || key.KeyType != "managed" {
		t.Fatalf("legacy key = %+v, want a configured managed key", key)
	}
	return legacyKeyBalanceMicros - key.BalanceMicros()
}

// chatAs is chat sent with the raw key rawKey.
func (g *budgetSpendGateway) chatAs(t *testing.T, rawKey, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer "+rawKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// TestBudgetRecordsLegacyKeyDebitOnCacheHit: a legacy prepaid key's request
// the cache answered made no upstream call, and credits never debits the key
// for it (chargeKey), so the budget records the nothing the key was debited,
// as it does for a managed hit, not the cached usage priced from its own
// table. Controls: the same key's misses (budget == debit, unchanged), the
// org's own-key exact hit (pinned at ownKeyHitPinnedMicros) and a managed
// exact hit (0, as the managed rule already records).
func TestBudgetRecordsLegacyKeyDebitOnCacheHit(t *testing.T) {
	ownKey := func() *tenant.OrgConfig {
		return &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"operator": {APIKey: "org-operator-key", APIFormat: "openai", Models: []string{"org-model"}, Enabled: true},
			},
		}
	}
	type kind int
	const (
		legacy  kind = iota // the legacy prepaid key on the org's own provider
		ownKeyK             // the org's own-key (byok) key on its own provider
		managed             // the org's own-key key on a managed model
	)
	rows := []struct {
		name     string
		kind     kind
		semantic bool
		steps    []cacheHitStep
	}{
		{name: "legacy key exact hit", kind: legacy,
			steps: []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptA, "hit_exact"}}},
		{name: "legacy key semantic hit", kind: legacy, semantic: true,
			steps: []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptParaphrase, "hit_semantic"}}},
		{name: "legacy key misses", kind: legacy,
			steps: []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptB, "miss"}}},
		{name: "own key exact hit", kind: ownKeyK,
			steps: []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptA, "hit_exact"}}},
		{name: "managed exact hit", kind: managed,
			steps: []cacheHitStep{{cacheHitPromptA, "miss"}, {cacheHitPromptA, "hit_exact"}}},
	}
	for _, row := range rows {
		t.Run(row.name, func(t *testing.T) {
			orgCfg, model, rawKey := ownKey(), "org-model", legacyKey
			switch row.kind {
			case ownKeyK:
				rawKey = managedOrgKey
			case managed:
				orgCfg, model, rawKey = managedOptIn(), cacheHitModel, managedOrgKey
			}
			g := newLegacyKeyCacheHitGateway(t, orgCfg, row.semantic)
			up := g.operator
			if row.kind == managed {
				up = g.managed
			}
			calls := 0
			var before, debitBefore int64
			for i, step := range row.steps {
				if step.cache == "miss" {
					calls++
				}
				w := g.chatAs(t, rawKey, cacheHitPrompt(model, step.prompt))
				if w.Code != http.StatusOK {
					t.Fatalf("request %d: status = %d body %s", i+1, w.Code, w.Body)
				}
				if got := w.Header().Get("x-agentcc-cache"); got != step.cache {
					t.Fatalf("request %d: x-agentcc-cache = %q, want %q", i+1, got, step.cache)
				}
				if got := up.calls(); got != calls {
					t.Fatalf("request %d: upstream calls = %d, want %d", i+1, got, calls)
				}
				recorded := g.budgetMicros()
				delta := recorded - before
				before = recorded
				debit := g.legacyKeyDebitMicros(t)
				keyDelta := debit - debitBefore
				debitBefore = debit
				settled := g.creditsMicros(t)
				t.Logf("SPEND %s request %d (%s): key debited %d micros, org settled %d micros, budget recorded %d micros (total %d)",
					row.name, i+1, step.cache, keyDelta, settled, delta, recorded)
				switch row.kind {
				case legacy:
					if settled != 0 {
						t.Fatalf("request %d: a legacy key request settled %d micros on the org account", i+1, settled)
					}
					if step.cache == "miss" && keyDelta <= 0 {
						t.Fatalf("request %d (miss): key debited %d micros, want a positive debit", i+1, keyDelta)
					}
					if step.cache != "miss" && keyDelta != 0 {
						t.Fatalf("request %d (%s): key debited %d micros, want 0 for a hit", i+1, step.cache, keyDelta)
					}
					if delta != keyDelta {
						t.Errorf("request %d (%s): budget recorded %d micros, the key was debited %d micros; the budget must record what the key was debited", i+1, step.cache, delta, keyDelta)
					}
				case ownKeyK:
					if keyDelta != 0 || settled != 0 {
						t.Fatalf("request %d: own-key request debited the key %d and the org %d micros", i+1, keyDelta, settled)
					}
					if step.cache == "hit_exact" && delta != ownKeyHitPinnedMicros {
						t.Errorf("request %d (hit_exact): budget recorded %d micros, want %d as today", i+1, delta, ownKeyHitPinnedMicros)
					}
					if step.cache == "miss" && delta <= 0 {
						t.Errorf("request %d (miss): budget recorded %d micros, want a positive own-key spend", i+1, delta)
					}
				case managed:
					if keyDelta != 0 {
						t.Fatalf("request %d: a managed request debited the legacy key %d micros", i+1, keyDelta)
					}
					if recorded != settled {
						t.Errorf("request %d (%s): budget recorded %d micros in total, credits settled %d", i+1, step.cache, recorded, settled)
					}
					if step.cache == "hit_exact" && delta != 0 {
						t.Errorf("request %d (hit_exact): budget recorded %d micros, want 0", i+1, delta)
					}
				}
			}
		})
	}
}
