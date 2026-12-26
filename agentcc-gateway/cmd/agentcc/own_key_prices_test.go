package main

import (
	"context"
	"io"
	"maps"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

// A call on an own key whose listing has a price per image and per audio token
// passes a per-call cap, is estimated for a budget, and has its cost recorded,
// from the gateway's own price table. The amounts are those of the gateway that
// could not read such a listing. The table includes a fetched row and an
// override.
func TestOwnKeyCallsArePricedFromTheTable(t *testing.T) {
	const lines = `"prompt":"0.000002","completion":"0.000012","image":"0.000002","audio":"0.000002","web_search":"0.014",` +
		`"overrides":[{"min_prompt_tokens":200000,"prompt":"0.000004","completion":"0.000018","audio":"0.000004"}]`
	ids := []string{"google/gemini-3.8-flash", "google/gemini-3.1-pro-preview", "acme/fetched", "acme/override", "acme/bare"}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	listing := map[string]string{}
	for _, id := range ids {
		listing[id] = lines
	}
	store := liveStore(t, ctx, listing)

	var mdb atomic.Pointer[modeldb.ModelDB]
	in, out := 5e-6, 10e-6
	override := modeldb.ModelOverride{Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}}
	table := modeldb.NewCatalogue(&mdb, map[string]modeldb.ModelOverride{"openrouter/acme/override": override, "acme/bare": override})
	table.Overlay(map[string]*modeldb.ModelInfo{"openrouter/acme/fetched": {Provider: "openrouter", Mode: modeldb.ModeChat,
		Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, "https://prices.test")
	table.SetManaged(store.Load().ModelInfos())

	d, caps := ownKeyGateway(t, ctx, store, &mdb)
	prices := func() models.PriceLookup { return d.handlers.Deps().Prices }
	cost := costplugin.New(true, mdb.Load, nil, nil)
	cost.SetPricer(costplugin.NewPricer(mdb.Load, prices))
	estimate := orgAdmissionEstimator(prices(), cost.AdmissionPrice, nil, 0, 4096, nil)

	for i, want := range []struct {
		estimate    float64
		short, long string
	}{
		{0.004243, "0.004500", "0.228750"},
		{0.013314, "0.014000", "1.218000"},
		{0.002657, "0.003000", "0.302000"},
		{0.013285, "0.015000", "1.510000"},
		{0.013285, "0.015000", "1.510000"}, // the table has it without the provider's name
	} {
		model := ids[i]
		t.Run(model, func(t *testing.T) {
			call := func() *models.RequestContext { return ownKeyCall(model) }
			one, capped := 1.0, call()
			capped.Agent.MaxCostUSD = &one
			if refusal := caps.CallCap(capped, nil); refusal != nil {
				t.Errorf("per-call cap: %s", refusal.Code)
			} else if refusal := caps.ProcessRequest(ctx, capped).Error; refusal != nil {
				t.Errorf("per-call cap: %s", refusal.Code)
			}
			if e := estimate(ctx, call(), budgetplugin.Attempt{Provider: "openrouter"}); e.State != budgetplugin.Estimated || e.USD != want.estimate {
				t.Errorf("budget estimate = %+v, want $%g", e, want.estimate)
			}
			for _, sent := range []struct {
				prompt int
				cost   string
			}{{1000, want.short}, {300000, want.long}} {
				rc := call()
				rc.IsStream = true
				rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: sent.prompt, CompletionTokens: 1000}}
				rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openrouter", Model: model, StartedAt: rc.StartTime,
					CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
				cost.ProcessResponse(ctx, rc)
				if rc.Metadata["cost"] != sent.cost {
					t.Errorf("a stream of %d tokens recorded %q from %s, want %s", sent.prompt, rc.Metadata["cost"], rc.Metadata["cost_source"], sent.cost)
				}
			}
		})
	}
}

// liveStore is a catalogue with a fetched OpenRouter list of these models and
// their price lines.
func liveStore(t *testing.T, ctx context.Context, listing map[string]string) *catalog.Store {
	t.Helper()
	list := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/models" {
			http.NotFound(w, r)
			return
		}
		var rows []string
		for id, lines := range listing {
			rows = append(rows, `{"id":"`+id+`","architecture":{"output_modalities":["text"]},"pricing":{`+lines+`}}`)
		}
		_, _ = io.WriteString(w, `{"data":[`+strings.Join(rows, ",")+`]}`)
	}))
	defer list.Close()
	store := catalog.NewStore()
	catalog.NewRefresher(ctx, store, []catalog.Source{{ProviderID: "openrouter", Type: catalog.SourceOpenRouter, URL: list.URL + "/api/v1/models"}}, nil).
		RefreshModels("openrouter")
	return store
}

// ownKeyGateway is a gateway that reads its prices from store, then mdb, and its
// run budget plugin.
func ownKeyGateway(t *testing.T, ctx context.Context, store *catalog.Store, mdb *atomic.Pointer[modeldb.ModelDB]) (*wiringDeps, *agentbudget.Plugin) {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	d := &wiringDeps{cfg: cfg, registry: registry, keyStore: keys, catalogStore: store, ctx: ctx}
	d.seedInjected(mdb.Load)
	d.prices = store.PriceLookup(d.prices)
	cost := costplugin.New(true, mdb.Load, nil, nil)
	cost.SetPricer(costplugin.NewPricer(mdb.Load, func() models.PriceLookup { return d.handlers.Deps().Prices }))
	d.plugins = append(d.plugins, cost)
	d.step = "agentbudget"
	if err := initAgentBudget(d); err != nil {
		t.Fatal(err)
	}
	caps := d.plugins[len(d.plugins)-1].(*agentbudget.Plugin)
	d.server = server.New(cfg, "", registry, pipeline.NewEngine(d.plugins...), keys, nil, nil, nil, mdb, nil, nil)
	d.handlers = d.server.Handlers()
	d.handlers.SetInjectedDeps(d.injected())
	caps.UseModelFacts(ownKeyFacts)
	return d, caps
}

// ownKeyFacts is a model on its maker's own API.
func ownKeyFacts(*models.RequestContext, string, string) agentbudget.ModelFacts {
	return agentbudget.ModelFacts{ID: "openai/gpt-5.5", Context: 1_050_000, MaxOutput: 128_000, KeepsLimit: true, RefusesLongPrompts: true}
}

func ownKeyCall(model string) *models.RequestContext {
	maxOut := 1000
	return &models.RequestContext{RequestID: model, EndpointType: "chat", Model: model, ResolvedModel: model, Provider: "openrouter",
		StartTime: time.Date(2026, 12, 21, 7, 0, 0, 0, time.UTC), Timings: map[string]time.Duration{},
		Request: &models.ChatCompletionRequest{Model: model, MaxTokens: &maxOut,
			Messages: []models.Message{{Role: "user", Content: []byte(`"` + strings.Repeat("word ", 500) + `"`)}}},
		Metadata: map[string]string{"billing_mode": models.BillingModeBYOK, "org_id": "org"}}
}

// The bundled list has a price per image for these models and none of the new
// lines, so the gateway could always read it: a cost cap on an own key refuses
// the model, as before, though the price table has a price for its text.
func TestOwnKeyCapRefusesABundledImagePrice(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	store := bundledStore()
	const model = "google/gemini-3.8-flash"
	if m, ok := store.Load().Get("openrouter", model); !ok || m.Prices.Image == 0 {
		t.Fatalf("the bundled %s has no price per image", model)
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	modeldb.NewCatalogue(&mdb, nil).SetManaged(store.Load().ModelInfos())
	_, caps := ownKeyGateway(t, ctx, store, &mdb)
	one, rc := 1.0, ownKeyCall(model)
	rc.Agent.MaxCostUSD = &one
	refusal := caps.CallCap(rc, nil)
	if refusal == nil {
		refusal = caps.ProcessRequest(ctx, rc).Error
	}
	if refusal == nil || refusal.Code != agentbudget.CodeCallCapUnenforceable {
		t.Fatalf("refusal = %v, want %s", refusal, agentbudget.CodeCallCapUnenforceable)
	}
}

func bundledStoreWithCAT2(t *testing.T) *catalog.Store {
	t.Helper()
	store, on := catalog.NewStore(), true
	if err := store.Configure(catalog.Options{CAT2Enabled: &on}); err != nil {
		t.Fatal(err)
	}
	catalog.Seed(store, []catalog.Source{{ProviderID: "openrouter", Type: catalog.SourceOpenRouter}})
	return store
}

func bundledStore() *catalog.Store {
	store := catalog.NewStore()
	catalog.Seed(store, []catalog.Source{{ProviderID: "openrouter", Type: catalog.SourceOpenRouter}})
	return store
}

// The lines OpenRouter lists now for models that the bundled list has with a
// price per image alone.
var listedNow = map[string]string{
	"google/gemini-3-pro-image":         `"prompt":"0.000002","completion":"0.000012","image":"0.000002","image_output":"0.00012","audio":"0.000002"`,
	"google/gemini-3-pro-image-preview": `"prompt":"0.000002","completion":"0.000012","image":"0.000002","image_output":"0.00012","audio":"0.000002"`,
	"google/gemini-2.5-flash-image":     `"prompt":"0.0000003","completion":"0.0000025","image":"0.0000003","image_output":"0.00003","audio":"0.000001"`,
	"google/gemini-3.8-flash":           `"prompt":"0.000000825","completion":"0.000004125","image":"0.000000825","audio":"0.000000825"`,
}

// OpenRouter's price per image is one per token of it. On an own key, ten
// images made on the image endpoint are estimated and recorded at the table's
// price for ten whole ones.
func TestOwnKeyImagesCostTheTablePricePerImage(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	for name, store := range map[string]*catalog.Store{"bundled list": bundledStore(), "live list": liveStore(t, ctx, listedNow)} {
		var mdb atomic.Pointer[modeldb.ModelDB]
		modeldb.NewCatalogue(&mdb, nil).SetManaged(store.Load().ModelInfos())
		d, _ := ownKeyGateway(t, ctx, store, &mdb)
		prices := func() models.PriceLookup { return d.handlers.Deps().Prices }
		cost := costplugin.New(true, mdb.Load, nil, nil)
		cost.SetPricer(costplugin.NewPricer(mdb.Load, prices))
		estimate := orgAdmissionEstimator(prices(), cost.AdmissionPrice, nil, 0, 4096, nil)
		for model, want := range map[string]struct {
			usd    float64
			record string
		}{
			"google/gemini-3-pro-image":         {1.34, "1.340000"},
			"google/gemini-3-pro-image-preview": {1.34, "1.340000"},
			"google/gemini-2.5-flash-image":     {0.39, "0.390000"},
		} {
			t.Run(name+"/"+model, func(t *testing.T) {
				if card, ok := prices()("openrouter", model, ""); !ok || card.Image == 0 {
					t.Fatalf("the list has no price per image for %s", model)
				}
				ten, rc := 10, ownKeyCall(model)
				rc.EndpointType, rc.Request = "image", nil
				rc.ImageRequest = &models.ImageRequest{Model: model, Prompt: "a cat", N: &ten}
				if e := estimate(ctx, rc, budgetplugin.Attempt{Provider: "openrouter"}); e.State != budgetplugin.Estimated || math.Abs(e.USD-want.usd) > 1e-9 {
					t.Errorf("budget estimate = %+v, want $%g", e, want.usd)
				}
				rc.ImageResponse = &models.ImageResponse{Data: make([]models.ImageData, ten)}
				rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openrouter", Model: model, StartedAt: rc.StartTime,
					CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
				cost.ProcessResponse(ctx, rc)
				if rc.Metadata["cost"] != want.record {
					t.Errorf("recorded %q from %s, want %s", rc.Metadata["cost"], rc.Metadata["cost_source"], want.record)
				}
			})
		}
	}
}

// A prepaid key's call on the org's own provider is held at the price of its
// text in the gateway's own table, where no estimate can be made from the
// listing or the listing has a price beyond text. On a managed model the same
// key, and the org's managed credit, are held at the managed price.
func TestPrepaidKeyHoldsTheTablePriceOnTheOrgsOwnProvider(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	in, out := 5e-6, 10e-6
	const speech = "acme/speech"
	live := maps.Clone(listedNow)
	live[speech] = `"prompt":"0.000003","completion":"0.000015","audio":"0.00001"`
	for name, tt := range map[string]struct {
		store        *catalog.Store
		model        string
		own, managed int64 // managed 0: refused, as the model is not sold on credits; -1: not checked
		credit       int64 // the org's hold: 3,098 tokens, the most the prompt can be
	}{
		"bundled list": {bundledStore(), "google/gemini-3.8-flash", 4243, 0, 0},
		"live list":    {liveStore(t, ctx, live), "google/gemini-3.8-flash", 4243, 0, 0},
		// cat2 sells the model on credits, with a card that no text hold may use.
		"bundled list, cat2":         {bundledStoreWithCAT2(t), "google/gemini-3.8-flash", 4243, -1, 0},
		"live list, sold on credits": {liveStore(t, ctx, live), speech, 13285, 16971, 24294},
	} {
		t.Run(name, func(t *testing.T) {
			var mdb atomic.Pointer[modeldb.ModelDB]
			modeldb.NewCatalogue(&mdb, map[string]modeldb.ModelOverride{"openrouter/" + speech: {Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}}}).
				SetManaged(tt.store.Load().ModelInfos())
			d, _ := ownKeyGateway(t, ctx, tt.store, &mdb)
			d.cfg.Managed.RequireRedis, d.cfg.Managed.MarkupPercent = false, 0
			d.keyStore = auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
				{Name: "prepaid", Key: "sk-agentcc-prepaid-test", KeyType: "managed", CreditBalance: 10}}})
			d.step = "credits"
			if err := initCredits(d); err != nil {
				t.Fatal(err)
			}
			if err := d.startServerWiring(); err != nil {
				t.Fatal(err)
			}
			d.orgLedger.SetMicros("org", 5_000_000)
			held := func(mode, keyType string) (key, credits int64) {
				rc := ownKeyCall(tt.model)
				rc.RequestID += mode + keyType // each call has its own id
				rc.Metadata["billing_mode"], rc.Metadata["key_type"] = mode, keyType
				rc.Metadata["auth_key_id"] = d.keyStore.List()[0].ID
				_ = d.creditsPlugin.ProcessRequest(ctx, rc)
				defer rc.RunFinalizers()
				return rc.Billing.KeyHoldMicros, rc.Billing.HoldMicros
			}
			if key, _ := held(models.BillingModeBYOK, "managed"); key != tt.own {
				t.Errorf("prepaid key, own provider: held %d micros, want %d", key, tt.own)
			}
			if tt.managed < 0 {
				return
			}
			if key, credits := held(models.BillingModeManaged, "managed"); key != tt.managed || credits != tt.credit {
				t.Errorf("prepaid key, managed model: held %d micros, and %d on the org's credit, want %d and %d", key, credits, tt.managed, tt.credit)
			}
			if _, credits := held(models.BillingModeManaged, "byok"); credits != tt.credit {
				t.Errorf("the org's credit: held %d micros, want %d", credits, tt.credit)
			}
		})
	}
}
