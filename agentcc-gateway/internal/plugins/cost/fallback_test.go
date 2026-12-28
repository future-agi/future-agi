package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// secondListRows are the second price list's own rows, in LiteLLM's format.
// gpt-4o and ollama/llama3 are in the first list too (at $2.50/$10 and free),
// so a test that prices them from here shows it.
const secondListRows = `
"gpt-4o": {"litellm_provider":"openai","mode":"chat","input_cost_per_token":9e-6,"output_cost_per_token":9e-6},
"ollama/llama3": {"litellm_provider":"ollama","mode":"chat","input_cost_per_token":9e-6,"output_cost_per_token":9e-6},
"acme/new-model": {"litellm_provider":"acme","mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":2e-6,
	"cache_read_input_token_cost":1e-7,"cache_creation_input_token_cost":1.25e-6,"cache_creation_input_token_cost_above_1hr":3e-6,
	"input_cost_per_token_above_200k_tokens":4e-6,"output_cost_per_token_above_200k_tokens":5e-6},
"acme/free-model": {"litellm_provider":"acme","mode":"chat","input_cost_per_token":0,"output_cost_per_token":0},
"acme/image-line": {"litellm_provider":"acme","mode":"chat","input_cost_per_token":1e-6,"output_cost_per_token":2e-6},
"acme/new-embed": {"litellm_provider":"acme","mode":"embedding","input_cost_per_token":5e-7,"output_cost_per_token":0},
"acme/new-rerank": {"litellm_provider":"acme","mode":"rerank","input_cost_per_query":0.002},
"claude-opus-5-6": {"litellm_provider":"anthropic","mode":"chat","input_cost_per_token":4e-6,"output_cost_per_token":20e-6},
"claude-sonnet-5-6": {"litellm_provider":"anthropic","mode":"chat","input_cost_per_token":2e-6,"output_cost_per_token":10e-6}`

// secondList is the second price list after its first fetch, through the
// gateway's own Syncer. The filler rows pass its half-of-bundled rule.
var secondList = sync.OnceValue(func() *modeldb.ModelDB {
	var body strings.Builder
	body.WriteString("{")
	for i := range len(modeldb.BundledModels) {
		fmt.Fprintf(&body, `"filler-%d":{"litellm_provider":"filler","mode":"chat","input_cost_per_token":1,"output_cost_per_token":1},`, i)
	}
	body.WriteString(secondListRows + "}")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(body.String()))
	}))
	defer srv.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var db atomic.Pointer[modeldb.ModelDB]
	go modeldb.NewSyncer(modeldb.NewFallbackCatalogue(&db), srv.URL, time.Hour).Run(ctx)
	for deadline := time.Now().Add(5 * time.Second); db.Load().Count() == 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			panic("the second price list was not fetched")
		}
	}
	return db.Load()
})

// fallbackPlugin prices from the bundled list plus overrides, then from the
// second list and from the response. Only a provider named openrouter is a
// trusted vendor.
func fallbackPlugin(store *tenant.Store, overrides map[string]modeldb.ModelOverride) *Plugin {
	return pluginOver(modeldb.New(modeldb.BundledModels, overrides), store)
}

// pluginOver is fallbackPlugin with db as its first list.
func pluginOver(db *modeldb.ModelDB, store *tenant.Store) *Plugin {
	p := New(true, func() *modeldb.ModelDB { return db }, store, map[string]float64{"half-": 0.5})
	p.SetReportedCostVendors(func(rc *models.RequestContext) string {
		if rc.Provider == "openrouter" {
			return "openrouter"
		}
		return ""
	})
	p.SetFallbackModelDB(secondList)
	p.SetStatedCostProviders(func(rc *models.RequestContext) bool { return rc.Provider != "openrouter" })
	return p
}

// answeredRC is a BYOK chat request provider answered with a completion body
// holding usage.
func answeredRC(t *testing.T, provider, model, usage string) *models.RequestContext {
	t.Helper()
	body := fmt.Sprintf(`{"id":"c1","object":"chat.completion","created":1,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":%s}`, model, usage)
	var resp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatal(err)
	}
	return &models.RequestContext{
		Model: model, Provider: provider, EndpointType: "chat", Response: &resp,
		Metadata: map[string]string{"billing_mode": models.BillingModeBYOK, tenant.MetadataKeyOrgID: "org-1"},
		Timings:  map[string]time.Duration{},
	}
}

func checkPriced(t *testing.T, rc *models.RequestContext, cost, source, fallback string) {
	t.Helper()
	got := [3]string{rc.Metadata["cost"], rc.Metadata["cost_source"], rc.Metadata[MetadataFallback]}
	if want := [3]string{cost, source, fallback}; got != want {
		t.Errorf("cost, cost_source, cost_fallback = %q, want %q", got, want)
	}
}

// Every response states a cost of $0.50 and, but for the last five, the
// model is priced differently in the second list, so a request priced one
// step too late shows another number.
func TestCostSourceOrder(t *testing.T) {
	const usage = `{"prompt_tokens":1000,"completion_tokens":100,"total_tokens":1100,"cost":0.5}`
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{
		"acme/org-priced": {InputPerMTok: 7, OutputPerMTok: 7},
	}}})
	for _, tc := range []struct {
		name, provider, model, usage string
		cost, source, fallback       string
	}{
		{"1 the org's price", "acme", "acme/org-priced", usage, "0.007700", "org_custom", ""},
		{"2 a trusted vendor's cost", "openrouter", "gpt-4o", usage, "0.500000", "provider_reported", ""},
		{"3 the price list", "openai", "gpt-4o", usage, "0.003500", "catalogue", ""},
		{"3 the price list states it is free", "ollama", "ollama/llama3", usage, "", "catalogue", ""},
		{"4 the second list", "acme", "new-model", usage, "0.001200", "catalogue", FallbackCatalogue},
		{"4 the second list, trusted vendor stated nothing", "openrouter", "acme/new-model", `{"prompt_tokens":1000,"completion_tokens":100}`, "0.001200", "catalogue", FallbackCatalogue},
		{"4 the second list states it is free", "acme", "free-model", usage, "", "catalogue", FallbackCatalogue},
		{"5 the response", "acme", "nobody-lists-this", usage, "0.500000", "provider_reported", FallbackResponse},
		{"5 the response, though another vendor lists the model", "azure", "grok-4.7", usage, "0.500000", "provider_reported", FallbackResponse},
		{"6 the list price of the model's vendor", "azure", "grok-4.7", `{"prompt_tokens":1000,"completion_tokens":100}`, "0.002600", "catalogue", ""},
		{"7 no price", "acme", "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100}`, "", "unpriced", ""},
	} {
		for _, endpoint := range []string{"", "chat", "completion", "responses", "messages", "anthropic_messages", "genai_generate", "genai_stream"} {
			t.Run(tc.name+"/"+endpoint, func(t *testing.T) {
				rc := answeredRC(t, tc.provider, tc.model, tc.usage)
				rc.EndpointType = endpoint
				fallbackPlugin(store, nil).ProcessResponse(context.Background(), rc)
				checkPriced(t, rc, tc.cost, tc.source, tc.fallback)
			})
		}
	}
}

// A new model of a provider the first list knows well: its older models'
// rows do not price it, and the second list's row does. The first list is the
// bundled one without the 5-6 models, so they stay new here once it has them.
func TestSecondListPricesANewClaudeModel(t *testing.T) {
	older := maps.Clone(modeldb.BundledModels)
	maps.DeleteFunc(older, func(id string, _ *modeldb.ModelInfo) bool {
		return strings.Contains(id, "-5-6") || strings.Contains(id, "-5.6")
	})
	first := modeldb.New(older, nil)
	newPlugin := func() *Plugin { return pluginOver(first, nil) }
	for model, want := range map[string]string{"claude-opus-5-6": "0.006000", "claude-sonnet-5-6": "0.003000"} {
		t.Run(model, func(t *testing.T) {
			const usage = `{"prompt_tokens":1000,"completion_tokens":100,"total_tokens":1100}`
			rc := answeredRC(t, "anthropic", model, usage)
			newPlugin().ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, want, "catalogue", FallbackCatalogue)

			off := newPlugin()
			off.SetFallbackModelDB(nil)
			rc = answeredRC(t, "anthropic", model, usage)
			off.ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, "", "unpriced", "")
		})
	}
}

// Without the option there is no second list, and the response's cost is next.
func TestSecondListOff(t *testing.T) {
	p := fallbackPlugin(nil, nil)
	p.SetFallbackModelDB(nil)
	rc := answeredRC(t, "acme", "new-model", `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
	p.ProcessResponse(context.Background(), rc)
	checkPriced(t, rc, "0.500000", "provider_reported", FallbackResponse)
}

// The second list is read by the code that reads the first: cache rates,
// long-context tiers, alias factors and the other endpoints apply.
func TestSecondListRates(t *testing.T) {
	for _, tc := range []struct{ name, usage, want string }{
		// 500 uncached at $1, 200 read at $0.10, 300 written for an hour at $3, 100 out at $2.
		{"1-hour cache write", `{"prompt_tokens":1000,"completion_tokens":100,"prompt_tokens_details":{"cached_tokens":200},"cache_creation_input_tokens":300,"cache_creation":{"ephemeral_1h_input_tokens":300}}`, "0.001620"},
		// The same 300 written for 5 minutes, at $1.25.
		{"5-minute cache write", `{"prompt_tokens":1000,"completion_tokens":100,"prompt_tokens_details":{"cached_tokens":200},"cache_creation_input_tokens":300,"cache_creation":{"ephemeral_5m_input_tokens":300}}`, "0.001095"},
		{"over 200k tokens", `{"prompt_tokens":300000,"completion_tokens":1000}`, "1.205000"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := answeredRC(t, "acme", "new-model", tc.usage)
			fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, tc.want, "catalogue", FallbackCatalogue)
		})
	}
	t.Run("alias factor", func(t *testing.T) {
		rc := answeredRC(t, "acme", "new-model", `{"prompt_tokens":1000,"completion_tokens":100}`)
		rc.Metadata["model_alias"] = "half-price"
		fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
		checkPriced(t, rc, "0.000600", "catalogue", FallbackCatalogue)
	})
	t.Run("provider under another name than the list's", func(t *testing.T) {
		rc := answeredRC(t, "acme_global", "new-model", `{"prompt_tokens":1000,"completion_tokens":100}`)
		p := fallbackPlugin(nil, nil)
		p.SetPriceTables(func(_, _ string) string { return "acme" })
		p.ProcessResponse(context.Background(), rc)
		checkPriced(t, rc, "0.001200", "catalogue", FallbackCatalogue)
	})
	t.Run("embedding", func(t *testing.T) {
		rc := embeddingRC("new-embed", "acme", nil)
		fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
		checkPriced(t, rc, "0.000500", "catalogue", FallbackCatalogue)
	})
	t.Run("rerank", func(t *testing.T) {
		rc := modalityRC("rerank", "new-rerank")
		rc.Provider, rc.RerankResponse = "acme", &models.RerankResponse{}
		fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
		checkPriced(t, rc, "0.002000", "catalogue", FallbackCatalogue)
	})
}

// An attempt that failed after the upstream counted tokens is priced from the
// second list like the one that served, so the request is not left unpriced.
func TestSecondListPricesAFailedAttempt(t *testing.T) {
	rc := answeredRC(t, "acme", "new-model", `{"prompt_tokens":1000,"completion_tokens":100}`)
	addAttempt(rc, models.Attempt{Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeError, PromptTokens: 1000})
	addAttempt(rc, models.Attempt{Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptRetry, Outcome: models.OutcomeSuccess})
	fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
	checkPriced(t, rc, "0.002200", "catalogue", FallbackCatalogue)
}

// A failed attempt on a model the first list states is free stays out of the
// second list too.
func TestSecondListSkipsAFailedFreeAttempt(t *testing.T) {
	rc := answeredRC(t, "openai", "gpt-4o", `{"prompt_tokens":1000,"completion_tokens":100}`)
	addAttempt(rc, models.Attempt{Provider: "ollama", Model: "ollama/llama3", CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeError, PromptTokens: 1000})
	addAttempt(rc, models.Attempt{Provider: "openai", CredentialType: models.CredentialBYOK, Kind: models.AttemptModelFallback, Outcome: models.OutcomeSuccess})
	rc.Metadata[MetadataFallback] = FallbackResponse // left by an earlier pricing of rc
	fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
	if rc.Metadata["cost"] != "0.003500" || rc.Metadata[MetadataFallback] != "" {
		t.Errorf("metadata = %v, want the serving attempt's $0.0035 alone", rc.Metadata)
	}
}

// The first list has these models, but no price it can apply to the call.
// That is its answer, not a miss: the second list's price would drop the
// image charge, or replace a price of 0 the operator set.
func TestSecondListDoesNotReplaceAnEntryOfTheFirst(t *testing.T) {
	rate, zero := 1e-6, 0.0
	overrides := map[string]modeldb.ModelOverride{
		"acme/image-line": {Provider: "acme", Mode: "chat", Pricing: &modeldb.PricingOverride{InputPerToken: &rate, OutputPerToken: &rate, OutputPerImage: &rate}},
		"acme/new-rerank": {Provider: "acme", Mode: "rerank", Pricing: &modeldb.PricingOverride{InputPerQuery: &zero}},
	}
	drawn := answeredRC(t, "acme", "image-line", `{"prompt_tokens":1000,"completion_tokens":100}`)
	drawn.Response.Choices[0].Message.Images = json.RawMessage(`[{"type":"image_url","image_url":{"url":"https://img.test/1.png"}}]`)
	rerank := modalityRC("rerank", "new-rerank")
	rerank.Provider, rerank.RerankResponse = "acme", &models.RerankResponse{}
	for name, rc := range map[string]*models.RequestContext{
		"image price":     drawn,
		"zero unit price": rerank,
	} {
		t.Run(name, func(t *testing.T) {
			fallbackPlugin(nil, overrides).ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, "", "unpriced", "")
		})
	}
}

func TestResponseCostAccepted(t *testing.T) {
	for _, tc := range []struct{ name, cost, want string }{
		{"zero", `0`, "0.000000"},
		{"the ceiling", `1000`, "1000.000000"},
		{"below a micro-dollar", `4e-7`, "0.0000004"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := answeredRC(t, "acme", "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100,"cost":`+tc.cost+`}`)
			fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, tc.want, "provider_reported", FallbackResponse)
			if rc.Metadata[MetadataReportedUnit] != UnitUSD {
				t.Errorf("unit = %q", rc.Metadata[MetadataReportedUnit])
			}
		})
	}
}

// The response is the serving attempt's: its cost is counted once, not for a
// failed attempt too.
func TestResponseCostIsTheServingAttemptsAlone(t *testing.T) {
	rc := answeredRC(t, "acme", "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
	addAttempt(rc, models.Attempt{Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeError, PromptTokens: 1000})
	addAttempt(rc, models.Attempt{Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptRetry, Outcome: models.OutcomeSuccess})
	fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
	if rc.Metadata["cost"] != "0.500000" {
		t.Errorf("metadata = %v, want a cost of 0.500000", rc.Metadata)
	}
}

// A total that holds a stated cost says so, whatever a later attempt that
// failed was priced from: budgets read it (cost_fallback).
func TestStatedCostStaysMarkedAfterALaterAttempt(t *testing.T) {
	rc := answeredRC(t, "acme", "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
	addAttempt(rc, models.Attempt{Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeSuccess})
	addAttempt(rc, models.Attempt{Provider: "acme", Model: "new-model", CredentialType: models.CredentialBYOK, Kind: models.AttemptModelFallback, Outcome: models.OutcomeError, PromptTokens: 1000})
	fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
	if rc.Metadata["cost"] != "0.501000" || rc.Metadata[MetadataFallback] != FallbackResponse {
		t.Errorf("metadata = %v, want 0.501000 marked as from the response", rc.Metadata)
	}
}

// When a managed attempt was billed, the logged cost is its amount alone, so
// the request is not marked as priced by a fallback.
func TestManagedTotalIsNotMarkedAsAFallbacks(t *testing.T) {
	for _, model := range []string{"nobody-lists-this", "new-model"} { // from the response, from the second list
		rc := answeredRC(t, "acme", model, `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
		addAttempt(rc, models.Attempt{Provider: "openai", Model: "gpt-4o", CredentialType: models.CredentialManaged, Kind: models.AttemptPrimary, Outcome: models.OutcomeError, PromptTokens: 1_000_000})
		addAttempt(rc, models.Attempt{Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptModelFallback, Outcome: models.OutcomeSuccess})
		fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != "2.500000" || rc.Metadata[MetadataFallback] != "" {
			t.Errorf("%s: metadata = %v, want 2.500000 and no cost_fallback", model, rc.Metadata)
		}
	}
}

// A free model that failed does not make the model that served free: each is
// priced on its own. A retry of the free model itself stays free.
func TestAFailedFreeModelDoesNotMakeItsFallbackFree(t *testing.T) {
	const free = "ollama/llama3"
	for _, tc := range []struct {
		kind models.AttemptKind
		sent string
	}{
		{models.AttemptModelFallback, "nobody-lists-this"},
		{models.AttemptRequestFallback, "nobody-lists-this"},
		{models.AttemptAutoFallback, "nobody-lists-this"},
		{models.AttemptRetry, free},
	} {
		rc := answeredRC(t, "ollama", "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100,"cost":5}`)
		rc.Model, rc.ResolvedModel = free, "nobody-lists-this"
		addAttempt(rc, models.Attempt{Provider: "ollama", Model: free, CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeError})
		addAttempt(rc, models.Attempt{Provider: "ollama", Model: tc.sent, CredentialType: models.CredentialBYOK, Kind: tc.kind, Outcome: models.OutcomeSuccess})
		fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
		if tc.sent == free {
			checkPriced(t, rc, "", "catalogue", "")
		} else {
			checkPriced(t, rc, "5.000000", "provider_reported", FallbackResponse)
		}
	}
}

// After a model fallback answered on its retry, every attempt is priced on
// its own model: the retries of the fallback never at the price of the model
// asked for, and an earlier attempt at that model still at it. The answer
// states $0.50.
func TestEachAttemptKeepsItsOwnPriceAfterAFallbacksRetry(t *testing.T) {
	const unlisted = "nobody-lists-this"
	for _, tc := range []struct {
		name, asked, sent         string // the model asked for, and the name its provider was sent
		askedTokens, failedTokens int    // what the upstream counted for its attempt and for the fallback's first retry
		cost                      string
	}{
		{"no failed attempt counted tokens", "gpt-4o", "gpt-4o", 0, 0, "0.500000"},
		{"the model asked for did, at $2.50 a million", "gpt-4o", "gpt-4o", 1000, 0, "0.502500"},
		{"the free model asked for did, sent under a name the second list prices", "ollama/llama3", "new-model", 1000, 0, "0.500000"},
		{"a retry of the fallback did, with no price", "gpt-4o", "gpt-4o", 0, 1000, "0.500000"},
	} {
		rc := answeredRC(t, "acme", unlisted, `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
		rc.Model, rc.ResolvedModel = tc.asked, unlisted
		rc.Metadata["fallback_model"] = unlisted
		add := func(model string, kind models.AttemptKind, outcome models.AttemptOutcome, tokens int) {
			addAttempt(rc, models.Attempt{Provider: "acme", Model: model, CredentialType: models.CredentialBYOK, Kind: kind, Outcome: outcome, PromptTokens: tokens})
		}
		add(tc.sent, models.AttemptPrimary, models.OutcomeError, tc.askedTokens)
		add(unlisted, models.AttemptModelFallback, models.OutcomeError, 0)
		add(unlisted, models.AttemptRetry, models.OutcomeError, tc.failedTokens)
		add(unlisted, models.AttemptRetry, models.OutcomeSuccess, 0)
		fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != tc.cost || rc.Metadata[MetadataFallback] != FallbackResponse {
			t.Errorf("%s: metadata = %v, want %s with the stated cost in it", tc.name, rc.Metadata, tc.cost)
		}
		if kind := rc.AttemptsSnapshot()[3].Kind; kind != models.AttemptRetry {
			t.Errorf("%s: the attempt is recorded as %q, want it left a retry", tc.name, kind)
		}
	}
}

func TestResponseCostTakesTheAliasFactor(t *testing.T) {
	rc := answeredRC(t, "acme", "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
	rc.Metadata["model_alias"] = "half-price"
	fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
	checkPriced(t, rc, "0.250000", "provider_reported", FallbackResponse)
}

func TestResponseCostRefused(t *testing.T) {
	none := func(*models.RequestContext) {}
	for _, tc := range []struct {
		name, provider, extra string
		set                   func(*models.RequestContext)
	}{
		{"negative", "acme", `"cost":-0.5`, none},
		{"above the ceiling", "acme", `"cost":1000.01`, none},
		{"not finite", "acme", `"cost":1e999`, none},
		{"a string", "acme", `"cost":"0.5"`, none},
		{"null", "acme", `"cost":null`, none},
		{"an object", "acme", `"cost":{"total_cost":0.5}`, none},
		{"only OpenRouter's fee", "acme", `"cost":0.5,"is_byok":true`, none},
		{"a trusted vendor's fee", "openrouter", `"cost":0.5,"is_byok":true`, none},
		{"contradicted later in the stream", "acme", `"cost":0.5`, func(rc *models.RequestContext) {
			var last models.Usage
			if err := json.Unmarshal([]byte(`{"prompt_tokens":1000,"completion_tokens":100,"cost":null}`), &last); err != nil {
				t.Fatal(err)
			}
			rc.Response.Usage = models.MergeUsage(rc.Response.Usage, &last)
		}},
		{"answered from a cache", "acme", `"cost":0.5`, func(rc *models.RequestContext) { rc.Metadata["cache_status"] = "hit" }},
		{"answered by a plugin", "acme", `"cost":0.5`, func(rc *models.RequestContext) { rc.Flags.ShortCircuited = true }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := answeredRC(t, tc.provider, "nobody-lists-this", `{"prompt_tokens":1000,"completion_tokens":100,`+tc.extra+`}`)
			tc.set(rc)
			fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, "", "unpriced", "")
		})
	}
}

// A gateway cache hit costs $0 whatever either fallback would say.
func TestFallbacksNotReadOnCacheHits(t *testing.T) {
	for _, model := range []string{"new-model", "nobody-lists-this"} {
		for _, status := range []string{"hit_exact", "hit_semantic", "hit_conditional"} {
			rc := answeredRC(t, "acme", model, `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
			rc.Flags.CacheHit, rc.Metadata["cache_status"] = true, status
			fallbackPlugin(nil, nil).ProcessResponse(context.Background(), rc)
			checkPriced(t, rc, "0.000000", "cache_hit", "")
		}
	}
}

// A managed call is billed exactly as it is without the fallbacks, whether
// its attempt was recorded or not.
func TestFallbacksNeverPriceManagedCalls(t *testing.T) {
	const tokens = `{"prompt_tokens":1000,"completion_tokens":100`
	for _, tc := range []struct{ name, model, usage, source string }{
		{"second list has the model", "new-model", tokens + `}`, "unpriced"},
		{"second list has it free", "free-model", tokens + `}`, "unpriced"},
		{"response states a cost it does not bill", "nobody-lists-this", tokens + `,"cost":"0.5"}`, "unpriced"},
		{"response states a cost it bills", "nobody-lists-this", tokens + `,"cost":0.5}`, "provider_reported"},
	} {
		for _, recorded := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, recorded=%t", tc.name, recorded), func(t *testing.T) {
				price := func(fallbacks bool) (map[string]string, models.BillingState) {
					rc := answeredRC(t, "acme", tc.model, tc.usage)
					rc.Metadata["billing_mode"] = models.BillingModeManaged
					if recorded {
						addAttempt(rc, models.Attempt{Provider: "acme", Kind: models.AttemptPrimary, Outcome: models.OutcomeSuccess})
					}
					p := fallbackPlugin(nil, nil)
					if !fallbacks {
						p.SetFallbackModelDB(nil)
						p.SetStatedCostProviders(nil)
					}
					p.ProcessResponse(context.Background(), rc)
					return rc.Metadata, rc.Billing
				}
				meta, billing := price(true)
				wantMeta, wantBilling := price(false)
				if !maps.Equal(meta, wantMeta) || !reflect.DeepEqual(billing, wantBilling) {
					t.Errorf("metadata %v billing %+v\nwant %v %+v", meta, billing, wantMeta, wantBilling)
				}
				if meta["cost_source"] != tc.source {
					t.Errorf("cost_source = %q, want %q", meta["cost_source"], tc.source)
				}
			})
		}
	}
}
