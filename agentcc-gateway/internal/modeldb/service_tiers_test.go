package modeldb

import (
	"encoding/json"
	"math"
	"os"
	"strings"
	"sync/atomic"
	"testing"
)

// listedRates reads the numbers of the bundled list by their field names, with none of
// the loader's code.
func listedRates(t *testing.T) map[string]map[string]float64 {
	t.Helper()
	data, err := os.ReadFile("litellm.json")
	if err != nil {
		t.Fatal(err)
	}
	var raw map[string]map[string]any
	if err := json.Unmarshal(data, &raw); err != nil {
		t.Fatal(err)
	}
	list := make(map[string]map[string]float64, len(raw))
	for key, entry := range raw {
		list[key] = map[string]float64{}
		for name, v := range entry {
			if rate, ok := v.(float64); ok {
				list[key][name] = rate
			}
		}
		if specific, ok := entry["provider_specific_entry"].(map[string]any); ok {
			for _, name := range []string{TierFast, TierUS} {
				if factor, ok := specific[name].(float64); ok {
					list[key]["factor_"+name] = factor
				}
			}
		}
	}
	return list
}

func sameUSD(got, want float64) bool { return math.Abs(got-want) <= 1e-9*math.Max(1, math.Abs(want)) }

// Every price that the bundled list names for a service tier is the price that the
// gateway calculates at that tier.
func TestEveryServiceTierPriceIsTheListedOne(t *testing.T) {
	const short, long = 1000, 300_000
	read, write := func(n int) CostOptions { return CostOptions{ReadTokens: n} }, func(n int) CostOptions { return CostOptions{WriteTokens: n} }
	halfDay := func(n int) CostOptions { return CostOptions{WriteTokens: n, HourWriteTokens: n} }
	kinds := map[string]struct {
		output bool
		opts   func(int) CostOptions
	}{
		"input_cost_per_token":                       {},
		"output_cost_per_token":                      {output: true},
		"cache_read_input_token_cost":                {opts: read},
		"cache_creation_input_token_cost":            {opts: write},
		"cache_creation_input_token_cost_above_12hr": {opts: halfDay},
		"input_cost_per_audio_token":                 {}, // no audio token has a price of its own
		"cache_read_input_audio_token_cost":          {},
		"input_cost_per_image_token":                 {}, // nor has an image token
		"output_cost_per_image_token":                {},
		"cache_read_input_image_token_cost":          {},
	}
	db, checked := New(BundledModels, nil), map[string]int{}
	for key, rates := range listedRates(t) {
		if rates["input_cost_per_token"] == 0 {
			continue // the gateway has no price of the model
		}
		for field, rate := range rates {
			i := strings.LastIndexByte(field, '_')
			tier := field[i+1:]
			if tier != TierPriority && tier != TierFlex && tier != TierUltrafast {
				continue
			}
			name, tokens := field[:i], short
			for _, above := range []string{"_above_200k_tokens", "_above_272k_tokens"} {
				if short, ok := strings.CutSuffix(name, above); ok {
					name, tokens = short, long
				}
			}
			kind, known := kinds[name]
			if !known {
				t.Errorf("%s: no check for %s", key, field)
				continue
			}
			if strings.Contains(name, "audio") || strings.Contains(name, "image") {
				continue
			}
			if rates["input_cost_per_token_"+tier]+rates["output_cost_per_token_"+tier] == 0 {
				if _, ok := db.models[key].Pricing.AtServiceTier(tier); ok {
					t.Errorf("%s has a price at %s, the list names only %s", key, tier, field)
				}
				continue
			}
			p, ok := db.models[key].Pricing.AtServiceTier(tier)
			if !ok {
				t.Errorf("%s has no price at %s", key, tier)
				continue
			}
			in, out, opts := tokens, 0, CostOptions{}
			if kind.opts != nil {
				opts = kind.opts(tokens)
			}
			got := p.Calculate(in, out, opts)
			if kind.output {
				got = p.Calculate(in, tokens, opts) - got
			}
			if want := float64(tokens) * rate; !sameUSD(got, want) {
				t.Errorf("%s %s: %d tokens cost $%g, the list says $%g", key, field, tokens, got, want)
			}
			checked[tier]++
		}
		for _, tier := range []string{TierFast, TierUS} {
			factor := rates["factor_"+tier]
			if factor == 0 {
				continue
			}
			listed := db.models[key].Pricing
			p, ok := listed.AtServiceTier(tier)
			if !ok {
				t.Errorf("%s has no price at %s", key, tier)
				continue
			}
			for _, opts := range []CostOptions{{}, read(short / 2), write(short / 2), halfDay(short / 2)} {
				if got, want := p.Calculate(short, short, opts), factor*listed.Calculate(short, short, opts); !sameUSD(got, want) {
					t.Errorf("%s at %s with %+v costs $%g, want $%g", key, tier, opts, got, want)
				}
			}
			checked[tier]++
		}
	}
	t.Log(checked)
	if checked[TierFast]+checked[TierUS] == 0 {
		t.Error("litellm.json has no provider_specific_entry: Anthropic's prices for fast and us come from it. A script that writes the list must keep the field.")
	}
	for tier, least := range map[string]int{TierPriority: 500, TierFlex: 500, TierUltrafast: 10, TierFast: 3, TierUS: 16} {
		if checked[tier] < least {
			t.Errorf("only %d prices at %s were compared, want at least %d", checked[tier], tier, least)
		}
	}
}

func tierPricing(t *testing.T, rates string) PricingInfo {
	t.Helper()
	models, err := parseLiteLLM([]byte(`{"m":{"litellm_provider":"openai","mode":"chat",` + rates + `}}`))
	if err != nil || models["m"] == nil {
		t.Fatalf("parse: %v", err)
	}
	return models["m"].Pricing
}

func TestServiceTierFillsWhatTheListDoesNotName(t *testing.T) {
	p := tierPricing(t, `"input_cost_per_token":0.001,"output_cost_per_token":0.01,"cache_read_input_token_cost":0.0001,
		"cache_creation_input_token_cost":0.002,"input_cost_per_token_above_272k_tokens":0.002,"output_cost_per_token_above_272k_tokens":0.02,
		"input_cost_per_token_priority":0.003,"output_cost_per_token_priority":0.02,"input_cost_per_token_flex":0.0005`)
	for _, tc := range []struct {
		tier    string
		in, out int
		opts    CostOptions
		want    float64
	}{
		{TierPriority, 100, 10, CostOptions{}, 0.5},
		{TierFast, 100, 10, CostOptions{}, 0.5},                    // OpenAI's other name of it
		{TierPriority, 300_000, 0, CostOptions{}, 1800},            // the input's factor of 3
		{TierPriority, 300_000, 10, CostOptions{}, 1800.4},         // the output's factor of 2
		{TierPriority, 100, 0, CostOptions{ReadTokens: 100}, 0.03}, // the input's factor
		{TierPriority, 100, 0, CostOptions{WriteTokens: 100}, 0.6}, // the input's factor
		{TierFlex, 100, 10, CostOptions{}, 0.15},                   // no output price: the listed one
	} {
		at, ok := p.AtServiceTier(tc.tier)
		if got := at.Calculate(tc.in, tc.out, tc.opts); !ok || !sameUSD(got, tc.want) {
			t.Errorf("%s with %d in, %d out, %+v costs $%g (%v), want $%g", tc.tier, tc.in, tc.out, tc.opts, got, ok, tc.want)
		}
	}
	if got := p.Calculate(300_000, 10, CostOptions{}); !sameUSD(got, 600.2) {
		t.Errorf("the listed price changed to $%g", got)
	}
}

func TestServiceTierFactorsApplyTogether(t *testing.T) {
	p := tierPricing(t, `"input_cost_per_token":0.001,"output_cost_per_token":0.01,"provider_specific_entry":{"us":1.1,"fast":2}`)
	if at, ok := p.AtServiceTier("fast+us"); !ok || !sameUSD(at.Calculate(100, 10, CostOptions{}), 0.44) {
		t.Errorf("fast and us cost $%g (%v), want $0.44", at.Calculate(100, 10, CostOptions{}), ok)
	}
}

// The list price stays where the list has no price of the tier, and an operator's price
// stays at every tier.
func TestServiceTierWithoutAPrice(t *testing.T) {
	const rates = `"input_cost_per_token":0.001,"output_cost_per_token":0.01,"input_cost_per_token_priority":0.002,"output_cost_per_token_priority":0.02`
	p := tierPricing(t, rates)
	for _, tier := range []string{"", TierUltrafast, TierFlex, "priority+us", "scale"} {
		if at, ok := p.AtServiceTier(tier); ok || at.InputPerToken != 0.001 {
			t.Errorf("tier %q is priced at $%g a token", tier, at.InputPerToken)
		}
	}
	models, err := parseLiteLLM([]byte(`{"m":{"litellm_provider":"openai","mode":"chat",` + rates + `}}`))
	if err != nil {
		t.Fatal(err)
	}
	own, listed := 0.0015, 0.001
	for name, override := range map[string]PricingOverride{"input": {InputPerToken: &own}, "output": {OutputPerToken: &own},
		"cached": {CachedInputPerToken: &own}, "input, the same as the list's": {InputPerToken: &listed}} {
		db := New(models, map[string]ModelOverride{"m": {Pricing: &override}})
		if _, ok := db.models["m"].Pricing.AtServiceTier(TierPriority); ok {
			t.Errorf("an operator's %s price gave way to the list's tier price", name)
		}
	}
	if models["m"].Pricing.serviceTiers == nil {
		t.Error("an override changed the shared list")
	}
	if bad := tierPricing(t, `"input_cost_per_token":0.001,"output_cost_per_token":0.01,"input_cost_per_token_priority":-1`); bad.serviceTiers != nil {
		t.Error("a negative tier price was read")
	}
}

// The gateway fetches the list at its start. A model keeps its tier prices then, also one
// that takes them from the entry without the vendor's name.
func TestAFetchedListKeepsEveryServiceTier(t *testing.T) {
	data, err := os.ReadFile("litellm.json")
	if err != nil {
		t.Fatal(err)
	}
	fetched, err := parseLiteLLM(data, true)
	if err != nil {
		t.Fatal(err)
	}
	var target atomic.Pointer[ModelDB]
	c := NewCatalogue(&target, nil)
	before := target.Load()
	c.Overlay(fetched, "http://catalogue.test")
	tiers := []string{TierPriority, TierFlex, TierUltrafast, TierFast, TierUS}
	checked := 0
	for id := range BundledModels {
		was, okBefore := before.Get(id)
		is, okAfter := target.Load().Get(id)
		if !okBefore || !okAfter {
			t.Fatalf("%s: in the list before %t, after the fetch %t", id, okBefore, okAfter)
		}
		for _, tier := range tiers {
			want, priced := was.Pricing.AtServiceTier(tier)
			got, still := is.Pricing.AtServiceTier(tier)
			if priced != still || got.InputPerToken != want.InputPerToken || got.OutputPerToken != want.OutputPerToken {
				t.Errorf("%s at %s: %t %g/%g after the fetch, want %t %g/%g", id, tier, still, got.InputPerToken, got.OutputPerToken, priced, want.InputPerToken, want.OutputPerToken)
			}
			if priced {
				checked++
			}
		}
	}
	if at, ok := before.Get("anthropic/claude-opus-5-5"); !ok || checked == 0 {
		t.Fatal("no tier was compared")
	} else if _, ok := at.Pricing.AtServiceTier(TierUS); !ok {
		t.Error("anthropic/claude-opus-5-5 has no price for us")
	}
}
