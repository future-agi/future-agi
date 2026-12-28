package cost

import (
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"math/rand"
	"os"
	"slices"
	"sort"
	"strconv"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// What a call is charged is at most what a maximum counted for it before it was sent:
// for each model of the price list with a price for cache writes or a price step, at the
// listed price and at an organization's own, however its prompt is split between plain,
// read and written tokens. MAXIMUM_ROUNDS and MAXIMUM_SEED run more of it.
func TestNoChargeIsAboveWhatAMaximumCounted(t *testing.T) {
	number := func(name string, otherwise int) int {
		if n, err := strconv.Atoi(os.Getenv(name)); err == nil {
			return n
		}
		return otherwise
	}
	rounds, seed := number("MAXIMUM_ROUNDS", 6), number("MAXIMUM_SEED", 1)
	price := func(usd float64) *float64 { return &usd }
	const underAlias = "custom_pricing, under an access group's alias only"
	orgs := []struct {
		name string
		set  func(model string) *tenant.OrgConfig
	}{
		{"listed", func(string) *tenant.OrgConfig { return nil }},
		{"custom_pricing", func(model string) *tenant.OrgConfig {
			return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{model: {InputPerMTok: 3, OutputPerMTok: 7}}}}
		}},
		{"a free input", func(model string) *tenant.OrgConfig {
			return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{model: {OutputPerMTok: 7}}}}
		}},
		{underAlias, func(string) *tenant.OrgConfig {
			return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{"house-alias": {InputPerMTok: 3, OutputPerMTok: 7}}}}
		}},
		{"model_database", func(model string) *tenant.OrgConfig { return override(model, price(3e-6), price(7e-6)) }},
		{"model_database, the input", func(model string) *tenant.OrgConfig { return override(model, price(3e-6), nil) }},
		{"model_database, the output", func(model string) *tenant.OrgConfig { return override(model, nil, price(7e-6)) }},
	}
	r := rand.New(rand.NewSource(int64(seed)))
	checked, above := 0, 0
	for _, model := range slices.Sorted(maps.Keys(modeldb.BundledModels)) {
		info := modeldb.BundledModels[model]
		borders := promptSteps(info)
		if info.Mode != modeldb.ModeChat || len(borders) == 0 && !hasWritePrice(info) {
			continue
		}
		for _, org := range orgs {
			p, store := bundledPlugin(), tenant.NewStore()
			if cfg := org.set(model); cfg != nil {
				store.Set("org-1", cfg)
			}
			p.tenantStore = store
			for range rounds {
				for _, border := range append(borders, 5_000) {
					// The count before the call is above the real one, often across a step.
					real := max(1, border+r.Intn(border/2+1)-border/4)
					if r.Intn(3) == 0 {
						real = border
					}
					counted, limit := real+r.Intn(real/3+2), 1+r.Intn(4_000)
					kept := []string{"", "1h", "12h"}[r.Intn(3)]
					usage := splitUsage(r, real, 1+r.Intn(limit), kept)

					rc := newRC(model, usage.PromptTokens, usage.CompletionTokens)
					rc.Provider, rc.EndpointType = info.Provider, "chat"
					rc.Metadata["billing_mode"], rc.Metadata[tenant.MetadataKeyOrgID] = models.BillingModeBYOK, "org-1"
					if org.name == underAlias {
						rc.Metadata["model_alias"] = "house-alias"
					}
					before := p.AdmissionPrice(rc, models.AttemptPrimary, info.Provider, model)
					if before.Basis != PerToken {
						continue // refused under a maximum
					}
					// A file of unknown size counts as the whole context: that is counted.
					req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(
						`[{"type":"text","text":"hi","cache_control":{"ttl":"` + kept + `"}},{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}]`)}}}
					bound, _, ok := admission.SureBound(req, admission.Hop{Cards: []models.PriceCard{before.Card}, Tiered: before.Tiered, Written: before.Written, Context: counted})
					if !ok {
						t.Fatalf("%s: no bound", model)
					}
					attempt := models.Attempt{Kind: models.AttemptPrimary, Provider: info.Provider, Model: model, CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess}
					rc.Response = &models.ChatCompletionResponse{Model: model, Usage: usage}
					charged := p.priceAttempt(rc, &attempt, true).upstream
					rc.Release()
					checked++
					if most := bound(limit); charged > most {
						if above++; above <= 10 {
							t.Errorf("%s, %s, kept %q: charged %d micros for %s, a maximum counted %d for %d tokens and a limit of %d (seed %d)",
								model, org.name, kept, charged, shape(usage), most, counted, limit, seed)
						}
					}
				}
			}
		}
	}
	if above > 0 || checked < 5_000 {
		t.Errorf("%d of %d calls were charged above what a maximum counted", above, checked)
	}
	t.Logf("%d calls", checked)
}

// A write at an organization's price is charged by the ratio of the model that the caller
// asked for, when the one that was sent has none. A maximum counts the same.
func TestAWriteOfAnAliasIsCountedByItsRatio(t *testing.T) {
	p := bundledPlugin()
	p.tenantStore = tenant.NewStore()
	p.tenantStore.Set("org-1", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"house-model": {InputPerMTok: 2, OutputPerMTok: 10}}}})
	rc := newRC("house-model", 1_000_000, 0)
	rc.RequestedModel, rc.Provider, rc.EndpointType = "gpt-6-sol", "openai", "chat"
	rc.Metadata["billing_mode"], rc.Metadata[tenant.MetadataKeyOrgID] = models.BillingModeBYOK, "org-1"
	rc.Response.Usage.CacheCreationInputTokens = 1_000_000
	before := p.AdmissionPrice(rc, models.AttemptPrimary, "openai", "house-model")
	charged := p.priceAttempt(rc, &models.Attempt{Kind: models.AttemptPrimary, Provider: "openai", Model: "house-model",
		CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess}, true).upstream
	if counted := before.Written(1_000_000, 0, false, false); charged != 2_500_000 || math.Abs(counted-2.5) > 1e-9 {
		t.Errorf("charged %d micros and counted $%g, want $2.50 for both", charged, counted)
	}
}

// Twice the write price for 12 hours is only for a model that has a write price.
func TestTwelveHoursCostNothingExtraWithoutAWritePrice(t *testing.T) {
	for model, want := range map[string]float64{"gpt-4.1": 2, "gpt-6-sol-pro": 5} { // dollars per million tokens
		rc := newRC(model, 0, 0)
		rc.Provider, rc.EndpointType, rc.Metadata["billing_mode"] = "openai", "chat", models.BillingModeBYOK
		if got := bundledPlugin().AdmissionPrice(rc, models.AttemptPrimary, "openai", model).Written(100_000, 0, false, true) * 10; math.Abs(got-want) > 1e-9 {
			t.Errorf("%s counts $%g per million tokens, want $%g", model, got, want)
		}
	}
}

func override(model string, in, out *float64) *tenant.OrgConfig {
	return &tenant.OrgConfig{ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
		model: {Pricing: &tenant.PricingOverrideOrg{InputPerToken: in, OutputPerToken: out}}}}}
}

// splitUsage is a prompt of plain, read and written tokens, all written in every other call.
func splitUsage(r *rand.Rand, prompt, output int, kept string) *models.Usage {
	usage := &models.Usage{PromptTokens: prompt, CompletionTokens: output, TotalTokens: prompt + output}
	written := prompt
	if r.Intn(2) == 0 {
		written = r.Intn(prompt + 1)
		usage.PromptDetails.CachedTokens = r.Intn(prompt - written + 1)
	}
	usage.CacheCreationInputTokens, usage.PromptDetails.CacheWriteTokens = written, written
	switch kept {
	case "1h":
		usage.CacheCreation = &models.CacheCreation{OneHourTokens: written}
	case "12h":
		usage.HalfDayWriteTokens = written
	}
	return usage
}

// promptSteps are the prompt sizes above which one of info's prompt prices is another one.
func promptSteps(info *modeldb.ModelInfo) (steps []int) {
	const grid, longest = 16_000, 1_200_000
	rates := func(tokens int) [3]int { // in micro-dollars per million tokens
		var of [3]int
		for i, opts := range []modeldb.CostOptions{{}, {WriteTokens: tokens}, {WriteTokens: tokens, HourWriteTokens: tokens}} {
			of[i] = int(math.Round(info.Pricing.Calculate(tokens, 0, opts) / float64(tokens) * 1e12))
		}
		return of
	}
	for low := grid; low < longest; low += grid {
		if first := rates(low); first != rates(low+grid) {
			steps = append(steps, low+sort.Search(grid, func(i int) bool { return rates(low+i) != first })-1)
		}
	}
	return steps
}

func hasWritePrice(info *modeldb.ModelInfo) bool {
	return info.Pricing.Calculate(1_000, 0, modeldb.CostOptions{WriteTokens: 1_000}) != info.Pricing.Calculate(1_000, 0, modeldb.CostOptions{})
}

func shape(u *models.Usage) string {
	return fmt.Sprintf("%d tokens (%d read, %d written) and %d of output", u.PromptTokens, u.PromptDetails.CachedTokens, u.CacheCreationInputTokens, u.CompletionTokens)
}
