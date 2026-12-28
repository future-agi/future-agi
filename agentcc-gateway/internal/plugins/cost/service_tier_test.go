package cost

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"maps"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// tierCost is what a call of 100,000 tokens in and 10,000 out at tier is recorded at.
func tierCost(p *Plugin, model, tier string, metadata map[string]string, credential models.CredentialType) *models.RequestContext {
	provider := "openai"
	if strings.HasPrefix(model, "claude") {
		provider = "anthropic"
	}
	rc := &models.RequestContext{RequestID: "r", Model: model, Provider: provider, EndpointType: "chat", Timings: map[string]time.Duration{},
		Metadata: map[string]string{"auth_key_id": "k"},
		Response: &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 100_000, CompletionTokens: 10_000, ServiceTier: tier}}}
	maps.Copy(rc.Metadata, metadata)
	rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: provider, Model: model, CredentialType: credential, Outcome: models.OutcomeSuccess})
	p.ProcessResponse(context.Background(), rc)
	return rc
}

func tierPlugin(orgs *tenant.Store) *Plugin {
	db := modeldb.New(modeldb.BundledModels, nil)
	return New(true, func() *modeldb.ModelDB { return db }, orgs, nil)
}

// Only a call of an ordinary key on the organization's own provider key is priced at the
// service tier of its answer. Every other call costs the same at each tier.
func TestServiceTierPricesOnlyOrdinaryKeysOnOwnProviders(t *testing.T) {
	const model = "gpt-5.6-sol"
	p := tierPlugin(nil)
	for tier, want := range map[string]string{"": "0.800000", "default": "0.800000", "auto": "0.800000",
		"priority": "1.600000", "fast": "1.600000", "flex": "0.400000", "ultrafast": "0.800000"} {
		rc := tierCost(p, model, tier, nil, models.CredentialBYOK)
		if got := rc.Metadata["cost"]; got != want {
			t.Errorf("an ordinary key at %q costs %s, want %s", tier, got, want)
		}
		if a := rc.AttemptsSnapshot()[0]; formatMicros(a.UpstreamCostMicros) != want || formatMicros(rc.Billing.UpstreamMicros) != want {
			t.Errorf("at %q the attempt has %d and the request %d micros, want %s", tier, a.UpstreamCostMicros, rc.Billing.UpstreamMicros, want)
		}
	}
	for name, tc := range map[string]struct {
		metadata   map[string]string
		credential models.CredentialType
	}{
		"prepaid":                       {map[string]string{"key_type": "managed"}, models.CredentialBYOK},
		"internal":                      {map[string]string{"key_type": "internal"}, models.CredentialBYOK},
		"platform-funded":               {map[string]string{models.MetadataKeyBilling: models.BillingPlatformFunded}, models.CredentialBYOK},
		"the platform's own-key work":   {map[string]string{models.MetadataKeyPlatformBYOK: "true"}, models.CredentialBYOK},
		"credits":                       {map[string]string{"billing_mode": "managed"}, models.CredentialManaged},
		"own provider in a credit call": {map[string]string{"billing_mode": "managed"}, models.CredentialBYOK},
		"an answer from the cache":      {map[string]string{"cache_status": "hit"}, models.CredentialBYOK},
	} {
		listed := tierCost(p, model, "", tc.metadata, tc.credential)
		if listed.Metadata["cost"] == "" || listed.Metadata["cost"] == "0.000000" {
			t.Errorf("%s: the listed price is %q", name, listed.Metadata["cost"])
		}
		for _, tier := range []string{"priority", "flex"} {
			if got := tierCost(p, model, tier, tc.metadata, tc.credential); got.Metadata["cost"] != listed.Metadata["cost"] || got.Billing.BilledMicros != listed.Billing.BilledMicros {
				t.Errorf("%s at %s costs %s, want %s as at the listed price", name, tier, got.Metadata["cost"], listed.Metadata["cost"])
			}
		}
	}
}

func TestServiceTierOfAnthropic(t *testing.T) {
	p := tierPlugin(nil)
	for tier, want := range map[string]string{"standard": "0.600000", "fast": "1.200000", "us": "0.660000", "fast+us": "1.320000"} {
		if got := tierCost(p, "claude-opus-5-5", tier, nil, models.CredentialBYOK).Metadata["cost"]; got != want {
			t.Errorf("%s costs %s, want %s", tier, got, want)
		}
	}
}

// The fee for a web search is not a token price: it is the same at every tier.
func TestServiceTierLeavesTheWebSearchFee(t *testing.T) {
	p := tierPlugin(nil)
	search := func(tier string) string {
		rc := toolRC("anthropic", "claude-opus-5-5", "byok", 100_000, 10_000, &models.ServerToolUsage{WebSearchRequests: 3})
		rc.Response.Usage.ServiceTier = tier
		p.ProcessResponse(context.Background(), rc)
		return rc.Metadata["cost"]
	}
	if listed, fast := search(""), search("fast"); listed != "0.630000" || fast != "1.230000" {
		t.Errorf("with three searches a call costs %s and at fast %s, want 0.630000 and 1.230000", listed, fast)
	}
}

// The organization's own price and a cost that the provider states are not changed.
func TestServiceTierLeavesStatedPrices(t *testing.T) {
	orgs := tenant.NewStore()
	orgs.Set("org", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"gpt-5.6-sol": {InputPerMTok: 1, OutputPerMTok: 10}}}})
	p := tierPlugin(orgs)
	org := map[string]string{tenant.MetadataKeyOrgID: "org"}
	for _, tier := range []string{"", "priority", "flex"} {
		rc := tierCost(p, "gpt-5.6-sol", tier, org, models.CredentialBYOK)
		if rc.Metadata["cost"] != "0.200000" || rc.Metadata["cost_source"] != string(models.CostSourceOrgCustom) {
			t.Errorf("at %q the organization's price gives %s from %s, want 0.200000", tier, rc.Metadata["cost"], rc.Metadata["cost_source"])
		}
		stated := reportedRC(t, "openrouter", "gpt-5.6-sol", `{"prompt_tokens":100000,"completion_tokens":10000,"cost":0.5}`)
		stated.Response.ServiceTier = tier
		reportedPlugin(modeldb.New(modeldb.BundledModels, nil), nil, nil, "openrouter").ProcessResponse(context.Background(), stated)
		if stated.Metadata["cost"] != "0.500000" || stated.Metadata["cost_source"] != string(models.CostSourceProviderReported) {
			t.Errorf("at %q the provider's cost gives %s from %s, want 0.500000", tier, stated.Metadata["cost"], stated.Metadata["cost_source"])
		}
	}
}

// A tier without a price is recorded at the listed price and logged once for the model.
func TestServiceTierWithoutAPriceIsLoggedOnce(t *testing.T) {
	var logged bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logged, nil)))
	defer slog.SetDefault(before)
	p := tierPlugin(nil)
	for range 3 {
		rc := tierCost(p, "gpt-6.2-sol", "scale", nil, models.CredentialBYOK)
		if want := tierCost(p, "gpt-6.2-sol", "", nil, models.CredentialBYOK).Metadata["cost"]; rc.Metadata["cost"] != want {
			t.Errorf("costs %s, want the listed %s", rc.Metadata["cost"], want)
		}
		for key := range rc.Metadata {
			if strings.Contains(key, "tier") {
				t.Errorf("the request got the metadata %s", key)
			}
		}
	}
	if n := strings.Count(logged.String(), "service_tier=scale"); n != 1 {
		t.Errorf("logged %d times:\n%s", n, logged.String())
	}
}

// What a provider names as its tier is bounded in the log, and other tiers do not use up
// the warnings for models without a price.
func TestUnknownServiceTiersAreBounded(t *testing.T) {
	p := tierPlugin(nil)
	for i := range maxUnpricedWarnings + 20 {
		tierCost(p, "gpt-6.2-sol", fmt.Sprintf("%d%s", i, strings.Repeat("x", 500)), nil, models.CredentialBYOK)
	}
	p.unpricedTierWarned.Range(func(key, _ any) bool {
		if len(key.(string)) > 200 {
			t.Errorf("a key has %d bytes", len(key.(string)))
		}
		return !t.Failed()
	})
	if tiers, prices := p.unpricedTierWarnedCount.Load(), p.unpricedWarnedCount.Load(); tiers != maxUnpricedWarnings || prices != 0 {
		t.Errorf("%d warnings for tiers and %d for prices, want %d and 0", tiers, prices, maxUnpricedWarnings)
	}
}

// A tier that only the second price list prices is no tier without a price.
func TestServiceTierOfTheSecondListIsNotLogged(t *testing.T) {
	first := modeldb.New(map[string]*modeldb.ModelInfo{}, nil)
	second := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return first }, nil, nil)
	p.SetFallbackModelDB(func() *modeldb.ModelDB { return second })
	if got := tierCost(p, "gpt-5.6-sol", "priority", nil, models.CredentialBYOK).Metadata["cost"]; got != "1.600000" {
		t.Errorf("costs %s, want 1.600000", got)
	}
	if n := p.unpricedTierWarnedCount.Load(); n != 0 {
		t.Errorf("%d warnings for a tier that has a price", n)
	}
}
