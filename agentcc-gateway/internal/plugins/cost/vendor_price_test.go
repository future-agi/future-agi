package cost

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A price that the config gives for OpenRouter is that of OpenRouter's calls:
// a call to the model's own vendor costs what the price list says, also above a
// price step, before the call and after it.
func TestAPriceForOpenRouterIsNotTheModelsVendors(t *testing.T) {
	rate := 1e-9
	overrides := map[string]modeldb.ModelOverride{}
	for _, model := range []string{"deepseek/deepseek-v4.1-flash", "openai/gpt-6-luna", "openai/gpt-6.1-sol", "anthropic/claude-opus-5.5"} {
		overrides[model] = modeldb.ModelOverride{Provider: "openrouter", Mode: "chat", Pricing: &modeldb.PricingOverride{InputPerToken: &rate, OutputPerToken: &rate}}
	}
	plugin := func(db *modeldb.ModelDB) *Plugin {
		p := New(true, func() *modeldb.ModelDB { return db }, tenant.NewStore(), nil)
		p.SetVendors(func(_, provider string) string {
			if provider == "team-router" {
				return "openrouter"
			}
			return ""
		})
		return p
	}
	with, without := plugin(modeldb.New(modeldb.BundledModels, overrides)), plugin(modeldb.New(modeldb.BundledModels, nil))
	tier := "" // the one that the answer names
	cost := func(p *Plugin, provider, model string, in int) (string, float64) {
		rc := newRC(model, in, 1000)
		rc.Response.Usage.ServiceTier = tier
		rc.Provider, rc.ResolvedModel, rc.EndpointType = provider, model, "chat"
		rc.Request = &models.ChatCompletionRequest{Model: model}
		rc.Metadata["billing_mode"] = models.BillingModeBYOK
		before := p.AdmissionPrice(rc, models.AttemptPrimary, provider, model)
		held := 0.0
		if before.Tiered != nil {
			held, _ = before.Tiered(in, 1000)
		}
		rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: provider, Model: model, CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
		p.ProcessResponse(context.Background(), rc)
		return rc.Metadata["cost"], held
	}
	for _, tc := range []struct {
		provider, model string
		listed          bool // the price of the list, not that of the config
	}{
		{"deepseek", "deepseek-v4.1-flash", true},
		{"openai", "gpt-6-luna", true},
		{"openai", "openai/gpt-6.1-sol", true},
		{"anthropic", "claude-opus-5.5", true},
		{"azure", "gpt-6.1-sol", true},
		{"openrouter", "deepseek/deepseek-v4.1-flash", false},
		{"openrouter", "openai/gpt-6.1-sol", false},
		{"team-router", "openai/gpt-6.1-sol", false},
		{"somebody", "openai/gpt-6.1-sol", false},
	} {
		for _, in := range []int{1000, 300_000} {
			got, held := cost(with, tc.provider, tc.model, in)
			list, listHeld := cost(without, tc.provider, tc.model, in)
			if tc.listed && (got != list || held != listHeld || got == "") {
				t.Errorf("%s at %s, %d tokens: recorded %q and held %v, want the list's %q and %v", tc.model, tc.provider, in, got, held, list, listHeld)
			}
			if want := float64(in+1000) * rate; !tc.listed && (held < want*0.999 || held > want*1.001 || got == list) {
				t.Errorf("%s at %s, %d tokens: recorded %q and held %v, want the config's price, %v", tc.model, tc.provider, in, got, held, want)
			}
		}
	}

	// So at a service tier: the vendor's price of it counts, and the log does not say
	// that there is none.
	var log bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&log, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	for _, model := range []string{"gpt-6-luna", "gpt-6.1-sol"} {
		tier = ""
		standard, _ := cost(with, "openai", model, 1000)
		for _, tier = range []string{"flex", "priority"} {
			got, _ := cost(with, "openai", model, 1000)
			if list, _ := cost(without, "openai", model, 1000); got != list || got == standard {
				t.Errorf("%s at the tier %s: recorded %q, want the list's %q and not the %q of an ordinary call", model, tier, got, list, standard)
			}
		}
	}
	if strings.Contains(log.String(), "no price of this service tier") {
		t.Errorf("the log misses a price that was used:\n%s", log.String())
	}
	tier = "nobody-has-it"
	if cost(with, "openai", "gpt-6.1-sol", 1000); !strings.Contains(log.String(), "no price of this service tier") {
		t.Errorf("the log says nothing about a tier without a price:\n%s", log.String())
	}
}
