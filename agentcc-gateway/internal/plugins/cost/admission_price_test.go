package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"testing"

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

// Each chat model of the price list, under the names callers write and
// providers serve it under, is held at the amount it is recorded at.
func TestAdmissionPriceFindsEachPriceTheRecordFinds(t *testing.T) {
	const in, out = 1000, 100
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	dotted := regexp.MustCompile(`(claude-(?:[a-z]+-)?\d)-(\d)`)
	// Listed with a price for an image they make, so a call for text is
	// recorded as unpriced; it is held at its token price.
	heldOnly := regexp.MustCompile(`(gemini-3\.1-pro-preview(-customtools)?|deep-research-pro-preview-12-2025)$`)
	differ := 0
	for key, m := range modeldb.BundledModels {
		if m.Mode != "chat" {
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
			held := in*price.Card.Prompt + out*price.Card.Completion
			if price.Tiered != nil {
				if usd, ok := price.Tiered(in, out); ok {
					held = usd
				}
			}
			p.ProcessResponse(context.Background(), rc)

			recorded, _ := strconv.ParseFloat(rc.Metadata["cost"], 64) // none for a free call
			priced, booked := price.Basis != NoPrice, rc.Metadata["cost_source"] != string(models.CostSourceUnpriced)
			if priced && !booked && heldOnly.MatchString(sent[1]) {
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
	if differ > 10 {
		t.Errorf("%d calls differ in all", differ)
	}
}
