package main

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"strings"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

func estimateRC(model, provider, mode, endpoint string) *models.RequestContext {
	max := 1000
	return &models.RequestContext{
		EndpointType: endpoint, Model: model, Provider: provider,
		Request:  &models.ChatCompletionRequest{Model: model, MaxTokens: &max},
		Metadata: map[string]string{"billing_mode": mode, tenant.MetadataKeyOrgID: "org"},
	}
}

// realEstimator is the estimator main wires: the gateway's bundled prices,
// and the cost plugin's own resolution for a call on the org's provider.
func realEstimator(org *tenant.OrgConfig) func(*models.RequestContext) budgetplugin.CallEstimate {
	estimate := realEstimatorReserving(org, 4096)
	return func(rc *models.RequestContext) budgetplugin.CallEstimate {
		return estimate(context.Background(), rc, budgetplugin.Attempt{Provider: rc.Provider})
	}
}

func realEstimatorReserving(org *tenant.OrgConfig, reserveOutput int) budgetplugin.Estimator {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	tenants := tenant.NewStore()
	if org != nil {
		tenants.Set("org", org)
	}
	prices := server.ModelDBPriceLookup(getDB)
	cost := costplugin.New(true, getDB, tenants, nil)
	cost.SetPricer(costplugin.NewPricer(getDB, func() models.PriceLookup { return prices }))
	limits := func(_, model string) (int, int) {
		in, out, _ := db.GetLimits(model)
		return in, out
	}
	return orgAdmissionEstimator(prices, cost.AdmissionPrice, limits, 10, reserveOutput)
}

func TestOrgAdmissionEstimatorPricesTheWorstCase(t *testing.T) {
	est := realEstimator(nil)
	byok := est(estimateRC("gpt-4o", "openai", models.BillingModeBYOK, "chat"))
	if byok.State != budgetplugin.Estimated || byok.USD <= 0 {
		t.Fatalf("BYOK estimate = %+v; want a positive one", byok)
	}
	managed := est(estimateRC("gpt-4o", "openai", models.BillingModeManaged, "chat"))
	if want := byok.USD * 1.1; math.Abs(managed.USD-want) > 0.000002 {
		t.Errorf("managed estimate %v, want BYOK %v plus the 10%% markup", managed, byok)
	}
}

// A call is held at the price it is booked at: the org's own, above or below
// the catalogue's, for a call on its own provider, and never for a managed
// call.
func TestOrgAdmissionEstimatorUsesTheOrgPrice(t *testing.T) {
	const model = "gpt-4o"
	catalogue := realEstimator(nil)(estimateRC(model, "openai", models.BillingModeBYOK, "chat")).USD
	listed, _ := modeldb.New(modeldb.BundledModels, nil).Get(model)
	rate := func(perToken, factor float64) *float64 { v := perToken * factor; return &v }
	custom := func(factor float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{
			model: {InputPerMTok: listed.Pricing.InputPerToken * 1e6 * factor, OutputPerMTok: listed.Pricing.OutputPerToken * 1e6 * factor},
		}}}
	}
	override := func(factor float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
			model: {Pricing: &tenant.PricingOverrideOrg{
				InputPerToken: rate(listed.Pricing.InputPerToken, factor), OutputPerToken: rate(listed.Pricing.OutputPerToken, factor)}},
		}}}
	}
	off := custom(5)
	off.CostTracking.Enabled = false
	for _, tc := range []struct {
		name string
		org  *tenant.OrgConfig
		mode string
		want float64
	}{
		{"custom price above the catalogue", custom(5), models.BillingModeBYOK, 5},
		{"custom price below the catalogue", custom(0.2), models.BillingModeBYOK, 0.2},
		{"custom price of 0", custom(0), models.BillingModeBYOK, 0},
		{"custom price with cost tracking off", off, models.BillingModeBYOK, 1},
		{"model override", override(5), models.BillingModeBYOK, 5},
		{"managed call", custom(5), models.BillingModeManaged, 1.1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := realEstimator(tc.org)(estimateRC(model, "openai", tc.mode, "chat"))
			if want := catalogue * tc.want; got.State != budgetplugin.Estimated || math.Abs(got.USD-want) > 0.00001 {
				t.Errorf("estimate = %+v, want %v", got, want)
			}
		})
	}
}

// What a call without an estimate is held at depends on whether it has a
// price at all.
func TestOrgAdmissionEstimatorTellsFreeUnpricedAndUnestimatedApart(t *testing.T) {
	priceUnknown := &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{
		"in-house": {InputPerMTok: 1, OutputPerMTok: 1},
	}}}
	for _, tc := range []struct {
		name, model, provider, endpoint string
		org                             *tenant.OrgConfig
		want                            budgetplugin.EstimateState
	}{
		{"listed at $0", "ollama/llama3", "ollama", "chat", nil, budgetplugin.Estimated},
		{"no price", "in-house", "acme", "chat", nil, budgetplugin.Unpriced},
		{"no price until the org sets one", "in-house", "acme", "chat", priceUnknown, budgetplugin.Estimated},
		{"embedding", "text-embedding-3-small", "openai", "embedding", nil, budgetplugin.Unestimated},
		{"embedding with no price", "in-house", "acme", "embedding", nil, budgetplugin.Unpriced},
		{"image with no price", "in-house", "acme", "image", nil, budgetplugin.Unpriced},
		{"relayed speech", "tts-1", "openai", "speech_relay", nil, budgetplugin.Unestimated},
		{"speech with no price", "in-house", "acme", "speech", nil, budgetplugin.Unpriced},
		{"transcription", "whisper-1", "openai", "transcription", nil, budgetplugin.Unestimated},
		{"rerank with no price", "in-house", "acme", "rerank", nil, budgetplugin.Unpriced},
		{"ocr with no price", "in-house", "acme", "ocr", nil, budgetplugin.Unpriced},
		{"a body that cannot be read", "gpt-4o", "openai", "responses", nil, budgetplugin.Unestimated},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := estimateRC(tc.model, tc.provider, models.BillingModeBYOK, tc.endpoint)
			if tc.endpoint != "chat" {
				rc.Request = nil
			}
			got := realEstimator(tc.org)(rc)
			if got.State != tc.want {
				t.Fatalf("estimate = %+v, want state %d", got, tc.want)
			}
			if tc.name == "listed at $0" && got.USD != 0 {
				t.Errorf("a free model is estimated at $%v", got.USD)
			}
		})
	}
}

// nativeRC is a call whose body reaches its provider in another format than
// chat, so that rc.Request is nil.
func nativeRC(model, provider, endpoint string, view models.PassThroughRequest) *models.RequestContext {
	return &models.RequestContext{
		EndpointType: endpoint, Model: model, Provider: provider, PassThrough: view,
		Metadata: map[string]string{"billing_mode": models.BillingModeBYOK, tenant.MetadataKeyOrgID: "org"},
	}
}

// The same question costs the same to hold in every format that asks it.
func TestOrgAdmissionEstimatorPricesEveryFormatLikeChat(t *testing.T) {
	const model = "gpt-4o"
	text := strings.Repeat("a long question ", 500)
	chat := func(max int) *models.RequestContext {
		rc := estimateRC(model, "openai", models.BillingModeBYOK, "chat")
		content, _ := json.Marshal(text)
		rc.Request.MaxTokens, rc.Request.Messages = &max, []models.Message{{Role: "user", Content: content}}
		return rc
	}
	for _, max := range []int{1000, 32000} {
		want := realEstimator(nil)(chat(max))
		for name, rc := range map[string]*models.RequestContext{
			"messages": nativeRC(model, "openai", "anthropic_messages", toolview.Anthropic([]byte(fmt.Sprintf(
				`{"model":%q,"max_tokens":%d,"messages":[{"role":"user","content":%q}]}`, model, max, text)))),
			"responses": nativeRC(model, "openai", "responses", toolview.Responses([]byte(fmt.Sprintf(
				`{"model":%q,"max_output_tokens":%d,"input":%q}`, model, max, text)))),
			"gemini": nativeRC(model, "openai", "genai_generate", toolview.Gemini([]byte(fmt.Sprintf(
				`{"contents":[{"role":"user","parts":[{"text":%q}]}],"generationConfig":{"maxOutputTokens":%d}}`, text, max)), model, false)),
		} {
			got := realEstimator(nil)(rc)
			if got.State != budgetplugin.Estimated || math.Abs(got.USD-want.USD) > want.USD*0.01 {
				t.Errorf("%s, max %d: estimate = %+v, want chat's %+v", name, max, got, want)
			}
		}
	}
}

// Without strict admission a call holds at most the gateway's default output,
// whatever limit it names; strict admission counts the limit itself.
func TestOrgAdmissionEstimatorCapsTheOutput(t *testing.T) {
	listed, _ := modeldb.New(modeldb.BundledModels, nil).Get("gpt-4o")
	perToken := listed.Pricing.OutputPerToken
	for _, tc := range []struct {
		name       string
		max, n     int // 0: not in the request
		full       bool
		reserve    int
		wantOutput int
	}{
		{"a low limit", 100, 0, false, 4096, 100},
		{"a high limit", 16000, 0, false, 4096, 4096},
		{"no limit", 0, 0, false, 4096, 4096},
		{"several answers", 16000, 3, false, 4096, 3 * 4096},
		{"strict, a high limit", 16000, 0, true, 4096, 16000},
		{"strict, no limit", 0, 0, true, 4096, 16384},
		{"no default set", 16000, 0, false, 0, 4096},
		{"strict, no limit and no default set", 0, 0, true, 0, 16384}, // the model's own, as a credit hold counts
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := estimateRC("gpt-4o", "openai", models.BillingModeBYOK, "chat")
			rc.Request.MaxTokens = nil
			if tc.max > 0 {
				rc.Request.MaxCompletionTokens = &tc.max
			}
			if tc.n > 0 {
				rc.Request.N = &tc.n
			}
			got := realEstimatorReserving(nil, tc.reserve)(context.Background(), rc, budgetplugin.Attempt{Provider: "openai", FullOutput: tc.full})
			if out := got.USD / perToken; math.Abs(out-float64(tc.wantOutput)) > 10 {
				t.Errorf("held for %.0f output tokens, want %d", out, tc.wantOutput)
			}
			if tc.max > 0 && *rc.Request.MaxCompletionTokens != tc.max {
				t.Errorf("the request's own limit was changed to %d", *rc.Request.MaxCompletionTokens)
			}
		})
	}
}

// A model whose output limit nobody states still holds some output, whatever
// the node reserves by default.
func TestOrgAdmissionEstimatorOfAModelWithAnUnknownOutputLimit(t *testing.T) {
	org := &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"house-model": {InputPerMTok: 100, OutputPerMTok: 100}}}}
	for _, full := range []bool{false, true} {
		rc := estimateRC("house-model", "house", models.BillingModeBYOK, "chat")
		rc.Request.MaxTokens = nil
		got := realEstimatorReserving(org, 0)(context.Background(), rc, budgetplugin.Attempt{Provider: "house", FullOutput: full})
		if out := got.USD / 100e-6; got.State != budgetplugin.Estimated || math.Abs(out-4096) > 10 {
			t.Errorf("full output %v: estimate = %+v, held for %.0f tokens, want 4096", full, got, out)
		}
	}
}

// A prompt past the length where a model's rates go up is held at the higher
// ones, as it is charged.
func TestOrgAdmissionEstimatorUsesTheRatesOfALongPrompt(t *testing.T) {
	const model = "gemini-3.1-pro-preview" // dearer above 200,000 prompt tokens
	db := modeldb.New(modeldb.BundledModels, nil)
	call := func(words int) *models.RequestContext {
		rc := estimateRC(model, "gemini", models.BillingModeBYOK, "chat")
		content, _ := json.Marshal(strings.Repeat("word", words)) // a token each
		rc.Request.Messages = []models.Message{{Role: "user", Content: content}}
		return rc
	}
	for _, tokens := range []int{1000, 150_000, 300_000} {
		want, ok := db.CalculateProviderCostAt(model, "gemini", "", tokens, 1000, modeldb.CostOptions{}, modeldb.Now())
		if got := realEstimator(nil)(call(tokens)); !ok || math.Abs(got.USD-want) > want*0.01 {
			t.Errorf("%d prompt tokens: estimate = %+v, want the $%.4f it is charged", tokens, got, want)
		} else if got.LongPrompt != (tokens > 200_000) {
			t.Errorf("%d prompt tokens: LongPrompt = %t", tokens, got.LongPrompt)
		}
	}
	several := 3
	rc := call(300_000)
	rc.Request.N = &several
	want, _ := db.CalculateProviderCostAt(model, "gemini", "", 300_000, 3*1000, modeldb.CostOptions{}, modeldb.Now())
	if got := realEstimator(nil)(rc); math.Abs(got.USD-want) > want*0.01 {
		t.Errorf("three answers: estimate = $%.4f, want the $%.4f they are charged", got.USD, want)
	}
	short, long := realEstimator(nil)(call(150_000)).USD, realEstimator(nil)(call(300_000)).USD
	if long < 3*short {
		t.Errorf("twice the prompt is held at $%.4f after $%.4f: the higher rates are not used", long, short)
	}
}

// A file in the body counts as the tokens it is read as, not as its bytes.
func TestOrgAdmissionEstimatorCountsMediaByTheTokenizersRule(t *testing.T) {
	const model = "claude-sonnet-4-5"
	data := strings.Repeat("QUJD", 5<<20/4)
	messages := func(part string) *models.RequestContext {
		return nativeRC(model, "anthropic", "anthropic_messages", toolview.Anthropic([]byte(
			`{"model":"`+model+`","max_tokens":1000,"messages":[{"role":"user","content":[`+part+`]}]}`)))
	}
	estimate := realEstimator(nil)
	text := estimate(messages(`{"type":"text","text":"hi"}`))
	image := estimate(messages(`{"type":"image","source":{"type":"base64","media_type":"image/png","data":"` + data + `"}}`))
	pdf := estimate(messages(`{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"` + data + `"}}`))
	if image.State != budgetplugin.Estimated || image.USD <= text.USD || image.USD >= 0.25 {
		t.Errorf("a 5 MB image is estimated at %+v, want above %v and below $0.25", image, text.USD)
	}
	if pdf.State != budgetplugin.Estimated || pdf.USD <= image.USD || pdf.USD >= 1 {
		t.Errorf("a 5 MB document is estimated at %+v, want above %v and below $1", pdf, image.USD)
	}
}

func TestOrgAdmissionEstimatorOfTheOtherEndpoints(t *testing.T) {
	estimate := realEstimator(nil)
	embedding := func(input string) *models.RequestContext {
		req := &models.EmbeddingRequest{Model: "text-embedding-3-small", Input: json.RawMessage(input)}
		rc := nativeRC(req.Model, "openai", "embedding", requestview.Embedding(req))
		rc.EmbeddingRequest = req
		return rc
	}
	db := modeldb.New(modeldb.BundledModels, nil)
	listed, _ := db.Get("text-embedding-3-small")
	ids := "[" + strings.TrimSuffix(strings.Repeat("9906,", 1000), ",") + "]"
	for name, input := range map[string]string{"token ids": ids, "lists of token ids": "[" + ids + "]"} {
		got := estimate(embedding(input))
		if tokens := got.USD / listed.Pricing.InputPerToken; got.State != budgetplugin.Estimated || math.Abs(tokens-1000) > 60 {
			t.Errorf("%s: %+v, %.0f tokens; want 1000", name, got, tokens)
		}
	}
	if got := estimate(embedding(`"` + strings.Repeat("word ", 1000) + `"`)); got.State != budgetplugin.Estimated || got.USD <= 0 {
		t.Errorf("text input: %+v, want a cost", got)
	}

	count := nativeRC("claude-sonnet-4-5", "anthropic", "anthropic_count_tokens", requestview.AnthropicCountTokens([]byte(`{}`)))
	if got := estimate(count); got.State != budgetplugin.Estimated || got.USD != 0 {
		t.Errorf("counting tokens: %+v, want $0", got)
	}

	image := nativeRC("dall-e-3", "openai", "image", nil)
	image.ImageRequest = &models.ImageRequest{Model: "dall-e-3", Size: "1024x1024", Quality: "standard"}
	if got := estimate(image); got.State != budgetplugin.Estimated || math.Abs(got.USD-0.04) > 0.0001 {
		t.Errorf("one image: %+v, want $0.04", got)
	}
}

// A model the price list lacks: the second list's price is held, and a call
// whose cost only its answer states is not taken for one with no price.
func TestOrgAdmissionEstimatorAfterAMissInThePriceList(t *testing.T) {
	bundled := modeldb.New(modeldb.BundledModels, nil)
	in, out := 1e-6, 2e-6
	second := modeldb.New(nil, map[string]modeldb.ModelOverride{
		"acme/listed-second": {Provider: "acme", Mode: "chat", Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}},
	})
	getDB := func() *modeldb.ModelDB { return bundled }
	cost := costplugin.New(true, getDB, tenant.NewStore(), nil)
	cost.SetFallbackModelDB(func() *modeldb.ModelDB { return second })
	cost.SetStatedCostProviders(func(rc *models.RequestContext) bool { return rc.Provider == "acme" })
	estimate := orgAdmissionEstimator(server.ModelDBPriceLookup(getDB), cost.AdmissionPrice, nil, 0, 4096)
	for _, tc := range []struct {
		model, provider string
		want            budgetplugin.EstimateState
		atLeast         float64
	}{
		{"listed-second", "acme", budgetplugin.Estimated, 1000 * out}, // max_tokens is 1,000
		{"nobody-lists-this", "acme", budgetplugin.Unpriced, 0},       // may state a cost
	} {
		got := estimate(context.Background(), estimateRC(tc.model, tc.provider, models.BillingModeBYOK, "chat"), budgetplugin.Attempt{Provider: tc.provider})
		if got.State != tc.want || got.USD < tc.atLeast || got.USD > tc.atLeast*1.1 {
			t.Errorf("%s on %s: estimate = %+v, want state %d and about $%v", tc.model, tc.provider, got, tc.want, tc.atLeast)
		}
	}
}

// Many calls at once to a model that nobody lists do not pass a hard budget:
// each is held at the dearest call so far.
func TestCallsWithNoPriceDoNotPassAHardBudgetTogether(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	cost := costplugin.New(true, getDB, tenant.NewStore(), nil)
	cost.SetStatedCostProviders(func(*models.RequestContext) bool { return true })
	p := burstPlugin(1, false)
	p.SetAdmissionEstimator(orgAdmissionEstimator(server.ModelDBPriceLookup(getDB), cost.AdmissionPrice, nil, 0, 4096))

	paid := func() *models.RequestContext { return estimateRC("gpt-4o", "openai", models.BillingModeBYOK, "chat") } // $0.01
	spent := paid()
	spent.Metadata["auth_key_id"], spent.Metadata["cost"] = burstKey, "0.985"
	spent.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1, CompletionTokens: 1}}
	p.ProcessResponse(context.Background(), spent)

	inHouse := func() *models.RequestContext {
		return estimateRC("nobody-lists-this", "acme", models.BillingModeBYOK, "chat")
	}
	if got := burst(t, p, 200, inHouse); got != 1 {
		t.Errorf("admitted %d of 200 calls with no price, want the one that runs alone", got)
	}
	if got := burst(t, p, 1, paid); got != 0 {
		t.Error("a paid call had room beside one that holds more than is left")
	}
}

// The same call holds the whole of a budget that nothing was booked in before,
// and is booked at the cost that its answer states.
func TestAStatedCostIsBookedAndNotTheHold(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	cost := costplugin.New(true, getDB, tenant.NewStore(), nil)
	cost.SetStatedCostProviders(func(*models.RequestContext) bool { return true })
	p := burstPlugin(0.505, false)
	p.SetAdmissionEstimator(orgAdmissionEstimator(server.ModelDBPriceLookup(getDB), cost.AdmissionPrice, nil, 0, 4096))
	paid := func() *models.RequestContext { return estimateRC("gpt-4o", "openai", models.BillingModeBYOK, "chat") } // $0.01

	stated := estimateRC("nobody-lists-this", "acme", models.BillingModeBYOK, "chat")
	if got := burst(t, p, 1, func() *models.RequestContext { return stated }); got != 1 {
		t.Fatal("the call was refused")
	}
	if got := burst(t, p, 1, paid); got != 0 {
		t.Error("another call had room beside one whose cost nobody knows")
	}
	var usage models.Usage
	if err := json.Unmarshal([]byte(`{"prompt_tokens":1000,"completion_tokens":100,"cost":0.6}`), &usage); err != nil {
		t.Fatal(err)
	}
	stated.Response = &models.ChatCompletionResponse{Usage: &usage}
	cost.ProcessResponse(context.Background(), stated)
	p.ProcessResponse(context.Background(), stated)
	if got := burst(t, p, 1, paid); stated.Metadata["cost"] != "0.600000" || got != 0 {
		t.Errorf("recorded $%s and then admitted %d calls, want $0.600000 and 0", stated.Metadata["cost"], got)
	}
}

// The answer holds no content that the gateway can read, so the model's price
// per output image stays open and the call, which had a token price before it
// was sent, is recorded with no cost. A budget counts it at the estimate, and
// closes.
func TestAListedModelRecordedWithNoCostClosesTheBudget(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	cost := costplugin.New(true, getDB, tenant.NewStore(), nil)
	p := burstPlugin(0.02, false) // less than two calls of 1,000 output tokens at $12 a million
	p.SetAdmissionEstimator(orgAdmissionEstimator(server.ModelDBPriceLookup(getDB), cost.AdmissionPrice, nil, 0, 4096))
	call := func() *models.RequestContext {
		return estimateRC("gemini-3.1-pro-preview", "vertex_ai", models.BillingModeBYOK, "chat")
	}
	served := 0
	for range 10 {
		rc := call()
		if burst(t, p, 1, func() *models.RequestContext { return rc }) == 0 {
			break
		}
		served++
		rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50}}
		cost.ProcessResponse(context.Background(), rc)
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != "" || rc.Metadata["cost_source"] != string(models.CostSourceUnpriced) {
			t.Fatalf("recorded with cost %q, source %q; this test needs a call recorded with none", rc.Metadata["cost"], rc.Metadata["cost_source"])
		}
	}
	if served != 2 {
		t.Errorf("served %d of 10 calls one after another, want 2", served)
	}
}

// A strict budget counts a credit call with no output limit at the model's
// full output limit, not the 4,096 reserve default. Neither the larger limit
// that the credits plugin sends nor the org's default_max_tokens_estimate
// changes that count.
func TestStrictBudgetCountsACreditCallWithoutALimitAtModelMax(t *testing.T) {
	const model = "gpt-4o"
	modelMax, small, large := 16384, 2000, 100_000
	strict := budgetplugin.Attempt{Provider: "openai", Model: model, FullOutput: true}
	stated := estimateRC(model, "openai", models.BillingModeManaged, "chat")
	stated.Request.MaxTokens = &modelMax
	want := realEstimatorReserving(nil, 4096)(context.Background(), stated, strict)
	for name, org := range map[string]*tenant.OrgConfig{
		"no estimate of its own": nil,
		"a smaller estimate":     {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DefaultMaxTokensEstimate: &small}},
		"a larger estimate":      {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DefaultMaxTokensEstimate: &large}},
	} {
		rc := estimateRC(model, "openai", models.BillingModeManaged, "chat")
		rc.Request.MaxTokens = nil
		rc.Billing.OutputLimit = 65_536
		if got := realEstimatorReserving(org, 4096)(context.Background(), rc, strict); got != want || got.USD <= 0 {
			t.Errorf("%s: %+v, want %+v as for max_tokens %d", name, got, want, modelMax)
		}
	}
}

// Under strict admission, a call that omits max_tokens is refused when the
// model's full output could exceed the remaining budget, even when 4,096
// output tokens would still fit.
func TestStrictBudgetRefusesUnlimitedCallExceedingRemainingBudget(t *testing.T) {
	const model = "gpt-4o"
	listed, _ := modeldb.New(modeldb.BundledModels, nil).Get(model)
	// Budget between 4,096 output tokens and the model's full 16,384 output.
	limit := 8000 * listed.Pricing.OutputPerToken
	p := burstPlugin(limit, true)
	p.SetAdmissionEstimator(realEstimatorReserving(nil, 4096))

	rc := estimateRC(model, "openai", models.BillingModeBYOK, "chat")
	rc.Request.MaxTokens = nil
	rc.Metadata[tenant.MetadataKeyOrgID] = "org"
	rc.Metadata["auth_key_id"] = burstKey
	if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
		t.Fatalf("expected refusal for unlimited %s call under $%.4f strict budget", model, limit)
	}
}

// A strict budget counts a prompt of numbers and code by the count for such text,
// for a new call and for a fallback. Another budget counts about four characters
// to a token, whatever the text is.
func TestAStrictBudgetCountsDenseTextAsSuch(t *testing.T) {
	const model, cheap = "gpt-4o", "gpt-4o-mini"
	db := modeldb.New(modeldb.BundledModels, nil)
	listed, _ := db.Get(model)
	text := strings.Repeat("9f3a07c4e1b85d26", 25_000)
	limit := 1.7 * float64(len(text)/4) * listed.Pricing.InputPerToken
	call := func(model, text string) *models.RequestContext {
		rc := estimateRC(model, "openai", models.BillingModeBYOK, "chat")
		content, _ := json.Marshal(text)
		rc.Request.Messages = []models.Message{{Role: "user", Content: content}}
		rc.Metadata["auth_key_id"], rc.Metadata["auth_key_name"] = burstKey, "ci"
		return rc
	}
	refused := func(p *budgetplugin.Plugin, rc *models.RequestContext) bool {
		return p.ProcessRequest(context.Background(), rc).Error != nil
	}
	prose := strings.Repeat("some plain words ", len(text)/17)
	for _, tc := range []struct {
		name, text   string
		strict, want bool
	}{
		{"strict", text, true, true},
		{"strict, prose of the same size", prose, true, false},
		{"not strict", text, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := refused(burstPlugin(limit, tc.strict), call(model, tc.text)); got != tc.want {
				t.Errorf("a new call: refused = %t, want %t", got, tc.want)
			}
			p := burstPlugin(limit, tc.strict)
			rc := call(cheap, tc.text)
			if refused(p, rc) {
				t.Fatalf("the call to %s was refused", cheap)
			}
			rc.RoutedModel = model
			if got := p.HoldAttempt(context.Background(), rc, models.AttemptModelFallback, "openai", model) != nil; got != tc.want {
				t.Errorf("its fallback: refused = %t, want %t", got, tc.want)
			}
		})
	}
	t.Run("a budget in the config file", func(t *testing.T) {
		p := budgetplugin.New(budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{"ci": {Limit: limit}}}),
			budgetplugin.NewPricingLookup(nil), true, tenant.NewStore())
		p.SetAdmissionEstimator(realEstimatorReserving(nil, 4096))
		if refused(p, call(model, text)) {
			t.Error("the call was refused, want it counted as any text of its size")
		}
	})
}

// Future AGI credits charge nothing for a call recorded with no cost, so a
// budget counts nothing for it and stays open.
func TestACallOnCreditsRecordedWithNoCostAddsNothingToTheBudget(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	prices := server.ModelDBPriceLookup(getDB)
	cost := costplugin.New(true, getDB, tenant.NewStore(), nil)
	cost.SetPricer(costplugin.NewPricer(getDB, func() models.PriceLookup { return prices }))
	p := burstPlugin(0.02, false) // less than two calls of 1,000 output tokens at $15 a million
	held := false
	estimate := orgAdmissionEstimator(prices, cost.AdmissionPrice, nil, 0, 4096)
	p.SetAdmissionEstimator(func(ctx context.Context, rc *models.RequestContext, a budgetplugin.Attempt) budgetplugin.CallEstimate {
		e := estimate(ctx, rc, a)
		held = held || e.State == budgetplugin.Estimated && e.USD > 0.01
		return e
	})
	for i := range 10 {
		rc := estimateRC("xai/grok-vision-beta", "xai", models.BillingModeManaged, "chat")
		if burst(t, p, 1, func() *models.RequestContext { return rc }) == 0 {
			t.Fatalf("call %d was refused, want none", i+1)
		}
		rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50}}
		cost.ProcessResponse(context.Background(), rc)
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != "" || rc.Metadata["cost_source"] != string(models.CostSourceUnpriced) {
			t.Fatalf("recorded with cost %q, source %q; this test needs a call recorded with none", rc.Metadata["cost"], rc.Metadata["cost_source"])
		}
	}
	if !held {
		t.Error("no call had an estimate; this test needs one that a budget could count")
	}
}

// A listed price is one for a long prompt only when it goes up with the size of
// the prompt.
func TestLongTierIsOnlyAPriceThatRisesWithThePrompt(t *testing.T) {
	rate := func(above int) func(in, out int) (float64, bool) {
		return func(in, out int) (float64, bool) {
			usd := float64(in)*2e-6 + float64(out)*1e-5
			if in > above {
				usd *= 2
			}
			return usd, true
		}
	}
	const in, out = 300_000, 1000
	for _, tc := range []struct {
		above int
		want  bool
	}{{200_000, true}, {in, false}} {
		tiered := rate(tc.above)
		usd, _ := tiered(in, out)
		if got := longTier(tiered, in, out, usd); got != tc.want {
			t.Errorf("dearer above %d tokens: long = %t, want %t", tc.above, got, tc.want)
		}
	}
}

// Under strict admission, a request that only references external or stored
// content (previous_response_id, file_id, video_url, fileUri) reserves for the
// model's input context instead of pricing the referenced input near zero.
func TestStrictBudgetAccountsForReferencedContent(t *testing.T) {
	const model = "gpt-4o"
	db := modeldb.New(modeldb.BundledModels, nil)
	listed, _ := db.Get(model)
	maxIn, _, _ := db.GetLimits(model)
	if maxIn <= 0 {
		t.Fatalf("expected positive input limit for %s", model)
	}
	est := realEstimatorReserving(nil, 4096)
	strict := budgetplugin.Attempt{Provider: "openai", Model: model, FullOutput: true}
	relaxed := budgetplugin.Attempt{Provider: "openai", Model: model, FullOutput: false}

	plain := nativeRC(model, "openai", "responses", toolview.Responses([]byte(
		`{"model":"gpt-4o","max_output_tokens":100,"input":"continue"}`)))
	plainStrict := est(context.Background(), plain, strict)

	chatWithParts := func(parts string) *models.RequestContext {
		maxOut := 100
		rc := estimateRC(model, "openai", models.BillingModeBYOK, "chat")
		rc.Request.MaxTokens = &maxOut
		rc.Request.Messages = []models.Message{{Role: "user", Content: json.RawMessage(parts)}}
		return rc
	}

	minExpected := float64(maxIn) * listed.Pricing.InputPerToken * 0.95
	for _, tc := range []struct {
		name string
		rc   *models.RequestContext
	}{
		{
			name: "responses previous_response_id",
			rc: nativeRC(model, "openai", "responses", toolview.Responses([]byte(
				`{"model":"gpt-4o","previous_response_id":"resp_123","max_output_tokens":100,"input":"continue"}`))),
		},
		{
			name: "responses input_file file_id",
			rc: nativeRC(model, "openai", "responses", toolview.Responses([]byte(
				`{"model":"gpt-4o","max_output_tokens":100,"input":[{"role":"user","content":[{"type":"input_file","file_id":"file-123"},{"type":"input_text","text":"summarize"}]}]}`))),
		},
		{
			name: "chat file_id",
			rc:   chatWithParts(`[{"type":"file","file":{"file_id":"file-123"}},{"type":"text","text":"summarize"}]`),
		},
		{
			name: "chat video_url",
			rc:   chatWithParts(`[{"type":"video_url","video_url":{"url":"https://example.com/clip.mp4"}},{"type":"text","text":"describe"}]`),
		},
		{
			name: "gemini fileUri",
			rc: nativeRC(model, "openai", "genai_generate", toolview.Gemini([]byte(
				`{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"video/mp4","fileUri":"gs://bucket/clip.mp4"}},{"text":"summarize"}]}],"generationConfig":{"maxOutputTokens":100}}`), model, false)),
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gotStrict := est(context.Background(), tc.rc, strict)
			if gotStrict.State != budgetplugin.Estimated || gotStrict.USD < minExpected {
				t.Errorf("strict estimate = %+v, want >= $%.4f (plain was $%.4f)", gotStrict, minExpected, plainStrict.USD)
			}
			gotRelaxed := est(context.Background(), tc.rc, relaxed)
			if gotRelaxed.State != budgetplugin.Estimated || gotRelaxed.USD >= minExpected {
				t.Errorf("non-strict estimate = %+v, should not inflate to model max input ($%.4f)", gotRelaxed, minExpected)
			}
		})
	}

	// Strict budget rejects a previous_response_id call that exceeds the remaining
	// budget even when a plain short text call fits.
	limit := plainStrict.USD * 5
	if limit >= minExpected {
		t.Fatalf("test budget $%.4f must stay below referenced estimate $%.4f", limit, minExpected)
	}
	p := burstPlugin(limit, true)
	p.SetAdmissionEstimator(est)

	refCall := nativeRC(model, "openai", "responses", toolview.Responses([]byte(
		`{"model":"gpt-4o","previous_response_id":"resp_123","max_output_tokens":100,"input":"continue"}`)))
	refCall.Metadata[tenant.MetadataKeyOrgID] = "org"
	refCall.Metadata["auth_key_id"] = burstKey
	if res := p.ProcessRequest(context.Background(), refCall); res.Error == nil {
		t.Fatalf("expected refusal for previous_response_id call under $%.4f strict budget", limit)
	}
}

// When a model's input limit is unknown, strict admission still applies a
// non-zero fallback floor for referenced-only content.
func TestStrictBudgetReferencedContentUnknownInputLimitUsesFallbackFloor(t *testing.T) {
	org := &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"house-model": {InputPerMTok: 10, OutputPerMTok: 10}}}}
	maxOut := 100
	rc := estimateRC("house-model", "house", models.BillingModeBYOK, "chat")
	rc.Request.MaxTokens = &maxOut
	rc.Request.Messages = []models.Message{{
		Role:    "user",
		Content: json.RawMessage(`[{"type":"file","file":{"file_id":"file-xyz"}},{"type":"text","text":"ok"}]`),
	}}
	got := realEstimatorReserving(org, 4096)(context.Background(), rc, budgetplugin.Attempt{Provider: "house", Model: "house-model", FullOutput: true})
	minExpected := float64(referencedContentFallbackTokens) * 10e-6 * 0.95
	if got.State != budgetplugin.Estimated || got.USD < minExpected {
		t.Errorf("strict estimate = %+v, want >= $%.4f", got, minExpected)
	}
}
