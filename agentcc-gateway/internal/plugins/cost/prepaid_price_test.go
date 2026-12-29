package cost

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// A key with its own prepaid balance goes on paying the price it was sold at: the
// model's own entry before the provider's, the prices for a prompt above 100,000 and
// 200,000 tokens, and one price for all cache writes, except on a Messages request that
// Anthropic gets as it was written. Any other key's call is recorded at the more exact
// price.
func TestAPrepaidKeyKeepsThePriceOfItsCalls(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	const bedrockModel = "anthropic.claude-sonnet-4-5-20250929-v1:0"
	inRate, outRate := 2.5e-6, 1.0e-5
	vendorOverride := map[string]modeldb.ModelOverride{
		"gpt-4o": {
			Provider: "openai",
			Pricing: &modeldb.PricingOverride{
				InputPerToken:  &inRate,
				OutputPerToken: &outRate,
			},
		},
	}
	for _, tc := range []struct {
		name, provider, model, endpoint string
		passedThrough                   bool
		in, out                         int
		hourWrites                      int
		prepaid, ordinary               string
		// What a budget holds where the prompt can be written to the cache for an hour:
		// the whole prompt, at the price of this key's writes.
		prepaidHeld, ordinaryHeld string
		overrides                 map[string]modeldb.ModelOverride
	}{
		{name: "above 272,000 tokens", provider: "openai", model: "gpt-5.4", in: 300_000, out: 1000, prepaid: "0.765000", ordinary: "1.522500"},
		{name: "above 272,000 tokens with a vendor-named override", provider: "openai", model: "gpt-5.4", in: 300_000, out: 1000, prepaid: "0.765000", ordinary: "1.522500", overrides: vendorOverride},
		{name: "above 272,000 tokens on Azure", provider: "azure", model: "gpt-5.4", in: 300_000, out: 1000, prepaid: "0.765000", ordinary: "1.522500"},
		{name: "above 272,000 tokens on Azure with a vendor-named override", provider: "azure", model: "gpt-5.4", in: 300_000, out: 1000, prepaid: "0.765000", ordinary: "1.522500", overrides: vendorOverride},
		{name: "above 200,000 tokens", provider: "gemini", model: "gemini-2.5-pro", in: 300_000, out: 1000, prepaid: "0.765000", ordinary: "0.457500"},
		{name: "above 200,000 tokens, under the prefix of a preset", provider: "vertex", model: "claude-sonnet-4@20250514", in: 300_000, out: 1000, prepaid: "0.915000", ordinary: "1.822500"},
		{name: "a provider with an entry of its own", provider: "gemini", model: "gemini-1.5-pro", in: 10_000, out: 1000, prepaid: "0.017500", ordinary: "0.045500"},
		{name: "a known vendor with an entry of its own", provider: "azure", model: "gpt-4-turbo", in: 10_000, out: 1000, prepaid: "0.130000", ordinary: "0.143000"},
		{name: "a model that only the provider's entry names", provider: "azure_ai", model: "Meta-Llama-3.1-70B-Instruct", in: 10_000, out: 1000, prepaid: "0.030340", ordinary: "0.030340"},
		{name: "one-hour cache writes", provider: "anthropic", model: "claude-sonnet-4-5", in: 91_000, out: 1000, hourWrites: 90_000,
			prepaid: "0.355500", ordinary: "0.558000", prepaidHeld: "0.356250", ordinaryHeld: "0.561000"},
		{name: "one-hour cache writes on Messages", provider: "anthropic", model: "claude-sonnet-4-5", endpoint: "anthropic_messages", passedThrough: true, in: 91_000, out: 1000, hourWrites: 90_000,
			prepaid: "0.558000", ordinary: "0.558000", prepaidHeld: "0.561000", ordinaryHeld: "0.561000"},
		{name: "one-hour cache writes on Messages above 200,000 tokens", provider: "anthropic", model: "claude-sonnet-4-20250514", endpoint: "anthropic_messages", passedThrough: true, in: 260_000, out: 1000, hourWrites: 250_000,
			prepaid: "1.582500", ordinary: "1.957500", prepaidHeld: "1.582500", ordinaryHeld: "1.972500"},
		{name: "one-hour cache writes on Messages to Bedrock", provider: "bedrock", model: bedrockModel, endpoint: "anthropic_messages", in: 91_000, out: 1000, hourWrites: 90_000,
			prepaid: "0.355500", ordinary: "0.558000", prepaidHeld: "0.356250", ordinaryHeld: "0.561000"},
		{name: "one-hour cache writes on generateContent", provider: "anthropic", model: "claude-sonnet-4-5", endpoint: "genai_generate", in: 91_000, out: 1000, hourWrites: 90_000,
			prepaid: "0.355500", ordinary: "0.558000", prepaidHeld: "0.356250", ordinaryHeld: "0.561000"},
		{name: "one-hour cache writes on completions", provider: "anthropic", model: "claude-sonnet-4-5", endpoint: "completion", passedThrough: true, in: 91_000, out: 1000, hourWrites: 90_000,
			prepaid: "0.355500", ordinary: "0.558000", prepaidHeld: "0.356250", ordinaryHeld: "0.561000"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			plugin := p
			if tc.overrides != nil {
				overrideDB := modeldb.New(modeldb.BundledModels, tc.overrides)
				if !overrideDB.NamesVendors() {
					t.Fatal("overrideDB must build vendor views to exercise ServedBy")
				}
				plugin = New(true, func() *modeldb.ModelDB { return overrideDB }, nil, nil)
			}
			for keyType, want := range map[string][2]string{"managed": {tc.prepaid, tc.prepaidHeld}, "byok": {tc.ordinary, tc.ordinaryHeld}} {
				rc := newRC(tc.model, tc.in, tc.out)
				rc.Provider, rc.EndpointType, rc.StartTime = tc.provider, "chat", time.Now()
				if tc.endpoint != "" {
					rc.EndpointType = tc.endpoint
				}
				if tc.passedThrough {
					rc.PassThrough = requestview.Anthropic([]byte(`{}`))
				}
				rc.Metadata["billing_mode"], rc.Metadata["key_type"], rc.Metadata["auth_key_id"] = models.BillingModeBYOK, keyType, "key-1"
				if tc.hourWrites > 0 {
					rc.Response.Usage.PromptDetails.CacheWriteTokens = tc.hourWrites
					rc.Response.Usage.CacheCreation = &models.CacheCreation{OneHourTokens: tc.hourWrites}
				}
				price := plugin.AdmissionPrice(rc, models.AttemptPrimary, tc.provider, tc.model)
				if plugin.ProcessResponse(context.Background(), rc); rc.Metadata["cost"] != want[0] {
					t.Errorf("a %s key pays %s, want %s", keyType, rc.Metadata["cost"], want[0])
				}
				if tc.hourWrites > 0 {
					if held := fmt.Sprintf("%.6f", price.Written(tc.in, tc.out, true, false)); held != want[1] {
						t.Errorf("a %s key's budget holds %s for writes, want %s", keyType, held, want[1])
					}
					continue
				}
				held, ok := price.Tiered(tc.in, tc.out)
				if !ok {
					held = float64(tc.in)*price.Card.Prompt + float64(tc.out)*price.Card.Completion
				}
				if fmt.Sprintf("%.6f", held) != want[0] {
					t.Errorf("a %s key's budget holds %.6f, want %s", keyType, held, want[0])
				}
			}
		})
	}
}
