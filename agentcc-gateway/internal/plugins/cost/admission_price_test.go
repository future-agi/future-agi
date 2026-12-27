package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A budget holds a call at AdmissionPrice and books it at what FinalizeRequest
// records. The two must name the same price for the same call, or the held and
// the spent amounts drift apart: here the cost computed from the price read
// before the call is the cost recorded after it.
func TestAdmissionPriceIsThePriceRecordedAfterTheCall(t *testing.T) {
	const in, out = 1000, 500
	custom := func(model string, perMTok float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{model: {InputPerMTok: perMTok, OutputPerMTok: perMTok}}}}
	}
	off := custom("gpt-4o-mini", 100)
	off.CostTracking.Enabled = false
	rate := 4e-6
	override := &tenant.OrgConfig{ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
		"gpt-4o-mini": {Pricing: &tenant.PricingOverrideOrg{InputPerToken: &rate}}, // the output price stays the catalogue's
	}}}
	for _, tc := range []struct {
		name, provider, model string
		org                   *tenant.OrgConfig
		asked                 string // the model asked for, when a route sent model in its place
		failed                string // the model asked for, when model served as its fallback
		unpriced, free        bool
	}{
		{name: "catalogue", provider: "openai", model: "gpt-4o-mini"},
		{name: "custom price", provider: "openai", model: "gpt-4o-mini", org: custom("gpt-4o-mini", 100)},
		{name: "custom price on a model the catalogue misses", provider: "acme", model: "in-house", org: custom("in-house", 100)},
		{name: "custom price keyed by provider and model", provider: "openai", model: "gpt-4o-mini", org: custom("openai/gpt-4o-mini", 100)},
		{name: "custom price with cost tracking off", provider: "openai", model: "gpt-4o-mini", org: off},
		{name: "override", provider: "openai", model: "gpt-4o-mini", org: override},
		{name: "listed at $0", provider: "ollama", model: "ollama/llama3", free: true},
		{name: "custom price of $0", provider: "openai", model: "gpt-4o-mini", org: custom("gpt-4o-mini", 0), free: true},
		{name: "a Claude name with a dot", provider: "anthropic", model: "claude-sonnet-4.5"},
		{name: "a Bedrock inference profile with a dot", provider: "bedrock", model: "us.anthropic.claude-opus-4.5-20251101-v1:0"},
		{name: "another vendor's model", provider: "openrouter", model: "cerebras/zai-glm-4.6"},
		{name: "fallback to another vendor's model", provider: "openrouter", model: "cerebras/zai-glm-4.6", failed: "gpt-4o"},
		{name: "a model that the list has for its own vendor alone", provider: "azure", model: "grok-4.7"},
		{name: "a dotted Claude name on another vendor", provider: "azure", model: "claude-sonnet-4.5"},
		{name: "no price", provider: "acme", model: "in-house", unpriced: true},
		{name: "routed to a model with no price", provider: "acme", model: "deployment-7", asked: "gpt-4o-mini"},
		{name: "routed to a listed model, custom price on the one asked for", provider: "openai", model: "gpt-4o-mini", asked: "fast", org: custom("fast", 100)},
		{name: "fallback to a listed model", provider: "openai", model: "gpt-4o-mini", failed: "gpt-4o"},
		{name: "fallback from a model with a custom price", provider: "openai", model: "gpt-4o-mini", failed: "gpt-4o", org: custom("gpt-4o", 100)},
		{name: "fallback to a model with a custom price", provider: "openai", model: "gpt-4o-mini", failed: "gpt-4o", org: custom("gpt-4o-mini", 100)},
		{name: "fallback to a model with no price", provider: "acme", model: "in-house", failed: "gpt-4o", unpriced: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := modeldb.New(modeldb.BundledModels, nil)
			store := tenant.NewStore()
			if tc.org != nil {
				store.Set("org-1", tc.org)
			}
			p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
			call := func(asked string) *models.RequestContext {
				rc := newRC(asked, in, out)
				rc.Provider, rc.EndpointType = tc.provider, "chat"
				rc.Request = &models.ChatCompletionRequest{Model: asked}
				rc.Metadata["billing_mode"] = models.BillingModeBYOK
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
				return rc
			}

			asked := tc.asked
			if asked == "" {
				asked = tc.model
			}
			kind, after := models.AttemptPrimary, call(asked)
			if tc.failed != "" {
				kind, after = models.AttemptModelFallback, call(tc.failed)
			}
			before := call(after.Model)
			before.Response = nil
			price := p.AdmissionPrice(before, kind, tc.provider, tc.model)
			card, want := price.Card, PerToken
			if tc.unpriced {
				want = NoPrice
			}
			if price.Basis != want || card.ExplicitFree != tc.free {
				t.Fatalf("before the call: basis = %v, free = %v; want %v, %v", price.Basis, card.ExplicitFree, want, tc.free)
			}

			if tc.failed != "" {
				after.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: tc.provider, Model: tc.failed,
					CredentialType: models.CredentialBYOK, Outcome: models.OutcomeError})
			}
			after.ResolvedModel = tc.model
			after.AddAttempt(models.Attempt{Kind: kind, Provider: tc.provider, Model: tc.model,
				CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
			p.ProcessResponse(context.Background(), after)

			if got := after.Metadata["cost_source"] == string(models.CostSourceUnpriced); got != tc.unpriced {
				t.Fatalf("after the call: cost_source = %q, want unpriced = %v", after.Metadata["cost_source"], tc.unpriced)
			}
			got, usd := after.Metadata["cost"], fmt.Sprintf("%.6f", in*card.Prompt+out*card.Completion)
			if got == "" {
				got = "0.000000" // a free or unpriced call records no amount
			}
			if got != usd {
				t.Errorf("recorded $%s, want $%s from the price read before the call", got, usd)
			}
		})
	}
}

// The same for an endpoint charged by its own unit, whose number is in the
// request; where only the answer has it, the price is known to exist.
func TestAdmissionPriceOfUnitPricedCalls(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	n := 3
	for _, tc := range []struct {
		endpoint, provider, model string
		asked                     string
		set                       func(rc *models.RequestContext)
		answer                    func(rc *models.RequestContext)
		want                      PriceBasis
	}{
		{endpoint: "image", provider: "openai", model: "dall-e-3", want: WholeCall,
			set: func(rc *models.RequestContext) {
				rc.ImageRequest = &models.ImageRequest{Model: "dall-e-3", N: &n, Size: "1024x1024", Quality: "standard"}
			},
			answer: func(rc *models.RequestContext) {
				rc.ImageResponse = &models.ImageResponse{Data: make([]models.ImageData, n)}
			}},
		{endpoint: "image", provider: "openai", model: "deployment-7", asked: "dall-e-3", want: WholeCall,
			set:    func(rc *models.RequestContext) { rc.ImageRequest = &models.ImageRequest{Size: "1024x1024"} },
			answer: func(rc *models.RequestContext) { rc.ImageResponse = &models.ImageResponse{} }},
		{endpoint: "speech", provider: "openai", model: "tts-1", want: WholeCall,
			set:    func(rc *models.RequestContext) { rc.SpeechRequest = &models.SpeechRequest{Input: "héllo there"} },
			answer: func(rc *models.RequestContext) { rc.Metadata["input_characters"] = "11" }},
		{endpoint: "speech", provider: "openai", model: "tts-1", want: WholeCall,
			set: func(rc *models.RequestContext) {
				rc.SpeechRequest = &models.SpeechRequest{Input: "héllo there", Options: models.MediaOptions{"instructions": json.RawMessage(`"slöwly"`)}}
			},
			answer: func(rc *models.RequestContext) { rc.Metadata["input_characters"] = "17" }},
		{endpoint: "speech_relay", provider: "openai", model: "tts-1", want: AfterTheCall},
		{endpoint: "transcription", provider: "openai", model: "whisper-1", want: AfterTheCall},
		{endpoint: "image", provider: "acme", model: "in-house", want: NoPrice},
		{endpoint: "speech", provider: "acme", model: "in-house", want: NoPrice},
		{endpoint: "transcription", provider: "acme", model: "in-house", want: NoPrice},
		{endpoint: "rerank", provider: "acme", model: "in-house", want: NoPrice},
		{endpoint: "ocr", provider: "acme", model: "in-house", want: NoPrice},
		{endpoint: "ocr", provider: "mistral", model: "mistral-ocr-latest", want: AfterTheCall},
	} {
		t.Run(tc.endpoint+" "+tc.model, func(t *testing.T) {
			p := New(true, func() *modeldb.ModelDB { return db }, tenant.NewStore(), nil)
			rc := models.AcquireRequestContext()
			rc.EndpointType, rc.Provider, rc.Model = tc.endpoint, tc.provider, tc.model
			if tc.asked != "" {
				rc.Model = tc.asked
			}
			if tc.set != nil {
				tc.set(rc)
			}
			price := p.AdmissionPrice(rc, models.AttemptPrimary, tc.provider, tc.model)
			if price.Basis != tc.want {
				t.Fatalf("basis = %v, want %v", price.Basis, tc.want)
			}
			if tc.want != WholeCall {
				return
			}
			tc.answer(rc)
			rc.ResolvedModel = tc.model
			p.ProcessResponse(context.Background(), rc)
			if got, want := rc.Metadata["cost"], fmt.Sprintf("%.6f", price.USD); got != want || price.USD <= 0 {
				t.Errorf("recorded $%s, want $%s from the price read before the call", got, want)
			}
		})
	}
}

// A model the catalogue misses has a price when a trusted vendor states the
// cost of each call in its answer.
func TestAdmissionPriceWithAVendorsStatedCost(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, tenant.NewStore(), nil)
	p.SetReportedCostVendors(func(rc *models.RequestContext) string {
		if rc.Provider == "openrouter" {
			return "openrouter"
		}
		return ""
	})
	for _, tc := range []struct {
		endpoint, provider, model string
		want                      PriceBasis
	}{
		{"chat", "openrouter", "acme/new-model", AfterTheCall},
		{"chat", "openrouter", "openai/gpt-4o-mini", PerToken},
		{"chat", "acme", "new-model", NoPrice},
		{"embedding", "openrouter", "acme/new-model", NoPrice}, // its answer states no cost the gateway reads
	} {
		rc := newRC("asked", 0, 0)
		rc.EndpointType, rc.Provider = tc.endpoint, "acme" // the hop's provider counts, not the request's
		if got := p.AdmissionPrice(rc, models.AttemptModelFallback, tc.provider, tc.model).Basis; got != tc.want {
			t.Errorf("%s %s/%s: basis = %v, want %v", tc.endpoint, tc.provider, tc.model, got, tc.want)
		}
	}
}

// A call whose price the first list lacks is held at the price the second list
// books it at. Where that list has none either, only a trusted vendor's call
// has a price that its answer tells.
func TestAdmissionPriceAfterAMissInThePriceList(t *testing.T) {
	zero := 0.0
	unusable := map[string]modeldb.ModelOverride{
		"acme/new-rerank": {Provider: "acme", Mode: "rerank", Pricing: &modeldb.PricingOverride{InputPerQuery: &zero}},
	}
	for _, tc := range []struct {
		name, endpoint, provider, model string
		in, out                         int
		overrides                       map[string]modeldb.ModelOverride
		change                          func(*Plugin, *models.RequestContext)
		want                            PriceBasis
		cost                            string // recorded after the call, on an answer that states no cost
	}{
		{name: "the second list", model: "new-model", in: 1000, out: 100, want: PerToken, cost: "0.001200"},
		{name: "the second list, a long prompt", model: "new-model", in: 300_000, out: 1000, want: PerToken, cost: "1.205000"},
		{name: "the second list, a trusted vendor", provider: "openrouter", model: "acme/new-model", in: 1000, out: 100, want: PerToken, cost: "0.001200"},
		{name: "the second list states it is free", model: "free-model", in: 1000, out: 100, want: PerToken},
		{name: "the second list, an embedding", endpoint: "embedding", model: "new-embed", in: 1000, want: PerToken, cost: "0.000500"},
		{name: "the second list, a rerank", endpoint: "rerank", model: "new-rerank", want: WholeCall, cost: "0.002000"},
		{name: "a price of 0 the operator set is the first list's answer", endpoint: "rerank", model: "new-rerank", overrides: unusable, want: NoPrice},
		{name: "a first list price comes before the second's", provider: "openai", model: "gpt-4o", in: 1000, out: 100, want: PerToken, cost: "0.003500"},
		{name: "free in the first list, priced in the second", provider: "ollama", model: "llama3", in: 1000, out: 100, want: PerToken},
		{name: "a cost only a trusted vendor's answer states", provider: "openrouter", model: "nobody-lists-this", in: 1000, out: 100, want: AfterTheCall},
		{name: "a cost only another provider's answer states", model: "nobody-lists-this", in: 1000, out: 100, want: NoPrice},
		{name: "an endpoint whose answer states no cost", endpoint: "embedding", model: "nobody-lists-this", in: 1000, want: NoPrice},
		{name: "a prepaid key, the second list has a price", model: "new-model", in: 1000, out: 100, want: NoPrice, change: prepaid},
		{name: "a prepaid key, a provider that can state a cost", model: "nobody-lists-this", in: 1000, out: 100, want: NoPrice, change: prepaid},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := fallbackPlugin(nil, tc.overrides)
			if tc.provider == "" {
				tc.provider = "acme"
			}
			rc := newRC(tc.model, tc.in, tc.out)
			switch tc.endpoint {
			case "":
				tc.endpoint = "chat"
			case "embedding":
				rc = embeddingRC(tc.model, tc.provider, nil)
			case "rerank":
				rc = modalityRC("rerank", tc.model)
				rc.RerankResponse = &models.RerankResponse{}
			}
			rc.Provider, rc.EndpointType = tc.provider, tc.endpoint
			rc.Metadata["billing_mode"] = models.BillingModeBYOK
			if tc.change != nil {
				tc.change(p, rc)
			}

			price := p.AdmissionPrice(rc, models.AttemptPrimary, tc.provider, tc.model)
			if price.Basis != tc.want {
				t.Fatalf("basis = %v, want %v", price.Basis, tc.want)
			}
			held := price.USD
			if price.Basis == PerToken {
				held = float64(tc.in)*price.Card.Prompt + float64(tc.out)*price.Card.Completion
				if price.Tiered != nil {
					if usd, ok := price.Tiered(tc.in, tc.out); ok {
						held = usd
					}
				}
				if price.Card.ExplicitFree != (tc.cost == "") {
					t.Errorf("free = %v, want %v", price.Card.ExplicitFree, tc.cost == "")
				}
			}
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != tc.cost {
				t.Fatalf("recorded %q, want %q", rc.Metadata["cost"], tc.cost)
			}
			if tc.cost != "" && fmt.Sprintf("%.6f", held) != tc.cost {
				t.Errorf("held $%.6f before the call, recorded $%s after it", held, tc.cost)
			}
		})
	}
}

func prepaid(_ *Plugin, rc *models.RequestContext) {
	rc.Metadata["key_type"], rc.Metadata["auth_key_id"] = "managed", "key-1"
}

// The first model sent can be a fallback already: nothing serves the model
// asked for. It is held at its own price, as it is booked, and not at the
// price the org set for the model asked for.
func TestAdmissionPriceOfAFallbackSentFirst(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"asked-for": {InputPerMTok: 100, OutputPerMTok: 100}}}})
	p := fallbackPlugin(store, nil)
	rc := newRC("asked-for", 1000, 100)
	rc.Provider, rc.EndpointType, rc.ResolvedModel = "acme", "chat", "new-model"
	rc.Metadata["billing_mode"], rc.Metadata[tenant.MetadataKeyOrgID] = models.BillingModeBYOK, "org-1"
	rc.Metadata["fallback_model"] = "new-model"

	price := p.AdmissionPrice(rc, models.AttemptPrimary, "acme", "new-model")
	rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "acme", Model: "new-model",
		CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
	p.ProcessResponse(context.Background(), rc)
	held := fmt.Sprintf("%.6f", 1000*price.Card.Prompt+100*price.Card.Completion)
	if rc.Metadata["cost"] != "0.001200" || held != rc.Metadata["cost"] {
		t.Errorf("held $%s, recorded $%s, want $0.001200 for both", held, rc.Metadata["cost"])
	}
}

// Each chat model of the price list, under the names callers write and
// providers serve it under, is held at the amount it is recorded at.
// With a second price list, the names only that one has and the names both
// have, at different prices, are held at the recorded amount too.
func TestAdmissionPriceFindsEachPriceTheRecordFinds(t *testing.T) {
	// The first list has every other name. The second has them all, at three
	// times the price where the first has the name too. A bare name keeps its
	// price: one set for it would also go before a provider's own entry.
	first, dearer := map[string]*modeldb.ModelInfo{}, map[string]modeldb.ModelOverride{}
	for i, key := range slices.Sorted(maps.Keys(modeldb.BundledModels)) {
		if i%2 == 0 {
			m := modeldb.BundledModels[key]
			first[key] = m
			if !strings.Contains(key, "/") {
				continue
			}
			in, out := 3*m.Pricing.InputPerToken, 3*m.Pricing.OutputPerToken
			dearer[key] = modeldb.ModelOverride{Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}}
		}
	}
	secondDB := modeldb.New(modeldb.BundledModels, dearer)
	for name, list := range map[string]map[string]*modeldb.ModelInfo{"one list": modeldb.BundledModels, "two lists": first} {
		for _, tokens := range [][2]int{{1000, 100}, {300_000, 10_000}} { // the second at the rates of a long prompt
			t.Run(fmt.Sprintf("%s, %d tokens", name, tokens[0]), func(t *testing.T) {
				t.Parallel()
				db := modeldb.New(list, nil)
				p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
				if name == "two lists" {
					p.SetFallbackModelDB(func() *modeldb.ModelDB { return secondDB })
				}
				eachListedCall(t, p, tokens[0], tokens[1])
			})
		}
	}
}

// eachListedCall compares what p holds and records for a call of in and out
// tokens to each listed chat model.
func eachListedCall(t *testing.T, p *Plugin, in, out int) {
	t.Helper()
	dotted := regexp.MustCompile(`(claude-(?:[a-z]+-)?\d)-(\d)`)
	differ, heldOnly := 0, map[string]bool{}
	for key, m := range modeldb.BundledModels {
		if m.Mode != "chat" || (key == "gemini-2.0-flash-exp" && in > 128_000) { // listed at $0 past that length
			continue
		}
		bare := key[strings.IndexByte(key, '/')+1:]
		for _, sent := range [][2]string{
			{m.Provider, key}, {m.Provider, bare}, {m.Provider, dotted.ReplaceAllString(bare, "$1.$2")},
			{"acme", key}, {"openrouter", m.Provider + "/" + bare},
		} {
			rc := newRC(sent[1], in, out)
			rc.Provider, rc.EndpointType = sent[0], "chat"
			rc.Request = &models.ChatCompletionRequest{Model: sent[1], Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
			rc.Metadata["billing_mode"] = models.BillingModeBYOK
			price := p.AdmissionPrice(rc, models.AttemptPrimary, sent[0], sent[1])
			held := float64(in)*price.Card.Prompt + float64(out)*price.Card.Completion
			// The dearer of the two is held. A short call is compared at the
			// card alone: Tiered would hide a wrong card.
			if price.Tiered != nil && in > 100_000 {
				if usd, ok := price.Tiered(in, out); ok {
					held = max(held, usd)
				}
			}
			if price.Basis == PerToken && !price.Card.Billable() {
				t.Errorf("%s at %s: no estimate can be made from the card %+v", sent[1], sent[0], price.Card)
			}
			p.ProcessResponse(context.Background(), rc)

			recorded, _ := strconv.ParseFloat(rc.Metadata["cost"], 64) // none for a free call
			priced, booked := price.Basis != NoPrice, rc.Metadata["cost_source"] != string(models.CostSourceUnpriced)
			if priced && !booked {
				heldOnly[key] = true
				continue
			}
			if priced == booked && math.Abs(held-recorded) <= 1e-6 { // both are rounded to a micro-dollar
				continue
			}
			if differ++; differ <= 10 {
				t.Errorf("%s at %s: held at $%f (price found: %v), recorded at $%f (price found: %v)", sent[1], sent[0], held, priced, recorded, booked)
			}
		}
	}
	// Listed with a price per output image. The answers here hold only usage,
	// so the gateway cannot know that they have no image and records them as
	// unpriced; the calls are held at their token price.
	known := []string{
		"deep-research-pro-preview-12-2025", "gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools",
		"vertex_ai/deep-research-pro-preview-12-2025", "vertex_ai/gemini-3.1-pro-preview", "vertex_ai/gemini-3.1-pro-preview-customtools",
	}
	if got := slices.Sorted(maps.Keys(heldOnly)); !slices.Equal(got, known) {
		t.Errorf("held at a price and recorded with none: %v, want %v", got, known)
	}
	if differ > 10 {
		t.Errorf("%d calls differ in all", differ)
	}
}

// The org's own price for a model comes before a cost the answer states, for
// the hold and for the record: an org that wants such calls held sets one.
func TestAnOrgsOwnPriceComesBeforeAStatedCost(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"house-model": {InputPerMTok: 10, OutputPerMTok: 20}}}})
	for _, provider := range []string{"acme", "openrouter"} {
		p := fallbackPlugin(store, nil)
		rc := answeredRC(t, provider, "house-model", `{"prompt_tokens":1000,"completion_tokens":100,"cost":0.5}`)
		price := p.AdmissionPrice(rc, models.AttemptPrimary, provider, "house-model")
		p.ProcessResponse(context.Background(), rc)
		held := fmt.Sprintf("%.6f", 1000*price.Card.Prompt+100*price.Card.Completion)
		if rc.Metadata["cost"] != "0.012000" || held != rc.Metadata["cost"] {
			t.Errorf("%s: held $%s, recorded $%s, want $0.012000 for both", provider, held, rc.Metadata["cost"])
		}
	}
}

// The token price of an image model says little of what a call costs, so no
// estimate is made from it.
func TestAnImageModelOverChatHasNoEstimate(t *testing.T) {
	const model = "gemini-2.5-flash-image"
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	rc := newRC(model, 100, 50)
	rc.Provider, rc.EndpointType = "vertex_ai", "chat"
	price := p.AdmissionPrice(rc, models.AttemptPrimary, "vertex_ai", model)
	if price.Basis != PerToken || price.Card.Image <= 0 || price.Card.Billable() {
		t.Errorf("admission price = %+v, want a card with its image price", price)
	}
}

// A listed chat model with a price per image and price steps, which the price
// table does not have: a call for text is held and recorded without the price
// per image, also at the step. The steps of the listed card stay as they are.
func TestAnUnusedImagePriceIsLeftOutOfTheSteps(t *testing.T) {
	listed := models.PriceCard{Prompt: 2e-6, Completion: 10e-6, Image: 0.01, Source: models.PriceSourceCatalog,
		Steps: &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 200001, Card: models.PriceCard{Prompt: 4e-6, Completion: 20e-6, Image: 0.01}}}}}
	db := modeldb.New(map[string]*modeldb.ModelInfo{"vercel/acme/m": {Provider: "vercel", Mode: modeldb.ModeChat}, "acme/m": {Provider: "vercel", Mode: modeldb.ModeChat}}, nil)
	getDB := func() *modeldb.ModelDB { return db }
	p := New(true, getDB, nil, nil)
	p.SetPricer(NewPricer(getDB, func() models.PriceLookup {
		return func(string, string, string) (models.PriceCard, bool) { return listed, true }
	}))
	call := func() *models.RequestContext {
		rc := newRC("acme/m", 300000, 1000)
		rc.Provider, rc.EndpointType, rc.Metadata["billing_mode"] = "vercel", "chat", models.BillingModeBYOK
		rc.Request = &models.ChatCompletionRequest{Model: "acme/m"}
		return rc
	}
	price := p.AdmissionPrice(call(), models.AttemptPrimary, "vercel", "acme/m")
	if price.Basis != PerToken || !price.Card.Billable() || price.Card.At(300000, time.Now()).Prompt != 4e-6 {
		t.Errorf("held at %+v, want the text prices with the step", price)
	}
	rc := call()
	rc.Response.Choices = []models.Choice{{Message: models.Message{Role: "assistant", Content: []byte(`"hi"`)}}}
	rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "vercel", Model: "acme/m", CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
	p.ProcessResponse(context.Background(), rc)
	if rc.Metadata["cost"] != "1.220000" {
		t.Errorf("recorded %q from %s, want 1.220000", rc.Metadata["cost"], rc.Metadata["cost_source"])
	}
	if listed.Steps.List[0].Card.Image != 0.01 {
		t.Error("the shared steps were changed")
	}
}

// An organization's custom price on an access-group model alias applies to both
// the admission hold and the recorded cost when the real model has no custom
// price of its own, while a price on the real model still takes precedence and
// model-fallback hops do not inherit the primary alias's price.
func TestAccessGroupAliasCustomPriceAppliesToHoldAndRecord(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
		Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{
			"support-fast": {InputPerMTok: 10, OutputPerMTok: 20},
		},
	}})

	p := fallbackPlugin(store, nil)
	rc := answeredRC(t, "acme", "unlisted-house-model", `{"prompt_tokens":1000,"completion_tokens":100}`)
	rc.Metadata["model_alias"] = "support-fast"

	price := p.AdmissionPrice(rc, models.AttemptPrimary, "acme", "unlisted-house-model")
	if price.Basis != PerToken {
		t.Fatalf("admission basis = %v, want PerToken", price.Basis)
	}
	p.ProcessResponse(context.Background(), rc)

	held := fmt.Sprintf("%.6f", 1000*price.Card.Prompt+100*price.Card.Completion)
	if rc.Metadata["cost"] != "0.012000" || held != rc.Metadata["cost"] {
		t.Errorf("alias price: held $%s, recorded $%s, want $0.012000 for both", held, rc.Metadata["cost"])
	}
	if rc.Metadata["cost_source"] != string(models.CostSourceOrgCustom) {
		t.Errorf("cost_source = %q, want %q", rc.Metadata["cost_source"], models.CostSourceOrgCustom)
	}

	// A fallback hop down a model chain must not take the primary alias's price.
	fbPrice := p.AdmissionPrice(rc, models.AttemptModelFallback, "acme", "unlisted-fallback-model")
	if fbPrice.Basis != NoPrice {
		t.Errorf("model fallback hop basis = %v, want NoPrice", fbPrice.Basis)
	}

	// When both real model and alias have custom prices, the real model wins.
	store.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
		Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{
			"support-fast":         {InputPerMTok: 10, OutputPerMTok: 20},
			"unlisted-house-model": {InputPerMTok: 1, OutputPerMTok: 2},
		},
	}})
	rc2 := answeredRC(t, "acme", "unlisted-house-model", `{"prompt_tokens":1000,"completion_tokens":100}`)
	rc2.Metadata["model_alias"] = "support-fast"
	realPrice := p.AdmissionPrice(rc2, models.AttemptPrimary, "acme", "unlisted-house-model")
	p.ProcessResponse(context.Background(), rc2)
	realHeld := fmt.Sprintf("%.6f", 1000*realPrice.Card.Prompt+100*realPrice.Card.Completion)
	if rc2.Metadata["cost"] != "0.001200" || realHeld != rc2.Metadata["cost"] {
		t.Errorf("real model precedence: held $%s, recorded $%s, want $0.001200 for both", realHeld, rc2.Metadata["cost"])
	}
}
